"""Build a qBittorrent BT_backup holding the 30k bench torrents, fully seeded, in qBit's own format.

Each .fastresume = Hydra's libtorrent resume data (same pieces, trackers, save path) + the qBt-* keys
qBit 5.3.1 itself wrote for a finished torrent (copied from its own files), state set to what qBit
writes for a finished torrent: all pieces, seed_mode 0, not paused, qBt-seedStatus 1.

py -3.11 build_bt.py RESUME_JSON TORRENT_DIR PROFILE {v2|v1} DATA_DIR

DATA_DIR: the folder holding the seeded files (the bench dataset's data folder).
"""
import base64, json, os, sys
import libtorrent as lt

src, tdir, prof, naming, data_dir = sys.argv[1:6]
out = os.path.join(prof, "qBittorrent", "data", "BT_backup")
os.makedirs(out, exist_ok=True)
save = os.path.abspath(data_dir).replace("\\", "/")
QBT = {
    b"qBt-category": b"", b"qBt-comment": b"", b"qBt-contentLayout": b"Original", b"qBt-downloadPath": b"",
    b"qBt-firstLastPiecePriority": 0, b"qBt-inactiveSeedingTimeLimit": -2, b"qBt-name": b"",
    b"qBt-ratioLimit": -2000, b"qBt-savePath": save.encode(), b"qBt-seedStatus": 1,
    b"qBt-seedingTimeLimit": -2, b"qBt-shareLimitAction": b"Default", b"qBt-shareLimitsMode": b"Default",
    b"qBt-stopCondition": b"None", b"qBt-tags": [],
}
raw = json.load(open(src, encoding="utf-8"))
n = 0
for name, entry in raw.items():
    tfile = os.path.join(tdir, name + ".torrent")
    ih = lt.torrent_info(tfile).info_hashes()
    tid = str(ih.v2)[:40] if naming == "v2" else str(ih.v1)
    r = lt.bdecode(base64.b64decode(entry["resume"]))
    r[b"seed_mode"] = 0
    r[b"paused"] = 0
    r[b"auto_managed"] = 1
    r[b"save_path"] = save.replace("/", "\\").encode()
    assert r[b"pieces"] == b"\x01" * len(r[b"pieces"]), "every piece present"
    r.update(QBT)
    with open(os.path.join(out, tid + ".fastresume"), "wb") as f:
        f.write(lt.bencode(r))
    with open(tfile, "rb") as fi, open(os.path.join(out, tid + ".torrent"), "wb") as fo:
        fo.write(fi.read())
    n += 1
print(f"{prof}: {n} torrents written to BT_backup ({naming} names)")
