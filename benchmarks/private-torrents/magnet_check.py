"""Private magnets: kept off DHT and Hydra's public trackers before and after their metadata arrives?

py -3.11 magnet_check.py WORKDIR {add|restore}

A plain libtorrent client seeds a private torrent (its tracker URL carries a passkey, as on a real private
tracker) and a public one, through a stub tracker run here. Hydra's real engine (DHT on) then gets both as
magnet links:
  add:     through add_magnet(), the normal path; Hydra fetches the metadata from the seeder.
  restore: as magnets saved before their metadata ever arrived, re-added by _resume_persisted() after a
           "restart"; the seeder only starts once Hydra is running, so the metadata arrives later.
Every DHT get_peers lookup is counted per torrent (announces forced every 20 s once the DHT has nodes; the
public torrent is the control), and each torrent's trackers and private-guard flags are printed.
"""
import http.server, json, os, sys, threading, time, urllib.parse

work = os.path.abspath(sys.argv[1])
mode = sys.argv[2]
os.makedirs(work, exist_ok=True)
dl_dir = os.path.join(work, "hydra_downloads"); os.makedirs(dl_dir, exist_ok=True)
seed_dir = os.path.join(work, "seeder"); os.makedirs(seed_dir, exist_ok=True)
PEER_PORT, TRACKER_PORT, SEED_PORT = 18876, 18877, 18878
with open(os.path.join(work, "hydra_config.json"), "w") as f:
    json.dump({"vpn_required": False, "vpn_kill_switch_auto_armed": True, "auto_move_to_plex": False,
               "peer_port": PEER_PORT, "download_dir_incomplete": dl_dir, "daemon_use_ssl": False}, f)
os.environ["HYDRA_BASE"] = work

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))  # repo root
import libtorrent as lt
import hydra_daemon as hd
_real_load_config = hd.load_config
hd.load_config = lambda: {**_real_load_config(), "vpn_required": False}

T0 = time.time()
# Same switches as hydra_daemon._PRIVATE_GUARD; spelled out so the script also runs against older Hydra code.
GUARD = lt.torrent_flags.disable_dht | lt.torrent_flags.disable_lsd | lt.torrent_flags.disable_pex
swarm = {}

class Tracker(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query, keep_blank_values=True, encoding="latin-1")
        ih = q.get("info_hash", [""])[0].encode("latin-1")
        port = int(q.get("port", ["0"])[0])
        peers = swarm.setdefault(ih, set()); peers.add(port)
        compact = b"".join(bytes([127, 0, 0, 1]) + p.to_bytes(2, "big") for p in peers if p != port)
        body = lt.bencode({b"interval": 30, b"min interval": 5, b"peers": compact})
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a):
        pass

srv = http.server.ThreadingHTTPServer(("127.0.0.1", TRACKER_PORT), Tracker)
threading.Thread(target=srv.serve_forever, daemon=True).start()
PASSKEY = "0123456789abcdef0123456789abcdef"
PRIV_URL = f"http://127.0.0.1:{TRACKER_PORT}/announce?passkey={PASSKEY}"   # how a private tracker's URL looks
PUB_URL = f"http://127.0.0.1:{TRACKER_PORT}/announce"

def make(name, private, url):
    path = os.path.join(seed_dir, name)
    if not os.path.exists(path):
        with open(path, "wb") as f:
            f.write(os.urandom(512 * 1024))
    fs = lt.file_storage(); lt.add_files(fs, path)
    ct = lt.create_torrent(fs, 16384); ct.add_tracker(url); ct.set_priv(private)
    lt.set_piece_hashes(ct, seed_dir)
    return lt.torrent_info(lt.bencode(ct.generate()))

priv_ti = make(f"{mode}-private.bin", True, PRIV_URL)
pub_ti = make(f"{mode}-public.bin", False, PUB_URL)
def magnet(ti, url):
    return f"magnet:?xt=urn:btih:{ti.info_hashes().v1}&dn={ti.name()}&tr={urllib.parse.quote(url, safe='')}"
priv_mag, pub_mag = magnet(priv_ti, PRIV_URL), magnet(pub_ti, PUB_URL)
def hashes(ti):
    ih = ti.info_hashes(); return {str(ih.v1), str(ih.v2)[:40]}
PRIV, PUB = hashes(priv_ti), hashes(pub_ti)

seeder = lt.session({"listen_interfaces": f"127.0.0.1:{SEED_PORT}", "enable_dht": False, "enable_lsd": False,
                     "enable_upnp": False, "enable_natpmp": False, "peer_fingerprint": "-ZZ0001-"})
