"""Hydra must cope with a seeder's thousands of torrents.

Two things fell over with a few thousand seeding torrents (measured
2026-12-12): every store update rebuilt a snapshot of every transfer, which
needed 5.5 s of CPU for each second of updates at 4,800 torrents, and every
seeding torrent ran its own monitor thread. Now updates only set a flag, and
one thread polls every seeding torrent.
"""
import threading
import time
from datetime import timedelta

import hydra_daemon as hd


class _Status:
    error = None
    paused = False
    state = 5
    total_upload = 1000
    upload_rate = 10.0
    num_peers = 1
    num_seeds = 2
    seeding_duration = timedelta(0)


class _Handle:
    def __init__(self):
        self.polls = 0

    def status(self, flags=None):
        self.polls += 1
        return _Status()

    def pause(self):
        pass

    def resume(self):
        pass


def _engine():
    store = hd.DaemonStore()
    eng = hd.TorrentEngine(store)
    eng._SEED_POLL = 0.05
    return eng


def test_store_updates_stay_cheap_with_thousands_of_transfers():
    store = hd.DaemonStore(path=None)
    for i in range(4800):
        store.add(f"t{i}", "", 1, None)
    t0 = time.perf_counter()
    for i in range(960):        # one second of updates at one per torrent every 5 s
        store.update(f"t{i}", speed_up=1.0, ratio=0.5)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5, f"960 updates over 4,800 transfers took {elapsed:.2f}s"


def test_store_reports_a_change_once():
    store = hd.DaemonStore(path=None)
    store.take_changed()
    assert not store.take_changed()
    store.add("a", "", 1, None)
    assert store.take_changed()
    assert not store.take_changed()
    store.update("a", ratio=1.0)
    assert store.take_changed()


def test_seeding_torrents_share_one_thread():
    eng = _engine()
    before = threading.active_count()
    handles = {}
    for i in range(300):
        name = f"seed{i}"
        handles[name] = _Handle()
        eng.store.add(name, "", 1000, handles[name])
        eng.store.update(name, status="Seeding")
        eng._monitor_seeding(name, handles[name])
    try:
        assert threading.active_count() - before <= 1
        assert len(eng._seeders) == 300
        time.sleep(0.3)
        assert all(h.polls >= 2 for h in handles.values()), "the shared loop polls every torrent"
        assert eng.store.get("seed7")["status"] == "Seeding"
    finally:
        eng._stopping.set()


def test_removed_torrent_leaves_the_seeding_loop():
    eng = _engine()
    h = _Handle()
    eng.store.add("gone", "", 1000, h)
    eng.store.update("gone", status="Seeding")
    eng._monitor_seeding("gone", h)
    try:
        assert "gone" in eng._seeders
        eng.store.remove("gone")
        deadline = time.time() + 2
        while "gone" in eng._seeders and time.time() < deadline:
            time.sleep(0.05)
        assert "gone" not in eng._seeders
    finally:
        eng._stopping.set()


def test_seed_ratio_still_auto_removes(monkeypatch):
    eng = _engine()
    h = _Handle()
    eng.store.add("ratio", "", 500, h)          # 1000 uploaded / 500 = ratio 2.0
    eng.store.update("ratio", status="Seeding")
    removed = []
    monkeypatch.setattr(eng, "remove", lambda name, delete_files=False: removed.append(name))
    monkeypatch.setattr(hd, "load_config", lambda: {"seed_ratio": 1.5})
    eng._monitor_seeding("ratio", h)
    assert removed == ["ratio"]
    assert "ratio" not in eng._seeders


def test_adding_thousands_of_torrents_does_not_rewrite_the_file_each_time(tmp_path):
    path = tmp_path / "transfers.json"
    store = hd.DaemonStore(path=str(path))
    t0 = time.perf_counter()
    for i in range(3000):
        store.add(f"t{i}", "", 1, None)
    elapsed = time.perf_counter() - t0
    assert elapsed < 3, f"adding 3,000 torrents took {elapsed:.1f}s"
    time.sleep(hd.DaemonStore._SAVE_MIN_GAP + 0.3)
    import json
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 3000, "the last adds are saved soon after"


