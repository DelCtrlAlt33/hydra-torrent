"""Per-tracker minimum seeding time: the seed ratio must never cause a hit-and-run.

Before 2026-12-12 the global seed ratio removed a torrent the moment its ratio was reached, which on a
popular torrent can be within the hour. Private trackers count that as a hit-and-run. Now a tracker rule
("seed at least 72 h") has to be met first, and a private torrent from a tracker without a rule is never
removed automatically.
"""
import os
from datetime import timedelta

import libtorrent as lt
import pytest
from fastapi import HTTPException

import hydra_daemon as hd
from daemon_models import ConfigUpdate

H = 3600


def test_tracker_host_is_the_bare_host_name():
    assert hd._tracker_host('https://www.Tracker.example:443/announce/0123456789abcdef') == 'tracker.example'
    assert hd._tracker_host('udp://tracker.opentrackr.org:1337/announce') == 'tracker.opentrackr.org'
    assert hd._tracker_host('tracker.example') == 'tracker.example'        # typed into Settings
    assert hd._tracker_host('  TRACKER.example.  ') == 'tracker.example'
    assert hd._tracker_host('') == ''


def test_rules_are_cleaned_up_and_bad_ones_dropped():
    rules = hd._normalize_tracker_rules({'https://www.A.example/announce': 72, 'b.example': '48',
                                         'c.example': -1, 'd.example': 'soon', '': 5,
                                         'e.example': hd._MAX_RULE_HOURS + 1})
    assert rules == {'a.example': 72.0, 'b.example': 48.0}


def test_a_rule_covers_announce_hosts_under_it_but_not_lookalikes():
    rules = {'tracker.example': 72.0}
    assert hd._rule_hours_for('tracker.example', rules) == 72.0
    assert hd._rule_hours_for('announce.tracker.example', rules) == 72.0
    assert hd._rule_hours_for('eviltracker.example', rules) is None
    assert hd._rule_hours_for('tracker.example.evil', rules) is None
    assert hd._rule_hours_for('', rules) is None


@pytest.mark.parametrize('private, host, seeded_h, rules, owed', [
    (True,  'priv.example', 500, {},                    float('inf')),  # no rule: never auto-remove
    (True,  'priv.example', 10,  {'priv.example': 72},  62 * H),        # rule not met yet
    (True,  'priv.example', 72,  {'priv.example': 72},  None),          # rule met
    (False, 'pub.example',  0,   {},                    None),          # public, no rule: as before
    (False, 'pub.example',  1,   {'pub.example': 24},   23 * H),        # a rule counts for public too
    (True,  '',             500, {'priv.example': 72},  float('inf')),  # private, tracker unknown
])
def test_what_is_owed(private, host, seeded_h, rules, owed):
    assert hd._seed_time_owed(private, host, seeded_h * H, rules) == owed


# ---------------------------------------------------------------------------
# The seeding loop with real torrent info, fake libtorrent status
# ---------------------------------------------------------------------------

PRIV_URL = 'https://priv.example/announce/0123456789abcdef0123456789abcdef'


@pytest.fixture(scope="module")
def make_ti(tmp_path_factory):
    d = tmp_path_factory.mktemp("tr")
    f = d / "x.bin"
    f.write_bytes(os.urandom(40000))

    def make(private, url):
        fs = lt.file_storage()
        lt.add_files(fs, str(f))
        ct = lt.create_torrent(fs)
        ct.add_tracker(url)
        ct.set_priv(private)
        lt.set_piece_hashes(ct, str(d))
        return lt.torrent_info(lt.bencode(ct.generate()))
    return make


class _Status:
    error = None
    paused = False
    state = 5
    total_upload = 1000            # 1000 / 500 bytes = ratio 2.0
    upload_rate = 0.0
    num_peers = 0
    num_seeds = 0

    def __init__(self, seeded_hours):
        self.seeding_duration = timedelta(hours=seeded_hours)


