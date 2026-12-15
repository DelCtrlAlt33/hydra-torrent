"""After the race: check every client's files on disk against the torrents' own hashes.

  python verify.py WORKDIR      (needs libtorrent, only to read the .torrent files)
"""
import hashlib, json, os, sys
import libtorrent as lt

D = sys.argv[1]
ROOTS = {'hydra': f'{D}/hydra', 'qbittorrent': f'{D}/qb/downloads', 'transmission': f'{D}/tr/downloads'}
picked = json.load(open(f'{D}/picked.json'))


def folder(root, name):
    for base, dirs, _ in os.walk(root):
        if name in dirs:
            return base
    return None


out = {}
print(f"{'pieces that match the torrent':48}" + ''.join(f'{c:>14}' for c in ROOTS))
for p in picked:
    ti = lt.torrent_info(f"{D}/torrents/{p['name']}.torrent")
    fs, row = ti.files(), {}
    for c, root in ROOTS.items():
        base, good = folder(root, ti.name()), 0
        if base:
            for i in range(ti.num_pieces()):
                buf = b''
                for s in ti.map_block(i, 0, ti.piece_size(i)):
                    if fs.file_flags(s.file_index) & fs.flag_pad_file:
                        buf += bytes(s.size)
                        continue
                    path = os.path.join(base, fs.file_path(s.file_index))
                    path = path if os.path.exists(path) else path + '.part' if os.path.exists(path + '.part') else path + '.!qB'
                    try:
                        with open(path, 'rb') as f:
                            f.seek(s.offset)
                            buf += f.read(s.size)
                    except OSError:
                        break
                good += hashlib.sha1(buf).digest() == ti.hash_for_piece(i)
        row[c] = [good, ti.num_pieces()]
    out[ti.name()] = row
    print(f'{ti.name()[:47]:48}' + ''.join(f'{g}/{n}'.rjust(14) for g, n in row.values()))
print(f"{'complete':48}" + ''.join(f'{sum(r[c][0] == r[c][1] for r in out.values())}/{len(picked)}'.rjust(14) for c in ROOTS))
json.dump(out, open(f'{D}/verify.json', 'w'), indent=1)
