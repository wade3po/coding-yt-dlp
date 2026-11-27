import argparse
import json
import math
import re
import shutil
import subprocess
import unicodedata
import uuid
from contextlib import contextmanager
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageFilter, ImageFont, ImageOps


def ass_time(value):
    n = round(max(0, value) * 100)
    return f'{n//360000}:{n//6000%60:02d}:{n//100%60:02d}.{n%100:02d}'


def wrap_text(value, size, max_width, remove_punctuation=False):
    """Wrap CJK text by measured glyph width; ASS does not reliably break it."""
    try:
        font = ImageFont.truetype(r'C:\Windows\Fonts\msyhbd.ttc', size)
    except OSError:
        font = ImageFont.truetype('DejaVuSans.ttf', size)
    result = []
    for paragraph in str(value).splitlines():
        paragraph = paragraph.strip()
        breakpoints = set()
        if remove_punctuation:
            cleaned = []
            for char in paragraph:
                if unicodedata.category(char).startswith('P'):
                    breakpoints.add(len(cleaned))
                else:
                    cleaned.append(char)
            paragraph = ''.join(cleaned)
        line = ''
        line_start = 0
        for index, char in enumerate(paragraph):
            if line and font.getlength(line + char) > max_width:
                candidates = [pos for pos in breakpoints if line_start < pos <= index
                              and font.getlength(paragraph[line_start:pos]) >= max_width * .35]
                split = max(candidates) if candidates else index
                result.append(paragraph[line_start:split].strip())
                line_start = split
                line = paragraph[line_start:index + 1].lstrip()
            else:
                line += char
        if line.strip():
            result.append(line.rstrip())
    return result


@contextmanager
def workdir(parent):
    folder = parent / ('landscape-render-' + uuid.uuid4().hex)
    folder.mkdir()
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def insert_cover_sequence(ffmpeg, base_video, transition, cover, output, tmp,
                          cut, music, width, height, fps, duration):
    """Overlay the selected cover during the end of the shared montage."""
    probe = subprocess.run([ffmpeg, '-i', str(transition)], capture_output=True)
    match = re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)',
                      probe.stderr.decode('utf-8', 'replace'))
    if not match:
        raise ValueError('无法读取书籍转场视频时长')
    transition_duration = int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])
    if transition_duration <= 0:
        raise ValueError('书籍转场视频时长无效')
    cover_start = max(0, transition_duration - 0.8)
    cover_fade = 0.15
    insert_duration = cover_start + cover_fade + 2.0
    hold_extension = max(0, insert_duration - transition_duration)
    insert_duration = max(insert_duration, transition_duration)
    with Image.open(cover) as original:
        original = ImageOps.exif_transpose(original).convert('RGB')
        foreground = ImageOps.contain(original, (int(width * .88), int(height * .84)), Image.Resampling.LANCZOS)
        border = max(4, round(width * .006))
        x, y = (width - foreground.width) // 2, (height - foreground.height) // 2
        shadow = Image.new('RGBA', (width, height))
        from PIL import ImageDraw
        ImageDraw.Draw(shadow).rectangle((x-border, y-border+8, x+foreground.width+border,
                                          y+foreground.height+border+8), fill=(0, 0, 0, 180))
        layer = shadow.filter(ImageFilter.GaussianBlur(max(4, round(width * .012))))
        ImageDraw.Draw(layer).rectangle((x-border, y-border, x+foreground.width+border,
                                         y+foreground.height+border), fill=(248, 246, 238, 255))
        layer.alpha_composite(foreground.convert('RGBA'), (x, y))
        poster = tmp / 'poster.png'
        layer.save(poster)
    cmd = [ffmpeg, '-y', '-loglevel', 'error', '-i', str(base_video), '-i', str(transition),
           '-loop', '1', '-framerate', str(fps), '-t', str(insert_duration), '-i', str(poster)]
    if music:
        cmd += ['-stream_loop', '-1', '-i', str(music)]
        total = duration + insert_duration
        fade = max(0, total - 1.5)
        mixed_audio = (f'[voice]asplit=2[voiceout][control];'
                       f'[3:a]atrim=duration={total:.4f},asetpts=PTS-STARTPTS,volume=0.55,'
                       f'afade=t=in:st=0:d=1,afade=t=out:st={fade:.4f}:d=1.5,'
                       'aresample=44100,aformat=channel_layouts=stereo[music];'
                       '[music][control]sidechaincompress=threshold=0.035:ratio=3:attack=80:release=600[ducked];'
                       '[voiceout][ducked]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]')
    else:
        mixed_audio = '[voice]anull[a]'
    interlude_audio = (f'anullsrc=r=44100:cl=stereo,atrim=duration={insert_duration},'
                       'asetpts=PTS-STARTPTS[ai]')
    vf = (f'[0:v]trim=end={cut:.4f},setpts=PTS-STARTPTS[v0];'
          f'[1:v]trim=duration={transition_duration},fps={fps},scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1,setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={hold_extension:.4f}[montage];'
          f'[2:v]format=rgba,fade=t=in:st={cover_start:.4f}:d={cover_fade}:alpha=1[poster];'
          f"[montage][poster]overlay=0:0:enable='gte(t,{cover_start:.4f})':shortest=1[v1];"
          f'[0:v]trim=start={cut:.4f},setpts=PTS-STARTPTS[v3];'
          '[v0][v1][v3]concat=n=3:v=1:a=0[v];'
          f'[0:a]atrim=end={cut:.4f},asetpts=PTS-STARTPTS,aresample=44100,aformat=channel_layouts=stereo[a0];'
          f'{interlude_audio};'
          f'[0:a]atrim=start={cut:.4f},asetpts=PTS-STARTPTS,aresample=44100,aformat=channel_layouts=stereo[a2];'
          f'[a0][ai][a2]concat=n=3:v=0:a=1[voice];{mixed_audio}')
    cmd += ['-filter_complex', vf, '-map', '[v]', '-map', '[a]', '-c:v', 'libx264',
            '-preset', 'veryfast', '-crf', '19', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
            '-b:a', '192k', '-movflags', '+faststart', str(output)]
    subprocess.run(cmd, check=True)


