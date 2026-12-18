#!/usr/bin/env python3
"""Installs Hydra from its download the way a person does: opens it, drags the
app onto Applications with the mouse, throws the download away, starts Hydra.

    python mac/build_app.py && python mac/build_dmg.py && python tests/mac/dmg_test.py

For a throwaway Mac."""
import os
import shutil
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app_test as A
from app_test import APP, SHOTS, api, check, sh, shot, until, window

DMG = os.path.join(A.ROOT, 'dist', 'HydraTorrent-mac.dmg')
VOLUME = '/Volumes/Hydra Torrent'
APPROVED = '--approved' in sys.argv       # signed, notarized and stapled: what a visitor gets


def finder():
    return window('Finder')


def slow_drag(x, y, to_x, to_y):
    """Finder only picks an icon up after a moment"""
    import Quartz as Q
    A.mouse(Q.kCGEventMouseMoved, x, y)
    A.mouse(Q.kCGEventLeftMouseDown, x, y)
    time.sleep(0.6)
    for n in range(1, 31):
        A.mouse(Q.kCGEventLeftMouseDragged, x + (to_x - x) * n / 30, y + (to_y - y) * n / 30)
    time.sleep(1)
    A.mouse(Q.kCGEventLeftMouseUp, to_x, to_y)


def dark(on):
    A.osa(f'tell application "System Events" to tell appearance preferences to set dark mode to {str(on).lower()}')
    time.sleep(2)


if __name__ == '__main__':
    for d in (SHOTS, APP):
        shutil.rmtree(d, ignore_errors=True)
    os.makedirs(SHOTS)
    print(os.path.getsize(DMG), sh('hdiutil', 'imageinfo', '-format', DMG))
    try:
        if APPROVED:
            # the mark a browser leaves, which is what makes macOS check it
            subprocess.run(['xattr', '-w', 'com.apple.quarantine', f'0083;{int(time.time()):x};Safari;{uuid.uuid4()}', DMG], check=True)
            check("Apple's approval is attached to the download", 'worked' in sh('xcrun', 'stapler', 'validate', DMG))
        sh('open', DMG)
        check('opening the download shows a window', until(finder, True, 40))
        time.sleep(4)
        x, y, w, h = finder()
        check('at the size of its picture', (w, h) == (640, 448), str((x, y, w, h)))
        shot('dmg')
        dark(True)
        shot('dmg-dark')
        dark(False)
        top = y + h - 420
        slow_drag(x + 165, top + 205, x + 475, top + 205)
        check('dragging Hydra onto Applications installs it',
              until(lambda: os.path.isdir(APP + '/Contents/MacOS'), True, 30))
        until(lambda: sh('diff', '-rq', VOLUME + '/Hydra Torrent.app', APP), False, 40, 2)
        check('every file arrived', not sh('diff', '-rq', VOLUME + '/Hydra Torrent.app', APP).strip())
        shot('installed')
        sh('hdiutil', 'detach', VOLUME)
        check('the signature survived', sh('codesign', '--verify', '--deep', '--strict', APP) == '')
        if APPROVED:
            print('mark on the installed app:', sh('xattr', '-p', 'com.apple.quarantine', APP).strip())
            # The download's own approval stays behind with the download: a Mac
            # offline at first open only has what is fixed to the app itself.
            check("Apple's approval is attached to the app too",
                  'worked' in sh('xcrun', 'stapler', 'validate', APP))
        subprocess.Popen(['open', APP])
        if APPROVED:
            time.sleep(12)
            shot('first-open')
            print('macOS asks:', A.osa('tell application "System Events" to tell process "CoreServicesUIAgent" to get value of static texts of window 1'))
            print(A.osa('tell application "System Events" to tell process "CoreServicesUIAgent" to click button "Open" of window 1'))
        check('Hydra starts without the download', until(window, True, 90))
        time.sleep(4)
        check('and works', api('/status').get('running') is True)
        shot('running')
        sh('osascript', '-e', 'tell application "Hydra Torrent" to quit')
        until(A.pids, False, 20)
        # What a visitor's Mac says about it. Until it is signed and notarized: no.
        for what, args in (('app', ('execute', '-vv', APP)),
                           ('download', ('open', '--context', 'context:primary-signature', '-vv', DMG))):
            r = subprocess.run(['spctl', '--assess', '--type', *args], capture_output=True, text=True)
            says = (r.stdout + r.stderr).strip()      # it answers on stderr
            print(f'Gatekeeper on the {what}:', says)
            if APPROVED:
                check(f'macOS accepts the {what}', ': accepted' in says and 'Notarized Developer ID' in says, says)
    except Exception as e:
        import traceback
        traceback.print_exc()
        shot('stopped-here')
        check('the test ran to the end', False, repr(e))
    print(f'{sum(A.results)} of {len(A.results)} checks passed')
    sys.exit(0 if all(A.results) else 1)
