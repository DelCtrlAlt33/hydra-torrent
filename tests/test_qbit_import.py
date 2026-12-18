"""Importing a qBittorrent library: no re-download, no hash check, nothing lost.

The BT_backup folders here are built in qBittorrent's format (libtorrent resume data plus qBt-* fields,
.torrent next to it), in both piece formats qBittorrent 5.x writes (libtorrent 2.x packs pieces as bits,
the libtorrent 1.2 build writes a byte per piece).
"""
import base64
import json
import os
import threading
import time

import libtorrent as lt
import pytest
from fastapi import HTTPException

import hydra_daemon as hd
import qbit_import as qi
from daemon_models import QbitImportRequest

PRIV = 'https://priv.example/announce/0123456789abcdef0123456789abcdef'


def _torrent(data_dir, name, size=3 * 16384, private=True, tracker=PRIV):
    path = os.path.join(data_dir, name)
    with open(path, 'wb') as f:
        f.write(os.urandom(size))
    fs = lt.file_storage()
    lt.add_files(fs, path)
    ct = lt.create_torrent(fs, 16384)
    ct.add_tracker(tracker)
    ct.set_priv(private)
    lt.set_piece_hashes(ct, data_dir)
    return lt.torrent_info(lt.bencode(ct.generate()))


def _qbit_entry(folder, ti, save_path, complete=True, paused=False, uploaded=0, seeding=0,
                category='', tags=(), with_torrent=True, byte_per_piece=False, tracker=PRIV, queued=False):
    """Write <id>.fastresume (+ .torrent) the way qBittorrent does."""
    p = lt.add_torrent_params()
    p.ti = ti
    p.info_hashes = ti.info_hashes()     # qBittorrent's files carry the real info-hash
    p.save_path = save_path
    p.trackers = [tracker]
    p.have_pieces = [complete] * ti.num_pieces()
    p.total_uploaded = uploaded
    p.seeding_time = seeding
    p.added_time = 1700000000
    p.completed_time = 1700000100 if complete else 0
    raw = lt.bdecode(lt.write_resume_data_buf(p))
    raw.pop(b'info', None)
    if byte_per_piece:                                   # what the libtorrent 1.2 build writes
        raw[b'pieces'] = bytes([1 if complete else 0]) * ti.num_pieces()
        raw[b'file-version'] = 1
    # stopped by the user: paused, not auto-managed. Waiting in its queue: both.
    raw[b'paused'] = 1 if paused or queued else 0
    raw[b'auto_managed'] = 0 if paused else 1
    if not with_torrent:
        raw[b'name'] = ti.name().encode()    # a magnet's name (dn), as qBittorrent keeps it
    raw.update({b'qBt-savePath': save_path.replace('\\', '/').encode(), b'qBt-category': category.encode(),
                b'qBt-tags': [t.encode() for t in tags], b'qBt-name': b'', b'qBt-seedStatus': 1 if complete else 0})
    tid = str(ti.info_hashes().v1)
    with open(os.path.join(folder, tid + '.fastresume'), 'wb') as f:
        f.write(lt.bencode(raw))
    if with_torrent:
        with open(os.path.join(folder, tid + '.torrent'), 'wb') as f:
            f.write(lt.bencode(lt.create_torrent(ti).generate()))
    return tid


@pytest.mark.parametrize('path, rules, out', [
    ('/downloads/movies/a.mkv', [('/downloads', '/mnt/media')], '/mnt/media/movies/a.mkv'),
    ('/downloads/movies', [('/downloads', '/mnt/x'), ('/downloads/movies', '/films')], '/films'),   # longest wins
    ('/downloadsextra/a', [('/downloads', '/mnt/x')], '/downloadsextra/a'),                       # whole segments
    ('/other/a', [('/downloads', '/mnt/x')], '/other/a'),
])
def test_path_mapping(path, rules, out):
    assert qi.remap(path, rules).replace('\\', '/') == out


def test_path_mapping_ignores_the_kind_of_slash():
    assert qi.remap('D:\\Torrents\\x', [('D:/Torrents', 'E:/T')]).replace('\\', '/') == 'E:/T/x'


