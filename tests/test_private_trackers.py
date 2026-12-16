"""Private torrents must only be announced to their own tracker.

Found 2026-12-11 while preparing answers about private trackers: Hydra added
its public tracker list to every torrent, private ones included. Announcing a
private torrent publicly leaks what the private tracker has and gets the
user's account banned, and libtorrent doesn't prevent it (checked below with
real torrents, no mocks).
"""
import os
import re

import pytest

lt = pytest.importorskip("libtorrent")   # real torrents; CI runs without libtorrent

import hydra_daemon as hd

OWN = 'http://private.example/announce?passkey=abc'


@pytest.fixture(scope="module")
def make_ti(tmp_path_factory):
    d = tmp_path_factory.mktemp("pt")
    f = d / "x.bin"
    f.write_bytes(os.urandom(70000))

    def make(private):
        fs = lt.file_storage()
        lt.add_files(fs, str(f))
        ct = lt.create_torrent(fs)
        ct.add_tracker(OWN)
        ct.set_priv(private)
        lt.set_piece_hashes(ct, str(d))
        return lt.torrent_info(lt.bencode(ct.generate()))
    return make, str(d)


@pytest.fixture(scope="module")
def ses():
    return lt.session({'enable_dht': False, 'listen_interfaces': '127.0.0.1:0'})


def _add(ses, ti, save):
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = save
    return ses.add_torrent(p)


def _urls(h):
    return [t['url'] for t in h.trackers()]


def test_no_public_trackers_for_a_private_torrent(make_ti):
    make, _ = make_ti
    assert hd._extra_trackers_for(make(True)) == []
    assert hd._extra_trackers_for(make(False)) == hd._TRACKERS
    assert hd._extra_trackers_for(None) == hd._TRACKERS   # magnet, metadata unknown


def test_private_magnet_drops_the_public_list_once_metadata_arrives(make_ti, ses):
    make, save = make_ti
    ti = make(True)
    h = _add(ses, ti, save)
    for t in hd._TRACKERS:               # added up front, as for any magnet
        h.add_tracker({'url': t})
    hd._settle_extra_trackers(h, ti)
    assert _urls(h) == [OWN]
    ses.remove_torrent(h)


def test_public_magnet_keeps_the_public_list(make_ti, ses):
    make, save = make_ti
    ti = make(False)
    h = _add(ses, ti, save)
    hd._settle_extra_trackers(h, ti)
    assert _urls(h)[0] == OWN and set(hd._TRACKERS) <= set(_urls(h))
    ses.remove_torrent(h)


def test_restoring_a_private_torrent_announced_by_an_older_version_cleans_it(make_ti, ses):
    # Restore sets params.trackers from _extra_trackers_for(ti); for a
    # private torrent that's empty, which replaces the public trackers an
    # older Hydra saved in its resume data while the own tracker stays.
    make, save = make_ti
    ti = make(True)
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = save
    p.trackers = hd._extra_trackers_for(ti)
    h = ses.add_torrent(p)
    assert _urls(h) == [OWN]
    ses.remove_torrent(h)


def test_every_add_path_asks_before_adding_the_public_list():
    # Guard against a new add path adding _TRACKERS blindly. The only places
    # allowed to add them: _settle_extra_trackers (metadata known) and
    # _magnet_params (a magnet that doesn't look private). Settled from
    # add_magnet, commit_preview and _monitor_download (restored magnets).
    src = open(hd.__file__, encoding='utf-8').read()
    assert len(re.findall(r'for tracker in _TRACKERS:', src)) == 1, \
        "a new add path adds the public trackers without checking for a private torrent"
    assert len(re.findall(r'\+ _TRACKERS\)', src)) == 1, \
        "only _magnet_params may put the public list on a magnet"
    assert len(re.findall(r'^\s+_settle_extra_trackers\(handle, ti\)$', src, re.M)) == 3
    assert len(re.findall(r'= _magnet_params\(', src)) == 3   # add_magnet, preview_magnet, restore
    assert 'add_magnet_uri' not in src, "add the magnet with _magnet_params, guard set before it starts"


UNIT3D = 'https://tracker.example/announce/0123456789abcdef0123456789abcdef'
GAZELLE = 'https://flacs.example/0123456789abcdef0123456789abcdef/announce'
PUBLIC = ['udp://tracker.opentrackr.org:1337/announce', 'http://bt1.archive.org:6969/announce',
          'https://tracker.gbitt.info:443/announce', 'udp://open.stealth.si:80/announce']


def _magnet(*trackers):
    from urllib.parse import quote
    return 'magnet:?xt=urn:btih:' + 'ab' * 20 + '&dn=x' + ''.join('&tr=' + quote(t, safe='') for t in trackers)


def test_magnets_from_private_trackers_are_recognised():
    """Found 2026-12-12: magnets got Hydra's public trackers (and DHT) until
    their metadata showed they were private. A private tracker's announce URL
    carries the user's passkey; that is what gives a magnet away."""
    for url in (UNIT3D, GAZELLE, OWN, 'https://t.example/announce.php?torrent_pass=abc',
                'https://t.example/announce?pid=1'):
        assert hd._magnet_may_be_private([url]), url
    assert not hd._magnet_may_be_private(PUBLIC)
    assert not hd._magnet_may_be_private([])                 # DHT-only magnet: never private
    assert hd._magnet_may_be_private(PUBLIC + [UNIT3D])      # any one private tracker is enough


