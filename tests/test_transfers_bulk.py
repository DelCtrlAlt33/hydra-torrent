"""Removing many transfers at once, with or without their files.

Transfers had no way to remove more than one torrent at a time, and the page
could not delete files at all (the X always kept them). Real torrents with
real files here: this is the code that deletes people's downloads."""
import os
import time

import pytest

lt = pytest.importorskip("libtorrent")
pytest.importorskip("fastapi")
import hydra_daemon as hd  # noqa: E402
from daemon_models import TransfersBulkRequest, TransferState  # noqa: E402


@pytest.fixture
def seeds(tmp_path, monkeypatch):
    """Six finished torrents in one folder, next to a file that isn't Hydra's."""
    store = hd.DaemonStore()
    eng = hd.TorrentEngine(store)
    eng._create_session("127.0.0.1")
    monkeypatch.setattr(hd, "store", store)
    monkeypatch.setattr(hd, "engine", eng)
    monkeypatch.setattr(hd, "load_config", lambda: {})
    (tmp_path / "mine.txt").write_text("not a download")
    for i in range(6):
        d = tmp_path / f"book{i}"
        d.mkdir()
        (d / "a.mp3").write_bytes(os.urandom(40000))
        fs = lt.file_storage()
        fs.add_file(f"book{i}/a.mp3", 40000)
        c = lt.create_torrent(fs)
        lt.set_piece_hashes(c, str(tmp_path))
        p = lt.add_torrent_params()
        p.ti = lt.torrent_info(lt.bencode(c.generate()))
        p.save_path = str(tmp_path)
        h = eng.ses.add_torrent(p)
        store.add(f"book{i}", "", 40000, h)
        store.update(f"book{i}", status="Seeding", save_path=str(tmp_path))
    end = time.time() + 20
    while time.time() < end and not all(store.get_handle(n).status().is_seeding for n in store.all_names()):
        time.sleep(0.1)
    yield tmp_path, store, eng
    eng._stopping.set()


def _gone(*paths):
    end = time.time() + 10            # libtorrent deletes in the background
    while time.time() < end and any(p.exists() for p in paths):
        time.sleep(0.05)
    return not any(p.exists() for p in paths)


def _bulk(**kw):
    return hd.transfers_bulk(TransfersBulkRequest(**kw))


def test_remove_with_files_deletes_only_the_named_ones(seeds):
    folder, store, eng = seeds
    out = _bulk(names=["book0", "book1", "book2"], action="remove", delete_files=True)
    assert out == {"done": 3, "missing": [], "failed": []}
    assert _gone(folder / "book0", folder / "book1", folder / "book2")
    time.sleep(0.5)
    assert sorted(store.all_names()) == ["book3", "book4", "book5"]
    assert all((folder / f"book{i}" / "a.mp3").stat().st_size == 40000 for i in (3, 4, 5))
    assert (folder / "mine.txt").read_text() == "not a download"
    assert len(eng.ses.get_torrents()) == 3


def test_remove_keeps_the_files_unless_asked(seeds):
    folder, store, _ = seeds
    _bulk(names=[f"book{i}" for i in range(6)], action="remove")
    time.sleep(0.5)
    assert store.all_names() == []
    assert all((folder / f"book{i}" / "a.mp3").exists() for i in range(6))


def test_files_filed_into_a_library_go_too_but_not_the_rest_of_the_folder(seeds):
    folder, store, _ = seeds
    season = folder / "tv" / "Show" / "Season 01"
    season.mkdir(parents=True)
    (season / "e1.mkv").write_bytes(b"x")
    (season / "e2.mkv").write_bytes(b"x")
    store.update("book0", moved_to_plex=True, moved_files=[str(season / "e1.mkv")])
    _bulk(names=["book0"], action="remove", delete_files=True)
    assert _gone(season / "e1.mkv")
    assert (season / "e2.mkv").exists()


def test_one_failure_does_not_stop_the_rest(seeds, monkeypatch):
    _, store, eng = seeds
    real = eng.remove

    def remove(name, delete_files=False):
        if name == "book1":
            raise OSError("disk says no")
        real(name, delete_files)
    monkeypatch.setattr(eng, "remove", remove)
    out = _bulk(names=["book0", "book1", "gone already", "book2", "book2"], action="remove")
    assert out == {"done": 2, "missing": ["gone already"], "failed": ["book1"]}
    assert "book1" in store.all_names()


def test_pause_and_resume(seeds, monkeypatch):
    _, store, eng = seeds
    _bulk(names=["book0", "book1"], action="pause")
    assert store.get("book0")["paused"] and not store.get("book2")["paused"]
    _bulk(names=["book0", "book1"], action="resume")
    assert not store.get("book0")["paused"]
    # Resuming many must not get around the kill switch any more than one does.
    monkeypatch.setattr(hd, "load_config", lambda: {"vpn_required": True})
    monkeypatch.setattr(eng, "vpn_ip", None, raising=False)
    with pytest.raises(hd.HTTPException) as e:
        _bulk(names=["book0"], action="resume")
    assert e.value.status_code == 409


def test_bad_requests_are_refused(seeds):
    for kw in (dict(action="recheck"), dict(action="pause", delete_files=True)):
        with pytest.raises(hd.HTTPException) as e:
            _bulk(names=["book0"], **kw)
        assert e.value.status_code == 400
    with pytest.raises(ValueError):
        TransfersBulkRequest(names=[], action="remove")


def test_the_page_is_told_the_tracker(seeds):
    _, store, _ = seeds
    store.update("book0", tracker_host="tracker.example.org")
    assert TransferState(**store.snapshot("book0")[0]).tracker_host == "tracker.example.org"