@pytest.fixture
def library(tmp_path):
    """A qBittorrent library: complete, missing files, incomplete, paused,
    byte-per-piece, no metadata, unreadable."""
    data = tmp_path / 'data'
    data.mkdir()
    bt = tmp_path / 'BT_backup'
    bt.mkdir()
    d = str(data)
    t = {}
    t['ok'] = _qbit_entry(str(bt), _torrent(d, 'ok.mkv'), d, uploaded=5 * 16384, seeding=7200,
                          category='movies', tags=('keep',))
    gone = _torrent(d, 'gone.mkv')
    os.remove(os.path.join(d, 'gone.mkv'))
    t['gone'] = _qbit_entry(str(bt), gone, d)
    t['half'] = _qbit_entry(str(bt), _torrent(d, 'half.mkv'), d, complete=False)
    t['paused'] = _qbit_entry(str(bt), _torrent(d, 'paused.mkv'), d, paused=True)
    t['lt12'] = _qbit_entry(str(bt), _torrent(d, 'lt12.mkv'), d, byte_per_piece=True)
    t['magnet'] = _qbit_entry(str(bt), _torrent(d, 'magnet.mkv'), d, complete=False, with_torrent=False)
    (bt / 'broken.fastresume').write_bytes(b'not bencoded at all')
    return str(bt), d, t


def test_scan_reads_everything_qbittorrent_knew(library):
    bt, data, t = library
    items = {i.id: i for i in qi.scan(bt)}
    ok = items[t['ok']]
    assert (ok.complete, ok.files_ok, ok.private, ok.paused) == (True, True, True, False)
    assert (ok.uploaded, ok.seeding_time, ok.category, ok.tags) == (5 * 16384, 7200, 'movies', ['keep'])
    assert ok.trackers == [PRIV] and ok.name == 'ok.mkv' and os.path.normpath(ok.save_path) == os.path.normpath(data)
    assert items[t['gone']].files_ok is False and items[t['gone']].missing.endswith('gone.mkv')
    assert items[t['half']].complete is False and items[t['half']].files_ok is None
    assert items[t['paused']].paused is True
    assert items[t['lt12']].complete is True and items[t['lt12']].files_ok is True   # 1.2 piece format
    assert items[t['magnet']].torrent is None and items[t['magnet']].hashes
    assert items['broken'].problem.startswith('unreadable')
    s = qi.summarize(list(items.values()))
    assert (s['torrents'], s['importable'], s['files_missing'], s['no_metadata'], s['unreadable']) == (7, 6, 1, 1, 1)


def test_scan_marks_torrents_hydra_already_has(library):
    bt, _, t = library
    known = {t['ok']}
    items = {i.id: i for i in qi.scan(bt, known_hashes=known)}
    assert items[t['ok']].duplicate and not items[t['half']].duplicate
    assert qi.summarize(list(items.values()))['duplicates'] == 1


def test_a_wrong_path_shows_up_before_importing(library):
    bt, _, t = library
    items = qi.scan(bt, rules=[(library[1], '/nowhere')])
    assert qi.summarize(items)['files_missing'] == 4     # every complete torrent: ok, gone, paused, lt12
    assert all(i.files_ok is False for i in items if i.complete)


def test_resume_data_for_hydra_points_at_the_mapped_path(library):
    bt, data, t = library
    item = next(i for i in qi.scan(bt, rules=[(data, '/mnt/x')]) if i.id == t['ok'])
    p = lt.read_resume_data(qi.resume_for_hydra(item))
    assert p.save_path.replace('\\', '/') == '/mnt/x'
    assert not any(k.startswith(b'qBt-') for k in lt.bdecode(qi.resume_for_hydra(item)))


@pytest.fixture
def engine(tmp_path, monkeypatch):
    eng = hd.TorrentEngine(hd.DaemonStore())
    eng.ses = lt.session({'enable_dht': False, 'listen_interfaces': '127.0.0.1:0',
                          'outgoing_interfaces': '127.0.0.1'})
    monkeypatch.setattr(hd, 'load_config', lambda: {})
    monkeypatch.setattr(hd, '_RESUME_DATA_PATH', str(tmp_path / 'resume_data.json'))
    monkeypatch.setattr(eng, '_monitor_download', lambda *a, **k: None)
    eng.restored.set()                   # as after start-up
    yield eng
    eng._stopping.set()


