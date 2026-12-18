#!/usr/bin/env python3
"""A real qBittorrent library on a Mac, taken over by the built Hydra app.

    python mac/build_app.py && python tests/mac/qbit_test.py

Installs qBittorrent's last official Mac version, gives it torrents with the
things that go wrong (accents, spaces, a renamed file, another folder, half
finished, stopped), closes it, and imports them through Hydra's own window. For
a throwaway Mac: it uses the real settings folders of both programs."""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request

import libtorrent as lt

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app_test as A
from app_test import APP, BUILT, SHOTS, api, check, sh, shot, until, window

DMG = 'https://github.com/qbittorrent/qBittorrent/releases/download/release-5.2.3/qbittorrent-5.2.3.dmg'
SHA256 = '9e37f6c7ff848c7bdd3c10167614c0cb78c00e2ddcc323f1ad3ac6c008a0481f'
QAPP = '/Applications/qbittorrent.app'
HOME = os.path.expanduser('~')
BACKUP = HOME + '/Library/Application Support/qBittorrent/BT_backup'
WORK = '/tmp/qb'
MOVIES = HOME + '/Movies/My Films'
DOWNLOADS = HOME + '/Downloads'


def qb(path, data=None):
    url = 'http://127.0.0.1:8081/api/v2' + path
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    with urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=10) as r:
        text = r.read().decode()
    try:
        return json.loads(text)
    except ValueError:
        return text


def qb_add(torrent, **fields):
    body = b''
    for k, v in fields.items():
        body += f'--X\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    with open(torrent, 'rb') as f:
        body += b'--X\r\nContent-Disposition: form-data; name="torrents"; filename="t.torrent"\r\n\r\n' + f.read() + b'\r\n--X--\r\n'
    req = urllib.request.Request('http://127.0.0.1:8081/api/v2/torrents/add', data=body,
                                 headers={'Content-Type': 'multipart/form-data; boundary=X'})
    return urllib.request.urlopen(req, timeout=10).read().decode()


def make(folder, name, files):
    """Files on disk and a .torrent of them. Returns (torrent file, info-hash)."""
    root = os.path.join(folder, name)
    for rel, size in files.items():
        p = os.path.join(root, rel) if rel else root
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'wb') as f:
            f.write(os.urandom(size))
    fs = lt.file_storage()
    lt.add_files(fs, root)
    c = lt.create_torrent(fs, flags=lt.create_torrent.v1_only)
    c.add_tracker('http://127.0.0.1:9/announce')           # nobody there
    lt.set_piece_hashes(c, folder)
    data = lt.bencode(c.generate())
    out = f'{WORK}/{hashlib.md5(name.encode()).hexdigest()}.torrent'
    with open(out, 'wb') as f:
        f.write(data)
    return out, str(lt.torrent_info(data).info_hashes().v1)


