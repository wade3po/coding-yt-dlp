"""Narrated landscape video using Qwen-Audio-TTS word timestamps."""
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from contextlib import contextmanager
from PIL import ImageFont

from gen_text_video import load_font, FONT_SPEC, _measure

WS_URL = 'wss://llm-nz5hf6ldn2in7hr4.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference'
MODEL = 'qwen-audio-3.1-tts-flash'
VOICE = 'longanlingxin_v3.1'
VOICES = {'xieshurou_v3.1', 'yeqinghe_v3.1', 'longanlingxin_v3.1', 'longanhuan_v3.1', 'xunanchuan_v3.1'}
DEFAULT_INSTRUCTION = '请像日常交流一样自然、柔和地讲述，语句连贯，停顿符合语义，避免播音腔和刻意拖长。'


def custom_voices():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'voice_profiles.json')
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding='utf-8') as f:
            profiles = json.load(f)
        if not isinstance(profiles, list):
            return []
        # 不再强制要求 model 字段，兼容从阿里云同步的音色
        return [{'name': p['name'], 'voice_id': p['voice_id'],
                 'instruction': p.get('instruction', '') if isinstance(p.get('instruction', ''), str) else ''}
                for p in profiles if isinstance(p, dict)
                and isinstance(p.get('name'), str) and p['name'].strip()
                and isinstance(p.get('voice_id'), str) and p['voice_id'].strip()]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def is_valid_voice(voice):
    return voice in VOICES or any(profile['voice_id'] == voice for profile in custom_voices())


@contextmanager
def story_workdir():
    """Keep temporary voice files inside the writable project directory."""
    parent = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.story_work')
    os.makedirs(parent, exist_ok=True)
    work = os.path.join(parent, uuid.uuid4().hex)
    os.mkdir(work)
    try:
        yield work
    finally:
        shutil.rmtree(work, ignore_errors=True)


def get_api_key(provided=''):
    """Read the key without changing global process environment or logging it."""
    key = (provided or os.environ.get('DASHSCOPE_API_KEY', '')).strip()
    if key:
        return key
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
    if os.path.isfile(env_path):
        with open(env_path, encoding='utf-8-sig') as env:
            for line in env:
                line = line.strip()
                if line.startswith('DASHSCOPE_API_KEY='):
                    return line.split('=', 1)[1].strip().strip('"\'')
    return ''


def _extract_words(events):
    words = []
    def visit(obj):
        if isinstance(obj, dict):
            if 'words' in obj and isinstance(obj['words'], list):
                for word in obj['words']:
                    if isinstance(word, dict):
                        text = word.get('text') or word.get('word')
                        begin, end = word.get('begin_time'), word.get('end_time')
                        if text and isinstance(begin, (int, float)) and isinstance(end, (int, float)):
                            words.append((str(text), begin / 1000, end / 1000))
            else:
                for value in obj.values():
                    visit(value)
        elif isinstance(obj, list):
            for value in obj:
                visit(value)
    visit(events)
    return sorted(set(words), key=lambda item: (item[1], item[2], item[0]))


def synthesize_story(text, api_key, audio_path, instruction, voice=VOICE):
    try:
        import dashscope
    except ImportError as exc:
        raise RuntimeError('缺少依赖，请运行 pip install dashscope') from exc
    key = get_api_key(api_key)
    if not key:
        raise ValueError('请在项目 .env 文件中填写 DASHSCOPE_API_KEY')
    if not is_valid_voice(voice):
        raise ValueError('无效的配音音色')
    events = []
    client = dashscope.Client(api_key=key, region='cn-beijing')
    parameters = {'word_timestamp_enabled': True}
    if instruction:
        parameters['instruction'] = instruction
    with client.audio.tts.connect(model=MODEL, voice=voice, ws_url=WS_URL,
                                  parameters=parameters) as session:
        session.send_text(text)
        session.stop()
        with open(audio_path, 'wb') as audio:
            for event in session.events():
                if isinstance(event, bytes):
                    audio.write(event)
                else:
                    events.append(event)
    if not os.path.isfile(audio_path) or os.path.getsize(audio_path) == 0:
        raise RuntimeError('配音服务未返回音频')
    words = _extract_words(events)
    if not words:
        raise RuntimeError('配音服务没有返回字级时间戳，请检查音色和服务配置')
    return words


def _is_readable(ch):
    return ch.isalnum()


