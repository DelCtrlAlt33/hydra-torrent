"""Read a qBittorrent library (its BT_backup folder) so Hydra can take it over.

qBittorrent keeps one <id>.fastresume (libtorrent's own resume data plus qBittorrent's qBt-* fields) and,
once the metadata is known, one <id>.torrent per torrent. This module only reads them: qBittorrent's folder
is never written to. It works out, per torrent, where its files are (with optional path mapping, for a
qBittorrent that ran in Docker or on another machine), whether they are there, and whether Hydra already
has it. The engine does the adding (TorrentEngine.import_qbit).
"""
import os
from dataclasses import dataclass, field
from typing import Callable, Iterable, List, Optional, Tuple

import libtorrent as lt

FASTRESUME = '.fastresume'


def candidate_dirs() -> List[str]:
    """Where qBittorrent usually keeps BT_backup, that exist here."""
    home = os.path.expanduser('~')
    places = []
    if os.environ.get('LOCALAPPDATA'):
        places.append(os.path.join(os.environ['LOCALAPPDATA'], 'qBittorrent', 'BT_backup'))
    places += [
        os.path.join(home, '.local', 'share', 'qBittorrent', 'BT_backup'),
        os.path.join(home, '.local', 'share', 'data', 'qBittorrent', 'BT_backup'),   # older versions
        os.path.join(home, 'Library', 'Application Support', 'qBittorrent', 'BT_backup'),
        '/config/qBittorrent/BT_backup',              # linuxserver/qbittorrent container
        '/config/data/qBittorrent/BT_backup',
        '/config/data/BT_backup',                     # hotio/qbittorrent container
    ]
    seen, out = set(), []
    for p in places:
        p = os.path.normpath(p)
        if p not in seen and os.path.isdir(p):
            seen.add(p)
            out.append(p)
    return out


def is_running() -> bool:
    """Is qBittorrent open on this computer? It saves the latest state of its
    torrents when it closes, and the same torrent must not run in two clients."""
    try:
        import psutil
        return any((p.info.get('name') or '').lower().startswith('qbittorrent')
                   for p in psutil.process_iter(['name']))
    except Exception:
        return False


def remap(path: str, rules: Iterable[Tuple[str, str]]) -> str:
    """Rewrite the start of a path: ('/downloads', '/mnt/media') turns
    /downloads/movies into /mnt/media/movies. The longest matching rule wins.
    Matching ignores the kind of slash, and case on Windows."""
    if not path:
        return path
    norm = path.replace('\\', '/')
    key = norm.lower() if os.name == 'nt' else norm
    best = None
    for src, dst in rules or ():
        s = (src or '').replace('\\', '/').rstrip('/')
        if not s:
            continue
        k = s.lower() if os.name == 'nt' else s
        if key == k or key.startswith(k + '/'):
            if best is None or len(s) > len(best[0]):
                best = (s, dst)
    if best is None:
        return path
    rest = norm[len(best[0]):]
    out = (best[1] or '').replace('\\', '/').rstrip('/') + rest
    return os.path.normpath(out)


@dataclass
class QbitTorrent:
    id: str                         # qBittorrent's file name (an info-hash)
    name: str = ''
    size: int = 0
    complete: bool = False
    paused: bool = False
    save_path: str = ''             # where Hydra will look (after path mapping)
    qbit_save_path: str = ''        # what qBittorrent had
    files_ok: Optional[bool] = None  # None: not checked (incomplete, or no metadata)
    missing: str = ''               # first file not found, for the preview
    private: bool = False
    trackers: List[str] = field(default_factory=list)
    uploaded: int = 0
    downloaded: int = 0
    seeding_time: int = 0
    added_time: int = 0
    completed_time: int = 0
    category: str = ''
    tags: List[str] = field(default_factory=list)
    hashes: Tuple[str, ...] = ()    # v1 and truncated v2 info-hash, hex
    duplicate: bool = False         # Hydra already has it
    problem: str = ''               # unreadable, or similar: skipped
    fastresume: bytes = b''
    torrent: Optional[bytes] = None


def _s(v) -> str:
    if isinstance(v, bytes):
        return v.decode('utf-8', 'replace')
    return v if isinstance(v, str) else ''


def _file_check(ti, save_path: str, renamed: dict) -> Tuple[bool, str]:
    """All files there with the right size? (A full hash check is what
    'recheck' does later; this only catches missing or wrong-size files.)"""
    fs = ti.files()
    for i in range(fs.num_files()):
        rel = renamed.get(i) or fs.file_path(i)
        path = rel if os.path.isabs(rel) else os.path.join(save_path, rel)
        try:
            if os.path.getsize(path) != fs.file_size(i):
                return False, path
        except OSError:
            return False, path
    return True, ''


