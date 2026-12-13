"""Does qBit honour skip_checking? Add 20 torrents to a fresh throwaway profile, look at their states.

py -3.11 qb_probe.py EXE PROFILE PORT TORRENT_DIR SAVE_PATH
"""
import collections, glob, os, subprocess, sys, time
import requests
sys.argv = [sys.argv[0], "probe"] + sys.argv[1:]
exec(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "qb_bench.py"), encoding="utf-8").read().split("write_ini()\np, t0, ver = launch()")[0])

tdir, save = sys.argv[5], sys.argv[6]
write_ini()
p, t0, ver = launch()
files = sorted(glob.glob(os.path.join(tdir, "*.torrent")))[:20]
for f in files[:10]:   # one per request
    with open(f, "rb") as fh:
        r = s.post(f"{api}/torrents/add", files=[("torrents", (os.path.basename(f), fh, "application/x-bittorrent"))],
                   data={"savepath": save, "skip_checking": "true", "autoTMM": "false"})
batch = [("torrents", (os.path.basename(f), open(f, "rb"), "application/x-bittorrent")) for f in files[10:]]
r = s.post(f"{api}/torrents/add", files=batch, data={"savepath": save, "skip_checking": "true", "autoTMM": "false"})
print("batch add reply:", r.status_code, r.text[:300])
for wait in (1, 5, 15):
    time.sleep(wait)
    rows = s.get(f"{api}/torrents/info").json()
    print(f"after +{wait}s: {collections.Counter(x['state'] for x in rows)}")
x = rows[0]
print({k: x.get(k) for k in ("name", "state", "progress", "save_path", "content_path", "seq_dl", "auto_tmm")})
try:
    s.post(f"{api}/app/shutdown", timeout=10)
except requests.RequestException:
    pass
p.wait(timeout=120)
log = os.path.join(prof, "qBittorrent", "data", "logs", "qbittorrent.log")
print("".join(l for l in open(log, encoding="utf-8", errors="replace") if "Added new torrent" not in l)[-2500:])
