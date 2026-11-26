import subprocess
import os
import json
import threading
import uuid
import tempfile
import shutil
from datetime import datetime
from flask import Flask, request, jsonify, send_from_directory, Response, stream_with_context, send_file

app = Flask(__name__, static_folder='static')

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FFMPEG = os.path.join(BASE_DIR, 'ffmpeg.exe')
DOWNLOAD_DIR = os.path.join(BASE_DIR, 'downloads')  # 默认目录（向后兼容）
COOKIES_FILE = os.path.join(BASE_DIR, 'cookies.txt')
SETTINGS_FILE = os.path.join(BASE_DIR, 'settings.json')

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

def find_ytdlp():
    """查找 yt-dlp：先找同目录 exe，再找 PATH，再用 python -m yt_dlp"""
    import shutil as _sh
    local = os.path.join(BASE_DIR, 'yt-dlp.exe')
    if os.path.isfile(local):
        return [local]
    sys_bin = _sh.which('yt-dlp') or _sh.which('yt-dlp.exe')
    if sys_bin:
        return [sys_bin]
    # 最后尝试作为 Python 模块调用
    try:
        import yt_dlp  # noqa: F401 – 只是验证模块存在
        import sys
        return [sys.executable, '-m', 'yt_dlp']
    except ImportError:
        pass
    return None

_YT_DLP_CMD = find_ytdlp()
YT_DLP = (_YT_DLP_CMD[0] if _YT_DLP_CMD and len(_YT_DLP_CMD) == 1
          else os.path.join(BASE_DIR, 'yt-dlp.exe'))

# ── Settings helpers ──────────────────────────────────────────────────────────

def _load_settings():
    if os.path.isfile(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def _save_settings(data: dict):
    with open(SETTINGS_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def get_download_dir() -> str:
    """返回当前生效的下载目录，优先读 settings.json，其次用内置默认值。"""
    settings = _load_settings()
    d = settings.get('download_dir', '').strip()
    if d and os.path.isabs(d):
        os.makedirs(d, exist_ok=True)
        return d
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    return DOWNLOAD_DIR

def yt_cmd() -> list:
    """返回调用 yt-dlp 的命令前缀，支持 exe / PATH 命令 / python -m yt_dlp 三种方式。"""
    if _YT_DLP_CMD:
        return list(_YT_DLP_CMD)
    raise FileNotFoundError(
        '找不到 yt-dlp.exe，请前往 https://github.com/yt-dlp/yt-dlp/releases 下载 yt-dlp.exe，'
        f'然后放到程序目录：{BASE_DIR}'
    )

# Base args: always use node as JS runtime, and point to local ffmpeg
BASE_ARGS = ['--js-runtimes', 'node']

def find_ffmpeg():
    """查找 ffmpeg：先找同目录，再找 PATH，再找 winget 安装目录"""
    # 1. 同目录
    local = os.path.join(BASE_DIR, 'ffmpeg.exe')
    if os.path.isfile(local):
        return local
    # 2. 系统 PATH
    import shutil
    sys_ffmpeg = shutil.which('ffmpeg')
    if sys_ffmpeg:
        return sys_ffmpeg
    # 3. winget 常见安装路径
    import glob
    patterns = [
        r'C:\Program Files\ffmpeg\bin\ffmpeg.exe',
        os.path.expandvars(r'%LOCALAPPDATA%\Microsoft\WinGet\Packages\Gyan.FFmpeg*\**\ffmpeg.exe'),
        os.path.expandvars(r'%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe'),
    ]
    for p in patterns:
        matches = glob.glob(p, recursive=True)
        if matches:
            return matches[0]
    return None

def get_base_args():
    args = list(BASE_ARGS)
    ffmpeg = find_ffmpeg()
    if ffmpeg:
        args += ['--ffmpeg-location', ffmpeg]
    if os.path.isfile(COOKIES_FILE):
        args += ['--cookies', COOKIES_FILE]
    return args

# Store active tasks
tasks = {}


@app.route('/')
def index():
    return send_from_directory('static', 'index.html')


@app.route('/api/info', methods=['POST'])
def get_info():
    data = request.json
    url = data.get('url', '').strip()
    if not url:
        return jsonify({'error': '请输入有效的 URL'}), 400

    try:
        base = get_base_args()
        result = subprocess.run(
            yt_cmd() + base + ['--dump-json', '--no-playlist', url],
            capture_output=True, text=True, timeout=30,
            encoding='utf-8', errors='replace'
        )
        if result.returncode != 0:
            # Try with playlist
            result = subprocess.run(
                yt_cmd() + base + ['--dump-json', '--flat-playlist', url],
                capture_output=True, text=True, timeout=30,
                encoding='utf-8', errors='replace'
            )

        if result.stdout:
            # May have multiple JSON lines (playlist)
            lines = [l for l in result.stdout.strip().split('\n') if l.strip()]
            videos = []
            for line in lines:
                try:
                    videos.append(json.loads(line))
                except:
                    pass
            if videos:
                return jsonify({'videos': videos})

        err = result.stderr or result.stdout or '无法获取视频信息'
        return jsonify({'error': err}), 400

    except subprocess.TimeoutExpired:
        return jsonify({'error': '请求超时，请检查 URL 是否有效'}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/formats', methods=['POST'])
def get_formats():
    data = request.json
    url = data.get('url', '').strip()
    if not url:
        return jsonify({'error': '请输入有效的 URL'}), 400

    try:
        base = get_base_args()
        result = subprocess.run(
            yt_cmd() + base + ['-J', '--no-playlist', url],
            capture_output=True, text=True, timeout=30,
            encoding='utf-8', errors='replace'
        )
        if result.returncode == 0 and result.stdout:
            info = json.loads(result.stdout)
            formats = info.get('formats', [])
            # Filter and simplify formats
            simplified = []
            for f in formats:
                simplified.append({
                    'format_id': f.get('format_id'),
                    'ext': f.get('ext'),
                    'resolution': f.get('resolution') or f.get('format_note', ''),
                    'fps': f.get('fps'),
                    'vcodec': f.get('vcodec', 'none'),
                    'acodec': f.get('acodec', 'none'),
                    'filesize': f.get('filesize') or f.get('filesize_approx'),
                    'tbr': f.get('tbr'),
                    'format_note': f.get('format_note', ''),
                })
            return jsonify({
                'formats': simplified,
                'title': info.get('title'),
                'thumbnail': info.get('thumbnail'),
                'duration': info.get('duration'),
                'uploader': info.get('uploader'),
            })
        return jsonify({'error': result.stderr or result.stdout or '无法获取格式信息'}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/settings', methods=['GET'])
def get_settings():
    settings = _load_settings()
    settings.setdefault('download_dir', DOWNLOAD_DIR)
    return jsonify(settings)

@app.route('/api/settings', methods=['POST'])
def save_settings():
    data = request.json or {}
    settings = _load_settings()

    if 'download_dir' in data:
        d = data['download_dir'].strip()
        if d and not os.path.isabs(d):
            return jsonify({'error': '请输入绝对路径（如 D:\\Downloads）'}), 400
        settings['download_dir'] = d
        if d:
            try:
                os.makedirs(d, exist_ok=True)
            except Exception as e:
                return jsonify({'error': f'目录创建失败：{e}'}), 400

    _save_settings(settings)
    return jsonify({'ok': True, 'settings': settings})


@app.route('/api/cookies-status', methods=['GET'])
def cookies_status():
    exists = os.path.isfile(COOKIES_FILE)
    return jsonify({'exists': exists, 'path': COOKIES_FILE})


@app.route('/api/cookies-from-browser', methods=['POST'])
def cookies_from_browser():
    data = request.json
    browser = data.get('browser', 'chrome')
    try:
        result = subprocess.run(
            yt_cmd() + ['--cookies-from-browser', browser,
             '--cookies', COOKIES_FILE,
             '-J', '--no-playlist', 'https://www.youtube.com'],
            capture_output=True, text=True, timeout=30,
            encoding='utf-8', errors='replace'
        )
        if os.path.isfile(COOKIES_FILE):
            return jsonify({'ok': True, 'msg': f'已从 {browser} 导出 cookies'})
        return jsonify({'ok': False, 'msg': result.stderr or '导出失败'}), 400
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)}), 500


@app.route('/api/upload-cookies', methods=['POST'])
def upload_cookies():
    f = request.files.get('file')
    if not f:
        return jsonify({'ok': False, 'msg': '未上传文件'}), 400
    f.save(COOKIES_FILE)
    return jsonify({'ok': True, 'msg': 'cookies.txt 已保存'})


@app.route('/api/download', methods=['POST'])
def start_download():
    data = request.json
    url = data.get('url', '').strip()
    format_id = data.get('format_id', 'bestvideo+bestaudio/best')
    output_name = data.get('output', '%(title)s.%(ext)s')
    extra_args = data.get('extra_args', [])

    if not url:
        return jsonify({'error': '请输入有效的 URL'}), 400

    task_id = str(uuid.uuid4())
    tasks[task_id] = {
        'status': 'running',
        'output': [],
        'progress': 0,
        'speed': '',
        'eta': '',
        'filename': '',
    }

    def run_download():
        try:
            cmd = yt_cmd() + get_base_args() + [
                '-f', format_id,
                '-o', os.path.join(get_download_dir(), output_name),
                '--newline',
                '--progress',
            ] + extra_args + [url]
        except FileNotFoundError as e:
            tasks[task_id]['output'].append(str(e))
            tasks[task_id]['status'] = 'error'
            return

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding='utf-8',
            errors='replace',
            bufsize=1
        )
        tasks[task_id]['pid'] = proc.pid

        for line in proc.stdout:
            line = line.rstrip()
            tasks[task_id]['output'].append(line)
            # Parse progress
            if '[download]' in line and '%' in line:
                try:
                    parts = line.split()
                    for i, p in enumerate(parts):
                        if '%' in p:
                            pct = float(p.replace('%', ''))
                            tasks[task_id]['progress'] = pct
                        if p == 'at':
                            tasks[task_id]['speed'] = parts[i+1] if i+1 < len(parts) else ''
                        if p == 'ETA':
                            tasks[task_id]['eta'] = parts[i+1] if i+1 < len(parts) else ''
                except:
                    pass
            if 'Destination:' in line or 'has already been downloaded' in line:
                tasks[task_id]['filename'] = line

        proc.wait()
        tasks[task_id]['status'] = 'done' if proc.returncode == 0 else 'error'
        tasks[task_id]['progress'] = 100 if proc.returncode == 0 else tasks[task_id]['progress']

    t = threading.Thread(target=run_download, daemon=True)
    t.start()

    return jsonify({'task_id': task_id})


@app.route('/api/task/<task_id>', methods=['GET'])
def get_task(task_id):
    task = tasks.get(task_id)
    if not task:
        return jsonify({'error': '任务不存在'}), 404
    # Only send last 50 lines to keep response small
    result = dict(task)
    result['output'] = task['output'][-50:]
    return jsonify(result)


@app.route('/api/downloads', methods=['GET'])
def list_downloads():
    dl_dir = get_download_dir()
    files = []
    for f in os.listdir(dl_dir):
        fp = os.path.join(dl_dir, f)
        if os.path.isfile(fp):
            files.append({
                'name': f,
                'size': os.path.getsize(fp),
                'mtime': os.path.getmtime(fp),
            })
    files.sort(key=lambda x: x['mtime'], reverse=True)
    return jsonify({'files': files})


@app.route('/downloads/<path:filename>')
def serve_download(filename):
    return send_from_directory(get_download_dir(), filename, as_attachment=True)


@app.route('/api/open-folder', methods=['POST'])
def open_folder():
    import subprocess as sp
    sp.Popen(f'explorer "{get_download_dir()}"')
    return jsonify({'ok': True})


# ─────────────────────────────────────────────
# 自动流水线 API
# ─────────────────────────────────────────────
pipeline_tasks = {}
PIPELINE_HISTORY_FILE = os.path.join(BASE_DIR, 'pipeline_history.json')

