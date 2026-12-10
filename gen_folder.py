"""批量生成风景配音视频，传入文件夹路径即可"""
import os, sys, re, json

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FFMPEG   = os.path.join(BASE_DIR, 'ffmpeg.exe')

FOLDER    = sys.argv[1] if len(sys.argv) > 1 else os.path.join(BASE_DIR, '风景素材库', '12_碧绿高原')
MUSIC_ARG = sys.argv[2] if len(sys.argv) > 2 else None

# ── 读取文案 ───────────────────────────────────────────────
raw = open(os.path.join(FOLDER, '文案.txt'), encoding='utf-8-sig').read()
raw = re.split(r'\n图片来源', raw)[0].strip()
raw = raw[raw.find('【'):]

sys.path.insert(0, BASE_DIR)
from reading_input import parse_reading_input
story = parse_reading_input(raw)[0]

# ── 素材 ──────────────────────────────────────────────────
image_exts = ('.jpg', '.jpeg', '.png', '.webp')
music_exts = ('.mp3', '.wav', '.aac', '.m4a')

landscape_images = sorted([
    os.path.join(FOLDER, f) for f in os.listdir(FOLDER)
    if f.lower().endswith(image_exts) and not f.startswith('封面')
])
music = MUSIC_ARG or next((os.path.join(FOLDER, f) for f in os.listdir(FOLDER) if f.lower().endswith(music_exts)), None)
cover      = os.path.join(FOLDER, '封面.jpg') if os.path.exists(os.path.join(FOLDER, '封面.jpg')) else None
transition = os.path.join(BASE_DIR, 'video_source', '书籍封面转场.mp4')
if not os.path.isfile(transition):
    transition = None

# ── API Key & 音色 ─────────────────────────────────────────
api_key = ''
for line in open(os.path.join(BASE_DIR, '.env'), encoding='utf-8'):
    if line.startswith('DASHSCOPE_API_KEY'):
        api_key = line.split('=', 1)[1].strip(); break

voice = 'longanlingxin_v3.1'
vp_path = os.path.join(BASE_DIR, 'voice_profiles.json')
if os.path.isfile(vp_path):
    profiles = json.load(open(vp_path, encoding='utf-8'))
    if profiles:
        voice = profiles[0]['voice_id']
        print(f"音色: {profiles[0]['name']}")

print(f"出处: {story['source']}  |  风景图: {len(landscape_images)}张  |  音乐: {os.path.basename(music) if music else '无'}")

# ── 生成 ──────────────────────────────────────────────────
from narrated_story import generate_story

out_path = generate_story(
    text             = story['hook'] + '\n' + story['content'],
    api_key          = api_key,
    image            = cover,
    music            = music,
    out_dir          = FOLDER,
    ffmpeg           = FFMPEG,
    auto_images      = True,
    landscape_images = landscape_images,
    source           = story['source'],
    cover            = cover,
    transition       = transition,
    voice            = voice,
    instruction      = '',
    color            = 'gold',
    hook_length      = len(story['hook']),
    log              = print,
)
print(f"\n✅ {out_path}")
