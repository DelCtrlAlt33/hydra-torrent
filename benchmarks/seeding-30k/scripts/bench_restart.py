"""Restart time + memory with N seeding torrents, through Hydra's real code.

py -3.11 bench_restart.py make N WORKDIR     -> seeds N torrents, saves state like a shutdown
py -3.11 bench_restart.py restart WORKDIR    -> fresh process: load + resume, time until all seeding
"""
import os, sys, time, threading, gc
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..')))  # repo root
import psutil
import libtorrent as lt
import hydra_daemon as hd

proc = psutil.Process()
mb = lambda: proc.memory_info().rss / 1e6
mode = sys.argv[1]
work = sys.argv[-1]
hd._TRANSFERS_PATH = os.path.join(work, "transfers.json")
hd._RESUME_DATA_PATH = os.path.join(work, "resume_data.json")
data = os.path.join(work, "data")
base_mem = mb()

if mode == "make":
    N = int(sys.argv[2])
    os.makedirs(data, exist_ok=True)
    store = hd.DaemonStore(path=None)   # skip the per-add rewrite of transfers.json (measured separately)
    eng = hd.TorrentEngine(store)
    eng._create_session("127.0.0.1")
    t_add = time.time()
    for i in range(N):
        fn = f"Some.Movie.{i:05d}.1080p.BluRay.x264-GRP.mkv"
        with open(os.path.join(data, fn), "wb") as f:
            f.write(os.urandom(65536))
        fs = lt.file_storage(); lt.add_files(fs, os.path.join(data, fn))
        ct = lt.create_torrent(fs, 16384)
        ct.add_tracker("http://127.0.0.1:9/announce"); ct.set_priv(True)
        lt.set_piece_hashes(ct, data)
        ti = lt.torrent_info(ct.generate())
        p = lt.add_torrent_params(); p.ti = ti; p.save_path = data
        p.flags = (lt.torrent_flags.default_flags | lt.torrent_flags.seed_mode) & ~lt.torrent_flags.paused
        h = eng.ses.add_torrent(p)
        store.add(fn, "", ti.total_size(), h)
        store.update(fn, status="Seeding", save_path=data, progress=100.0)
        eng._monitor_seeding(fn, h)
    print(f"[make] created + added {N} in {time.time()-t_add:.0f}s")
    time.sleep(15)
    print(f"[make] {N} seeding, memory {mb():.0f} MB (python+libtorrent baseline {base_mem:.0f} MB)")
    cfg = hd.load_config()
    t0 = time.perf_counter()
    for name, (h, st_) in list(eng._seeders.items()):
        eng._seed_tick(name, h, st_, cfg)
    print(f"[make] one seeding pass over {len(eng._seeders)}: {time.perf_counter()-t0:.2f}s (runs every {eng._SEED_POLL:.0f}s)")
    import json as _j
    t0 = time.perf_counter(); snap = store.snapshot(); body = _j.dumps(snap)
    print(f"[make] screen update: {len(body)/1e6:.1f} MB, built in {time.perf_counter()-t0:.2f}s")
    t0 = time.time()
    eng._save_resume_data(quiet=False)
    t_resume = time.time() - t0
    t0 = time.time(); store.save(hd._TRANSFERS_PATH); t_store = time.time() - t0
    import json
    saved = len(json.load(open(hd._RESUME_DATA_PATH)))
    print(f"[make] shutdown save: resume data {t_resume:.1f}s ({saved}/{N} saved), transfers.json {t_store:.2f}s, "
          f"files {os.path.getsize(hd._RESUME_DATA_PATH)/1e6:.1f} MB + {os.path.getsize(hd._TRANSFERS_PATH)/1e6:.1f} MB")
    eng._stopping.set()

else:
    store = hd.DaemonStore(path=hd._TRANSFERS_PATH)
    eng = hd.TorrentEngine(store)
    t0 = time.time()
    eng._create_session("127.0.0.1")
    store.load(hd._TRANSFERS_PATH)
    t_load = time.time() - t0
    eng._resume_persisted()
    t_resumed = time.time() - t0
    names = store.all_names()
    while True:
        states = {}
        for n in names:
            h = store.get_handle(n)
            st = h.status().state if h else None
            states[st] = states.get(st, 0) + 1
        if states.get(lt.torrent_status.seeding, 0) == len(names) or time.time() - t0 > 600:
            break
        time.sleep(1)
    t_all = time.time() - t0
    print(f"[restart] {len(names)} torrents: transfers.json loaded {t_load:.1f}s, all re-added {t_resumed:.1f}s, "
          f"all seeding {t_all:.1f}s")
    print(f"[restart] states at end: { {str(k): v for k, v in states.items()} }")
    print(f"[restart] memory {mb():.0f} MB (python+libtorrent baseline {base_mem:.0f} MB), threads {threading.active_count()}")
    eng._stopping.set()