def _load_pipeline_history():
    if os.path.isfile(PIPELINE_HISTORY_FILE):
        try:
            with open(PIPELINE_HISTORY_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def _save_pipeline_history(history):
    with open(PIPELINE_HISTORY_FILE, 'w', encoding='utf-8') as f:
        json.dump(history, f, ensure_ascii=False, indent=2)

def _normalize_url(url):
    """提取 YouTube video id 作为去重 key，其他平台直接用 url"""
    import re
    m = re.search(r'(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})', url)
    return m.group(1) if m else url.split('?')[0].rstrip('/')

def run_pipeline(task_id, url, segments=None):
    """
    segments: None 或 [{"start": float, "end": float}, ...]
      - None  → 原有 4 步模式：下载→识别翻译→烧录→完成
      - list  → 切割模式 5 步：下载→切割→识别翻译→烧录→完成（每段独立处理）
    """
    import re
    from datetime import datetime

    cut_mode = bool(segments)
    task = pipeline_tasks[task_id]

    def log(msg):
        task['logs'].append(msg)

    def fail(msg):
        task['status'] = 'error'
        task['error'] = msg
        log('❌ ' + msg)

    # SRT 时间格式
    def fmt_time(s):
        ms = int((s % 1) * 1000)
        return f"{int(s)//3600:02d}:{int(s)//60%60:02d}:{int(s)%60:02d},{ms:03d}"

    def burn_subtitle(video_in, srt_in, video_out):
        """把 srt_in 烧录到 video_in，输出 video_out。返回 (ok, errmsg)"""
        tmp_srt = os.path.join(tempfile.gettempdir(), "kiro_tmp_sub.srt")
        shutil.copy2(srt_in, tmp_srt)
        srt_esc = tmp_srt.replace("\\", "/").replace(":", "\\:")
        ffmpeg_bin = find_ffmpeg() or FFMPEG
        cmd = [ffmpeg_bin, "-i", video_in,
               "-vf", f"subtitles='{srt_esc}'",
               "-c:v", "libx264", "-c:a", "aac", "-b:a", "128k",
               "-y", video_out]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, encoding='utf-8', errors='replace')
        for line in p.stdout:
            line = line.rstrip()
            if 'frame=' in line or 'error' in line.lower():
                log(line)
        p.wait()
        try:
            os.remove(tmp_srt)
        except Exception:
            pass
        return p.returncode == 0, '字幕烧录失败'

    def process_one(video_path, label=''):
        """对单个视频文件执行 Whisper 识别+翻译+烧录，返回 output_file 或 None"""
        base = os.path.splitext(video_path)[0]

        # Whisper
        log(f'  🎙 识别{label}: {os.path.basename(video_path)}')
        result = whisper_model.transcribe(video_path, task="translate",
                                          language="en", verbose=False)
        segs = result["segments"]
        log(f'  识别完成，{len(segs)} 段字幕')

        # 翻译
        if translator_cls:
            _translate_segments(segs, translator_cls, log_fn=log)
        else:
            log('  ⚠️ 跳过翻译（未安装 deep-translator）')

        # 生成 SRT
        srt_path = base + "_zh.srt"
        with open(srt_path, "w", encoding="utf-8") as f:
            for i, seg in enumerate(segs, 1):
                f.write(f"{i}\n{fmt_time(seg['start'])} --> {fmt_time(seg['end'])}\n{seg['text'].strip()}\n\n")

        # 烧录
        output_file = base + "_字幕.mp4"
        ok, errmsg = burn_subtitle(video_path, srt_path, output_file)

        # 清理中间文件
        for tmp in [video_path, srt_path]:
            try:
                if os.path.isfile(tmp):
                    os.remove(tmp)
            except Exception:
                pass

        if not ok:
            log(f'  ❌ 烧录失败{label}')
            return None

        size_mb = os.path.getsize(output_file) / 1024 / 1024
        log(f'  ✅ 完成{label}: {os.path.basename(output_file)} ({size_mb:.1f} MB)')
        return output_file

    try:
        # 今天的输出目录
        today = datetime.now().strftime("%Y-%m-%d")
        out_dir = os.path.join(get_download_dir(), today)
        os.makedirs(out_dir, exist_ok=True)
        task['output_dir'] = out_dir

        # ── 第一步：下载 ──────────────────────────────────
        task['step'] = 1
        log('=' * 45)
        log('▶ 第一步：下载视频')
        log(f'链接: {url}')
        log(f'保存目录: {out_dir}')

        try:
            dl_cmd = yt_cmd()
        except FileNotFoundError as e:
            fail(str(e))
            return

        dl_cmd += [
            '--js-runtimes', 'node',
            '-f', 'bestvideo+bestaudio/best',
            '-o', os.path.join(out_dir, '%(title)s.%(ext)s'),
            '--newline', '--no-playlist',
        ]
        ffmpeg_bin = find_ffmpeg() or FFMPEG
        if ffmpeg_bin:
            dl_cmd += ['--ffmpeg-location', ffmpeg_bin]
        if os.path.isfile(COOKIES_FILE):
            dl_cmd += ['--cookies', COOKIES_FILE]
        dl_cmd.append(url)

        proc = subprocess.Popen(dl_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding='utf-8', errors='replace')
        downloaded_file = None
        for line in proc.stdout:
            line = line.rstrip()
            log(line)
            m = re.search(r'\[ffmpeg\] Merging formats into "(.+)"', line)
            if m:
                downloaded_file = m.group(1).strip()
            m2 = re.search(r'\[download\] Destination: (.+)', line)
            if m2 and not downloaded_file:
                downloaded_file = m2.group(1).strip()
        proc.wait()

        if proc.returncode != 0:
            fail('下载失败，请检查链接或 Cookies')
            return

        if not downloaded_file or not os.path.isfile(downloaded_file):
            video_exts = ('.webm', '.mp4', '.mkv', '.mov', '.avi')
            files = sorted(
                [os.path.join(out_dir, f) for f in os.listdir(out_dir)],
                key=os.path.getmtime, reverse=True
            )
            for f in files:
                if any(f.endswith(e) for e in video_exts) and '_字幕' not in f:
                    downloaded_file = f
                    break

        if not downloaded_file:
            fail('找不到下载的视频文件')
            return

        log(f'✅ 下载完成: {os.path.basename(downloaded_file)}')

        # ── 提前加载 Whisper 模型（两种模式都需要）────────
        try:
            import whisper as _whisper
        except ImportError:
            fail('未安装 whisper，请运行: pip install openai-whisper')
            return

        try:
            from deep_translator import GoogleTranslator as _GT
            translator_cls = _GT
        except ImportError:
            translator_cls = None

        log('加载 Whisper base 模型...')
        whisper_model = _whisper.load_model("base")

        # ══════════════════════════════════════════════════
        # 切割模式（有 segments）
        # ══════════════════════════════════════════════════
        if cut_mode:
            # ── 第二步：切割 ─────────────────────────────
            task['step'] = 2
            log('')
            log('=' * 45)
            log(f'▶ 第二步：按文案切割视频（共 {len(segments)} 段）')

            ffmpeg_bin = find_ffmpeg() or FFMPEG
            base_name  = os.path.splitext(os.path.basename(downloaded_file))[0]
            clip_files = []

            for i, seg in enumerate(segments, 1):
                start = seg['start']
                end   = seg['end']
                dur   = end - start
                clip_path = os.path.join(out_dir, f"{base_name}_片段{i:02d}.mp4")
                log(f'  切割第 {i} 段: {_sec2hms(start)} → {_sec2hms(end)} ({dur:.1f}s)')
                cut_cmd = [
                    ffmpeg_bin,
                    '-ss', str(start), '-to', str(end),
                    '-i', downloaded_file,
                    '-c', 'copy',
                    '-avoid_negative_ts', 'make_zero',
                    '-y', clip_path
                ]
                p = subprocess.run(cut_cmd, capture_output=True,
                                   text=True, encoding='utf-8', errors='replace')
                if p.returncode != 0 or not os.path.isfile(clip_path):
                    log(f'  ⚠️ 第 {i} 段切割失败，跳过')
                    continue
                clip_files.append((i, clip_path))

            log(f'✅ 切割完成，共 {len(clip_files)} 段')

            # 删除原始下载文件
            try:
                os.remove(downloaded_file)
                log(f'🗑 已删除原始文件: {os.path.basename(downloaded_file)}')
            except Exception:
                pass

            # ── 第三步：逐段识别翻译 ─────────────────────
            task['step'] = 3
            log('')
            log('=' * 45)
            log('▶ 第三步：逐段语音识别 + 中文翻译')

            # ── 第四步：逐段烧录字幕 ─────────────────────
            # （识别和烧录合并在 process_one 里，step 在此先设 3 再设 4）
            output_files = []
            for idx, (seg_num, clip_path) in enumerate(clip_files, 1):
                # 识别完第一段后切到 step 4
                if idx == 1:
                    pass
                label = f' 第{seg_num}段'
                out_f = process_one(clip_path, label=label)
                if out_f:
                    output_files.append(out_f)
                # 处理完第一段后进入烧录步
                if idx == 1:
                    task['step'] = 4
                    log('')
                    log('=' * 45)
                    log('▶ 第四步：烧录字幕到各片段')

            # ── 完成 ─────────────────────────────────────
            task['step'] = 5
            task['status'] = 'done'
            task['output_files'] = output_files
            task['output_file']  = output_files[0] if output_files else ''
            log('')
            log(f'🎉 全部完成！共处理 {len(output_files)} 段')
            log(f'📁 目录: {out_dir}')
            for f in output_files:
                log(f'  🎬 {os.path.basename(f)}')

        # ══════════════════════════════════════════════════
        # 原有模式（无 segments）
        # ══════════════════════════════════════════════════
        else:
            # ── 第二步：Whisper 识别 + 翻译 ──────────────
            task['step'] = 2
            log('')
            log('=' * 45)
            log('▶ 第二步：语音识别 + 中文翻译')

            log('识别中，请稍候...')
            result = whisper_model.transcribe(downloaded_file, task="translate",
                                              language="en", verbose=False)
            segs = result["segments"]
            log(f'识别完成，共 {len(segs)} 段字幕')

            if translator_cls:
                log('翻译成中文...')
                _translate_segments(segs, translator_cls, log_fn=log)
                log('✅ 中文翻译完成')
            else:
                log('⚠️ 未安装 deep-translator，保留英文字幕')

            base_name = os.path.splitext(downloaded_file)[0]
            srt_path  = base_name + "_zh.srt"
            with open(srt_path, "w", encoding="utf-8") as f:
                for i, seg in enumerate(segs, 1):
                    f.write(f"{i}\n{fmt_time(seg['start'])} --> {fmt_time(seg['end'])}\n{seg['text'].strip()}\n\n")
            log(f'✅ 字幕文件: {os.path.basename(srt_path)}')

            # ── 第三步：烧录字幕 ──────────────────────────
            task['step'] = 3
            log('')
            log('=' * 45)
            log('▶ 第三步：烧录字幕到视频')

            output_file = base_name + "_字幕.mp4"
            ok, _ = burn_subtitle(downloaded_file, srt_path, output_file)

            for tmp in [downloaded_file, srt_path]:
                try:
                    if os.path.isfile(tmp):
                        os.remove(tmp)
                        log(f'🗑 已删除: {os.path.basename(tmp)}')
                except Exception:
                    pass

            if not ok:
                fail('字幕烧录失败')
                return

            size_mb = os.path.getsize(output_file) / 1024 / 1024
            log(f'✅ 烧录完成: {os.path.basename(output_file)} ({size_mb:.1f} MB)')

            # ── 完成 ─────────────────────────────────────
            task['step'] = 4
            task['status'] = 'done'
            task['output_file']  = output_file
            task['output_files'] = [output_file]
            log('')
            log('🎉 全部完成！')
            log(f'📁 目录: {out_dir}')
            log(f'🎬 视频: {output_file}')

        # ── 写入流水线历史 ────────────────────────────────
        from datetime import datetime as _dt
        history = _load_pipeline_history()
        key = _normalize_url(url)
        out_files = task.get('output_files', [task.get('output_file', '')])
        history[key] = {
            'url': url,
            'output_file': task.get('output_file', ''),
            'output_files': out_files,
            'ts': _dt.now().strftime('%Y-%m-%d %H:%M'),
            'title': os.path.basename(task.get('output_file', '')),
            'cut_mode': cut_mode,
        }
        _save_pipeline_history(history)

    except Exception as e:
        import traceback
        fail(str(e) + '\n' + traceback.format_exc())


