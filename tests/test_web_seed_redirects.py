"""A stuck download whose web seed redirects each file gets that server's
address directly (see _probe_web_seeds).

Found on the seedbox: 589 Internet Archive audiobooks stopped at 72 to 99%
while the Archive served every missing byte. The Archive redirects each
file to the server storing it, libtorrent follows a redirect for that one
file only, and a piece that spans several small files then has no address
that holds all of it. Given the storage server directly, the sample
finished in 24 seconds.

The server here does what the Archive does: /download/<path>, and two
older addresses, redirect to /store/0/items/<path>, which serves byte
ranges, as an Archive torrent lists three addresses that redirect.
"""
import os
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

lt = pytest.importorskip("libtorrent")
hd = pytest.importorskip("hydra_daemon")

PIECE = 16 * 1024


def test_direct_web_seed_is_the_address_the_file_landed_on():
    f = "book/ch 01.mp3"
    assert hd._direct_web_seed("https://archive.org/download/", f,
                               "https://dn1.archive.org/0/items/book/ch%2001.mp3") == "https://dn1.archive.org/0/items/"
    # Landed somewhere that isn't the same file: no guess.
    assert hd._direct_web_seed("https://archive.org/download/", f, "https://archive.org/error.html") is None
    # Didn't move at all.
    assert hd._direct_web_seed("https://archive.org/download/", f,
                               "https://archive.org/download/book/ch%2001.mp3") is None
    assert hd._direct_web_seed("https://a.org/download/", f, "ftp://b.org/book/ch 01.mp3") is None


