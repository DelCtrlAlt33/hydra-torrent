"""Draws the picture behind the icons in the Mac download, from the world map in
the app itself.

    pip install Pillow && python mac/make_dmg_art.py

Light on purpose: Finder writes the names under the icons in black."""
import json
import os
import re

from PIL import Image, ImageDraw, ImageFilter

HERE = os.path.dirname(os.path.abspath(__file__))
W, H = 640, 420
APP_X, FOLDER_X, ICON_Y = 165, 475, 205          # the same in build_dmg.py
SCALE = 4


def land():
    with open(os.path.join(HERE, '..', 'static', 'index.html'), encoding='utf-8') as f:
        return json.loads(re.search(r'^const WORLD_COUNTRIES = (\[.*\]);', f.read(), re.M).group(1))


def rings(shape):
    """Every list of [lon, lat] points, however deep"""
    if shape and isinstance(shape[0], (int, float)):
        return
    if shape and isinstance(shape[0], list) and shape[0] and isinstance(shape[0][0], (int, float)):
        yield shape
        return
    for s in shape:
        yield from rings(s)


def draw():
    w, h = W * SCALE, H * SCALE
    img = Image.new('RGB', (w, h))
    d = ImageDraw.Draw(img)
    for y in range(h):
        t = y / h
        d.line([(0, y), (w, y)], fill=tuple(round(a + (b - a) * t) for a, b in zip((247, 250, 247), (222, 233, 224))))
    k = w / 330
    for ring in rings(land()):
        pts = [((lon + 165) * k, h * 0.60 - lat * k * 1.12) for lon, lat in ring]
        # A country that crosses the date line has points at both edges.
        if max(x for x, _ in pts) - min(x for x, _ in pts) < w * 0.8:
            d.line(pts, fill=(176, 205, 182), width=3)
    # A soft clearing behind each icon, and the arrow between them
    glow = Image.new('L', (w, h), 0)
    g = ImageDraw.Draw(glow)
    for x in (APP_X, FOLDER_X):
        g.ellipse([(x - 92) * SCALE, (ICON_Y - 85) * SCALE, (x + 92) * SCALE, (ICON_Y + 99) * SCALE], fill=235)
    g.rounded_rectangle([(APP_X + 60) * SCALE, (ICON_Y - 40) * SCALE, (FOLDER_X - 60) * SCALE, (ICON_Y + 40) * SCALE], 60, fill=200)
    glow = glow.filter(ImageFilter.GaussianBlur(22 * SCALE))
    img.paste(Image.new('RGB', (w, h), (240, 246, 241)), (0, 0), glow)
    d = ImageDraw.Draw(img)
    y, a, b, green = ICON_Y * SCALE, (APP_X + 96) * SCALE, (FOLDER_X - 98) * SCALE, (38, 140, 66)
    t = 3 * SCALE
    d.line([(a, y), (b, y)], fill=green, width=2 * t)
    d.line([(b - 15 * SCALE, y - 15 * SCALE), (b, y), (b - 15 * SCALE, y + 15 * SCALE)], fill=green, width=2 * t, joint='curve')
    for x, yy in ((a, y), (b, y), (b - 15 * SCALE, y - 15 * SCALE), (b - 15 * SCALE, y + 15 * SCALE)):
        d.ellipse([x - t, yy - t, x + t, yy + t], fill=green)
    return img


if __name__ == '__main__':
    big = draw()
    big.resize((W, H), Image.LANCZOS).save(os.path.join(HERE, 'dmg.png'), dpi=(72, 72))
    big.resize((W * 2, H * 2), Image.LANCZOS).save(os.path.join(HERE, 'dmg@2x.png'), dpi=(144, 144))
