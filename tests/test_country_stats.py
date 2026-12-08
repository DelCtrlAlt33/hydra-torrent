"""Passport map stats: per-country lifetime totals built from peer samples."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from country_stats import CountryStats, client_family  # noqa: E402


def _peer(ip='203.0.113.5', port=51413, code='IS', down=0, up=0, client='qBittorrent 4.6.2',
          connecting=False, transfer='t1', ds=0, us=0):
    return {'transfer': transfer, 'ip': ip, 'port': port, 'country': 'Iceland', 'country_code': code,
            'client': client, 'connecting': connecting, 'total_downloaded': down,
            'total_uploaded': up, 'down_speed': ds, 'up_speed': us}


def test_client_family_drops_versions():
    assert client_family('qBittorrent 4.6.2') == 'qBittorrent'
    assert client_family('Transmission/4.0.5') == 'Transmission'
    assert client_family('uTorrent 3.6') == 'uTorrent'
    assert client_family('libtorrent (Rasterbar) 2.0.10') == 'libtorrent (Rasterbar)'
    assert client_family('') == 'Unknown'
    assert client_family(None) == 'Unknown'


def test_byte_deltas_are_counted_once(tmp_path):
    s = CountryStats(str(tmp_path / 'c.json'))
    assert s.record([_peer(down=1000, up=10)], now=100) == [('IS', 'Iceland')]
    assert s.record([_peer(down=3000, up=30)], now=115) == []   # not "new" again
    c = s.snapshot()['countries']['IS']
    assert (c['down'], c['up'], c['peers']) == (3000, 30, 1)
    assert c['clients'] == {'qBittorrent': 1}
    assert c['first_seen'] == 100 and c['last_seen'] == 115


def test_counter_reset_counts_the_new_total(tmp_path):
    s = CountryStats(str(tmp_path / 'c.json'))
    s.record([_peer(down=5000)], now=0)
    s.record([_peer(down=200)], now=15)       # libtorrent reconnected, counter restarted
    assert s.snapshot()['countries']['IS']['down'] == 5200


def test_connecting_and_unknown_country_peers_are_ignored(tmp_path):
    s = CountryStats(str(tmp_path / 'c.json'))
    s.record([_peer(connecting=True), _peer(ip='198.51.100.1', code='')], now=0)
    assert s.snapshot()['total'] == 0


def test_same_peer_in_two_transfers_is_two_connections(tmp_path):
    s = CountryStats(str(tmp_path / 'c.json'))
    s.record([_peer(transfer='a', down=10), _peer(transfer='b', down=20)], now=0)
    c = s.snapshot()['countries']['IS']
    assert (c['peers'], c['down']) == (2, 30)


def test_forgotten_peer_counts_as_new_connection(tmp_path):
    s = CountryStats(str(tmp_path / 'c.json'))
    s.record([_peer(down=100)], now=0)
    s.record([], now=CountryStats.FORGET_AFTER + 1)
    s.record([_peer(down=100)], now=CountryStats.FORGET_AFTER + 2)
    c = s.snapshot()['countries']['IS']
    assert (c['peers'], c['down']) == (2, 200)


def test_best_speeds_kept(tmp_path):
    s = CountryStats(str(tmp_path / 'c.json'))
    s.record([_peer(ds=5000, us=10)], now=0)
    s.record([_peer(ds=100, us=900)], now=15)
    c = s.snapshot()['countries']['IS']
    assert (c['best_down'], c['best_up']) == (5000, 900)


def test_client_list_is_capped(tmp_path):
    s = CountryStats(str(tmp_path / 'c.json'))
    s.record([_peer(ip=f'203.0.113.{i}', client=f'Client{chr(65 + i)} 1.0') for i in range(20)], now=0)
    clients = s.snapshot()['countries']['IS']['clients']
    assert len(clients) <= 13 and clients.get('Other') == 8


def test_saved_file_has_no_ip_addresses_and_reloads(tmp_path):
    path = tmp_path / 'c.json'
    s = CountryStats(str(path))
    s.record([_peer(ip='203.0.113.77', port=6881, down=42)], now=0)
    s.maybe_save(force=True)
    raw = path.read_text(encoding='utf-8')
    assert '203.0.113.77' not in raw and '6881' not in raw
    again = CountryStats(str(path))
    assert again.snapshot()['countries']['IS']['down'] == 42


def test_save_is_throttled(tmp_path):
    path = tmp_path / 'c.json'
    s = CountryStats(str(path))
    s.record([_peer(down=1)], now=0)
    s.maybe_save(now=1000)
    s.record([_peer(down=2)], now=1001)
    s.maybe_save(now=1010)                   # within SAVE_INTERVAL: not written
    assert json.loads(path.read_text())['countries']['IS']['down'] == 1
    s.maybe_save(now=1000 + CountryStats.SAVE_INTERVAL)
    assert json.loads(path.read_text())['countries']['IS']['down'] == 2


def test_unreadable_file_starts_fresh(tmp_path):
    path = tmp_path / 'c.json'
    path.write_text('{not json', encoding='utf-8')
    assert CountryStats(str(path)).snapshot()['total'] == 0
