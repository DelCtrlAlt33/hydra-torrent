"""Failed seeds stay visible and can be fixed.

Found 2026-12-12 with the Seeding tab demo: a seed whose files went missing was marked Failed, dropped
from libtorrent (so "recheck" had nothing to act on) and, because only some states are saved, forgotten at
the next restart, so the PROBLEMS filter lost exactly the torrents that need attention.
"""
import json
import os
import time

import libtorrent as lt
import pytest

import hydra_daemon as hd


def test_a_failed_seed_is_saved_but_a_failed_download_is_not(tmp_path):
    store = hd.DaemonStore()
    store.add('failed seed', '', 1, None)
    store.update('failed seed', status='Failed', error='file not found', completed_at=0.0)
    store.add('failed download', '', 1, None)
    store.update('failed download', status='Failed', error='disk full')
    path = tmp_path / 'transfers.json'
    store.save(str(path))
    saved = json.loads(path.read_text(encoding='utf-8'))
    assert set(saved) == {'failed seed'}
    assert saved['failed seed']['error'] == 'file not found'


def test_a_seed_that_fails_is_paused_not_dropped(monkeypatch):
    class _Status:
        error = 'file not found'

    class _Handle:
        paused = False
        def status(self, flags=None):
            return _Status()
        def pause(self):
            _Handle.paused = True

    class _Session:
        removed = False
        def remove_torrent(self, *a):
            _Session.removed = True

    eng = hd.TorrentEngine(hd.DaemonStore())
    eng.ses = _Session()
    h = _Handle()
    eng.store.add('seed', '', 100, h)
    eng.store.update('seed', status='Seeding', completed_at=0.0)
    state = {'total_size': 100, 'upload_offset': 0, 'prev_bytes': None, 'prev_time': None}
    assert eng._seed_tick('seed', h, state, {}) is False
    assert _Handle.paused and not _Session.removed
    t = eng.store.get('seed')
    assert (t['status'], t['error'], t['paused']) == ('Failed', 'file not found', True)
    assert eng.store.get_handle('seed') is h                  # still there to recheck or remove


@pytest.fixture
def real(tmp_path, monkeypatch):
    """A real libtorrent session (loopback only) and one finished torrent on disk."""
    data = tmp_path / 'data'
    data.mkdir()
    f = data / 'film.bin'
    f.write_bytes(os.urandom(5 * 16384))
    fs = lt.file_storage()
    lt.add_files(fs, str(f))
    ct = lt.create_torrent(fs, 16384)
    ct.add_tracker('https://priv.example/announce/0123456789abcdef0123456789abcdef')
    ct.set_priv(True)
    lt.set_piece_hashes(ct, str(data))
    ti = lt.torrent_info(lt.bencode(ct.generate()))
    eng = hd.TorrentEngine(hd.DaemonStore())
    eng.ses = lt.session({'enable_dht': False, 'listen_interfaces': '127.0.0.1:0',
                          'outgoing_interfaces': '127.0.0.1'})
    monkeypatch.setattr(hd, 'load_config', lambda: {})
    yield eng, ti, str(data), f
    eng._stopping.set()


def _wait(pred, secs=20):
    t = time.time()
    while time.time() - t < secs:
        if pred():
            return True
        time.sleep(0.2)
    return False


def test_a_failed_seed_comes_back_after_a_restart(real, monkeypatch):
    eng, ti, data, _ = real
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = data
    p.have_pieces = [True] * ti.num_pieces()
    blob = lt.write_resume_data_buf(p)
    eng.store.add('film', '', ti.total_size(), None)
    eng.store.update('film', status='Failed', error='file not found', completed_at=0.0, save_path=data)
    monkeypatch.setattr(eng, '_load_resume_data', lambda: {'film': {
        'resume': blob, 'metadata': lt.bencode({b'info': lt.bdecode(bytes(ti.info_section()))})}})
    started = []
    monkeypatch.setattr(eng, '_monitor_seeding', lambda *a: started.append(a))
    eng._resume_persisted()
    t = eng.store.get('film')
    h = eng.store.get_handle('film')
    assert h is not None and (t['status'], t['error'], t['paused']) == ('Failed', 'file not found', True)
    assert h.flags() & lt.torrent_flags.paused and h.flags() & lt.torrent_flags.upload_mode
    assert not started                                         # not seeding until it is fixed


