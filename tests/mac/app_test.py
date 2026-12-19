#!/usr/bin/env python3
"""Uses the built Mac app like a person would: real mouse and keyboard events,
and what macOS itself says about its windows. Screenshots go to ./shots.

    python mac/build_app.py && python tests/mac/app_test.py

For a throwaway Mac (GitHub's): it clicks on the screen, and it starts with no
Hydra settings and leaves some behind."""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

import AppKit
import Quartz

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BUILT = os.path.join(ROOT, 'dist', 'Hydra Torrent.app')
APP = '/Applications/Hydra Torrent.app'
NAME = 'Hydra Torrent'
DATA = os.path.expanduser('~/Library/Application Support/HydraTorrent')
SHOTS = os.path.join(ROOT, 'shots')
results = []


def check(name, ok, note=''):
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {note}", flush=True)
    return ok


def sh(*cmd, timeout=30):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.stdout.strip() + (('\n' + r.stderr.strip()) if r.returncode else '')


def shot(name):
    subprocess.run(['screencapture', '-x', os.path.join(SHOTS, f'{len(os.listdir(SHOTS)):02d}-{name}.png')])


def pids():
    return [int(p) for p in sh('pgrep', '-f', 'Contents/MacOS/Hydra Torrent').split() if p.isdigit()]


def window(owner=NAME):
    """(x, y, w, h) of Hydra's window on the screen, or None."""
    for w in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, 0):
        if w.get('kCGWindowOwnerName') == owner and w.get('kCGWindowLayer') == 0:
            b = w['kCGWindowBounds']
            if b['Width'] > 400:
                return tuple(int(b[k]) for k in ('X', 'Y', 'Width', 'Height'))
    return None


def until(what, wanted=True, seconds=15, gap=0.1):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if bool(what()) == wanted:
            return True
        time.sleep(gap)
    return False


def mouse(kind, x, y, clicks=1):
    e = Quartz.CGEventCreateMouseEvent(None, kind, (x, y), Quartz.kCGMouseButtonLeft)
    Quartz.CGEventSetIntegerValueField(e, Quartz.kCGMouseEventClickState, clicks)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)
    time.sleep(0.05)


def click(x, y, times=1):
    mouse(Quartz.kCGEventMouseMoved, x, y)
    for n in range(1, times + 1):
        mouse(Quartz.kCGEventLeftMouseDown, x, y, n)
        mouse(Quartz.kCGEventLeftMouseUp, x, y, n)
    time.sleep(0.8)


def trace_drag(owner, x, y, dx, dy):
    """Where the window is while the mouse moves, one step at a time"""
    mouse(Quartz.kCGEventMouseMoved, x, y)
    mouse(Quartz.kCGEventLeftMouseDown, x, y)
    time.sleep(0.2)
    path = []
    for n in range(1, 11):
        e = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventLeftMouseDragged, (x + dx * n / 10, y + dy * n / 10), 0)
        Quartz.CGEventSetIntegerValueField(e, Quartz.kCGMouseEventDeltaX, round(dx / 10))
        Quartz.CGEventSetIntegerValueField(e, Quartz.kCGMouseEventDeltaY, round(dy / 10))
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)
        time.sleep(0.15)
        path.append((window(owner) or (0, 0))[:2])
    mouse(Quartz.kCGEventLeftMouseUp, x + dx, y + dy)
    time.sleep(0.8)
    return path, (window(owner) or (0, 0))[:2]


def drag(x, y, dx, dy):
    mouse(Quartz.kCGEventMouseMoved, x, y)
    mouse(Quartz.kCGEventLeftMouseDown, x, y)
    for n in range(1, 21):
        mouse(Quartz.kCGEventLeftMouseDragged, x + dx * n / 20, y + dy * n / 20)
    mouse(Quartz.kCGEventLeftMouseUp, x + dx, y + dy)
    time.sleep(0.8)


