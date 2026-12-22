"""Build a fresh stack-of-covers interlude from the local cover library."""
import math
import random
import subprocess
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageOps

ROOT = Path(__file__).resolve().parent / '封面转场样片' / '素材封面'
STYLES = ('stack', 'ripple', 'slide')


def select_covers(directory=ROOT, source='', count=12, rng=None):
    """Pick other works without repeating them; the current cover is added later."""
    directory = Path(directory)
    title = str(source).strip().strip('《》〈〉「」『』 ')
    candidates = sorted(p for p in directory.glob('*.jpg')
                        if p.is_file() and (not title or p.stem.partition('_')[2] != title))
    if not candidates:
        raise ValueError('封面转场素材不足：请先将封面放入封面转场样片/素材封面')
    return (rng or random.SystemRandom()).sample(candidates, min(count, len(candidates)))


def render_transition(paths, output, ffmpeg, width=720, height=960, fps=30, style='stack'):
    """Render a cover montage; the current book is overlaid by the caller."""
    if not paths:
        raise ValueError('没有可用于转场的封面')
    if style not in STYLES:
        raise ValueError(f'不支持的封面转场效果: {style}')
    with Image.open(paths[0]) as source:
        background = ImageOps.fit(ImageOps.exif_transpose(source).convert('RGB'), (width, height))
    background = background.filter(ImageFilter.GaussianBlur(40))
    background = Image.blend(background, Image.new('RGB', (width, height), (12, 19, 28)), .77).convert('RGBA')
    angles = [-3, 3, -2, 3, -3, 2, -3, 3, -2, 3, -3, 2]
    positions = [(-16,-6), (14,6), (-9,5), (16,-4), (-15,2), (7,-6),
                 (-12,4), (13,-3), (-8,5), (15,2), (-14,-2), (6,3)]
    cards = []
    for index, path in enumerate(paths):
        with Image.open(path) as original:
            original = ImageOps.exif_transpose(original).convert('RGB')
            cover = ImageOps.contain(original, (580, 800), Image.Resampling.LANCZOS)
        card = Image.new('RGBA', (cover.width + 8, cover.height + 8), (248, 246, 238, 255))
        card.alpha_composite(cover.convert('RGBA'), (4, 4))
        pad = 24
        layer = Image.new('RGBA', (card.width + pad * 2, card.height + pad * 2))
        shadow = Image.new('RGBA', layer.size)
        ImageDraw.Draw(shadow).rounded_rectangle((pad + 2, pad + 7, pad + card.width + 2,
                                                  pad + card.height + 7), radius=4, fill=(0, 0, 0, 180))
        layer = Image.alpha_composite(layer, shadow.filter(ImageFilter.GaussianBlur(9)))
        layer.alpha_composite(card, (pad, pad))
        cards.append(layer.rotate(angles[index % len(angles)], resample=Image.Resampling.BICUBIC, expand=True))
    if style == 'slide':
        # A continuous strip keeps the covers moving together, as in the reference.
        carousel_cards = []
        for card in cards:
            card = card.copy()
            card.thumbnail((round(width * .42), round(height * .67)), Image.Resampling.LANCZOS)
            carousel_cards.append(card)
    command = [str(ffmpeg), '-y', '-loglevel', 'error', '-f', 'rawvideo', '-pix_fmt', 'bgr24',
               '-s', f'{width}x{height}', '-r', str(fps), '-i', '-', '-an', '-c:v', 'libx264',
               '-preset', 'veryfast', '-crf', '18', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', str(output)]
    process = subprocess.Popen(command, stdin=subprocess.PIPE)
    try:
        per_cover = fps * {'stack': .15, 'ripple': .65, 'slide': .52}[style]
        montage_frames = round(len(cards) * per_cover)
        for frame in range(montage_frames + 24):
            if style == 'slide':
                image = background.copy()
                # Start and end gently while retaining a continuous motion in between.
                t = min(1.0, frame / max(1, montage_frames - round(fps * .35)))
                eased = t * t * (3 - 2 * t)
                spacing = width * .40
                center = eased * (len(cards) - 1) * spacing
                for j, card in enumerate(carousel_cards):
                    x = round(width / 2 + j * spacing - center - card.width / 2)
                    y = (height - card.height) // 2
                    if -card.width < x < width:
                        image.alpha_composite(card, (x, y))
                process.stdin.write(cv2.cvtColor(np.asarray(image.convert('RGB')), cv2.COLOR_RGB2BGR).tobytes())
                continue
            index = min(int(frame / per_cover), len(cards) - 1)
            entering = frame - math.ceil(index * per_cover) if frame < montage_frames else per_cover
            progress = min(1.0, max(0.0, entering / max(1, per_cover * .8)))
            progress = progress * progress * (3 - 2 * progress)
            image = background.copy()
            for j in range(max(0, index - 4), index + 1):
                depth = index - j if style == 'stack' else 0
                dx, dy = positions[j % len(positions)] if style == 'stack' else (0, 0)
                x = (width - cards[j].width) // 2 + dx - depth * 5
                y = (height - cards[j].height) // 2 + dy - depth * 4
                if j == index and style == 'stack' and entering < 5:
                    remaining = (5 - entering) / 5
                    x += round(45 * remaining * remaining)
                    y -= round(15 * remaining * remaining)
                if j == index and style == 'ripple' and progress < 1:
                    card = cards[j].copy()
                    mask = Image.new('L', card.size)
                    radius = math.hypot(*card.size) * progress / 2
                    cx, cy = card.width / 2, card.height / 2
                    ImageDraw.Draw(mask).ellipse((cx-radius, cy-radius, cx+radius, cy+radius), fill=255)
                    mask = mask.filter(ImageFilter.GaussianBlur(max(1, width / 35)))
                    card.putalpha(Image.fromarray(cv2.multiply(np.asarray(card.getchannel('A')), np.asarray(mask), scale=1/255)))
                    image.alpha_composite(card, (x, y))
                else:
                    image.alpha_composite(cards[j], (x, y))
            process.stdin.write(cv2.cvtColor(np.asarray(image.convert('RGB')), cv2.COLOR_RGB2BGR).tobytes())
    finally:
        process.stdin.close()
    if process.wait():
        raise RuntimeError('封面转场编码失败')
