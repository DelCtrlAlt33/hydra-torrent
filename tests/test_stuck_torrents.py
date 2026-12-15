"""A download nobody can finish says so, and finishes without the files
nobody has once what it came for is complete (see _check_stuck).

Found on the seedbox: 590 Internet Archive torrents said "Downloading" for
good. They turned out to be fetchable after all (see
test_web_seed_redirects.py); these tests cover the torrents that really
can't be finished.
"""
import os
import threading
import time

import pytest

lt = pytest.importorskip("libtorrent")
hd = pytest.importorskip("hydra_daemon")

PIECE = 16 * 1024


@pytest.fixture
def engine(monkeypatch):
    store = hd.DaemonStore()
    eng = hd.TorrentEngine(store)
    eng._create_session("127.0.0.1")
    # No waiting in tests.
    monkeypatch.setattr(eng, "_STUCK_AFTER", 0)
    monkeypatch.setattr(eng, "_STUCK_CHECK_EVERY", 0)
    monkeypatch.setattr(eng, "_FINISH_AFTER", 0)
    yield eng
    eng._stopping.set()


def _half_there(tmp_path, have: dict, missing: dict):
    """A torrent of have + missing files (name -> pieces), with only the
    `have` files on disk and no one to get the rest from. Every file is a
    whole number of pieces, so no piece is shared by two files."""
    src = tmp_path / "src" / "item"
    src.mkdir(parents=True)
    for fname, pieces in {**have, **missing}.items():
        (src / fname).write_bytes(os.urandom(PIECE * pieces))
    fs = lt.file_storage()
    lt.add_files(fs, str(src))
    t = lt.create_torrent(fs, piece_size=PIECE)
    lt.set_piece_hashes(t, str(tmp_path / "src"))
    ti = lt.torrent_info(lt.bencode(t.generate()))
    assert ti.num_files() == len(have) + len(missing), "test setup issue: pad files"
    dest = tmp_path / "dl"
    (dest / "item").mkdir(parents=True)
    for fname in have:
        os.replace(src / fname, dest / "item" / fname)
    index = {os.path.basename(ti.files().file_path(i)): i for i in range(ti.num_files())}
    return ti, str(dest), index


def _start(engine, ti, save_path, name):
    params = lt.add_torrent_params()
    params.ti = ti
    params.save_path = save_path
    handle = engine.ses.add_torrent(params)
    engine.store.add(name, "magnet:?xt=urn:btih:" + "5" * 40, ti.total_size(), handle)
    engine.store.update(name, auto_organize=False)
    th = threading.Thread(target=engine._monitor_download,
                          args=(name, handle, ti.total_size()), daemon=True)
    th.start()
    return handle


def _wait(cond, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.2)
    return False


def test_stuck_files_sorts_dead_waiting_and_done():
    files = [
        (0, "a.mp3", PIECE, 1, 0, 0),       # done
        (1, "b.mp3", PIECE, 1, 1, 1),       # missing, a peer has it
        (2, "meta.xml", PIECE, 1, 2, 2),    # missing, nobody has it
        (3, "c.mp3", PIECE, 0, 3, 3),       # not wanted
    ]
    have = [True, False, False, False]
    avail = [0, 2, 0, 0]
    assert hd._stuck_files(files, have, avail) == ([2], [1], [0])


class _Peer:
    seed = lt.peer_info.seed

    def __init__(self, pieces, sent, is_seed=False):
        self.pieces, self.total_download = pieces, sent
        self.flags = self.seed if is_seed else 0


def test_only_peers_that_sent_something_count_as_having_pieces():
    # On a test swarm a DHT peer calling itself "Transmission 2.2.1" claimed
    # 99% of a film it never sent a byte of; while it was connected the
    # film's damaged part looked available and its stuck label came and went.
    liar = _Peer([True] * 4, sent=0)
    seeder = _Peer([True, True, False, False], sent=5_000_000)
    assert hd._delivering_availability([liar, seeder], 4) == [1, 1, 0, 0]
    # A seed that has delivered has everything, whatever its piece list says.
    assert hd._delivering_availability([_Peer([], sent=10, is_seed=True)], 3) == [1, 1, 1]
    assert hd._delivering_availability([liar], 4) == [0, 0, 0, 0]


def test_a_peer_that_only_claims_the_missing_pieces_does_not_hide_a_stuck_file():
    files = [(0, "film/film.mkv", 4 * PIECE, 1, 0, 3)]
    have = [True, True, False, False]
    liar = _Peer([True] * 4, sent=0)
    seeder = _Peer([True, True, False, False], sent=10)
    dead, waiting, _ = hd._stuck_files(files, have, hd._delivering_availability([liar, seeder], 4))
    assert dead == [0] and not waiting