def run(config_path):
    config_path = Path(config_path).resolve()
    config = json.loads(config_path.read_text(encoding='utf-8-sig'))
    base = config_path.parent
    def path(value):
        p = Path(value)
        return p if p.is_absolute() else (base / p).resolve()
    title = str(config.get('title', '')).strip()
    voice, output = path(config['voice']), path(config['output'])
    images = [path(p) for p in config['images']]
    subtitles = config['subtitles']
    music = path(config['music']) if config.get('music') else None
    cover = path(config['cover']) if config.get('cover') else None
    transition = path(config['transition']) if config.get('transition') else None
    if bool(cover) != bool(transition):
        raise ValueError('封面与转场视频必须同时提供')
    if not images or not subtitles:
        raise ValueError('images 和 subtitles 不可为空')
    for item in [voice, *images] + ([music] if music else []) + ([cover, transition] if cover else []):
        if not item.is_file():
            raise FileNotFoundError(item)
    if output.exists():
        raise FileExistsError(f'输出已存在，请换一个文件名：{output}')
    last = 0.0
    for s in subtitles:
        start, end = float(s['start']), float(s['end'])
        if not math.isfinite(start) or not math.isfinite(end) or start < last or end <= start or not str(s['text']).strip():
            raise ValueError('字幕必须有非空文字，时间递增、不重叠且 end 大于 start')
        last = end
    duration = float(config.get('duration', last + 0.6))
    if not math.isfinite(duration) or duration < last:
        raise ValueError('duration 不得短于最后一条字幕')
    if cover:
        cut = float(config.get('insert_at', -1))
        if not math.isfinite(cut) or not 0 < cut < duration:
            raise ValueError('无法确定封面转场的位置')
    w, h, fps = (int(config.get(k, default)) for k, default in [('width',1080),('height',1920),('fps',30)])
    if w < 100 or h < 100 or w % 2 or h % 2 or fps < 1 or fps > 60:
        raise ValueError('尺寸须为不小于 100 的偶数，帧率须在 1 到 60 之间')
    ffmpeg = config.get('ffmpeg', 'ffmpeg')
    if ('/' in ffmpeg or '\\' in ffmpeg) and not Path(ffmpeg).is_absolute():
        ffmpeg = str(path(ffmpeg))
    if not Path(ffmpeg).is_file() and not shutil.which(ffmpeg):
        raise FileNotFoundError(f'找不到 ffmpeg: {ffmpeg}')
    output.parent.mkdir(parents=True, exist_ok=True)
    photos = []
    for p in images:
        image = cv2.imdecode(np.fromfile(str(p), dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError(f'无法读取图片：{p}')
        ih, iw = image.shape[:2]
        scale = max(w * 1.25 / iw, h * 1.25 / ih)
        image = cv2.resize(image, (round(iw*scale), round(ih*scale)), interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
        photos.append(image)
    def safe(s):
        return str(s).replace('\\','／').replace('{','｛').replace('}','｝').replace('\n', r'\N')
    font_size = max(20, round(w * .055))
    title_size = max(20, round(w * .063))
    header = f'''[Script Info]\nScriptType: v4.00+\nPlayResX: {w}\nPlayResY: {h}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\nStyle: Title,Microsoft YaHei,{title_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,3,1,8,30,30,{round(h*.05)},1\nStyle: Sub,Microsoft YaHei,{font_size},&H0000EFFF,&H0000EFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,2.5,1,5,{round(w*.055)},{round(w*.055)},0,1\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n'''
    if config.get('color') == 'white':
        header = header.replace('&H0000EFFF,&H0000EFFF', '&H00FFFFFF,&H00FFFFFF')
    if title:
        title_lines = wrap_text(title, title_size, w*.84)
        title_text = r'\N'.join(safe(line) for line in title_lines)
        header += f'Dialogue: 0,0:00:00.00,{ass_time(duration)},Title,,0,0,0,,{title_text}\n'
    for s in subtitles:
        lines = wrap_text(s['text'], font_size, w*.84, remove_punctuation=True)
        if lines:
            subtitle_text = r'\N'.join(safe(line) for line in lines)
            header += f"Dialogue: 0,{ass_time(float(s['start']))},{ass_time(float(s['end']))},Sub,,0,0,0,,{{\\fad(100,100)}}{subtitle_text}\n"
    with workdir(output.parent) as tmp:
        tmp = Path(tmp)
        (tmp/'captions.ass').write_text(header, encoding='utf-8-sig')
        silent = tmp/'silent.mp4'
        command = [ffmpeg,'-y','-loglevel','error','-f','rawvideo','-pix_fmt','bgr24','-s',f'{w}x{h}','-r',str(fps),'-i','-','-an','-c:v','libx264','-preset','veryfast','-crf','19','-pix_fmt','yuv420p',str(silent)]
        proc = subprocess.Popen(command, stdin=subprocess.PIPE)
        def draw(index,t):
            im = photos[index % len(photos)]
            ih, iw = im.shape[:2]
            u = max(0,min(1,(t-index*10)/11))
            u = u*u*(3-2*u)
            z = 1 + .12*(u if index%2 == 0 else 1-u)
            dx = (w*.04)*(2*u-1)*(1 if index%2==0 else -1)
            dy = (h*.018)*(2*u-1)*([0,1,-1][index%3])
            matrix = np.array([[z,0,(w-iw*z)/2+dx],[0,z,(h-ih*z)/2+dy]],dtype=np.float32)
            return cv2.warpAffine(im,matrix,(w,h),flags=cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)
        try:
            for n in range(math.ceil(duration*fps)):
                t=n/fps
                index=int(t//10)
                img=draw(index,t)
                if index and t-index*10 < 1:
                    u=t-index*10; u=u*u*(3-2*u)
                    img=cv2.addWeighted(draw(index-1,t),1-u,img,u,0)
                proc.stdin.write(img.tobytes())
        finally:
            proc.stdin.close()
        if proc.wait():
            raise RuntimeError('视频画面编码失败')
        cmd=[ffmpeg,'-y','-loglevel','error','-i',str(silent),'-i',str(voice)]
        if music and not cover:
            cmd += ['-stream_loop','-1','-i',str(music)]
            fade = max(0,duration-1.5)
            audio=f'[1:a]asplit=2[voice][control];[2:a]volume=0.55,afade=t=in:st=0:d=1,afade=t=out:st={fade}:d=1.5[music];[music][control]sidechaincompress=threshold=0.035:ratio=3:attack=80:release=600[ducked];[voice][ducked]amix=inputs=2:duration=longest:normalize=0,alimiter=limit=0.95[a]'
        else:
            audio='[1:a]apad[a]'
        base_video = tmp / 'base.mp4' if cover else output
        cmd += ['-filter_complex',f'[0:v]ass=captions.ass[v];{audio}','-map','[v]','-map','[a]','-t',str(duration),'-c:v','libx264','-preset','veryfast','-crf','19','-pix_fmt','yuv420p','-c:a','aac','-b:a','192k','-movflags','+faststart',str(base_video)]
        subprocess.run(cmd,cwd=tmp,check=True)
        if cover:
            insert_cover_sequence(ffmpeg, base_video, transition, cover, output, tmp,
                                  cut, music, w, h, fps, duration)
    print(f'已生成：{output}')

if __name__ == '__main__':
    parser=argparse.ArgumentParser(description='本地合成风景朗读视频，不调用 AI')
    parser.add_argument('config',help='UTF-8 JSON 配置文件')
    run(parser.parse_args().config)
