"""Torrents their tracker has deleted ("unregistered"), and what each tracker last said.

When a tracker deletes a torrent, its announce reply says so ("Unregistered torrent", "Torrent not
found"...). Cleaning those up is a big seeder's most common chore; Hydra didn't read tracker replies at all.
"""
import http.server
import os
import threading
import time
import urllib.parse

import libtorrent as lt
import pytest

import hydra_daemon as hd


@pytest.mark.parametrize('reason', [
    'Unregistered torrent', 'Torrent not registered with this tracker', 'Torrent not found',
    'torrent does not exist', 'Infohash not found.', 'Torrent has been deleted', 'Trumped',
    'Complete Season Uploaded', 'unknown torrent', "I'm sorry Dave, I can't do that",
])
def test_tracker_words_for_a_deleted_torrent(reason):
    assert hd._classify_tracker_failure(reason) == 'unregistered'


@pytest.mark.parametrize('reason', [
    'Unregistered client', 'Your client is not on the whitelist', 'Passkey not registered',
    'Invalid passkey', 'User account disabled', 'Tracker is down for maintenance', '', None,
])
def test_messages_about_the_client_or_account_are_not_a_deleted_torrent(reason):
    assert hd._classify_tracker_failure(reason) == 'error'


# ---------------------------------------------------------------------------
# Real libtorrent: stub trackers answer, Hydra's pump and rows decide
# ---------------------------------------------------------------------------

ANSWERS = {'unregistered': {b'failure reason': b'Unregistered torrent'},
           'client': {b'failure reason': b'Unregistered client'},
           'ok': {b'interval': 1800, b'peers': b''}}


@pytest.fixture
def trackers():
    servers = {}
    for kind, reply in ANSWERS.items():
        body = lt.bencode(reply)

        class _T(http.server.BaseHTTPRequestHandler):
            def do_GET(self, body=body):
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _T)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers[kind] = srv
    yield {k: f'http://127.0.0.1:{v.server_address[1]}/announce' for k, v in servers.items()}
    for v in servers.values():
        v.shutdown()


def test_unregistered_torrents_are_found_and_offered_for_removal(trackers, tmp_path, monkeypatch, seeding_tab_on):
    eng = hd.TorrentEngine(hd.DaemonStore())
    eng.ses = lt.session({'enable_dht': False, 'listen_interfaces': '127.0.0.1:0',
                          'alert_mask': int(lt.alert.category_t.tracker_notification
                                            | lt.alert.category_t.error_notification)})
    monkeypatch.setattr(hd, 'load_config', lambda: {})
    for kind, url in trackers.items():
        f = tmp_path / kind
        f.write_bytes(os.urandom(16384))
        fs = lt.file_storage()
        lt.add_files(fs, str(f))
        ct = lt.create_torrent(fs, 16384)
        ct.add_tracker(url)
        ct.set_priv(True)
        lt.set_piece_hashes(ct, str(tmp_path))
        p = lt.add_torrent_params()
        p.ti = lt.torrent_info(lt.bencode(ct.generate()))
        p.save_path = str(tmp_path)
        p.flags |= lt.torrent_flags.seed_mode
        h = eng.ses.add_torrent(p)
        eng.store.add(kind, '', 16384, h)
        eng.store.update(kind, status='Seeding', completed_at=0.0, tracker_host='127.0.0.1', is_private=True)

    t = time.time()
    while time.time() - t < 15 and len(eng._tracker_status) < 3:
        eng._pump_alerts()
        time.sleep(0.2)
    status = {k: eng._tracker_status.get(k, {}).get('state') for k in ANSWERS}
    assert status == {'unregistered': 'unregistered', 'client': 'error', 'ok': 'ok'}

    eng._seeding_cache = None
    rows = {r['name']: r for r in eng.seeding_rows()}
    assert rows['unregistered']['owed'] is None                    # nothing left to owe
    assert rows['unregistered']['tracker_msg'] == 'Unregistered torrent'
    assert hd._seed_tags(rows['unregistered']) == {'problems', 'unregistered', 'attention'}
    assert 'unregistered' not in hd._seed_tags(rows['client'])     # never "remove all" for a client problem
    assert rows['client']['owed'] == -1                            # still owes: private, no rule

    monkeypatch.setattr(hd, 'engine', eng)
    monkeypatch.setattr(hd, 'store', eng.store)
    assert [r['name'] for r in hd.seeding_list(filter='unregistered')['rows']] == ['unregistered']
    s = hd.seeding_summary()
    assert (s['totals']['unregistered'], s['totals']['tracker_errors']) == (1, 1)