def test_private_looking_magnet_starts_guarded_with_its_own_tracker_only():
    p = hd._magnet_params(_magnet(UNIT3D))
    assert p.flags & hd._PRIVATE_GUARD == hd._PRIVATE_GUARD   # no DHT, local discovery, peer exchange
    assert list(p.trackers) == [UNIT3D]


def test_public_magnet_starts_with_the_public_list_and_no_guard():
    p = hd._magnet_params(_magnet(PUBLIC[0]))
    assert p.flags & hd._PRIVATE_GUARD == 0
    assert list(p.trackers)[0] == PUBLIC[0] and set(hd._TRACKERS) <= set(p.trackers)


def test_metadata_showing_a_public_torrent_lifts_the_guard(make_ti, ses):
    make, save = make_ti
    ti = make(False)
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = save
    p.flags |= hd._PRIVATE_GUARD                 # as a private-looking magnet was added
    h = ses.add_torrent(p)
    hd._settle_extra_trackers(h, ti)
    assert h.flags() & hd._PRIVATE_GUARD == 0
    assert set(hd._TRACKERS) <= set(_urls(h))
    ses.remove_torrent(h)


def test_metadata_showing_a_private_torrent_keeps_the_guard(make_ti, ses):
    make, save = make_ti
    ti = make(True)
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = save
    p.flags |= hd._PRIVATE_GUARD
    h = ses.add_torrent(p)
    hd._settle_extra_trackers(h, ti)
    assert h.flags() & hd._PRIVATE_GUARD == hd._PRIVATE_GUARD
    assert _urls(h) == [OWN]
    ses.remove_torrent(h)


def _restore_through_hydra(monkeypatch, make_ti, private, saved_trackers):
    """Hydra's real _resume_persisted() with resume data as libtorrent saves it.
    The session can't reach anything (bound to loopback), so no real announces."""
    make, save = make_ti
    ti = make(private)
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = save
    p.trackers = saved_trackers
    p.have_pieces = [True] * ti.num_pieces()
    blob = lt.write_resume_data_buf(p)
    eng = hd.TorrentEngine(hd.DaemonStore())
    eng.ses = lt.session({'enable_dht': False, 'listen_interfaces': '127.0.0.1:0',
                          'outgoing_interfaces': '127.0.0.1'})
    eng.store.add('t', '', ti.total_size(), None)
    eng.store.update('t', status='Seeding', save_path=save)
    monkeypatch.setattr(hd, 'load_config', lambda: {})
    monkeypatch.setattr(eng, '_load_resume_data', lambda: {'t': {
        'resume': blob, 'metadata': lt.bencode({b'info': lt.bdecode(bytes(ti.info_section()))})}})
    monkeypatch.setattr(eng, '_monitor_seeding', lambda name, handle: None)
    eng._resume_persisted()
    return _urls(eng.store.get_handle('t'))


def test_restart_keeps_a_private_torrents_own_tracker(monkeypatch, make_ti):
    """Found 2026-12-12: after read_resume_data(), params.trackers replaces
    every tracker, the .torrent's own included. v1.4.45 put only Hydra's public
    list there, so after a restart a private torrent announced to 11 public
    trackers and never to its own; the first fix left it no tracker at all."""
    assert _restore_through_hydra(monkeypatch, make_ti, True, [OWN]) == [OWN]


def test_restart_cleans_the_public_list_off_a_private_torrent(monkeypatch, make_ti):
    saved = [OWN] + hd._TRACKERS                  # what v1.4.45 left in its resume data
    assert _restore_through_hydra(monkeypatch, make_ti, True, saved) == [OWN]


def test_restart_keeps_a_public_torrents_own_tracker_and_adds_the_list(monkeypatch, make_ti):
    urls = _restore_through_hydra(monkeypatch, make_ti, False, [OWN])
    # Not "first": libtorrent moves a tracker that answers to the front.
    assert {OWN, *hd._TRACKERS} <= set(urls)


def test_adding_the_torrent_again_repairs_trackers_lost_to_v1_4_45(monkeypatch, make_ti):
    """v1.4.45 saved a restored torrent with Hydra's public list instead of its
    own tracker, so Hydra can't restore that tracker by itself. Adding the same
    .torrent again must put it back (and take the public list off a private one)."""
    make, save = make_ti
    ti = make(True)
    eng = hd.TorrentEngine(hd.DaemonStore())
    eng.ses = lt.session({'enable_dht': False, 'listen_interfaces': '127.0.0.1:0',
                          'outgoing_interfaces': '127.0.0.1'})
    monkeypatch.setattr(hd, 'load_config', lambda: {})
    monkeypatch.setattr(eng, '_monitor_download', lambda *a, **k: None)
    data = lt.bencode(lt.create_torrent(ti).generate())
    name = eng.add_torrent_file(data, 'x.torrent')
    h = eng.store.get_handle(name)
    h.replace_trackers([lt.announce_entry(u) for u in hd._TRACKERS])    # what v1.4.45 left behind
    assert eng.add_torrent_file(data, 'x.torrent') == name               # same torrent, not a second one
    assert _urls(h) == [OWN]
