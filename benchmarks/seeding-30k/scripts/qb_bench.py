"""Benchmark a qBittorrent build with N seeding torrents, through its Web API.

py -3.11 qb_bench.py add     EXE PROFILE PORT TORRENT_DIR SAVE_PATH
py -3.11 qb_bench.py restart EXE PROFILE PORT

Throwaway --profile only; never touches the user's real qBittorrent profile.
"""
import base64, glob, hashlib, os, secrets, subprocess, sys, time
import psutil, requests

phase, exe, prof, port = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
api = f"http://127.0.0.1:{port}/api/v2"
SEEDING = ("uploading", "stalledUP", "forcedUP")
s = requests.Session()


def write_ini():
    cfg = os.path.join(prof, "qBittorrent", "config")
    os.makedirs(cfg, exist_ok=True)
    ini = os.path.join(cfg, "qBittorrent.ini")
    if os.path.exists(ini):
        return
    # qBit won't start its Web UI without credentials (even for localhost):
    # random throwaway ones, stored as qBit does (PBKDF2-SHA512, 100k rounds).
    pw = secrets.token_urlsafe(16)
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha512", pw.encode(), salt, 100000, 64)
    with open(os.path.join(prof, "webui_login.txt"), "w") as f:
        f.write("bench\n" + pw)
    with open(ini, "w", encoding="utf-8") as f:
        f.write(f"""[LegalNotice]
Accepted=true

[WebUI]
Enabled=true
Address=127.0.0.1
Port={port}
LocalHostAuth=false
CSRFProtection=false
HostHeaderValidation=false
Username=bench
Password_PBKDF2="@ByteArray({base64.b64encode(salt).decode()}:{base64.b64encode(dk).decode()})"

[Network]
PortForwardingEnabled=false

[Preferences]
General\\ExitConfirm=false

[BitTorrent]
Session\\QueueingSystemEnabled=false
Session\\DHTEnabled=false
Session\\PeXEnabled=false
Session\\LSDEnabled=false
Session\\InterfaceAddress=127.0.0.1
Session\\Port={port + 1}
Session\\AddTorrentStopped=false
Session\\AddExtraTrackersEnabled=false
""")


def launch():
    t0 = time.time()
    p = subprocess.Popen([exe, f"--profile={prof}", "--no-splash"])
    while True:
        try:
            s.get(f"{api}/app/version", timeout=2)
            user, pw = open(os.path.join(prof, "webui_login.txt")).read().split("\n")
            s.post(f"{api}/auth/login", data={"username": user, "password": pw}, timeout=10)
            v = s.get(f"{api}/app/version", timeout=10)
            v.raise_for_status()
            v = v.text
            break
        except requests.RequestException:
            time.sleep(0.2)
        if time.time() - t0 > 600:
            sys.exit("API never came up")
    return p, t0, v


def count(filter_):
    """How many torrents match, without pulling 30k rows: binary search on offset."""
    lo, hi = 0, 1
    def exists(i):
        r = s.get(f"{api}/torrents/info", params={"filter": filter_, "limit": 1, "offset": i}, timeout=60)
        return len(r.json()) > 0
    while exists(hi - 1):
        lo, hi = hi, hi * 2
    while lo < hi:                      # first index that doesn't exist
        mid = (lo + hi) // 2
        if exists(mid):
            lo = mid + 1
        else:
            hi = mid
    return lo


def mem(p):
    try:
        mi = psutil.Process(p.pid).memory_info()
        return f"working set {mi.rss/1e6:.0f} MB, private {mi.private/1e6:.0f} MB"
    except psutil.Error:
        return "?"


def wait_all_seeding(p, t0, n, label):
    # Light polling: one request every 2 s ("is there an n-th seeding torrent?"),
    # a full count (~16 requests) only every 30 s for progress.
    last_full = 0.0
    while True:
        try:
            done = len(s.get(f"{api}/torrents/info", params={"filter": "seeding", "limit": 1, "offset": n - 1},
                             timeout=60).json()) > 0
        except requests.RequestException:
            done = False
        if done:
            return time.time() - t0
        if time.time() - last_full >= 30:
            last_full = time.time()
            print(f"  [{label}] {count('seeding')} seeding at {time.time()-t0:.1f}s", flush=True)
        if time.time() - t0 > 3600:
            print(f"  [{label}] gave up after an hour", flush=True)
            return time.time() - t0
        time.sleep(2)


def idle_cpu(p, secs=60):
    pr = psutil.Process(p.pid)
    pr.cpu_percent(None)
    time.sleep(secs)
    return pr.cpu_percent(None)


def shutdown(p):
    t0 = time.time()
    try:
        s.post(f"{api}/app/shutdown", timeout=10)
    except requests.RequestException:
        pass
    p.wait(timeout=1800)
    return time.time() - t0


write_ini()
p, t0, ver = launch()
prefs = s.get(f"{api}/app/preferences").json()
blt = s.get(f"{api}/app/buildInfo").json()
print(f"qBittorrent {ver}, libtorrent {blt.get('libtorrent')}, Qt {blt.get('qt')}; API up {time.time()-t0:.1f}s after launch")
print(f"  queueing={prefs.get('queueing_enabled')} dht={prefs.get('dht')} pex={prefs.get('pex')} lsd={prefs.get('lsd')} "
      f"iface_addr={prefs.get('current_interface_address')}")
assert prefs.get("queueing_enabled") is False, "queueing must be off or qBit only seeds a handful"

if phase == "add":
    tdir, save = sys.argv[5], sys.argv[6]
    files = sorted(glob.glob(os.path.join(tdir, "*.torrent")))
    n = len(files)
    ta = time.time()
    for i in range(0, n, 200):
        batch = files[i:i + 200]
        handles = [("torrents", (os.path.basename(f), open(f, "rb"), "application/x-bittorrent")) for f in batch]
        r = s.post(f"{api}/torrents/add", files=handles,
                   data={"savepath": save, "skip_checking": "true", "autoTMM": "false",
                         "stopped": "false", "paused": "false"}, timeout=600)
        for _, (_, fh, _) in handles:
            fh.close()
        if r.status_code != 200 or r.text.strip() not in ("Ok.", ""):
            print("add failed:", r.status_code, r.text[:200])
        if (i // 200) % 25 == 0:
            print(f"  posted {i+len(batch)} at {time.time()-ta:.1f}s", flush=True)
    t_post = time.time() - ta
    t_all = wait_all_seeding(p, ta, n, "add")
    print(f"[add] {n} posted in {t_post:.1f}s, all seeding {t_all:.1f}s after first add; {mem(p)}")
    print(f"[add] idle CPU over 60s with {n} seeding: {idle_cpu(p):.1f}% of one core; {mem(p)}")
    print(f"[add] shutdown (incl. saving resume data) took {shutdown(p):.1f}s")
else:
    n = int(os.environ.get("N", "30000"))
    t_all = wait_all_seeding(p, t0, n, "restart")
    print(f"[restart] launch -> all {n} seeding: {t_all:.1f}s; {mem(p)}")
    import collections
    tl = time.time(); rows = s.get(f"{api}/torrents/info", timeout=600).json(); tl = time.time() - tl
    print(f"[restart] states: {collections.Counter(x['state'] for x in rows).most_common()}; "
          f"full list over the API: {tl:.1f}s")
    print(f"[restart] idle CPU over 60s with {n} seeding: {idle_cpu(p):.1f}% of one core; {mem(p)}")
    print(f"[restart] shutdown took {shutdown(p):.1f}s")