def test_resume_data_is_saved_for_every_torrent_past_the_alert_queue(tmp_path, monkeypatch):
    """libtorrent keeps at most alert_queue_size (2,000) alerts. Asking every
    torrent for resume data at once lost the rest: 5,000 seeding torrents
    saved 1,931, and the others would have been re-checked or lost on the
    next start."""
    import json
    import libtorrent as lt
    path = tmp_path / "resume_data.json"
    monkeypatch.setattr(hd, "_RESUME_DATA_PATH", str(path))
    eng = _engine()
    eng._create_session("127.0.0.1")
    # A small queue stands in for 2,000, so the test stays quick.
    eng.ses.apply_settings({"alert_queue_size": 100})
    eng._RESUME_BATCH = 50
    n = 600
    for i in range(n):
        fs = lt.file_storage()
        fs.add_file(f"f{i}.bin", 16384)
        ct = lt.create_torrent(fs, 16384, flags=lt.create_torrent.v1_only)
        ct.set_hash(0, (i + 1).to_bytes(20, "big"))   # an all-zero hash counts as unset
        p = lt.add_torrent_params()
        p.ti = lt.torrent_info(ct.generate())
        p.save_path = str(tmp_path)
        p.flags = (lt.torrent_flags.default_flags | lt.torrent_flags.seed_mode) & ~lt.torrent_flags.paused
        eng.store.add(f"t{i}", "", 16384, eng.ses.add_torrent(p))
    eng._save_resume_data()
    assert len(json.loads(path.read_text(encoding="utf-8"))) == n


def test_idle_seeding_torrent_is_not_a_change_every_poll():
    """Every poll wrote prev_time to the store, so 30,000 idle seeding torrents
    were 30,000 changes every 5 s: the UI snapshot was rebuilt and transfers.json
    rewritten every 2 s with nothing happening (14% of a core, measured)."""
    eng = _engine()
    h = _Handle()
    eng.store.add("idle", "", 500, h)
    eng.store.update("idle", status="Seeding")
    state = {"total_size": 500, "upload_offset": 0, "prev_bytes": None, "prev_time": None}
    cfg = {}
    assert eng._seed_tick("idle", h, state, cfg)
    time.sleep(0.6)                              # past the speed guard
    assert eng._seed_tick("idle", h, state, cfg)  # settles: speed 0, nothing uploaded since
    eng.store.take_changed()
    time.sleep(0.6)
    for _ in range(3):
        assert eng._seed_tick("idle", h, state, cfg)
    assert not eng.store.take_changed(), "an idle torrent's poll changed nothing, so the store must not report a change"


def test_first_seeding_poll_does_not_reuse_the_download_byte_count():
    """The download monitor leaves prev_bytes = bytes downloaded. Seeding used to
    measure upload speed against it, so the first reading after a download
    finished was (upload - download) / time: a bogus speed, often negative."""
    eng = _engine()
    h = _Handle()                                # total_upload = 1000
    eng.store.add("fresh", "", 10 ** 9, h)
    eng.store.update("fresh", status="Seeding", prev_bytes=10 ** 9, prev_time=time.time() - 5)
    state = {"total_size": 10 ** 9, "upload_offset": 0, "prev_bytes": None, "prev_time": None}
    assert eng._seed_tick("fresh", h, state, {})
    assert eng.store.get("fresh")["speed_up"] == 0.0


def test_seeding_loop_never_uses_get_torrent_status():
    """session.get_torrent_status() with any Python filter crashes the whole
    process (access violation) on libtorrent 2.1.1, the version Hydra ships;
    2.0.11 was fine, so it passed every test on a 2.0.11 machine. Found
    2026-12-12 before release. The loop must ask each torrent on its own."""
    eng = _engine()
    handles = [_Handle() for _ in range(50)]

    class _Session:
        called = False

        def get_torrent_status(self, *a, **k):
            _Session.called = True
            raise AssertionError("get_torrent_status crashes libtorrent 2.1.1")

    eng.ses = _Session()
    try:
        for i, h in enumerate(handles):
            eng.store.add(f"t{i}", "", 500, h)
            eng.store.update(f"t{i}", status="Seeding")
            eng._monitor_seeding(f"t{i}", h)
        first = [h.polls for h in handles]
        deadline = time.time() + 3
        while min(h.polls for h in handles) < 3 and time.time() < deadline:
            time.sleep(0.02)
        assert not _Session.called
        assert all(h.polls > f for h, f in zip(handles, first)), "every torrent is still polled"
    finally:
        eng._stopping.set()


