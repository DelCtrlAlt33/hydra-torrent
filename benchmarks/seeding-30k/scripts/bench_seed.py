"""Real-libtorrent benchmark: N seeding torrents through Hydra's engine.

Usage: py -3.11 bench_seed.py N [apply_fix]
"""
import os, sys, time, threading, tempfile, shutil
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..')))  # repo root
import libtorrent as lt
import hydra_daemon as hd

N = int(sys.argv[1])
work = tempfile.mkdtemp(prefix="hyseed")
data = os.path.join(work, "data")
os.makedirs(data)
tis = []
t0 = time.time()
for i in range(N):
    fn = f"file{i:05d}.bin"
    with open(os.path.join(data, fn), "wb") as f:
        f.write(os.urandom(16384))
    fs = lt.file_storage()
    lt.add_files(fs, os.path.join(data, fn))
    ct = lt.create_torrent(fs, 16384)
    ct.add_tracker("http://127.0.0.1:9/announce")
    ct.set_priv(True)
    lt.set_piece_hashes(ct, data)
    tis.append((fn, lt.torrent_info(ct.generate())))
print(f"made {N} torrents in {time.time()-t0:.1f}s")

store = hd.DaemonStore(path=None)
eng = hd.TorrentEngine(store)
eng._create_session("127.0.0.1")
if len(sys.argv) > 2:
    eng.ses.apply_settings({k: v for k, v in hd._SEEDER_SETTINGS.items()} if hasattr(hd, "_SEEDER_SETTINGS") else {})
st = eng.ses.get_settings()
print("active_seeds", st["active_seeds"], "active_limit", st["active_limit"], "active_tracker_limit", st["active_tracker_limit"])

t0 = time.time()
for fn, ti in tis:
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = data
    p.flags = (lt.torrent_flags.default_flags | lt.torrent_flags.seed_mode) & ~lt.torrent_flags.paused
    h = eng.ses.add_torrent(p)
    store.add(fn, "", ti.total_size(), h)
    store.update(fn, status="Seeding")
    eng._monitor_seeding(fn, h)
print(f"added + registered in {time.time()-t0:.1f}s, threads now {threading.active_count()}")

time.sleep(40)
# one loop pass timing
t0 = time.perf_counter()
cfg = hd.load_config()
for name, (h, state) in list(eng._seeders.items()):
    eng._seed_tick(name, h, state, cfg)
print(f"one full seeding pass over {len(eng._seeders)}: {time.perf_counter()-t0:.2f}s")

paused = announcing = seeding = 0
for name, (h, _) in list(eng._seeders.items()):
    s = h.status()
    paused += bool(s.flags & lt.torrent_flags.paused)
    announcing += bool(s.announcing_to_trackers)
    seeding += s.state == lt.torrent_status.seeding
ann_ok = 0
for name, (h, _) in list(eng._seeders.items()):
    for tr in h.trackers():
        if any(ep.get("info_hashes") and any(ih.get("fails", 0) or ih.get("updating") or ih.get("message") for ih in ep["info_hashes"]) for ep in tr.get("endpoints", [])):
            ann_ok += 1
            break
print(f"status: seeding={seeding} paused/queued={paused} announcing_flag={announcing} tried_tracker={ann_ok}")
eng._stopping.set()
del eng
shutil.rmtree(work, ignore_errors=True)