def test_import_seeds_without_rechecking_and_keeps_what_qbittorrent_knew(library, engine, tmp_path):
    bt, data, t = library
    items = qi.scan(bt)
    result = engine.import_qbit([i for i in items if i.id != 'broken'])
    assert result == {'seeding': 2, 'downloading': 1, 'paused': 1, 'files_missing': 1, 'no_metadata': 1, 'imported': 6}
    ok = engine.store.get('ok.mkv')
    assert (ok['status'], ok['total_uploaded'], ok['qbit_category'], ok['tracker_host']) == ('Seeding', 5 * 16384, 'movies', 'priv.example')
    h = engine.store.get_handle('ok.mkv')
    deadline = time.time() + 10
    while h.status(0).state != lt.torrent_status.seeding and time.time() < deadline:
        time.sleep(0.1)
    s = h.status(0)
    assert s.state == lt.torrent_status.seeding and s.seeding_duration.total_seconds() >= 7200   # seed time kept
    assert [tr['url'] for tr in h.trackers()] == [PRIV]                                            # its own tracker only
    gone = engine.store.get('gone.mkv')
    assert gone['status'] == 'Failed' and 'files not found' in gone['error']
    assert engine.store.get('paused.mkv')['intended_pause'] is True
    assert engine.store.get('half.mkv')['status'] == 'Downloading'
    assert engine.store.get('magnet.mkv')['magnet'].startswith('magnet:?xt=urn:btih:')
    saved = json.load(open(tmp_path / 'resume_data.json', encoding='utf-8'))      # written straight away
    assert {'ok.mkv', 'gone.mkv', 'half.mkv', 'paused.mkv', 'lt12.mkv'} <= set(saved)
    assert lt.read_resume_data(base64.b64decode(saved['ok.mkv']['resume'])).save_path


def test_import_everything_paused_announces_nothing(library, engine):
    """"Import everything paused": nothing is started, so nothing announces to
    a tracker until the user resumes it (a private tracker whose rules don't
    list Hydra yet)."""
    bt, _, _ = library
    result = engine.import_qbit([i for i in qi.scan(bt) if i.id != 'broken'], start_paused=True)
    assert result['seeding'] == 0 and result['downloading'] == 0 and result['paused'] == 4
    ok = engine.store.get('ok.mkv')
    assert ok['status'] in hd.DaemonStore.SEED_STATUSES and ok['intended_pause'] is True
    assert hd.DaemonStore.is_long_term_seed(ok)                         # in the Seeding tab, to resume from there
    h = engine.store.get_handle('ok.mkv')
    time.sleep(1)
    st = h.status(0)
    assert st.flags & lt.torrent_flags.paused and not st.flags & lt.torrent_flags.auto_managed
    assert engine.store.get('half.mkv')['status'] == 'Paused'


def test_importing_twice_adds_nothing_the_second_time(library, engine):
    bt, _, _ = library
    engine.import_qbit([i for i in qi.scan(bt) if not i.problem])
    again = qi.scan(bt, known_hashes=engine.known_hashes())
    assert all(i.duplicate for i in again if not i.problem and i.torrent is not None)


def test_the_api_scans_then_imports(library, engine, monkeypatch):
    bt, _, _ = library
    monkeypatch.setattr(hd, 'engine', engine)
    hd._qbit_job.clear()
    hd._qbit_job['phase'] = 'idle'
    with pytest.raises(HTTPException):
        hd.qbit_start(QbitImportRequest(path=bt))                 # scan first

    def wait(phase):
        t = time.time()
        while hd.qbit_job()['phase'] != phase and time.time() - t < 20:
            time.sleep(0.05)
        return hd.qbit_job()

    hd.qbit_scan(QbitImportRequest(path=bt))
    job = wait('ready')
    assert job['summary']['importable'] == 6 and 'items' not in job
    with pytest.raises(HTTPException):
        hd.qbit_start(QbitImportRequest(path=bt, remap=[['/a', '/b']]))   # different mapping: scan again
    hd.qbit_start(QbitImportRequest(path=bt))
    job = wait('done')
    assert job['result']['imported'] == 6
    with pytest.raises(HTTPException) as e:
        hd.qbit_scan(QbitImportRequest(path=str(bt) + '_nope'))
    assert e.value.status_code == 400


def test_no_scan_while_hydra_is_still_loading_its_torrents(library, engine, monkeypatch):
    """Until its own saved torrents are back, Hydra can't tell which qBittorrent
    torrents it already has, and would import duplicates (found: a scan right
    after a restart recognised 10 of 20)."""
    bt, _, _ = library
    monkeypatch.setattr(hd, 'engine', engine)
    hd._qbit_job.clear()
    hd._qbit_job['phase'] = 'idle'
    engine.restored.clear()
    with pytest.raises(HTTPException) as e:
        hd.qbit_scan(QbitImportRequest(path=bt))
    assert e.value.status_code == 409 and 'still loading' in e.value.detail