def read_one(folder: str, file_name: str, rules=(), check_files: bool = True) -> QbitTorrent:
    tid = file_name[:-len(FASTRESUME)]
    item = QbitTorrent(id=tid)
    try:
        with open(os.path.join(folder, file_name), 'rb') as f:
            item.fastresume = f.read()
        raw = lt.bdecode(item.fastresume)
        if not isinstance(raw, dict):
            raise ValueError('not a resume file')
        params = lt.read_resume_data(item.fastresume)
    except Exception as e:
        item.problem = f'unreadable ({e})'
        return item
    tpath = os.path.join(folder, tid + '.torrent')
    ti = None
    if os.path.exists(tpath):
        try:
            with open(tpath, 'rb') as f:
                item.torrent = f.read()
            ti = lt.torrent_info(item.torrent)
        except Exception as e:
            item.problem = f'unreadable .torrent ({e})'
            return item
    item.qbit_save_path = _s(params.save_path) or _s(raw.get(b'qBt-savePath'))
    item.save_path = remap(item.qbit_save_path, rules)
    item.name = _s(raw.get(b'qBt-name')) or (ti.name() if ti else '') or _s(params.name) or tid
    # Paused and auto-managed: waiting its turn in qBittorrent's queue (it runs
    # only a few at a time), not stopped by the user. Its own code reads it so.
    item.paused = bool(raw.get(b'paused', 0)) and not raw.get(b'auto_managed', 0)
    item.trackers = [t for t in params.trackers]
    item.uploaded = int(params.total_uploaded or 0)
    item.downloaded = int(params.total_downloaded or 0)
    item.seeding_time = int(params.seeding_time or 0)
    item.added_time = int(params.added_time or 0)
    item.completed_time = int(params.completed_time or 0)
    item.category = _s(raw.get(b'qBt-category'))
    item.tags = [_s(t) for t in (raw.get(b'qBt-tags') or [])]
    hashes = []
    if ti is not None:
        ih = ti.info_hashes()
        if ih.has_v1():
            hashes.append(str(ih.v1))
        if ih.has_v2():
            hashes.append(str(ih.v2)[:40])
    else:
        # No .torrent (qBittorrent never got the metadata): read_resume_data
        # leaves the info-hash empty then, so take it from the file itself.
        v1, v2 = raw.get(b'info-hash'), raw.get(b'info-hash2')
        if isinstance(v1, bytes) and len(v1) == 20 and any(v1):
            hashes.append(v1.hex())
        if isinstance(v2, bytes) and len(v2) == 32 and any(v2):
            hashes.append(v2.hex()[:40])
        if not item.name or item.name == tid:
            item.name = _s(raw.get(b'name')) or tid
    if not hashes:
        item.problem = 'no info-hash in it'
    item.hashes = tuple(hashes)
    if ti is not None:
        item.size = ti.total_size()
        item.private = bool(ti.priv())
        have = params.have_pieces
        item.complete = ti.num_pieces() > 0 and sum(1 for p in have if p) >= ti.num_pieces()
        if check_files and item.complete:
            renamed = {int(k): _s(v) for k, v in dict(params.renamed_files).items()}
            item.files_ok, item.missing = _file_check(ti, item.save_path, renamed)
    return item


def scan(folder: str, rules=(), check_files: bool = True, known_hashes=frozenset(),
         progress: Optional[Callable[[int, int], None]] = None) -> List[QbitTorrent]:
    """Every torrent in a BT_backup folder. known_hashes: info-hashes Hydra
    already has (those are marked duplicate)."""
    names = sorted(n for n in os.listdir(folder) if n.endswith(FASTRESUME))
    out = []
    for i, n in enumerate(names):
        item = read_one(folder, n, rules, check_files)
        item.duplicate = any(h in known_hashes for h in item.hashes)
        out.append(item)
        if progress and (i % 200 == 0 or i == len(names) - 1):
            progress(i + 1, len(names))
    return out


def summarize(items: List[QbitTorrent], sample: int = 20) -> dict:
    """What the preview shows."""
    importable = [t for t in items if not t.problem and not t.duplicate]
    missing = [t for t in importable if t.files_ok is False]
    return {
        'torrents': len(items),
        'importable': len(importable),
        'complete': sum(1 for t in importable if t.complete),
        'incomplete': sum(1 for t in importable if not t.complete and t.torrent is not None),
        'no_metadata': sum(1 for t in importable if t.torrent is None),
        'files_missing': len(missing),
        'duplicates': sum(1 for t in items if t.duplicate),
        'unreadable': sum(1 for t in items if t.problem),
        'private': sum(1 for t in importable if t.private),
        'size': sum(t.size for t in importable),
        'uploaded': sum(t.uploaded for t in importable),
        'missing_examples': [{'name': t.name, 'path': t.missing, 'qbit_path': t.qbit_save_path}
                             for t in missing[:sample]],
        'unreadable_examples': [{'file': t.id + FASTRESUME, 'problem': t.problem}
                                for t in items if t.problem][:sample],
        # save paths qBittorrent used, most common first: what path mapping is about
        'save_paths': _common([t.qbit_save_path for t in importable], 8),
    }


def _common(values, n):
    counts = {}
    for v in values:
        counts[v] = counts.get(v, 0) + 1
    return [{'path': k, 'torrents': c} for k, c in sorted(counts.items(), key=lambda kv: -kv[1])[:n]]


def resume_for_hydra(item: QbitTorrent, paused: bool = False) -> bytes:
    """qBittorrent's resume data with the save path Hydra will use (after path
    mapping). qBittorrent's own qBt-* fields are dropped; libtorrent ignores
    them anyway. paused: added paused, so it doesn't announce to its tracker
    even once (pausing right after adding can be too late for that)."""
    raw = lt.bdecode(item.fastresume)
    clean = {k: v for k, v in raw.items() if not k.startswith(b'qBt-')}
    clean[b'save_path'] = item.save_path.encode('utf-8')
    if paused:
        clean[b'paused'] = 1
        clean[b'auto_managed'] = 0
    else:
        clean[b'paused'] = 0
    return lt.bencode(clean)