def install_qbittorrent():
    dmg = WORK + '/qb.dmg'
    urllib.request.urlretrieve(DMG, dmg)
    with open(dmg, 'rb') as f:
        assert hashlib.sha256(f.read()).hexdigest() == SHA256, 'not the dmg this was written for'
    sh('hdiutil', 'attach', '-nobrowse', '-mountpoint', WORK + '/mnt', dmg, timeout=90)
    app = next(n for n in os.listdir(WORK + '/mnt') if n.endswith('.app'))
    shutil.rmtree(QAPP, ignore_errors=True)
    sh('ditto', f'{WORK}/mnt/{app}', QAPP, timeout=90)
    sh('hdiutil', 'detach', WORK + '/mnt')
    print('Gatekeeper on qBittorrent:', sh('spctl', '--assess', '--verbose', QAPP))
    # Its first start writes its settings file. Find that one and add to it.
    first = open_qbittorrent()
    time.sleep(12)
    first.terminate()
    first.wait(30)
    found = sh('bash', '-c', 'find ~/.config ~/Library -iname "qbittorrent*.ini" -o -iname "qbittorrent*.conf" 2>/dev/null').split('\n')
    print('its settings:', found, os.environ.get('XDG_CONFIG_HOME'))
    with open(found[0], encoding='utf-8') as f:
        lines = f.read().splitlines()
    if '[Preferences]' not in lines:
        lines.append('[Preferences]')
    at = lines.index('[Preferences]') + 1
    # It won't start its web page without a password, even for this Mac only.
    salt = os.urandom(16)
    key = hashlib.pbkdf2_hmac('sha512', os.urandom(16), salt, 100_000)
    password = ':'.join(base64.b64encode(x).decode() for x in (salt, key))
    lines[at:at] = ['WebUI\\Enabled=true', 'WebUI\\Port=8081', 'WebUI\\Address=127.0.0.1', 'WebUI\\LocalHostAuth=false',
                    'General\\ExitConfirm=false', 'WebUI\\UseUPnP=false',
                    'WebUI\\Username=test', f'WebUI\\Password_PBKDF2="@ByteArray({password})"']
    with open(found[0], 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')


def open_qbittorrent():
    return subprocess.Popen([QAPP + '/Contents/MacOS/qbittorrent', '--confirm-legal-notice'],
                            stdout=open(WORK + '/qb.log', 'a'), stderr=subprocess.STDOUT)


def fill_qbittorrent():
    open_qbittorrent()

    def up():
        try:
            return qb('/app/version')
        except OSError:
            return False
    check('qBittorrent starts', until(up, True, 60, 1), str(up()) + ' ' + open(WORK + '/qb.log').read()[-600:])
    accents = 'Björk - Café ☕ (Live)'
    made = {
        'plain': make(DOWNLOADS, 'plain file.bin', {'': 3_000_000}),
        'accents': make(DOWNLOADS, accents, {'01 Où ça.flac': 900_000, 'sub dir/été.txt': 40_000}),
        'elsewhere': make(MOVIES, 'A Film (1999)', {'film.mkv': 5_000_000, 'film.srt': 2_000}),
        'renamed': make(DOWNLOADS, 'renamed', {'old name.bin': 700_000, 'b.bin': 100_000}),
        'stopped': make(DOWNLOADS, 'stopped.bin', {'': 400_000}),
        'half': make(DOWNLOADS, 'half.bin', {'': 8_000_000}),
        'gone': make(DOWNLOADS, 'gone.bin', {'': 500_000}),
    }
    with open(DOWNLOADS + '/half.bin', 'r+b') as f:         # the second half never arrived
        f.seek(4_000_000)
        f.write(b'\0' * 4_000_000)
    for key, (torrent, _) in made.items():
        qb_add(torrent, savepath=MOVIES if key == 'elsewhere' else DOWNLOADS, category='films' if key == 'elsewhere' else '')
    done = until(lambda: sorted(t['progress'] for t in qb('/torrents/info'))[1] == 1, True, 60, 1)
    info = {t['hash']: t for t in qb('/torrents/info')}
    check('qBittorrent has them all', done and len(info) == len(made),
          ' '.join(f"{k}={info.get(h, {}).get('progress')}" for k, (_, h) in made.items()))
    qb('/torrents/renameFile', {'hash': made['renamed'][1], 'oldPath': 'renamed/old name.bin', 'newPath': 'renamed/new name.bin'})
    qb('/torrents/stop', {'hashes': made['stopped'][1]})
    time.sleep(4)
    check('qBittorrent renamed the file on disk', os.path.isfile(DOWNLOADS + '/renamed/new name.bin'))
    shot('qbittorrent')
    qb('/app/shutdown', {})
    check('qBittorrent closes', until(lambda: sh('pgrep', '-x', 'qbittorrent').strip(), False, 30, 1))
    os.remove(DOWNLOADS + '/gone.bin')
    files = os.listdir(BACKUP)
    check('its library is where Hydra looks', sum(f.endswith('.fastresume') for f in files) == len(made), str(len(files)))
    return made


def tree(folder):
    out = {}
    for base, _, names in os.walk(folder):
        for n in names:
            with open(os.path.join(base, n), 'rb') as f:
                out[os.path.join(base, n)] = hashlib.md5(f.read()).hexdigest()
    return out


def post(path, body):
    req = urllib.request.Request('http://127.0.0.1:8765' + path, data=json.dumps(body).encode(), method='POST', headers={
        'X-API-Key': A.config()['daemon_api_key'], 'Content-Type': 'application/json'})
    return json.load(urllib.request.urlopen(req, timeout=10))


def job(phase):
    until(lambda: api('/import/qbit/job').get('phase') in (phase, 'error'), True, 60, 1)
    return api('/import/qbit/job')


def import_into_hydra(made):
    before = tree(BACKUP)
    sh('open', APP)
    until(window, True, 90)
    time.sleep(6)
    shot('hydra-first-open')
    found = api('/import/qbit/candidates')
    check('Hydra finds the library by itself', [(f['path'], f['torrents']) for f in found['folders']] == [(BACKUP, len(made))], str(found))
    check('and offers it', found.get('offer') == len(made) and found.get('running') is False, str(found))
    post('/import/qbit/scan', {'path': BACKUP})
    s = job('ready').get('summary') or {}
    print('      ', json.dumps(s, ensure_ascii=False)[:900])
    check('the preview is right', (s.get('importable'), s.get('complete'), s.get('incomplete'), s.get('files_missing')) == (7, 6, 1, 1))
    post('/import/qbit/start', {'path': BACKUP, 'start_paused': False})
    print('      ', job('done').get('result'))
    time.sleep(6)
    t = {x['name']: x for x in api('/transfers')}
    for n, x in t.items():
        print('      ', n, '|', x['status'], x['progress'], x['paused'], x.get('error') or '')
    same = {unicodedata.normalize('NFC', n): x for n, x in t.items()}
    st = lambda n: same.get(unicodedata.normalize('NFC', n), {}).get('status')
    check('a plain file seeds', st('plain file.bin') == 'Seeding')
    check('accents and an emoji seed', st('Björk - Café ☕ (Live)') == 'Seeding')
    check('another folder with a space seeds', st('A Film (1999)') == 'Seeding')
    check('a file renamed in qBittorrent seeds', st('renamed') == 'Seeding')
    check('a stopped one stays stopped', same.get('stopped.bin', {}).get('paused') is True)
    half = same.get('half.bin', {})
    check('a half finished one carries on from half', half.get('status') == 'Downloading' and 40 < half.get('progress', 0) < 60,
          f"{half.get('status')} {half.get('progress')}")
    check('missing files are said, not downloaded again', st('gone.bin') == 'Failed' and not os.path.exists(DOWNLOADS + '/gone.bin'))
    check("qBittorrent's own library is untouched", tree(BACKUP) == before)
    log = open(os.path.join(A.DATA, 'hydra.log'), encoding='utf-8').read()
    check('nothing was checked again', 'Checking' not in [x['status'] for x in t.values()] and 'recheck:' not in log.lower())
    shot('hydra-imported')
    sh('osascript', '-e', 'tell application "Hydra Torrent" to quit')
    until(A.pids, False, 20)
    sh('open', APP)
    until(window, True, 60)
    time.sleep(6)
    again = {x['name']: x['status'] for x in api('/transfers')}
    check('and all of it after a restart', again == {n: x['status'] for n, x in t.items()}, str(again))


if __name__ == '__main__':
    for d in (SHOTS, WORK, APP):
        shutil.rmtree(d, ignore_errors=True)
    os.makedirs(SHOTS)
    os.makedirs(WORK + '/mnt')
    print(sh('ditto', BUILT, APP, timeout=60))
    try:
        install_qbittorrent()
        import_into_hydra(fill_qbittorrent())
    except Exception as e:
        import traceback
        traceback.print_exc()
        shot('stopped-here')
        check('the test ran to the end', False, repr(e))
    log = os.path.join(A.DATA, 'hydra.log')
    if os.path.isfile(log):
        print('--- hydra.log\n' + '\n'.join(open(log, encoding='utf-8').read().splitlines()[-40:]))
    print(f'{sum(A.results)} of {len(A.results)} checks passed')
    sys.exit(0 if all(A.results) else 1)
