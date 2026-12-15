"""Pick the race's torrents at random from the Internet Archive, before anything runs.

  python pick.py OUT_DIR [EXCLUDE_FILE]

Two public-domain collections, sizes 15 to 120 MB, a fixed random seed, no look at
seeders or at how any client does. EXCLUDE_FILE: item names to leave out, one a line
(everything the author's own Hydra has already downloaded).
"""
import hashlib, json, os, random, sys, time, urllib.parse, urllib.request
import libtorrent as lt

SEED = 20261215
WANT = {'librivoxaudio': 14, 'prelinger': 10}
LOW, HIGH = 15_000_000, 120_000_000


def get(url, tries=5):
    for i in range(tries):
        try:
            r = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            return urllib.request.urlopen(r, timeout=60).read()
        except Exception as e:
            err = e
            time.sleep(4 * (i + 1))
    raise err


out = sys.argv[1]
os.makedirs(f'{out}/torrents', exist_ok=True)
skip = set(open(sys.argv[2]).read().split()) if len(sys.argv) > 2 else set()
rng = random.Random(SEED)
picked, log = [], []
for coll, want in WANT.items():
    q = urllib.parse.urlencode({'q': f'collection:{coll} AND item_size:[{LOW} TO {HIGH}]', 'fl[]': 'identifier',
                                'rows': 10000, 'output': 'json', 'sort[]': 'identifier asc'})
    pool = [d['identifier'] for d in json.loads(get('https://archive.org/advancedsearch.php?' + q))['response']['docs']]
    order = rng.sample(pool, min(len(pool), 200))
    log.append(f'{coll}: {len(pool)} items in the size range')
    n = 0
    for name in order:
        if n == want:
            break
        if name in skip:
            log.append(f'  {name}: left out, already used on the author\'s server')
            continue
        try:
            data = get(f'https://archive.org/download/{name}/{name}_archive.torrent', 3)
            ti = lt.torrent_info(lt.bdecode(data))
        except Exception as e:
            log.append(f'  {name}: left out, no usable torrent ({type(e).__name__})')
            continue
        if not LOW <= ti.total_size() <= HIGH:
            log.append(f'  {name}: left out, torrent is {ti.total_size() // 10**6} MB')
            continue
        open(f'{out}/torrents/{name}.torrent', 'wb').write(data)
        picked.append({'name': name, 'torrent_name': ti.name(), 'collection': coll, 'size': ti.total_size(), 'files': ti.num_files(),
                       'sha256': hashlib.sha256(data).hexdigest()})
        n += 1
json.dump(picked, open(f'{out}/picked.json', 'w'), indent=1)
log.append(f'{len(picked)} torrents, {sum(p["size"] for p in picked) // 10**6} MB')
open(f'{out}/pick.log', 'w').write('\n'.join(log) + '\n')
print('\n'.join(log))
