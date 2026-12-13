"""Hydra restart, measured the same way as qb_bench.py: from process launch.

py -3.11 hydra_bench.py WORKDIR
"""
import os, sys, time, threading
import psutil
proc = psutil.Process()
t_launch = proc.create_time()            # wall clock when this process started (before imports)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..')))  # repo root
import libtorrent as lt
import hydra_daemon as hd
# Benchmark only: the real config has the VPN kill switch on and no VPN is
# connected here, which would hold every torrent paused. qBit's were active.
_real_load_config = hd.load_config
hd.load_config = lambda: {**_real_load_config(), "vpn_required": False}

work = sys.argv[1]
hd._TRANSFERS_PATH = os.path.join(work, "transfers.json")
hd._RESUME_DATA_PATH = os.path.join(work, "resume_data.json")
# Start every run from the same state: the shutdown save at the end rewrites these files.
import shutil
for f in ("transfers.json", "resume_data.json"):
    if os.path.exists(os.path.join(work, f + ".pristine")):
        shutil.copyfile(os.path.join(work, f + ".pristine"), os.path.join(work, f))


def mem():
    mi = proc.memory_info()
    return f"working set {mi.rss/1e6:.0f} MB, private {mi.private/1e6:.0f} MB"


print(f"Hydra {hd.VERSION if hasattr(hd, 'VERSION') else ''} libtorrent {lt.__version__}; imports took {time.time()-t_launch:.1f}s", flush=True)
store = hd.DaemonStore(path=hd._TRANSFERS_PATH)
eng = hd.TorrentEngine(store)
eng._create_session("127.0.0.1")
store.load(hd._TRANSFERS_PATH)
eng._resume_persisted()
names = store.all_names()
n = len(names)
while True:
    c = sum(1 for nm in names if (h := store.get_handle(nm)) and h.status().state == lt.torrent_status.seeding)
    if c == n or time.time() - t_launch > 3600:
        break
    time.sleep(1)
print(f"[restart] launch -> all {n} seeding: {time.time()-t_launch:.1f}s; {mem()}", flush=True)
import collections
print("[restart] paused:", collections.Counter(bool(store.get_handle(nm).status(0).paused) for nm in names), flush=True)
print("[restart] trackers per torrent:", collections.Counter(len(store.get_handle(nm).trackers()) for nm in names), flush=True)
proc.cpu_percent(None)
time.sleep(60)
print(f"[restart] idle CPU over 60s with {n} seeding: {proc.cpu_percent(None):.1f}% of one core; {mem()}", flush=True)
t0 = time.time()
# What TorrentEngine.shutdown() saves, minus country stats (that writes the real install's file).
eng._stopping.set()
eng._save_resume_data(quiet=False)
store.save(hd._TRANSFERS_PATH)
print(f"[restart] shutdown (resume data + transfers.json) took {time.time()-t0:.1f}s", flush=True)
os._exit(0)