def _translate_segments(segs, translator_cls, log_fn=None):
    """
    把 Whisper segments 的 text 字段翻译成中文。
    - 自动截断超长文本（GoogleTranslator 上限约 500 字符）
    - 单段失败最多重试 2 次（换新 translator 实例规避限流）
    - 返回成功翻译的段数
    """
    MAX_CHARS = 490
    ok_count = 0
    fail_count = 0

    for i, seg in enumerate(segs):
        raw = seg["text"].strip()
        if not raw:
            continue
        # 截断过长文本
        text = raw[:MAX_CHARS] if len(raw) > MAX_CHARS else raw
        translated = None
        for attempt in range(3):
            try:
                tr = translator_cls(source="en", target="zh-CN")
                translated = tr.translate(text)
                if translated:
                    break
            except Exception as e:
                if log_fn and attempt == 2:
                    log_fn(f'  ⚠️ 第{i+1}段翻译失败（已重试3次）: {e}')
        if translated:
            seg["text"] = translated
            ok_count += 1
        else:
            fail_count += 1
            # 保留原文，不替换

    if log_fn:
        log_fn(f'  翻译完成：{ok_count} 段成功' + (f'，{fail_count} 段保留原文' if fail_count else ''))
    return ok_count


    """秒数转 HH:MM:SS 字符串，用于日志"""
    h = int(s) // 3600
    m = int(s) % 3600 // 60
    sec = int(s) % 60
    return f"{h:02d}:{m:02d}:{sec:02d}"


@app.route('/api/pipeline/start', methods=['POST'])
def pipeline_start():
    data = request.json
    url      = data.get('url', '').strip()
    force    = data.get('force', False)
    segments = data.get('segments', None)   # [{"start": float, "end": float}, ...]
    if not url:
        return jsonify({'error': '请输入有效的 URL'}), 400

    # 检查是否下载过
    key = _normalize_url(url)
    history = _load_pipeline_history()
    if key in history and not force:
        rec = history[key]
        return jsonify({
            'already_downloaded': True,
            'ts': rec.get('ts', ''),
            'title': rec.get('title', ''),
            'output_file': rec.get('output_file', ''),
            'url': url,
        })

    task_id = str(uuid.uuid4())
    pipeline_tasks[task_id] = {
        'status': 'running',
        'step': 0,
        'logs': [],
        'output_dir': '',
        'output_file': '',
        'output_files': [],
        'error': '',
        'cut_mode': bool(segments),
    }
    t = threading.Thread(target=run_pipeline, args=(task_id, url, segments), daemon=True)
    t.start()
    return jsonify({'task_id': task_id})


@app.route('/api/pipeline/task/<task_id>', methods=['GET'])
def pipeline_task(task_id):
    task = pipeline_tasks.get(task_id)
    if not task:
        return jsonify({'error': '任务不存在'}), 404
    return jsonify({
        'status': task['status'],
        'step': task['step'],
        'logs': task['logs'],
        'output_dir': task['output_dir'],
        'output_file': task['output_file'],
        'output_files': task.get('output_files', []),
        'cut_mode': task.get('cut_mode', False),
        'error': task['error'],
    })


@app.route('/api/pipeline/history', methods=['GET'])
def pipeline_history():
    history = _load_pipeline_history()
    items = [{'key': k, **v} for k, v in history.items()]
    items.sort(key=lambda x: x.get('ts', ''), reverse=True)
    return jsonify({'count': len(items), 'items': items})


@app.route('/api/pipeline/history/clear', methods=['POST'])
def pipeline_history_clear():
    _save_pipeline_history({})
    return jsonify({'ok': True})


# ─────────────────────────────────────────────
# 去水印 API
# ─────────────────────────────────────────────
dewatermark_tasks = {}

def detect_watermark(video_path, sample_count=30):
    """通过帧差分自动检测静止水印区域，返回 (x, y, w, h) 或 None"""
    import cv2
    import numpy as np

    cap = cv2.VideoCapture(video_path)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    if total < 10:
        cap.release()
        return None

    frames = []
    step = max(1, total // sample_count)
    for i in range(0, min(total, sample_count * step), step):
        cap.set(cv2.CAP_PROP_POS_FRAMES, i)
        ret, frame = cap.read()
        if ret:
            frames.append(frame.astype(np.float32))
    cap.release()

    if len(frames) < 5:
        return None

    # 计算每个像素的标准差，低标准差 = 静止区域 = 水印
    stack = np.stack(frames, axis=0)
    std_map = np.std(stack, axis=0)
    # 转成灰度
    std_gray = np.mean(std_map, axis=2)

    # 二值化：标准差低于阈值的区域
    threshold = np.percentile(std_gray, 15)
    mask = (std_gray < threshold).astype(np.uint8) * 255

    # 腐蚀膨胀去噪
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (20, 20))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)

    # 找最大连通区域（水印通常是一整块）
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None

    # 过滤掉太大（整个画面）和太小的区域
    h_total, w_total = std_gray.shape
    valid = []
    for c in contours:
        x, y, w, h = cv2.boundingRect(c)
        area = w * h
        total_area = w_total * h_total
        if 0.001 * total_area < area < 0.25 * total_area:
            valid.append((x, y, w, h, area))

    if not valid:
        return None

    # 取面积最大的
    valid.sort(key=lambda v: v[4], reverse=True)
    x, y, w, h, _ = valid[0]

    # 稍微扩展边界
    pad = 10
    x = max(0, x - pad)
    y = max(0, y - pad)
    w = min(w_total - x, w + pad * 2)
    h = min(h_total - y, h + pad * 2)

    return x, y, w, h


def run_dewatermark(task_id, video_path, method, x, y, w, h):
    import cv2
    import numpy as np
    import shutil

    task = dewatermark_tasks[task_id]

    def log(msg):
        task['logs'].append(msg)

    try:
        log(f'📂 输入文件: {os.path.basename(video_path)}')

        # 如果坐标全为0，自动检测
        if x == y == w == h == 0:
            log('🔍 自动检测水印位置...')
            result = detect_watermark(video_path)
            if result is None:
                task['status'] = 'error'
                task['error'] = '未能自动检测到水印，请手动输入坐标'
                log('❌ 检测失败，请手动输入坐标')
                return
            x, y, w, h = result
            log(f'✅ 检测到水印: x={x}, y={y}, w={w}, h={h}')
        else:
            log(f'📍 使用手动坐标: x={x}, y={y}, w={w}, h={h}')

        task['watermark'] = {'x': x, 'y': y, 'w': w, 'h': h}

        cap = cv2.VideoCapture(video_path)
        fps   = cap.get(cv2.CAP_PROP_FPS)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fw    = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        fh    = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        log(f'📹 视频信息: {fw}x{fh}, {fps:.1f}fps, 共{total}帧')

        base        = os.path.splitext(video_path)[0]
        frames_dir  = os.path.join(BASE_DIR, '_tmp_frames')
        output_path = base + '_去水印.mp4'
        os.makedirs(frames_dir, exist_ok=True)

        mask = np.zeros((fh, fw), dtype=np.uint8)
        mask[y:y+h, x:x+w] = 255

        cv_method   = cv2.INPAINT_TELEA if method == 'telea' else cv2.INPAINT_NS
        method_name = 'Telea' if method == 'telea' else 'Navier-Stokes'
        log(f'🔧 算法: {method_name}，开始逐帧处理...')

        frame_idx = 0
        while True:
            ret, frame = cap.read()
            if not ret:
                break
            fixed = cv2.inpaint(frame, mask, inpaintRadius=7, flags=cv_method)
            cv2.imwrite(os.path.join(frames_dir, f'f{frame_idx:06d}.png'), fixed)
            frame_idx += 1
            if frame_idx % 50 == 0:
                pct = int(frame_idx / total * 90)
                task['progress'] = pct
                log(f'  处理帧: {frame_idx}/{total} ({pct}%)')

        cap.release()
        log(f'✅ 帧处理完成，共 {frame_idx} 帧，开始合成视频...')

        # FFmpeg 合成
        cmd = [
            FFMPEG, '-y',
            '-framerate', str(fps),
            '-i', os.path.join(frames_dir, 'f%06d.png'),
            '-i', video_path,
            '-c:v', 'libx264',
            '-preset', 'fast',
            '-crf', '18',
            '-pix_fmt', 'yuv420p',
            '-c:a', 'aac',
            '-b:a', '128k',
            '-map', '0:v:0',
            '-map', '1:a:0?',
            '-shortest',
            output_path
        ]
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding='utf-8', errors='replace')

        shutil.rmtree(frames_dir, ignore_errors=True)

        if r.returncode != 0:
            task['status'] = 'error'
            task['error'] = 'FFmpeg 合成失败'
            log(f'❌ FFmpeg 失败: {r.stderr[-300:]}')
            return

        size_mb = os.path.getsize(output_path) / 1024 / 1024
        log(f'🎉 完成！{os.path.basename(output_path)} ({size_mb:.1f} MB)')
        task['status']      = 'done'
        task['output_file'] = output_path
        task['progress']    = 100

    except Exception as e:
        import traceback
        task['status'] = 'error'
        task['error']  = str(e)
        task['logs'].append(f'❌ 错误: {traceback.format_exc()}')


@app.route('/api/dewatermark/preview', methods=['POST'])
def dewatermark_preview():
    """提取第一帧并标出检测到的水印区域，返回 base64 图片"""
    import cv2, numpy as np, base64
    data = request.json
    filename = data.get('filename', '').strip()
    if os.path.isabs(filename):
        video_path = filename
    else:
        video_path = os.path.join(get_download_dir(), filename)
    if not os.path.isfile(video_path):
        return jsonify({'error': '文件不存在'}), 400
    cap = cv2.VideoCapture(video_path)
    ret, frame = cap.read()
    cap.release()
    if not ret:
        return jsonify({'error': '无法读取视频帧'}), 400

    result = detect_watermark(video_path)
    wm = None
    if result:
        x, y, w, h = result
        wm = {'x': x, 'y': y, 'w': w, 'h': h}
        cv2.rectangle(frame, (x, y), (x+w, y+h), (0, 0, 255), 4)
        cv2.putText(frame, f'Watermark? ({x},{y},{w},{h})',
                    (x, max(y-10, 20)), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0,0,255), 3)

    # 缩小到宽度540预览
    h_orig, w_orig = frame.shape[:2]
    scale = 540 / w_orig
    preview = cv2.resize(frame, (540, int(h_orig * scale)))
    _, buf = cv2.imencode('.jpg', preview, [cv2.IMWRITE_JPEG_QUALITY, 80])
    img_b64 = base64.b64encode(buf).decode('utf-8')

    # 把 watermark 坐标也按同样比例缩放，让前端直接在预览图坐标系下画框
    wm_preview = None
    if result:
        x, y, w, h = result
        wm_preview = {
            'x': round(x * scale), 'y': round(y * scale),
            'w': round(w * scale), 'h': round(h * scale)
        }

    return jsonify({
        'image': img_b64,
        'watermark': wm_preview,          # 预览图坐标系
        'watermark_orig': {'x':result[0],'y':result[1],'w':result[2],'h':result[3]} if result else None,
        'scale': scale,                    # 缩放比例，前端换算用
        'preview_w': 540,
        'preview_h': int(h_orig * scale),
    })


@app.route('/api/dewatermark/start', methods=['POST'])
def dewatermark_start():
    data = request.json
    filename = data.get('filename', '').strip()
    method   = data.get('method', 'telea')
    x = int(data.get('x', 0))
    y = int(data.get('y', 0))
    w = int(data.get('w', 0))
    h = int(data.get('h', 0))

    if not filename:
        return jsonify({'error': '请选择文件'}), 400

    # 支持直接传完整路径或文件名
    if os.path.isabs(filename):
        video_path = filename
    else:
        video_path = os.path.join(get_download_dir(), filename)

    if not os.path.isfile(video_path):
        return jsonify({'error': f'文件不存在: {video_path}'}), 400

    task_id = str(uuid.uuid4())
    dewatermark_tasks[task_id] = {
        'status': 'running', 'progress': 0,
        'logs': [], 'output_file': '', 'error': '',
        'watermark': None,
    }
    t = threading.Thread(target=run_dewatermark,
                         args=(task_id, video_path, method, x, y, w, h), daemon=True)
    t.start()
    return jsonify({'task_id': task_id})


@app.route('/api/dewatermark/task/<task_id>', methods=['GET'])
def dewatermark_task(task_id):
    task = dewatermark_tasks.get(task_id)
    if not task:
        return jsonify({'error': '任务不存在'}), 404
    return jsonify(task)