def test_the_pump_is_the_only_reader_of_the_alert_queue():
    """Two readers crash libtorrent (alerts from one pop_alerts() are freed by
    the next): found 2026-12-12 when a benchmark read alerts alongside the
    resume-data saver."""
    src = open(hd.__file__, encoding='utf-8').read()
    code = "\n".join(l for l in src.splitlines() if not l.strip().startswith('#'))
    assert code.count('.pop_alerts()') == 1


class _Err:
    def __init__(self, reason='', net=''):
        self._r, self._n = reason, net
        self.handle = 'H'
    def tracker_url(self):
        return 'https://priv.example/announce'
    def failure_reason(self):
        return self._r
    @property
    def error(self):
        n = self._n
        class _E:
            def message(self):
                return n
        return _E()


class _Reply:
    handle = 'H'
    def tracker_url(self):
        return 'https://priv.example/announce'


class _Warn(_Reply):
    pass


@pytest.fixture
def noting(monkeypatch):
    monkeypatch.setattr(hd.lt, 'tracker_error_alert', _Err)
    monkeypatch.setattr(hd.lt, 'tracker_reply_alert', _Reply)
    monkeypatch.setattr(hd.lt, 'tracker_warning_alert', _Warn)
    eng = hd.TorrentEngine(hd.DaemonStore())
    monkeypatch.setattr(eng, '_name_for_handle', lambda h: 't')
    return eng


def test_a_network_error_on_another_address_does_not_hide_the_trackers_answer(noting, monkeypatch):
    """A tracker usually has an IPv4 and an IPv6 address; with no working IPv6
    that announce always fails while the IPv4 one gets the real answer. Found
    with the demo: the failure overwrote "Unregistered torrent"."""
    eng = noting
    eng._note_tracker_alert(_Err(reason='Unregistered torrent'))
    eng._note_tracker_alert(_Err(net='The format of the specified network name is invalid'))
    assert eng._tracker_status['t']['state'] == 'unregistered'
    eng._note_tracker_alert(_Reply())
    eng._note_tracker_alert(_Err(net='connection refused'))
    assert eng._tracker_status['t']['state'] == 'ok'


def test_a_network_error_counts_once_nothing_better_has_come_for_a_while(noting, monkeypatch):
    eng = noting
    eng._note_tracker_alert(_Reply())
    eng._tracker_status['t']['at'] -= eng._TRACKER_ANSWER_KEEP + 1
    eng._note_tracker_alert(_Err(net='connection refused'))
    assert eng._tracker_status['t'] == {'state': 'error', 'msg': "can't reach the tracker", 'net': True,
                                        'detail': 'connection refused', 'at': eng._tracker_status['t']['at']}


def test_a_network_error_is_said_plainly_and_the_trackers_own_words_are_kept(noting):
    """libtorrent's network errors are OS wording ("An existing connection was
    forcibly closed by the remote host"): shown as "can't reach the tracker",
    the original kept for the tooltip. A tracker's own failure stays word for
    word: that is the useful part."""
    eng = noting
    eng._note_tracker_alert(_Err(net='An existing connection was forcibly closed by the remote host'))
    st = eng._tracker_status['t']
    assert (st['msg'], st['net'], st['detail']) == ("can't reach the tracker", True,
                                                     'An existing connection was forcibly closed by the remote host')
    eng._note_tracker_alert(_Err(reason='Tracker is down for maintenance'))
    st = eng._tracker_status['t']
    assert st['msg'] == 'Tracker is down for maintenance' and not st.get('net')


def test_an_answer_for_a_torrent_not_known_yet_is_kept_not_dropped(noting, monkeypatch):
    """At start, tracker answers come in while torrents are still being
    re-added. They used to be dropped, and the torrent's next announce is half
    an hour away: found with the demo, most torrents showed no status."""
    eng = noting
    known = {}
    monkeypatch.setattr(eng, '_name_for_handle', lambda h: known.get(h))
    eng._note_tracker_alert(_Err(reason='Unregistered torrent'))
    assert 't' not in eng._tracker_status and len(eng._unresolved) == 1
    known['H'] = 't'                                   # the torrent has been added since
    eng._handle_names_at = 0.0
    eng._retry_unresolved()
    assert eng._tracker_status['t']['state'] == 'unregistered' and not eng._unresolved
