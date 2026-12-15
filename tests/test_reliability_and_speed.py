"""Regression tests for the reliability and speed pass (v1.4.37).

Each section names the problem it pins down: movies filed as TV, state files
that a crash could leave unreadable, the unused pieces list in every update,
two torrents with one name sharing a row, resume data only saved on a clean
exit, one peers request per transfer, one library scan per file, and a fresh
VPN detection on every /status call.
"""
import json
import os
import threading
import time

import libtorrent as lt
import pytest

import atomic_file
import config
import hydra_daemon as hd
from media_organizer import MediaOrganizer
import vpn_guard


# ---------------------------------------------------------------------------
# Movies filed as TV
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("filename,torrent_name", [
    # ".265." read as a 3-digit episode number
    ("Oppenheimer.2023.2160p.WEB.H.265.10bit-GRP.mkv", None),
    ("Movie.Name.2021.1080p.WEB.H.264.AAC-GRP.mp4", None),
    # a release site's [tag] in front of the torrent name read as fansub anime
    ("Dune.Part.Two.2024.1080p.mkv", "[ OxTorrent ] Dune Part Two 2024"),
    # "300 MB" read as episode 300
    ("The.Matrix.1999.1080p.mkv", "The Matrix 1999 Remastered 4K 300 MB"),
])
def test_movies_are_not_filed_as_tv(filename, torrent_name):
    assert MediaOrganizer().detect_media_type(filename, torrent_name) == "movie"


@pytest.mark.parametrize("filename", [
    "[SubGroup] Show Name - 05 [1080p].mkv",
    "[Group] Show Name - 359 [1080p].mkv",
    "Show.Name.S01E05.1080p.WEB.H.265.mkv",
    "Show.Name.E123.mkv",
])
def test_episodes_are_still_tv(filename):
    assert MediaOrganizer().detect_media_type(filename) == "tv"


# ---------------------------------------------------------------------------
# State files are replaced in one step
# ---------------------------------------------------------------------------

def test_failed_write_leaves_the_old_file_and_no_temp_file(tmp_path):
    path = tmp_path / "state.json"
    atomic_file.write_json(str(path), {"a": 1})
    with pytest.raises(TypeError):
        atomic_file.write_json(str(path), {"bad": object()})
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_overlapping_writes_always_leave_a_whole_file(tmp_path):
    path = tmp_path / "state.json"
    payloads = [{"writer": i, "rows": ["x" * 200] * (50 + i * 30)} for i in range(6)]

    def writer(payload):
        for _ in range(15):
            atomic_file.write_json(str(path), payload, indent=2)

    threads = [threading.Thread(target=writer, args=(p,)) for p in payloads]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert json.loads(path.read_text(encoding="utf-8")) in payloads


@pytest.fixture
def cfg_file(tmp_path, monkeypatch):
    path = tmp_path / "hydra_config.json"
    monkeypatch.setattr(config, "CONFIG_FILE", str(path))
    monkeypatch.setitem(config._cfg_cache, "key", None)
    monkeypatch.setitem(config._cfg_cache, "data", {})
    return path


def test_a_cut_off_config_reads_as_the_last_good_one_not_as_empty(cfg_file):
    # {} used to read as "kill switch off": a VPN drop during a config write
    # would have rebound torrents to the real connection.
    cfg_file.write_text(json.dumps({"vpn_required": True, "daemon_api_key": "k"}), encoding="utf-8")
    assert config.load_config()["vpn_required"] is True
    cfg_file.write_text('{"vpn_requ', encoding="utf-8")
    assert config.load_config() == {"vpn_required": True, "daemon_api_key": "k"}


def test_saving_one_key_keeps_every_other_key(cfg_file):
    cfg_file.write_text(json.dumps({"vpn_required": True, "plex_token": "t"}), encoding="utf-8")
    config.load_config()
    cfg_file.write_text('{"vpn_requ', encoding="utf-8")   # broken by something else
    config.save_config("peer_port", 51413)
    assert json.loads(cfg_file.read_text(encoding="utf-8")) == {
        "vpn_required": True, "plex_token": "t", "peer_port": 51413,
    }


