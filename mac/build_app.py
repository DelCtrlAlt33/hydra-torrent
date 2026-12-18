#!/usr/bin/env python3
"""Builds dist/Hydra Torrent.app. On a Mac, with a clean Python 3.12:

    pip install -r requirements-mac.txt
    python mac/build_app.py

Apple silicon and macOS 14 or newer, because that is what the libtorrent
wheel is built for. Without our certificate (mac/signing.py) the result is signed
"ad hoc": it runs on the Mac that built it, and other Macs refuse it."""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

if __name__ == '__main__':
    import fetch_geoip
    import signing
    fetch_geoip.fetch()
    subprocess.run([sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', 'mac/Hydra.spec'], check=True)
    app = 'dist/Hydra Torrent.app'
    subprocess.run(['codesign', '--verify', '--deep', '--strict', app], check=True)
    if signing.NOTARY_KEY:
        subprocess.run(['ditto', '-c', '-k', '--keepParent', app, 'dist/app.zip'], check=True)
        signing.notarize('dist/app.zip', app)
        os.remove('dist/app.zip')
    subprocess.run(['du', '-sh', app], check=True)
