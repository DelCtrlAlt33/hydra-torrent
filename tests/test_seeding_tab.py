"""The Seeding tab, and Transfers without long-term seeds.

With 30,000 seeding torrents (2026-12-12) every WebSocket push carried the whole list, 16.7 MB, and the
page froze for about two minutes on load and stayed blocked 90% of the time. Now finished torrents move to
the Seeding tab after a day, the WebSocket only carries Transfers, and the Seeding tab only ever fetches a
summary and one page of rows.
"""
import os
import time

import pytest
from fastapi import HTTPException

import hydra_daemon as hd

# The Seeding tab is off by default; these test it, so it is on.
pytestmark = pytest.mark.usefixtures('seeding_tab_on')
from daemon_models import SeedingBulkRequest

DAY = hd.DaemonStore.JUST_FINISHED


def _store_with(entries):
    store = hd.DaemonStore()
    for name, fields in entries.items():
        store.add(name, "", 1000, None)
        store.update(name, **fields)
    return store


@pytest.mark.parametrize('fields, long_term', [
    ({'status': 'Downloading'}, False),                                  # never finished
    ({'status': 'Seeding', 'completed_at': time.time() - 60}, False),    # just finished: stays in Transfers
    ({'status': 'Seeding', 'completed_at': time.time() - DAY - 1}, True),
    ({'status': 'Seeding', 'completed_at': 0.0}, True),                  # finished before Hydra recorded when
    ({'status': 'Paused', 'completed_at': 0.0}, True),
    ({'status': 'Failed', 'completed_at': 0.0}, True),                   # a seed with an error: Seeding tab
    ({'status': 'Downloading', 'completed_at': 0.0}, False),             # downloading again (recheck)
])
def test_which_torrents_are_long_term_seeds(fields, long_term):
    assert hd.DaemonStore.is_long_term_seed(fields) == long_term


def test_transfers_and_seeding_split_the_list():
    store = _store_with({'downloading': {'status': 'Downloading'},
                         'just finished': {'status': 'Seeding', 'completed_at': time.time()},
                         'old seed': {'status': 'Seeding', 'completed_at': 0.0}})
    assert sorted(t['name'] for t in store.transfers_snapshot()) == ['downloading', 'just finished']
    assert [v[0] for v in store.seeding_values(('name',))] == ['old seed']
    assert len(store.snapshot()) == 3                       # /transfers (API) still lists everything


def test_a_long_term_seed_changing_does_not_wake_the_transfers_broadcaster():
    store = _store_with({'old seed': {'status': 'Seeding', 'completed_at': 0.0},
                         'downloading': {'status': 'Downloading'}})
    store.take_changed()
    store.update('old seed', speed_up=5.0, peers=3)
    assert not store.take_changed()
    store.update('downloading', speed_down=5.0)
    assert store.take_changed()


def test_a_restored_seed_without_a_finish_time_goes_to_the_seeding_tab(monkeypatch):
    class _H:
        def status(self, flags=None):
            raise RuntimeError("not needed")
    eng = hd.TorrentEngine(hd.DaemonStore())
    eng.store.add('old', '', 1000, _H())
    eng.store.update('old', status='Seeding')
    monkeypatch.setattr(eng, '_seed_tick', lambda *a, **k: False)
    eng._monitor_seeding('old', _H())
    assert eng.store.get('old')['completed_at'] == 0.0
    assert hd.DaemonStore.is_long_term_seed(eng.store.get('old'))


def _row(**kw):
    row = {'problem': False, 'owed': None, 'paused': False, 'speed_up': 0.0}
    row.update(kw)
    return row


@pytest.mark.parametrize('row, tags', [
    (_row(), {'done'}),
    (_row(owed=3600), {'owed'}),
    (_row(owed=-1), {'owed'}),                               # private, no rule: owed, amount unknown
    (_row(owed=3600, paused=True), {'owed', 'attention'}),   # heading for a hit-and-run
    (_row(problem=True), {'problems', 'failed', 'attention'}),
    (_row(tracker_state='unregistered'), {'problems', 'unregistered', 'attention'}),
    (_row(tracker_state='error'), {'done'}),                 # a failing tracker is shown, not a problem
    (_row(speed_up=10.0), {'done', 'earning'}),
])
def test_seeding_tags(row, tags):
    assert hd._seed_tags(row) == tags


