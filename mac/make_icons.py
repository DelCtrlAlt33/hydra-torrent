"""Draws the Mac app's icon and its menu bar picture from image8.jpg.

    pip install Pillow numpy && python mac/make_icons.py

The results (Hydra.icns, menubar.png, menubar@2x.png) are in git, so this only
has to run again when the artwork changes."""
import os

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

HERE = os.path.dirname(os.path.abspath(__file__))
art = Image.open(os.path.join(HERE, '..', 'image8.jpg')).convert('RGB')


def app_icon() -> Image.Image:
    """Apple's shape: an 824 px rounded square in the middle of 1024."""
    body, big = 824, 824 * 4
    pic = art.crop((73, 255, 759, 941)).resize((body, body), Image.LANCZOS)
    mask = Image.new('L', (big, big), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, big - 1, big - 1], radius=185 * 4, fill=255)
    mask = mask.resize((body, body), Image.LANCZOS)
    out = Image.new('RGBA', (1024, 1024), (0, 0, 0, 0))
    shadow = Image.new('L', (1024, 1024), 0)
    shadow.paste(mask.point(lambda v: v * 80 // 255), (100, 112))
    out.putalpha(shadow.filter(ImageFilter.GaussianBlur(10)))
    out.paste(pic, (100, 100), mask)
    return out


def menu_bar(height: int) -> Image.Image:
    """Black on clear, which macOS recolours for a light or dark menu bar. The
    head only, with the eye and mouth left open: the whole body is a smudge at
    this size."""
    box = (130, 310, 700, 740)
    grey = np.asarray(art.crop(box).convert('L')).astype(float)
    solid = np.clip((grey - 78) / 14, 0, 1)          # the dark lines and background drop out
    solid[335:, 170:] = 0                            # bits of neck under the jaw
    img = Image.fromarray((solid * 255).astype('uint8'))
    img = img.filter(ImageFilter.MedianFilter(7))
    w = round(height * img.width / img.height)
    alpha = img.resize((w, height), Image.LANCZOS)
    out = Image.new('RGBA', (w, height), (0, 0, 0, 0))
    out.putalpha(alpha)
    return out


if __name__ == '__main__':
    app_icon().save(os.path.join(HERE, 'Hydra.icns'))
    menu_bar(17).save(os.path.join(HERE, 'menubar.png'))
    menu_bar(34).save(os.path.join(HERE, 'menubar@2x.png'))
