"""Finds a Jackett or Prowlarr running on this same computer, with its API key.

Search needs an indexer, and setting one up meant copying an API key out of
Jackett's page and pasting it into Hydra: the fiddliest step left when Hydra
was first set up on a Mac (2026-12-18), after the Plex token (now Sign in with
Plex). Both keep their port and key in a settings file, so when they run on the
same machine as Hydra, which is the usual case on a desktop, Hydra can read
the file, check that the server really answers with that key, and offer one
button. Inside Docker, or when Jackett runs elsewhere, nothing is found and the
boxes work as before.

The key never goes to the page: found() reports what was found and whether it
answers; use() saves URL and key on the server side.
"""
import json
import os
import sys
import xml.etree.ElementTree as ET

import requests

TIMEOUT = 3


def _home(*parts):
    return os.path.join(os.path.expanduser('~'), *parts)


def _candidates():
    """(kind, settings file) to look at on this system, most likely first."""
    if sys.platform == 'win32':
        data = os.environ.get('ProgramData', r'C:\ProgramData')
        local = os.environ.get('LOCALAPPDATA', '')
        return [('jackett', os.path.join(data, 'Jackett', 'ServerConfig.json')),
                ('jackett', os.path.join(local, 'Jackett', 'ServerConfig.json')),
                ('prowlarr', os.path.join(data, 'Prowlarr', 'config.xml'))]
    if sys.platform == 'darwin':
        return [('jackett', _home('Library', 'Application Support', 'Jackett', 'ServerConfig.json')),
                ('jackett', _home('.config', 'Jackett', 'ServerConfig.json')),
                ('prowlarr', _home('.config', 'Prowlarr', 'config.xml'))]
    return [('jackett', _home('.config', 'Jackett', 'ServerConfig.json')),
            ('jackett', '/var/lib/jackett/ServerConfig.json'),
            ('prowlarr', _home('.config', 'Prowlarr', 'config.xml')),
            ('prowlarr', '/var/lib/prowlarr/config.xml')]


def _base(path_override):
    base = (path_override or '').strip().strip('/')
    return '/' + base if base else ''


def read_jackett(path):
    with open(path, encoding='utf-8-sig') as f:
        cfg = json.load(f)
    key = (cfg.get('APIKey') or '').strip()
    port = int(cfg.get('Port') or 9117)
    return f'http://127.0.0.1:{port}{_base(cfg.get("BasePathOverride"))}', key


def read_prowlarr(path):
    root = ET.parse(path).getroot()
    get = lambda tag: (root.findtext(tag) or '').strip()
    key = get('ApiKey')
    port = int(get('Port') or 9696)
    return f'http://127.0.0.1:{port}{_base(get("UrlBase"))}', key


def answers(kind, url, key) -> bool:
    """Does the server at url accept this key? (A file left behind by an
    uninstalled or stopped Jackett says nothing about that.)"""
    try:
        if kind == 'prowlarr':
            r = requests.get(f'{url}/api/v1/system/status', headers={'X-Api-Key': key}, timeout=TIMEOUT)
            return r.status_code == 200 and 'prowlarr' in str(r.json().get('appName', '')).lower()
        r = requests.get(f'{url}/api/v2.0/indexers/all/results/torznab/api',
                         params={'apikey': key, 't': 'caps'}, timeout=TIMEOUT)
        return r.status_code == 200 and '<caps' in r.text
    except (requests.RequestException, ValueError):
        return False


def _scan():
    seen = set()
    for kind, path in _candidates():
        if not os.path.isfile(path):
            continue
        try:
            url, key = (read_prowlarr if kind == 'prowlarr' else read_jackett)(path)
        except (OSError, ValueError, ET.ParseError):
            continue                      # unreadable (another user's) or damaged
        if not key or (kind, url) in seen:
            continue
        seen.add((kind, url))
        yield kind, url, key


def found():
    """What runs here, for the page: [{kind, url, running}], keys left out."""
    return [{'kind': kind, 'url': url, 'running': answers(kind, url, key)}
            for kind, url, key in _scan()]


def use(kind):
    """URL and key of the first `kind` found here that answers, or None."""
    for k, url, key in _scan():
        if k == kind and answers(k, url, key):
            return url, key
    return None
