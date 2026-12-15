"""Uploaded totals must count everything, across pauses and restarts.

Found watching the public seedbox (2026-12-13): 91 torrents still downloading
were uploading to peers and every one was recorded as 0, and libtorrent's
total_upload goes back to 0 when a torrent is paused and resumed, which took
everything uploaded before the pause out of the total (checked against real
libtorrent 2.0.11 and 2.1.1: 8,395,885 bytes, then 0 after pause + resume).
"""
from datetime import timedelta

import pytest

hd = pytest.importorskip("hydra_daemon")


def test_add_upload_treats_a_lower_counter_as_a_reset():
    total, last = 0, 0
    total, last = hd._add_upload(total, last, 1000)     # 1000 uploaded
    total, last = hd._add_upload(total, last, 1500)     # +500
    total, last = hd._add_upload(total, last, 200)      # paused + resumed, then 200 more
    total, last = hd._add_upload(total, last, 300)      # +100
    assert total == 1800


class _Status:
    error = None
    paused = False
    state = 5
    upload_rate = 0.0
    num_peers = 1
    num_seeds = 1
    seeding_duration = timedelta(0)
    has_metadata = True
    is_finished = True

    def __init__(self, total_upload):
        self.total_upload = total_upload


class _Handle:
    def __init__(self, uploads):
        self.uploads = list(uploads)

    def status(self, flags=None):
        return _Status(self.uploads.pop(0) if len(self.uploads) > 1 else self.uploads[0])

    def pause(self):
        pass

    def resume(self):
        pass


def _engine():
    store = hd.DaemonStore(path=None)
    return hd.TorrentEngine(store)


def test_seeding_total_survives_a_pause_and_resume():
    eng = _engine()
    h = _Handle([4000, 6000, 0, 1000])     # paused + resumed between 6000 and 0
    eng.store.add("t", "", 10 ** 9, h)
    eng.store.update("t", status="Seeding", total_uploaded=50_000)   # earlier sessions
    state = {"total_size": 10 ** 9, "upload_offset": 50_000, "up_last": 0,
             "prev_bytes": None, "prev_time": None}
    for _ in range(4):
        eng._seed_tick("t", h, state, {})
    assert state["upload_offset"] == 50_000 + 6000 + 1000


def test_finishing_does_not_count_the_download_uploads_twice(monkeypatch):
    # The download monitor counted 3000 this session; the seeding loop starts
    # from there, so the same 3000 in libtorrent's counter isn't added again.
    eng = _engine()
    h = _Handle([3000, 3500])
    eng.store.add("t", "", 10 ** 9, h)
    eng.store.update("t", status="Seeding", total_uploaded=3000)
    eng._upload_seen["t"] = 3000
    monkeypatch.setattr(hd, "load_config", lambda: {})
    monkeypatch.setattr(hd, "_torrent_tracker", lambda handle: (False, ""))
    eng._monitor_seeding("t", h)
    state = eng._seeders["t"][1]
    eng._seed_tick("t", h, state, {})
    assert state["upload_offset"] == 3500
