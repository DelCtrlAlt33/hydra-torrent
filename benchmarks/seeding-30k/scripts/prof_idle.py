"""Where does Hydra's idle CPU go with 30k seeding?  py -3.11 prof_idle.py WORKDIR [SECONDS]

Per-thread OS CPU time (incl. libtorrent's native threads) + stack samples of Python threads.
"""
import os, sys, time, threading, collections, traceback
import psutil
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..')))  # repo root
import libtorrent as lt
import hydra_daemon as hd
# Benchmark only: the real config has the VPN kill switch on and no VPN is
# connected here, which would hold every torrent paused. qBit's were active.
_real_load_config = hd.load_config
hd.load_config = lambda: {**_real_load_config(), "vpn_required": False}

work = sys.argv[1]
secs = float(sys.argv[2]) if len(sys.argv) > 2 else 60
hd._TRANSFERS_PATH = os.path.join(work, "transfers.json")
hd._RESUME_DATA_PATH = os.path.join(work, "resume_data.json")
proc = psutil.Process()

store = hd.DaemonStore(path=hd._TRANSFERS_PATH)
eng = hd.TorrentEngine(store)
eng._create_session("127.0.0.1")
store.load(hd._TRANSFERS_PATH)
eng._resume_persisted()
names = store.all_names()
while sum(1 for nm in names if (h := store.get_handle(nm)) and h.status().state == lt.torrent_status.seeding) < len(names):
    time.sleep(1)
print(f"all {len(names)} seeding; settling 10s", flush=True)
time.sleep(10)

me = threading.get_ident()
IDLE_LEAVES = {"wait", "sleep", "_wait_for_tstate_lock", "select", "accept", "get"}
by_line = collections.Counter()
by_thread = collections.Counter()
samples = 0

def cpu_by_tid():
    return {t.id: t.user_time + t.system_time for t in proc.threads()}

names_by_native = lambda: {t.native_id: t.name for t in threading.enumerate()}
c0 = cpu_by_tid(); t0 = time.time()
while time.time() - t0 < secs:
    frames = sys._current_frames()
    pyname = {t.ident: t.name for t in threading.enumerate()}
    for ident, f in frames.items():
        if ident == me:
            continue
        st = traceback.extract_stack(f)
        if st[-1].name in IDLE_LEAVES:
            continue
        samples += 1
        tname = pyname.get(ident, "?")
        by_thread[tname] += 1
        seen = set()
        for fr in st:
            if 'hydra_torrent' in fr.filename or fr is st[-1]:
                k = f"{os.path.basename(fr.filename)}:{fr.lineno} {fr.name} | {fr.line}"
                if k not in seen:
                    seen.add(k); by_line[k] += 1
    time.sleep(0.01)
el = time.time() - t0
c1 = cpu_by_tid()
nat = names_by_native()
tot = (sum(c1.values()) - sum(v for k, v in c0.items() if k in c1))
print(f"\n=== {el:.0f}s idle with {len(names)} seeding: process CPU {100*tot/el:.1f}% of one core ===")
rows = sorted(((c1[k] - c0.get(k, 0), k) for k in c1), reverse=True)[:8]
for d, k in rows:
    print(f"  {100*d/el:5.1f}%  thread {k} {nat.get(k, '(native / libtorrent)')}")
print(f"\n-- busy Python samples by thread ({samples}) --")
for k, v in by_thread.most_common(8):
    print(f"  {v:6d}  {k}")
print("\n-- busy Python samples by line (top 30) --")
for k, v in by_line.most_common(30):
    print(f"  {v:6d}  {k}")
os._exit(0)
