"""Sign in with Plex (plex_signin.py): which server comes first, which
addresses are tried in which order, and that only an answering address is kept."""
import time
from unittest import mock

import pytest

import plex_signin


@pytest.fixture(autouse=True)
def no_pins():
    plex_signin._pins.clear()
    yield
    plex_signin._pins.clear()


def _resp(status=200, data=None):
    r = mock.Mock(status_code=status)
    r.json.return_value = data
    r.raise_for_status = mock.Mock()
    return r


SERVERS = [
    {'name': 'Friend', 'provides': 'server', 'clientIdentifier': 'f', 'owned': False, 'accessToken': 'tf',
     'connections': [{'uri': 'https://9-9-9-9.x.plex.direct:32400', 'local': False, 'relay': False}]},
    {'name': 'Phone', 'provides': 'client,player', 'clientIdentifier': 'p'},
    {'name': 'Home', 'provides': 'server', 'clientIdentifier': 'h', 'owned': True, 'accessToken': 'th',
     'connections': [
         {'uri': 'https://1-2-3-4.x.plex.direct:8443', 'local': False, 'relay': True},
         {'uri': 'https://144-1-1-1.x.plex.direct:32400', 'local': False, 'relay': False},
         {'uri': 'https://192-168-1-5.x.plex.direct:32400', 'local': True, 'relay': False,
          'address': '192.168.1.5', 'port': 32400}]},
    {'name': 'Mac', 'provides': 'server', 'clientIdentifier': 'm', 'owned': True, 'accessToken': 'tm',
     'connections': [{'uri': 'https://192-168-1-9.x.plex.direct:32400', 'local': True, 'relay': False,
                      'address': '192.168.1.9', 'port': 32400}]},
]


def test_client_id_is_made_once_and_kept():
    saved = {}
    cid = plex_signin.client_id({}, saved.update)
    assert saved == {'plex_client_id': cid}
    assert plex_signin.client_id({'plex_client_id': cid}, pytest.fail) == cid


def test_this_computers_server_first_then_own_then_shared():
    with mock.patch.object(plex_signin.requests, 'get', return_value=_resp(data=SERVERS)):
        got = plex_signin.servers('tok', 'cid', '1.0', local_identity='m')
    assert [s['name'] for s in got] == ['Mac', 'Home', 'Friend']      # players are not servers
    assert got[0]['here'] and not got[1]['here']
    assert got[1]['token'] == 'th'


def test_addresses_try_home_network_before_internet_and_relay_last():
    with mock.patch.object(plex_signin.requests, 'get', return_value=_resp(data=SERVERS)):
        home = next(s for s in plex_signin.servers('t', 'c', '1', None) if s['name'] == 'Home')
    assert plex_signin.addresses(home) == [
        'http://192.168.1.5:32400',
        'https://192-168-1-5.x.plex.direct:32400',
        'https://144-1-1-1.x.plex.direct:32400',
        'https://1-2-3-4.x.plex.direct:8443',
    ]


def test_a_plex_on_this_computer_is_tried_at_localhost_first():
    assert plex_signin.addresses({'here': True, 'connections': []}) == ['http://localhost:32400']


def test_waiting_until_approved_then_servers():
    plex_signin._pins['7'] = {'code': 'c', 'started': time.time(), 'token': None, 'servers': None}
    with mock.patch.object(plex_signin.requests, 'get', return_value=_resp(data={'authToken': None})):
        assert plex_signin.check('7', 'cid', '1') == {'status': 'waiting'}
    answers = [_resp(data={'authToken': 'usertok'}), _resp(data=SERVERS)]
    with mock.patch.object(plex_signin.requests, 'get', side_effect=answers):
        d = plex_signin.check('7', 'cid', '1')
    assert d['status'] == 'done'
    assert [s['name'] for s in d['servers']] == ['Home', 'Mac', 'Friend']
    assert all('token' not in s for s in d['servers'])                  # tokens never go to the page


def test_unknown_or_old_pins_have_expired():
    assert plex_signin.check('nope', 'c', '1') == {'status': 'expired'}
    plex_signin._pins['8'] = {'code': 'c', 'started': time.time() - plex_signin.PIN_LIFETIME - 1,
                              'token': None, 'servers': None}
    assert plex_signin.check('8', 'c', '1') == {'status': 'expired'}


def test_choose_keeps_the_first_address_that_answers():
    with mock.patch.object(plex_signin.requests, 'get', return_value=_resp(data=SERVERS)):
        servers = plex_signin.servers('t', 'c', '1', None)
    plex_signin._pins['9'] = {'code': 'c', 'started': time.time(), 'token': 't', 'servers': servers}
    tried = []

    def check_plex(url, token, timeout):
        tried.append(url)
        return {'reachable': url.startswith('https://192-168-1-5')}
    got = plex_signin.choose('9', 'h', check_plex)
    assert got == {'url': 'https://192-168-1-5.x.plex.direct:32400', 'token': 'th', 'name': 'Home'}
    assert tried == ['http://192.168.1.5:32400', 'https://192-168-1-5.x.plex.direct:32400']
    assert '9' not in plex_signin._pins                                  # used up


def test_choose_says_so_when_nothing_answers():
    with mock.patch.object(plex_signin.requests, 'get', return_value=_resp(data=SERVERS)):
        servers = plex_signin.servers('t', 'c', '1', None)
    plex_signin._pins['10'] = {'code': 'c', 'started': time.time(), 'token': 't', 'servers': servers}
    with pytest.raises(ConnectionError, match="can't reach Mac"):
        plex_signin.choose('10', 'm', lambda *a, **k: {'reachable': False})
    with pytest.raises(LookupError):
        plex_signin.choose('10', 'not-mine', lambda *a, **k: {'reachable': True})
