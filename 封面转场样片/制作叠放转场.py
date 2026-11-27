"""Render a reusable stack-of-book-covers transition without narration."""
from pathlib import Path
from PIL import Image, ImageOps, ImageFilter, ImageDraw
import math
import cv2
import numpy as np
import subprocess

root = Path(__file__).resolve().parent
ffmpeg = str(root.parent / 'ffmpeg.exe')
w, h, fps = 720, 960, 30
names = ['cover_1_2.jpg','extra_0_1.jpg','cover_2_0.jpg','extra_1_0.jpg',
         'extra_2_1.jpg','cover_3_0.jpg','extra_3_3.jpg','extra_4_0.jpg',
         'cover_4_0.jpg','extra_5_1.jpg','extra_6_2.jpg','extra_7_1.jpg']
# Keep the stage consistent while the covers pile up.
source = Image.open(root / '封面' / names[0]).convert('RGB')
background = ImageOps.fit(source, (w, h)).filter(ImageFilter.GaussianBlur(40))
background = Image.blend(background, Image.new('RGB', (w,h), (12,19,28)), .77).convert('RGBA')
angles = [-3, 3, -2, 3, -3, 2, -3, 3, -2, 3, -3, 2]
positions = [(-16,-6),(14,6),(-9,5),(16,-4),(-15,2),(7,-6),
             (-12,4),(13,-3),(-8,5),(15,2),(-14,-2),(6,3)]
cards = []
for i,name in enumerate(names):
    cover = Image.open(root / '封面' / name).convert('RGB')
    cover = ImageOps.contain(cover, (580, 800), Image.Resampling.LANCZOS)
    card = Image.new('RGBA',(cover.width+8,cover.height+8),(248,246,238,255))
    card.alpha_composite(cover.convert('RGBA'),(4,4))
    # Render shadow into the card itself before rotating, so it follows the cover.
    pad=24
    layer=Image.new('RGBA',(card.width+pad*2,card.height+pad*2))
    shadow=Image.new('RGBA',layer.size)
    ImageDraw.Draw(shadow).rounded_rectangle((pad+2,pad+7,pad+card.width+2,pad+card.height+7),radius=4,fill=(0,0,0,180))
    layer=Image.alpha_composite(layer,shadow.filter(ImageFilter.GaussianBlur(9)))
    layer.alpha_composite(card,(pad,pad))
    cards.append(layer.rotate(angles[i],resample=Image.Resampling.BICUBIC,expand=True))

output=root/'书籍封面_大画面叠放_0.25秒.mp4'
command=[ffmpeg,'-y','-loglevel','error','-f','rawvideo','-pix_fmt','bgr24','-s',f'{w}x{h}',
         '-r',str(fps),'-i','-','-an','-c:v','libx264','-preset','veryfast','-crf','18',
         '-pix_fmt','yuv420p','-movflags','+faststart',str(output)]
proc=subprocess.Popen(command,stdin=subprocess.PIPE)
try:
    # 0.25 秒在 30 fps 下为 7.5 帧；交替使用 7、8 帧保证平均节奏准确。
    frames_per_cover = fps * .25
    montage_frames = round(len(cards) * frames_per_cover)
    for frame in range(montage_frames+24):
        index=min(int(frame / frames_per_cover),len(cards)-1)
        entering=frame-math.ceil(index*frames_per_cover) if frame<montage_frames else 5
        image=background.copy()
        first=max(0,index-4)
        for j in range(first,index+1):
            depth=index-j
            dx,dy=positions[j]
            x=(w-cards[j].width)//2+dx-depth*5
            y=(h-cards[j].height)//2+dy-depth*4
            if j==index and entering<5:
                remaining=(5-entering)/5
                x+=round(45*remaining*remaining)
                y-=round(15*remaining*remaining)
            image.alpha_composite(cards[j],(x,y))
        frame_bgr=cv2.cvtColor(np.asarray(image.convert('RGB')),cv2.COLOR_RGB2BGR)
        proc.stdin.write(frame_bgr.tobytes())
finally:
    proc.stdin.close()
if proc.wait():
    raise RuntimeError('封面转场编码失败')
print(output)