def start_seeding():
    for ti in (priv_ti, pub_ti):
        p = lt.add_torrent_params(); p.ti = ti; p.save_path = seed_dir
        p.flags |= lt.torrent_flags.seed_mode
        seeder.add_torrent(p).force_reannounce()

store = hd.DaemonStore(path=None)
eng = hd.TorrentEngine(store)
eng._create_session("0.0.0.0")
eng.ses.apply_settings({"alert_mask": int(lt.alert.category_t.dht_operation_notification
                                          | lt.alert.category_t.dht_notification
                                          | lt.alert.category_t.storage_notification
                                          | lt.alert.category_t.error_notification)})   # observe only

dht = {"private": 0, "public": 0}
seen_types = {}
stop = threading.Event()
def watch(a):
    # Called by Hydra's alert pump for every alert (the pump is the only reader of the queue).
    seen_types[type(a).__name__] = seen_types.get(type(a).__name__, 0) + 1
    if isinstance(a, lt.dht_outgoing_get_peers_alert):
        h = str(a.info_hash)
        if h in PRIV: dht["private"] += 1
        elif h in PUB: dht["public"] += 1
eng.alert_listeners.append(watch)

def wait_dht(min_nodes=20, limit=90):
    t = time.time()
    while time.time() - t < limit:
        if eng.ses.status().dht_nodes >= min_nodes:
            return eng.ses.status().dht_nodes
        time.sleep(1)
    return eng.ses.status().dht_nodes

def force_rounds(names, rounds=3):
    for _ in range(rounds):
        for n in names:
            h = store.get_handle(n)
            if h:
                h.force_dht_announce()
        time.sleep(20)

def report(label, names):
    for n in names:
        h = store.get_handle(n)
        if not h:
            print(f"  [{label}] {n}: no handle"); continue
        s = h.status(0)
        guard = bool(h.flags() & GUARD == GUARD)
        print(f"  [{label}] {n}: metadata={s.has_metadata} guard(no DHT/LSD/PeX)={guard} "
              f"trackers={len(h.trackers())} {[t['url'].split('?')[0] for t in h.trackers()][:3]}"
              f"{' ...' if len(h.trackers()) > 3 else ''}")
    print(f"  [{label}] DHT lookups so far: private {dht['private']}, public {dht['public']}", flush=True)

print(f"Hydra {hd.VERSION}, libtorrent {lt.__version__}, mode {mode}")
print(f"DHT nodes: {wait_dht()}")

if mode == "add":
    # add_magnet() waits up to 10 minutes for metadata, and a private torrent's metadata never comes from a
    # libtorrent seeder (libtorrent does not serve it: ut_metadata.cpp "don't add this extension if the
    # torrent is private"), so both adds run in the background and the torrents are inspected meanwhile.
    start_seeding()
    time.sleep(2)
    for mag in (priv_mag, pub_mag):
        threading.Thread(target=lambda m=mag: eng.add_magnet(m), daemon=True).start()
    time.sleep(3)
    t = time.time()
    while time.time() - t < 60 and not any(store.get_handle(n) and store.get_handle(n).status(0).has_metadata
                                            for n in store.all_names()):
        time.sleep(1)
    time.sleep(3)
    names = tuple(store.all_names())
    report("public metadata arrived, private still waiting", names)
    force_rounds(names)
    report("after forced DHT announces", names)
else:
    # A magnet saved before its metadata arrived: transfers.json has the magnet, resume data has nothing.
    for name, mag in (("restored-private", priv_mag), ("restored-public", pub_mag)):
        store.add(name, mag, 0, None)
        store.update(name, status="Downloading", save_path=dl_dir)
    eng._resume_persisted()
    names = ("restored-private", "restored-public")
    force_rounds(names, rounds=2)
    report("restored, no metadata yet", names)
    start_seeding()
    t = time.time()
    while time.time() - t < 90:
        hs = [store.get_handle(n) for n in store.all_names()]
        if all(h and h.status(0).has_metadata for h in hs):
            break
        time.sleep(1)
    time.sleep(4)                                # let _monitor_download see the metadata and settle
    names = tuple(store.all_names())
    report("metadata arrived", names)
    force_rounds(names)
    report("after forced DHT announces", names)

print(f"alert types seen: {dict(sorted(seen_types.items(), key=lambda kv: -kv[1])[:8])}")
print(f"RESULT {mode}: private DHT lookups {dht['private']} (must be 0), public {dht['public']} (control, > 0)")
stop.set()
os._exit(0)