class _Archive(BaseHTTPRequestHandler):
    root = None
    redirecting = ("/download/", "/old1/items/", "/old2/items/")
    serves_itself = ()    # endings the main address serves without a redirect
    hocr_body = None      # set to serve wrong bytes for the OCR file

    def log_message(self, *a):
        pass

    def do_GET(self):
        path = urllib.parse.unquote(self.path.split("?", 1)[0])
        prefix = next((p for p in self.redirecting if path.startswith(p)), None)
        if prefix and path.endswith(self.serves_itself or ("\0",)):
            path = "/store/0/items/" + path[len(prefix):]
        elif prefix:
            self.send_response(302)
            self.send_header("Location", "/store/0/items/" + urllib.parse.quote(path[len(prefix):]))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not path.startswith("/store/0/items/"):
            self.send_error(404)
            return
        full = os.path.join(self.root, *path[len("/store/0/items/"):].split("/"))
        if not os.path.isfile(full):
            self.send_error(404)
            return
        data = open(full, "rb").read()
        if full.endswith("_hocr.html"):
            # The Archive's US servers: the whole file, no length, the range
            # ignored (HTTP/1.0, so the body ends when the connection closes).
            self.send_response(200)
            self.end_headers()
            self.wfile.write(self.hocr_body if self.hocr_body is not None else data)
            return
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, b = rng[6:].split("-")
            a, b = int(a), (int(b) if b else len(data) - 1)
            body = data[a:b + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{a + len(body) - 1}/{len(data)}")
        else:
            body = data
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def archive(tmp_path):
    """A v1 torrent of one big file and many small ones (so pieces span
    files), its files served the Archive's way, and an empty folder to
    download into."""
    src = tmp_path / "src" / "book"
    src.mkdir(parents=True)
    (src / "a_big.mp3").write_bytes(os.urandom(PIECE * 3))
    for i in range(12):
        (src / f"small_{i:02d}.txt").write_bytes(os.urandom(5000))
    fs = lt.file_storage()
    lt.add_files(fs, str(src))
    t = lt.create_torrent(fs, piece_size=PIECE, flags=lt.create_torrent.v1_only)
    lt.set_piece_hashes(t, str(tmp_path / "src"))
    ti = lt.torrent_info(lt.bencode(t.generate()))
    handler = type("H", (_Archive,), {"root": str(tmp_path / "src")})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    dest = tmp_path / "dl"
    dest.mkdir()
    base = f"http://127.0.0.1:{server.server_port}"
    yield ti, [base + p for p in _Archive.redirecting], str(dest)
    server.shutdown()


@pytest.fixture
def engine(monkeypatch):
    store = hd.DaemonStore()
    eng = hd.TorrentEngine(store)
    eng._create_session("127.0.0.1")
    monkeypatch.setattr(eng, "_STUCK_AFTER", 0)
    monkeypatch.setattr(eng, "_STUCK_CHECK_EVERY", 0)
    monkeypatch.setattr(eng, "_FINISH_AFTER", 3600)
    monkeypatch.setattr(eng, "_PROBE_GAP", 0)
    # The test server is on 127.0.0.1, which the real guard rightly refuses.
    monkeypatch.setattr(hd, "_ensure_safe_fetch_url", lambda url, trusted=None: None)
    yield eng
    eng._stopping.set()


def _add(engine, ti, seeds, dest):
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = dest
    p.url_seeds = list(seeds)
    p.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
    return engine.ses.add_torrent(p)


def _wait(cond, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.2)
    return False


def test_the_servers_found_get_a_turn(engine):
    # An Archive torrent's 3 redirecting web seeds fill libtorrent's default
    # of 3 web seed connections, and the servers the probe adds never get
    # one: the real sample stayed at 72% for minutes, and with 8 finished
    # 20 seconds after the probe. The local server answers redirects too
    # fast to show this, so the setting is held here.
    assert engine.ses.get_settings()["max_web_seed_connections"] >= 8


def test_libtorrent_alone_stalls_on_redirects(archive, engine):
    # Why the probe exists. If a libtorrent release fixes this, this test
    # says so and the probe is just a shortcut.
    # The first try at a server sometimes fails, and libtorrent then waits 30
    # seconds: a few of those in a row ran past the 60 allowed here.
    engine.ses.apply_settings({"urlseed_wait_retry": 3})
    ti, seeds, dest = archive
    h = _add(engine, ti, seeds, dest)
    assert _wait(lambda: h.status().num_pieces >= 3, timeout=60), "the big file's own pieces download"
    time.sleep(8)
    if h.status().is_finished:
        pytest.skip("this libtorrent handles per-file redirects across pieces")
    assert not h.status().is_finished


def test_the_probe_adds_the_storage_server(archive, engine):
    ti, seeds, dest = archive
    h = _add(engine, ti, seeds, dest)
    small = next(ti.files().file_path(i) for i in range(ti.num_files())
                 if "small_" in ti.files().file_path(i))
    added = engine._probe_web_seeds("Book", h, small)
    direct = seeds[0].replace("/download/", "/store/0/items/")
    assert added == [direct]
    assert direct in h.url_seeds()
    assert _wait(lambda: h.status().is_finished), (
        f"with the storage server it finishes, got {h.status().progress:.2f}")


def test_a_web_seed_that_times_out_once_is_tried_again(archive, engine, monkeypatch):
    # At the start of a 20 audiobook test the Archive's main address was too
    # slow to answer, and with one try, 18 of 20 downloads never had it
    # followed and stalled for 10 minutes.
    ti, seeds, dest = archive
    h = _add(engine, ti, seeds[:1], dest)
    small = next(ti.files().file_path(i) for i in range(ti.num_files())
                 if "small_" in ti.files().file_path(i))
    real, calls = engine._web_get, []

    def busy_once(url, *a, **kw):
        calls.append(url)
        if len(calls) == 1:
            raise TimeoutError("read timed out")
        return real(url, *a, **kw)

    monkeypatch.setattr(engine, "_web_get", busy_once)
    added = engine._probe_web_seeds("Book", h, small)
    assert len(calls) == 2
    assert added == [seeds[0].replace("/download/", "/store/0/items/")]


def test_a_stuck_download_gets_its_web_seed_followed(archive, engine):
    ti, seeds, dest = archive
    h = _add(engine, ti, seeds, dest)
    name = "ArchiveBook"
    engine.store.add(name, "magnet:?xt=urn:btih:" + "7" * 40, ti.total_size(), h)
    engine.store.update(name, auto_organize=False)
    threading.Thread(target=engine._monitor_download, args=(name, h, ti.total_size()),
                     daemon=True).start()

    assert _wait(lambda: (engine.store.get(name) or {}).get("status") == "Seeding", timeout=45), (
        f"the stuck check follows the redirect and the download completes, got {engine.store.get(name)}")
    t = engine.store.get(name)
    assert not t.get("skipped_files"), "nothing was left out: the files were there all along"
    assert not t.get("stuck")


def test_web_seeds_are_followed_as_soon_as_a_download_starts(archive, engine, monkeypatch):
    # Not only after _STUCK_AFTER without gain: Transmission, which follows
    # every redirect itself, had 17 of 20 Archive audiobooks done in the 10
    # minutes Hydra waited before following any.
    monkeypatch.setattr(engine, "_STUCK_AFTER", 3600)
    ti, seeds, dest = archive
    h = _add(engine, ti, seeds, dest)
    name = "ArchiveBookEarly"
    engine.store.add(name, "magnet:?xt=urn:btih:" + "6" * 40, ti.total_size(), h)
    engine.store.update(name, auto_organize=False)
    threading.Thread(target=engine._monitor_download, args=(name, h, ti.total_size()),
                     daemon=True).start()

    assert _wait(lambda: (engine.store.get(name) or {}).get("status") == "Seeding", timeout=45), (
        f"the redirect is followed at once and the download completes, got {engine.store.get(name)}")
    assert any("/store/" in u for u in h.url_seeds())
    assert not engine.store.get(name).get("stuck")


def test_probes_run_side_by_side_and_fetches_one_at_a_time(engine):
    # One slow server must not hold up every other download's probe (20
    # Archive audiobooks took 5 minutes to be followed one at a time), and
    # piece fetches, which move real data, still run one at a time.
    n = engine._WEB_WORKERS["probe"]
    assert n > 1 and engine._WEB_WORKERS["fetch"] == 1
    together = threading.Barrier(n, timeout=10)
    ran = []
    for i in range(n):
        engine._queue_web_job(f"t{i}", lambda i=i: ran.append(together.wait() >= 0), (), kind="probe")
    assert _wait(lambda: len(ran) == n, timeout=15) and all(ran), "the probes ran at the same time"

    busy, most = [0], [0]
    lock = threading.Lock()

    def fetch():
        with lock:
            busy[0] += 1
            most[0] = max(most[0], busy[0])
        time.sleep(0.2)
        with lock:
            busy[0] -= 1
            ran.append("f")

    for i in range(3):
        engine._queue_web_job(f"f{i}", fetch, ())
    assert _wait(lambda: ran.count("f") == 3, timeout=15)
    assert most[0] == 1, "fetches ran one at a time"


def test_a_failing_web_seed_is_logged_once(archive, engine, caplog):
    # A web seed that stops working must leave a trace, once, not a flood.
    import logging
    ti, seeds, dest = archive
    gone = seeds[0].replace("/download/", "/gone/")
    caplog.set_level(logging.INFO, logger=hd.logger.name)
    _add(engine, ti, [gone], dest)
    host = gone.split("/gone/")[0]
    assert _wait(lambda: any(f"Web seed {host} failed" in r.getMessage() for r in caplog.records), timeout=30)
    time.sleep(5)
    assert sum(f"Web seed {host} failed" in r.getMessage() for r in caplog.records) == 1



@pytest.fixture
def ocr_item(tmp_path):
    """Like the stuck audiobooks: small files around an OCR file that the
    server sends whole and without a length. Served direct, no redirects."""
    src = tmp_path / "src" / "book"
    src.mkdir(parents=True)
    (src / "a_big.mp3").write_bytes(os.urandom(PIECE * 3))
    for i in range(4):
        (src / f"b_small_{i}.txt").write_bytes(os.urandom(5000))
    (src / "c_book_hocr.html").write_bytes(os.urandom(9000))
    for i in range(4):
        (src / f"d_small_{i}.txt").write_bytes(os.urandom(5000))
    fs = lt.file_storage()
    # In name order. lt.add_files takes the order the disk lists them in, which
    # on Linux and macOS is not by name. With the OCR file ahead of the big one,
    # libtorrent gives up on the server before any of the big file arrives.
    for f in sorted(src.iterdir()):
        fs.add_file(f"book/{f.name}", f.stat().st_size)
    t = lt.create_torrent(fs, piece_size=PIECE, flags=lt.create_torrent.v1_only)
    lt.set_piece_hashes(t, str(tmp_path / "src"))
    ti = lt.torrent_info(lt.bencode(t.generate()))
    handler = type("H", (_Archive,), {"root": str(tmp_path / "src")})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    dest = tmp_path / "dl"
    dest.mkdir()
    yield ti, f"http://127.0.0.1:{server.server_port}/store/0/items/", str(dest), handler
    server.shutdown()


def _stalls(h, ti):
    assert _wait(lambda: h.status().num_pieces >= 3, timeout=60), "the big file's own pieces download"
    time.sleep(6)
    return not h.status().is_finished


def test_libtorrent_alone_stalls_on_a_file_sent_without_a_length(ocr_item, engine):
    ti, seed, dest, _ = ocr_item
    h = _add(engine, ti, [seed], dest)
    if not _stalls(h, ti):
        pytest.skip("this libtorrent accepts a response without a length")


def test_missing_pieces_are_fetched_and_checked(ocr_item, engine):
    ti, seed, dest, _ = ocr_item
    h = _add(engine, ti, [seed], dest)
    assert _stalls(h, ti)
    assert engine._fetch_missing_pieces("Book", h) > 0
    assert _wait(lambda: h.status().is_finished), (
        f"the pieces handed over complete it, got {h.status().progress:.2f}")


def test_wrong_bytes_are_never_used(ocr_item, engine):
    ti, seed, dest, handler = ocr_item
    handler.hocr_body = os.urandom(9000)        # a server with the wrong file
    h = _add(engine, ti, [seed], dest)
    assert _stalls(h, ti)
    fs = ti.files()
    i = next(i for i in range(ti.num_files()) if fs.file_path(i).endswith("_hocr.html"))
    first, last = ti.map_file(i, 0, 1).piece, ti.map_file(i, fs.file_size(i) - 1, 1).piece
    engine._fetch_missing_pieces("Book", h)
    time.sleep(3)
    pieces = h.status().pieces
    assert not any(pieces[p] for p in range(first, last + 1)), "a piece built from wrong bytes was used"
    assert not h.status().is_finished


def test_a_stuck_download_gets_its_missing_pieces_fetched(ocr_item, engine):
    ti, seed, dest, _ = ocr_item
    h = _add(engine, ti, [seed], dest)
    name = "OcrBook"
    engine.store.add(name, "magnet:?xt=urn:btih:" + "9" * 40, ti.total_size(), h)
    engine.store.update(name, auto_organize=False)
    threading.Thread(target=engine._monitor_download, args=(name, h, ti.total_size()),
                     daemon=True).start()
    assert _wait(lambda: (engine.store.get(name) or {}).get("status") == "Seeding", timeout=60), (
        f"stuck, then its pieces fetched, it completes; got {engine.store.get(name)}")
    t = engine.store.get(name)
    assert not t.get("skipped_files")
    assert not t.get("stuck")


def test_a_download_not_moving_is_rescued_though_its_pieces_look_available(ocr_item, engine, monkeypatch):
    # A web seed that stays connected counts as having every piece, so nothing
    # looks unobtainable and the download is never labelled stuck. It still
    # isn't moving, and must still be rescued (3 audiobooks on the seedbox).
    real = hd._stuck_files

    def nothing_dead(files, have, avail):
        dead, waiting, done = real(files, have, avail)
        return [], sorted(dead + waiting), done
    monkeypatch.setattr(hd, "_stuck_files", nothing_dead)
    ti, seed, dest, _ = ocr_item
    h = _add(engine, ti, [seed], dest)
    name = "LooksFine"
    engine.store.add(name, "magnet:?xt=urn:btih:" + "a" * 40, ti.total_size(), h)
    engine.store.update(name, auto_organize=False)
    labelled = []
    threading.Thread(target=engine._monitor_download, args=(name, h, ti.total_size()),
                     daemon=True).start()
    assert _wait(lambda: (labelled.append((engine.store.get(name) or {}).get("stuck")) or
                          (engine.store.get(name) or {}).get("status") == "Seeding"), timeout=60), (
        f"rescued and completed, got {engine.store.get(name)}")
    assert not any(labelled), "never labelled stuck: nothing looked unobtainable"


def test_the_biggest_file_is_followed_not_the_first(tmp_path, engine):
    # The Archive serves a tiny subtitle file itself and redirects the big
    # files. Following the subtitle, the first file, found no server, and
    # the download took 76 minutes.
    src = tmp_path / "src" / "film"
    src.mkdir(parents=True)
    (src / "a_first.srt").write_bytes(os.urandom(800))
    (src / "b_film.mp4").write_bytes(os.urandom(PIECE * 3))
    (src / "c_thumb.jpg").write_bytes(os.urandom(5000))
    fs = lt.file_storage()
    for f in sorted(src.iterdir()):
        fs.add_file(f"film/{f.name}", f.stat().st_size)
    t = lt.create_torrent(fs, piece_size=PIECE, flags=lt.create_torrent.v1_only)
    lt.set_piece_hashes(t, str(tmp_path / "src"))
    ti = lt.torrent_info(lt.bencode(t.generate()))
    handler = type("H", (_Archive,), {"root": str(tmp_path / "src"), "serves_itself": (".srt",)})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        dest = tmp_path / "dl"
        dest.mkdir()
        base = f"http://127.0.0.1:{server.server_port}"
        h = _add(engine, ti, [base + "/download/"], str(dest))
        engine._follow_web_seeds_early("Film", h, {}, 0.0)
        assert _wait(lambda: base + "/store/0/items/" in h.url_seeds(), timeout=10), list(h.url_seeds())
        assert _wait(lambda: h.status().is_finished)
    finally:
        server.shutdown()


@pytest.mark.parametrize("got, again", [(28, True), (0, False)])
def test_a_fetch_that_got_something_is_not_made_to_wait_an_hour(engine, monkeypatch, got, again):
    runs = []
    monkeypatch.setattr(engine, "_fetch_missing_pieces", lambda name, handle: runs.append(1) or got)
    monkeypatch.setattr(engine, "_queue_web_job", lambda name, fn, args, kind="fetch": fn(*args))
    track = {"probed": 1.0, "probe_reported": True}
    engine._rescue_from_web_seeds("Film", None, track, 1000.0, "film/b.mp4")
    assert len(runs) == 1
    engine._rescue_from_web_seeds("Film", None, track, 1700.0, "film/b.mp4")
    assert len(runs) == (2 if again else 1)
    engine._rescue_from_web_seeds("Film", None, track, 1000.0 + engine._FETCH_RETRY + 701, "film/b.mp4")
    assert len(runs) == (3 if again else 2)
