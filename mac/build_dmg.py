#!/usr/bin/env python3
"""Packs dist/Hydra Torrent.app (mac/build_app.py) into dist/HydraTorrent-mac.dmg:
open it, drag Hydra into Applications.

The name has no version in it, so the website can always link to the newest."""
import os
import subprocess
import sys

import dmgbuild

import signing

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, 'dist', 'Hydra Torrent.app')
DMG = os.path.join(ROOT, 'dist', 'HydraTorrent-mac.dmg')

if __name__ == '__main__':
    if not os.path.isdir(APP):
        sys.exit('Run mac/build_app.py first')
    dmgbuild.build_dmg(DMG, 'Hydra Torrent', settings={
        'files': [APP],
        'symlinks': {'Applications': '/Applications'},
        'icon': os.path.join(ROOT, 'mac', 'Hydra.icns'),
        'background': os.path.join(ROOT, 'mac', 'dmg.png'),      # and dmg@2x.png beside it
        'window_rect': ((200, 160), (640, 448)),                # 420 and Finder's title bar
        'icon_locations': {'Hydra Torrent.app': (165, 205), 'Applications': (475, 205)},
        'icon_size': 128, 'text_size': 13, 'default_view': 'icon-view',
        'show_toolbar': False, 'show_sidebar': False, 'show_status_bar': False,
        'show_tab_view': False, 'show_pathbar': False,
        'format': 'ULMO',                                       # smallest, macOS 10.15+
        'filesystem': 'HFS+',
    })
    subprocess.run(['hdiutil', 'verify', '-quiet', DMG], check=True)
    signing.sign(DMG)
    signing.notarize(DMG, DMG)
    print(DMG, f'{os.path.getsize(DMG) / 1e6:.1f} MB')
