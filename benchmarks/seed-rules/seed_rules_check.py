"""Per-tracker minimum seeding time, live: Hydra's real engine and real libtorrent counting seed time.

py -3.11 seed_rules_check.py WORKDIR [SECONDS]

Seed ratio 1.5 and one tracker rule, "priv.example: 1 hour". Four torrents restored after a "restart",
every one already past the seed ratio (2.0, from the saved all-time upload), each with 59 min 45 s of
saved seeding time:
  private-rule      private, tracker priv.example        -> kept ~15 s, removed once 1 h is reached
  private-moved     same, but moved into the library     -> same; only if its seed time survives the
                    (re-added without its resume data)      re-add without resume data
  private-norule    private, tracker other.example       -> never removed (no rule = owed)
  public            public                                -> removed straight away, as before
Trackers are .example hosts, which never resolve, so nothing is announced anywhere real.
"""
import base64, json, os, sys, time

work = os.path.abspath(sys.argv[1])
secs = float(sys.argv[2]) if len(sys.argv) > 2 else 45
os.makedirs(work, exist_ok=True)
data = os.path.join(work, "data"); os.makedirs(data, exist_ok=True)
cfg = {"vpn_required": False, "vpn_kill_switch_auto_armed": True, "auto_move_to_plex": False,
       "peer_port": 18886, "download_dir_incomplete": data, "daemon_use_ssl": False,
       "seed_ratio": 1.5, "tracker_rules": {"priv.example": 1}}
with open(os.path.join(work, "hydra_config.json"), "w") as f:
    json.dump(cfg, f)
os.environ["HYDRA_BASE"] = work

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))  # repo root
import libtorrent as lt
import hydra_daemon as hd

KEY = "0123456789abcdef0123456789abcdef"
TORRENTS = {  # name: (private, tracker url, moved into the library)
    "private-rule":   (True,  f"https://priv.example/announce/{KEY}", False),
    "private-moved":  (True,  f"https://priv.example/announce/{KEY}", True),
    "private-norule": (True,  f"https://other.example/announce/{KEY}", False),
    "public":         (False, "http://pub.example/announce", False),
}
SEEDED = 3600 - 15
transfers, resume = {}, {}
for name, (private, url, moved) in TORRENTS.items():
    path = os.path.join(data, name)
    with open(path, "wb") as f:
        f.write(os.urandom(64 * 1024))
    fs = lt.file_storage(); lt.add_files(fs, path)
    ct = lt.create_torrent(fs, 16384); ct.add_tracker(url); ct.set_priv(private)
    lt.set_piece_hashes(ct, data)
    ti = lt.torrent_info(lt.bencode(ct.generate()))
    p = lt.add_torrent_params(); p.ti = ti; p.save_path = data
    p.trackers = [url]          # real resume data holds the trackers; Hydra's saved metadata has none
    p.seeding_time = SEEDED; p.active_time = SEEDED; p.finished_time = SEEDED
    p.have_pieces = [True] * ti.num_pieces()
    resume[name] = {"resume": base64.b64encode(lt.write_resume_data_buf(p)).decode(),
                    "metadata": base64.b64encode(lt.bencode({b"info": lt.bdecode(bytes(ti.info_section()))})).decode()}
    size = ti.total_size()
    transfers[name] = {"name": name, "magnet": "", "size": size, "status": "Seeding", "progress": 100.0,
                       "save_path": data, "total_uploaded": 2 * size, "ratio": 2.0,
                       "moved_to_plex": moved, "moved_files": [], "moved_map": {}}
with open(os.path.join(work, "transfers.json"), "w") as f:
    json.dump(transfers, f)
with open(os.path.join(work, "resume_data.json"), "w") as f:
    json.dump(resume, f)

store = hd.DaemonStore(path=None)
eng = hd.TorrentEngine(store)
eng._create_session("127.0.0.1")
store.load(os.path.join(work, "transfers.json"))
t0 = time.time()
eng._resume_persisted()
print(f"Hydra {hd.VERSION}, libtorrent {lt.__version__}; seed ratio 1.5, rule priv.example = 1 h; "
      f"saved seed time {SEEDED // 60} min {SEEDED % 60} s each")

removed_at = {}
last = None
while time.time() - t0 < secs:
    now = time.time() - t0
    present = {}
    for name in TORRENTS:
        h = store.get_handle(name)
        if h is None:
            removed_at.setdefault(name, now)
        else:
            present[name] = int(h.status(0).seeding_duration.total_seconds())
    line = "  ".join(f"{n}={'removed' if n in removed_at else str(present[n]) + 's'}" for n in TORRENTS)
    if line != last and (int(now) % 5 == 0 or len(removed_at) != (last or "").count("removed")):
        print(f"t={now:5.1f}s  {line}", flush=True)
        last = line
    time.sleep(0.5)

print()
for name in TORRENTS:
    print(f"RESULT {name:15} " + (f"removed after {removed_at[name]:.1f} s" if name in removed_at else
                                  f"still seeding after {secs:.0f} s"))
eng._stopping.set()
os._exit(0)