def test_overwriting_an_unreadable_config_keeps_a_copy_of_it(cfg_file):
    cfg_file.write_text('{"plex_token": "abc", "vpn_req', encoding="utf-8")
    config.save_config("daemon_api_key", "new")
    backups = list(cfg_file.parent.glob("hydra_config.json.unreadable-*"))
    assert backups and '"plex_token": "abc"' in backups[0].read_text(encoding="utf-8")
    assert json.loads(cfg_file.read_text(encoding="utf-8")) == {"daemon_api_key": "new"}


def test_load_config_hands_out_copies(cfg_file):
    cfg_file.write_text(json.dumps({"vpn_ignore_interfaces": ["wg-home"]}), encoding="utf-8")
    config.load_config()["vpn_ignore_interfaces"].append("changed by a caller")
    assert config.load_config() == {"vpn_ignore_interfaces": ["wg-home"]}


def test_unreadable_transfer_list_is_kept_not_overwritten(tmp_path):
    path = tmp_path / "transfers.json"
    path.write_text('{"Big.Torrent": {"name": "Big.Torrent", "sta', encoding="utf-8")
    hd.DaemonStore(path=str(path)).load(str(path))
    backups = list(tmp_path.glob("transfers.json.unreadable-*"))
    assert backups and "Big.Torrent" in backups[0].read_text(encoding="utf-8")


def test_overlapping_store_saves_leave_a_readable_transfer_list(tmp_path):
    path = tmp_path / "transfers.json"
    store = hd.DaemonStore(path=str(path))
    for i in range(40):
        store.add(f"torrent {i}", "", 1000, None)

    def churn(n):
        for j in range(20):
            store.update(f"torrent {n}", bytes_done=j, status="Downloading" if j % 2 else "Paused")
            store.save(str(path))

    threads = [threading.Thread(target=churn, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 40


# ---------------------------------------------------------------------------
# No pieces list in updates or on disk
# ---------------------------------------------------------------------------

def test_transfers_carry_no_pieces_list(tmp_path):
    path = tmp_path / "transfers.json"
    store = hd.DaemonStore(path=str(path))
    store.add("t", "magnet:?xt=urn:btih:" + "a" * 40, 10, None)
    assert "pieces" not in store.snapshot()[0]
    time.sleep(0.1)                              # saves run on a background thread
    assert "pieces" not in json.loads(path.read_text(encoding="utf-8"))["t"]


def test_pieces_lists_in_old_files_are_dropped(tmp_path):
    path = tmp_path / "transfers.json"
    path.write_text(json.dumps({"t": {"name": "t", "status": "Seeding", "pieces": [True] * 500}}),
                    encoding="utf-8")
    store = hd.DaemonStore()
    store.load(str(path))
    assert "pieces" not in store.get("t")


# ---------------------------------------------------------------------------
# Two torrents with one display name
# ---------------------------------------------------------------------------

@pytest.fixture
def engine():
    store = hd.DaemonStore()
    eng = hd.TorrentEngine(store)
    eng._create_session("127.0.0.1")
    yield eng
    for name in store.all_names():
        eng.remove(name)


def test_two_magnets_with_the_same_name_get_their_own_rows(engine, monkeypatch):
    # The kill-switch path adds at once (no metadata wait), the same naming
    # code as the normal path.
    monkeypatch.setattr(hd, "load_config", lambda: {"vpn_required": True})
    engine.vpn_ip = None
    first = "magnet:?xt=urn:btih:" + "1" * 40 + "&dn=Season+1"
    second = "magnet:?xt=urn:btih:" + "2" * 40 + "&dn=Season+1"
    a = engine.add_magnet(first)
    b = engine.add_magnet(second)
    assert a != b
    assert engine.store.get(a)["magnet"] == first
    assert engine.store.get(b)["magnet"] == second


# ---------------------------------------------------------------------------
# Resume data saved while running, merged with what is already saved
# ---------------------------------------------------------------------------

class _SilentHandle:
    """A torrent whose resume data never arrives within the wait."""
    def is_valid(self):
        return True

    def save_resume_data(self, *a):
        pass


class _QuietSession:
    def pop_alerts(self):
        return []


def test_resume_save_keeps_entries_for_torrents_that_did_not_answer(tmp_path, monkeypatch):
    path = tmp_path / "resume_data.json"
    monkeypatch.setattr(hd, "_RESUME_DATA_PATH", str(path))
    path.write_text(json.dumps({"slow": {"resume": "AAAA"}, "removed since": {"resume": "BBBB"}}),
                    encoding="utf-8")
    eng = hd.TorrentEngine(hd.DaemonStore())
    eng.ses = _QuietSession()
    eng._RESUME_ALERT_WAIT = 0.2
    eng.store.add("slow", "", 0, _SilentHandle())

    eng._save_resume_data()

    assert json.loads(path.read_text(encoding="utf-8")) == {"slow": {"resume": "AAAA"}}


def test_resume_data_is_saved_again_while_running(monkeypatch):
    eng = hd.TorrentEngine(hd.DaemonStore())
    saves = []
    monkeypatch.setattr(eng, "_RESUME_SAVE_INTERVAL", 0.05)
    monkeypatch.setattr(eng, "_save_resume_data", lambda *a, **k: saves.append(1))
    t = threading.Thread(target=eng._resume_data_loop, daemon=True)
    t.start()
    try:
        deadline = 2.0
        while len(saves) < 2 and deadline > 0:
            threading.Event().wait(0.05)
            deadline -= 0.05
    finally:
        eng._stopping.set()
        t.join(timeout=2)
    assert len(saves) >= 2


# ---------------------------------------------------------------------------
# One peers request for the map
# ---------------------------------------------------------------------------

_PEER = {
    "ip": "1.2.3.4", "port": 51413, "country": "Australia", "country_code": "AU",
    "client": "qBittorrent/5.0", "connection_type": "BT", "down_speed": 10.0,
    "up_speed": 0.0, "total_downloaded": 1, "total_uploaded": 0, "progress": 50.0,
    "is_hydra": False, "connecting": False,
}


def test_all_peers_comes_from_active_transfers_only(monkeypatch):
    store = hd.DaemonStore()
    for name, status, extra in (
        ("downloading", "Downloading", {}),
        ("seeding", "Seeding", {"peers": 2}),
        # Nobody connected: nothing to show, and with 30,000 seeding torrents
        # asking each for its peers every 5 s was 30,000 calls per refresh.
        ("seeding, nobody connected", "Seeding", {"peers": 0, "seeds": 0}),
        ("paused", "Paused", {}),
        ("held by kill switch", "Downloading", {"vpn_paused": True}),
        ("failed", "Failed", {}),
        ("preview", "Metadata ready", {"hidden": True}),
    ):
        store.add(name, "", 0, None)
        store.update(name, status=status, **extra)
    monkeypatch.setattr(hd, "store", store)
    monkeypatch.setattr(hd.engine, "get_peer_info", lambda name: [dict(_PEER)])

    groups = hd.get_all_peers()

    assert sorted(g["transfer"] for g in groups) == ["downloading", "seeding"]
    assert {g["status"] for g in groups} == {"Downloading", "Seeding"}
    assert groups[0]["peers"][0]["ip"] == "1.2.3.4"


def test_map_asks_for_all_peers_in_one_request():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "static", "index.html"), encoding="utf-8") as f:
        html = f.read()
    start = html.index("async function refreshPulseMap")
    body = html[start:html.index("\n}\n", start)]
    assert "`${BASE}/peers`" in body
    assert "/transfers/" not in body


