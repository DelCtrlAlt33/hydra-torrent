"""Does Hydra keep private torrents private, and report honest stats? Live check through Hydra's real engine.

py -3.11 private_check.py WORKDIR [DHT_SECONDS]

- Hydra's TorrentEngine with its normal session settings (DHT on, public DHT routers), in an isolated
  HYDRA_BASE folder, kill switch off for the test.
- One private and one public torrent, added through Hydra's real add_torrent_file(), both pointing at a
  stub tracker run here, which logs every announce (peer_id, User-Agent, uploaded/downloaded, event).
- Every DHT get_peers lookup libtorrent makes is recorded: the public torrent should show up, the private
  one must not. Each torrent's tracker list is printed.
- A separate plain libtorrent client downloads the private torrent from Hydra through the stub tracker;
  then Hydra's next announce must report uploaded = what was really sent.
"""
import http.server, json, os, sys, threading, time, urllib.parse

work = os.path.abspath(sys.argv[1])
dht_secs = float(sys.argv[2]) if len(sys.argv) > 2 else 120
OBSERVE = os.environ.get("NO_OBSERVE") != "1"     # NO_OBSERVE=1: no extra alerts/status calls (crash bisecting)
FORCE_DHT = os.environ.get("NO_FORCE_DHT") != "1"   # NO_FORCE_DHT=1: routine announces only
os.makedirs(work, exist_ok=True)
dl_dir = os.path.join(work, "hydra_downloads")
os.makedirs(dl_dir, exist_ok=True)
PEER_PORT, TRACKER_PORT, LEECH_PORT = 18866, 18867, 18868
with open(os.path.join(work, "hydra_config.json"), "w") as f:
    json.dump({"vpn_required": False, "vpn_kill_switch_auto_armed": True, "auto_move_to_plex": False,
               "peer_port": PEER_PORT, "download_dir_incomplete": dl_dir, "daemon_use_ssl": False}, f)
os.environ["HYDRA_BASE"] = work                      # Hydra's config, state and log go here, not the real install

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))  # repo root
import libtorrent as lt
import hydra_daemon as hd
_real_load_config = hd.load_config
hd.load_config = lambda: {**_real_load_config(), "vpn_required": False}
assert hd.DOWNLOAD_DIR_INCOMPLETE == dl_dir, (hd.DOWNLOAD_DIR_INCOMPLETE, dl_dir)

# ---- stub tracker -------------------------------------------------------------------------------
announces = []
swarm = {}                                           # info_hash -> {(ip, port)}

class Tracker(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query, keep_blank_values=True,
                                  encoding="latin-1")
        ih = q.get("info_hash", [""])[0].encode("latin-1")
        pid = q.get("peer_id", [""])[0].encode("latin-1")
        port = int(q.get("port", ["0"])[0])
        rec = {"t": round(time.time() - T0, 1), "info_hash": ih.hex(), "peer_id": pid[:8].decode("latin-1"),
               "user_agent": self.headers.get("User-Agent"), "uploaded": int(q.get("uploaded", ["0"])[0]),
               "downloaded": int(q.get("downloaded", ["0"])[0]), "left": int(q.get("left", ["0"])[0]),
               "event": q.get("event", [""])[0], "port": port}
        announces.append(rec)
        peers = swarm.setdefault(ih, set())
        peers.add(("127.0.0.1", port))
        compact = b"".join(bytes([127, 0, 0, 1]) + p.to_bytes(2, "big") for _, p in peers if p != port)
        body = lt.bencode({b"interval": 30, b"min interval": 5, b"peers": compact})
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass

T0 = time.time()
srv = http.server.ThreadingHTTPServer(("127.0.0.1", TRACKER_PORT), Tracker)
threading.Thread(target=srv.serve_forever, daemon=True).start()
ANNOUNCE = f"http://127.0.0.1:{TRACKER_PORT}/announce"

# ---- two torrents, data already in Hydra's download folder so Hydra seeds them -----------------
def make(name, private, size):
    path = os.path.join(dl_dir, name)
    if not os.path.exists(path):
        with open(path, "wb") as f:
            f.write(os.urandom(size))
    fs = lt.file_storage(); lt.add_files(fs, path)
    ct = lt.create_torrent(fs, 16384); ct.add_tracker(ANNOUNCE); ct.set_priv(private)
    lt.set_piece_hashes(ct, dl_dir)
    return lt.bencode(ct.generate())

priv_bytes = make("private-check.bin", True, 2 * 1024 * 1024)
pub_bytes = make("public-check.bin", False, 256 * 1024)
priv_ti, pub_ti = lt.torrent_info(priv_bytes), lt.torrent_info(pub_bytes)
# libtorrent 2.x makes hybrid v1+v2 torrents; DHT lookups use the v1 hash and the truncated v2 hash
def dht_hashes(ti):
    ih = ti.info_hashes()
    return {str(ih.v1), str(ih.v2)[:40]}
PRIV, PUB = dht_hashes(priv_ti), dht_hashes(pub_ti)

store = hd.DaemonStore(path=None)
eng = hd.TorrentEngine(store)
eng._create_session("0.0.0.0")                       # Hydra's no-VPN mode: real DHT
OBSERVE and eng.ses.apply_settings({"alert_mask": int(lt.alert.category_t.dht_operation_notification
                                          | lt.alert.category_t.dht_notification
                                          | lt.alert.category_t.storage_notification
                                          | lt.alert.category_t.error_notification)})  # observe only
