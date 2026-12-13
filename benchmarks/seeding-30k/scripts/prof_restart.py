"""Sample the main thread while Hydra's real _resume_persisted runs on the 30k dataset.

py -3.11 prof_restart.py WORKDIR SECONDS
"""
import os, sys, time, threading, collections, traceback
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..')))  # repo root
import hydra_daemon as hd

work, secs = sys.argv[1], float(sys.argv[2])
hd._TRANSFERS_PATH = os.path.join(work, "transfers.json")
hd._RESUME_DATA_PATH = os.path.join(work, "resume_data.json")

main_id = threading.get_ident()
leaf = collections.Counter()      # innermost frame
inclusive = collections.Counter() # any frame in the stack (hydra code only)
samples = 0
done_count = [0]

def sampler():
    global samples
    t_end = time.time() + secs
    while time.time() < t_end:
        f = sys._current_frames().get(main_id)
        if f is not None:
            stack = traceback.extract_stack(f)
            samples += 1
            top = stack[-1]
            leaf[f"{os.path.basename(top.filename)}:{top.lineno} {top.name} | {top.line}"] += 1
            seen = set()
            for fr in stack:
                if 'hydra_torrent' in fr.filename:
                    k = f"{os.path.basename(fr.filename)}:{fr.lineno} {fr.name} | {fr.line}"
                    if k not in seen:
                        seen.add(k); inclusive[k] += 1
        time.sleep(0.02)
    report()
    os._exit(0)

def report():
    n = sum(1 for _ in hd.engine.store.all_names()) if False else None
    print(f"\n=== {samples} samples over {secs:.0f}s; torrents re-added so far: {done_count[0]} ===")
    print("\n-- innermost frame (top 15) --")
    for k, v in leaf.most_common(15):
        print(f"{100*v/samples:5.1f}%  {k}")
    print("\n-- hydra lines on the stack (top 25) --")
    for k, v in inclusive.most_common(25):
        print(f"{100*v/samples:5.1f}%  {k}")
    sys.stdout.flush()

store = hd.DaemonStore(path=hd._TRANSFERS_PATH)
eng = hd.TorrentEngine(store)
eng._create_session("127.0.0.1")
t0 = time.time()
store.load(hd._TRANSFERS_PATH)
print(f"transfers.json loaded in {time.time()-t0:.1f}s", flush=True)

# count re-adds by wrapping the seeding monitor hook
orig = eng._monitor_seeding
def counted(*a, **k):
    done_count[0] += 1
    if done_count[0] % 500 == 0:
        print(f"  {done_count[0]} re-added at {time.time()-t0:.1f}s", flush=True)
    return orig(*a, **k)
eng._monitor_seeding = counted

threading.Thread(target=sampler, daemon=True).start()
eng._resume_persisted()
print(f"ALL re-added in {time.time()-t0:.1f}s", flush=True)
report()
os._exit(0)