# ---------------------------------------------------------------------------
# One library scan per torrent
# ---------------------------------------------------------------------------

def test_a_season_pack_triggers_one_library_scan(tmp_path, engine, monkeypatch):
    piece = 16 * 1024
    save_dir = tmp_path / "Show.S01.1080p"
    save_dir.mkdir()
    for ep in (1, 2, 3):
        (save_dir / f"Show.S01E0{ep}.mkv").write_bytes(os.urandom(piece))
    fs = lt.file_storage()
    lt.add_files(fs, str(save_dir))
    t = lt.create_torrent(fs, piece_size=piece)
    lt.set_piece_hashes(t, str(tmp_path))
    ti = lt.torrent_info(lt.bencode(t.generate()))
    params = lt.add_torrent_params()
    params.ti = ti
    params.save_path = str(tmp_path)
    handle = engine.ses.add_torrent(params)
    name = ti.name()
    engine.store.add(name, "", ti.total_size(), handle)
    engine.store.update(name, status="Seeding")

    library = tmp_path / "media" / "tv"
    monkeypatch.setattr(hd, "MEDIA_DIR_TV", str(library))
    monkeypatch.setattr(hd, "MEDIA_DIR_MOVIES", str(tmp_path / "media" / "movies"))
    monkeypatch.setattr(hd, "load_config", lambda: {"auto_move_to_plex": True})
    moved_with_notify = []

    def mover(basename, file_path, torrent_name=None, notify=True):
        moved_with_notify.append(notify)
        dest = library / "Show" / "Season 01" / basename
        dest.parent.mkdir(parents=True, exist_ok=True)
        return True, str(dest), None

    scans = []
    monkeypatch.setattr(hd, "auto_move_completed_download", mover)
    monkeypatch.setattr(hd, "notify_libraries", lambda: scans.append(1))

    engine._post_download(name, handle)

    assert moved_with_notify == [False, False, False]
    assert scans == [1]