# ── The question on an empty Transfers page ──────────────────────────────────

@pytest.fixture
def offer(monkeypatch, tmp_path):
    import threading
    folder = tmp_path / 'BT_backup'
    folder.mkdir()
    for n in range(3):
        (folder / f'{n}.fastresume').write_bytes(b'')
    cfg, names, restored = {}, [], threading.Event()
    restored.set()
    monkeypatch.setattr(qi, 'candidate_dirs', lambda: [str(folder)])
    monkeypatch.setattr(hd, 'load_config', lambda: dict(cfg))
    monkeypatch.setattr(hd, 'save_config_values', lambda v: cfg.update(v))
    monkeypatch.setattr(hd.store, 'all_names', lambda: list(names))
    monkeypatch.setattr(hd.engine, 'restored', restored)
    return hd, names, restored


def test_an_empty_hydra_offers_what_qbittorrent_has(offer):
    assert offer[0].qbit_candidates()['offer'] == 3


def test_no_offer_once_hydra_has_torrents(offer):
    offer[1].append('mine')
    assert offer[0].qbit_candidates()['offer'] == 0


def test_no_thanks_is_for_good(offer):
    offer[0].qbit_no_thanks()
    assert offer[0].qbit_candidates()['offer'] == 0
    assert offer[0].qbit_candidates()['folders'][0]['torrents'] == 3      # Settings still finds it


def test_it_does_not_guess_before_the_saved_torrents_are_loaded(offer):
    offer[2].clear()
    assert offer[0].qbit_candidates()['offer'] is None


def test_it_notices_qbittorrent_is_open(monkeypatch):
    from types import SimpleNamespace
    import psutil
    def running(*names):
        monkeypatch.setattr(psutil, 'process_iter', lambda attrs: [SimpleNamespace(info={'name': n}) for n in names])
        return qi.is_running()
    assert running('explorer.exe', 'qbittorrent.exe')
    assert running('qbittorrent')               # Mac
    assert running('qbittorrent-nox')
    assert not running('explorer.exe', None, 'Hydra Torrent')


def test_torrents_waiting_in_its_queue_are_not_paused(tmp_path, engine):
    """qBittorrent runs a few at a time and saves the rest as paused and
    auto-managed. Hydra took that for "the user stopped it", so most of a big
    library came in paused."""
    bt, data = tmp_path / 'BT_backup', tmp_path / 'data'
    bt.mkdir()
    data.mkdir()
    for name, how in (('waiting.mkv', {'queued': True}), ('stopped.mkv', {'paused': True})):
        _qbit_entry(str(bt), _torrent(str(data), name), str(data), **how)
    result = engine.import_qbit(qi.scan(str(bt)))
    assert (result['seeding'], result['paused']) == (1, 1)
    assert engine.store.get('waiting.mkv')['paused'] is False
    assert engine.store.get('stopped.mkv')['paused'] is True
    time.sleep(1)
    assert not engine.store.get_handle('waiting.mkv').status(0).flags & lt.torrent_flags.paused


def test_an_old_torrent_is_not_organized_like_a_new_download(tmp_path, engine, monkeypatch):
    """Stopped in qBittorrent, imported, Hydra restarted, resumed: Hydra took
    it for a download that had just finished, and moved the files to Plex."""
    organized = []
    monkeypatch.setattr(engine, '_post_download', lambda name, handle: organized.append(name))
    bt, data = tmp_path / 'BT_backup', tmp_path / 'data'
    bt.mkdir()
    data.mkdir()
    _qbit_entry(str(bt), _torrent(str(data), 'old.mkv'), str(data), paused=True)
    engine.import_qbit(qi.scan(str(bt)))
    engine.store.update('old.mkv', status='Paused')              # what a restart finds
    handle = engine.store.get_handle('old.mkv')
    # the real one: the fixture above switches it off
    threading.Thread(target=hd.TorrentEngine._monitor_download, args=(engine, 'old.mkv', handle, 3 * 16384),
                     daemon=True).start()
    engine.resume('old.mkv')
    deadline = time.time() + 20
    while time.time() < deadline and engine.store.get('old.mkv')['status'] != 'Seeding':
        time.sleep(0.2)
    time.sleep(5)
    entry = engine.store.get('old.mkv')
    assert entry['status'] == 'Seeding' and entry['completed_at'] == 1700000100
    assert organized == []