def key(code, *flags):
    for down in (True, False):
        e = Quartz.CGEventCreateKeyboardEvent(None, code, down)
        Quartz.CGEventSetFlags(e, sum(flags))
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)
        time.sleep(0.05)
    time.sleep(0.8)


CMD, CTRL = Quartz.kCGEventFlagMaskCommand, Quartz.kCGEventFlagMaskControl
KEY_W, KEY_Q, KEY_M, KEY_F = 13, 12, 46, 3


def osa(script):
    return sh('osascript', '-e', script)


def menu_item(name=None):
    """Open Hydra's menu bar menu; click an item, or list them and close it."""
    base = f'tell application "System Events" to tell process "{NAME}"\n click menu bar item 1 of menu bar 2\n delay 0.5\n'
    if name:
        return osa(base + f' click menu item "{name}" of menu 1 of menu bar item 1 of menu bar 2\nend tell')
    out = osa(base + ' return name of every menu item of menu 1 of menu bar item 1 of menu bar 2\nend tell')
    shot('menu-bar')
    key(53)                     # Esc
    return out


def config():
    try:
        with open(os.path.join(DATA, 'hydra_config.json')) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def api(path):
    req = urllib.request.Request('http://127.0.0.1:8765' + path, headers={'X-API-Key': config().get('daemon_api_key', '')})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.load(r)
    except Exception as e:
        return {'error': str(e)}


def login_items():
    """What macOS itself has on its list"""
    out = sh('sudo', 'sfltool', 'dumpbtm', timeout=60)
    for part in out.split('\n\n'):
        if 'org.hydratorrent.hydra' in part and 'type: app' in part.lower():
            return ' '.join(part.split())
    for part in out.split(' #'):
        if 'org.hydratorrent.hydra' in part:
            return ' '.join(part.split())
    return ''


def step(name, body):
    try:
        body()
    except Exception as e:
        check(name, False, f'{type(e).__name__}: {e}')


def start():
    began = time.monotonic()
    print(sh('open', APP))
    ok = until(window, seconds=90)
    check('opens a window', ok, f'{time.monotonic() - began:.1f} s, {window()}')
    time.sleep(3)
    shot('opened')
    check('the engine answers', api('/status').get('running') is True, str(api('/status'))[:120])
    check('settings are in Application Support', os.path.isfile(os.path.join(DATA, 'hydra_config.json')),
          ' '.join(sorted(os.listdir(DATA))))
    app = [a for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications()
           if a.bundleIdentifier() == 'org.hydratorrent.hydra']
    check('it is a normal app with a Dock icon', len(app) == 1 and app[0].activationPolicy() == 0)
    x, y, w, h = window()
    room = AppKit.NSScreen.mainScreen().visibleFrame().size
    check('it fits on the screen', w <= room.width and h <= room.height, f'{w}x{h} in {room.width:.0f}x{room.height:.0f}')


def menus():
    out = menu_item()
    check('the menu bar menu has everything', all(t in out for t in (
        'VPN', 'Open Hydra', 'Pause All', 'Resume All', 'Start at Login', 'Quit Hydra')), out)
    out = osa(f'tell application "System Events" to tell process "{NAME}" to return name of every menu bar item of menu bar 1')
    check('the app menus', all(t in out for t in (NAME, 'Edit', 'View', 'Window')), out)