# ---------------------------------------------------------------------------
# /status reuses the VPN watcher's answer
# ---------------------------------------------------------------------------

def test_cached_status_does_not_detect_again(monkeypatch):
    calls = []

    def detect():
        calls.append(1)
        return "wgpia0", "10.0.0.5"

    monkeypatch.setattr(vpn_guard, "detect_vpn_interface", detect)
    guard = vpn_guard.VPNGuard(check_interval=999)
    assert guard.cached_status() == (True, "wgpia0", "10.0.0.5")   # before start: detects
    guard._last_connected, guard._last_iface, guard._last_ip = True, "wgpia0", "10.0.0.5"
    calls.clear()
    for _ in range(5):
        assert guard.cached_status() == (True, "wgpia0", "10.0.0.5")
    assert calls == []


# ---------------------------------------------------------------------------
# No "finished" blip right after a preview is committed
# ---------------------------------------------------------------------------

class _JustCommittedStatus:
    """libtorrent's status a moment after commit: every file still at
    priority 0, so its state says finished although nothing was downloaded."""
    error = None
    has_metadata = True
    paused = False
    state = 4            # finished
    progress = 0.0
    is_finished = True
    is_seeding = False
    total_done = 0
    upload_rate = 0
    num_peers = 3
    num_seeds = 1
    num_pieces = 10


class _JustCommittedHandle:
    def status(self, flags=None):
        return _JustCommittedStatus()

    def resume(self):
        pass

    def pause(self):
        pass


def test_first_poll_after_commit_is_not_reported_as_finished():
    store = hd.DaemonStore()
    eng = hd.TorrentEngine(store)
    store.add("Sintel", "", 100, _JustCommittedHandle())
    seen = []
    real_update = store.update

    def update(name, **kw):
        if "status" in kw:
            seen.append(kw["status"])
        real_update(name, **kw)

    store.update = update
    t = threading.Thread(target=eng._monitor_download, args=("Sintel", _JustCommittedHandle(), 100), daemon=True)
    t.start()
    for _ in range(100):
        if seen:
            break
        threading.Event().wait(0.02)
    store.remove("Sintel")      # ends the monitor loop
    t.join(timeout=5)
    assert seen and seen[0] not in ("Finished", "Seeding"), seen


# ---------------------------------------------------------------------------
# A big transfer list doesn't make the map stutter
# ---------------------------------------------------------------------------
# With 665 torrents the page froze for ~75 ms once a second (the WebSocket
# update rewrote every row, and the browser laid out every row, on screen or
# not), and the map's dots jumped each time. Measured after the fix: no
# frames over 50 ms in 10 s, against 9 before.

def _ui_html():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "static", "index.html"), encoding="utf-8") as f:
        return f.read()


def test_row_update_writes_only_what_changed():
    html = _ui_html()
    start = html.index("function _patchCard(itemEl, t) {")
    body = html[start:html.index("\n}\n", start)]
    assert "_put(actionsEl" in body
    assert "actionsEl.innerHTML = b.actions" not in body
    assert "function _put(el, key, value, apply)" in html


def test_rows_out_of_view_skip_layout():
    assert "#transfers-list > .tx-item { content-visibility: auto;" in _ui_html()


def test_map_world_background_is_drawn_once_and_reused():
    html = _ui_html()
    start = html.index("function _render(now) {")
    body = html[start:html.index("\n  }\n", start)]
    assert "ctx.drawImage(bgCanvas, 0, 0)" in body
    # Redrawn only when its key changes, and the passport is part of the key.
    assert "if (key !== bgKey || !bgCanvas)" in body
    assert "passportStamp" in body