def align_text(text, words):
    chars, times = [], []
    for word, start, end in words:
        clean = [c for c in word if _is_readable(c)]
        for i, char in enumerate(clean):
            chars.append(char)
            times.append((start + (end-start)*i/len(clean), start + (end-start)*(i+1)/len(clean)))
    expected = [(i, c) for i, c in enumerate(text) if _is_readable(c)]
    matcher = difflib.SequenceMatcher(a=[c for _, c in expected], b=chars, autojunk=False)
    matched = {}
    for a, b, length in matcher.get_matching_blocks():
        for i in range(length):
            matched[expected[a+i][0]] = times[b+i]
    if not expected or len(matched) / len(expected) < 0.85:
        raise RuntimeError('语音时间戳与文案匹配不足，无法可靠同步文字')
    return matched


def _ass_time(seconds):
    cs = max(0, round(seconds * 100))
    return f'{cs//360000}:{cs//6000%60:02d}:{cs//100%60:02d}.{cs%100:02d}'


def _escape(text):
    return text.replace('\\', '／').replace('{', '｛').replace('}', '｝').replace('\n', ' ')


def _subtitle_ranges(text, max_chars=22):
    """Keep short sentences intact; break long ones at natural punctuation."""
    ranges = []
    for match in re.finditer(r'[^。！？!?；;]+[。！？!?；;]*', text):
        begin, end = match.span()
        while begin < end:
            while begin < end and text[begin].isspace():
                begin += 1
            if end - begin <= max_chars:
                stop = end
            else:
                target = begin + max_chars
                candidates = [i + 1 for i in range(begin + 7, target) if text[i] in '，,、：:']
                stop = candidates[-1] if candidates else target
            visible_end = stop
            while visible_end > begin and (text[visible_end-1].isspace() or text[visible_end-1] in '，,。！？!?；;、：:'):
                visible_end -= 1
            if visible_end > begin:
                ranges.append((begin, visible_end, stop))
            begin = stop
    return ranges


def build_subtitles(text, matches, duration, path, width=1920, height=1080, color='white'):
    sentences = _subtitle_ranges(text)
    font_size = max(26, int(height * 0.058))
    try:
        font = ImageFont.truetype(r'C:\Windows\Fonts\msyhbd.ttc', font_size)
    except OSError:
        font, _ = load_font(font_size, FONT_SPEC)
    font_name = font.getname()[0]
    track = font_size * 0.012
    rgb = '&H00B9E7FF' if color == 'gold' else '&H00F8FCFC'
    header = f'''[Script Info]\nScriptType: v4.00+\nPlayResX: {width}\nPlayResY: {height}\nScaledBorderAndShadow: yes\n\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\nStyle: Text,{font_name},{font_size},{rgb},{rgb},&H30000000,&H80000000,-1,0,0,0,100,100,0,0,1,2.5,1,7,0,0,0,1\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n'''
    events, timeline = [], []
    for si, (begin, end, original_end) in enumerate(sentences):
        indices = [idx for idx in range(begin, end) if idx in matches]
        if not indices:
            continue
        first = matches[indices[0]][0]
        following = next((matches[idx][0] for idx in sorted(matches) if idx >= original_end), duration + 0.6)
        # The next subtitle starts 0.45 seconds before its speech; end this
        # one at the same point so the two lines do not overlap on screen.
        scene_end = max(max(0.0, first - 0.45) + 0.1, following - 0.45)
        timeline.append({'start': max(0, first-0.45), 'end': scene_end, 'text': text[begin:end]})
        lines, current = [], []
        for j in range(begin, end):
            ch = text[j]
            if ch.isspace():
                continue
            if current and _measure(''.join(c for _, c in current) + ch, font, track) > width * 0.84:
                lines.append(current); current = []
            current.append((j, ch))
        if current:
            lines.append(current)
        top = height - height * 0.12 - len(lines) * font_size * 1.25
        previous_time = max(0.0, first - 0.45)
        for row, line in enumerate(lines):
            line_width = _measure(''.join(c for _, c in line), font, track)
            x = (width - line_width) / 2
            for index, ch in line:
                if index in matches:
                    previous_time = max(0.0, matches[index][0] - 0.45)
                start = min(previous_time, scene_end - 0.05)
                tag = r'{\an7\pos(' + f'{round(x)},{round(top + row * font_size * 1.25)}' + r')\fad(420,220)}'
                events.append(f'Dialogue: 0,{_ass_time(start)},{_ass_time(scene_end)},Text,,0,0,0,,{tag}{_escape(ch)}')
                x += font.getlength(ch) + track
    with open(path, 'w', encoding='utf-8-sig') as f:
        f.write(header + '\n'.join(events) + '\n')
    return timeline