def title_bar():
    x, y, w, h = window()
    drag(x + w - 1, y + h / 2, -120, 0)
    check('dragging an edge resizes it', abs(window()[2] - (w - 120)) < 12, f'{w} -> {window()[2]}')
    x, y, w, h = window()
    empty = w * 0.72
    # Apple's own window first, so it is clear what a pretend mouse can do.
    sh('open', '-a', 'TextEdit', os.path.join(ROOT, 'LICENSE'))
    moves = ((100, 20), (-60, -10), (-60, 0), (80, 15))
    if until(lambda: window('TextEdit'), True, 20):
        time.sleep(1)
        for dx, dy in moves:
            a, b, c, _ = window('TextEdit')
            path, now = trace_drag('TextEdit', a + c * 0.8, b + 10, dx, dy)
            print('      TextEdit by', (dx, dy), 'moved', (now[0] - a, now[1] - b), path)
    sh('pkill', 'TextEdit')
    sh('open', APP)
    time.sleep(1)
    # Smaller, so that no edge lines up with the Dock's: windows stick there.
    x, y, w, h = window()
    drag(x + w / 2, y + h - 1, 0, -120)
    x, y, w, h = window()
    drag(x + w - 1, y + h / 2, -80, 0)
    print('      now', window())
    empty = window()[2] * 0.74
    for dx, dy in moves:
        x, y, w, h = window()
        path, now = trace_drag(NAME, x + empty, y + 17, dx, dy)
        check('dragging the top bar moves the window', abs(now[0] - x - dx) < 12 and abs(now[1] - y - dy) < 12,
              f'by {(dx, dy)} moved {(now[0] - x, now[1] - y)} {path}')
    before = window()
    click(before[0] + empty, before[1] + 17, times=2)
    time.sleep(1)
    big = window()
    check('double-clicking the top bar zooms', big[2] > before[2], f'{before} -> {big}')
    shot('zoomed')
    click(big[0] + big[2] * 0.72, big[1] + 17, times=2)
    time.sleep(1)
    check('and back', window() == before, f'{before} -> {window()}')


def tabs():
    x, y, w, h = window()
    before = window()
    for n, off in enumerate((300, 380, 460, 540)):
        click(x + off, y + 17)
        shot(f'tab-click-{off}')
    check('clicking tabs does not move the window', window() == before)


def wheel(owner):
    """Ten clicks of a mouse wheel over a window, with a picture before and after"""
    x, y, w, h = window(owner)
    mouse(Quartz.kCGEventMouseMoved, x + w / 2, y + h * 0.7)
    time.sleep(0.5)
    name = 'wheel-' + owner.split()[0]
    shot(name + '-before')
    for _ in range(10):
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, Quartz.CGEventCreateScrollWheelEvent(
            None, Quartz.kCGScrollEventUnitLine, 1, -1))
        time.sleep(0.15)
    time.sleep(1)
    shot(name + '-after')


def scrolling():
    x, y, w, h = window()
    for off in range(440, 560, 30):                  # Settings, wherever the tabs end up
        click(x + off, y + 17)
    wheel(NAME)
    sh('open', '-a', 'TextEdit', os.path.join(ROOT, 'CHANGELOG.md'))
    if until(lambda: window('TextEdit'), True, 20):
        time.sleep(2)
        wheel('TextEdit')
    sh('pkill', 'TextEdit')
    sh('open', APP)
    time.sleep(1)


def closing():
    x, y, w, h = window()
    click(x + 21, y + 17)
    check('the red button hides the window', until(window, False, 5))
    check('and Hydra keeps running', api('/status').get('running') is True and len(pids()) == 1, str(pids()))
    sh('open', APP)
    check('opening it again shows the window', until(window, True, 5))
    time.sleep(1)
    check('in the same place', window() == (x, y, w, h), f'{(x, y, w, h)} -> {window()}')
    key(KEY_W, CMD)
    check('Cmd+W hides it', until(window, False, 5))
    menu_item('Open Hydra')
    check('Open Hydra in the menu bar shows it', until(window, True, 5))
    time.sleep(1)
    key(KEY_M, CMD)
    check('Cmd+M minimises', until(window, False, 6))
    menu_item('Open Hydra')
    check('and it comes back', until(window, True, 6))
    time.sleep(1)


def full_screen():
    before = window()
    key(KEY_F, CMD, CTRL)
    time.sleep(3)
    screen = AppKit.NSScreen.mainScreen().frame().size
    full = window()
    shot('full-screen')
    check('full screen', full and full[2] == screen.width, str(full))
    key(KEY_W, CMD)
    check('closing a full screen window', until(window, False, 8))
    time.sleep(2)
    shot('after-full-screen-close')
    menu_item('Open Hydra')
    check('and it comes back as before', until(lambda: window() == before, True, 6), f'{before} -> {window()}')
    time.sleep(1)
    shot('back-from-full-screen')