def test_idle_torrents_wait_for_the_sweep_but_active_ones_are_polled():
    """30,000 idle torrents polled every 5 s was most of an idle Hydra's CPU.
    Between sweeps only torrents with something going on are polled."""
    eng = _engine()
    eng._SEED_SWEEP_PER_TORRENT = 60.0           # one sweep for the whole test

    class _IdleStatus(_Status):
        num_peers = 0
        upload_rate = 0.0

    class _IdleHandle(_Handle):
        def status(self, flags=None):
            self.polls += 1
            return _IdleStatus()

    busy, idle = _Handle(), _IdleHandle()        # busy: 1 peer

    class _Session:
        def get_torrent_status(self, pred, flags):
            out = []
            for h, cls in ((busy, _Status), (idle, _IdleStatus)):
                st = cls()
                st.handle = h
                out.append(st)
            return out

    eng.ses = _Session()
    try:
        for name, h in (("busy", busy), ("idle", idle)):
            eng.store.add(name, "", 500, h)
            eng.store.update(name, status="Seeding")
            eng._monitor_seeding(name, h)
        time.sleep(0.1)                          # first poll + the first sweep
        idle_after_sweep = idle.polls
        time.sleep(0.5)                          # about ten more polls
        assert busy.polls >= 5, "a torrent with peers is still polled every poll"
        assert idle.polls == idle_after_sweep, "an idle torrent is only looked at by the sweep"
    finally:
        eng._stopping.set()


def test_a_last_routine_change_is_saved_without_another_change(tmp_path):
    """A change inside the save interval used to wait for a later change: on
    idle seeds none came, so it only reached disk at a clean shutdown."""
    import json
    path = tmp_path / "transfers.json"
    store = hd.DaemonStore(path=str(path))
    store.add("idle", "", 1, None)
    time.sleep(hd.DaemonStore._SAVE_MIN_GAP + 0.3)          # the add is saved
    store.update("idle", total_uploaded=12345)              # routine, inside the interval
    time.sleep(hd.DaemonStore._SAVE_INTERVAL + 0.5)         # and nothing else happens
    assert json.loads(path.read_text(encoding="utf-8"))["idle"]["total_uploaded"] == 12345


def test_routine_changes_still_save_at_most_once_per_interval(tmp_path, monkeypatch):
    path = tmp_path / "transfers.json"
    store = hd.DaemonStore(path=str(path))
    store.add("busy", "", 1, None)
    time.sleep(hd.DaemonStore._SAVE_MIN_GAP + 0.3)
    saves = []
    real = store.save
    monkeypatch.setattr(store, "save", lambda p: (saves.append(1), real(p)))
    t_end = time.time() + 1.5
    i = 0
    while time.time() < t_end:                                # a seed uploading: a change every 10 ms
        i += 1
        store.update("busy", total_uploaded=i)
        time.sleep(0.01)
    assert len(saves) <= 1, f"{len(saves)} saves in 1.5 s of constant changes"


def test_nothing_is_queued_so_nothing_flickers_to_paused(tmp_path):
    """libtorrent's queue (3 downloading, 5 seeding by default) paused the rest
    every 30 s and the monitor resumed them seconds later: on a 665-torrent
    seedbox up to 160 torrents dropped their peers and showed as paused every
    30 s. With Hydra's settings no torrent is queued."""
    import libtorrent as lt
    eng = _engine()
    eng._create_session("127.0.0.1")
    # Every torrent counts against the limits (normally idle ones don't), and
    # the queue is re-checked every second, so a queue shows up at once.
    eng.ses.apply_settings({"dont_count_slow_torrents": False, "auto_manage_interval": 1})
    handles = []
    for i in range(12):
        fs = lt.file_storage()
        fs.add_file(f"q{i}.bin", 16384)
        ct = lt.create_torrent(fs, 16384, flags=lt.create_torrent.v1_only)
        ct.set_hash(0, (i + 1).to_bytes(20, "big"))
        p = lt.add_torrent_params()
        p.ti = lt.torrent_info(ct.generate())
        p.save_path = str(tmp_path)
        p.flags = (lt.torrent_flags.default_flags | lt.torrent_flags.seed_mode
                   | lt.torrent_flags.auto_managed) & ~lt.torrent_flags.paused
        handles.append(eng.ses.add_torrent(p))
    time.sleep(3)
    assert [h.status().paused for h in handles].count(True) == 0

    # The same torrents under libtorrent's defaults do get queued, so the
    # check above can tell the difference.
    eng.ses.apply_settings({"active_downloads": 3, "active_seeds": 5, "active_limit": 500})
    time.sleep(3)
    assert [h.status().paused for h in handles].count(True) > 0