def test_a_sample_is_not_what_anyone_came_for():
    assert hd._is_keeper("Show/Show.S01E01.mkv")
    assert hd._is_keeper("book/chapter_01_64kb.mp3")
    assert not hd._is_keeper("Movie/Sample/movie-sample.mkv")
    assert not hd._is_keeper("item/item_meta.xml")
    assert hd._skip_priorities(4, [1, 3]) == [4, 0, 4, 0]


def test_finishes_without_the_files_nobody_has(tmp_path, engine):
    ti, save, idx = _half_there(tmp_path, {"ch01.mp3": 2, "ch02.mp3": 2},
                                {"item_meta.xml": 1})
    name = "ArchiveBook"
    _start(engine, ti, save, name)

    assert _wait(lambda: (engine.store.get(name) or {}).get("status") == "Seeding"), (
        f"a torrent missing only files no one has must finish, got {engine.store.get(name)}")
    t = engine.store.get(name)
    assert t["skipped_files"] == [idx["item_meta.xml"]]
    assert not t.get("stuck")
    assert t.get("completed_at") is not None


def test_stays_stuck_when_what_it_came_for_is_missing(tmp_path, engine):
    # Only the film is missing: finishing with just the .nfo would be a lie.
    ti, save, idx = _half_there(tmp_path, {"movie.nfo": 1}, {"movie.mkv": 3})
    name = "DeadMovie"
    handle = _start(engine, ti, save, name)

    assert _wait(lambda: (engine.store.get(name) or {}).get("stuck") == 1)
    time.sleep(3)
    t = engine.store.get(name)
    assert t["status"] == "Downloading"
    assert not t.get("skipped_files")
    assert 0 not in list(handle.get_file_priorities())


def test_a_dead_connection_does_not_finish_anything(tmp_path, engine):
    # With the internet down every torrent looks stuck; none may lose files.
    ti, save, idx = _half_there(tmp_path, {"ep01.mkv": 2}, {"ep02.mkv": 2})
    engine._net_seen_at = float("inf")      # no fresh reading
    engine._net_quiet = float("inf")        # "nothing arriving" since forever
    name = "OfflinePack"
    _start(engine, ti, save, name)

    assert _wait(lambda: (engine.store.get(name) or {}).get("stuck") == 1)
    time.sleep(3)
    t = engine.store.get(name)
    assert t["status"] == "Downloading"
    assert not t.get("skipped_files")


def test_skipped_files_never_go_to_the_library(tmp_path, engine, monkeypatch):
    ti, save, idx = _half_there(tmp_path, {"ep01.mkv": 1}, {"ep02.mkv": 1})
    # ep02 was half written before everyone holding it left.
    (tmp_path / "dl" / "item" / "ep02.mkv").write_bytes(b"\0" * 100)
    params = lt.add_torrent_params()
    params.ti = ti
    params.save_path = save
    handle = engine.ses.add_torrent(params)
    name = "PartPack"
    engine.store.add(name, "magnet:?xt=urn:btih:" + "6" * 40, ti.total_size(), handle)
    engine.store.update(name, status="Seeding", skipped_files=[idx["ep02.mkv"]])
    moved = []
    monkeypatch.setattr(hd, "auto_move_completed_download",
                        lambda base, path, torrent_name=None, notify=True: (moved.append(base), (False, None, "Library path not configured"))[1])
    monkeypatch.setattr(hd, "load_config", lambda: {"auto_move_to_plex": True})

    engine._post_download(name, handle)

    assert moved == ["ep01.mkv"]


def test_the_row_says_stuck_and_what_was_left_out():
    page = open(os.path.join(os.path.dirname(__file__), "..", "static", "index.html"),
                encoding="utf-8").read()
    assert "if (t.status === 'Downloading' && t.stuck) return 'stuck';" in page
    assert "'Stuck: no one has the rest of '" in page
    assert "'Finished without '" in page


def test_a_stuck_download_never_reads_100_percent():
    page = open(os.path.join(os.path.dirname(__file__), "..", "static", "index.html"),
                encoding="utf-8").read()
    assert "return (p < 100 ? Math.min(99, Math.floor(p)) : 100) + '%';" in page


def test_an_audiobook_missing_a_chapter_stays_stuck(tmp_path, engine):
    # The first rule ("one real file is done") finished 202 audiobooks on the
    # seedbox with chapters missing. Only extras may be left out.
    ti, save, idx = _half_there(tmp_path, {"ch01_64kb.mp3": 1, "ch02_64kb.mp3": 1},
                                {"ch03_64kb.mp3": 1, "book_meta.xml": 1})
    name = "BookMissingAChapter"
    handle = _start(engine, ti, save, name)

    assert _wait(lambda: (engine.store.get(name) or {}).get("stuck") == 2)
    time.sleep(3)
    t = engine.store.get(name)
    assert t["status"] == "Downloading"
    assert not t.get("skipped_files")
    assert 0 not in list(handle.get_file_priorities())