def start_at_login():
    check('it is off until the user says so', 'enabled' not in login_items().split('Disposition')[-1][:12], login_items()[:200])
    menu_item('Start at Login')
    time.sleep(3)
    now = login_items()
    check('macOS has Hydra in its login items', 'enabled' in now.split('Disposition')[-1][:12], now[:300])
    check('the user is not asked again', config().get('tray_startup_initialized') is True)
    shot('login-on')
    menu_item('Start at Login')
    time.sleep(3)
    now = login_items()
    check('and it can be switched off', 'enabled' not in now.split('Disposition')[-1][:12], now[:300])


def download():
    """A real download from this Mac, with the window closed."""
    import libtorrent as lt
    work = '/tmp/seed'
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    with open(work + '/hydra-mac-test.bin', 'wb') as f:
        f.write(os.urandom(60 * 1024 * 1024))
    server = subprocess.Popen([sys.executable, os.path.abspath(__file__), '--serve', work + '/hydra-mac-test.bin'])
    try:
        fs = lt.file_storage()
        lt.add_files(fs, work + '/hydra-mac-test.bin')
        c = lt.create_torrent(fs, flags=lt.create_torrent.v1_only)
        c.add_url_seed(f'http://127.0.0.1:8099/hydra-mac-test.bin')
        lt.set_piece_hashes(c, work)
        data = lt.bencode(c.generate())
        x, y, w, h = window()
        click(x + 21, y + 17)
        check('the window is closed', until(window, False, 5))
        body = b'--X\r\nContent-Disposition: form-data; name="file"; filename="t.torrent"\r\n\r\n' + data + b'\r\n--X--\r\n'
        req = urllib.request.Request('http://127.0.0.1:8765/transfers/file', data=body, method='POST', headers={
            'X-API-Key': config()['daemon_api_key'], 'Content-Type': 'multipart/form-data; boundary=X'})
        urllib.request.urlopen(req, timeout=10).read()
        began = time.monotonic()
        until(lambda: api('/transfers'), True, 10, 0.5)
        pace = []
        for _ in range(30):
            t = api('/transfers')[0]
            pace.append(f"{t['bytes_done'] >> 20}")
            if t['status'] in ('Seeding', 'Finished'):
                break
            time.sleep(1)
        print('      MB after each second:', *pace, flush=True)
        done = until(lambda: any(t['status'] in ('Seeding', 'Finished') for t in api('/transfers')), True, 60, 1)
        check('it downloads with the window closed', done, f"{time.monotonic() - began:.1f} s {[(t['name'], t['status']) for t in api('/transfers')]}")
        got = os.path.expanduser('~/Downloads/HydraTorrent/hydra-mac-test.bin')
        check('into Downloads, whole', os.path.isfile(got) and sh('shasum', got).split()[0] == sh('shasum', work + '/hydra-mac-test.bin').split()[0])
        time.sleep(6)
        shot('finished-notification')
        menu_item('Pause All')
        check('Pause All', until(lambda: all(t['paused'] for t in api('/transfers')), True, 8, 1))
        menu_item('Resume All')
        check('Resume All', until(lambda: not any(t['paused'] for t in api('/transfers')), True, 8, 1))
        menu_item('Open Hydra')
        until(window, True, 5)
        x, y, w, h = window()
        click(x + 200, y + 17)
        time.sleep(2)
        shot('transfers')
        print(sh('bash', '-c', "log show --last 2m --style compact --predicate 'eventMessage CONTAINS \"hydratorrent\" AND (process == \"usernoted\" OR process == \"NotificationCenter\" OR process == \"Hydra Torrent\")' | cut -c1-260 | tail -25", timeout=90))
    finally:
        server.kill()


