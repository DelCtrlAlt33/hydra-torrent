import os, sys, time
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..')))  # repo root
import hydra_daemon as hd
for n in (50, 500, 4800):
    st = hd.DaemonStore(path=None)
    for i in range(n):
        st._data[f"t{i}"] = {"name": f"t{i}", "status": "Seeding", "size": 1, "ratio": 0.0,
                             "speed_up": 0.0, "peers": 0, "seeds": 0, "moved_files": [], "moved_map": {}}
    calls = n // 5 or 1          # updates per second at one update per torrent every 5s
    t0 = time.perf_counter()
    for i in range(calls):
        st.update(f"t{i}", speed_up=1.0, ratio=0.5)
    dt = time.perf_counter() - t0
    print(f"{n:5d} torrents: one second of updates ({calls}) took {dt:.3f}s of CPU")