def normalize_subtitle_timeline(timeline, duration):
    """Keep sentence order while resolving overlapping or coincident starts."""
    result = []
    for item in timeline:
        start = max(0.0, min(float(item['start']), duration))
        end = max(start, min(float(item['end']), duration))
        text = item['text'].strip()
        if not text:
            continue
        if result and start - result[-1]['start'] < 0.02:
            previous = result[-1]
            previous['text'] += '，' + text
            previous['end'] = max(previous['end'], end)
            continue
        if start >= duration:
            if result:
                result[-1]['text'] += '，' + text
            continue
        if result:
            result[-1]['end'] = min(result[-1]['end'], start)
        result.append({'start': start, 'end': max(end, min(start + 0.02, duration)), 'text': text})
    if not result:
        raise RuntimeError('未能生成与配音对齐的字幕，请检查文案和配音')
    return result


def build_line_timeline(text, matches, duration):
    """Make one subtitle per nonempty input line, timed to its spoken characters."""
    lines = []
    offset = 0
    for part in text.splitlines(keepends=True):
        line = part.strip()
        if line:
            indices = [i for i in range(offset, offset + len(part)) if i in matches]
            if not indices:
                raise RuntimeError(f'字幕无法与配音对齐：{line[:30]}')
            lines.append((line, max(0.0, matches[indices[0]][0])))
        offset += len(part)
    if not lines:
        raise ValueError('主题和内容不能为空')
    # ASS uses centiseconds; keep each supplied line distinct even if the
    # speech service gives adjacent lines identical timestamps.
    limit = int(duration * 100)
    starts = []
    for _, start in lines:
        starts.append(max(round(start * 100), starts[-1] + 1 if starts else 0))
    if starts[-1] >= limit:
        raise RuntimeError('配音时间不足以逐行显示字幕，请重试配音')
    return [{'text': line, 'start': start / 100,
             'end': (starts[i + 1] if i + 1 < len(starts) else limit) / 100}
            for i, ((line, _), start) in enumerate(zip(lines, starts))]


def _clean_title(text, limit=100):
    text = re.sub(r'[\\/:*?"<>|]', '', str(text or ''))
    text = re.sub(r'[^0-9A-Za-z\u4e00-\u9fff]+', '', text)
    text = text.strip(' ._')
    text = text.encode('utf-16-le')[:limit * 2].decode('utf-16-le', errors='ignore').rstrip(' ._')
    if not text or re.fullmatch(r'(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])', text):
        text = '配音视频'
    return text


def _available_path(out_dir, safe_name, suffix):
    path = os.path.join(out_dir, safe_name + suffix)
    index = 2
    while os.path.exists(path):
        path = os.path.join(out_dir, f'{safe_name}({index}){suffix}')
        index += 1
    return path


