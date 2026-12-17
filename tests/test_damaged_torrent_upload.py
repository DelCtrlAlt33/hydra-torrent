"""A damaged .torrent used to be "accepted" and then fail where only the log
heard about it: the page said it was loading, and nothing ever appeared."""
import pytest

lt = pytest.importorskip("libtorrent")
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import hydra_daemon as hd  # noqa: E402


class _Engine:
    parse_torrent = staticmethod(hd.TorrentEngine.parse_torrent)

    def __init__(self):
        self.added = []

    def add_torrent_file(self, data, name):
        self.added.append(name)
        return name


@pytest.fixture
def upload(monkeypatch):
    engine = _Engine()
    monkeypatch.setattr(hd, "engine", engine)
    hd.app.dependency_overrides[hd._require_api_key] = lambda: None
    client = TestClient(hd.app)            # not entered, so no real engine starts

    def send(data, name="x.torrent"):
        return client.post("/transfers/file", files={"file": (name, data)}), engine.added
    yield send
    hd.app.dependency_overrides.clear()


def _good():
    fs = lt.file_storage()
    fs.add_file("a/b.bin", 40000)
    c = lt.create_torrent(fs)
    for i in range(c.num_pieces()):
        c.set_hash(i, b"x" * 20)
    return lt.bencode(c.generate())


def test_a_good_file_is_added(upload):
    r, added = upload(_good())
    assert r.status_code == 202 and added == ["x.torrent"]


@pytest.mark.parametrize("data", [
    b"", b"not a torrent", b"<html>Log in to download</html>", b"d4:infod4:name1:aee",
    _good()[: len(_good()) // 2],
], ids=["empty", "text", "a web page", "no files", "cut off"])
def test_a_damaged_file_says_so_and_adds_nothing(upload, data):
    r, added = upload(data)
    assert r.status_code == 400
    assert "damaged" in r.json()["detail"]
    assert added == []
