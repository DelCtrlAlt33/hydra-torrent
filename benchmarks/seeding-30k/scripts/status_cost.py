"""Cost of one seeding pass's status queries over 30k torrents, several ways. py -3.11 status_cost.py WORKDIR"""
import os, sys, time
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
store = hd.DaemonStore(path=None)
eng = hd.TorrentEngine(store)
eng._create_session("127.0.0.1")
store.load(hd._TRANSFERS_PATH)
eng._stopping.set()                      # no seeding loop: measure the calls alone
eng._monitor_seeding = lambda name, h: None
eng._resume_persisted()
hs = [store.get_handle(n) for n in store.all_names()]
time.sleep(15)

def cpu(f):
    c0, w0 = time.process_time(), time.perf_counter(); r = f(); return time.process_time() - c0, time.perf_counter() - w0, r

for label, f in [
    ("handle.status() each (today)", lambda: [h.status() for h in hs]),
    ("handle.status(0) each", lambda: [h.status(0) for h in hs]),
    ("ses.get_torrent_status(all, 0)", lambda: eng.ses.get_torrent_status(lambda st: True, 0)),
]:
    c, w, r = cpu(f)
    print(f"{label:34} cpu {c:.2f}s  wall {w:.2f}s  ({len(r)} statuses)")
s = eng.ses.get_torrent_status(lambda st: True, 0)[0]
print("fields still there with flags=0:", s.state, s.error, s.total_upload, s.paused, s.num_peers, s.num_seeds, s.upload_rate, s.handle.is_valid())
os._exit(0)