@app.route('/api/dewatermark/files', methods=['GET'])
def dewatermark_files():
    """递归列出 downloads 下所有视频文件"""
    dl_dir = get_download_dir()
    video_exts = ('.mp4', '.webm', '.mkv', '.mov', '.avi')
    result = []
    for root, dirs, files in os.walk(dl_dir):
        for f in files:
            if any(f.lower().endswith(e) for e in video_exts):
                full = os.path.join(root, f)
                rel  = os.path.relpath(full, dl_dir)
                result.append({'name': f, 'rel': rel, 'full': full,
                                'size': os.path.getsize(full)})
    result.sort(key=lambda x: x['name'])
    return jsonify({'files': result})


# ─────────────────────────────────────────────
# 自动抓取 API
# ─────────────────────────────────────────────
# 自动抓取 API  v2 — 只下前20秒+水印检测+历史去重
# ─────────────────────────────────────────────
crawl_tasks = {}
HISTORY_FILE = os.path.join(BASE_DIR, 'crawled_history.json')

def _load_history():
    """返回 {video_id: {title, url, ts}} 的 dict"""
    if os.path.isfile(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def _save_history(history):
    with open(HISTORY_FILE, 'w', encoding='utf-8') as f:
        json.dump(history, f, ensure_ascii=False, indent=2)

def _extract_video_id(url):
    """从 YouTube URL 提取 video id"""
    import re
    m = re.search(r'(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})', url)
    return m.group(1) if m else url  # fallback 用完整 url


def has_watermark(video_path, sample=8, threshold=0.12):
    """取少量帧，计算低标准差（静止）区域占比，超过阈值 = 有水印"""
    import cv2, numpy as np
    try:
        cap = cv2.VideoCapture(video_path)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fw = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        fh = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        frames = []
        step = max(1, total // sample)
        for i in range(0, min(total, sample * step), step):
            cap.set(cv2.CAP_PROP_POS_FRAMES, i)
            ret, fr = cap.read()
            if ret:
                frames.append(cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY).astype(np.float32))
        cap.release()
        if len(frames) < 4:
            return False
        stack = np.stack(frames, axis=0)
        std_map = np.std(stack, axis=0)
        static_ratio = (std_map < 5).sum() / (fw * fh)
        return static_ratio > threshold
    except Exception:
        return False


def run_crawl(task_id, keyword, count):
    from datetime import datetime

    task = crawl_tasks[task_id]
    def log(msg):
        task['logs'].append(msg)

    tmp_dir = os.path.join(get_download_dir(), '_crawl_tmp')
    os.makedirs(tmp_dir, exist_ok=True)

    try:
        history = _load_history()
        log(f'📚 历史记录: 已抓取 {len(history)} 个视频')
        log(f'🔍 搜索关键词: {keyword}，目标 {count} 个')
        log('')

        # ── 搜索候选 ──────────────────────────────────────
        search_query = f'ytsearch{count * 5}:{keyword}'
        cmd = [YT_DLP] + get_base_args() + [
            '--dump-json', '--flat-playlist', '--no-playlist',
            search_query
        ]
        result = subprocess.run(cmd, capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=60)

        candidates = []
        for line in result.stdout.strip().split('\n'):
            line = line.strip()
            if not line:
                continue
            try:
                info = json.loads(line)
                url = info.get('url') or info.get('webpage_url', '')
                if url and not url.startswith('http'):
                    url = 'https://www.youtube.com/watch?v=' + url
                vid_id    = _extract_video_id(url)
                title     = info.get('title', '未知标题')
                duration  = info.get('duration', 0)
                thumbnail = info.get('thumbnail', '')
                uploader  = info.get('uploader', '')
                # 过滤时长（30秒 ~ 10分钟）
                if duration and (duration < 30 or duration > 600):
                    continue
                if url:
                    candidates.append({
                        'url': url, 'id': vid_id, 'title': title,
                        'duration': duration, 'thumbnail': thumbnail,
                        'uploader': uploader
                    })
            except Exception:
                continue

        log(f'找到 {len(candidates)} 个候选视频')

        # ── 过滤历史 ──────────────────────────────────────
        new_candidates = [v for v in candidates if v['id'] not in history]
        skipped_hist   = len(candidates) - len(new_candidates)
        if skipped_hist:
            log(f'⏭  跳过已抓取过的 {skipped_hist} 个（历史去重）')
        log(f'待检测: {len(new_candidates)} 个新视频')

        if not new_candidates:
            task['status'] = 'done'
            log('\n⚠️  所有候选都已抓取过，换个关键词试试')
            return

        # ── 逐个下载前20秒 + 水印检测 ─────────────────────
        results     = []   # 最终返回给前端的列表
        skipped_wm  = 0

        for i, video in enumerate(new_candidates):
            if len(results) >= count:
                break

            url   = video['url']
            vid_id = video['id']
            title = video['title']
            log(f'[{i+1}/{len(new_candidates)}] {title[:50]}')

            # 下载完整视频（最低画质加速）→ 本地截取前20秒
            tmp_full = os.path.join(tmp_dir, f'full_{task_id}_{i}.%(ext)s')
            dl_cmd = [YT_DLP] + get_base_args() + [
                '-f', 'worstvideo[ext=mp4]+worstaudio[ext=m4a]/worst[ext=mp4]/worst',
                '--no-playlist',
                '-o', tmp_full,
                url
            ]
            r = subprocess.run(dl_cmd, capture_output=True, text=True,
                               encoding='utf-8', errors='replace', timeout=120)

            # 打印错误供调试
            if r.returncode != 0:
                err_tail = (r.stderr or r.stdout or '')[-400:].strip()
                log(f'  ❌ 下载失败 (code={r.returncode})')
                for line in err_tail.split('\n')[-6:]:
                    if line.strip():
                        log(f'     {line.strip()}')

            # 找到下载的完整文件
            full_file = None
            full_prefix = f'full_{task_id}_{i}'
            for fn in os.listdir(tmp_dir):
                if fn.startswith(full_prefix) and not fn.endswith('.part'):
                    full_file = os.path.join(tmp_dir, fn)
                    break

            if not full_file:
                if r.returncode == 0:
                    log(f'  ❌ 下载成功但找不到文件，跳过')
                continue

            # 用 ffmpeg 本地截取前20秒作为预览片段
            preview_file = os.path.join(tmp_dir, f'preview_{task_id}_{i}.mp4')
            ff_cmd = [
                FFMPEG, '-y', '-ss', '0', '-i', full_file,
                '-t', '20', '-c', 'copy', preview_file
            ]
            subprocess.run(ff_cmd, capture_output=True, timeout=30)

            # 截取失败就直接用完整文件检测
            if not os.path.isfile(preview_file):
                preview_file = full_file
            wm = has_watermark(preview_file)
            wm_label = '⚠️ 有水印' if wm else '✅ 无水印'
            log(f'  {wm_label} — 加入结果')

            # 记录到历史（无论有没有水印，都记为已检测过，避免重复）
            from datetime import datetime as _dt
            history[vid_id] = {
                'title': title,
                'url': url,
                'has_watermark': wm,
                'ts': _dt.now().strftime('%Y-%m-%d %H:%M')
            }

            results.append({
                'id':          vid_id,
                'url':         url,
                'title':       title,
                'duration':    video['duration'],
                'thumbnail':   video['thumbnail'],
                'uploader':    video['uploader'],
                'has_watermark': wm,
                'preview_file': os.path.basename(preview_file),
            })

            task['results']    = results
            task['processed']  = len(results)
            task['skipped_wm'] = skipped_wm

        # 保存历史
        _save_history(history)

        task['status']     = 'done'
        task['results']    = results
        task['processed']  = len(results)
        task['skipped_wm'] = skipped_wm
        log(f'\n🎉 完成！共检测 {len(results)} 个视频')
        log(f'📌 结果已记录到历史，下次自动跳过')

    except Exception as e:
        import traceback
        task['status'] = 'error'
        task['error']  = str(e)
        task['logs'].append(f'❌ {traceback.format_exc()}')
    finally:
        # 清理临时预览文件
        for fn in os.listdir(tmp_dir):
            if fn.startswith(f'preview_{task_id}_') or fn.startswith(f'full_{task_id}_'):
                try:
                    os.remove(os.path.join(tmp_dir, fn))
                except Exception:
                    pass


@app.route('/api/crawl/start', methods=['POST'])
def crawl_start():
    data    = request.json
    keyword = data.get('keyword', '').strip()
    count   = min(int(data.get('count', 5)), 30)

    if not keyword:
        return jsonify({'error': '请输入关键词'}), 400

    task_id = str(uuid.uuid4())
    crawl_tasks[task_id] = {
        'status': 'running', 'logs': [],
        'processed': 0, 'skipped_wm': 0,
        'results': [], 'error': ''
    }
    t = threading.Thread(target=run_crawl,
                         args=(task_id, keyword, count), daemon=True)
    t.start()
    return jsonify({'task_id': task_id})


@app.route('/api/crawl/task/<task_id>', methods=['GET'])
def crawl_task_status(task_id):
    task = crawl_tasks.get(task_id)
    if not task:
        return jsonify({'error': '任务不存在'}), 404
    return jsonify(task)


@app.route('/api/crawl/history', methods=['GET'])
def crawl_history():
    """返回历史记录列表"""
    history = _load_history()
    items = [{'id': k, **v} for k, v in history.items()]
    items.sort(key=lambda x: x.get('ts', ''), reverse=True)
    return jsonify({'count': len(items), 'items': items})


@app.route('/api/crawl/history/clear', methods=['POST'])
def crawl_history_clear():
    """清空历史记录"""
    _save_history({})
    return jsonify({'ok': True})

# ─────────────────────────────────────────────
# 视频切割工具 API
# ─────────────────────────────────────────────
cutter_tasks = {}

@app.route('/cutter')
def cutter_page():
    return send_from_directory('static', 'cutter.html')

@app.route('/api/cutter/open', methods=['POST'])
def cutter_open():
    """接收前端上传的文件，保存到临时位置并返回服务端路径"""
    f = request.files.get('file')
    if not f:
        return jsonify({'error': '未收到文件'}), 400
    # 保存到下载目录下的临时文件夹
    tmp_dir = os.path.join(get_download_dir(), '_cutter_tmp')
    os.makedirs(tmp_dir, exist_ok=True)
    # 清理旧临时文件
    for old in os.listdir(tmp_dir):
        try:
            os.remove(os.path.join(tmp_dir, old))
        except Exception:
            pass
    filename = f.filename or 'video.mp4'
    save_path = os.path.join(tmp_dir, filename)
    f.save(save_path)
    return jsonify({'path': save_path, 'filename': filename})

@app.route('/api/cutter/cut', methods=['POST'])
def cutter_cut():
    """提交切割任务"""
    data = request.json
    file_path  = data.get('file', '').strip()
    segments   = data.get('segments', [])   # [{start, end}, ...]
    output_dir = data.get('output_dir', '').strip()

    if not file_path or not os.path.isfile(file_path):
        return jsonify({'error': f'文件不存在: {file_path}'}), 400
    if not segments:
        return jsonify({'error': '没有切割段'}), 400

    # 输出目录：指定 > 视频同目录
    if not output_dir:
        output_dir = os.path.dirname(file_path)
    os.makedirs(output_dir, exist_ok=True)

    task_id = str(uuid.uuid4())
    cutter_tasks[task_id] = {
        'status': 'running',
        'logs': [],
        'done_count': 0,
        'total': len(segments),
        'error': '',
    }
    t = threading.Thread(
        target=_run_cut,
        args=(task_id, file_path, segments, output_dir),
        daemon=True
    )
    t.start()
    return jsonify({'task_id': task_id})

def _run_cut(task_id, file_path, segments, output_dir):
    task = cutter_tasks[task_id]
    def log(msg):
        task['logs'].append(msg)

    base = os.path.splitext(os.path.basename(file_path))[0]
    total = len(segments)

    for i, seg in enumerate(segments):
        start = float(seg['start'])
        end   = float(seg['end'])
        duration = end - start
        if duration <= 0:
            log(f'⚠️  段 {i+1}: 时长为0，跳过')
            task['done_count'] = i + 1
            continue

        out_name = f"{base}_part{i+1:03d}.mp4"
        out_path = os.path.join(output_dir, out_name)
        log(f'[{i+1}/{total}] {out_name}  ({_fmt(start)} → {_fmt(end)})')

        cmd = [
            FFMPEG, '-y',
            '-ss', str(start),
            '-i', file_path,
            '-t', str(duration),
            '-c', 'copy',          # 无损切割，速度极快
            '-avoid_negative_ts', 'make_zero',
            out_path
        ]
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding='utf-8', errors='replace')
        if r.returncode == 0:
            size_mb = os.path.getsize(out_path) / 1024 / 1024
            log(f'  ✅ 完成 ({size_mb:.1f} MB)')
        else:
            err = r.stderr[-200:].strip()
            log(f'  ❌ 失败: {err}')

        task['done_count'] = i + 1

    task['status'] = 'done'
    log(f'\n🎉 全部完成！输出目录: {output_dir}')