priv_name = eng.add_torrent_file(priv_bytes, "private-check.torrent")
pub_name = eng.add_torrent_file(pub_bytes, "public-check.torrent")

print(f"Hydra {hd.VERSION}, libtorrent {lt.__version__}; peer_fingerprint setting: "
      f"{eng.ses.get_settings()['peer_fingerprint']}  user_agent: {eng.ses.get_settings()['user_agent']}")
print(f"private torrent: {priv_name} priv={priv_ti.priv()} hashes={sorted(PRIV)}")
print(f"public torrent:  {pub_name} priv={pub_ti.priv()} hashes={sorted(PUB)}")

# ---- watch DHT lookups ---------------------------------------------------------------------------
dht_seen = {"private": 0, "public": 0, "other": 0}


def _count_dht(a):
    if isinstance(a, lt.dht_outgoing_get_peers_alert):
        h = str(a.info_hash)
        dht_seen["private" if h in PRIV else "public" if h in PUB else "other"] += 1


eng.alert_listeners.append(_count_dht)
nodes_max = 0
forced = 0
last_force = 0.0
t_end = time.time() + dht_secs
while time.time() < t_end:
    if not OBSERVE:
        time.sleep(1); continue
    # Alerts are read by Hydra's own alert pump (the only reader: two readers crash libtorrent); the
    # listener registered above counts the DHT lookups as they pass.
    st = eng.ses.status()
    nodes_max = max(nodes_max, st.dht_nodes)
    # libtorrent spreads routine DHT announces over 15 minutes. Once the DHT has nodes, ask both torrents
    # to announce now. force_dht_announce() goes through the same should_announce_dht() check (which
    # refuses private torrents) as the routine announces (libtorrent 2.0.11 torrent.cpp dht_announce).
    if FORCE_DHT and st.dht_nodes >= 20 and time.time() - last_force >= 20:
        for name in (priv_name, pub_name):
            store.get_handle(name).force_dht_announce()
        forced += 1
        last_force = time.time()
    if dht_seen["public"] >= 20 and time.time() > t_end - dht_secs + 60:
        break
    time.sleep(0.2)
print(f"\nDHT over {dht_secs - max(0, t_end - time.time()):.0f}s: routing table reached {nodes_max} nodes; forced announces of both torrents: {forced} rounds; "
      f"get_peers lookups sent for the PUBLIC torrent: {dht_seen['public']}, "
      f"for the PRIVATE torrent: {dht_seen['private']}")

for name in (priv_name, pub_name):
    h = store.get_handle(name)
    print(f"trackers on {name}: {[t['url'] for t in h.trackers()]}")

# ---- honest stats: a plain libtorrent client downloads the private torrent from Hydra ------------
leech_dir = os.path.join(work, "leecher"); os.makedirs(leech_dir, exist_ok=True)
leech = lt.session({"listen_interfaces": f"127.0.0.1:{LEECH_PORT}", "enable_dht": False, "enable_lsd": False,
                    "enable_upnp": False, "enable_natpmp": False, "user_agent": "check-leecher/1.0",
                    "peer_fingerprint": "-ZZ0001-", "allow_multiple_connections_per_ip": True})
p = lt.add_torrent_params(); p.ti = lt.torrent_info(priv_bytes); p.save_path = leech_dir
lh = leech.add_torrent(p)
store.get_handle(priv_name).force_reannounce()        # put Hydra in the stub's swarm list first
time.sleep(2)
lh.force_reannounce()
t0 = time.time()
while lh.status().state != lt.torrent_status.seeding and time.time() - t0 < 120:
    time.sleep(0.5)
got = lh.status().total_payload_download
print(f"\nleecher: finished={lh.status().state == lt.torrent_status.seeding} "
      f"payload received from Hydra {got:,} bytes (torrent size {priv_ti.total_size():,})")
hh = store.get_handle(priv_name)
time.sleep(2)
hh.force_reannounce()
time.sleep(4)
hydra_priv = [a for a in announces if a["info_hash"] in {h[:40] for h in PRIV} | {str(priv_ti.info_hashes().v1)}
              and a["peer_id"].startswith("-HY")]
print("\nHydra's announces for the private torrent (stub tracker log):")
for a in hydra_priv:
    print(f"  t={a['t']:6.1f}s event={a['event'] or '-':9} peer_id={a['peer_id']} UA={a['user_agent']} "
          f"uploaded={a['uploaded']:,} downloaded={a['downloaded']:,} left={a['left']:,}")
last = hydra_priv[-1] if hydra_priv else None
print(f"\nRESULT private torrent: DHT lookups {dht_seen['private']} (must be 0); "
      f"trackers {len(store.get_handle(priv_name).trackers())} (must be 1); "
      f"last reported uploaded {last['uploaded'] if last else None:,} vs received by leecher {got:,}")
print(f"RESULT public torrent (control): DHT lookups {dht_seen['public']} (should be > 0); "
      f"trackers {len(store.get_handle(pub_name).trackers())}")
eng._stopping.set()
os._exit(0)