def second_copy():
    other = '/tmp/other/Hydra Torrent.app'
    shutil.rmtree('/tmp/other', ignore_errors=True)
    os.makedirs('/tmp/other')
    sh('cp', '-R', APP, other)
    if window():
        x, y, w, h = window()
        click(x + 21, y + 17)
    until(window, False, 5)
    first = pids()
    p = subprocess.Popen([other + '/Contents/MacOS/Hydra Torrent'])
    try:
        p.wait(30)
    except subprocess.TimeoutExpired:
        p.kill()
    check('a second copy stops by itself', p.returncode == 0 and pids() == first, f'{first} {pids()} {p.returncode}')
    check('and shows the first one', until(window, True, 5))


def quitting():
    shot('before-quit')
    began = time.monotonic()
    key(KEY_Q, CMD)
    gone = until(pids, False, 20)
    check('Cmd+Q quits', gone, f'{time.monotonic() - began:.1f} s')
    with open(os.path.join(DATA, 'hydra.log'), encoding='utf-8') as f:
        check('and saves first', 'TorrentEngine stopped' in f.read()[-600:])
    sh('open', APP)
    began = time.monotonic()
    until(window, True, 60)
    print(f'      second start took {time.monotonic() - began:.1f} s')
    time.sleep(3)
    check('the torrent is still there', [t['name'] for t in api('/transfers')] == ['hydra-mac-test.bin'])
    sh('osascript', '-e', f'tell application "{NAME}" to quit')       # what logging out does
    check('logging out can close it', until(pids, False, 20))


def port_taken():
    other = socket.socket()
    other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    other.bind(('127.0.0.1', 8765))
    other.listen()
    time.sleep(1)
    try:
        sh('open', APP)
        check('a taken port is explained in the window', until(window, True, 30))
        time.sleep(1.5)
        shot('port-taken')
        key(KEY_Q, CMD)
        check('and Hydra can be quit', until(pids, False, 10))
        with open(os.path.join(DATA, 'transfers.json')) as f:
            check('and the list of torrents survives that', list(json.load(f)) == ['hydra-mac-test.bin'])
    finally:
        other.close()


def serve(path):
    """One file, in parts: python -m http.server only sends whole ones."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    with open(path, 'rb') as f:
        data = f.read()

    class Parts(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def do_GET(self):
            a, b = (int(x) for x in self.headers['Range'].split('=')[1].split('-'))
            part = data[a:b + 1]
            self.send_response(206)
            self.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            self.send_header('Content-Length', str(len(part)))
            self.end_headers()
            self.wfile.write(part)

        def log_message(self, *a):
            pass

    class Server(ThreadingHTTPServer):
        def server_bind(self):
            # The usual one looks up this Mac's name, and macOS then asks
            # whether "Python" may use the local network. That window takes
            # every key and click meant for Hydra.
            import socketserver
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = 'localhost', 8099
    Server(('127.0.0.1', 8099), Parts).serve_forever()


if __name__ == '__main__':
    if '--serve' in sys.argv:
        serve(sys.argv[-1])
    shutil.rmtree(SHOTS, ignore_errors=True)
    os.makedirs(SHOTS)
    shutil.rmtree(APP, ignore_errors=True)
    print(sh('ditto', BUILT, APP), sh('sw_vers', '-productVersion'))
    step('start', start)
    if window():
        for f in (menus, title_bar, tabs, scrolling, closing, full_screen, start_at_login, download, second_copy, quitting, port_taken):
            step(f.__name__, f)
    for p in pids():
        os.kill(p, 9)
    log = os.path.join(DATA, 'hydra.log')
    if os.path.isfile(log):
        print('--- hydra.log\n' + '\n'.join(open(log, encoding='utf-8').read().splitlines()[-60:]))
    print(sh('bash', '-c', 'ls ~/Library/Logs/DiagnosticReports | head; cat ~/Library/Logs/DiagnosticReports/Hydra* 2>/dev/null | head -60'))
    print(f'{sum(results)} of {len(results)} checks passed')
    sys.exit(0 if results and all(results) else 1)
