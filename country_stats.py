"""Lifetime per-country peer stats, for the passport map.

Only aggregates per country are kept: when the first peer from it was seen,
how many peer connections, bytes each way, the best speeds, and which client
programs people there use. No IP address or port is ever written to disk.
The in-memory table that turns libtorrent's running byte counters into
deltas is keyed by (transfer, ip, port), and entries are dropped once a peer
has not been seen for FORGET_AFTER seconds.
"""
import json
import logging
import os
import re
import threading
import time

from atomic_file import write_json

logger = logging.getLogger(__name__)

# "qBittorrent 4.6.2", "Transmission/4.0.5", "uTorrent 3.6" -> the family.
_VERSION_TAIL = re.compile(r'[\s/_-]*v?\d.*$')
_MAX_CLIENTS = 12  # per country; the rest are counted as "Other"


def client_family(label) -> str:
    label = (label or '').strip()
    if not label or label == 'Unknown':
        return 'Unknown'
    family = _VERSION_TAIL.sub('', label).strip()
    return family[:32] or 'Unknown'


class CountryStats:
    SAVE_INTERVAL = 60      # seconds between writes while something changed
    FORGET_AFTER = 600      # seconds; a peer back after this counts as a new connection

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._live = {}     # (transfer, ip, port) -> {'down', 'up', 'seen'}
        self._data = {'since': time.time(), 'countries': {}}
        self._dirty = False
        self._last_save = 0.0
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except Exception as e:
            logger.warning(f"Country stats unreadable, starting fresh: {e}")
            return
        if isinstance(data, dict) and isinstance(data.get('countries'), dict):
            self._data = {'since': data.get('since') or time.time(), 'countries': data['countries']}

    def record(self, peers, now=None) -> list:
        """Fold one sample of peers into the totals. Each peer is a dict with
        transfer, ip, port, country, country_code, client, connecting,
        total_downloaded, total_uploaded, down_speed, up_speed (the shape
        TorrentEngine.get_peer_info returns, plus 'transfer'). Returns
        [(code, name)] for countries seen for the first time ever."""
        now = time.time() if now is None else now
        new = []
        with self._lock:
            countries = self._data['countries']
            for p in peers:
                code = (p.get('country_code') or '').upper()
                if p.get('connecting') or len(code) != 2:
                    continue
                c = countries.get(code)
                if c is None:
                    c = countries[code] = {
                        'name': p.get('country') or code, 'first_seen': now, 'last_seen': now,
                        'peers': 0, 'down': 0, 'up': 0, 'best_down': 0, 'best_up': 0, 'clients': {},
                    }
                    new.append((code, c['name']))
                key = (p.get('transfer', ''), p.get('ip', ''), p.get('port', 0))
                tot_down = int(p.get('total_downloaded') or 0)
                tot_up = int(p.get('total_uploaded') or 0)
                prev = self._live.get(key)
                if prev is None:
                    c['peers'] += 1
                    fam = client_family(p.get('client'))
                    clients = c['clients']
                    if fam not in clients and len(clients) >= _MAX_CLIENTS:
                        fam = 'Other'
                    clients[fam] = clients.get(fam, 0) + 1
                    prev = {'down': 0, 'up': 0}
                # A counter that went backwards means libtorrent reconnected
                # the peer and started from zero: count it all.
                d_down = tot_down - prev['down'] if tot_down >= prev['down'] else tot_down
                d_up = tot_up - prev['up'] if tot_up >= prev['up'] else tot_up
                c['down'] += d_down
                c['up'] += d_up
                c['best_down'] = max(c['best_down'], int(p.get('down_speed') or 0))
                c['best_up'] = max(c['best_up'], int(p.get('up_speed') or 0))
                c['last_seen'] = now
                self._live[key] = {'down': tot_down, 'up': tot_up, 'seen': now}
                self._dirty = True
            stale = [k for k, v in self._live.items() if now - v['seen'] > self.FORGET_AFTER]
            for k in stale:
                del self._live[k]
        return new

    def maybe_save(self, now=None, force: bool = False) -> None:
        now = time.time() if now is None else now
        with self._lock:
            if not self._dirty or (not force and now - self._last_save < self.SAVE_INTERVAL):
                return
            data = json.loads(json.dumps(self._data))
            self._dirty = False
            self._last_save = now
        try:
            write_json(self.path, data)
        except Exception as e:
            logger.warning(f"Could not save country stats: {e}")
            with self._lock:
                self._dirty = True

    def snapshot(self) -> dict:
        with self._lock:
            data = json.loads(json.dumps(self._data))
        data['total'] = len(data['countries'])
        return data
