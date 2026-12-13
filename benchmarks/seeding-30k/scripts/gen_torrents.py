"""Rebuild .torrent files for the 30k bench from Hydra's saved metadata (same info dict = same info-hash).

py -3.11 gen_torrents.py RESUME_DATA_JSON OUT_DIR
"""
import base64, json, os, sys
import libtorrent as lt

src, out = sys.argv[1], sys.argv[2]
os.makedirs(out, exist_ok=True)
raw = json.load(open(src, encoding="utf-8"))
n = 0
for name, entry in raw.items():
    meta = lt.bdecode(base64.b64decode(entry["metadata"]))
    info = meta[b"info"] if b"info" in meta else meta["info"]
    t = {b"announce": b"http://127.0.0.1:9/announce", b"info": info}   # same tracker Hydra's bench used
    with open(os.path.join(out, name + ".torrent"), "wb") as f:
        f.write(lt.bencode(t))
    n += 1
# sanity: first file parses, is private, single file
ti = lt.torrent_info(os.path.join(out, next(iter(raw)) + ".torrent"))
print(f"wrote {n} .torrent files; sample: {ti.name()} private={ti.priv()} files={ti.num_files()} hash={ti.info_hash()}")
