"""A torrent the kill switch is holding shows no speed.

Found on the Mac while taking the release pictures: five seconds after the
VPN was cut, the rows said "vpn paused", 0 peers, and still 185 KB/s up, and
the top bar 17 MB/s down. Nothing was moving (packet captures showed 0
packets), but the speeds look back a few seconds, so they still counted
traffic from before the cut. In a picture of the kill switch that reads as a
leak.
"""
import os
import threading
import time

import pytest

lt = pytest.importorskip("libtorrent")
hd = pytest.importorskip("hydra_daemon")

PIECE = 16 * 1024


@pytest.fixture
def engine():
    store = hd.DaemonStore()
    eng = hd.TorrentEngine(store)
    eng._create_session("127.0.0.1")
    yield eng
    eng._stopping.set()


def _have_half(tmp_path):
    src = tmp_path / "src" / "item"
    src.mkdir(parents=True)
    for name in ("a.bin", "b.bin"):
        (src / name).write_bytes(os.urandom(PIECE * 8))
    fs = lt.file_storage()
    lt.add_files(fs, str(src))
    t = lt.create_torrent(fs, piece_size=PIECE)
    lt.set_piece_hashes(t, str(tmp_path / "src"))
    ti = lt.torrent_info(lt.bencode(t.generate()))
    dest = tmp_path / "dl" / "item"
    dest.mkdir(parents=True)
    os.replace(src / "a.bin", dest / "a.bin")         # half of it is here
    return ti, str(tmp_path / "dl")


def test_held_by_the_kill_switch_shows_no_speed(tmp_path, engine):
    ti, save = _have_half(tmp_path)
    params = lt.add_torrent_params()
    params.ti, params.save_path = ti, save
    handle = engine.ses.add_torrent(params)
    end = time.time() + 20
    while handle.status().total_done == 0 and time.time() < end:
        time.sleep(0.1)
    done = handle.status().total_done
    assert done > 0, "test setup: the half on disk was not found"

    name = "item"
    engine.store.add(name, "magnet:?xt=urn:btih:" + "7" * 40, ti.total_size(), handle)
    # As it is a moment after the cut: those bytes "arrived" two seconds ago.
    engine.store.update(name, auto_organize=False, vpn_paused=True, paused=True,
                        prev_bytes=0, prev_time=time.time() - 2)
    threading.Thread(target=engine._monitor_download,
                     args=(name, handle, ti.total_size()), daemon=True).start()

    end = time.time() + 10
    while engine.store.get(name).get("prev_bytes") != done and time.time() < end:
        time.sleep(0.1)
    t = engine.store.get(name)
    assert t["prev_bytes"] == done, "the loop never ran"
    assert t["speed_down"] == 0.0
    assert t["speed_up"] == 0.0
