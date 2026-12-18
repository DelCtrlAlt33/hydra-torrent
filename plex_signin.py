"""Sign in with Plex, so nobody has to dig a token out of Plex's XML.

Plex's own way for apps (the one Overseerr and Tautulli use): ask plex.tv for a
PIN, send the person to app.plex.tv to approve it, and poll until plex.tv hands
over their token. With that token plex.tv lists their servers, each with its
own access token and the addresses it can be reached on. Hydra tries those
addresses itself and keeps the first that answers, so the person never types
an address either.

Nothing here is saved until a server is chosen: the account token stays in
memory for the few minutes a sign-in takes, and only the chosen server's own
token goes into the config (as plex_token, like a pasted one)."""
import threading
import time
import uuid
from urllib.parse import urlencode

import requests

PLEX_TV = 'https://plex.tv'
AUTH_PAGE = 'https://app.plex.tv/auth#?'
PIN_LIFETIME = 15 * 60          # plex.tv lets a PIN wait this long

_pins = {}                       # pin id -> {'code', 'started', 'token', 'servers'}
_lock = threading.Lock()


def client_id(cfg: dict, save) -> str:
    """Plex knows each app install by an id of its own choosing. One per
    Hydra, kept, so a second sign-in shows up as the same device on plex.tv."""
    cid = cfg.get('plex_client_id')
    if not cid:
        cid = str(uuid.uuid4())
        save({'plex_client_id': cid})
    return cid


def _headers(cid: str, version: str, token: str = None) -> dict:
    h = {'Accept': 'application/json', 'X-Plex-Product': 'Hydra Torrent',
         'X-Plex-Version': version, 'X-Plex-Client-Identifier': cid}
    if token:
        h['X-Plex-Token'] = token
    return h


def start(cid: str, version: str) -> dict:
    """A new PIN and the page where the person approves it."""
    r = requests.post(f'{PLEX_TV}/api/v2/pins', params={'strong': 'true'},
                      headers=_headers(cid, version), timeout=10)
    r.raise_for_status()
    pin = r.json()
    with _lock:
        _forget_old()
        _pins[str(pin['id'])] = {'code': pin['code'], 'started': time.time(), 'token': None, 'servers': None}
    url = AUTH_PAGE + urlencode({'clientID': cid, 'code': pin['code'],
                                 'context[device][product]': 'Hydra Torrent'})
    return {'id': str(pin['id']), 'auth_url': url}


def _forget_old():
    for pid in [p for p, v in _pins.items() if time.time() - v['started'] > PIN_LIFETIME]:
        del _pins[pid]


def check(pin_id: str, cid: str, version: str, local_identity=None) -> dict:
    """'waiting' until approved, then the person's servers. 'expired' if the
    PIN is unknown or too old."""
    with _lock:
        _forget_old()
        pin = _pins.get(pin_id)
    if not pin:
        return {'status': 'expired'}
    if not pin['token']:
        r = requests.get(f'{PLEX_TV}/api/v2/pins/{pin_id}', headers=_headers(cid, version), timeout=10)
        if r.status_code == 404:
            return {'status': 'expired'}
        r.raise_for_status()
        token = r.json().get('authToken')
        if not token:
            return {'status': 'waiting'}
        pin['token'] = token
    if pin['servers'] is None:
        pin['servers'] = servers(pin['token'], cid, version, local_identity)
    return {'status': 'done', 'servers': [{k: s[k] for k in ('id', 'name', 'owned', 'here')}
                                          for s in pin['servers']]}


def servers(token: str, cid: str, version: str, local_identity=None) -> list:
    """The account's Plex servers, this computer's own first, then the ones it
    owns. `local_identity` is the machine id of a Plex on this computer, if any."""
    r = requests.get(f'{PLEX_TV}/api/v2/resources',
                     params={'includeHttps': '1', 'includeRelay': '1'},
                     headers=_headers(cid, version, token), timeout=15)
    r.raise_for_status()
    found = []
    for d in r.json():
        if 'server' not in (d.get('provides') or ''):
            continue
        found.append({'id': d.get('clientIdentifier', ''), 'name': d.get('name') or 'Plex',
                      'owned': bool(d.get('owned')),
                      'here': bool(local_identity) and d.get('clientIdentifier') == local_identity,
                      'token': d.get('accessToken') or token,
                      'connections': d.get('connections') or []})
    found.sort(key=lambda s: (not s['here'], not s['owned'], s['name'].lower()))
    return found


def addresses(server: dict) -> list:
    """Where to try a server, best first: this computer, then the home
    network by plain address (needs no DNS, which some routers block for
    *.plex.direct), then its plex.direct address, then over the internet,
    and Plex's relay last (slow, but it works from anywhere)."""
    out = []
    if server.get('here'):
        out.append('http://localhost:32400')
    conns = server.get('connections') or []
    for c in conns:
        if c.get('local') and not c.get('relay') and c.get('address') and c.get('port'):
            out.append(f"http://{c['address']}:{c['port']}")
    for want_local in (True, False):
        for c in conns:
            if bool(c.get('local')) == want_local and not c.get('relay') and c.get('uri'):
                out.append(c['uri'])
    out += [c['uri'] for c in conns if c.get('relay') and c.get('uri')]
    seen = set()
    return [a for a in out if not (a in seen or seen.add(a))]


def choose(pin_id: str, server_id: str, check_plex) -> dict:
    """The first address of the chosen server that answers with its token.
    Returns {'url', 'token', 'name'}, or raises LookupError / ConnectionError."""
    with _lock:
        pin = _pins.get(pin_id)
    if not pin or not pin['servers']:
        raise LookupError('That sign-in has expired. Click Sign in with Plex again.')
    server = next((s for s in pin['servers'] if s['id'] == server_id), None)
    if not server:
        raise LookupError('That server is not on this Plex account.')
    for url in addresses(server):
        if check_plex(url, server['token'], timeout=4.0)['reachable']:
            with _lock:
                _pins.pop(pin_id, None)
            return {'url': url, 'token': server['token'], 'name': server['name']}
    raise ConnectionError(f"Hydra can't reach {server['name']} from here. Is it switched on?")