@pytest.fixture
def seeding_engine(monkeypatch):
    """1,000 long-term seeds over two trackers, without libtorrent."""
    store = hd.DaemonStore()
    eng = hd.TorrentEngine(store)
    for i in range(1000):
        name = f"Movie.{i:04d}"
        store.add(name, "", 1000 + i, None)
        store.update(name, status='Seeding', completed_at=0.0, total_uploaded=i * 10, ratio=i / 100,
                     speed_up=(5.0 if i % 10 == 0 else 0.0))
        host = 'a.example' if i < 600 else 'b.example'
        eng._seeders[name] = (None, {'tracker_host': host, 'private': True,
                                     'seeded': 7200.0 if i % 2 else 60.0})
    monkeypatch.setattr(hd, 'engine', eng)
    monkeypatch.setattr(hd, 'store', store)
    monkeypatch.setattr(hd, 'load_config', lambda: {'tracker_rules': {'a.example': 1}})
    return eng


def test_summary_counts_per_tracker(seeding_engine):
    s = hd.seeding_summary()
    assert s['totals']['torrents'] == 1000 and s['totals']['trackers'] == 2
    a, b = s['trackers']                                     # biggest first
    assert (a['tracker'], a['torrents'], a['rule_hours']) == ('a.example', 600, 1.0)
    assert (b['tracker'], b['torrents'], b['rule_hours']) == ('b.example', 400, None)
    assert a['done'] == 300 and a['owed'] == 300             # 1 h rule: the 2 h-seeded half is done
    assert b['owed'] == 400                                  # private, no rule: all owed
    assert s['totals']['earning'] == 100


def test_summary_counts_matches_for_a_filter_and_search(seeding_engine):
    s = hd.seeding_summary(filter='done', q='movie.00')
    assert s['totals']['matching'] == sum(1 for i in range(100) if i % 2)   # Movie.0000-0099, done ones


def test_list_is_one_sorted_page(seeding_engine, monkeypatch):
    page = hd.seeding_list(tracker='a.example', sort='uploaded', dir='desc', offset=0, limit=50)
    assert page['total'] == 600 and len(page['rows']) == 50
    assert page['rows'][0]['name'] == 'Movie.0599'
    nxt = hd.seeding_list(tracker='a.example', sort='uploaded', dir='desc', offset=50, limit=50)
    assert nxt['rows'][0]['name'] == 'Movie.0549'
    monkeypatch.setattr(hd, '_SEED_PAGE_MAX', 300)
    assert len(hd.seeding_list(limit=10 ** 6)['rows']) == 300      # never the whole list


def test_list_filter_and_search(seeding_engine):
    owed = hd.seeding_list(tracker='a.example', filter='owed', limit=500)
    assert owed['total'] == 300 and all(r['owed'] for r in owed['rows'])
    found = hd.seeding_list(q='MOVIE.0123')
    assert [r['name'] for r in found['rows']] == ['Movie.0123']


@pytest.mark.parametrize('kw', [{'filter': 'nope'}, {'sort': 'nope'}])
def test_list_refuses_unknown_filters_and_sorts(seeding_engine, kw):
    with pytest.raises(HTTPException) as e:
        hd.seeding_list(**kw)
    assert e.value.status_code == 400


def test_bulk_actions(seeding_engine, monkeypatch):
    done = []
    monkeypatch.setattr(seeding_engine, 'pause', lambda name: done.append(('pause', name)))
    monkeypatch.setattr(seeding_engine, 'remove', lambda name, delete_files=False: done.append(('remove', name, delete_files)))
    r = hd.seeding_bulk(SeedingBulkRequest(names=['Movie.0001', 'gone'], action='pause'))
    assert r == {'done': 1, 'missing': ['gone']} and done == [('pause', 'Movie.0001')]
    hd.seeding_bulk(SeedingBulkRequest(names=['Movie.0002'], action='remove'))
    assert done[-1] == ('remove', 'Movie.0002', False)       # the files are kept
    with pytest.raises(HTTPException):
        hd.seeding_bulk(SeedingBulkRequest(names=['Movie.0001'], action='delete everything'))


