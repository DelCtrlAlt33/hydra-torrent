"""How long does libtorrent 2.0 (Hydra's engine) take to hash-check the same 64 KB files here?
Uses torrents 100..139 (not touched by the probes). No seed_mode = full check, like qBit did.
"""
import glob, os, sys, time
import libtorrent as lt
tdir, save = sys.argv[1], sys.argv[2]
files = sorted(glob.glob(os.path.join(tdir, "*.torrent")))[100:140]
ses = lt.session({"listen_interfaces": "127.0.0.1:18099", "enable_dht": False, "enable_lsd": False,
                  "enable_upnp": False, "enable_natpmp": False})
t0 = time.time()
hs = []
for f in files:
    p = lt.add_torrent_params(); p.ti = lt.torrent_info(f); p.save_path = save
    hs.append(ses.add_torrent(p))
while sum(h.status().state == lt.torrent_status.seeding for h in hs) < len(hs):
    time.sleep(0.05)
print(f"libtorrent {lt.__version__}: full hash check of {len(hs)} x 64 KB torrents: {time.time()-t0:.2f}s")
t0 = time.time()
for f in files[:1] + files[1:]:
    with open(f.replace(".torrent", ""), "rb") if False else open(os.path.join(save, os.path.basename(f)[:-8]), "rb") as fh:
        fh.read()
print(f"plain read of the same {len(files)} files: {time.time()-t0:.3f}s")