def _fmt(s):
    h = int(s) // 3600
    m = int(s) % 3600 // 60
    sec = s % 60
    return f"{h:02d}:{m:02d}:{sec:06.3f}"

@app.route('/api/cutter/task/<task_id>', methods=['GET'])
def cutter_task_status(task_id):
    task = cutter_tasks.get(task_id)
    if not task:
        return jsonify({'error': '任务不存在'}), 404
    return jsonify(task)


# ─────────────────────────────────────────────
# 视频创作 API
# ─────────────────────────────────────────────
creator_tasks = {}
CREATOR_UPLOAD_DIR = os.path.join(BASE_DIR, '_creator_uploads')


@app.route('/api/creator/upload', methods=['POST'])
def creator_upload():
    """上传视频或 BGM 文件，返回服务器端路径"""
    f = request.files.get('file')
    if not f:
        return jsonify({'ok': False, 'msg': '未上传文件'}), 400
    os.makedirs(CREATOR_UPLOAD_DIR, exist_ok=True)
    filename = f.filename.replace('\\', '_').replace('/', '_')
    save_path = os.path.join(CREATOR_UPLOAD_DIR, filename)
    f.save(save_path)
    return jsonify({'ok': True, 'path': save_path, 'name': filename})


@app.route('/api/creator/start', methods=['POST'])
def creator_start():
    """
    启动创作流水线
    body: {
        video_path: str,
        bgm_paths: [str, ...],
        segments: [{"en": str, "zh": str}, ...],
        voice_style: str   // energetic / calm / empathetic / motivational / serious
    }
    """
    data = request.json or {}
    video_path  = data.get('video_path', '').strip()
    bgm_paths   = data.get('bgm_paths', [])
    segments    = data.get('segments', [])
    voice_style = data.get('voice_style', 'energetic')

    if not video_path or not os.path.isfile(video_path):
        return jsonify({'error': '请先上传背景视频'}), 400
    if not bgm_paths:
        return jsonify({'error': '请至少上传一首 BGM'}), 400
    if not segments:
        return jsonify({'error': '请输入文案'}), 400

    # 验证 bgm 文件存在
    for p in bgm_paths:
        if not os.path.isfile(p):
            return jsonify({'error': f'BGM 文件不存在: {os.path.basename(p)}'}), 400

    task_id = str(uuid.uuid4())
    today   = datetime.now().strftime('%Y-%m-%d')
    out_dir = os.path.join(get_download_dir(), today)
    os.makedirs(out_dir, exist_ok=True)

    creator_tasks[task_id] = {
        'status': 'running',
        'step': 0,
        'logs': [],
        'output_file': '',
        'error': '',
    }

    def run():
        from tts_pipeline import run_creator_pipeline
        run_creator_pipeline(
            task       = creator_tasks[task_id],
            video_path = video_path,
            bgm_paths  = bgm_paths,
            segments   = segments,
            voice_style= voice_style,
            out_dir    = out_dir,
            log_fn     = lambda msg: creator_tasks[task_id]['logs'].append(msg),
        )
        # 清理上传的临时文件
        for p in [video_path] + bgm_paths:
            try:
                if p and os.path.isfile(p):
                    os.remove(p)
            except Exception:
                pass
        try:
            if os.path.isdir(CREATOR_UPLOAD_DIR) and not os.listdir(CREATOR_UPLOAD_DIR):
                os.rmdir(CREATOR_UPLOAD_DIR)
        except Exception:
            pass

    threading.Thread(target=run, daemon=True).start()
    return jsonify({'task_id': task_id})


@app.route('/api/creator/task/<task_id>', methods=['GET'])
def creator_task_status(task_id):
    task = creator_tasks.get(task_id)
    if not task:
        return jsonify({'error': '任务不存在'}), 404
    return jsonify({
        'status':      task['status'],
        'step':        task['step'],
        'logs':        task['logs'][-80:],
        'output_file': task['output_file'],
        'error':       task['error'],
    })


# ─────────────────────────────────────────────
# 视频合成 API (Composer)
# ─────────────────────────────────────────────
composer_tasks = {}
COMPOSER_UPLOAD_DIR = os.path.join(BASE_DIR, '_composer_uploads')

FONT_PATH = r'C:/Windows/Fonts/msyh.ttc'


@app.route('/api/composer/check', methods=['GET'])
def composer_check():
    start_ok = os.path.isfile(os.path.join(BASE_DIR, 'start.mp4'))
    end_ok   = os.path.isfile(os.path.join(BASE_DIR, 'end.mp4'))
    return jsonify({'start': start_ok, 'end': end_ok})


@app.route('/api/composer/upload', methods=['POST'])
def composer_upload():
    f = request.files.get('file')
    if not f:
        return jsonify({'ok': False, 'msg': '未上传文件'}), 400
    os.makedirs(COMPOSER_UPLOAD_DIR, exist_ok=True)
    filename = f.filename.replace('\\', '_').replace('/', '_')
    save_path = os.path.join(COMPOSER_UPLOAD_DIR, filename)
    f.save(save_path)
    return jsonify({'ok': True, 'path': save_path, 'name': filename})


