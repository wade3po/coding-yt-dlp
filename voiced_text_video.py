"""图片背景中文配音文字视频。"""
import asyncio
import os
import re
import subprocess
import tempfile

import numpy as np
from PIL import Image

from gen_text_video import (build_scene, _split_by_comma, _measure, load_font,
                            FONT_SPEC, TITLE_SIZE, BODY_SIZE, TITLE_TRACK,
                            BODY_TRACK, MARGIN, W, H)

VOICES = {'female': 'zh-CN-XiaoxiaoNeural', 'male': 'zh-CN-YunxiNeural',
          'xiaoyi': 'zh-CN-XiaoyiNeural', 'yunjian': 'zh-CN-YunjianNeural',
          'yunyang': 'zh-CN-YunyangNeural'}
MOODS = {'calm': ('-8%', '-2Hz'), 'heroic': ('+10%', '+4Hz'),
         'sad': ('-18%', '-6Hz'), 'natural': ('+0%', '+0Hz')}


def split_source(text):
    match = re.search(r'\s*[（(]([^（）()]+)[）)]\s*$', text)
    return (text[:match.start()].strip(), match.group(1).strip()) if match else (text, '')


async def synthesize(text, voice, mood, audio_path):
    import edge_tts
    rate, pitch = MOODS[mood]
    words = []
    communicator = edge_tts.Communicate(text, VOICES[voice], rate=rate, pitch=pitch,
                                        boundary='WordBoundary')
    with open(audio_path, 'wb') as audio:
        async for event in communicator.stream():
            if event['type'] == 'audio':
                audio.write(event['data'])
            elif event['type'] == 'WordBoundary':
                words.append((event['text'], event['offset'] / 10_000_000,
                              event['duration'] / 10_000_000))
    if not words:
        raise RuntimeError('配音服务未返回文字时间信息，请重试')
    return words


def _duration(path, ffmpeg):
    # 优先找同目录的 ffprobe，没有则用 ffmpeg -i 解析时长
    probe = os.path.join(os.path.dirname(ffmpeg), 'ffprobe.exe')
    if os.path.isfile(probe):
        result = subprocess.run([probe, '-v', 'error', '-show_entries', 'format=duration',
                                 '-of', 'default=noprint_wrappers=1:nokey=1', path],
                                capture_output=True, text=True, check=True)
        duration = float(result.stdout.strip())
    else:
        # 用 ffmpeg -i 解析
        result = subprocess.run([ffmpeg, '-i', path], capture_output=True)
        m = re.search(r'Duration:\s*(\d+):(\d+):(\d+\.\d+)', result.stderr.decode(errors='ignore'))
        if not m:
            raise RuntimeError('无法获取配音时长')
        duration = int(m.group(1))*3600 + int(m.group(2))*60 + float(m.group(3))
    if duration <= 0:
        raise ValueError('配音时长无效')
    return duration


def _make_overlay(text, title, path, color='white', source=''):
    lines = _split_by_comma(text) or [text]
    meta = build_scene(lines, TITLE_SIZE if title else BODY_SIZE, FONT_SPEC,
                       TITLE_TRACK if title else BODY_TRACK, width=W, height=H,
                       is_title=title, source=source)
    layer = Image.new('RGBA', (W, H))
    rendered_lines = meta['lines'] + ([meta['source']] if meta['source'] else [])
    for line in rendered_lines:
        shadow = Image.fromarray(np.uint8(np.clip(line['shadow'] * 140, 0, 255)), 'L')
        shade = Image.new('RGBA', (W, H), (0, 0, 0, 0))
        shade.putalpha(shadow)
        layer = Image.alpha_composite(layer, shade)
        alpha = Image.fromarray(np.uint8(np.clip(line['mask'] * 255, 0, 255)), 'L')
        ink_rgb = (255, 218, 125) if color == 'gold' else (252, 252, 248)
        ink = Image.new('RGBA', (W, H), (*ink_rgb, 0))
        ink.putalpha(alpha)
        layer = Image.alpha_composite(layer, ink)
    layer.save(path)
    centers = []
    for line in meta['lines']:
        rows = np.flatnonzero(np.any(line['mask'] > 0, axis=1))
        centers.append((int(rows[0]) + int(rows[-1])) / 2 if len(rows) else H / 2)
    boundaries = [0] + [int((a + b) / 2) for a, b in zip(centers, centers[1:])] + [H]
    source_box = None
    if meta['source']:
        ys, xs = np.nonzero(meta['source']['shadow'] > 0.001)
        if len(xs):
            source_box = (int(xs.min()), int(ys.min()), int(xs.max()-xs.min()+1), int(ys.max()-ys.min()+1))
    return meta['text_lines'], boundaries, meta['font_size'], source_box


def _character_times(lines, words):
    """Approximate characters within each timed word, slightly before speech."""
    times = []
    for word, timestamp, duration in words:
        chars = re.sub(r'[\W_]+', '', word, flags=re.UNICODE)
        if chars:
            times.extend(max(0.0, timestamp + duration * i / len(chars) - 0.35)
                         for i in range(len(chars)))
    total = sum(len(line) for line in lines)
    if len(times) < total:
        raise RuntimeError('文字与配音时间信息无法对齐，请检查文案或重试')
    return times[:total]


def _character_boxes(lines, bounds, size, times):
    font, _ = load_font(size, FONT_SPEC)
    tracking = BODY_TRACK * size
    boxes, k = [], 0
    for i, line in enumerate(lines):
        x = max(MARGIN, (W - _measure(line, font, tracking)) / 2)
        for ch in line:
            advance = font.getlength(ch) + tracking
            left = max(0, int(x - tracking / 2))
            right = min(W, int(x + advance - tracking / 2 + 1))
            boxes.append((left, bounds[i], max(1, right-left), bounds[i+1]-bounds[i], times[k]))
            x += advance
            k += 1
    return boxes


