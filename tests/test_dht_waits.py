"""A Hydra with no torrents says nothing to the outside world.

Found on the new test Mac (2026-12-18): Suricata on the home network flagged
"ET P2P BitTorrent DHT ping request" from Hydra's port, five minutes before
the first VPN app was even installed and with not one torrent in Hydra. DHT
reveals no content, only "a torrent client runs at this address", but an app
that has been asked for nothing shouldn't announce itself. DHT now comes on
when the first torrent goes in, through any of the ways one can be added.
"""
import pytest

lt = pytest.importorskip("libtorrent")
hd = pytest.importorskip("hydra_daemon")


@pytest.fixture
def engine():
    eng = hd.TorrentEngine(hd.DaemonStore())
    eng._create_session("127.0.0.1")
    yield eng
    eng._stopping.set()


def _magnet_params():
    params = lt.parse_magnet_uri("magnet:?xt=urn:btih:" + "9" * 40)
    params.save_path = "."
    return params


def test_a_fresh_session_has_dht_off(engine):
    assert engine.ses.get_settings()["enable_dht"] is False


def test_the_first_torrent_turns_dht_on(engine):
    engine._add_torrent(_magnet_params())
    assert engine.ses.get_settings()["enable_dht"] is True


def test_a_session_made_again_keeps_dht_on_once_there_were_torrents(engine):
    engine._add_torrent(_magnet_params())
    engine._create_session("127.0.0.1")
    assert engine.ses.get_settings()["enable_dht"] is True


def test_every_way_of_adding_goes_through_the_one_place():
    import inspect
    src = inspect.getsource(hd)
    assert src.count("self.ses.add_torrent(") == 1, "a torrent can enter the session without turning DHT on"