@app.route('/api/composer/start', methods=['POST'])
def composer_start():
    """
    body: {
        movie_name: str,
        clips: [{"path": str, "title": str}, ...]
    }
    start.mp4 和 end.mp4 固定用项目根目录的文件
    """
    data = request.json or {}
    movie_name = data.get('movie_name', '').strip()
    clips      = data.get('clips', [])
    out_dir_custom = data.get('out_dir', '').strip()

    start_path = os.path.join(BASE_DIR, 'start.mp4')
    end_path   = os.path.join(BASE_DIR, 'end.mp4')

    if not os.path.isfile(start_path):
        return jsonify({'error': f'找不到 start.mp4，请放到项目根目录：{BASE_DIR}'}), 400
    if not os.path.isfile(end_path):
        return jsonify({'error': f'找不到 end.mp4，请放到项目根目录：{BASE_DIR}'}), 400
    if not clips:
        return jsonify({'error': '请至少上传一个主体视频'}), 400

    task_id = str(uuid.uuid4())
    composer_tasks[task_id] = {
        'status': 'running',
        'total': len(clips),
        'done': 0,
        'logs': [],
        'outputs': [],
        'error': '',
    }

    def run():
        task = composer_tasks[task_id]

        def log(msg):
            task['logs'].append(msg)

        ffmpeg_bin = find_ffmpeg() or FFMPEG
        today   = datetime.now().strftime('%Y-%m-%d')
        if out_dir_custom:
            out_dir = out_dir_custom
        else:
            out_dir = os.path.join(get_download_dir(), today, 'composer')
        os.makedirs(out_dir, exist_ok=True)

        # 获取 start 分辨率
        import re
        r = subprocess.run([ffmpeg_bin, '-i', start_path],
                           capture_output=True, text=True, encoding='utf-8', errors='replace')
        m = re.search(r'(\d{2,5})x(\d{2,5})', r.stderr)
        w, h = (int(m.group(1)), int(m.group(2))) if m else (1920, 1080)

        font_size = max(36, h // 18)
        line_gap  = int(font_size * 1.4)
        y1 = f"(h-{line_gap*2})/2"
        y2 = f"(h-{line_gap*2})/2+{line_gap}"
        font_esc = r"C\:/Windows/Fonts/msyh.ttc"

        for i, clip in enumerate(clips):
            clip_path = clip.get('path', '')
            title     = clip.get('title', '').strip()
            log(f'[{i+1}/{len(clips)}] 处理: {os.path.basename(clip_path)}')

            if not os.path.isfile(clip_path):
                log(f'  ❌ 文件不存在，跳过')
                task['done'] += 1
                continue

            import tempfile, shutil as _shutil
            tmp = tempfile.mkdtemp(prefix='composer_')

            def has_audio(path):
                """检测视频是否有音轨"""
                r = subprocess.run(
                    [ffmpeg_bin, '-i', path],
                    capture_output=True, text=True, encoding='utf-8', errors='replace'
                )
                return 'Audio:' in r.stderr

            def audio_filter(idx, path):
                """返回该路的音频 filter 片段，无音轨则补静音"""
                if has_audio(path):
                    return f'[{idx}:a]aresample=44100[a{idx}]'
                else:
                    return f'aevalsrc=0:c=stereo:r=44100:d=999[a{idx}]'

            try:
                # Step 1: 烧字幕到 clip
                line1 = movie_name.replace("'", "\\'").replace(':', '\\:')
                line2 = title.replace("'", "\\'").replace(':', '\\:')

                vf_parts = []
                if line1:
                    vf_parts.append(
                        f"drawtext=fontfile='{font_esc}':text='{line1}'"
                        f":fontsize={font_size}:fontcolor=white"
                        f":borderw=3:bordercolor=black"
                        f":x=(w-text_w)/2:y={y1}"
                    )
                if line2:
                    vf_parts.append(
                        f"drawtext=fontfile='{font_esc}':text='{line2}'"
                        f":fontsize={font_size}:fontcolor=white"
                        f":borderw=3:bordercolor=black"
                        f":x=(w-text_w)/2:y={y2}"
                    )
                vf = ','.join(vf_parts) if vf_parts else 'null'

                # 把字幕烧到 start.mp4，不是主体视频
                start_titled = os.path.join(tmp, 'start_titled.mp4')
                p = subprocess.run(
                    [ffmpeg_bin, '-y', '-i', start_path,
                     '-vf', vf,
                     '-c:v', 'libx264', '-preset', 'fast', '-crf', '18',
                     '-c:a', 'copy',
                     start_titled],
                    capture_output=True, text=True, encoding='utf-8', errors='replace'
                )
                if p.returncode != 0:
                    log(f'  ❌ 字幕烧录失败: {p.stderr[-300:]}')
                    task['done'] += 1
                    continue

                # Step 2: filter_complex 拼接 start_titled + clip + end
                safe_title = re.sub(r'[\\/:*?"<>|]', '_', title or f'clip{i+1}')
                out_name   = f'{i+1:02d}_{safe_title[:40]}.mp4'
                out_file   = os.path.join(out_dir, out_name)

                p2 = subprocess.run(
                    [ffmpeg_bin, '-y',
                     '-i', start_titled,
                     '-i', clip_path,
                     '-i', end_path,
                     '-filter_complex',
                     f'[0:v]scale={w}:{h},setsar=1,fps=30[v0];'
                     f'[1:v]scale={w}:{h},setsar=1,fps=30[v1];'
                     f'[2:v]scale={w}:{h},setsar=1,fps=30[v2];'
                     + audio_filter(0, start_titled) + ';'
                     + audio_filter(1, clip_path) + ';'
                     + audio_filter(2, end_path) + ';'
                     f'[v0][a0][v1][a1][v2][a2]concat=n=3:v=1:a=1[vout][aout]',
                     '-map', '[vout]', '-map', '[aout]',
                     '-c:v', 'libx264', '-preset', 'fast', '-crf', '18',
                     '-c:a', 'aac', '-b:a', '128k',
                     out_file],
                    capture_output=True, text=True, encoding='utf-8', errors='replace'
                )
                if p2.returncode != 0:
                    log(f'  ❌ 拼接失败: {p2.stderr[-200:]}')
                else:
                    size_mb = os.path.getsize(out_file) / 1024 / 1024
                    log(f'  ✅ {out_name} ({size_mb:.1f} MB)')
                    task['outputs'].append(out_file)

            except Exception as e:
                log(f'  ❌ 异常: {e}')
            finally:
                _shutil.rmtree(tmp, ignore_errors=True)
                task['done'] += 1

        task['status'] = 'done'
        log(f'🎉 全部完成！共 {len(task["outputs"])} 个成品')
        log(f'📁 {out_dir}')

        # 清理上传的临时文件
        for clip in clips:
            try:
                p = clip.get('path', '')
                if p and os.path.isfile(p):
                    os.remove(p)
            except Exception:
                pass
        # 如果上传目录空了也删掉
        try:
            if os.path.isdir(COMPOSER_UPLOAD_DIR) and not os.listdir(COMPOSER_UPLOAD_DIR):
                os.rmdir(COMPOSER_UPLOAD_DIR)
        except Exception:
            pass

    threading.Thread(target=run, daemon=True).start()
    return jsonify({'task_id': task_id})


@app.route('/api/composer/task/<task_id>', methods=['GET'])
def composer_task_status(task_id):
    task = composer_tasks.get(task_id)
    if not task:
        return jsonify({'error': '任务不存在'}), 404
    return jsonify({
        'status':  task['status'],
        'total':   task['total'],
        'done':    task['done'],
        'logs':    task['logs'][-100:],
        'outputs': task['outputs'],
        'error':   task['error'],
    })



# ════════════════════════════════════════════════════════════
#  加水印模块
# ════════════════════════════════════════════════════════════

addwm_tasks = {}

_COLOR_MAP = {
    'white':  'white',
    'yellow': '#f5c518',
    'black':  'black',
    'red':    'red',
}

_POS_MAP = {
    'br':     'x=w-tw-20:y=h-th-20',
    'bl':     'x=20:y=h-th-20',
    'tr':     'x=w-tw-20:y=20',
    'tl':     'x=20:y=20',
    'center': 'x=(w-tw)/2:y=(h-th)/2',
}

def _run_addwatermark(task_id, file_items, text, fontsize, color, position, out_dir):
    task = addwm_tasks[task_id]
    task['status'] = 'running'
    logs = task['logs']
    progresses = task['progresses']

    def log(msg):
        logs.append(msg)

    font_path = None
    for _c in [r'C:\Windows\Fonts\simhei.ttf',
               r'C:\Windows\Fonts\msyh.ttc',
               r'C:\Windows\Fonts\simsun.ttc']:
        if os.path.exists(_c):
            font_path = _c
            break

    color_val = _COLOR_MAP.get(color, 'white')
    pos_expr  = _POS_MAP.get(position, _POS_MAP['br'])

    # 字体路径格式：正斜杠 + 冒号前单反斜杠（与 add_watermark.py 脚本一致）
    if font_path:
        font_ffmpeg = font_path.replace('\\', '/').replace('C:', 'C\\:')
        vf = (
            f"drawtext=text='{text}':"
            f"fontfile='{font_ffmpeg}':"
            f"fontsize={fontsize}:"
            f"fontcolor={color_val}@0.85:"
            f"borderw=2:bordercolor=black@0.7:"
            f"{pos_expr}"
        )
    else:
        vf = (
            f"drawtext=text='{text}':"
            f"fontsize={fontsize}:"
            f"fontcolor={color_val}@0.85:"
            f"borderw=2:bordercolor=black@0.7:"
            f"{pos_expr}"
        )

    log(f'水印: {text}  字号: {fontsize}  颜色: {color}  位置: {position}')
    if out_dir:
        log(f'输出目录: {out_dir}')
    log(f'共 {len(file_items)} 个视频\n')

    for idx, fpath in enumerate(file_items):
        prog = progresses[idx]
        prog['status'] = 'running'
        fname = os.path.basename(fpath)
        log(f'[{idx+1}/{len(file_items)}] {fname}')

        try:
            dst_dir  = out_dir if out_dir and os.path.isdir(out_dir) else os.path.dirname(fpath)
            os.makedirs(dst_dir, exist_ok=True)
            base     = os.path.splitext(fname)[0]
            out_path = os.path.join(dst_dir, base + '_水印.mp4')
            tmp_path = out_path + '.tmp.mp4'  # 先写临时文件，成功后再替换

            cmd = [
                FFMPEG, '-i', fpath,
                '-vf', vf,
                '-c:v', 'libx264', '-crf', '18', '-preset', 'fast',
                '-c:a', 'copy',
                tmp_path, '-y'
            ]
            r = subprocess.run(cmd, capture_output=True)
            if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 1000:
                # 成功后替换目标文件
                if os.path.exists(out_path):
                    os.remove(out_path)
                os.rename(tmp_path, out_path)
                size_mb = os.path.getsize(out_path) / 1024 / 1024
                log(f'  ✅ → {out_path} ({size_mb:.1f}MB)')
                prog['status'] = 'done'
            else:
                # 失败时清理临时文件，不动原文件
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                err = r.stderr.decode(errors='ignore')[-400:]
                raise RuntimeError(err)
        except Exception as e:
            log(f'  ❌ 失败: {e}')
            prog['status'] = 'error'

    done  = sum(1 for p in progresses if p['status'] == 'done')
    error = sum(1 for p in progresses if p['status'] == 'error')
    log(f'\n完成：{done} 成功，{error} 失败')
    task['status'] = 'done' if error == 0 else 'error'
    task['status'] = 'done' if error == 0 else 'error'


@app.route('/api/addwatermark/browse', methods=['POST'])
def addwatermark_browse():
    """列出指定目录的子目录和视频文件"""
    data = request.get_json() or {}
    path = data.get('path', '').strip()
    # 默认从桌面或用户目录开始
    if not path:
        path = os.path.expanduser('~')
    if not os.path.isdir(path):
        return jsonify({'error': f'目录不存在: {path}'}), 400

    video_exts = ('.mp4', '.mkv', '.mov', '.avi', '.webm', '.flv')
    dirs, videos = [], []
    try:
        for name in sorted(os.listdir(path)):
            full = os.path.join(path, name)
            if os.path.isdir(full) and not name.startswith('.'):
                dirs.append({'name': name, 'path': full})
            elif os.path.isfile(full) and name.lower().endswith(video_exts):
                videos.append({'name': name, 'path': full,
                                'size': round(os.path.getsize(full) / 1024 / 1024, 1)})
    except PermissionError:
        return jsonify({'error': '无权限访问该目录'}), 403

    # 父目录
    parent = os.path.dirname(path) if path != os.path.dirname(path) else None
    return jsonify({'current': path, 'parent': parent, 'dirs': dirs, 'videos': videos})


@app.route('/api/addwatermark/scan', methods=['POST'])
def addwatermark_scan():
    """扫描指定目录下的视频文件"""
    data = request.get_json()
    dir_path = data.get('dir', '').strip()
    if not dir_path or not os.path.isdir(dir_path):
        return jsonify({'error': f'目录不存在: {dir_path}'}), 400
    exts = ('.mp4', '.mkv', '.mov', '.avi', '.webm', '.flv')
    files = []
    for fname in sorted(os.listdir(dir_path)):
        if fname.lower().endswith(exts):
            fpath = os.path.join(dir_path, fname)
            if os.path.isfile(fpath):
                files.append({'path': fpath, 'name': fname})
    return jsonify({'files': files})


@app.route('/api/addwatermark/upload', methods=['POST'])
def addwatermark_upload():
    """加水印专用上传接口，保留所有已上传文件"""
    f = request.files.get('file')
    if not f:
        return jsonify({'error': '未收到文件'}), 400
    tmp_dir = os.path.join(get_download_dir(), '_addwm_tmp')
    os.makedirs(tmp_dir, exist_ok=True)
    filename = f.filename or 'video.mp4'
    # 文件名加随机前缀避免覆盖
    unique_name = str(uuid.uuid4())[:8] + '_' + filename
    save_path = os.path.join(tmp_dir, unique_name)
    f.save(save_path)
    return jsonify({'path': save_path, 'filename': filename})


@app.route('/api/addwatermark/start', methods=['POST'])
def addwatermark_start():
    data = request.get_json()
    if not data or not data.get('files'):
        return jsonify({'error': '缺少参数'}), 400

    file_items = data['files']   # 路径字符串列表
    text       = data.get('text', '').strip()
    fontsize   = int(data.get('fontsize', 36))
    color      = data.get('color', 'white')
    position   = data.get('position', 'br')
    out_dir    = data.get('out_dir', '').strip()

    if not text:
        return jsonify({'error': '水印文字不能为空'}), 400

    for fpath in file_items:
        if not os.path.isfile(fpath):
            return jsonify({'error': f'文件不存在: {fpath}'}), 400

    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    task_id = str(uuid.uuid4())
    addwm_tasks[task_id] = {
        'status': 'pending',
        'logs': [],
        'progresses': [{'status': 'pending'} for _ in file_items]
    }

    t = threading.Thread(
        target=_run_addwatermark,
        args=(task_id, file_items, text, fontsize, color, position, out_dir),
        daemon=True
    )
    t.start()
    return jsonify({'task_id': task_id})


@app.route('/api/addwatermark/task/<task_id>', methods=['GET'])
def addwatermark_task(task_id):
    task = addwm_tasks.get(task_id)
    if not task:
        return jsonify({'error': '任务不存在'}), 404
    return jsonify(task)


# ════════════════════════════════════════════════════════════
#  视频合并模块
# ════════════════════════════════════════════════════════════

merger_tasks = {}   # task_id -> task dict

@app.route('/merger')
def merger_page():
    return send_from_directory('static', 'merger.html')

def _build_intro_filter(text, duration, style, width, height, font_path):
    """生成 ffmpeg drawtext 滤镜，根据 style 返回不同风格的片头"""
    # 转义文字中的特殊字符
    safe_text = text.replace("'", "\\'").replace(":", "\\:").replace("\\", "\\\\")

    font_opt = f"fontfile='{font_path}':" if font_path else ""

    if style == 'gold':
        drawtext = (
            f"drawtext={font_opt}text='{safe_text}':"
            f"fontsize=52:fontcolor=#f5c518:"
            f"borderw=2:bordercolor=#7a6000:"
            f"x=(w-tw)/2:y=(h-th)/2:"
            f"fontstyle=italic"
        )
        bg = f"color=c=#0a0a0a:s={width}x{height}:d={duration}"
    elif style == 'cinema':
        drawtext = (
            f"drawtext={font_opt}text='{safe_text}':"
            f"fontsize=44:fontcolor=white@0.9:"
            f"borderw=1:bordercolor=black@0.4:"
            f"x=(w-tw)/2:y=(h-th)/2:"
            f"expansion=none"
        )
        # 上下加黑边 (电影信箱效果)
        bar_h = int(height * 0.12)
        bg = f"color=c=#1a0a00:s={width}x{height}:d={duration}"
        drawtext = (
            f"drawtext={font_opt}text='{safe_text}':"
            f"fontsize=42:fontcolor=white@0.92:"
            f"borderw=1:bordercolor=black@0.5:"
            f"x=(w-tw)/2:y=(h-th)/2,"
            f"drawbox=x=0:y=0:w={width}:h={bar_h}:color=black@1:t=fill,"
            f"drawbox=x=0:y={height-bar_h}:w={width}:h={bar_h}:color=black@1:t=fill"
        )
        bg = f"color=c=#1a0a00:s={width}x{height}:d={duration}"
    elif style == 'minimal':
        drawtext = (
            f"drawtext={font_opt}text='{safe_text}':"
            f"fontsize=46:fontcolor=#111111:"
            f"x=(w-tw)/2:y=(h-th)/2"
        )
        bg = f"color=c=#f0f0f0:s={width}x{height}:d={duration}"
    else:  # white (default)
        drawtext = (
            f"drawtext={font_opt}text='{safe_text}':"
            f"fontsize=52:fontcolor=white:"
            f"borderw=2:bordercolor=black@0.6:"
            f"x=(w-tw)/2:y=(h-th)/2"
        )
        bg = f"color=c=#111111:s={width}x{height}:d={duration}"

    return bg, drawtext


def _get_video_size(video_path):
    """用 ffmpeg 获取视频宽高和帧率"""
    import re
    cmd = [FFMPEG, '-i', video_path]
    result = subprocess.run(cmd, capture_output=True, errors='ignore')
    output = result.stderr
    m = re.search(r'(\d{2,5})x(\d{2,5})', output)
    w, h = (1920, 1080)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
    fps_m = re.search(r'(\d+(?:\.\d+)?) fps', output)
    fps = float(fps_m.group(1)) if fps_m else 25.0
    return w, h, fps


def _find_chinese_font():
    """找一个可用的中文字体"""
    candidates = [
        r'C:\Windows\Fonts\simhei.ttf',
        r'C:\Windows\Fonts\msyh.ttc',
        r'C:\Windows\Fonts\simsun.ttc',
    ]
    for p in candidates:
        if os.path.exists(p):
            # ffmpeg drawtext fontfile 格式：正斜杠 + 冒号前加双反斜杠
            return p.replace('\\', '/').replace(':', '\\\\:')
    return None


def _run_merger(task_id, videos, outro_path, style, intro_duration, output_dir):
    task = merger_tasks[task_id]
    task['status'] = 'running'
    logs = task['logs']
    progresses = task['progresses']

    font_path = _find_chinese_font()

    def log(msg):
        logs.append(msg)

    total = len(videos)
    log(f'共 {total} 个视频，开始处理...')

    for idx, item in enumerate(videos):
        video_path = item['path']
        title_text = item.get('title', '').strip()
        prog = progresses[idx]
        prog['status'] = 'running'

        try:
            log(f'\n[{idx+1}/{total}] {os.path.basename(video_path)}')

            # 确定输出路径
            if output_dir:
                os.makedirs(output_dir, exist_ok=True)
                base_name = os.path.splitext(os.path.basename(video_path))[0]
                out_path = os.path.join(output_dir, f"{base_name}_merged.mp4")
            else:
                base = os.path.splitext(video_path)[0]
                out_path = base + '_merged.mp4'

            # 获取视频尺寸
            w, h, fps = _get_video_size(video_path)
            log(f'  分辨率: {w}x{h}, fps: {fps}')
            prog['pct'] = 10

            # 决定要拼接的片段列表
            parts = []   # 临时文件路径列表
            tmp_files = []

            # 1. 生成片头
            if title_text:
                log(f'  生成片头: "{title_text}"')
                tmp_intro = os.path.join(tempfile.gettempdir(), f'intro_{task_id}_{idx}.mp4')
                tmp_files.append(tmp_intro)

                bg, drawtext = _build_intro_filter(title_text, intro_duration, style, w, h, font_path)

                intro_cmd = [
                    FFMPEG,
                    '-f', 'lavfi', '-i', bg,
                    '-f', 'lavfi', '-i', f'anullsrc=r=44100:cl=stereo:d={intro_duration}',
                    '-vf', drawtext,
                    '-c:v', 'libx264', '-crf', '18', '-preset', 'fast',
                    '-c:a', 'aac', '-shortest',
                    '-t', str(intro_duration),
                    tmp_intro, '-y'
                ]
                r = subprocess.run(intro_cmd, capture_output=True)
                if not os.path.exists(tmp_intro) or os.path.getsize(tmp_intro) < 1000:
                    raise RuntimeError(f'片头生成失败: {r.stderr.decode(errors="ignore")[-300:]}')
                parts.append(tmp_intro)
                log('  ✅ 片头生成完毕')
                prog['pct'] = 35
            else:
                prog['pct'] = 20

            # 2. 主视频（重新编码统一格式，保证拼接兼容）
            log('  处理主视频...')
            tmp_main = os.path.join(tempfile.gettempdir(), f'main_{task_id}_{idx}.mp4')
            tmp_files.append(tmp_main)

            main_cmd = [
                FFMPEG, '-i', video_path,
                '-vf', f'scale={w}:{h}',
                '-c:v', 'libx264', '-crf', '18', '-preset', 'fast',
                '-c:a', 'aac', '-ar', '44100', '-ac', '2',
                tmp_main, '-y'
            ]
            r = subprocess.run(main_cmd, capture_output=True)
            if not os.path.exists(tmp_main) or os.path.getsize(tmp_main) < 1000:
                raise RuntimeError(f'主视频处理失败: {r.stderr.decode(errors="ignore")[-300:]}')
            parts.append(tmp_main)
            prog['pct'] = 65

            # 3. 结尾视频
            if outro_path and os.path.exists(outro_path):
                log('  处理结尾视频...')
                tmp_outro = os.path.join(tempfile.gettempdir(), f'outro_{task_id}_{idx}.mp4')
                tmp_files.append(tmp_outro)

                outro_cmd = [
                    FFMPEG, '-i', outro_path,
                    '-vf', f'scale={w}:{h}',
                    '-c:v', 'libx264', '-crf', '18', '-preset', 'fast',
                    '-c:a', 'aac', '-ar', '44100', '-ac', '2',
                    tmp_outro, '-y'
                ]
                r = subprocess.run(outro_cmd, capture_output=True)
                if not os.path.exists(tmp_outro) or os.path.getsize(tmp_outro) < 1000:
                    log('  ⚠️ 结尾视频处理失败，跳过')
                else:
                    parts.append(tmp_outro)
            prog['pct'] = 80

            # 4. 拼接所有片段
            log(f'  拼接 {len(parts)} 个片段...')
            concat_list = os.path.join(tempfile.gettempdir(), f'concat_{task_id}_{idx}.txt')
            tmp_files.append(concat_list)

            with open(concat_list, 'w', encoding='utf-8') as f:
                for p in parts:
                    escaped = p.replace("'", "'\\''")
                    f.write(f"file '{escaped}'\n")

            concat_cmd = [
                FFMPEG,
                '-f', 'concat', '-safe', '0',
                '-i', concat_list,
                '-c', 'copy',
                out_path, '-y'
            ]
            r = subprocess.run(concat_cmd, capture_output=True)
            if not os.path.exists(out_path) or os.path.getsize(out_path) < 1000:
                raise RuntimeError(f'拼接失败: {r.stderr.decode(errors="ignore")[-300:]}')

            size_mb = os.path.getsize(out_path) / 1024 / 1024
            log(f'  ✅ 完成 → {out_path} ({size_mb:.1f}MB)')
            prog['pct'] = 100
            prog['status'] = 'done'

        except Exception as e:
            log(f'  ❌ 失败: {e}')
            prog['status'] = 'error'

        finally:
            # 清理临时文件
            for f in tmp_files:
                try:
                    if os.path.exists(f):
                        os.remove(f)
                except Exception:
                    pass

    done_count = sum(1 for p in progresses if p['status'] == 'done')
    error_count = sum(1 for p in progresses if p['status'] == 'error')
    log(f'\n全部处理完毕：{done_count} 成功，{error_count} 失败')
    task['status'] = 'done' if error_count == 0 else 'error'


@app.route('/api/merger/start', methods=['POST'])
def merger_start():
    data = request.get_json()
    if not data or not data.get('videos'):
        return jsonify({'error': '缺少参数'}), 400

    videos     = data['videos']          # [{path, title}, ...]
    outro_path = data.get('outro_path', '')
    style      = data.get('style', 'white')
    intro_dur  = float(data.get('intro_duration', 2))
    output_dir = data.get('output_dir', '')

    # 校验路径
    for v in videos:
        if not os.path.isfile(v.get('path', '')):
            return jsonify({'error': f'文件不存在: {v.get("path", "")}'}), 400

    task_id = str(uuid.uuid4())
    merger_tasks[task_id] = {
        'status': 'pending',
        'logs': [],
        'progresses': [{'pct': 0, 'status': 'pending'} for _ in videos]
    }

    t = threading.Thread(
        target=_run_merger,
        args=(task_id, videos, outro_path, style, intro_dur, output_dir),
        daemon=True
    )
    t.start()

    return jsonify({'task_id': task_id})


@app.route('/api/merger/task/<task_id>', methods=['GET'])
def merger_task(task_id):
    task = merger_tasks.get(task_id)
    if not task:
        return jsonify({'error': '任务不存在'}), 404
    return jsonify(task)



# ════════════════════════════════════════════════════════════
#  文字视频模块
# ════════════════════════════════════════════════════════════

tv_tasks    = {}
TEXTVIDEO_DIR = os.path.join(BASE_DIR, 'video_source')
LANDSCAPE_DIR = os.path.join(BASE_DIR, '风景素材库')
LANDSCAPE_IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.bmp')

_VIDEO_EXTS = ('.mp4', '.mov', '.mkv', '.webm')
_MUSIC_EXTS = ('.mp3', '.wav', '.aac', '.m4a')


@app.route('/api/textvideo/assets')
def textvideo_assets():
    # 优先用前端传来的目录，其次用默认目录
    custom_dir = request.args.get('dir', '').strip()
    scan_dir = custom_dir if custom_dir else TEXTVIDEO_DIR

    if not os.path.isdir(scan_dir):
        return jsonify({
            'ok': False,
            'error': f'目录不存在: {scan_dir}',
            'videos': [],
            'music': [],
            'dir': scan_dir,
        })

    videos, music = [], []
    for f in sorted(os.listdir(scan_dir)):
        fp = os.path.join(scan_dir, f)
        if not os.path.isfile(fp):
            continue
        fl = f.lower()
        if fl.endswith(_VIDEO_EXTS) and 'sample' not in fl and 'output' not in fl:
            videos.append({
                'name':  f,
                'label': f,
                'path':  fp,
            })
        elif fl.endswith(_MUSIC_EXTS):
            music.append({
                'name':  f,
                'label': f,
                'path':  fp,
            })
    return jsonify({
        'ok': True,
        'videos': videos,
        'music': music,
        'dir': scan_dir,
    })


def _run_textvideo(task_id, title, body_list, bg_video,
                   bg_music, music_start, out_dir):
    task = tv_tasks[task_id]
    task['status'] = 'running'
    logs = task['logs']

    def log(msg):
        logs.append(str(msg))

    try:
        from gen_text_video import generate_video
        out_path = generate_video(
            title=title,
            body_scenes=body_list,
            bg_video=bg_video,
            bg_music=bg_music if bg_music else None,
            music_start=float(music_start or 0),
            out_dir=out_dir,
            log_fn=log,
            ffmpeg_bin=FFMPEG,
        )
        task['status'] = 'done'
        task['output'] = out_path
        log(f'✅ 生成完成 → {out_path}')
    except ImportError:
        task['status'] = 'error'
        log('❌ 缺少依赖，请运行: pip install numpy pillow')
    except Exception as e:
        import traceback
        task['status'] = 'error'
        log(f'❌ {e}')
        log(traceback.format_exc())


@app.route('/api/textvideo/generate', methods=['POST'])
def textvideo_generate():
    data = request.get_json() or {}

    title       = data.get('title', '').strip()
    scripts     = data.get('scripts', [])   # 兼容旧格式
    scenes_raw  = data.get('scenes', [])    # 新格式 [{text, source}, ...]
    bg_video    = data.get('bg_video', '')
    bg_music    = data.get('bg_music', '')
    music_start = float(data.get('music_start', 0))
    out_dir     = data.get('out_dir', '').strip()

    if not title:
        return jsonify({'error': '请填写标题'}), 400
    if not scenes_raw and not scripts:
        return jsonify({'error': '请至少添加一条文案'}), 400
    if not bg_video or not os.path.isfile(bg_video):
        return jsonify({'error': f'背景视频不存在: {bg_video}'}), 400

    from gen_text_video import _split_by_comma
    body_scenes = []

    if scenes_raw:
        # 新格式：[{text, source}, ...]
        for sc in scenes_raw:
            text   = sc.get('text', '')
            source = sc.get('source', '')
            lines  = _split_by_comma(text)
            if lines:
                body_scenes.append({"lines": lines, "source": source})
    else:
        # 旧格式兼容：[str, ...]
        for s in scripts:
            lines = _split_by_comma(s)
            if lines:
                body_scenes.append({"lines": lines, "source": ""})

    from datetime import datetime
    today = datetime.now().strftime('%Y-%m-%d')

    if out_dir:
        # 用户指定了目录，在其下自动加日期子目录
        out_dir = os.path.join(out_dir, today)
    else:
        # 默认输出到下载目录/日期/文字视频
        out_dir = os.path.join(get_download_dir(), today, '文字视频')
    os.makedirs(out_dir, exist_ok=True)

    task_id = str(uuid.uuid4())
    tv_tasks[task_id] = {
        'status':  'pending',
        'logs':    [],
        'output':  '',
    }

    threading.Thread(
        target=_run_textvideo,
        args=(task_id, title, body_scenes, bg_video,
              bg_music, music_start, out_dir),
        daemon=True,
    ).start()

    return jsonify({'task_id': task_id})


@app.route('/api/textvideo/task/<task_id>')
def textvideo_task(task_id):
    task = tv_tasks.get(task_id)
    if not task:
        return jsonify({'error': '任务不存在'}), 404
    return jsonify(task)


@app.route('/api/voiced-video/add-voice', methods=['POST'])
def voiced_video_add_voice():
    """手动添加一个自定义音色到 voice_profiles.json"""
    from narrated_story import MODEL
    data = request.get_json() or {}
    name = str(data.get('name', '')).strip()
    vid  = str(data.get('voice_id', '')).strip()
    if not name or not vid:
        return jsonify({'error': '名称和 voice_id 不能为空'}), 400
    profile_path = os.path.join(BASE_DIR, 'voice_profiles.json')
    profiles = []
    if os.path.isfile(profile_path):
        try:
            with open(profile_path, encoding='utf-8') as f:
                profiles = json.load(f)
        except Exception:
            profiles = []
    # 避免重复
    if not any(p.get('voice_id') == vid for p in profiles):
        profiles.append({'name': name, 'voice_id': vid, 'model': MODEL, 'instruction': ''})
        with open(profile_path, 'w', encoding='utf-8') as f:
            json.dump(profiles, f, ensure_ascii=False, indent=2)
    return jsonify({'ok': True})


@app.route('/api/voiced-video/sync-voices', methods=['POST'])
def voiced_video_sync_voices():
    """从阿里云百炼 API 同步自定义音色到 voice_profiles.json"""
    import re as _re
    import requests as _req
    from narrated_story import get_api_key, WS_URL, MODEL

    data   = request.get_json() or {}
    key    = get_api_key(str(data.get('api_key', '')).strip())
    if not key:
        return jsonify({'error': '请先在 .env 配置 DASHSCOPE_API_KEY'}), 400

    # 先试标准 DashScope 端点，再试 workspace 端点
    endpoints = ['https://dashscope.aliyuncs.com/api/v1/services/audio/tts/customization']
    m = _re.search(r'wss?://([^.]+)\.cn-beijing\.maas\.aliyuncs\.com', WS_URL)
    if m:
        endpoints.append(f'https://{m.group(1)}.cn-beijing.maas.aliyuncs.com/api/v1/services/audio/tts/customization')

    result = None
    last_err = None
    for endpoint in endpoints:
        try:
            resp = _req.post(
                endpoint,
                headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'},
                json={'model': 'voice-enrollment', 'input': {
                    'action': 'list_voice', 'page_size': 100, 'page_index': 0}},
                timeout=20,
            )
            resp.raise_for_status()
            result = resp.json()
            break
        except Exception as e:
            last_err = e
    if result is None:
        return jsonify({'error': f'API 请求失败: {last_err}'}), 500

    voice_list = result.get('output', {}).get('voice_list', [])
    profiles = []
    for v in voice_list:
        if not isinstance(v, dict):
            continue
        vid   = v.get('voice_id', '').strip()
        if not vid:
            continue
        # 从 voice_id 提取显示名：去掉 target_model 前缀和末尾随机 ID
        parts = vid.split('-vd-')
        if len(parts) == 2:
            inner = parts[1].rsplit('-', 1)
            display_name = inner[0] if len(inner) == 2 else parts[1]
        else:
            display_name = vid
        profiles.append({
            'name':        display_name,
            'voice_id':    vid,
            'model':       MODEL,
            'instruction': v.get('voice_prompt', '')[:200],
        })

    profile_path = os.path.join(BASE_DIR, 'voice_profiles.json')
    with open(profile_path, 'w', encoding='utf-8') as f:
        json.dump(profiles, f, ensure_ascii=False, indent=2)

    return jsonify({'count': len(profiles), 'voices': [{'name': p['name'], 'voice_id': p['voice_id']} for p in profiles]})


@app.route('/api/voiced-video/assets')
def voiced_video_assets():
    from narrated_story import custom_voices
    directory = request.args.get('dir', '').strip() or TEXTVIDEO_DIR
    if not os.path.isdir(directory):
        return jsonify({'error': '素材目录不存在'}), 400
    files = [f for f in sorted(os.listdir(directory)) if os.path.isfile(os.path.join(directory, f))]
    styles = []
    if os.path.isdir(LANDSCAPE_DIR):
        for name in sorted(os.listdir(LANDSCAPE_DIR)):
            folder = os.path.join(LANDSCAPE_DIR, name)
            if os.path.isdir(folder):
                count = sum(1 for f in os.listdir(folder)
                            if f.lower().endswith(LANDSCAPE_IMAGE_EXTS) and os.path.isfile(os.path.join(folder, f)))
                if count:
                    styles.append({'name': name, 'count': count})
    return jsonify({'dir': directory, 'styles': styles, 'custom_voices': custom_voices(),
                    'images': [{'name': f, 'path': os.path.join(directory, f)} for f in files if f.lower().endswith(('.jpg', '.jpeg', '.png', '.webp', '.bmp'))],
                    'music': [{'name': f, 'path': os.path.join(directory, f)} for f in files if f.lower().endswith(_MUSIC_EXTS)]})


@app.route('/api/voiced-video/preview', methods=['POST'])
def voiced_video_preview():
    from io import BytesIO
    from narrated_story import synthesize_story, get_api_key, story_workdir, is_valid_voice, VOICES, VOICE, DEFAULT_INSTRUCTION
    from reading_input import parse_reading_input
    data = request.get_json() or {}
    if 'input' in data:
        try:
            text = parse_reading_input(data['input'])[0]['hook'][:100]
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
    else:
        text = str(data.get('text', '')).strip()[:100] or '生活不必着急，慢慢走，也能看到沿途的风景。'
    key = get_api_key(str(data.get('api_key', '')).strip())
    voice = data.get('voice', VOICE)
    instruction = str(data.get('instruction', '') or '').strip() or (DEFAULT_INSTRUCTION if voice in VOICES else None)
    if not is_valid_voice(voice):
        return jsonify({'error': '无效的配音音色'}), 400
    if not key:
        return jsonify({'error': '请在项目 .env 文件中填写 DASHSCOPE_API_KEY'}), 400
    try:
        with story_workdir() as directory:
            path = os.path.join(directory, 'preview.mp3')
            synthesize_story(text, key, path, instruction, voice)
            with open(path, 'rb') as audio:
                content = BytesIO(audio.read())
        return send_file(content, mimetype='audio/mpeg')
    except Exception as exc:
        return jsonify({'error': '试听失败：' + str(exc).replace(key, '[密钥已隐藏]')}), 502


@app.route('/api/voiced-video/covers/prepare', methods=['POST'])
def voiced_video_covers_prepare():
    from reading_input import parse_reading_input
    from cover_library import cover_path
    try:
        stories = parse_reading_input((request.get_json() or {}).get('input'))
        return jsonify({'covers': [{'source': s['source'], 'saved': cover_path(s['source']).is_file()}
                                   for s in stories]})
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400


@app.route('/api/voiced-video/covers/search', methods=['POST'])
def voiced_video_covers_search():
    from cover_library import search
    try:
        return jsonify({'candidates': search((request.get_json() or {}).get('source'))})
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except Exception:
        return jsonify({'error': '封面搜索失败，请稍后重试或上传本地封面'}), 502


@app.route('/api/voiced-video/covers/select', methods=['POST'])
def voiced_video_covers_select():
    from cover_library import save_candidate
    data = request.get_json() or {}
    try:
        save_candidate(data.get('source'), data.get('token'))
        return jsonify({'ok': True})
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except Exception:
        return jsonify({'error': '封面下载失败，请重新选择或上传本地封面'}), 502


@app.route('/api/voiced-video/covers/upload', methods=['POST'])
def voiced_video_covers_upload():
    from cover_library import MAX_BYTES, save_image
    try:
        image = request.files.get('image')
        if not image:
            raise ValueError('请选择封面图片')
        save_image(request.form.get('source'), image.stream.read(MAX_BYTES + 1))
        return jsonify({'ok': True})
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400


@app.route('/api/voiced-video/covers/image')
def voiced_video_covers_image():
    from cover_library import cover_path
    try:
        path = cover_path(request.args.get('source'))
        if not path.is_file():
            return jsonify({'error': '封面不存在'}), 404
        return send_file(path, mimetype='image/jpeg', max_age=0)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400


@app.route('/api/voiced-video/generate', methods=['POST'])
def voiced_video_generate():
    from narrated_story import generate_story, get_api_key, is_valid_voice, VOICES, VOICE, DEFAULT_INSTRUCTION
    from reading_input import parse_reading_input
    data = request.get_json() or {}
    try:
        stories = parse_reading_input(data.get('input', data.get('entries')))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    image_path, music = data.get('image', ''), data.get('music', '')
    key = get_api_key(str(data.get('api_key', '')).strip())
    voice = data.get('voice', VOICE)
    instruction = str(data.get('instruction', '') or '').strip() or (DEFAULT_INSTRUCTION if voice in VOICES else None)
    auto_images = data.get('auto_images', False) is True
    style = str(data.get('landscape_style', '')).strip()
    text_color = data.get('text_color', 'gold')
    if not key:
        return jsonify({'error': '请在项目 .env 文件中填写 DASHSCOPE_API_KEY'}), 400
    if not is_valid_voice(voice):
        return jsonify({'error': '无效的配音音色'}), 400
    if text_color not in ('white', 'gold'):
        return jsonify({'error': '无效的文字颜色'}), 400
    landscape_images = []
    if not style:
        return jsonify({'error': '请选择风景风格'}), 400
    if style:
        library_root = os.path.realpath(LANDSCAPE_DIR)
        folder = os.path.realpath(os.path.join(library_root, style))
        if (os.path.dirname(folder) != library_root or not os.path.isdir(folder)):
            return jsonify({'error': '请选择有效的风景风格'}), 400
        landscape_images = [os.path.join(folder, f) for f in sorted(os.listdir(folder))
                            if f.lower().endswith(LANDSCAPE_IMAGE_EXTS) and os.path.isfile(os.path.join(folder, f))]
        if not landscape_images:
            return jsonify({'error': '该风景风格中没有图片'}), 400
    elif not auto_images and (not os.path.isfile(image_path) or not image_path.lower().endswith(LANDSCAPE_IMAGE_EXTS)):
        return jsonify({'error': '请选择有效的背景图片'}), 400
    if music and (not os.path.isfile(music) or not music.lower().endswith(_MUSIC_EXTS)):
        return jsonify({'error': '背景音乐文件不存在'}), 400
    from cover_library import cover_path
    transition = os.path.join(TEXTVIDEO_DIR, '书籍封面转场.mp4')
    if not os.path.isfile(transition):
        return jsonify({'error': '找不到书籍封面转场视频'}), 400
    try:
        for story in stories:
            story['cover'] = str(cover_path(story['source']))
            if not os.path.isfile(story['cover']):
                return jsonify({'error': f'请先为 {story["source"]} 选择封面'}), 400
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    out_dir = data.get('out_dir', '').strip() or os.path.join(get_download_dir(), '配音文字视频')
    task_id = str(uuid.uuid4())
    task = tv_tasks[task_id] = {'status': 'pending', 'logs': [], 'output': '', 'outputs': []}

    def run():
        task['status'] = 'running'
        try:
            for index, story in enumerate(stories, 1):
                task['logs'].append(f'🎬 正在生成第 {index}/{len(stories)} 条：{story["source"]}')
                text = story['hook'] + '\n' + story['content']
                task['output'] = generate_story(text, key, image_path, music, out_dir, FFMPEG,
                                                auto_images=auto_images, color=text_color,
                                                instruction=instruction, voice=voice, log=task['logs'].append,
                                                landscape_images=landscape_images, source=story['source'],
                                                display_title='\n'.join(filter(None, (story['source'], story['author']))),
                                                line_subtitles=True, hook_length=len(story['hook']),
                                                cover=story['cover'], transition=transition)
                task['outputs'].append(task['output'])
                task['logs'].append('✅ 生成完成：' + task['output'])
            task['status'] = 'done'
        except Exception as exc:
            task['logs'].append('❌ ' + str(exc).replace(key, '[密钥已隐藏]'))
            task['status'] = 'error'
    threading.Thread(target=run, daemon=True).start()
    return jsonify({'task_id': task_id})


if __name__ == '__main__':
    print(f"yt-dlp 路径: {YT_DLP}")
    print(f"下载目录: {get_download_dir()}")
    print("启动服务: http://127.0.0.1:5000")
    print("📁 监听文件变化，修改代码后自动重启...")
    app.run(debug=False, host='127.0.0.1', port=5000, use_reloader=True, reloader_type='stat')