def generate_story(text, api_key, image, music, out_dir, ffmpeg, auto_images=True,
                   color='gold', instruction=DEFAULT_INSTRUCTION, voice=VOICE, log=print,
                   landscape_images=None, source='', line_subtitles=False,
                   hook_length=None, cover=None, transition=None, display_title=None,
                   filename_title=None, cover_transition_style='stack'):
    from voiced_text_video import _duration
    from cover_transition import STYLES
    if cover_transition_style not in STYLES:
        raise ValueError('无效的封面转场效果')
    text = text.strip() if line_subtitles else ' '.join(text.split())
    if not text:
        raise ValueError('请填写文案')
    os.makedirs(out_dir, exist_ok=True)
    with story_workdir() as work:
        audio = os.path.join(work, 'voice.mp3')
        log('🎙 正在使用阿里云配音，整段文案会一次提交')
        words = synthesize_story(text, api_key, audio, instruction, voice)
        duration = _duration(audio, ffmpeg)
        matches = align_text(text, words)
        subtitle = os.path.join(work, 'story.ass')
        total = duration + 0.6
        timeline = (build_line_timeline(text, matches, total) if line_subtitles
                    else build_subtitles(text, matches, duration, subtitle, color=color))
        safe = _clean_title(filename_title or source or text)
        output = _available_path(out_dir, safe, '.mp4')
        if landscape_images:
            if not line_subtitles:
                timeline = normalize_subtitle_timeline(timeline, total)
            insertion = None
            if cover:
                if hook_length is None:
                    raise ValueError('缺少主题与正文的分界')
                before = [times[1] for pos, times in matches.items() if pos < hook_length]
                after = [times[0] for pos, times in matches.items() if pos > hook_length]
                if not before or not after:
                    raise RuntimeError('无法确定主题和正文的配音分界，请重试配音')
                theme_end, body_start = max(before), min(after)
                if theme_end > body_start:
                    raise RuntimeError('主题和正文配音时间重叠，请重试配音')
                insertion = (theme_end + body_start) / 2
                for subtitle in timeline:
                    if subtitle['start'] < insertion < subtitle['end']:
                        subtitle['end'] = insertion
                # 把转场后第一条字幕提前到 insertion 处，消除转场后字幕空白
                for subtitle in timeline:
                    if float(subtitle['start']) > insertion:
                        subtitle['start'] = insertion + 0.05
                        break
            renderer = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    'skills', 'landscape-reading-video', 'scripts', 'render.py')
            config = {'title': display_title if display_title is not None else source, 'voice': os.path.abspath(audio),
                      'images': [os.path.abspath(p) for p in landscape_images],
                      'subtitles': timeline, 'output': os.path.abspath(output),
                      'ffmpeg': os.path.abspath(ffmpeg), 'duration': total, 'color': color}
            if insertion is not None:
                from cover_transition import render_transition, select_covers
                selected = select_covers(source=source)
                generated_transition = os.path.join(work, 'cover-transition.mp4')
                style_name = {'stack': '叠放', 'ripple': '水滴扩散', 'slide': '左右滑动'}[cover_transition_style]
                log(f'📚 随机选取 {len(selected)} 张素材封面，生成{style_name}转场')
                render_transition(selected, generated_transition, ffmpeg, style=cover_transition_style)
                config.update({'transition': generated_transition,
                               'cover': os.path.abspath(cover), 'insert_at': insertion})
                log('📚 主题后插入书籍转场，当前封面叠在最后并停留2秒')
            if music:
                config['music'] = os.path.abspath(music)
            config_path = os.path.join(work, 'landscape.json')
            with open(config_path, 'w', encoding='utf-8') as f:
                json.dump(config, f, ensure_ascii=False)
            log(f'🌿 使用所选风格中的 {len(landscape_images)} 张图片生成竖屏视频')
            env = os.environ.copy()
            env['PYTHONUTF8'] = '1'
            proc = subprocess.run([sys.executable, renderer, config_path], capture_output=True, env=env)
            if proc.returncode:
                raise RuntimeError('风景视频合成失败：' + proc.stderr.decode('utf-8', 'replace')[-1200:])
            return output
        if auto_images:
            from landscape_images import download_landscapes
            image_dir = os.path.join(out_dir, '风景图片', safe)
            log('🖼️ 正在下载风景图片')
            backgrounds = download_landscapes(timeline, total, image_dir, log)
        else:
            backgrounds = [(0, total, image)]
        cmd = [ffmpeg, '-y', '-v', 'error']
        for _, _, bg in backgrounds:
            cmd += ['-loop', '1', '-framerate', '30', '-i', os.path.abspath(bg)]
        cmd += ['-i', audio]
        if music:
            cmd += ['-stream_loop', '-1', '-i', os.path.abspath(music)]
        filters = ['[0:v]scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,setsar=1,format=rgba[bg0]']
        for i, (start, _, _) in enumerate(backgrounds[1:], 1):
            filters.append(f'[{i}:v]scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,setsar=1,format=rgba,fade=t=in:st={start:.3f}:d=0.7:alpha=1[im{i}]')
            filters.append(f"[bg{i-1}][im{i}]overlay=0:0:enable='gte(t,{start:.3f})'[bg{i}]")
        filters.append(f"[bg{len(backgrounds)-1}]format=yuv420p,eq=saturation=0.85,drawbox=x=0:y=0:w=iw:h=ih:color=black@0.25:t=fill,ass=story.ass[v]")
        audio_idx = len(backgrounds)
        if music:
            filters.append(f'[{audio_idx}:a]volume=0.85[voice]')
            filters.append(f'[{audio_idx+1}:a]volume=0.08,afade=t=out:st={max(0,total-1):.3f}:d=1[music]')
            filters.append('[voice][music]amix=inputs=2:duration=longest:normalize=0,alimiter=limit=0.95[a]')
        else:
            filters.append(f'[{audio_idx}:a]anull[a]')
        cmd += ['-filter_complex', ';'.join(filters), '-map', '[v]', '-map', '[a]', '-t', f'{total:.3f}',
                '-c:v', 'libx264', '-preset', 'fast', '-crf', '18', '-pix_fmt', 'yuv420p',
                '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', os.path.abspath(output)]
        log('🎬 正在合成逐字文字与风景')
        proc = subprocess.run(cmd, capture_output=True, cwd=work)
        if proc.returncode:
            if os.path.exists(output):
                os.remove(output)
            raise RuntimeError('视频合成失败：' + proc.stderr.decode('utf-8', 'replace')[-1200:])
        return output
