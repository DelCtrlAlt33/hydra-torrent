"""Give the same torrents to Hydra, qBittorrent and Transmission at the same moment
and record every one's progress every 30 seconds.

  python3 race.py WORKDIR HOURS     # writes log.jsonl, versions.json, start
  python3 race.py WORKDIR show      # table from log.jsonl
"""
import base64, json, ssl, sys, threading, time, urllib.error, urllib.request, uuid

D = sys.argv[1]
PICK = json.load(open(f'{D}/picked.json'))
CTX = ssl._create_unverified_context()
H, Q, T = 'https://127.0.0.1:18765', 'http://127.0.0.1:18080/api/v2', 'http://127.0.0.1:19091/transmission/rpc'
_sid = ['']


def req(url, data=None, headers=None, method=None, timeout=60):
    r = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(r, context=CTX, timeout=timeout) as f:
        return f.read()


def form(field, name, data):
    b = uuid.uuid4().hex
    return (f'--{b}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}.torrent"\r\n'
            'Content-Type: application/x-bittorrent\r\n\r\n').encode() + data + f'\r\n--{b}--\r\n'.encode(), f'multipart/form-data; boundary={b}'


def hkey():
    return {'X-API-Key': json.load(open(f'{D}/hydra/hydra_config.json'))['daemon_api_key']}


def tr(method, args):
    body = json.dumps({'method': method, 'arguments': args}).encode()
    for _ in range(2):
        try:
            return json.loads(req(T, body, {'X-Transmission-Session-Id': _sid[0]}, 'POST'))
        except urllib.error.HTTPError as e:
            if e.code != 409:
                raise
            _sid[0] = e.headers['X-Transmission-Session-Id']


def add_hydra(name, data):
    body, ct = form('file', name, data)
    req(H + '/transfers/file', body, {**hkey(), 'Content-Type': ct}, 'POST')


def add_qb(name, data):
    body, ct = form('torrents', name, data)
    req(Q + '/torrents/add', body, {'Content-Type': ct}, 'POST')


def add_tr(name, data):
    r = tr('torrent-add', {'metainfo': base64.b64encode(data).decode(), 'download-dir': '/downloads'})
    assert r['result'] == 'success', r


def list_hydra():
    d = json.loads(req(H + '/transfers', headers=hkey()))
    d = d.get('transfers', d) if isinstance(d, dict) else d
    # A download Hydra finished without some files does not count as finished here.
    return {t['name']: {'pct': float(t.get('progress') or 0), 'status': t.get('status'), 'stuck': t.get('stuck'),
                        'skipped': len(t.get('skipped_files') or [])} for t in d}


def list_qb():
    return {t['name']: {'pct': t['progress'] * 100, 'status': t['state']} for t in json.loads(req(Q + '/torrents/info'))}


def list_tr():
    r = tr('torrent-get', {'fields': ['name', 'percentDone', 'status', 'errorString']})
    return {t['name']: {'pct': t['percentDone'] * 100, 'status': t['status'], 'err': t['errorString']} for t in r['arguments']['torrents']}


CLIENTS = {'hydra': (add_hydra, list_hydra), 'qbittorrent': (add_qb, list_qb), 'transmission': (add_tr, list_tr)}


def finished(v):
    return v is not None and v['pct'] >= 100 and not v.get('skipped')


def show():
    rows = [json.loads(x) for x in open(f'{D}/log.jsonl')]
    start = float(open(f'{D}/start').read())
    done = {c: {} for c in CLIENTS}
    for s in rows:
        for c in CLIENTS:
            if isinstance(s[c], dict):
                for p in PICK:
                    n = p['torrent_name']
                    if n not in done[c] and finished(s[c].get(n)):
                        done[c][n] = (s['t'] - start) / 60
    last = rows[-1]
    print(f"{'torrent':48}" + ''.join(f'{c:>14}' for c in CLIENTS))
    for p in PICK:
        n = p['torrent_name']
        cells = []
        for c in CLIENTS:
            v = last[c].get(n) if isinstance(last[c], dict) else None
            cells.append(f'{done[c][n]:.1f} min' if n in done[c] else 'missing' if v is None else f"{int(v['pct'] * 10) / 10}%")
        print(f'{n[:47]:48}' + ''.join(f'{x:>14}' for x in cells))
    print(f"{'finished':48}" + ''.join(f'{len(done[c]):>11}/{len(PICK)}' for c in CLIENTS))
    for m in (5, 10, 15, 30, 60, 120, 180):
        if (last['t'] - start) / 60 >= m - 1:
            print(f'{"  after " + str(m) + " min":48}' + ''.join(f'{sum(x <= m for x in done[c].values()):>14}' for c in CLIENTS))
    print(f'{(last["t"] - start) / 60:.0f} minutes in')


if sys.argv[2] == 'show':
    show()
    sys.exit()

tr('session-set', {'download-queue-enabled': False, 'seed-queue-enabled': False})
json.dump({'qbittorrent': req(Q + '/app/version').decode(), 'qbittorrent_libs': json.loads(req(Q + '/app/buildInfo')),
           'transmission': tr('session-get', {'fields': ['version']})['arguments']}, open(f'{D}/versions.json', 'w'), indent=1)
files = [(p['name'], open(f"{D}/torrents/{p['name']}.torrent", 'rb').read()) for p in PICK]
gate = threading.Barrier(3)


def add_all(add):
    gate.wait()
    for n, data in files:
        add(n, data)


open(f'{D}/start', 'w').write(str(time.time()))
ts = [threading.Thread(target=add_all, args=(a,)) for a, _ in CLIENTS.values()]
[t.start() for t in ts]
[t.join() for t in ts]
end = time.time() + float(sys.argv[2]) * 3600
while time.time() < end:
    s = {'t': time.time()}
    for c, (_, ls) in CLIENTS.items():
        try:
            s[c] = ls()
        except Exception as e:
            s[c] = repr(e)
    with open(f'{D}/log.jsonl', 'a') as f:
        f.write(json.dumps(s) + '\n')
    if all(isinstance(s[c], dict) and sum(finished(v) for v in s[c].values()) == len(PICK) for c in CLIENTS):
        break
    time.sleep(30)