def generate(title, paragraphs, image_path, music_path, voice, mood, out_dir,
             ffmpeg, log=print, auto_images=False, text_color='white'):
    try:
        import edge_tts
    except ImportError as exc:
        raise RuntimeError('缺少配音依赖，请运行 pip install edge-tts') from exc
    os.makedirs(out_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='voiced_video_') as work:
        segments = []
        cursor = 0.0
        for i, text in enumerate([title] + paragraphs):
            log(f'🎙 正在配音 {i + 1}/{len(paragraphs) + 1}: {text[:30]}')
            audio = os.path.join(work, f'voice_{i}.mp3')
            spoken, source = split_source(text) if i else (text, '')
            if not spoken:
                raise ValueError('正文内容不能为空')
            try:
                words = asyncio.run(synthesize(spoken, voice, mood, audio))
            except Exception as exc:
                raise RuntimeError(f'配音失败，请检查网络或稍后重试：{exc}') from exc
            duration = _duration(audio, ffmpeg)
            overlay = os.path.join(work, f'text_{i}.png')
            lines, bounds, font_size, source_box = _make_overlay(spoken, i == 0, overlay, text_color, source)
            boxes = [] if i == 0 else _character_boxes(lines, bounds, font_size, _character_times(lines, words))
            if source_box and boxes:
                boxes.append((*source_box, boxes[-1][-1]))
            scene_duration = max(2.0, duration + 0.8)
            segments.append((cursor, scene_duration, audio, overlay, boxes))
            cursor += scene_duration

        log(f'🎬 合成视频，共 {cursor:.1f} 秒')
        safe = re.sub(r'[^\w\u4e00-\u9fff]', '_', title)[:30] or '配音视频'
        from datetime import datetime
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        output = os.path.join(out_dir, f'{safe}_配音_{stamp}.mp4')
        if auto_images:
            from landscape_images import download_landscapes
            timeline = [{'start': start, 'end': start + duration, 'text': text}
                        for (start, duration, _, _, _), text in zip(segments, [title] + paragraphs)]
            image_dir = os.path.join(out_dir, '风景图片', f'{safe}_{stamp}')
            log(f'🌄 正在自动下载风景图片到 {image_dir}')
            backgrounds = download_landscapes(timeline, cursor, image_dir, log)
        else:
            backgrounds = [(0, cursor, image_path)]
        cmd = [ffmpeg, '-y', '-v', 'error']
        for _, _, path in backgrounds:
            cmd += ['-loop', '1', '-framerate', '30', '-i', path]
        for _, _, audio, overlay, _ in segments:
            cmd += ['-i', audio, '-loop', '1', '-framerate', '30', '-i', overlay]
        if music_path:
            cmd += ['-stream_loop', '-1', '-i', music_path]
        filters = [f'[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,format=rgba[bg0]']
        for i, (start, _, _) in enumerate(backgrounds[1:], 1):
            filters.append(f'[{i}:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,format=rgba,fade=t=in:st={start:.3f}:d=0.6:alpha=1[bgimg{i}]')
            filters.append(f"[bg{i-1}][bgimg{i}]overlay=0:0:enable='gte(t,{start:.3f})'[bg{i}]")
        filters.append(f'[bg{len(backgrounds)-1}]drawbox=x=0:y=0:w=iw:h=ih:color=black@0.18:t=fill,format=yuv420p[base0]')
        voices = []
        for i, (start, dur, _, _, boxes) in enumerate(segments):
            audio_idx, image_idx = len(backgrounds) + i * 2, len(backgrounds) + 1 + i * 2
            fade_in = '' if i == 0 else f',fade=t=in:st={start:.3f}:d=0.35:alpha=1'
            hidden = ''.join(f",drawbox=x={x}:y={y}:w={w}:h={h}:color=black@0:t=fill:replace=1:enable='lt(t,{start+timing:.3f})'"
                             for x, y, w, h, timing in boxes if timing > 0 and h > 0)
            filters.append(f'[{image_idx}:v]format=rgba{hidden}{fade_in},fade=t=out:st={start+dur-0.4:.3f}:d=0.4:alpha=1[txt{i}]')
            filters.append(f"[base{i}][txt{i}]overlay=0:0:enable='between(t,{start:.3f},{start+dur:.3f})'[base{i+1}]")
            filters.append(f'[{audio_idx}:a]volume=0.85,adelay={round(start*1000)}:all=1[v{i}]')
            voices.append(f'[v{i}]')
        if music_path:
            idx = len(backgrounds) + 2 * len(segments)
            filters.append(f'[{idx}:a]volume=0.10,afade=t=out:st={max(0,cursor-1):.3f}:d=1[bgm]')
            voices.append('[bgm]')
        filters.append(''.join(voices) + f'amix=inputs={len(voices)}:duration=longest:normalize=0,alimiter=limit=0.95[aout]')
        cmd += ['-filter_complex', ';'.join(filters), '-map', f'[base{len(segments)}]',
                '-map', '[aout]', '-t', f'{cursor:.3f}', '-c:v', 'libx264', '-preset', 'fast',
                '-crf', '18', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k',
                '-movflags', '+faststart', output]
        result = subprocess.run(cmd, capture_output=True)
        if result.returncode:
            if os.path.exists(output):
                os.remove(output)
            raise RuntimeError('视频合成失败：' + result.stderr.decode('utf-8', 'replace')[-1500:])
        return output