def test_transfers_rendering_is_not_quadratic():
    """names.includes() inside the row loop compared every row with every
    name: about 900 million comparisons per update at 30,000 torrents."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "static", "index.html"), encoding="utf-8") as f:
        html = f.read()
    start = html.index("function renderTransfers(")
    body = html[start:html.index("\n}\n", start)]
    body = "\n".join(l for l in body.splitlines() if not l.strip().startswith("//"))   # code, not comments
    assert "names.includes(" not in body
    assert "new Set(" in body
    assert "querySelectorAll('.tx-item[data-name]');\n      if (idx" not in body


def test_a_paused_seed_keeps_its_tracker_and_is_flagged(monkeypatch):
    """Found with the demo (2026-12-12): a paused or failed seed is not in the
    seeding loop, so the tab lost its tracker, and a paused private torrent
    that still owed seeding time showed as "done" instead of a hit-and-run risk."""
    store = hd.DaemonStore()
    eng = hd.TorrentEngine(store)
    store.add('paused seed', '', 1000, None)
    store.update('paused seed', status='Paused', paused=True, completed_at=0.0,
                 tracker_host='priv.example', is_private=True)
    monkeypatch.setattr(hd, 'load_config', lambda: {'tracker_rules': {'priv.example': 72}})
    (row,) = eng.seeding_rows()
    assert row['tracker'] == 'priv.example' and row['private'] and row['owed'] > 0
    assert hd._seed_tags(row) == {'owed', 'attention'}


def test_an_older_entry_without_a_saved_tracker_is_looked_up_once(monkeypatch):
    class _H:
        calls = 0
        def trackers(self):
            _H.calls += 1
            return [{'url': 'https://priv.example/announce/0123456789abcdef0123456789abcdef'}]
        def torrent_file(self):
            return None
    store = hd.DaemonStore()
    eng = hd.TorrentEngine(store)
    store.add('old', '', 1000, _H())
    store.update('old', status='Paused', paused=True, completed_at=0.0)
    monkeypatch.setattr(hd, 'load_config', lambda: {})
    (row,) = eng.seeding_rows()
    assert (row['tracker'], row['private']) == ('priv.example', True)
    assert store.get('old')['tracker_host'] == 'priv.example'          # kept for next time
    eng._seeding_cache = None
    eng.seeding_rows()
    assert _H.calls == 1


def test_bulk_acts_on_everything_matching(seeding_engine, monkeypatch):
    """"Select all 300 done on a.example": one request, decided by the server."""
    from daemon_models import SeedingMatch
    acted = []
    monkeypatch.setattr(seeding_engine, 'remove', lambda name, delete_files=False: acted.append(name))
    r = hd.seeding_bulk(SeedingBulkRequest(match=SeedingMatch(tracker='a.example', filter='done'),
                                           exclude=['Movie.0001'], action='remove'))
    assert r['done'] == 299 and 'Movie.0001' not in acted              # unticked rows are left alone
    assert all(int(n[-4:]) < 600 and int(n[-4:]) % 2 for n in acted)   # a.example, the done half


def test_bulk_match_is_judged_when_the_action_runs(seeding_engine, monkeypatch):
    from daemon_models import SeedingMatch
    acted = []
    monkeypatch.setattr(seeding_engine, 'pause', lambda name: acted.append(name))
    hd.seeding_list(tracker='a.example', filter='done')                 # page drawn (rows cached)
    seeding_engine._seeders['Movie.0001'][1]['seeded'] = 0.0             # now owes time again
    hd.seeding_bulk(SeedingBulkRequest(match=SeedingMatch(tracker='a.example', filter='done'), action='pause'))
    assert 'Movie.0001' not in acted


@pytest.mark.parametrize('kw', [{}, {'names': ['Movie.0001'], 'match': {'filter': 'done'}}])
def test_bulk_needs_names_or_a_match(seeding_engine, kw):
    with pytest.raises(HTTPException) as e:
        hd.seeding_bulk(SeedingBulkRequest(action='pause', **kw))
    assert e.value.status_code == 400


def test_imported_torrents_go_straight_to_the_seeding_tab():
    """An imported library is not "just finished": imported into Transfers,
    a big qBittorrent library that finished recently froze the page (found
    importing 30,000 that finished that day)."""
    fields = {'status': 'Seeding', 'completed_at': time.time() - 60, 'imported_from': 'qBittorrent'}
    assert hd.DaemonStore.is_long_term_seed(fields)
    store = _store_with({'imported': fields})
    assert store.transfers_snapshot() == [] and len(store.seeding_values(('name',))) == 1


def test_a_trackers_own_words_beat_cant_reach_it_in_the_summary(seeding_engine):
    """A tracker group shows one example of what its tracker says. Some of its
    torrents' announces fail on the network while others get the tracker's
    real answer: the real answer is the one worth showing."""
    eng = seeding_engine
    eng._tracker_status['Movie.0000'] = {'state': 'error', 'msg': "can't reach the tracker", 'net': True,
                                         'detail': 'timed out', 'at': time.time()}
    eng._tracker_status['Movie.0001'] = {'state': 'error', 'msg': 'Tracker is down for maintenance', 'at': time.time()}
    eng._seeding_cache = None
    a = hd.seeding_summary()['trackers'][0]
    assert (a['tracker_errors'], a['tracker_msg'], a['tracker_net']) == (2, 'Tracker is down for maintenance', False)
    row = next(r for r in hd.seeding_list(tracker='a.example', limit=1000)['rows'] if r['name'] == 'Movie.0000')
    assert (row['tracker_msg'], row['tracker_net'], row['tracker_detail']) == ("can't reach the tracker", True, 'timed out')