def _failed_seed(eng, ti, data):
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = data
    p.flags = (p.flags | lt.torrent_flags.upload_mode | lt.torrent_flags.paused) & ~lt.torrent_flags.auto_managed
    h = eng.ses.add_torrent(p)
    eng.store.add('film', '', ti.total_size(), h)
    eng.store.update('film', status='Failed', error='file not found', completed_at=0.0, paused=True)
    return h


def test_recheck_brings_a_fixed_seed_back(real, monkeypatch):
    eng, ti, data, _ = real
    seeding = []
    monkeypatch.setattr(eng, '_monitor_seeding', lambda name, handle: seeding.append(name))
    _failed_seed(eng, ti, data)                                # the files are all there
    assert eng.retry_failed_seed('film')
    assert _wait(lambda: eng.store.get('film')['status'] == 'Seeding')
    assert eng.store.get('film')['error'] is None and seeding == ['film']


def test_recheck_of_a_seed_still_missing_its_files_says_so_and_downloads_nothing(real, monkeypatch):
    eng, ti, data, f = real
    f.unlink()
    h = _failed_seed(eng, ti, data)
    assert eng.retry_failed_seed('film')
    assert _wait(lambda: eng.store.get('film')['status'] == 'Failed')
    t = eng.store.get('film')
    assert '100% of its data is missing' in t['error'] and t['paused']
    assert h.status(0).total_payload_download == 0             # upload mode: never downloads
    assert h.flags() & lt.torrent_flags.upload_mode


def test_retry_only_applies_to_failed_seeds(real):
    eng, ti, data, _ = real
    h = _failed_seed(eng, ti, data)
    eng.store.update('film', status='Seeding', error=None)
    assert eng.retry_failed_seed('film') is False
    assert eng.retry_failed_seed('not here') is False


def _restore_seed(eng, ti, data, monkeypatch):
    """Restore 'film' as a seed from resume data that says every piece is there."""
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = data
    p.have_pieces = [True] * ti.num_pieces()
    blob = lt.write_resume_data_buf(p)
    eng.store.add('film', '', ti.total_size(), None)
    eng.store.update('film', status='Seeding', completed_at=0.0, save_path=data)
    monkeypatch.setattr(eng, '_load_resume_data', lambda: {'film': {
        'resume': blob, 'metadata': lt.bencode({b'info': lt.bdecode(bytes(ti.info_section()))})}})
    monkeypatch.setattr(eng, '_monitor_seeding', lambda *a: None)
    eng._resume_persisted()
    h = eng.store.get_handle('film')
    checking = (lt.torrent_status.checking_files, lt.torrent_status.checking_resume_data)
    assert _wait(lambda: h.status(0).state not in checking)
    time.sleep(0.5)
    return h


def test_a_seed_restored_without_its_files_is_marked_failed_not_seeding(real, monkeypatch):
    """libtorrent doesn't call missing files an error at a restart: it rejects
    the resume data and treats the torrent as incomplete. It kept showing
    "Seeding" (found testing an upgrade in Docker without the media mounted)."""
    eng, ti, data, f = real
    f.unlink()
    h = _restore_seed(eng, ti, data, monkeypatch)
    state = {'total_size': ti.total_size(), 'upload_offset': 0, 'prev_bytes': None, 'prev_time': None}
    assert eng._seed_tick('film', h, state, {}) is False
    t = eng.store.get('film')
    assert t['status'] == 'Failed' and t['paused'] and 'not mounted' in t['error']
    assert h.flags() & lt.torrent_flags.upload_mode and h.status(0).total_payload_download == 0
    assert eng.retry_failed_seed('film')                       # and "recheck" applies to it


def test_a_seed_restored_with_its_files_keeps_seeding(real, monkeypatch):
    eng, ti, data, _ = real
    h = _restore_seed(eng, ti, data, monkeypatch)
    state = {'total_size': ti.total_size(), 'upload_offset': 0, 'prev_bytes': None, 'prev_time': None}
    assert eng._seed_tick('film', h, state, {}) is not False
    assert eng.store.get('film')['status'] == 'Seeding'
