"""The Seeding tab is off for a casual downloader and comes on when it is needed.

Decided 2026-12-13: an average downloader wants every download, finished and
seeding ones too, in Transfers (finished torrents moving to another tab after
a day read as "my download vanished"). A big seeder wants them out of the way
in the Seeding tab. So it is off by default, turns itself on (once, said on
the page) when someone imports a library, seeds a private-tracker torrent or
sets a seeding rule, never overrides the user's own choice, and is forced on
past DaemonStore.SPLIT_LIMIT finished torrents so Transfers can't freeze.
"""
import time

import pytest

import config
import hydra_daemon as hd
from daemon_models import ConfigUpdate


def _store_with(n_finished=1):
    store = hd.DaemonStore()
    for i in range(n_finished):
        store.add(f"done{i}", "", 1, None)
        store.update(f"done{i}", status='Seeding', completed_at=time.time() - 7 * 86400)
    store.add("downloading", "", 1, None)
    store.update("downloading", status='Downloading')
    return store


def test_off_by_default_everything_stays_in_transfers():
    store = _store_with(3)
    assert not hd.DaemonStore.split
    assert len(store.transfers_snapshot()) == 4 and store.seeding_values(('name',)) == []
    assert hd._seeding_mode() == {'on': False, 'choice': None, 'reason': ''}


def test_turned_on_finished_torrents_move_after_a_day(monkeypatch):
    store = _store_with(3)
    monkeypatch.setattr(hd, 'store', store)
    config.save_config_values({'seeding_tab': True})
    hd._apply_seeding_mode()
    assert [t['name'] for t in store.transfers_snapshot()] == ['downloading']
    assert len(store.seeding_values(('name',))) == 3


@pytest.mark.parametrize('reason', ['import', 'private', 'rules'])
def test_it_comes_on_by_itself_when_needed_and_says_why(monkeypatch, reason):
    monkeypatch.setattr(hd, 'store', _store_with())
    assert hd._auto_enable_seeding_tab(reason)
    assert hd.DaemonStore.split and hd._seeding_mode() == {'on': True, 'choice': True, 'reason': reason}


def test_a_users_choice_is_never_overridden(monkeypatch):
    monkeypatch.setattr(hd, 'store', _store_with())
    config.save_config_values({'seeding_tab': False})
    assert not hd._auto_enable_seeding_tab('private')
    assert not hd.DaemonStore.split


def test_a_huge_library_goes_to_the_seeding_tab_anyway(monkeypatch):
    """Transfers froze with thousands of torrents (benchmarks/seeding-30k)."""
    monkeypatch.setattr(hd.DaemonStore, 'SPLIT_LIMIT', 5)
    store = _store_with(6)
    monkeypatch.setattr(hd, 'store', store)
    config.save_config_values({'seeding_tab': False})
    hd._apply_seeding_mode()
    assert hd.DaemonStore.split and hd._seeding_mode()['reason'] == 'size'
    assert [t['name'] for t in store.transfers_snapshot()] == ['downloading']


def test_the_setting_applies_at_once_and_clears_the_reason(monkeypatch):
    monkeypatch.setattr(hd, 'store', _store_with())
    hd._auto_enable_seeding_tab('rules')
    hd.update_config(ConfigUpdate(seeding_tab=False))
    assert not hd.DaemonStore.split
    assert config.load_config().get('seeding_tab') is False and not config.load_config().get('seeding_tab_reason')


def test_setting_a_rule_turns_it_on(monkeypatch):
    monkeypatch.setattr(hd, 'store', _store_with())
    hd.update_config(ConfigUpdate(tracker_rules={'tracker.example': 72}))
    assert hd._seeding_mode() == {'on': True, 'choice': True, 'reason': 'rules'}


def test_a_private_torrent_seeding_turns_it_on(monkeypatch):
    class _TI:
        def priv(self):
            return True

    class _H:
        def trackers(self):
            return [{'url': 'https://priv.example/announce'}]

        def torrent_file(self):
            return _TI()

        def status(self, flags=None):
            raise RuntimeError('not needed')

    store = _store_with()
    monkeypatch.setattr(hd, 'store', store)
    eng = hd.TorrentEngine(store)
    monkeypatch.setattr(eng, '_seed_tick', lambda *a, **k: False)
    eng._monitor_seeding('done0', _H())
    assert hd._seeding_mode() == {'on': True, 'choice': True, 'reason': 'private'}