class _Handle:
    def __init__(self, ti, url, seeded_hours):
        self.ti, self.url, self.seeded = ti, url, seeded_hours

    def status(self, flags=None):
        return _Status(self.seeded)

    def torrent_file(self):
        return self.ti

    def trackers(self):
        return [{'url': self.url}] + [{'url': u} for u in hd._TRACKERS]

    def pause(self):
        pass

    def resume(self):
        pass


def _run(monkeypatch, handle, cfg):
    eng = hd.TorrentEngine(hd.DaemonStore())
    eng.store.add("t", "", 500, handle)
    eng.store.update("t", status="Seeding")
    removed = []
    monkeypatch.setattr(eng, "remove", lambda name, delete_files=False: removed.append(name))
    monkeypatch.setattr(hd, "load_config", lambda: cfg)
    eng._monitor_seeding("t", handle)
    eng._stopping.set()
    return removed


def test_private_torrent_without_a_rule_is_kept_at_the_seed_ratio(make_ti, monkeypatch):
    h = _Handle(make_ti(True, PRIV_URL), PRIV_URL, seeded_hours=1)
    assert _run(monkeypatch, h, {'seed_ratio': 1.5}) == []


def test_private_torrent_is_kept_until_its_tracker_rule_is_met(make_ti, monkeypatch):
    ti = make_ti(True, PRIV_URL)
    cfg = {'seed_ratio': 1.5, 'tracker_rules': {'priv.example': 72}}
    assert _run(monkeypatch, _Handle(ti, PRIV_URL, seeded_hours=71), cfg) == []
    assert _run(monkeypatch, _Handle(ti, PRIV_URL, seeded_hours=72), cfg) == ["t"]


def test_public_torrent_is_still_removed_at_the_seed_ratio(make_ti, monkeypatch):
    url = 'udp://tracker.opentrackr.org:1337/announce'
    h = _Handle(make_ti(False, url), url, seeded_hours=0)
    assert _run(monkeypatch, h, {'seed_ratio': 1.5}) == ["t"]


def test_tracker_is_the_torrents_own_not_hydras_public_list(make_ti):
    h = _Handle(make_ti(True, PRIV_URL), PRIV_URL, 0)
    assert hd._torrent_tracker(h) == (True, 'priv.example')


def test_passkey_url_counts_as_private_even_without_the_flag(make_ti):
    # e.g. a torrent whose metadata is not known: the URL gives it away
    h = _Handle(None, PRIV_URL, 0)
    assert hd._torrent_tracker(h) == (True, 'priv.example')


# ---------------------------------------------------------------------------
# Settings API
# ---------------------------------------------------------------------------

def _patch(monkeypatch, **fields):
    saved = {}
    monkeypatch.setattr(hd, "load_config", lambda: {})
    monkeypatch.setattr(hd, "save_config_values", lambda u: saved.update(u) or dict(saved))
    hd.update_config(ConfigUpdate(**fields))
    return saved


def test_rules_are_saved_cleaned_up(monkeypatch):
    saved = _patch(monkeypatch, tracker_rules={'https://www.Priv.example/announce/KEY': 72, 'b.example': 0})
    assert saved['tracker_rules'] == {'priv.example': 72.0, 'b.example': 0.0}


@pytest.mark.parametrize('rules', [{'priv.example': -1}, {'priv.example': 10 ** 6}, {'': 5}])
def test_bad_rules_are_refused(monkeypatch, rules):
    with pytest.raises(HTTPException) as e:
        _patch(monkeypatch, tracker_rules=rules)
    assert e.value.status_code == 400


def test_rules_are_returned_with_the_config(monkeypatch):
    monkeypatch.setattr(hd, "load_config", lambda: {'tracker_rules': {'Priv.example': 72, 'bad': 'x'}})
    assert hd.get_config().tracker_rules == {'priv.example': 72.0}
