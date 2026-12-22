#!/usr/bin/env python3
"""
Hydra Torrent Daemon - headless libtorrent engine + FastAPI REST + WebSocket.

Runs independently of peer.pyw (no tkinter required).

Usage:
    python hydra_daemon.py

Bind address / port:
    Set "daemon_host" and "daemon_port" in hydra_config.json.
    Default: 127.0.0.1:8765
    For LAN access: set "daemon_host": "0.0.0.0"

Auth:
    Every request requires the header  X-API-Key: <key>
    The key is auto-generated on first run and stored in hydra_config.json
    under the "daemon_api_key" field.

WebSocket (/ws):
    After connecting, send {"auth": "<key>"} within 5 seconds.
    The server then streams transfer snapshots at ≤10 updates/sec.
"""

import io
import os
import re
import sys
import json
import time
import base64
import urllib.parse
import platform
import shutil
import secrets
import threading
import queue
import hashlib
import warnings
import asyncio
import zipfile

from ssrf_guard import ensure_safe_fetch_url as _ensure_safe_fetch_url, trusted_host_from_url as _trusted_host_from_url
import atomic_file
from country_stats import CountryStats
import ui_auth
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import List, Optional, Set

import libtorrent as lt
import maxminddb
import uvicorn
from fastapi import (
    BackgroundTasks, Depends, FastAPI, File, HTTPException, Request, Security,
    UploadFile, WebSocket, WebSocketDisconnect,
)
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse, FileResponse, RedirectResponse
from fastapi.security.api_key import APIKeyHeader
from starlette.status import HTTP_403_FORBIDDEN

from config import (
    BASE_DIR,
    CONFIG_FILE,
    DOWNLOAD_DIR_INCOMPLETE,
    FULLCHAIN_PATH,
    REPO_SLUG,
    LOG_PATH,
    MEDIA_DIR_MOVIES,
    MEDIA_DIR_TV,
    PEER_PORT,
    PRIVKEY_PATH,
    port_from_env,
    VERSION,
    load_config,
    restrict_to_owner,
    save_config,
    save_config_values,
    logger,
)
from vpn_guard import VPNGuard, VPNRequiredError, link_session as _link_session, get_public_ip as _fetch_public_ip
from media_organizer import (
    auto_move_completed_download,
    is_video_file,
    is_subtitle_file,
    move_subtitle_alongside_video,
    notify_libraries,
)
from search import search_indexer, search_index_server, JackettHTTPError, known_indexer_kind
import requests as _requests_lib
from health import check_indexer, check_plex, check_jellyfin, jellyfin_headers
from updater import check_for_update
from rss_poller import RssPoller
from daemon_models import (
    IndexerChoice,
    PlexChoice,
    AddMagnetRequest,
    AddTorrentUrlRequest,
    AddRssRuleRequest,
    CommitPreviewRequest,
    ConfigResponse,
    ConfigUpdate,
    SeedingBulkRequest,
    TransfersBulkRequest,
    QbitImportRequest,
    DaemonStatus,
    HealthStatus,
    IntegrationHealth,
    PatchRssRuleRequest,
    PeerInfo,
    PreviewTorrentRequest,
    UpdateStatus,
    RssRule,
    SearchRequest,
    SearchResult,
    SetFilePrioritiesRequest,
    TorrentFile,
    TransferState,
    VPNStatus,
)


# lt.peer_info.connection_type values -> display label
_PEER_CONN_TYPE_LABELS = {
    lt.peer_info.standard_bittorrent: 'BT',
    lt.peer_info.web_seed: 'Web Seed',
    lt.peer_info.http_seed: 'HTTP Seed',
}


def _peer_client_label(p) -> tuple:
    """(label, connecting) for one libtorrent peer_info.

    libtorrent leaves `client` empty for two very different reasons, and
    Hydra used to call both "Unknown":
      * the handshake has not finished yet. The peer id is still all zeros and
        nothing has been exchanged, so nothing is known about the peer. These
        are not really connections yet (connecting=True).
      * the handshake is done but the peer sent no version string. Its peer id
        usually still carries a client fingerprint (e.g. -qB5240-), which
        libtorrent can decode; anything it can't decode stays "Unknown".
    """
    raw = p.client
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8', errors='replace')
    if raw:
        return raw, False
    pid = getattr(p, 'pid', None)
    try:
        pid_bytes = pid.to_bytes()
    except Exception:
        pid_bytes = None
    if pid_bytes is not None and not any(pid_bytes):
        return 'Unknown', True
    try:
        name = lt.identify_client(pid)
    except Exception:
        name = None
    if name and not name.startswith('Unknown'):
        return name, False
    return 'Unknown', False


def _resource_path(name: str) -> str:
    """Resolve a bundled resource (works in both script and PyInstaller onefile)."""
    try:
        base = sys._MEIPASS  # type: ignore[attr-defined]
    except AttributeError:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, name)


# ---------------------------------------------------------------------------
# Tracker list (mirrors peer.pyw)
# ---------------------------------------------------------------------------

_TRACKERS: List[str] = [
    "https://tracker.gbitt.info:443/announce",
    "https://tracker.tamersunion.org:443/announce",
    "http://tracker.opentrackr.org:1337/announce",
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.tracker.cl:1337/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://bt1.archive.org:6969/announce",
]



def _extra_trackers_for(ti) -> List[str]:
    """The public trackers above, or none for a private torrent.

    A private torrent (the 'private' flag in its info dict, set by private
    trackers) must only ever be announced to its own tracker: announcing it
    to public trackers leaks what the private tracker has and gets the
    user's account banned. libtorrent does not stop add_tracker() or
    add_torrent_params.trackers from adding public trackers to a private
    torrent (checked against 2.0.11), so every caller has to ask first."""
    try:
        if ti is not None and ti.priv():
            return []
    except Exception:
        pass
    return list(_TRACKERS)


# Per-torrent switches that keep a torrent off DHT, local peer discovery and
# peer exchange. libtorrent does all three by itself for a torrent it knows is
# private, but a magnet has no private flag until its metadata arrives.
_PRIVATE_GUARD = (lt.torrent_flags.disable_dht | lt.torrent_flags.disable_lsd
                  | lt.torrent_flags.disable_pex)
_PASSKEY_PARAMS = frozenset({'passkey', 'authkey', 'torrent_pass', 'pid', 'uid',
                             'apikey', 'auth', 'key', 'token'})
_PASSKEY_TOKEN = re.compile(r'[A-Za-z0-9]{16,}')


def _magnet_may_be_private(trackers) -> bool:
    """True if any of a magnet's own trackers looks like a private tracker.

    A private tracker's announce URL carries the user's passkey: UNIT3D
    https://site/announce/<key>, Gazelle https://site/<key>/announce, or a
    ?passkey= / ?torrent_pass= style parameter. Public tracker URLs carry
    nothing like it. A magnet with no trackers at all relies on DHT, which a
    private tracker never does, so it is treated as public."""
    for url in trackers or ():
        try:
            u = urllib.parse.urlparse(url)
            query = urllib.parse.parse_qs(u.query)
        except Exception:
            continue
        if any(k.lower() in _PASSKEY_PARAMS for k in query):
            return True
        if any(_PASSKEY_TOKEN.fullmatch(seg) for seg in u.path.split('/')):
            return True
        if any(_PASSKEY_TOKEN.fullmatch(v) for vals in query.values() for v in vals):
            return True
    return False


def _magnet_params(magnet_uri: str):
    """add_torrent_params for a magnet link.

    Hydra's public trackers are added up front, so the slow part (finding a
    peer that has the metadata) can use them. Not for a magnet that looks
    private (_magnet_may_be_private): until its metadata shows otherwise it
    gets no extra trackers and stays off DHT, local discovery and peer
    exchange, because announcing a private torrent anywhere but its own
    tracker leaks it and can get the account banned. _settle_extra_trackers
    lifts that once the metadata says it is public."""
    params = lt.parse_magnet_uri(magnet_uri)
    if _magnet_may_be_private(params.trackers):
        params.flags |= _PRIVATE_GUARD
    else:
        params.trackers = list(dict.fromkeys(list(params.trackers) + _TRACKERS))
    return params


def _settle_extra_trackers(handle, ti) -> None:
    """Called once a magnet's metadata is known. A magnet can't be told
    apart from a private torrent before that (see _magnet_params), so the
    public list may have been added up front to find peers faster; drop it
    again if the torrent turns out to be private. If it is public, make sure
    the list is there and lift the private guard a private-looking magnet was
    added with."""
    if _extra_trackers_for(ti):
        handle.unset_flags(_PRIVATE_GUARD)
        for tracker in _TRACKERS:
            handle.add_tracker({'url': tracker})
        return
    extra = set(_TRACKERS)
    handle.replace_trackers([t for t in handle.trackers() if t['url'] not in extra])
    logger.info("Private torrent: announcing to its own tracker only")


# ---------------------------------------------------------------------------
# Per-tracker minimum seeding time
#
# Private trackers count a torrent removed before it has seeded long enough
# as a hit-and-run, and enough of those get the account warned or banned. The
# global seed ratio used to remove a torrent the moment its ratio was reached,
# which on a popular torrent can be within the hour. A tracker rule ("seed at
# least 72 h") now has to be met first, and a private torrent from a tracker
# without a rule is never removed automatically.
# ---------------------------------------------------------------------------

_PUBLIC_TRACKER_HOSTS = frozenset(
    (urllib.parse.urlparse(u).hostname or '').lower() for u in _TRACKERS)
_MAX_RULE_HOURS = 24 * 365


def _tracker_host(url_or_host: str) -> str:
    """'https://www.Tracker.example:443/announce/KEY' -> 'tracker.example'.
    Takes a bare host name too (what a user types into Settings)."""
    text = (url_or_host or '').strip()
    if '://' not in text:
        text = 'http://' + text
    try:
        host = (urllib.parse.urlparse(text).hostname or '').lower().rstrip('.')
    except Exception:
        return ''
    return host[4:] if host.startswith('www.') else host


def _normalize_tracker_rules(rules) -> dict:
    """{host: minimum seeding hours}, hosts cleaned up, bad entries dropped."""
    out = {}
    for key, hours in (rules or {}).items():
        host = _tracker_host(str(key))
        try:
            hours = float(hours)
        except (TypeError, ValueError):
            continue
        if host and 0 <= hours <= _MAX_RULE_HOURS:
            out[host] = hours
    return out


def _rule_hours_for(host: str, rules: dict) -> Optional[float]:
    """The rule for a tracker host. 'tracker.example' also covers announce
    hosts under it, like 'announce.tracker.example'."""
    if not host:
        return None
    for rule_host, hours in rules.items():
        if host == rule_host or host.endswith('.' + rule_host):
            return hours
    return None


def _torrent_tracker(handle) -> tuple:
    """(private, tracker host) for a torrent. Private if its info dict says
    so, or, failing that, if a tracker URL carries a passkey. The host is its
    first tracker that is not one of Hydra's public ones."""
    urls = []
    try:
        urls = [t['url'] for t in handle.trackers()]
    except Exception:
        pass
    private = False
    try:
        ti = handle.torrent_file()
        private = bool(ti is not None and ti.priv())
    except Exception:
        pass
    private = private or _magnet_may_be_private(urls)
    for url in urls:
        host = _tracker_host(url)
        if host and host not in _PUBLIC_TRACKER_HOSTS:
            return private, host
    return private, ''


# What a tracker answers when it has deleted a torrent ("failure reason" in
# its announce reply). The same idea as qbit_manage's list. Only a tracker's
# own failure text is matched, never a network error.
_UNREGISTERED_WORDS = (
    'unregistered', 'not registered', 'torrent not found', 'torrent is not found', 'not exist',
    'unknown torrent', 'infohash not found', 'info hash not found', 'info_hash not found',
    'torrent has been deleted', 'torrent deleted', 'torrent was deleted', 'trumped', 'nuked',
    'retitled', 'dupe', 'complete season uploaded', 'season pack', 'packs are available',
    'specifically banned', 'torrent is not authorized', 'torrent not authorized', 'upgraded',
    "i'm sorry dave", 'problem with description', 'problem with file', 'problem with pack',
    'torrent existed',
)
# ...unless it is about the user's client or account ("unregistered client",
# "passkey not registered"): that is a tracker problem, not a deleted torrent,
# and must never feed "remove all unregistered".
_NOT_ABOUT_THE_TORRENT = ('client', 'passkey', 'user', 'account', 'whitelist', 'banned ip', 'your ip')


# A network error talking to a tracker (no answer, connection refused, name
# not found...), as opposed to the tracker's own failure message.
_CANT_REACH = "can't reach the tracker"


def _seeding_mode() -> dict:
    """The Seeding tab's state: on (finished torrents move there after a day),
    why it came on by itself ('import', 'private', 'rules', 'size', or '' if
    the user chose), and the user's own choice (None = never chosen)."""
    cfg = load_config()
    choice = cfg.get('seeding_tab')
    forced = choice is not True and DaemonStore.split
    return {'on': DaemonStore.split, 'choice': choice,
            'reason': 'size' if forced else (cfg.get('seeding_tab_reason') or '') if choice else ''}


def _apply_seeding_mode(cfg: Optional[dict] = None) -> None:
    """Set DaemonStore.split from the setting, or from the library's size:
    past SPLIT_LIMIT finished torrents they go to the Seeding tab whatever the
    setting, or Transfers would freeze."""
    cfg = cfg if cfg is not None else load_config()
    on = cfg.get('seeding_tab') is True
    if not on:
        try:
            on = store.finished_count() > DaemonStore.SPLIT_LIMIT
        except NameError:                    # store not created yet (tests building their own)
            pass
    if on != DaemonStore.split:
        DaemonStore.split = on
        logger.info(f"Seeding tab {'on' if on else 'off'}"
                    + (" (over %d finished torrents)" % DaemonStore.SPLIT_LIMIT if on and cfg.get('seeding_tab') is not True else ''))
        try:
            store._changed.set()             # Transfers gains or loses the finished torrents
            engine._seeding_cache = None
        except NameError:
            pass


def _auto_enable_seeding_tab(reason: str) -> bool:
    """Turn the Seeding tab on because what the user is doing needs it
    (importing a library, private-tracker torrents, a seeding rule), unless
    they have chosen either way: a choice is never overridden. The page says
    so once, with a way back."""
    cfg = load_config()
    if cfg.get('seeding_tab') is not None:
        return False
    cfg = save_config_values({'seeding_tab': True, 'seeding_tab_reason': reason})
    logger.info(f"Seeding tab turned on ({reason})")
    _apply_seeding_mode(cfg)
    return True


_B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def peer_fingerprint(version: str) -> str:
    """Hydra's peer_id prefix in the standard Azureus style that libtorrent
    and Transmission read: -HY, then major, minor and patch as one character
    each (0-9, then A-Z and a-z for 10-61), then 0. 1.5.1 -> -HY1510-,
    1.5.10 -> -HY15A0-. (Joining the digits, as before 1.5.1, made 1.4.46
    read as 1.4.4.6 and would have given 1.5.1 and 1.5.10 the same id.)"""
    parts = [int(p) if p.isdigit() else 0 for p in (version.split('.') + ['0', '0', '0'])[:3]]
    return '-HY' + ''.join(_B62[min(max(p, 0), 61)] for p in parts) + '0-'


def _classify_tracker_failure(reason: str) -> str:
    """'unregistered' if a tracker's failure message says the torrent is gone,
    otherwise 'error'."""
    text = (reason or '').lower()
    if not text or any(w in text for w in _NOT_ABOUT_THE_TORRENT):
        return 'error'
    return 'unregistered' if any(w in text for w in _UNREGISTERED_WORDS) else 'error'


def _seed_time_owed(private: bool, host: str, seeded_seconds: float, rules: dict) -> Optional[float]:
    """Seconds this torrent still has to seed before it may be removed
    automatically, or None if it may go now. A private torrent whose tracker
    has no rule owes an unknown amount: infinity, so it is never removed by
    the seed ratio. A public torrent with no rule owes nothing."""
    hours = _rule_hours_for(host, rules)
    if hours is None:
        return float('inf') if private else None
    remaining = hours * 3600 - seeded_seconds
    return remaining if remaining > 0 else None


# Fields kept internally but never sent over the API
_INTERNAL_FIELDS = frozenset({'handle', 'prev_bytes', 'prev_time', 'hidden'})

# Path to persisted transfer state (mirrors transfer_manager.py)
_TRANSFERS_PATH = os.path.join(BASE_DIR, 'transfers.json')

# Fast-resume state (libtorrent's per-torrent piece-verification data),
# saved on graceful shutdown so a restart doesn't re-hash every in-progress
# torrent from scratch. Separate from transfers.json (which is UI/API state
# and gets broadcast over the WebSocket) - this is engine-internal only.
_RESUME_DATA_PATH = os.path.join(BASE_DIR, 'resume_data.json')

# Lifetime per-country totals for the passport map (no IPs; see country_stats.py).
_COUNTRY_STATS_PATH = os.path.join(BASE_DIR, 'country_stats.json')



# ---------------------------------------------------------------------------
# API key auth
# ---------------------------------------------------------------------------

def _peer_port() -> int:
    """The BitTorrent listening port: peer_port from the config if set (a VPN
    that forwards a port to you, such as PIA, assigns its own), else the
    default PEER_PORT. Read on every (re)bind, so a change applies at the
    next bind and apply_peer_port() can apply it at once. HYDRA_PEER_PORT,
    when the container sets it, wins over both."""
    fixed = port_from_env('HYDRA_PEER_PORT')
    if fixed:
        return fixed
    try:
        port = int(load_config().get('peer_port') or 0)
    except (TypeError, ValueError):
        port = 0
    return port if 1024 <= port <= 65535 else PEER_PORT


def _get_or_create_api_key() -> str:
    """Read daemon_api_key from config; generate and save one if absent."""
    cfg = load_config()
    key = cfg.get('daemon_api_key')
    if not key:
        key = secrets.token_urlsafe(32)
        save_config('daemon_api_key', key)
        logger.info("New daemon API key generated and saved to hydra_config.json")
    return key


API_KEY: str = _get_or_create_api_key()
# Installs from before this was enforced have a world-readable config file.
restrict_to_owner(CONFIG_FILE)
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=True)


def _require_api_key(key: str = Security(_api_key_header)) -> str:
    if key != API_KEY:
        raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail="Invalid API key")
    return key


# ---------------------------------------------------------------------------
# Desktop window show hook
# ---------------------------------------------------------------------------
# hydra_app.py registers _open_callback here once its pywebview window
# exists. Nothing to do in server/headless mode - stays None, and
# /window/show below just no-ops. See the single-instance handling near
# the top of hydra_app.py for why this exists: once the window's been
# hidden to tray, only the process that owns it can actually make it
# reappear (DWM cloaking can't be undone cross-process), so a second,
# short-lived launch needs to ask this already-running process to do it
# from the inside instead of poking the window handle from outside.
_show_window_callback: Optional[callable] = None


def set_show_window_callback(cb) -> None:
    global _show_window_callback
    _show_window_callback = cb


# Set by the desktop app only: what the tray's Exit does.
_quit_callback: Optional[callable] = None


def set_quit_callback(cb) -> None:
    global _quit_callback
    _quit_callback = cb


# ---------------------------------------------------------------------------
# DaemonStore
# ---------------------------------------------------------------------------

class DaemonStore:
    """
    Thread-safe transfer state dictionary.

    Replaces TransferManager for the daemon context - no tkinter dependencies.
    Internal engine fields (handle, prev_bytes, prev_time) are stripped before
    API snapshots are built.
    """

    # transfers.json is rewritten at most this often for routine progress
    # updates (every monitor thread updates every 2s, so saving on each one
    # meant constant disk writes and a log line per save). Structural changes
    # and changes to persisted state (status, pause flags, move results) are
    # still saved immediately.
    #
    # Saves never run on the thread that made the change: one background save
    # at a time, and changes made during a save go into the next one. With
    # 30,000 torrents a save took 0.8s and was done inline by whoever called
    # update(), so a restart rewrote the whole 23 MB file once per torrent
    # re-added (about 7 hours for all of them). Both gaps also grow with how
    # long a save takes, so a big list never spends most of its time saving.
    _SAVE_INTERVAL = 2.0
    # Changes that are saved "immediately" are still at most this far apart.
    _SAVE_MIN_GAP = 0.5
    _SAVE_NOW_KEYS = frozenset({
        'status', 'paused', 'intended_pause', 'vpn_paused', 'hidden',
        'moved_to_plex', 'plex_path', 'moved_files', 'moved_map', 'error', 'size',
        'save_path', 'skipped_files',
    })

    def __init__(self, path: str = None) -> None:
        self._data: dict = {}
        self._file_known = False     # read, or written by us: see save()
        self._lock = threading.Lock()
        self.path = path
        # Set by every change, cleared by the WebSocket broadcaster when it
        # sends. The broadcaster builds one snapshot per send (at most ~10 a
        # second) instead of every update building a full copy of every
        # transfer: with thousands of seeding torrents that was quadratic, and
        # needed more than 5 seconds of CPU for each second of updates.
        self._changed = threading.Event()
        self._last_save_end = float('-inf')   # monotonic time the last save finished
        self._last_save_secs = 0.0            # how long it took
        self._save_busy = False               # a save is queued or running
        self._save_running = False            # ...and has started (its snapshot may be taken)
        self._save_again = False              # a "save now" change came in during it
        self._save_due = 0.0                  # monotonic time the queued save will run
        self._save_gen = 0                    # bumped to retire a queued save (moved sooner)

    # ── Mutations ────────────────────────────────────────────────────────────

    def add(self, name: str, magnet: str, size: int, handle) -> None:
        with self._lock:
            self._data[name] = {
                'name': name,
                'magnet': magnet,
                'size': size,
                'handle': handle,
                'bytes_done': 0,
                'progress': 0.0,
                'speed_down': 0.0,
                'speed_up': 0.0,
                'eta': 'Calculating...',
                'peers': 0,
                'seeds': 0,
                'num_pieces': 0,
                'status': 'Downloading',
                'paused': False,
                'vpn_paused': False,
                'moved_to_plex': False,
                'plex_path': None,
                'moved_files': [],
                'moved_map': {},
                'error': None,
                'start_time': time.time(),
                'intended_pause': False,
                'ratio': 0.0,
                'total_uploaded': 0,
                'prev_bytes': 0,
                'prev_time': time.time(),
                'file_priorities_set': False,
            }
        self._push_snapshot(force_save=True)

    def update(self, name: str, **kwargs) -> None:
        save_now = False
        shown = True
        with self._lock:
            entry = self._data.get(name)
            if entry is not None:
                save_now = any(
                    k in self._SAVE_NOW_KEYS and entry.get(k) != v
                    for k, v in kwargs.items()
                )
                was_shown = not self.is_long_term_seed(entry)
                entry.update(kwargs)
                shown = was_shown or not self.is_long_term_seed(entry)
        # A change to a long-term seed doesn't touch what Transfers shows, so
        # it doesn't wake the WebSocket broadcaster (which would rebuild the
        # Transfers list, scanning every torrent, up to 10 times a second).
        self._push_snapshot(force_save=save_now, notify=shown)

    def remove(self, name: str) -> None:
        with self._lock:
            self._data.pop(name, None)
        self._push_snapshot(force_save=True)

    def rename(self, old_name: str, new_name: str) -> None:
        with self._lock:
            entry = self._data.pop(old_name, None)
            if entry:
                entry['name'] = new_name
                self._data[new_name] = entry
        self._push_snapshot(force_save=True)

    # ── Reads ─────────────────────────────────────────────────────────────────

    def get(self, name: str) -> Optional[dict]:
        with self._lock:
            entry = self._data.get(name)
            return dict(entry) if entry else None

    def get_handle(self, name: str):
        with self._lock:
            entry = self._data.get(name)
            return entry['handle'] if entry and 'handle' in entry else None

    def handle_map(self) -> dict:
        """{torrent handle: name} for every transfer with a handle."""
        with self._lock:
            return {v['handle']: k for k, v in self._data.items() if v.get('handle') is not None}

    def all_names(self) -> List[str]:
        with self._lock:
            return list(self._data.keys())

    def hidden_count(self) -> int:
        with self._lock:
            return sum(1 for v in self._data.values() if v.get('hidden'))

    # A finished torrent stays in Transfers this long ("just finished"), then
    # moves to the Seeding tab. Transfers used to show every torrent, and
    # with 30,000 seeding ones every WebSocket push was 16.7 MB and froze the
    # page for minutes (benchmarks/seeding-30k, "Browser UI").
    JUST_FINISHED = 24 * 3600
    # A finished torrent in one of these is a seed. Checking: a failed seed
    # being tried again (retry_failed_seed).
    SEED_STATUSES = ('Seeding', 'Paused', 'Failed', 'Checking')
    # Whether finished torrents move to the Seeding tab at all. Off by default:
    # a casual downloader keeps everything in Transfers (see _apply_seeding_mode).
    split = False
    # More finished torrents than this and they go to the Seeding tab anyway:
    # Transfers can't show thousands (the page froze, benchmarks/seeding-30k).
    SPLIT_LIMIT = 2000

    def finished_count(self) -> int:
        """Finished torrents (seeding, paused, failed), however long ago."""
        with self._lock:
            return sum(1 for v in self._data.values()
                       if v.get('completed_at') is not None and v.get('status') in self.SEED_STATUSES
                       and not v.get('hidden'))

    def long_term_count(self) -> int:
        """How many torrents the Seeding tab holds (cached a few seconds: the
        page asks every 5 s)."""
        now = time.monotonic()
        cached = getattr(self, '_lt_count', None)
        if cached and now - cached[0] < 10:
            return cached[1]
        t = time.time()
        with self._lock:
            n = sum(1 for v in self._data.values() if not v.get('hidden') and self.is_long_term_seed(v, t))
        self._lt_count = (now, n)
        return n

    @classmethod
    def is_long_term_seed(cls, entry: dict, now: Optional[float] = None) -> bool:
        """Finished more than JUST_FINISHED ago (and not downloading again).
        completed_at 0 = finished before Hydra recorded when (an upgrade):
        long ago. None = never finished."""
        if not cls.split:
            return False                     # Seeding tab off: everything stays in Transfers
        done = entry.get('completed_at')
        if done is None or entry.get('status') not in cls.SEED_STATUSES:
            return False
        # Imported (from qBittorrent): an existing library, not something that
        # just finished here. However recently it finished, it goes straight
        # to the Seeding tab: importing thousands into Transfers is exactly
        # what used to freeze the page.
        if entry.get('imported_from'):
            return True
        return (now if now is not None else time.time()) - done >= cls.JUST_FINISHED

    def transfers_snapshot(self) -> list:
        """What the Transfers tab shows: everything but long-term seeds."""
        now = time.time()
        with self._lock:
            return [self._clean(v) for v in self._data.values()
                    if not v.get('hidden') and not self.is_long_term_seed(v, now)]

    def seeding_values(self, fields: tuple) -> list:
        """Just these fields of every long-term seed, as tuples. For the
        Seeding tab: copying 30,000 whole entries (seeding_entries) was half
        the time it took to build the tab's summary."""
        if not self.split:
            return []
        now = time.time()
        cutoff = self.JUST_FINISHED
        out = []
        with self._lock:
            for v in self._data.values():
                done = v.get('completed_at')
                if (done is None or v.get('hidden') or v.get('status') not in self.SEED_STATUSES
                        or (now - done < cutoff and not v.get('imported_from'))):
                    continue
                out.append(tuple(v.get(f) for f in fields))
        return out

    def seeding_entries(self) -> list:
        """The Seeding tab's torrents: long-term seeds, API-safe copies."""
        now = time.time()
        with self._lock:
            return [self._clean(v) for v in self._data.values()
                    if not v.get('hidden') and self.is_long_term_seed(v, now)]

    def snapshot(self, name: Optional[str] = None) -> list:
        """
        Return API-safe list of transfer dicts (handle/internals stripped).
        A single-name lookup always finds it regardless of 'hidden' (used
        by the add-torrent preview dialog while polling for metadata); the
        bulk listing excludes hidden entries, since a torrent that's only
        being previewed and hasn't been committed yet isn't a real transfer.
        """
        with self._lock:
            if name is not None:
                entry = self._data.get(name)
                return [self._clean(entry)] if entry else []
            return [self._clean(v) for v in self._data.values() if not v.get('hidden')]

    # ── Persistence ───────────────────────────────────────────────────────────

    def save(self, path: str) -> None:
        _resumable = {'Seeding', 'Downloading', 'Paused', 'Waiting for VPN', 'Fetching metadata...'}
        # Every monitor thread saves, so two saves can overlap. The snapshot is
        # taken inside the file's lock: otherwise an older snapshot could be
        # written last and win. The write itself replaces the file in one step
        # (atomic_file), so a crash mid-save keeps the previous file instead
        # of leaving a cut-off one that loads as "no transfers at all".
        with atomic_file.lock_for(path):
            # Not read yet, so nothing here says what is in it. Hydra stopping
            # while it was still starting (its port taken, or a quick restart)
            # used to write an empty list over every saved torrent.
            if not self._file_known and os.path.exists(path):
                logger.warning("Stopped before the saved transfers were read; leaving them as they are")
                return
            with self._lock:
                data = {}
                for k, v in self._data.items():
                    # A hidden (preview, not yet committed) entry must never survive
                    # a restart: if the daemon restarted mid-preview, _resume_persisted
                    # would otherwise reattach and reveal a torrent the user never
                    # actually confirmed adding.
                    # A failed seed is kept too (it used to vanish at the next
                    # restart): it stays under the Seeding tab's problems until
                    # it is fixed or removed.
                    failed_seed = (v.get('status') in ('Failed', 'Checking')
                                   and v.get('completed_at') is not None)
                    if (v.get('status') in _resumable or failed_seed) and not v.get('hidden'):
                        data[k] = self._clean(v)
            try:
                # No indent: indenting made the file 4.5x slower to write
                # (0.73s vs 0.16s at 30,000 torrents), and only Hydra reads it.
                atomic_file.write_json(path, data)
                self._file_known = True
                logger.debug(f"Saved {len(data)} transfer(s) to {path}")
            except Exception as e:
                logger.error(f"DaemonStore.save failed: {e}")

    def load(self, path: str) -> None:
        if not os.path.exists(path):
            return
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            with self._lock:
                for k, v in data.items():
                    # No longer kept (nothing used it, and it made every
                    # update and save hundreds of KB); drop it from old files.
                    v.pop('pieces', None)
                    v.setdefault('prev_bytes', 0)
                    v.setdefault('prev_time', time.time())
                    v.setdefault('intended_pause', False)
                    v.setdefault('vpn_paused', False)
                    v.setdefault('moved_to_plex', False)
                    v.setdefault('plex_path', None)
                    v.setdefault('moved_files', [])
                    v.setdefault('moved_map', {})
                    v.setdefault('error', None)
                    v.setdefault('ratio', 0.0)
                    v.setdefault('total_uploaded', 0)
                    self._data[k] = v
            logger.info(f"Loaded {len(data)} transfer(s) from {path}")
        except Exception as e:
            logger.error(f"DaemonStore.load failed: {e}")
            # The next save would overwrite it with an empty list; keep the
            # unreadable file so the transfers in it can still be recovered.
            try:
                backup = f"{path}.unreadable-{int(time.time())}"
                shutil.copy2(path, backup)
                logger.error(f"Kept the unreadable transfer list at {backup}")
            except OSError:
                pass
        self._file_known = True

    # ── Internal ──────────────────────────────────────────────────────────────

    def _clean(self, entry: dict) -> dict:
        return {k: v for k, v in entry.items() if k not in _INTERNAL_FIELDS}

    def take_changed(self) -> bool:
        """True if anything changed since the last call (and resets it)."""
        if self._changed.is_set():
            self._changed.clear()
            return True
        return False

    def _push_snapshot(self, force_save: bool = False, notify: bool = True) -> None:
        try:
            if notify:
                self._changed.set()
            if not self.path:
                return
            with self._lock:
                since = time.monotonic() - self._last_save_end
                if self._save_busy:
                    # A save is already queued or running. A queued one will
                    # include this change. One that is already running may
                    # have missed it: a "save now" change then gets one more
                    # save after it; a routine change waits for the next.
                    if force_save and self._save_running:
                        self._save_again = True
                    elif force_save:
                        # Queued for later (a routine save waits out the
                        # interval): a "save now" change brings it forward.
                        due = time.monotonic() + max(0.0, self._min_gap() - since)
                        if due < self._save_due - 0.01:
                            self._save_gen += 1
                            self._start_save(max(0.0, due - time.monotonic()))
                    return
                if force_save:
                    # Saved just now: save again once the gap is up instead
                    # of rewriting the whole file for every change. Adding
                    # thousands of torrents (an import) rewrote all of them
                    # on every add, which got slower with each one.
                    delay = max(0.0, self._min_gap() - since)
                else:
                    # A routine change (upload totals, seeding time) is saved
                    # at most once per interval. One inside the interval is
                    # saved when it is up: it used to wait for another change
                    # after the interval, so the last change before a torrent
                    # went quiet only reached disk at a clean shutdown (found
                    # upgrading a real library: idle seeds never saved).
                    delay = max(0.0, self._interval() - since)
                self._save_busy = True
                self._start_save(delay)
        except Exception:
            pass

    def _min_gap(self) -> float:
        return max(self._SAVE_MIN_GAP, 2 * self._last_save_secs)

    def _interval(self) -> float:
        return max(self._SAVE_INTERVAL, 10 * self._last_save_secs)

    def _start_save(self, delay: float) -> None:
        # Called with self._lock held (or from _save_now's own thread).
        self._save_due = time.monotonic() + delay
        timer = threading.Timer(delay, self._save_now, args=(self._save_gen,))
        timer.daemon = True
        timer.start()

    def _save_now(self, gen: int = None) -> None:
        with self._lock:
            if gen is not None and gen != self._save_gen:
                return                        # replaced by a sooner save
            self._save_running = True
        started = time.monotonic()
        try:
            self.save(self.path)
        except Exception:
            pass
        finished = time.monotonic()
        with self._lock:
            self._last_save_secs = finished - started
            self._last_save_end = finished
            again = self._save_again
            self._save_again = False
            self._save_running = False
            if not again:
                self._save_busy = False
            if again:
                self._start_save(self._min_gap())


# ---------------------------------------------------------------------------
# Distinguishing a real Plex/Jellyfin-organized move from a fallback one
# ---------------------------------------------------------------------------

def _is_under_library_root(dest_dir: str) -> bool:
    """
    True only if dest_dir genuinely landed inside MEDIA_DIR_MOVIES or
    MEDIA_DIR_TV - i.e. this was a real, library-organized move, not the
    general-downloads fallback auto_move_completed_download() also
    reports success for (no library configured, path didn't exist, or
    not a video file). Those two cases return the exact same 3-value
    (success, dest_path, error) shape, so the caller can't tell them
    apart without this check - confirmed live: without it, the UI
    unconditionally labeled every successful move as "-> Plex: <path>",
    which is a false claim whenever the fallback path was actually used.
    """
    real_dest = os.path.realpath(dest_dir)
    return any(
        root and real_dest.startswith(os.path.realpath(root) + os.sep)
        for root in (MEDIA_DIR_MOVIES, MEDIA_DIR_TV)
    )


def _subtitle_matches_video(subtitle_stem: str, video_stem: str) -> bool:
    """
    A subtitle "movie.srt" or "movie.en.srt" belongs to "movie.mp4" -
    exact stem match, or the video's stem extended by a '.'-separated
    suffix (a language code). A plain prefix check isn't enough: without
    the '.' boundary, "Show.S01E1" would wrongly claim the subtitle for
    "Show.S01E10" in a season pack, since "Show.S01E10" also starts with
    "Show.S01E1".
    """
    return subtitle_stem == video_stem or subtitle_stem.startswith(video_stem + '.')


# ---------------------------------------------------------------------------
# Trusted-fetch hosts for the SSRF guard
# ---------------------------------------------------------------------------

def _indexer_trusted_hosts() -> set:
    """
    The user's own configured Jackett server, as a set ssrf_guard's
    trusted_hosts accepts. Every search-result "fetch this torrent" URL
    comes from Jackett itself (see preview_torrent_url / add_torrent_from_url),
    so it's the same already-trusted-input case search.py's search_jackett()
    already gets a pass on - not an arbitrary URL, just usually a private
    LAN address, which is the normal, expected case for a self-hosted setup.
    """
    host = _trusted_host_from_url(load_config().get('indexing_server', ''))
    return {host} if host else set()


# ---------------------------------------------------------------------------
# Duplicates, and where a finished torrent's files really are
# ---------------------------------------------------------------------------

class DuplicateTorrentError(RuntimeError):
    """The torrent being previewed is already a real transfer."""

    def __init__(self, name: str) -> None:
        super().__init__(f"Already in your transfers: {name}")
        self.name = name


def _same_torrent(a, b) -> bool:
    """True if two libtorrent info_hash_t values name the same torrent.

    Compared per hash version, not with get_best(): a hybrid torrent added
    from its .torrent has both a v1 and a v2 hash, while a magnet link for the
    very same torrent may carry only the v1 one.
    """
    try:
        if a.has_v1() and b.has_v1() and str(a.v1) == str(b.v1):
            return True
        if a.has_v2() and b.has_v2() and str(a.v2) == str(b.v2):
            return True
    except Exception:
        pass
    return False


def _add_upload(total: int, last: int, now: int):
    """Add what a torrent uploaded since the last reading to its total.

    libtorrent's total_upload counts this run of the torrent only: it goes
    back to 0 when the torrent is paused and resumed, and at every restart.
    Taking total = (earlier sessions) + total_upload lost everything from
    before a pause (and the old queue paused torrents every 30 s). A counter
    lower than last time has been reset, so all of it is new. Returns the
    new (total, last)."""
    delta = now - last if now >= last else now
    return total + max(0, delta), now


# Files worth finishing a stuck torrent for: what someone downloaded it to get.
_KEEPER_EXTENSIONS = frozenset({
    '.mkv', '.mp4', '.avi', '.mov', '.wmv', '.flv', '.webm', '.m4v', '.ts', '.mpg', '.mpeg',
    '.mp3', '.m4b', '.m4a', '.flac', '.ogg', '.opus', '.aac', '.wav',
    '.epub', '.pdf', '.mobi', '.azw3', '.cbz', '.cbr',
})


def _skip_priorities(num_files: int, skipped) -> list:
    skipped = set(skipped)
    return [0 if i in skipped else 4 for i in range(num_files)]   # 4: libtorrent's default


def _is_sample(path: str) -> bool:
    """A release's sample clip: inside a 'Sample' folder, or named the way
    releases name them ('sample.mkv', 'movie.sample.mkv', 'movie-sample.mkv').
    Not a film that merely has the word in its title ('The Sample Room')."""
    parts = [p.lower() for p in re.split(r'[\\/]', path) if p]
    if any(p in ('sample', 'samples') for p in parts[:-1]):
        return True
    stem = os.path.splitext(parts[-1])[0] if parts else ''
    return bool(re.search(r'(^|[._-])sample($|[._-])', stem))


def _is_keeper(path: str) -> bool:
    if _is_sample(path):
        return False
    return os.path.splitext(os.path.basename(path).lower())[1] in _KEEPER_EXTENSIONS


def _stuck_files(files, have, avail):
    """Which unfinished files can't be finished from anyone Hydra can reach.

    files: (index, path, size, priority, first_piece, last_piece) for each
    file. have: per piece, True when downloaded. avail: per piece, how many
    connected peers (web seeds included) have it.

    Returns (dead, waiting, done): wanted, unfinished files missing at least
    one piece nobody has; wanted, unfinished files whose every missing piece
    is out there; and wanted files that are complete.

    A file counted dead here may still be on a web seed that libtorrent
    cannot use (see _probe_web_seeds), so a stuck download gets its web
    seeds followed before anything is given up on."""
    dead, waiting, done = [], [], []
    for index, path, size, priority, first, last in files:
        if priority <= 0 or size <= 0:
            continue
        missing = [p for p in range(first, last + 1) if not have[p]]
        if not missing:
            done.append(index)
        elif any(avail[p] <= 0 for p in missing):
            dead.append(index)
        else:
            waiting.append(index)
    return dead, waiting, done


def _delivering_availability(peers, num_pieces: int) -> list:
    """Per piece, how many connected peers have it, counting only peers that
    have sent this download something. Asked only once a download has gained
    nothing for _STUCK_AFTER.

    A peer's word alone is not enough. On a test swarm, a peer from the DHT
    calling itself "Transmission 2.2.1" claimed 99% of a film it never sent a
    byte of, and while it was connected the film's damaged part looked
    available: its stuck label came and went, and with it the clock for
    finishing without missing extras. A web seed that stays connected counts
    as having every piece the same way, and kept 3 Archive audiobooks at 99%
    from ever being called stuck."""
    avail = [0] * num_pieces
    for p in peers:
        if p.total_download <= 0:
            continue
        pieces = list(p.pieces)
        if p.flags & p.seed or (pieces and all(pieces)):
            avail = [a + 1 for a in avail]
            continue
        for i, has in enumerate(pieces[:num_pieces]):
            if has:
                avail[i] += 1
    return avail


def _direct_web_seed(base: str, file_path: str, final_url: str) -> Optional[str]:
    """The web seed to use instead of base, given where a request for one of
    the torrent's files (file_path, as libtorrent names it: the torrent's
    folder first) finally landed. None unless it landed on the same file
    under a different address, the sign of a server that redirects every
    file to where it is stored."""
    path = file_path.replace('\\', '/')
    final = urllib.parse.unquote(final_url.split('#', 1)[0].split('?', 1)[0])
    if not final.endswith('/' + path):
        return None
    direct = final[:-len(path)]
    if not direct.startswith(('http://', 'https://')) or direct == base:
        return None
    return direct


def _seed_only_flags(flags):
    """Flags for re-adding a torrent Hydra already knows is finished.

    upload_mode means libtorrent never requests a piece: whatever it finds on
    disk it seeds, and whatever it does not find it leaves alone. A finished
    torrent must never start downloading again just because a restart could not
    find its files where it expected them (see _resume_persisted). auto_managed
    has to go too, because libtorrent periodically takes an auto-managed
    torrent back out of upload mode.
    """
    return (flags | lt.torrent_flags.upload_mode) & ~lt.torrent_flags.auto_managed


def _moved_layout(ti, transfer: dict) -> dict:
    """{file index: absolute path} for every file of this torrent that Hydra
    moved out of the download folder (into a library, or the "other downloads"
    folder).

    New records carry an exact 'moved_map'. Older ones only have the list of
    destinations ('moved_files'), or nothing but 'plex_path', so those are
    matched back to the torrent's files by file name: a move keeps the name,
    apart from a " (1)" style suffix when the destination already existed.
    """
    fs = ti.files()
    count = fs.num_files()
    layout: dict = {}
    for key, dest in (transfer.get('moved_map') or {}).items():
        try:
            idx = int(key)
        except (TypeError, ValueError):
            continue
        if 0 <= idx < count and dest:
            layout[idx] = dest
    if layout:
        return layout

    remaining = list(transfer.get('moved_files') or [])
    for idx in range(count):
        base = os.path.basename(fs.file_path(idx))
        match = next((d for d in remaining if os.path.basename(d) == base), None)
        if match is None:
            stem, ext = os.path.splitext(base)
            suffixed = re.compile(re.escape(stem) + r' \(\d+\)' + re.escape(ext) + r'$')
            match = next((d for d in remaining if suffixed.match(os.path.basename(d))), None)
        if match is not None:
            layout[idx] = match
            remaining.remove(match)
    if layout:
        return layout

    plex_path = transfer.get('plex_path')
    if plex_path:
        for idx in range(count):
            base = os.path.basename(fs.file_path(idx))
            candidate = os.path.join(plex_path, base)
            if is_video_file(base) and os.path.isfile(candidate):
                layout[idx] = candidate
    return layout


# ---------------------------------------------------------------------------
# TorrentEngine
# ---------------------------------------------------------------------------

class TorrentEngine:
    """
    Headless libtorrent engine extracted from peer.pyw.

    All status_text.insert() → logger.*
    All self.root.after()    → direct calls (no main-thread requirement)
    """

    def __init__(self, store: DaemonStore) -> None:
        self.store = store
        self.ses: Optional[lt.session] = None
        self.vpn_guard = VPNGuard()
        self.vpn_ip: Optional[str] = None
        self.geo_reader = None
        self._resume_lock = threading.Lock()
        # One reader of libtorrent's alert queue (_pump_alerts): alerts from
        # one pop_alerts() are freed by the next, so two readers crash it.
        self._alert_lock = threading.Lock()
        self._resume_answers: dict = {}      # handle -> resume data (or None: failed)
        self._tracker_status: dict = {}      # name -> what its own tracker last said
        self._handle_names: dict = {}
        self._handle_names_at = 0.0
        self.alert_listeners: list = []      # called with every alert (tests, benchmarks)
        self._pump_thread = None
        self._unresolved: list = []
        # Set once the torrents saved at the last shutdown are all back in the
        # session. Until then known_hashes() doesn't know all of them, so the
        # qBittorrent import waits (it would add duplicates).
        self.restored = threading.Event()
        self._dht_on = False                 # see _add_torrent
        self._seeding_tab_decided = False    # see _monitor_seeding          # tracker answers whose torrent isn't known yet
        self._stopping = threading.Event()
        self._seeders: dict = {}
        # name -> the last upload counter the download monitor counted, handed
        # to the seeding loop when the torrent finishes so it isn't counted twice.
        self._upload_seen: dict = {}
        # Is anything arriving from the internet at all (see _net_quiet_at)?
        self._net_lock = threading.Lock()
        self._net_bytes = None
        self._net_seen_at = float('-inf')
        self._net_moved_at = time.monotonic()
        self._net_quiet = time.monotonic()
        # Web seed work (see _queue_web_job): following web seeds to where
        # they redirect, and fetching missing pieces from them.
        self._web_queues = {kind: queue.Queue() for kind in self._WEB_WORKERS}
        self._web_threads: dict = {kind: [] for kind in self._WEB_WORKERS}
        self._probe_lock = threading.Lock()
        self._url_seed_errors: dict = {}     # (server, error) -> [last logged, count since]
        self._seeders_lock = threading.Lock()
        self._seed_thread: Optional[threading.Thread] = None
        self.country_stats = CountryStats(_COUNTRY_STATS_PATH)
        try:
            self.geo_reader = maxminddb.open_database(_resource_path('geoip-country.mmdb'))
        except Exception as e:
            logger.warning(f"GeoIP DB load failed: {e} - peer country flags disabled")

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Detect VPN → create session → load persisted state → start monitor."""
        connected, iface, ip = self.vpn_guard.get_status()
        self.vpn_ip = ip if connected else None
        if connected:
            self._auto_arm_kill_switch()

        vpn_required = load_config().get('vpn_required', False)
        if connected:
            logger.info(f"VPN connected: {iface} ({ip})")
        elif vpn_required:
            logger.warning("No VPN detected at startup - kill switch active, binding to 127.0.0.1")
        else:
            logger.info("No VPN detected at startup - kill switch off, binding to 0.0.0.0")

        # Kill switch: bind to loopback so no peers can connect without VPN
        listen_ip = self.vpn_ip or ('127.0.0.1' if vpn_required else '0.0.0.0')
        self._create_session(listen_ip)
        self.store.load(_TRANSFERS_PATH)

        # Mark all non-intentionally-paused transfers as vpn_paused at startup
        if vpn_required and not connected:
            for name in self.store.all_names():
                t = self.store.get(name)
                if t and not t.get('intended_pause', False):
                    self.store.update(name, vpn_paused=True, paused=True)

        self._resume_persisted()
        self.restored.set()                  # every saved torrent is back in the session
        _apply_seeding_mode()
        self.vpn_guard.start(self._on_vpn_change)
        threading.Thread(target=self._resume_data_loop, daemon=True, name="resume-data").start()
        threading.Thread(target=self._country_stats_loop, daemon=True, name="country-stats").start()
        logger.info(f"TorrentEngine ready on {listen_ip}:{_peer_port()}")

    def _auto_arm_kill_switch(self) -> None:
        """Turn the kill switch on, once, the first time a VPN is seen.

        The kill switch defaults to off so a user with no VPN is not left with
        every torrent paused. But a user who does have a VPN expects a drop to
        stop their downloads without hunting for a toggle: with it off, a drop
        rebinds Hydra to the real network and carries on (verified against a
        real VPN drop). The marker key makes this a one-time default, so turning
        it off afterwards in Settings sticks.
        """
        try:
            cfg = load_config()
            if cfg.get('vpn_kill_switch_auto_armed'):
                return
            save_config('vpn_kill_switch_auto_armed', True)
            if not cfg.get('vpn_required', False):
                save_config('vpn_required', True)
                logger.info("VPN detected for the first time - kill switch turned on "
                            "automatically (Settings > VPN to change)")
        except Exception as e:
            logger.warning(f"Could not auto-enable the kill switch: {e}")

    def _refresh_public_ip_sync(self) -> None:
        """Blocking fetch of public IP - run in a thread after VPN reconnects."""
        global _public_ip, _public_ip_ts
        try:
            time.sleep(2)  # brief delay for VPN tunnel to stabilise
            ip = _fetch_public_ip(source_ip=self.vpn_ip)
            if ip:
                _public_ip = ip
                _public_ip_ts = time.time()
        except Exception:
            pass

    def shutdown(self) -> None:
        logger.info("TorrentEngine shutting down...")
        self._stopping.set()
        self._save_resume_data(quiet=False)
        self.store.save(_TRANSFERS_PATH)
        self.country_stats.maybe_save(force=True)
        self.vpn_guard.stop()
        logger.info("TorrentEngine stopped.")

    # ── Session ───────────────────────────────────────────────────────────────

    def _add_torrent(self, params):
        """Every torrent goes into the session through here, so DHT comes on
        just before the first one (see enable_dht in _create_session)."""
        if not self._dht_on:
            self._dht_on = True
            self.ses.apply_settings({'enable_dht': True})
            logger.info("DHT on: the first torrent is being added")
        return self.ses.add_torrent(params)

    def _create_session(self, listen_ip: str) -> None:
        warnings.filterwarnings("ignore", category=DeprecationWarning, module="libtorrent")
        cfg = load_config()
        self.ses = lt.session({
            'listen_interfaces': f'{listen_ip}:{_peer_port()}',
            # '0.0.0.0' is a wildcard address, not an interface: handing it to
            # libtorrent as an outgoing interface made every outbound connection
            # fail (0 peers, nothing downloads) on an install with no VPN. Empty
            # string = "no restriction", same as the VPN-drop rebind below.
            'outgoing_interfaces': '' if listen_ip == '0.0.0.0' else listen_ip,
            # Off until there is a torrent (_add_torrent). A fresh install
            # with nothing to download pinged DHT nodes from the home IP:
            # seen by Suricata on a new Mac before its VPN app was even set
            # up. It reveals no content, only "a torrent client runs here",
            # but an app that has been asked for nothing should say nothing.
            'enable_dht': self._dht_on,
            'enable_lsd': False,       # No LAN broadcast
            'enable_upnp': False,      # Disabled - useless behind VPN, leaks real IP to router
            'enable_natpmp': False,    # Disabled - same reason
            'anonymous_mode': False,   # Allow full tracker/peer communication
            'connections_limit': 200,
            'download_rate_limit': int(cfg.get('download_rate_limit', 0) or 0),
            'upload_rate_limit': int(cfg.get('upload_rate_limit', 0) or 0),
            # Identify Hydra to the swarm instead of hiding behind libtorrent's
            # default fingerprint - lets the peer list recognize fellow Hydra
            # users instead of showing every peer as an anonymous IP.
            'peer_fingerprint': peer_fingerprint(VERSION),
            'user_agent': f'HydraTorrent/{VERSION}',
            'handshake_client_version': f'HydraTorrent/{VERSION}',
            'always_send_user_agent': True,
            # storage_notification is what save_resume_data_alert belongs
            # to - it's NOT in libtorrent's default alert_mask, so without
            # this the alert is silently dropped and save_resume_data()
            # looks like it works but resume data is never actually
            # collected. error_notification kept too so a failed save still
            # surfaces instead of just timing out silently.
            # tracker_notification: tracker replies, for the Seeding tab's
            # tracker status and unregistered detection (_note_tracker_alert).
            'alert_mask': int(lt.alert.category_t.storage_notification | lt.alert.category_t.error_notification
                              | lt.alert.category_t.tracker_notification),
            # 30,000 torrents announcing at start fill the default 2,000 at once.
            'alert_queue_size': 10000,
            # No queue: every torrent you haven't paused runs. libtorrent's
            # defaults keep 3 downloading and 5 seeding and queue the rest,
            # and a queued torrent reads as paused. The monitor resumes any
            # torrent that is paused without you asking, so on a seedbox of
            # 665 torrents the two fought: every 30 s (libtorrent's queue
            # pass) up to 160 torrents were queued, dropping their peers, then
            # resumed seconds later, and the page showed them flicking to
            # paused. Connections are still capped by connections_limit.
            'active_downloads': -1,
            'active_seeds': -1,
            'active_limit': -1,
            # Web seeds a torrent may use at once (libtorrent's default is 3).
            # An Internet Archive torrent lists 3 that each redirect, and the
            # servers they lead to, added by _probe_web_seeds, never got a
            # turn: the sample stayed at 72% for minutes. With 8 it finished
            # 20 seconds after they were added.
            'max_web_seed_connections': 8,
        })
        self.ses.add_dht_router("router.utorrent.com", 6881)
        self.ses.add_dht_router("router.bittorrent.com", 6881)
        self.ses.add_dht_router("dht.transmissionbt.com", 6881)
        if self._pump_thread is None or not self._pump_thread.is_alive():
            self._pump_thread = threading.Thread(target=self._alert_loop, daemon=True, name="alerts")
            self._pump_thread.start()

    # ── libtorrent alerts ─────────────────────────────────────────────────────

    _ALERT_POLL = 0.5

    def _alert_loop(self) -> None:
        while not self._stopping.wait(self._ALERT_POLL):
            self._pump_alerts()

    def _pump_alerts(self) -> None:
        """Read libtorrent's alerts and hand each to whoever needs it. The only
        place that pops alerts. Everything is taken out of an alert here: it
        is freed by the next pop_alerts()."""
        if self.ses is None:
            return
        with self._alert_lock:
            try:
                alerts = self.ses.pop_alerts()
            except Exception:
                return
            for a in alerts:
                try:
                    if isinstance(a, lt.save_resume_data_alert):
                        self._resume_answers[a.handle] = lt.write_resume_data_buf(a.params)
                    elif isinstance(a, lt.save_resume_data_failed_alert):
                        self._resume_answers[a.handle] = None
                    elif isinstance(a, (lt.tracker_error_alert, lt.tracker_reply_alert, lt.tracker_warning_alert)):
                        self._note_tracker_alert(a)
                    elif isinstance(a, lt.url_seed_alert):
                        self._note_url_seed_alert(a)
                    for listener in self.alert_listeners:
                        listener(a)
                except Exception:
                    pass
            self._retry_unresolved()

    _URL_SEED_LOG_EVERY = 600

    def _note_url_seed_alert(self, a) -> None:
        """Log why a web seed failed: each server and error once per
        _URL_SEED_LOG_EVERY, with how often it happened since. Without this a
        web seed that stops working leaves no trace (seen on the seedbox:
        servers that finished a torrent in 25 seconds in a test session were
        not being used at all, and nothing said why)."""
        url = a.server_url() if callable(getattr(a, 'server_url', None)) else getattr(a, 'server_url', '')
        err = a.error_message() if callable(getattr(a, 'error_message', None)) else ''
        if not err:
            try:
                err = a.error.message()
            except Exception:
                err = a.message()
        parts = urllib.parse.urlsplit(str(url))
        key = (f"{parts.scheme}://{parts.netloc}", str(err)[:120])
        now = time.monotonic()
        seen = self._url_seed_errors.setdefault(key, [float('-inf'), 0])
        seen[1] += 1
        if now - seen[0] >= self._URL_SEED_LOG_EVERY:
            logger.info(f"Web seed {key[0]} failed: {key[1]}"
                        + (f" ({seen[1]} times since last logged)" if seen[0] > float('-inf') else ""))
            seen[0], seen[1] = now, 0

    def _name_for_handle(self, handle) -> Optional[str]:
        name = self._handle_names.get(handle)
        if name is not None:
            return name
        now = time.monotonic()
        if now - self._handle_names_at < 2.0:
            return None
        self._handle_names_at = now
        self._handle_names = self.store.handle_map()
        return self._handle_names.get(handle)

    _TRACKER_ANSWER_KEEP = 30 * 60      # about one announce interval
    _UNRESOLVED_KEEP = 120.0             # seconds an answer may wait for its torrent's name

    def _note_tracker_alert(self, a) -> None:
        """Remember what a torrent's own tracker last said. Hydra's public
        trackers are skipped: they fail often and are not the torrent's.
        Everything needed is copied out of the alert here (it is freed by the
        next pop_alerts())."""
        url = a.tracker_url() if callable(a.tracker_url) else a.tracker_url   # a method in the bindings
        if _tracker_host(url) in _PUBLIC_TRACKER_HOSTS:
            return
        if isinstance(a, lt.tracker_warning_alert):
            msg = a.message()
            note = ('warning', msg.split('warning:', 1)[1].strip() if 'warning:' in msg else msg)
        elif isinstance(a, lt.tracker_reply_alert):
            note = ('ok', '')
        else:
            reason = a.failure_reason()
            note = ('failure', reason) if reason else ('neterror', a.error.message() or 'no answer')
        self._apply_tracker_note(a.handle, note, time.time())

    def _apply_tracker_note(self, handle, note, when) -> None:
        name = self._name_for_handle(handle)
        if name is None:
            # Not known yet: at start, answers come in while torrents are
            # still being re-added. Kept and tried again (_retry_unresolved),
            # not dropped: the next announce is half an hour away.
            if len(self._unresolved) < 100000:
                self._unresolved.append((handle, note, when))
            return
        kind, text = note
        old = self._tracker_status.get(name, {})
        if kind == 'warning':
            new = dict(old) if old else {'state': 'ok', 'msg': ''}
            new['warning'], new['warning_at'] = text, when
        elif kind == 'ok':
            new = {'state': 'ok', 'msg': ''}
            if old.get('warning') and when - old.get('warning_at', 0) < 2 * 3600:
                new['warning'], new['warning_at'] = old['warning'], old['warning_at']
        elif kind == 'failure':
            new = {'state': _classify_tracker_failure(text), 'msg': text}
        else:
            # Couldn't reach it on this address. libtorrent announces from
            # every network interface and to every address a tracker has
            # (IPv4 and IPv6); some of those often fail while one gets the
            # real answer. What the tracker actually said wins: a network
            # error only counts once nothing better has come for a while.
            if (old.get('state') in ('ok', 'unregistered')
                    and when - old.get('at', 0) < self._TRACKER_ANSWER_KEEP):
                return
            # Shown in plain words; libtorrent's own text ("An existing
            # connection was forcibly closed by the remote host") is kept
            # as the detail, for the tooltip.
            new = {'state': 'error', 'msg': _CANT_REACH, 'net': True, 'detail': text}
        if old.get('at', 0) > when:
            return                          # an older answer, retried late
        new['at'] = when
        if new.get('state') == 'unregistered' and old.get('state') != 'unregistered':
            logger.warning(f"'{name}': its tracker says it is gone: {new['msg']}")
        self._tracker_status[name] = new

    def _retry_unresolved(self) -> None:
        if not self._unresolved or time.monotonic() - self._handle_names_at < 2.0:
            return
        waiting, self._unresolved = self._unresolved, []
        self._handle_names_at = 0.0           # rebuild the map now
        cutoff = time.time() - self._UNRESOLVED_KEEP
        for handle, note, when in waiting:
            if when >= cutoff:
                self._apply_tracker_note(handle, note, when)

    def apply_rate_limits(self, download_limit: int, upload_limit: int) -> None:
        """Live-apply bandwidth limits to the running session (0 = unlimited)."""
        if self.ses:
            self.ses.apply_settings({
                'download_rate_limit': download_limit,
                'upload_rate_limit': upload_limit,
            })
            logger.info(f"Rate limits updated: DL {download_limit} B/s, UL {upload_limit} B/s")

    def get_session_status(self) -> dict:
        if not self.ses:
            return {}
        try:
            s = self.ses.status()
            return {
                'download_rate': s.download_rate,
                'upload_rate': s.upload_rate,
                'num_peers': s.num_peers,
                'total_download': s.total_download,
                'total_upload': s.total_upload,
            }
        except Exception:
            return {}

    def _country_for_ip(self, ip: str):
        """Offline GeoIP lookup. Returns (country_name, iso_code), ('Unknown', '') on any failure."""
        if not self.geo_reader or not ip:
            return ('Unknown', '')
        try:
            result = self.geo_reader.get(ip)
            if result and 'country' in result:
                name = result['country'].get('names', {}).get('en', 'Unknown')
                code = result['country'].get('iso_code', '')
                return (name, code)
        except Exception:
            pass
        return ('Unknown', '')

    def get_peer_info(self, name: str) -> list:
        """
        Live peer list for one transfer: IP, country, client, per-peer speed,
        and whether that peer is also running Hydra (its client string will
        contain "Hydra" since we set our own user_agent/handshake version to
        that, and so does every other Hydra install).
        """
        handle = self.store.get_handle(name)
        if handle is None:
            return []
        try:
            peers = handle.get_peer_info()
        except Exception:
            return []

        result = []
        for p in peers:
            ip = p.ip[0] if p.ip else ''
            port = p.ip[1] if p.ip else 0
            country, code = self._country_for_ip(ip)
            client, connecting = _peer_client_label(p)
            conn_type = _PEER_CONN_TYPE_LABELS.get(p.connection_type, 'BT')
            result.append({
                'ip': ip,
                'port': port,
                'country': country,
                'country_code': code,
                'client': client,
                'connection_type': conn_type,
                'down_speed': float(p.down_speed),
                'up_speed': float(p.up_speed),
                'total_downloaded': int(p.total_download),
                'total_uploaded': int(p.total_upload),
                'progress': round(p.progress * 100, 1),
                'is_hydra': 'hydra' in client.lower(),
                'connecting': connecting,
            })
        result.sort(key=lambda x: -(x['down_speed'] + x['up_speed']))
        return result

    # ── VPN kill switch ────────────────────────────────────────────────────────

    def _on_vpn_change(self, connected: bool, iface: Optional[str], ip: Optional[str]) -> None:
        global _public_ip
        if not connected:
            if not load_config().get('vpn_required', False):
                logger.info("VPN disconnected - kill switch is off, rebinding to 0.0.0.0")
                self.vpn_ip = None
                _public_ip = None
                try:
                    self.ses.apply_settings({'listen_interfaces': f'0.0.0.0:{_peer_port()}', 'outgoing_interfaces': ''})
                except Exception as e:
                    logger.error(f"Failed to rebind on VPN drop: {e}")
                return
            logger.warning("VPN DISCONNECTED - kill switch activated")
            try:
                self.ses.apply_settings({'listen_interfaces': f'127.0.0.1:{_peer_port()}', 'outgoing_interfaces': '127.0.0.1'})
            except Exception as e:
                logger.error(f"Failed to rebind session on VPN drop: {e}")

            for name in self.store.all_names():
                t = self.store.get(name)
                handle = self.store.get_handle(name)
                if handle and t and not t.get('intended_pause', False):
                    try:
                        handle.pause()
                        self.store.update(name, vpn_paused=True, paused=True)
                    except Exception:
                        pass

            self.vpn_ip = None
            _public_ip = None
        else:
            logger.info(f"VPN reconnected ({ip}) - kill switch deactivated, rebinding session")
            self._auto_arm_kill_switch()
            self.vpn_ip = ip
            _public_ip = None
            threading.Thread(target=self._refresh_public_ip_sync, daemon=True).start()
            try:
                self.ses.apply_settings({'listen_interfaces': f'{ip}:{_peer_port()}', 'outgoing_interfaces': ip})
            except Exception as e:
                logger.error(f"Failed to rebind session on VPN reconnect: {e}")

            for name in self.store.all_names():
                t = self.store.get(name)
                handle = self.store.get_handle(name)
                if handle and t and t.get('vpn_paused', False):
                    try:
                        handle.resume()
                        self.store.update(name, vpn_paused=False, paused=False)
                    except Exception:
                        pass

    def apply_peer_port(self) -> None:
        """Re-listen on the configured peer port without changing which
        address the session is bound to (VPN, loopback or any)."""
        if self.ses is None:
            return
        try:
            current = self.ses.get_settings().get('listen_interfaces', '')
            ip = current.rsplit(':', 1)[0] if ':' in current else (self.vpn_ip or '0.0.0.0')
            self.ses.apply_settings({'listen_interfaces': f'{ip}:{_peer_port()}'})
            logger.info(f"Peer port is now {_peer_port()} (listening on {ip})")
        except Exception as e:
            logger.error(f"Failed to apply the new peer port: {e}")

    def apply_kill_switch(self, enabled: bool) -> None:
        """Apply a kill-switch change from Settings to the running session.

        Only matters while no VPN is connected: with a VPN up the session is
        bound to it either way. Turning the switch on moves the session to
        loopback and pauses everything; turning it off used to do nothing until
        a restart, leaving every torrent stuck on "Waiting for VPN" with the
        session still bound to loopback.
        """
        if self.ses is None or self.vpn_ip:
            return
        if enabled:
            logger.warning("VPN kill switch enabled with no VPN - pausing all transfers")
            try:
                self.ses.apply_settings({'listen_interfaces': f'127.0.0.1:{_peer_port()}', 'outgoing_interfaces': '127.0.0.1'})
            except Exception as e:
                logger.error(f"Failed to rebind session for the kill switch: {e}")
            for name in self.store.all_names():
                t = self.store.get(name)
                handle = self.store.get_handle(name)
                if handle and t and not t.get('intended_pause', False):
                    try:
                        handle.pause()
                        self.store.update(name, vpn_paused=True, paused=True)
                    except Exception:
                        pass
        else:
            logger.info("VPN kill switch turned off with no VPN - rebinding to 0.0.0.0 and resuming")
            try:
                self.ses.apply_settings({'listen_interfaces': f'0.0.0.0:{_peer_port()}', 'outgoing_interfaces': ''})
            except Exception as e:
                logger.error(f"Failed to rebind session after the kill switch was turned off: {e}")
            for name in self.store.all_names():
                t = self.store.get(name)
                handle = self.store.get_handle(name)
                if handle and t and t.get('vpn_paused', False):
                    try:
                        handle.resume()
                        self.store.update(name, vpn_paused=False, paused=False)
                    except Exception:
                        pass

    # ── Duplicates ────────────────────────────────────────────────────────────

    def _existing_for(self, info_hashes) -> Optional[str]:
        """Name of the transfer that already holds this torrent, or None."""
        for name in self.store.all_names():
            handle = self.store.get_handle(name)
            try:
                if handle is not None and handle.is_valid() and _same_torrent(handle.info_hashes(), info_hashes):
                    return name
            except Exception:
                continue
        return None

    def _claim(self, info_hashes, for_preview: bool) -> Optional[str]:
        """Called before adding a torrent, so the same torrent is never added
        to the session twice.

        libtorrent answers a second add of a torrent it already has by handing
        back the SAME handle. Hydra used to treat that as a new torrent: a
        preview of something already downloading shared the live handle, so
        closing the dialog removed the real download from the session, and a
        second plain add overwrote the existing record (losing where its files
        had been moved to and its upload total).

        Returns None when the add may go ahead. A leftover preview of the same
        torrent (dialog closed, delete still in flight, or opened twice) is
        discarded first. For a real transfer: a preview raises
        DuplicateTorrentError, a plain add gets the existing name back and
        must return it without adding anything.
        """
        existing = self._existing_for(info_hashes)
        if existing is None:
            return None
        if (self.store.get(existing) or {}).get('hidden'):
            self.remove(existing)
            return None
        if for_preview:
            raise DuplicateTorrentError(existing)
        logger.info(f"Not adding a torrent that is already here: '{existing}'")
        return existing

    def _restore_own_trackers(self, name: str, ti) -> None:
        """Adding a .torrent Hydra already has puts its own trackers back.

        Up to v1.4.45 a restart replaced a .torrent-added torrent's own
        tracker with Hydra's public list (see _resume_persisted), and saved
        it that way, so Hydra no longer knows that tracker. Adding the same
        .torrent again is how to repair one: its trackers go back on, and for
        a private torrent the public list comes off."""
        handle = self.store.get_handle(name)
        own = [tr.url for tr in ti.trackers()]
        if handle is None or not own:
            return
        try:
            public = set(_TRACKERS)
            current = [t['url'] for t in handle.trackers()]
            wanted = list(dict.fromkeys(own + [u for u in current if u not in public]
                                        + _extra_trackers_for(ti)))
            if wanted != current:
                entries = []
                for tier, url in enumerate(wanted):
                    e = lt.announce_entry(url)
                    e.tier = tier
                    entries.append(e)
                handle.replace_trackers(entries)
                handle.force_reannounce()
                logger.info(f"'{name}' added again: its own trackers are back ({len(own)})")
        except Exception as e:
            logger.warning(f"Could not restore the trackers of '{name}': {e}")

    # ── Add torrent ───────────────────────────────────────────────────────────

    def add_magnet(self, magnet_uri: str, save_path: Optional[str] = None) -> str:
        """
        Add a magnet link and wait for its metadata (up to 10 minutes).

        Returns the real torrent name.
        Raises TimeoutError if metadata is not received within 10 minutes.
        Raises RuntimeError if the libtorrent session is not yet ready.
        """
        if self.ses is None:
            raise RuntimeError("libtorrent session not ready yet - try again shortly")

        if save_path is None:
            save_path = DOWNLOAD_DIR_INCOMPLETE

        try:
            wanted = lt.parse_magnet_uri(magnet_uri).info_hashes
        except Exception:
            wanted = None
        if wanted is not None:
            existing = self._claim(wanted, for_preview=False)
            if existing is not None:
                return existing

        vpn_required = load_config().get('vpn_required', False)

        # Built before the add, not changed after it: Hydra's public trackers
        # are in the first announce (they help find a peer with the
        # metadata), and a magnet that looks private is kept off DHT from the
        # start instead of after its first lookup (see _magnet_params).
        params = _magnet_params(magnet_uri)
        params.save_path = save_path
        params.storage_mode = lt.storage_mode_t(2)
        handle = self._add_torrent(params)

        # Extract display name from magnet URI for immediate display
        import urllib.parse
        parsed = urllib.parse.parse_qs(urllib.parse.urlparse(magnet_uri).query)
        # Unique, like every other add path: two different torrents can share
        # a display name ("Season 1"), and store.add() under a name already in
        # use replaced that transfer's row, after which both monitor threads
        # wrote into the one row.
        placeholder = self._unique_store_name(
            parsed.get('dn', [''])[0]
            or parsed.get('xt', [''])[0].split(':')[-1][:16]
            or 'unknown_torrent'
        )

        # If kill switch is on and VPN is down, add paused immediately
        if vpn_required and not self.vpn_ip:
            handle.pause()
            self.store.add(placeholder, magnet_uri, 0, handle)
            self.store.update(placeholder, vpn_paused=True, paused=True, status='Waiting for VPN',
                              save_path=save_path)
            logger.warning(f"'{placeholder}' added paused - kill switch on, no VPN")
            threading.Thread(
                target=self._monitor_download,
                args=(placeholder, handle, 0),
                daemon=True,
                name=f"dl-{placeholder[:24]}",
            ).start()
            return placeholder

        # Add to store immediately so it shows in the UI
        self.store.add(placeholder, magnet_uri, 0, handle)
        self.store.update(placeholder, status='Fetching metadata...', save_path=save_path)
        logger.info(f"Added magnet '{placeholder}' → fetching metadata...")

        start_wait = time.time()
        while not handle.has_metadata():
            if time.time() - start_wait > 600:  # 10 minute timeout instead of 2 minutes
                # Keep the row in the UI marked as timed out, but drop the
                # torrent from the session: no monitor thread exists for it, so
                # leaving it would let it finish metadata later with nothing
                # tracking, completing or organizing it.
                try:
                    self.ses.remove_torrent(handle)
                except Exception:
                    pass
                self.store.update(placeholder, status='Metadata timeout', handle=None,
                                  error='No peers responded after 10 minutes')
                logger.warning(f"'{placeholder}' metadata timeout after 10 minutes")
                # Raise (as the docstring always promised) so callers such as
                # the RSS poller know this was NOT added and can retry.
                raise TimeoutError(f"No metadata for '{placeholder}' after 10 minutes")
            time.sleep(0.5)

        ti = handle.get_torrent_info()
        total_size = ti.total_size()
        real_name = ti.name() or "unnamed_torrent"
        logger.info(f"Metadata OK → '{real_name}' ({total_size:,} bytes)")

        _settle_extra_trackers(handle, ti)
        handle.force_reannounce()

        # Update the placeholder entry with real metadata. Never rename onto a
        # name another transfer already has: rename() would replace it.
        if real_name != placeholder:
            if self.store.get(real_name) is not None:
                # Already "<name> (2)" from the magnet's dn: keep that.
                if re.fullmatch(re.escape(real_name) + r' \(\d+\)', placeholder):
                    real_name = placeholder
                else:
                    real_name = self._unique_store_name(real_name)
            if real_name != placeholder:
                self.store.rename(placeholder, real_name)
        self.store.update(real_name, size=total_size, status='Downloading')

        threading.Thread(
            target=self._monitor_download,
            args=(real_name, handle, total_size),
            daemon=True,
            name=f"dl-{real_name[:24]}",
        ).start()
        return real_name

    @staticmethod
    def parse_torrent(data: bytes):
        """The contents of a .torrent file. Raises if it is damaged or not one."""
        try:
            return lt.torrent_info(data)
        except Exception:
            # Older libtorrent versions require explicit bdecode first
            return lt.torrent_info(lt.bdecode(data))

    def add_torrent_file(self, data: bytes, filename: str) -> str:
        """
        Add a torrent from raw .torrent file bytes.

        Returns the real torrent name.
        Raises RuntimeError if the libtorrent session is not yet ready.
        """
        if self.ses is None:
            raise RuntimeError("libtorrent session not ready yet - try again shortly")

        ti = self.parse_torrent(data)

        existing = self._claim(ti.info_hashes(), for_preview=False)
        if existing is not None:
            self._restore_own_trackers(existing, ti)
            return existing

        real_name = self._unique_store_name(ti.name() or os.path.splitext(filename)[0] or "unnamed_torrent")
        total_size = ti.total_size()
        logger.info(f"Torrent file → '{real_name}' ({total_size:,} bytes)")

        params = lt.add_torrent_params()
        params.ti = ti
        params.save_path = DOWNLOAD_DIR_INCOMPLETE
        handle = self._add_torrent(params)

        for tracker in _extra_trackers_for(ti):
            handle.add_tracker({'url': tracker})
        handle.force_reannounce()

        self.store.add(real_name, '', total_size, handle)
        self.store.update(real_name, save_path=DOWNLOAD_DIR_INCOMPLETE)
        threading.Thread(
            target=self._monitor_download,
            args=(real_name, handle, total_size),
            daemon=True,
            name=f"dl-{real_name[:24]}",
        ).start()
        return real_name

    def _link_get(self, url: str):
        """GET a .torrent link (no redirects followed) without leaking the real IP:
        public hosts go through the VPN, LAN hosts (Jackett) direct, and nothing
        is fetched over the real connection while the kill switch holds. See
        vpn_guard.link_session."""
        kill_switch = bool(load_config().get('vpn_required', False))
        session = _link_session(url, self.vpn_ip, kill_switch)
        return session.get(url, timeout=30, allow_redirects=False)

    def add_torrent_url(self, url: str) -> str:
        """Fetch a .torrent link (a Jackett proxy download URL) and add it.

        Returns the torrent name. Raises on any failure, so a caller such as
        the Auto-DL poller knows the release was NOT added.
        """
        # Do NOT auto-follow redirects: Jackett proxy links commonly 302 to a
        # magnet: URI, which requests cannot fetch (no adapter for magnet:) and
        # would silently fail. Follow http(s) hops manually; hand magnet: to add_magnet.
        trusted = _indexer_trusted_hosts()
        _ensure_safe_fetch_url(url, trusted)
        resp = self._link_get(url)
        hops = 0
        while resp.is_redirect and hops < 6:
            loc = resp.headers.get('Location', '')
            if loc.startswith('magnet:'):
                return self.add_magnet(loc)
            _ensure_safe_fetch_url(loc, trusted)
            resp = self._link_get(loc)
            hops += 1
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code} fetching the torrent link")
        data = resp.content
        if data[:7] == b'magnet:':
            return self.add_magnet(data.decode('utf-8', 'ignore').strip())
        fname = url.split('/')[-1].split('?')[0] or 'download.torrent'
        if not fname.lower().endswith('.torrent'):
            fname += '.torrent'
        return self.add_torrent_file(data, fname)

    # ── Add-torrent preview (metadata + file picker before committing) ─────────
    #
    # Powers the Search-tab "double-click a result" dialog: the torrent is
    # added paused and marked hidden, so it never shows up in the Transfers
    # list or gets persisted across a restart, but the frontend can still
    # poll it by name and call the existing files endpoints against it to
    # show real size/file-list metadata and let the user pick what to grab.
    # commit_preview() turns it into a real transfer; DELETE (same endpoint
    # as any other transfer) discards it with nothing ever downloaded.

    # ── qBittorrent import ────────────────────────────────────────────────────

    def known_hashes(self) -> set:
        """Info-hashes (v1, and truncated v2) of every torrent Hydra has."""
        out = set()
        for handle in self.store.handle_map():
            try:
                ih = handle.info_hashes()
                if ih.has_v1():
                    out.add(str(ih.v1))
                if ih.has_v2():
                    out.add(str(ih.v2)[:40])
            except Exception:
                pass
        return out

    _IMPORT_CHUNK = 500

    def import_qbit(self, items, progress=None, start_paused: bool = False) -> dict:
        """Take over torrents read from qBittorrent (qbit_import.scan): no
        re-download and no hash check. Complete torrents seed straight away;
        complete ones whose files are not where qBittorrent had them come in
        as failed seeds (fix the path, then recheck); incomplete ones carry on
        downloading, or stay paused if they were paused. Their resume data is
        written to disk before anything is added, so a crash can't lose them."""
        import qbit_import as qi
        new_entries, names = {}, []
        counts = {'seeding': 0, 'downloading': 0, 'paused': 0, 'files_missing': 0, 'no_metadata': 0}
        now = time.time()
        for item in items:
            if item.problem or item.duplicate:
                continue
            name = self._unique_store_name(item.name)
            host = next((h for h in (_tracker_host(u) for u in item.trackers)
                         if h and h not in _PUBLIC_TRACKER_HOSTS), '')
            fields = dict(save_path=item.save_path, total_uploaded=item.uploaded,
                          start_time=float(item.added_time or now), tracker_host=host,
                          is_private=item.private, imported_from='qBittorrent',
                          qbit_category=item.category, qbit_tags=list(item.tags))
            if item.torrent is None:
                # qBittorrent never got its metadata: bring it in as a magnet,
                # paused (the user can resume it to try again).
                magnet = (f"magnet:?xt=urn:btih:{item.hashes[0]}&dn={urllib.parse.quote(name)}"
                          + ''.join('&tr=' + urllib.parse.quote(t, safe='') for t in item.trackers))
                self.store.add(name, magnet, 0, None)
                self.store.update(name, status='Paused', paused=True, intended_pause=True, **fields)
                counts['no_metadata'] += 1
                continue
            ti = lt.torrent_info(item.torrent)
            paused = item.paused or start_paused
            new_entries[name] = {
                'resume': qi.resume_for_hydra(item, paused=paused),
                'metadata': lt.bencode({b'info': lt.bdecode(bytes(ti.info_section()))}),
            }
            size = ti.total_size()
            fields['ratio'] = item.uploaded / size if size else 0.0
            if item.complete:
                fields['completed_at'] = float(item.completed_time) if item.completed_time else 0.0
                fields['progress'] = 100.0
                if item.files_ok is False:
                    fields.update(status='Failed', paused=True,
                                  error=f"files not found where qBittorrent had them ({item.missing}): "
                                        f"put them back or fix the path, then recheck")
                    counts['files_missing'] += 1
                else:
                    fields.update(status='Seeding', intended_pause=paused, paused=paused)
                    counts['paused' if paused else 'seeding'] += 1
            else:
                fields.update(status='Paused' if paused else 'Downloading', intended_pause=paused, paused=paused)
                counts['paused' if paused else 'downloading'] += 1
            self.store.add(name, '', size, None)
            self.store.update(name, **fields)
            names.append(name)
        self._merge_resume_entries(new_entries)
        for start in range(0, len(names), self._IMPORT_CHUNK):
            chunk = names[start:start + self._IMPORT_CHUNK]
            self._resume_persisted(names=chunk, resume_data=new_entries)
            if progress:
                progress(min(start + len(chunk), len(names)), len(names))
        counts['imported'] = len(names) + counts['no_metadata']
        logger.info(f"qBittorrent import: {counts}")
        return counts

    def _merge_resume_entries(self, entries: dict) -> None:
        """Add resume data for new transfers to resume_data.json now."""
        if not entries:
            return
        with self._resume_lock:
            encoded = {}
            if os.path.exists(_RESUME_DATA_PATH):
                try:
                    with open(_RESUME_DATA_PATH, 'r', encoding='utf-8') as f:
                        encoded = json.load(f)
                except Exception:
                    encoded = {}
            encoded.update({n: {k: base64.b64encode(v).decode('ascii') for k, v in e.items()}
                            for n, e in entries.items()})
            atomic_file.write_json(_RESUME_DATA_PATH, encoded)

    def _unique_store_name(self, base: str) -> str:
        name = base
        n = 2
        while self.store.get(name) is not None:
            name = f"{base} ({n})"
            n += 1
        return name

    def preview_magnet(self, magnet_uri: str, save_path: Optional[str] = None) -> str:
        if self.ses is None:
            raise RuntimeError("libtorrent session not ready yet - try again shortly")
        if save_path is None:
            save_path = DOWNLOAD_DIR_INCOMPLETE

        # handle.pause() called right after add used to be relied on to
        # keep a preview from downloading real data, but it doesn't
        # reliably hold - the torrent isn't fully registered in the
        # session yet at that exact call, and once metadata arrives
        # auto_managed silently overrides the pause and downloading
        # starts anyway (confirmed live: real file bytes on disk within
        # seconds of opening a preview, before ever clicking commit).
        # default_dont_download is the correct tool for this: peers
        # still connect and metadata still exchanges normally (fast -
        # it's a small handshake, not the file itself), but every file's
        # priority defaults to 0 so the piece picker never requests
        # actual data. commit_preview is what turns real priorities on.
        params = _magnet_params(magnet_uri)
        self._claim(params.info_hashes, for_preview=True)
        params.save_path = save_path
        params.storage_mode = lt.storage_mode_t(2)
        params.flags = (params.flags
                         | lt.torrent_flags.default_dont_download) & ~lt.torrent_flags.paused
        # Hydra's own supplemental tracker list (_TRACKERS) used to only
        # get added in commit_preview(), *after* metadata had already
        # arrived - meaning the slowest part of a magnet-only add (the
        # "Retrieving metadata..." spinner, which needs to find and
        # connect to a real peer holding the full torrent) ran on
        # whichever trackers happened to be embedded in that specific
        # magnet plus DHT alone, missing the exact reliability net this
        # list exists for. _magnet_params() puts it on params before
        # add_torrent(), so the initial announce already includes it (except
        # for a magnet that looks private).
        handle = self._add_torrent(params)

        import urllib.parse
        parsed = urllib.parse.parse_qs(urllib.parse.urlparse(magnet_uri).query)
        placeholder = self._unique_store_name(
            parsed.get('dn', [''])[0]
            or parsed.get('xt', [''])[0].split(':')[-1][:16]
            or 'unknown_torrent'
        )

        self.store.add(placeholder, magnet_uri, 0, handle)
        self.store.update(placeholder, hidden=True, paused=True,
                           status='Fetching metadata...', save_path=save_path)
        logger.info(f"Preview '{placeholder}' → fetching metadata...")

        def _wait() -> None:
            start = time.time()
            while True:
                try:
                    if handle.has_metadata():
                        break
                except RuntimeError:
                    return  # preview discarded: its handle is gone
                if self.store.get(placeholder) is None:
                    return  # cancelled while waiting
                if time.time() - start > 90:
                    self.store.update(placeholder, status='Metadata timeout',
                                       error='No peers responded')
                    return
                time.sleep(0.5)
            if self.store.get(placeholder) is None:
                return  # cancelled right as metadata arrived
            ti = handle.get_torrent_info()
            self.store.update(placeholder, size=ti.total_size(), status='Metadata ready')
            logger.info(f"Preview '{placeholder}' metadata ready ({ti.total_size():,} bytes)")

        threading.Thread(target=_wait, daemon=True, name=f"preview-{placeholder[:24]}").start()
        return placeholder

    def preview_torrent_url(self, url: str, save_path: Optional[str] = None) -> str:
        trusted = _indexer_trusted_hosts()
        _ensure_safe_fetch_url(url, trusted)
        resp = self._link_get(url)
        hops = 0
        while resp.is_redirect and hops < 6:
            loc = resp.headers.get('Location', '')
            if loc.startswith('magnet:'):
                return self.preview_magnet(loc, save_path)
            _ensure_safe_fetch_url(loc, trusted)
            resp = self._link_get(loc)
            hops += 1
        if resp.status_code != 200:
            raise RuntimeError(f"Failed to fetch torrent URL: HTTP {resp.status_code}")

        data = resp.content
        if data[:7] == b'magnet:':
            return self.preview_magnet(data.decode('utf-8', 'ignore').strip(), save_path)

        if self.ses is None:
            raise RuntimeError("libtorrent session not ready yet - try again shortly")
        try:
            ti = lt.torrent_info(data)
        except Exception:
            ti = lt.torrent_info(lt.bdecode(data))

        if save_path is None:
            save_path = DOWNLOAD_DIR_INCOMPLETE

        self._claim(ti.info_hashes(), for_preview=True)

        params = lt.add_torrent_params()
        params.ti = ti
        params.save_path = save_path
        params.storage_mode = lt.storage_mode_t(2)
        # See preview_magnet's comment - pause() after add doesn't reliably
        # hold, default_dont_download is what actually prevents real data
        # from downloading during preview.
        params.flags = (lt.torrent_flags.default_flags
                         | lt.torrent_flags.default_dont_download) & ~lt.torrent_flags.paused
        handle = self._add_torrent(params)

        real_name = self._unique_store_name(ti.name() or "unnamed_torrent")
        self.store.add(real_name, None, ti.total_size(), handle)
        self.store.update(real_name, hidden=True, paused=True,
                           status='Metadata ready', save_path=save_path)
        logger.info(f"Preview '{real_name}' metadata ready from URL ({ti.total_size():,} bytes)")
        return real_name

    def commit_preview(self, name: str, save_path: Optional[str] = None,
                        auto_organize: Optional[bool] = None) -> str:
        """Turn a previewed (hidden, paused) torrent into a real, visible,
        downloading transfer. File priorities are expected to already be
        set via POST /transfers/{name}/files before this is called."""
        entry = self.store.get(name)
        if entry is None:
            raise KeyError(name)
        handle = entry.get('handle')
        if handle is None or not handle.has_metadata():
            raise RuntimeError("metadata not ready yet")

        # Every file sits at priority 0 for the whole preview (that's
        # what stops real data downloading before commit - see
        # preview_magnet). The frontend syncs the user's actual file
        # selection here via POST /files right before calling this, but
        # that's a separate call this one shouldn't have to trust blindly
        # - if it was skipped, or never happened for any reason, every
        # file staying at 0 would otherwise make libtorrent consider
        # this "instantly finished" with nothing ever downloaded,
        # silently. If literally nothing was ever explicitly set (the
        # common case - most people never touch file selection), default
        # to downloading everything instead.
        #
        # This checks our own file_priorities_set flag rather than
        # re-reading handle.file_priorities() back from libtorrent -
        # prioritize_files() is a fire-and-forget async call into the
        # session engine, and re-querying it here used to race in
        # practice: the frontend's /files call would return successfully,
        # but libtorrent hadn't necessarily applied the change internally
        # yet by the time this ran a moment later, so it looked
        # indistinguishable from "nothing was ever set" and silently
        # turned every file back on - confirmed live, a user's real file
        # exclusions got overridden this way. Our own flag update is
        # synchronous and race-free; libtorrent's isn't.
        if not entry.get('file_priorities_set'):
            try:
                priorities = list(handle.file_priorities())
                if priorities and not any(priorities):
                    handle.prioritize_files([1] * len(priorities))
            except Exception:
                pass

        if save_path and save_path != entry.get('save_path'):
            try:
                handle.move_storage(save_path)
                # Recorded so a restart without usable resume data re-adds the
                # torrent where it really is, not in the default folder.
                self.store.update(name, save_path=save_path)
            except Exception as e:
                logger.warning(f"move_storage failed for '{name}': {e}")

        ti = handle.get_torrent_info()
        real_name = ti.name() or name
        total_size = ti.total_size()

        _settle_extra_trackers(handle, ti)
        handle.force_reannounce()

        if real_name != name:
            real_name = self._unique_store_name(real_name) if self.store.get(real_name) else real_name
            self.store.rename(name, real_name)

        vpn_required = load_config().get('vpn_required', False)
        if vpn_required and not self.vpn_ip:
            handle.pause()
            self.store.update(real_name, hidden=False, size=total_size,
                               vpn_paused=True, paused=True, status='Waiting for VPN',
                               auto_organize=auto_organize)
            logger.info(f"Committed preview '{real_name}' - paused, kill switch on, no VPN")
        else:
            handle.resume()
            self.store.update(real_name, hidden=False, size=total_size,
                               paused=False, status='Downloading',
                               auto_organize=auto_organize)
            logger.info(f"Committed preview → downloading '{real_name}'")

        threading.Thread(
            target=self._monitor_download,
            args=(real_name, handle, total_size),
            daemon=True,
            name=f"dl-{real_name[:24]}",
        ).start()
        return real_name

    # ── Download monitor ──────────────────────────────────────────────────────

    # A download that has gained nothing for _STUCK_AFTER seconds is checked
    # (every _STUCK_CHECK_EVERY) for files nobody has. Stuck for _FINISH_AFTER
    # more, it finishes without them, if what it came for is complete.
    _STUCK_AFTER = 600
    _STUCK_CHECK_EVERY = 60
    _FINISH_AFTER = 1800
    _NET_QUIET = 120

    def _net_quiet_at(self) -> float:
        """The last time (monotonic) nothing at all came in from the internet
        for _NET_QUIET seconds: no data, no DHT, no tracker replies. With the
        connection down every torrent looks stuck, and none may be finished
        without files just because of that."""
        now = time.monotonic()
        with self._net_lock:
            if now - self._net_seen_at >= 30:
                self._net_seen_at = now
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter('ignore', DeprecationWarning)
                        st = self.ses.status()
                    got = (int(st.total_download) + int(st.total_dht_download)
                           + int(st.total_tracker_download))
                except Exception:
                    got = None
                if got is not None and got != self._net_bytes:
                    self._net_bytes, self._net_moved_at = got, now
                elif now - self._net_moved_at >= self._NET_QUIET:
                    self._net_quiet = now
            return self._net_quiet

    _PROBE_GAP = 1.0
    # Not shorter: the Archive's main address took over 8 seconds to answer
    # at the start of a 20 audiobook test, and 18 of the 20 probes timed out.
    _PROBE_TIMEOUT = 20
    # Threads per kind of web seed work. Probes are one tiny request per web
    # seed, and wait on slow servers: one at a time, 20 Archive audiobooks
    # added together took 5 minutes to all be followed, with each one
    # finishing seconds after its turn. Fetches move real data: one at a time.
    _WEB_WORKERS = {'probe': 4, 'fetch': 1}

    def _queue_web_seed_probe(self, name: str, handle, file_path: str) -> None:
        self._queue_web_job(name, self._probe_web_seeds, (name, handle, file_path), kind='probe')

    def _queue_web_job(self, name: str, fn, args, kind: str = 'fetch') -> None:
        """Web seed work runs on a few threads (_WEB_WORKERS), so a big
        library never floods a server."""
        q = self._web_queues[kind]
        q.put((name, fn, args))
        with self._probe_lock:
            alive = [t for t in self._web_threads[kind] if t.is_alive()]
            if len(alive) < self._WEB_WORKERS[kind]:
                t = threading.Thread(target=self._probe_loop, args=(q,), daemon=True, name=f"webseeds-{kind}")
                t.start()
                alive.append(t)
            self._web_threads[kind] = alive

    def _probe_loop(self, q: queue.Queue) -> None:
        while not self._stopping.is_set():
            try:
                job = q.get(timeout=5)
            except queue.Empty:
                continue
            name, fn, args = job
            try:
                fn(*args)
            except Exception as e:
                logger.debug(f"Web seed work failed for '{name}': {e}")

    def _probe_web_seeds(self, name: str, handle, file_path: str) -> list:
        """Follow a stuck download's web seeds to where they redirect, and use
        those addresses directly. Returns the web seeds added.

        libtorrent follows a web seed's redirect for one file only. When a
        piece spans several files, as small files do, no single address then
        has the whole piece and it never downloads. The Internet Archive
        redirects every file of every torrent to the server storing it: 589
        audiobooks on the seedbox stopped at 72 to 99% with the Archive
        serving every missing byte. Given the server directly, the sample
        finished in 24 seconds.

        Every web seed is followed, not just the first: the Archive keeps an
        item on two servers, and one of them answered a request for one of
        the sample's files without a length, which libtorrent refuses. With
        both, each piece comes from whichever serves it.

        One request per web seed, asking for one byte, through the VPN like
        a .torrent link (refused if the VPN is down and the kill switch is
        on), one probe at a time so a big library doesn't flood the server."""
        try:
            seeds = list(handle.url_seeds())
        except Exception:
            return []
        bases = [u for u in seeds if u.startswith(('http://', 'https://')) and u.endswith('/')]
        added = []
        kill_switch = bool(load_config().get('vpn_required', False))
        todo = [(base, 1) for base in bases[:4]]
        while todo:
            base, attempt = todo.pop(0)
            url = base + urllib.parse.quote(file_path.replace('\\', '/'))
            try:
                status, url, _ = self._web_get(url, 0, 1, kill_switch, read=False,
                                               timeout=self._PROBE_TIMEOUT)
            except VPNRequiredError:
                return added
            except Exception as e:
                # A server busy right now gets a second try after the others:
                # one missed probe leaves libtorrent stalled on that web seed.
                if attempt < 2:
                    todo.append((base, attempt + 1))
                else:
                    logger.info(f"'{name}': web seed {base} could not be checked: {e}")
                continue
            finally:
                time.sleep(self._PROBE_GAP)
            if not 200 <= status < 300:
                continue
            direct = _direct_web_seed(base, file_path, url)
            if direct and direct not in seeds and direct not in added:
                try:
                    handle.add_url_seed(direct)
                except Exception as e:
                    logger.debug(f"Could not add web seed {direct} to '{name}': {e}")
                    continue
                added.append(direct)
                logger.info(f"'{name}': web seed {base} redirects each file, so downloading from {direct} directly")
        return added

    def _web_get(self, url: str, offset: int, size: int, kill_switch: bool, read: bool = True,
                 whole_max: int = 0, timeout: float = 20):
        """GET bytes offset..offset+size-1 of url, following redirects by hand
        so each hop is checked like a .torrent link (no private addresses),
        through the VPN (VPNRequiredError if it is down and the kill switch
        is on). Returns (status, final url, the bytes or None).

        A server that ignores the range and sends the whole file (200) is
        accepted when the file is at most whole_max bytes: the Internet
        Archive's US servers answer that way for its OCR files, and with no
        length, which libtorrent refuses."""
        for _ in range(6):
            _ensure_safe_fetch_url(url, set())
            session = _link_session(url, self.vpn_ip, kill_switch)
            with session.get(url, headers={'Range': f'bytes={offset}-{offset + size - 1}'}, stream=True,
                             allow_redirects=False, timeout=timeout) as r:
                if r.is_redirect and r.headers.get('Location'):
                    url = urllib.parse.urljoin(url, r.headers['Location'])
                    continue
                if not read:
                    return r.status_code, url, None
                if r.status_code == 206:
                    if not (r.headers.get('Content-Range') or '').startswith(f'bytes {offset}-'):
                        return r.status_code, url, None
                    data = r.raw.read(size + 1, decode_content=True)
                    return r.status_code, url, (data if len(data) == size else None)
                if r.status_code == 200 and whole_max and offset + size <= whole_max:
                    got = bytearray()
                    for chunk in r.iter_content(65536):
                        got += chunk
                        if len(got) > whole_max:
                            return r.status_code, url, None
                    data = bytes(got[offset:offset + size])
                    return r.status_code, url, (data if len(data) == size else None)
                return r.status_code, url, None
        return 0, url, None

    _FETCH_MAX_BYTES = 64 * 1024 * 1024        # per run, per torrent
    _FETCH_WHOLE_FILE_MAX = 16 * 1024 * 1024   # never fetch a bigger file whole
    _FETCH_RETRY = 3600

    def _fetch_missing_pieces(self, name: str, handle) -> int:
        """Last resort for a download still stuck after its web seeds were
        followed: fetch its missing pieces from them here and hand each to
        libtorrent, which checks it against the torrent's hash before using
        it. Returns how many pieces were handed over.

        The last 17 Internet Archive audiobooks on the seedbox were stuck on
        one file each, an OCR file (_hocr.html) that the Archive's US servers
        send whole and without a length when asked for part of it. libtorrent
        refuses that answer, so every piece touching the file failed for
        good, while the bytes were right there: all of their missing pieces
        rebuilt from those servers matched the torrent's hashes.

        Only what the torrent wants and lacks, at most _FETCH_MAX_BYTES a run,
        through the VPN, and only from the torrent's own web seeds. A piece
        whose bytes don't match is dropped, never used."""
        try:
            ti = handle.torrent_file()
            fs = ti.files()
            have = list(handle.status().pieces)
            prios = list(handle.get_piece_priorities())
            seeds = [u for u in handle.url_seeds() if u.startswith(('http://', 'https://')) and u.endswith('/')]
        except Exception:
            return 0
        if not seeds or len(have) < ti.num_pieces():
            return 0
        missing = [p for p in range(ti.num_pieces()) if not have[p] and (p >= len(prios) or prios[p] > 0)]
        kill_switch = bool(load_config().get('vpn_required', False))
        fails: dict = {}
        budget = self._FETCH_MAX_BYTES
        added = 0
        for p in missing:
            size = ti.piece_size(p)
            if size > budget:
                break
            budget -= size
            buf = bytearray()
            for sl in ti.map_block(p, 0, size):
                if fs.file_flags(sl.file_index) & fs.flag_pad_file:
                    buf += bytes(sl.size)
                    continue
                url_path = urllib.parse.quote(fs.file_path(sl.file_index).replace('\\', '/'))
                data = None
                for base in seeds:
                    if fails.get(base, 0) >= 3:
                        continue
                    try:
                        _, _, data = self._web_get(base + url_path, sl.offset, sl.size, kill_switch,
                                                   whole_max=self._FETCH_WHOLE_FILE_MAX)
                    except VPNRequiredError:
                        return added
                    except Exception as e:
                        fails[base] = fails.get(base, 0) + 1
                        logger.debug(f"'{name}': piece {p} from {base}: {e}")
                    if data is not None:
                        break
                if data is None:
                    break
                buf += data
            if len(buf) != size:
                continue
            try:
                if hashlib.sha1(bytes(buf)).digest() != ti.hash_for_piece(p):
                    continue
                handle.add_piece(p, bytes(buf), 0)
            except Exception as e:
                logger.debug(f"'{name}': piece {p} not handed over: {e}")
                continue
            added += 1
        if added:
            logger.info(f"'{name}': fetched {added} missing piece(s) from its web seeds directly")
        return added

    def _rescue_from_web_seeds(self, name: str, handle, track: dict, now: float, file_path: str) -> None:
        """For a download that has gained nothing for _STUCK_AFTER: follow its
        web seeds once (_probe_web_seeds), unless that was done when it
        started (_follow_web_seeds_early), and if it is still not moving
        _STUCK_AFTER later, fetch its missing pieces from them
        (_fetch_missing_pieces), again after _FETCH_RETRY if that got
        nothing (_fetch_for_rescue). Both do nothing for a torrent without
        web seeds."""
        if not track.get('probed'):
            track['probed'] = now
            self._queue_web_seed_probe(name, handle, file_path)
            return
        if now - track['probed'] < self._STUCK_AFTER:
            return
        if not track.get('probe_reported'):
            # Say once which web seeds libtorrent still has, so a dropped one shows.
            track['probe_reported'] = True
            try:
                seeds = sorted(handle.url_seeds())
            except Exception:
                seeds = []
            if seeds:
                logger.info(f"'{name}' still not moving after its web seeds were followed; "
                            f"web seeds now: {', '.join(seeds)}")
        if now - track.get('fetched_at', float('-inf')) >= self._FETCH_RETRY:
            track['fetched_at'] = now
            self._queue_web_job(name, self._fetch_for_rescue, (name, handle, track))

    def _fetch_for_rescue(self, name: str, handle, track: dict) -> None:
        """_fetch_missing_pieces, and when it got something, don't wait
        _FETCH_RETRY for the rest: the next go is due as soon as the download
        has again gained nothing for _STUCK_AFTER. In a 24 torrent test one
        got 28 of its 53 pieces this way, then sat for an hour before the
        next go got the other 25. The hour is for servers that had nothing."""
        if self._fetch_missing_pieces(name, handle):
            track['fetched_at'] = float('-inf')

    def _follow_web_seeds_early(self, name: str, handle, track: dict, now: float) -> None:
        """Follow a download's web seeds as soon as it starts, not only once
        it has stalled: libtorrent stalls on a web seed that redirects each
        file (see _probe_web_seeds) for as long as it is left to, and the
        stall check takes _STUCK_AFTER to notice. Side by side on 20 Archive
        audiobooks, Transmission (which follows every redirect itself) had
        17 finished after 10 minutes, Hydra none, and each of Hydra's then
        finished within seconds of its probe. Once per download, and only
        when it has web seeds."""
        try:
            ti = handle.torrent_file()
            if ti is None:
                return                      # no metadata yet: try again next pass
            track['early'] = True
            if not any(u.startswith(('http://', 'https://')) and u.endswith('/')
                       for u in handle.url_seeds()):
                return
            fs = ti.files()
            prios = list(handle.get_file_priorities())
            wanted = [i for i in range(fs.num_files())
                      if fs.file_size(i) > 0 and not fs.file_flags(i) & fs.flag_pad_file
                      and (i >= len(prios) or prios[i] > 0)]
            # The biggest, not the first: the Archive serves a tiny text file
            # itself and redirects the big ones, so following a subtitle file
            # found nothing, and that download took 76 minutes.
            path = fs.file_path(max(wanted, key=fs.file_size)) if wanted else None
        except Exception as e:
            logger.debug(f"Web seeds of '{name}' not followed early: {e}")
            return
        if path and not track.get('probed'):
            track['probed'] = now
            self._queue_web_seed_probe(name, handle, path)

    def _check_stuck(self, name: str, handle, s, track: dict) -> bool:
        """Mark a download that can't finish because nobody has some of its
        files ('stuck' = how many files), and once it has been stuck for
        _FINISH_AFTER, finish it without those files when they are only
        extras: every file it came for (video, audio, book; not a sample) is
        complete. True when files were just skipped: libtorrent then reports
        it finished and the monitor takes it from there like any other
        finished download.

        Only extras, never "at least one real file is done": that first rule
        finished 212 audiobooks on the seedbox, and 202 of them were missing
        chapters (one had 2 of 102)."""
        now = time.monotonic()
        if not track.get('early'):
            self._follow_web_seeds_early(name, handle, track, now)

        def _unstick():
            if track['stuck_since'] is not None or (self.store.get(name) or {}).get('stuck'):
                track['stuck_since'] = None
                self.store.update(name, stuck=None)

        if s.total_done > track['best']:
            track['best'], track['gain_at'] = s.total_done, now
            _unstick()
            return False
        if now - track['gain_at'] < self._STUCK_AFTER or now - track['checked_at'] < self._STUCK_CHECK_EVERY:
            return False
        track['checked_at'] = now
        try:
            ti = handle.torrent_file()
            fs = ti.files()
            n = fs.num_files()
            prios = list(handle.get_file_priorities())
            prios += [1] * (n - len(prios))
            avail = _delivering_availability(handle.get_peer_info(), ti.num_pieces())
            have = list(s.pieces)
            if len(have) < ti.num_pieces() or len(avail) < ti.num_pieces():
                return False
            files = []
            for i in range(n):
                size = fs.file_size(i)
                if size <= 0 or fs.file_flags(i) & fs.flag_pad_file:
                    continue
                files.append((i, fs.file_path(i), size, prios[i],
                              ti.map_file(i, 0, 1).piece, ti.map_file(i, size - 1, 1).piece))
        except Exception as e:
            logger.debug(f"Stuck check skipped for '{name}': {e}")
            return False

        dead, waiting, done = _stuck_files(files, have, avail)
        paths = {f[0]: f[1] for f in files}
        # Web seeds get followed, then the missing pieces fetched, for any
        # download that has gained nothing for _STUCK_AFTER: also when every
        # missing piece looks available. A web seed that stays connected
        # counts as having every piece, though it may never deliver one:
        # 3 Archive audiobooks on the seedbox sat at 99% that way, never
        # labelled stuck, so never rescued.
        if dead or waiting:
            biggest = max(dead + waiting, key=fs.file_size)     # see _follow_web_seeds_early
            self._rescue_from_web_seeds(name, handle, track, now, paths[biggest])
        if not dead:
            _unstick()
            return False
        if track['stuck_since'] is None:
            track['stuck_since'] = now
            logger.info(f"'{name}' is stuck: no one has the rest of {len(dead)} file(s)")
        if (self.store.get(name) or {}).get('stuck') != len(dead):
            self.store.update(name, stuck=len(dead))

        if (waiting
                or now - track['stuck_since'] < self._FINISH_AFTER
                or self._net_quiet_at() >= track['stuck_since']
                or any(_is_keeper(paths[i]) for i in dead)
                or not any(_is_keeper(paths[i]) for i in done)):
            return False
        for i in dead:
            prios[i] = 0
        try:
            handle.prioritize_files(prios)
        except Exception as e:
            logger.warning(f"Could not skip the missing files of '{name}': {e}")
            return False
        skipped = sorted(set((self.store.get(name) or {}).get('skipped_files') or []) | set(dead))
        self.store.update(name, skipped_files=skipped, stuck=None)
        track['stuck_since'] = None
        logger.info(f"'{name}': finishing without {len(dead)} file(s) no one has: "
                    + ", ".join(os.path.basename(paths[i]) for i in dead[:5])
                    + (" ..." if len(dead) > 5 else ""))
        return True

    def _monitor_download(self, name: str, handle, total_size: int) -> None:
        """2-second poll loop - updates store stats, detects completion."""
        _state_map = {
            0: 'Queued', 1: 'Checking', 2: 'DL Metadata',
            3: 'Downloading', 4: 'Finished', 5: 'Seeding',
            6: 'Allocating', 7: 'Resuming',
        }

        first_pass = True
        # Uploads while downloading count too (on 1.5.0 they were never
        # recorded: 91 downloading torrents uploading on the seedbox, all at 0).
        t0 = self.store.get(name) or {}
        up_total, up_last = int(t0.get('total_uploaded') or 0), 0
        stuck_track = {'best': 0, 'gain_at': time.monotonic(),
                       'checked_at': float('-inf'), 'stuck_since': None}
        if t0.get('stuck'):
            self.store.update(name, stuck=None)    # from before a restart
        while True:
            t = self.store.get(name)
            if t is None:
                break

            try:
                s = handle.status()
            except Exception as e:
                logger.error(f"Handle error for '{name}': {e}")
                self.store.update(name, status='Failed', error=str(e))
                break

            if s.error:
                err_msg = str(s.error)
                logger.error(f"Torrent error for '{name}': {err_msg}")
                self.store.update(name, status='Failed', error=err_msg)
                try:
                    self.ses.remove_torrent(handle)
                except Exception:
                    pass
                break

            # A magnet added while the kill switch was holding everything
            # (or restored after a restart that interrupted its metadata fetch)
            # starts being monitored before its metadata exists, under a
            # placeholder name and with size 0. Nothing ever filled those in:
            # the row kept the placeholder name and "0 B" for good, finished
            # with bytes_done 0, and its seed ratio (uploaded / size) stayed 0
            # so the seed-ratio limit never removed it.
            if not total_size and s.has_metadata:
                try:
                    ti = handle.torrent_file()
                    # Restored magnets and ones added while the kill switch held
                    # everything get their trackers settled here: public list
                    # off if private, on (and DHT allowed) if public.
                    _settle_extra_trackers(handle, ti)
                    total_size = ti.total_size()
                    self.store.update(name, size=total_size)
                    real_name = ti.name()
                    if real_name and real_name != name and self.store.get(real_name) is None:
                        self.store.rename(name, real_name)
                        logger.info(f"Metadata arrived for '{name}' → '{real_name}' ({total_size:,} bytes)")
                        name = real_name
                except Exception as e:
                    logger.warning(f"Could not read metadata for '{name}': {e}")

            # Honour intended pause
            if t.get('intended_pause', False):
                if not s.paused:
                    handle.pause()
                self.store.update(name,
                    status='Paused', paused=True,
                    speed_down=0.0, speed_up=0.0, eta='Paused',
                    num_pieces=s.num_pieces,
                )
                stuck_track['gain_at'] = time.monotonic()   # the wait starts again on resume
                time.sleep(2)
                continue
            else:
                if s.paused and not t.get('vpn_paused', False):
                    handle.resume()
                elif t.get('vpn_paused', False) and not s.paused:
                    # libtorrent's auto-manager can quietly un-pause an
                    # auto-managed torrent (seen live, about 5s into a VPN
                    # drop: paused=False while vpn_paused=True). Nothing could
                    # leave the machine anyway, because the session is bound
                    # to loopback, but a transfer that says "paused" should be.
                    handle.pause()

            # Stats
            up_total, up_last = _add_upload(up_total, up_last, int(getattr(s, "total_upload", 0) or 0))
            current_time = time.time()
            prev_bytes = t.get('prev_bytes', 0)
            prev_time = t.get('prev_time', current_time)
            delta_bytes = s.total_done - prev_bytes
            delta_time = current_time - prev_time
            # A too-small delta_time turns even a modest delta_bytes into a
            # physically-impossible speed reading - confirmed live: spikes
            # of 100+ MB/s from a swarm whose real peers never individually
            # exceeded a few KB/s. Below this floor, just keep reporting
            # the last known speed instead of computing a fresh, spurious
            # one from an interval too short to mean anything.
            if delta_time >= 0.5:
                speed_down = delta_bytes / delta_time
            else:
                speed_down = t.get('speed_down', 0.0)
            # A paused torrent moves nothing. Both numbers above look back a
            # few seconds (libtorrent's rate is an average), so right after
            # the kill switch they still showed traffic from before the cut:
            # MB/s on a torrent saying "vpn paused" with 0 peers, which reads
            # as a leak.
            paused_now = bool(s.paused or t.get('vpn_paused'))
            if paused_now:
                speed_down = 0.0

            eta = 'N/A'
            if speed_down > 0 and total_size > s.total_done:
                eta_sec = (total_size - s.total_done) / speed_down
                eta = f"{int(eta_sec // 60)}m {int(eta_sec % 60)}s"

            progress = s.progress * 100

            # A single source of truth for "is this genuinely finished",
            # shared by the status field below AND the completion branch
            # right after it - these used to be two separately-computed
            # conditions, and only the completion branch got guarded
            # against a transient early is_finished/is_seeding reading
            # (see the note below). The plain per-loop status write here
            # had no such guard at all, so it kept setting status=
            # 'Seeding' - and pushing that over the websocket - on any
            # iteration where the raw flags blipped true, even on a
            # torrent the completion branch correctly declined to treat
            # as done. Confirmed live: a real, healthily-downloading
            # torrent (3m50s real duration) showed a "✓ finished" line in
            # the activity log and fired the completion toast within
            # seconds of being added, then kept downloading normally for
            # real afterward - status flipped to 'Seeding' for one
            # transient poll, got pushed to the frontend, and the
            # frontend has no way to know a status it was told was true
            # wasn't. Never trust this on the very first pass either:
            # commit_preview()'s own fallback prioritize_files() call is
            # itself fire-and-forget async into libtorrent and may not
            # have landed yet, and real pre-existing data can also
            # legitimately read total_done==0 while the on-disk recheck
            # is still running.
            genuinely_done = (
                (s.progress >= 1.0 or s.is_seeding or s.is_finished)
                and not first_pass
                and s.total_done > 0
            )
            status = 'Seeding' if genuinely_done else _state_map.get(s.state, 'Unknown')
            if not genuinely_done and status in ('Finished', 'Seeding'):
                # libtorrent's own 'finished'/'seeding' state has the same
                # early blip as the flags above: right after a preview is
                # committed every file is still at priority 0, so the state
                # reads 'finished' for a moment. Echoed as-is it put a false
                # "finished" line in the activity log (seen live: logged at
                # the second of adding, the real finish came 30s later).
                status = 'Downloading'

            self.store.update(name,
                bytes_done=s.total_done,
                progress=progress,
                speed_down=speed_down,
                speed_up=0.0 if paused_now else float(s.upload_rate),
                eta=eta,
                peers=s.num_peers,
                seeds=s.num_seeds,
                num_pieces=s.num_pieces,
                status=status,
                paused=bool(s.paused),
                prev_bytes=s.total_done,
                prev_time=current_time,
                total_uploaded=up_total,
            )
            self._upload_seen[name] = up_last

            if (status == 'Downloading' and s.state == lt.torrent_status.downloading
                    and not s.paused and not t.get('vpn_paused')):
                self._check_stuck(name, handle, s, stuck_track)
            else:
                stuck_track['gain_at'] = time.monotonic()

            if (s.progress >= 1.0 or s.is_seeding or s.is_finished) and not first_pass:
                # libtorrent's is_finished/is_seeding are true whenever
                # nothing is left that's wanted - that includes the
                # degenerate case where every file ended up at priority 0
                # (e.g. file_priorities_set got flipped true - see
                # set_file_priorities - without any file actually landing
                # on a nonzero priority). Confirmed live: a fresh torrent
                # with real peers and real metadata "completed" in
                # milliseconds with s.total_done at 0 and every entry in
                # s.pieces false, because nothing was ever actually
                # selected to download and libtorrent correctly considers
                # that finished. Trusting is_finished alone there turned
                # "nothing was downloaded" into a lying "100% complete" -
                # total_done is part of the same status() snapshot every
                # other decision in this loop already trusts (no extra,
                # separately-racy libtorrent call needed), and a torrent
                # that's genuinely finished always has total_done > 0.
                # (Equivalent to "not genuinely_done" - written out here
                # since we're already inside the first_pass-gated branch.)
                if not genuinely_done:
                    logger.error(f"'{name}' reported finished with zero files selected - nothing was downloaded")
                    self.store.update(
                        name, status='Failed',
                        error='No files were selected for download',
                    )
                    try:
                        self.ses.remove_torrent(handle)
                    except Exception:
                        pass
                    break

                logger.info(f"Download complete: '{name}'")
                # bytes_done/speed_down are only ever written by the loop
                # above (from a real handle.status() snapshot each pass) -
                # _monitor_seeding(), which takes over right after this,
                # never touches them at all (see its own update calls -
                # upload stats only). Left alone, they freeze forever at
                # whatever they happened to read on this exact final
                # iteration - confirmed live: a completed, actively-
                # seeding torrent kept showing "100% progress" next to a
                # bytes_done reading far below the real file size, because
                # s.total_done can genuinely lag s.progress/is_seeding by
                # a beat inside libtorrent's own status update cycle, and
                # nothing ever corrected it afterward. The torrent is
                # complete at this point by definition, so bytes_done and
                # speed_down have exactly one correct value each now.
                # stuck=None: the last pieces can arrive in the same poll that
                # finds it complete, and the stuck check only runs while it
                # is still downloading, so nothing else would clear it.
                finished_fields = dict(status='Seeding', progress=100.0, eta='Seeding',
                                       bytes_done=total_size, speed_down=0.0, stuck=None)
                # A paused seed that is resumed comes through here again:
                # keep when it really finished, or it would move back to
                # Transfers for a day.
                before = self.store.get(name) or {}
                if before.get('completed_at') is None:
                    finished_fields['completed_at'] = time.time()
                # Brought over from qBittorrent, finished: the user put those
                # files where they are. Resuming one after a restart comes
                # through here, and moved them to the Plex folders.
                old_files = bool(before.get('imported_from')) and before.get('completed_at') is not None
                self.store.update(name, **finished_fields)
                # Record "all pieces verified" now, not at the next clean exit:
                # after a crash the older resume data would bring this torrent
                # back as seeding only the pieces it had back then.
                threading.Thread(target=self._save_resume_data, daemon=True,
                                 name=f"resume-{name[:20]}").start()
                if not old_files:
                    threading.Thread(
                        target=self._post_download,
                        args=(name, handle),
                        daemon=True,
                        name=f"plex-{name[:20]}",
                    ).start()
                self._monitor_seeding(name, handle)
                break

            first_pass = False
            time.sleep(2)

    # ── Post-download Plex move ───────────────────────────────────────────────

    def _post_download(self, name: str, handle) -> None:
        """Move completed files to Plex/media folders when auto-move is enabled.

        Video files: classified and moved into the real Plex/Jellyfin
        library (or the general-downloads fallback if no library is
        configured/reachable), same as always. Subtitles: paired by
        filename to whichever video they belong to (allowing an optional
        trailing '.'-separated language code, e.g. "movie.en.srt") and
        moved alongside it, wherever that video actually ended up - so
        Plex can pick them up as an external subtitle track. Everything
        else (cover art, NFOs, samples, release-group promo images) is
        deliberately left where it is, in the incomplete folder - it was
        never real media, and libtorrent's own delete-on-remove already
        cleans it up correctly from there without Hydra needing to track
        a second copy of its location.
        """
        cfg = load_config()
        # Per-transfer override (set at commit time, e.g. from the Save At
        # dialog) beats the global setting - a user who explicitly chose a
        # custom folder for this one download means it, and shouldn't have
        # the video silently relocated into Plex/Jellyfin out from under
        # them anyway. None (never set, or explicitly "use the default")
        # falls through to the global auto_move_to_plex toggle as before.
        entry = self.store.get(name) or {}
        auto_organize = entry.get('auto_organize')
        if auto_organize is None:
            auto_organize = cfg.get('auto_move_to_plex', True)
        if not auto_organize:
            return

        try:
            ti = handle.get_torrent_info()
            files = ti.files()
        except Exception as e:
            logger.error(f"Cannot get torrent info for Plex move of '{name}': {e}")
            return

        # media_organizer moves files with a plain filesystem move, not
        # handle.move_storage() - libtorrent's own bookkeeping still
        # thinks everything lives at the original download path, so its
        # delete_files flag becomes a no-op against the real (moved)
        # location. Tracking the exact destination of every file we move
        # is what lets remove()'s delete-files path actually clean up
        # for real, instead of reporting success while quietly leaving
        # the media behind.
        moved_files = list(entry.get('moved_files') or [])
        # The same destinations keyed by the file's index in the torrent, and
        # reported to libtorrent as each move happens (_remap_moved_file).
        # Without that, libtorrent kept looking for the file at its old path:
        # the torrent said "Seeding" but could not serve a single piece, and
        # after a restart a multi-file torrent was re-added pointing at the
        # library folder, where libtorrent looked for
        # <library folder>/<torrent folder>/<file>, found nothing, and
        # downloaded the whole torrent again into the library.
        moved_map = dict(entry.get('moved_map') or {})
        # A torrent's own file list is attacker-controlled (a malicious
        # .torrent/magnet can declare a path like '../../../etc/passwd').
        # libtorrent sanitizes this itself before writing to disk, but
        # /static/{filename} already sets the precedent elsewhere in this
        # file of not taking that on faith - realpath + an explicit
        # "still under the download dir" check costs nothing and doesn't
        # rely on a guarantee from code Hydra doesn't own.
        # The actual save path can be a per-torrent choice (network share,
        # SAVE AT override, move_storage() after commit) that has nothing
        # to do with the module-level DOWNLOAD_DIR_INCOMPLETE default -
        # confirmed live: a torrent saved to a configured network share
        # never got picked up here because this used to join file paths
        # against DOWNLOAD_DIR_INCOMPLETE regardless of where the torrent
        # actually lived, so os.path.exists() below always failed and the
        # move silently never happened. handle.status().save_path is
        # libtorrent's own live answer, not a value Hydra has to keep in
        # sync itself.
        try:
            actual_save_path = handle.status().save_path
        except Exception:
            actual_save_path = DOWNLOAD_DIR_INCOMPLETE
        incomplete_dir = os.path.realpath(actual_save_path)

        def _resolve(file_info):
            file_path = os.path.realpath(os.path.join(actual_save_path, file_info.path))
            if not file_path.startswith(incomplete_dir + os.sep):
                logger.warning(f"Skipping file outside download dir for '{name}': {file_info.path!r}")
                return None
            if not os.path.exists(file_path):
                return None
            return file_path

        # Pass 1: video files only. video_destinations tracks where each
        # one actually landed (stem -> dest dir) so a matching subtitle
        # can follow it in pass 2, whether that's the real Plex library
        # or the general-downloads fallback.
        video_destinations = []
        any_in_library = False
        # Files a stuck torrent finished without (_check_stuck) may be on disk
        # half written: never move those into a library.
        skipped = set(entry.get('skipped_files') or [])
        for file_index, file_info in enumerate(files):
            basename = os.path.basename(file_info.path)
            # A sample is not a film or an episode: filed, it showed up in the
            # library as a movie of its own ("night sample").
            if not is_video_file(basename) or file_index in skipped or _is_sample(file_info.path):
                continue
            file_path = _resolve(file_info)
            if file_path is None:
                continue

            # notify=False: one library scan after the whole torrent (below),
            # not a full scan of every Plex/Jellyfin library per episode.
            success, dest_path, error = auto_move_completed_download(
                basename, file_path, torrent_name=name, notify=False
            )
            if success:
                plex_dir = os.path.dirname(dest_path)
                moved_files.append(dest_path)
                moved_map[str(file_index)] = dest_path
                self._remap_moved_file(name, handle, file_index, dest_path)
                video_destinations.append((os.path.splitext(basename)[0], plex_dir))
                really_organized = _is_under_library_root(plex_dir)
                any_in_library = any_in_library or really_organized
                # Sticky once true, not last-write-wins: a torrent's main
                # video file often lands in the real Plex library while a
                # second, still-video file in the same torrent (e.g. a
                # sample.mkv) can legitimately fall back elsewhere - both
                # individually correct, but each successful move used to
                # unconditionally overwrite moved_to_plex/plex_path, so
                # whichever file happened to be processed last decided
                # the whole torrent's reported outcome. Confirmed live: a
                # movie genuinely organized into Plex, followed by its
                # .srt/.jpg landing in the local fallback, reported the
                # entire torrent as "moved to Downloads" instead of Plex.
                entry = self.store.get(name) or {}
                moved_to_plex = really_organized or bool(entry.get('moved_to_plex'))
                plex_path = plex_dir if really_organized else entry.get('plex_path', plex_dir)
                self.store.update(
                    name, moved_to_plex=moved_to_plex, plex_path=plex_path, moved_files=moved_files,
                    moved_map=moved_map,
                )
                logger.info(f"{'Moved to Plex' if really_organized else 'Moved'}: {dest_path}")
            elif error and error not in ("Not a video file", "Library path not configured"):
                logger.warning(f"Could not move '{name}': {error}")

        # Pass 2: subtitles paired to whichever video they belong to.
        # Anything left unpaired (no matching video moved, or the torrent
        # has no video at all) stays put in the incomplete folder -
        # guessing wrong would misplace it, and it's not urgent clutter.
        if video_destinations:
            for file_index, file_info in enumerate(files):
                basename = os.path.basename(file_info.path)
                if not is_subtitle_file(basename) or file_index in skipped:
                    continue
                file_path = _resolve(file_info)
                if file_path is None:
                    continue

                subtitle_stem = os.path.splitext(basename)[0]
                dest_dir = next(
                    (d for stem, d in video_destinations if _subtitle_matches_video(subtitle_stem, stem)),
                    None,
                )
                if dest_dir is None:
                    continue

                success, dest_path, error = move_subtitle_alongside_video(basename, file_path, dest_dir)
                if success:
                    moved_files.append(dest_path)
                    moved_map[str(file_index)] = dest_path
                    self._remap_moved_file(name, handle, file_index, dest_path)
                    self.store.update(name, moved_files=moved_files, moved_map=moved_map)
                    logger.info(f"Moved subtitle alongside video: {dest_path}")
                elif error:
                    logger.warning(f"Could not move subtitle for '{name}': {error}")

        # Everything else (cover art, NFOs, samples, promo images) is
        # intentionally left alone in the incomplete folder - see the
        # docstring above for why.

        # Subtitles are in place too by now, so one scan picks up everything.
        if any_in_library:
            try:
                notify_libraries()
            except Exception as e:
                logger.warning(f"Library scan request failed for '{name}': {e}")

    def _remap_moved_file(self, name: str, handle, file_index: int, dest_path: str) -> None:
        """Tell libtorrent a file it is seeding now lives at dest_path.

        The move itself is already done (a plain filesystem move by
        media_organizer). rename_file() with an absolute path only updates
        libtorrent's own idea of where that file is: with the old path already
        gone there is nothing left for it to move. Checked against this
        libtorrent version: after this call a peer can download the moved file
        again, without it a peer gets nothing.
        """
        try:
            handle.rename_file(file_index, os.path.abspath(dest_path))
        except Exception as e:
            logger.warning(f"Could not point libtorrent at the moved file for '{name}': {e}")

    def _apply_moved_layout_when_ready(self, name: str, handle, transfer: dict) -> None:
        """Restart path for a moved torrent that has no saved metadata: wait
        for the metadata to arrive from the swarm, then point libtorrent at the
        moved files and have it check them. The torrent was added in upload
        mode, so nothing is downloaded while this waits."""
        while True:
            if self.store.get(name) is None:
                return
            try:
                if not handle.is_valid():
                    return
                if handle.status().has_metadata:
                    break
            except Exception:
                return
            time.sleep(2)
        try:
            ti = handle.torrent_file()
            if transfer.get('skipped_files'):
                handle.prioritize_files(_skip_priorities(ti.num_files(), transfer['skipped_files']))
            layout = _moved_layout(ti, transfer)
            for file_index, dest_path in layout.items():
                handle.rename_file(file_index, os.path.abspath(dest_path))
            if layout:
                handle.force_recheck()
        except Exception as e:
            logger.warning(f"Could not point libtorrent at the moved files for '{name}': {e}")

    # ── Seeding monitor ────────────────────────────────────────────────────────

    # One thread polls every seeding torrent, instead of one thread each:
    # a seeder with thousands of torrents had thousands of threads.
    _SEED_POLL = 5.0
    # Torrents that are uploading or have peers are polled every _SEED_POLL
    # seconds. All the rest are swept (errors, seed limits, settings changes)
    # every _SEED_POLL seconds up to 10,000 torrents, then less often: 15 s at
    # 30,000. Polling 30,000 idle torrents every 5 s was most of the CPU an
    # idle Hydra used; nothing about an idle torrent changes in those 5 s.
    _SEED_SWEEP_PER_TORRENT = 0.0005

    def _monitor_seeding(self, name: str, handle) -> None:
        """Hand a finished torrent to the shared seeding loop.

        Tracks cumulative upload across daemon restarts via total_uploaded
        offset, and checks seed_ratio on every poll. The first poll runs here,
        straight away; _seeding_loop does the rest every _SEED_POLL seconds.
        """
        t0 = self.store.get(name)
        if t0 is not None and t0.get('completed_at') is None:
            # Seeding since before Hydra recorded when a torrent finished:
            # treat it as finished long ago (it goes to the Seeding tab).
            self.store.update(name, completed_at=0.0)
        state = {
            'total_size': t0.get('size', 0) if t0 else 0,
            # Bytes already uploaded in previous daemon sessions (persisted in transfers.json)
            'upload_offset': t0.get('total_uploaded', 0) if t0 else 0,
            # The upload counter already in upload_offset (see _add_upload):
            # what the download monitor last counted, or 0 after a restart.
            'up_last': self._upload_seen.pop(name, 0),
            # Upload speed bookkeeping, kept here rather than in the store:
            # writing it to the store every poll made every one of 30,000
            # seeding torrents a "change" every 5 s, so the UI snapshot and
            # the routine save of transfers.json never stopped. None = no
            # reading yet. (The store's prev_bytes is the download monitor's
            # byte count, so starting from it gave a bogus first speed.)
            'prev_bytes': None,
            'prev_time': None,
        }
        state['private'], state['tracker_host'] = _torrent_tracker(handle)
        # Saved with the transfer, so the Seeding tab can still group and
        # judge it while it is paused or failed (then it is not in this loop).
        if t0 is not None and (t0.get('tracker_host'), t0.get('is_private')) != (state['tracker_host'], state['private']):
            self.store.update(name, tracker_host=state['tracker_host'], is_private=state['private'])
        if state['private'] and not DaemonStore.split and not self._seeding_tab_decided:
            # Private-tracker torrents: seeding rules and hit-and-run warnings
            # matter now. Checked once: after that the choice is made.
            self._seeding_tab_decided = True
            _auto_enable_seeding_tab('private')
        if not self._seed_tick(name, handle, state, load_config()):
            return
        with self._seeders_lock:
            self._seeders[name] = (handle, state)
            if self._seed_thread is None or not self._seed_thread.is_alive():
                self._seed_thread = threading.Thread(
                    target=self._seeding_loop, daemon=True, name="seeding")
                self._seed_thread.start()

    def _seeding_loop(self) -> None:
        last_sweep = float('-inf')
        while not self._stopping.is_set():
            cfg = load_config()
            with self._seeders_lock:
                items = list(self._seeders.items())
            now = time.monotonic()
            if now - last_sweep >= max(self._SEED_POLL, len(items) * self._SEED_SWEEP_PER_TORRENT):
                last_sweep = now
                todo = items
                if not DaemonStore.split and len(items) > DaemonStore.SPLIT_LIMIT:
                    _apply_seeding_mode(cfg)     # past the limit: Transfers can't hold them
            else:
                todo = [item for item in items if item[1][1].get('active')]
            # Each torrent's status is asked for on its own (handle.status(0)
            # in _seed_tick). Never session.get_torrent_status(): with any
            # Python filter it crashes the whole process (access violation)
            # on libtorrent 2.1.1, the version Hydra ships, while 2.0.11 is
            # fine. Found 2026-12-12 before release; see
            # test_seeding_loop_never_uses_get_torrent_status.
            for name, (handle, state) in todo:
                try:
                    keep = self._seed_tick(name, handle, state, cfg)
                except Exception as e:
                    logger.warning(f"Seeding poll failed for '{name}': {e}")
                    keep = True
                if not keep:
                    with self._seeders_lock:
                        if self._seeders.get(name, (None,))[0] is handle:
                            del self._seeders[name]
            self._stopping.wait(self._SEED_POLL)

    def _seed_tick(self, name: str, handle, state: dict, cfg: dict, s=None) -> bool:
        """One poll of one seeding torrent. False = stop watching it.

        s: the torrent's status if the caller already has it (the seeding loop
        fetches every torrent's in one query)."""
        total_size = state['total_size']
        upload_offset = state['upload_offset']
        t = self.store.get(name)
        if t is None:
            return False

        if s is None:
            try:
                s = handle.status(0)
            except Exception:
                return False

        if s.error:
            # _monitor_download already catches this (disk full,
            # permission denied, a file deleted out from under it,
            # etc.) - the seeding loop never checked at all, so the
            # exact same failure post-completion (e.g. someone deletes
            # the files, or the disk goes read-only, while still
            # seeding) previously just kept reporting stats forever
            # instead of surfacing anything.
            err_msg = str(s.error)
            logger.error(f"Torrent error for '{name}' while seeding: {err_msg}")
            # Paused, not removed from the session: it stays a real torrent,
            # so "recheck" can bring it back once its files are, and "remove"
            # works. Removing it left nothing to act on.
            try:
                handle.pause()
            except Exception:
                pass
            self.store.update(name, status='Failed', error=err_msg, paused=True)
            return False

        if (getattr(s, 'has_metadata', False) and not getattr(s, 'is_finished', True)
                and s.state not in (lt.torrent_status.checking_files, lt.torrent_status.checking_resume_data)):
            # Not an error to libtorrent: when a finished torrent's files are
            # missing or a different size at a restart, it rejects the resume
            # data and quietly treats the torrent as incomplete. It can't
            # download (restored seeds are in upload mode), but it kept saying
            # "Seeding" (found testing an upgrade in Docker without the media
            # mounted). The usual cause is a drive or share not mounted yet.
            err_msg = (f"{100 - s.progress * 100:.0f}% of its data is missing or changed: files moved or "
                       f"deleted, or a drive or network share not mounted when Hydra started. "
                       f"Put them back and recheck")
            logger.warning(f"Seed '{name}' is no longer complete: {err_msg}")
            try:
                handle.pause()
            except Exception:
                pass
            self.store.update(name, status='Failed', error=err_msg, paused=True)
            return False

        current_time = time.time()
        if state['prev_time'] is None:
            speed_up = 0.0
        else:
            delta_bytes = s.total_upload - state['prev_bytes']
            delta_time = current_time - state['prev_time']
            # Same guard as _monitor_download's speed_down - a too-small
            # delta_time produces a spurious spike, not a real reading.
            if delta_time >= 0.5:
                speed_up = max(0.0, delta_bytes / delta_time)
            else:
                speed_up = t.get('speed_up', float(s.upload_rate))
            if s.paused or t.get('vpn_paused'):
                speed_up = 0.0                  # see _monitor_download: nothing moves
        state['prev_bytes'] = s.total_upload
        state['prev_time'] = current_time
        # For the Seeding tab; kept here, not in the store (see prev_bytes).
        try:
            state['seeded'] = s.seeding_duration.total_seconds()
        except Exception:
            pass
        # Polled every _SEED_POLL seconds while it has something going on;
        # otherwise it waits for the next sweep of every torrent.
        state['active'] = bool(speed_up > 0 or s.num_peers > 0) and not t.get('intended_pause', False)

        # Cumulative upload = previous sessions + this session
        all_time_upload, state['up_last'] = _add_upload(upload_offset, state.get('up_last', 0), int(s.total_upload))
        state['upload_offset'] = all_time_upload
        ratio = all_time_upload / total_size if total_size > 0 else 0.0

        if t.get('intended_pause', False):
            if not s.paused:
                handle.pause()
            self._update_if_changed(name, t,
                status='Paused', paused=True, speed_up=0.0,
                ratio=ratio, total_uploaded=all_time_upload,
                # Defense-in-depth alongside the one-time fix where
                # seeding starts: a seeding torrent is complete by
                # definition, every single iteration, not just the
                # first one - keep asserting that rather than ever
                # leaving it to whatever an earlier snapshot said.
                bytes_done=total_size, speed_down=0.0,
            )
        else:
            if s.paused and not t.get('vpn_paused', False):
                handle.resume()
            elif t.get('vpn_paused', False) and not s.paused:
                handle.pause()      # see _monitor_download: auto-manager un-pause
            self._update_if_changed(name, t,
                # This thread only ever runs for a torrent already
                # known complete - the real completion handoff from
                # _monitor_download, or a restart-resume that found
                # status already 'Seeding' in transfers.json. Echoing
                # libtorrent's raw internal state here instead of just
                # asserting 'Seeding' (the same "true by definition,
                # every iteration" principle bytes_done/speed_down
                # already get below) meant a torrent whose resume data
                # had to be skipped - moved_to_plex forces a bare
                # magnet re-add, since saved resume data still points
                # at the pre-move path - showed as "Downloading" or
                # "Checking" for real, on the real Windows client,
                # while libtorrent re-verified the already-complete
                # file against its new post-move location. Nothing was
                # actually being re-downloaded; it was already there.
                status='Seeding',
                speed_up=speed_up,
                peers=s.num_peers,
                seeds=s.num_seeds,
                paused=bool(s.paused),
                ratio=ratio,
                total_uploaded=all_time_upload,
                bytes_done=total_size, speed_down=0.0,
            )

        # Auto-remove when the seed ratio target is reached, but only once
        # the torrent's tracker rule is met (see _seed_time_owed).
        seed_ratio = float(cfg.get('seed_ratio', 0) or 0)
        if seed_ratio > 0 and ratio >= seed_ratio:
            seeded = s.seeding_duration.total_seconds()
            owed = _seed_time_owed(state.get('private', False), state.get('tracker_host', ''),
                                   seeded, _normalize_tracker_rules(cfg.get('tracker_rules')))
            if owed is None:
                logger.info(
                    f"'{name}' reached seed ratio {ratio:.2f} "
                    f"(target {seed_ratio}) - auto-removing"
                )
                self.remove(name, delete_files=False)
                return False
            if not state.get('owed_logged'):
                state['owed_logged'] = True
                why = (f"its tracker {state.get('tracker_host') or '(unknown)'} has no seeding rule, "
                       f"so a private torrent is never removed automatically"
                       if owed == float('inf') else
                       f"{state.get('tracker_host')} wants {owed / 3600:.1f} h more seeding")
                logger.info(f"'{name}' reached seed ratio {ratio:.2f} but is kept: {why}")
        return True

    _SEEDING_CACHE_SECS = 2.0
    _SEED_FIELDS = ('name', 'status', 'error', 'size', 'total_uploaded', 'ratio', 'seeds', 'peers',
                    'speed_up', 'paused', 'start_time', 'completed_at', 'tracker_host', 'is_private')

    def seeding_rows(self) -> list:
        """One row per long-term seed for the Seeding tab, from the store and
        the seeding loop's own state (tracker, seed time), so building them
        writes nothing. Cached briefly: the tab asks for a summary and a page
        of rows together, and each build looks at every torrent."""
        now = time.monotonic()
        cached = getattr(self, '_seeding_cache', None)
        if cached and now - cached[0] < self._SEEDING_CACHE_SECS:
            return cached[1]
        rules = _normalize_tracker_rules(load_config().get('tracker_rules'))
        with self._seeders_lock:
            states = {n: st for n, (_h, st) in self._seeders.items()}
        rows = []
        empty: dict = {}
        for (name, status, error, size, uploaded, ratio, seeds, peers, speed_up,
             paused, added, completed_at, saved_host, saved_private) in self.store.seeding_values(self._SEED_FIELDS):
            st = states.get(name, empty)
            if st is not empty:
                host, private = st.get('tracker_host', ''), bool(st.get('private', False))
            elif saved_host is not None:
                host, private = saved_host, bool(saved_private)
            else:
                # Not in the seeding loop (paused or failed) and saved by an
                # older version: ask the torrent once and keep the answer.
                host, private = '', False
                handle = self.store.get_handle(name)
                if handle is not None:
                    private, host = _torrent_tracker(handle)
                    self.store.update(name, tracker_host=host, is_private=private)
            seeded = st.get('seeded')
            problem = status == 'Failed' or bool(error)
            trk = self._tracker_status.get(name, empty)
            tracker_state = trk.get('state', '')
            if problem or tracker_state == 'unregistered':
                # Deleted by its tracker: nothing left to owe it.
                owed = None
            else:
                owed = _seed_time_owed(private, host, seeded or 0.0, rules)
            rows.append({
                'name': name,
                'tracker': host,
                'private': private,
                'status': status,
                'error': error,
                'size': size or 0,
                'uploaded': uploaded or 0,
                'ratio': round(float(ratio or 0), 3),
                'seeds': seeds or 0,
                'peers': peers or 0,
                'speed_up': float(speed_up or 0),
                'seeded': seeded,
                # seconds still owed; -1 = private torrent whose tracker has
                # no rule (owed, amount unknown); None = nothing owed
                'owed': (-1 if owed == float('inf') else owed),
                'paused': bool(paused),
                'problem': problem,
                # what its own tracker last said: ok, error, unregistered
                # ('' = no answer yet), its message, and any warning
                'tracker_state': tracker_state,
                'tracker_msg': trk.get('msg', ''),
                'tracker_net': bool(trk.get('net')),        # msg is "can't reach the tracker"
                'tracker_detail': trk.get('detail', ''),     # the network error itself
                'tracker_warning': trk.get('warning', ''),
                'added': added,
                'completed_at': completed_at,
            })
        self._seeding_cache = (now, rows)
        return rows

    def _update_if_changed(self, name: str, current: dict, **fields) -> None:
        """store.update, but only when a value really differs: an idle
        seeding torrent then costs no UI snapshot and no file save."""
        if any(current.get(k) != v for k, v in fields.items()):
            self.store.update(name, **fields)

    # ── Pause / resume / remove ───────────────────────────────────────────────

    def pause(self, name: str) -> None:
        handle = self.store.get_handle(name)
        if handle:
            self.store.update(name, intended_pause=True)
            try:
                handle.pause()
            except Exception:
                pass
            self.store.update(name, status='Paused', paused=True)
            self._poll_seeder_soon(name)

    _RETRY_CHECK_LIMIT = 30 * 60

    def retry_failed_seed(self, name: str) -> bool:
        """Recheck a failed seed (Seeding tab: recheck or resume). If every
        piece is back it seeds again; if not it stays failed and says how much
        is missing. It never downloads: the torrent stays in upload mode.
        False if it isn't a failed seed with a torrent to check."""
        t = self.store.get(name)
        handle = self.store.get_handle(name)
        if not t or handle is None or t.get('status') != 'Failed' or t.get('completed_at') is None:
            return False
        self.store.update(name, status='Checking', error=None, paused=False, intended_pause=False)
        try:
            handle.set_flags(lt.torrent_flags.upload_mode)
            handle.unset_flags(lt.torrent_flags.auto_managed)
            handle.resume()
            handle.force_recheck()
        except Exception as e:
            self.store.update(name, status='Failed', error=f"could not recheck: {e}", paused=True)
            return True
        threading.Thread(target=self._finish_retry, args=(name, handle), daemon=True,
                         name=f"retry-{name[:20]}").start()
        logger.info(f"Rechecking failed seed '{name}'")
        return True

    def _finish_retry(self, name: str, handle) -> None:
        checking = (lt.torrent_status.checking_files, lt.torrent_status.checking_resume_data)
        deadline = time.time() + self._RETRY_CHECK_LIMIT
        time.sleep(1)
        while not self._stopping.is_set() and time.time() < deadline:
            try:
                s = handle.status(0)
            except Exception:
                return
            if s.state not in checking:
                break
            time.sleep(1)
        else:
            return
        if (self.store.get(name) or {}).get('status') != 'Checking':
            return                                  # removed or changed meanwhile
        if s.error:
            err = str(s.error)
        elif s.progress >= 0.9999:
            self.store.update(name, status='Seeding', error=None, paused=False)
            logger.info(f"Failed seed '{name}' is complete again: seeding")
            self._monitor_seeding(name, handle)
            return
        else:
            err = (f"{100 - s.progress * 100:.0f}% of its data is missing or changed: "
                   f"put the files back and recheck, or remove it")
        try:
            handle.pause()
        except Exception:
            pass
        self.store.update(name, status='Failed', error=err, paused=True)
        logger.warning(f"Failed seed '{name}' is still incomplete: {err}")

    def _poll_seeder_soon(self, name: str) -> None:
        """Have the seeding loop look at this torrent on its next poll (every
        _SEED_POLL seconds) instead of the next sweep of every torrent, which
        is up to 15 s apart at 30,000: a resumed seed kept saying "Paused"."""
        with self._seeders_lock:
            entry = self._seeders.get(name)
            if entry is not None:
                entry[1]['active'] = True

    def resume(self, name: str) -> None:
        handle = self.store.get_handle(name)
        if not handle:
            return
        if not self.vpn_ip and load_config().get('vpn_required', False):
            # Kill switch on, no VPN: it stays held (and stays marked as held,
            # so it starts by itself when the VPN is back).
            self.store.update(name, intended_pause=False, vpn_paused=True)
            logger.warning(f"Cannot resume '{name}' - VPN not connected")
            return
        self.store.update(name, intended_pause=False, vpn_paused=False)
        try:
            handle.resume()
        except Exception:
            pass
        self.store.update(name, paused=False)
        self._poll_seeder_soon(name)

    def remove(self, name: str, delete_files: bool = False) -> None:
        entry = self.store.get(name)
        handle = self.store.get_handle(name)
        if handle and self.ses:
            try:
                # Still tell libtorrent to delete too - harmless no-op if
                # the files already moved away from its original save
                # path (the common case once auto-move is on), but a
                # real cleanup for anything that finished without ever
                # being moved.
                flags = lt.options_t.delete_files if delete_files else 0
                self.ses.remove_torrent(handle, flags)
            except Exception as e:
                logger.warning(f"remove_torrent error for '{name}': {e}")

        if delete_files and entry:
            for moved_path in entry.get('moved_files') or []:
                try:
                    if os.path.isfile(moved_path):
                        os.remove(moved_path)
                        # Clean up the now-possibly-empty folder around it
                        # (a movie's own dedicated folder), but never a
                        # non-empty one - a TV show's "Season 01" folder
                        # is shared across every other episode already
                        # downloaded into it, and os.rmdir() simply fails
                        # harmlessly if anything else is still in there.
                        try:
                            os.rmdir(os.path.dirname(moved_path))
                        except OSError:
                            pass
                except OSError as e:
                    logger.warning(f"Could not delete moved file '{moved_path}' for '{name}': {e}")

        self.store.remove(name)

    # ── Passport map stats ───────────────────────────────────────────────────

    _COUNTRY_SAMPLE_INTERVAL = 15  # seconds

    def _country_stats_loop(self) -> None:
        """Sample every active transfer's peers into the lifetime per-country
        totals. Runs whether or not anyone has the UI open, so the passport
        keeps filling in on a headless server."""
        while not self._stopping.wait(self._COUNTRY_SAMPLE_INTERVAL):
            try:
                peers = []
                for t in self.store.snapshot():
                    if t.get('vpn_paused') or t.get('status') in ('Failed', 'Paused'):
                        continue
                    # Nobody connected, nothing to sample (see get_all_peers).
                    if t.get('status') == 'Seeding' and not t.get('peers') and not t.get('seeds'):
                        continue
                    for p in self.get_peer_info(t['name']):
                        p['transfer'] = t['name']
                        peers.append(p)
                for code, name in self.country_stats.record(peers):
                    logger.info(f"Passport: first peer from {name} ({code})")
                self.country_stats.maybe_save()
            except Exception as e:
                logger.warning(f"Country stats sample failed: {e}")

    # ── Fast-resume data ─────────────────────────────────────────────────────

    _RESUME_SAVE_INTERVAL = 300  # seconds
    _RESUME_ALERT_WAIT = 5.0     # seconds to wait for libtorrent's answers, per batch
    _RESUME_BATCH = 500           # well under libtorrent's alert_queue_size
    _RESUME_RETRY_AFTER = 0.5     # no answer for this long: ask again

    def _resume_data_loop(self) -> None:
        """Save resume data every few minutes, not only on a clean exit. A
        crash, power cut or Windows update restart skips the exit path, and
        the next start then used whatever an older clean exit had saved."""
        while not self._stopping.wait(self._RESUME_SAVE_INTERVAL):
            try:
                self._save_resume_data()
            except Exception as e:
                logger.warning(f"Periodic resume-data save failed: {e}")

    def _save_resume_data(self, quiet: bool = True) -> None:
        """Also runs every few minutes and when a torrent finishes (see
        _resume_data_loop), so it takes a lock, keeps what the file already
        holds for torrents that did not answer in time, and replaces the file
        in one step.

        Ask libtorrent for fast-resume state (piece-verification progress,
        not the UI/API state in transfers.json) for every live torrent, and
        persist it to resume_data.json before shutting down. Without this,
        every daemon restart re-hashes every piece of every in-progress
        torrent from scratch, because libtorrent has no other way to know
        what's already been verified - the exact failure class behind other
        clients' worst startup-time complaints.

        save_resume_data()'s output deliberately never includes the torrent's
        metadata (file list/piece hashes), only piece-verification state -
        confirmed directly against this exact libtorrent version, not
        assumed. Since every torrent here was added via magnet link, that
        metadata was never available at add-time either, so on restore
        there'd be nothing to verify pieces AGAINST without it - libtorrent
        would have to re-fetch it from peers before doing anything, same as
        a brand new magnet add, defeating most of the point. So this also
        separately caches each torrent's metadata (once the handle actually
        has it) alongside its resume data.

        save_resume_data() itself is async - libtorrent posts the result as
        an alert rather than returning it directly - so this requests it for
        every handle, then drains pop_alerts() in a short polling loop
        (bounded to a few seconds, not indefinitely) collecting whatever
        comes back before giving up and writing out what it has.
        """
        if not self.ses:
            return
        with self._resume_lock:
            self._save_resume_data_locked(quiet)

    def _save_resume_data_locked(self, quiet: bool) -> None:
        names = self.store.all_names()
        handles = []
        for name in names:
            handle = self.store.get_handle(name)
            if handle and handle.is_valid():
                handles.append((name, handle))
        if not handles:
            return
        requested = len(handles)

        # Asked for in batches, each collected before the next is asked for:
        # libtorrent keeps at most alert_queue_size alerts and drops the rest,
        # so asking all at once lost most of them past ~2,000 torrents (5,000
        # seeding torrents saved only 1,931). Alerts are matched to their
        # torrent through a dict; the old scan of every pending torrent per
        # alert was quadratic.
        results: dict = {}
        with self._alert_lock:
            self._resume_answers.clear()        # nothing left over from an earlier save
        for start in range(0, len(handles), self._RESUME_BATCH):
            pending: dict = {}
            for name, handle in handles[start:start + self._RESUME_BATCH]:
                try:
                    handle.save_resume_data()
                    pending[handle] = name
                except Exception:
                    pass
            deadline = time.time() + self._RESUME_ALERT_WAIT
            # A full alert queue drops answers without any error. When the
            # answers stop coming, ask the torrents still missing again.
            last_answer = time.time()
            retries = 0
            while pending and time.time() < deadline:
                if time.time() - last_answer > self._RESUME_RETRY_AFTER and retries < 3:
                    retries += 1
                    last_answer = time.time()
                    for handle in list(pending):
                        try:
                            handle.save_resume_data()
                        except Exception:
                            pending.pop(handle, None)
                # The answers arrive as alerts, read by _pump_alerts (the one
                # reader of the alert queue); take the ones for this batch.
                self._pump_alerts()
                with self._alert_lock:
                    answered = [(h, self._resume_answers.pop(h)) for h in list(self._resume_answers) if h in pending]
                for handle, buf in answered:
                    name = pending.pop(handle, None)
                    if name is None or buf is None:
                        continue
                    last_answer = time.time()
                    try:
                        entry = {'resume': buf}
                        if handle.has_metadata():
                            # info_section() is the raw info-dict only; wrap
                            # it back into a {'info': ...} structure so
                            # torrent_info's constructor accepts it on the
                            # way back in (read_resume_data never restores
                            # this part - see the docstring above).
                            info_bytes = bytes(handle.torrent_file().info_section())
                            entry['metadata'] = lt.bencode({b'info': lt.bdecode(info_bytes)})
                        results[name] = entry
                    except Exception as e:
                        logger.warning(f"Could not encode resume data for '{name}': {e}")
                if pending:
                    time.sleep(0.05)

        try:
            # Start from what is already saved, for torrents still here: one
            # that did not answer within the deadline keeps its previous
            # entry instead of dropping out of the file.
            encoded = {}
            if os.path.exists(_RESUME_DATA_PATH):
                try:
                    with open(_RESUME_DATA_PATH, 'r', encoding='utf-8') as f:
                        previous = json.load(f)
                    live = set(names)
                    encoded = {n: e for n, e in previous.items() if n in live}
                except Exception:
                    encoded = {}
            encoded.update({
                n: {k: base64.b64encode(v).decode('ascii') for k, v in entry.items()}
                for n, entry in results.items()
            })
            atomic_file.write_json(_RESUME_DATA_PATH, encoded)
            msg = f"Saved resume data for {len(results)}/{requested} torrent(s)"
            if quiet:
                logger.debug(msg)
            else:
                logger.info(msg)
        except Exception as e:
            logger.error(f"Could not write resume data: {e}")

    def _load_resume_data(self) -> dict:
        if not os.path.exists(_RESUME_DATA_PATH):
            return {}
        try:
            with open(_RESUME_DATA_PATH, 'r', encoding='utf-8') as f:
                raw = json.load(f)
            return {
                n: {k: base64.b64decode(v) for k, v in entry.items()}
                for n, entry in raw.items()
            }
        except Exception as e:
            logger.error(f"Could not read resume data: {e}")
            return {}

    # ── Resume persisted ──────────────────────────────────────────────────────

    def _resume_persisted(self, names: Optional[list] = None, resume_data: Optional[dict] = None) -> None:
        """
        Re-attach libtorrent handles for persisted torrents from transfers.json.
        Covers both seeding and still-downloading (or downloading-but-paused)
        transfers - anything short of 'Failed' gets a real handle back, not
        just seeds. Without this, a transfer that was mid-download (or paused
        mid-download) when the daemon last restarted is left with no handle
        at all: pause/resume/files/peers silently do nothing forever, since
        there's no libtorrent object left to act on.

        Uses saved fast-resume data (see _save_resume_data) when available,
        so this doesn't re-hash every piece from scratch on every restart -
        except for a torrent that's been auto-moved to Plex/Jellyfin, whose
        resume data still points at the old (pre-move) path: media_organizer
        moves files with a plain filesystem move, not handle.move_storage(),
        so libtorrent's own resume state is stale for those and re-hashing
        against the real (new) location is the only correct option anyway.
        """
        kill_switch_active = load_config().get('vpn_required', False) and not self.vpn_ip
        # names / resume_data: just these transfers, from this resume data
        # (the qBittorrent import adds its torrents through here too).
        if resume_data is None:
            resume_data = self._load_resume_data()
        if names is None:
            names = self.store.all_names()
        for name in names:
            t = self.store.get(name)
            # Torrents added from a .torrent file or URL (Jackett results, file
            # upload) have no magnet link stored, so they used to be skipped
            # here and never re-attached after a restart: they sat in the list
            # frozen at their last progress, and "remove + delete files" could
            # not touch their data. They restore from saved metadata below.
            if not t:
                continue
            # A failed seed comes back too, paused and still failed (see
            # retry_failed_seed); a failed download does not.
            failed_seed = (t.get('status') in ('Failed', 'Checking')
                           and t.get('completed_at') is not None)
            if t.get('status') == 'Failed' and not failed_seed:
                continue

            # Where the torrent was saved, NOT 'plex_path'. A moved torrent used
            # to be re-added with the library folder as its save path. That
            # only lined up for a single-file torrent; for anything with its
            # own folder libtorrent looked for
            # <library folder>/<torrent folder>/<file>, found nothing, and
            # downloaded the whole torrent again into the library while the
            # row said "Seeding". Moved files are now mapped one by one to
            # where they really are (_moved_layout), from the original folder.
            save_path = t.get('save_path') or DOWNLOAD_DIR_INCOMPLETE
            finished = t.get('status') == 'Seeding' or failed_seed
            moved = bool(t.get('moved_to_plex') or t.get('moved_files') or t.get('moved_map'))
            handle = None
            waiting_for_layout = False
            entry = resume_data.get(name) or {}

            ti = None
            if 'metadata' in entry:
                try:
                    # Already wrapped into a {'info': ...} structure at save
                    # time (see _save_resume_data) - torrent_info's
                    # constructor takes it as-is.
                    ti = lt.torrent_info(entry['metadata'])
                except Exception as e:
                    logger.warning(f"Saved metadata unusable for '{name}': {e}")

            def _trackers():
                # Every tracker the torrent should have, spelled out: after
                # read_resume_data(), params.trackers REPLACES all of the
                # torrent's trackers, the ones in its own .torrent included
                # (checked on libtorrent 2.0.11 and 2.1.1). Up to v1.4.45 this
                # returned only Hydra's public list for a torrent added from a
                # .torrent file, so after every restart such a torrent lost its
                # own tracker: a private one was announced to the 11 public
                # trackers and never to its own. Then (unreleased) it returned
                # nothing for a private torrent, which left it no tracker at
                # all. Found 2026-12-12 by the seed-time rule check.
                #
                # Own trackers: the ones saved in the resume data (the only
                # place a .torrent's own tracker survives: the saved metadata
                # is the bare info dict, without announce URLs), the magnet's
                # (read_resume_data() never restores trackers from a
                # magnet-only add) and any in the torrent info. Plus Hydra's
                # public list, but never for a private torrent; leaving it out
                # also cleans up private torrents an older version announced
                # publicly.
                own = []
                if 'resume' in entry:
                    try:
                        own += list(lt.read_resume_data(entry['resume']).trackers)
                    except Exception:
                        pass
                if t.get('magnet'):
                    try:
                        own += list(lt.parse_magnet_uri(t['magnet']).trackers)
                    except Exception:
                        pass
                if ti is not None:
                    try:
                        own += [tr.url for tr in ti.trackers()]
                    except Exception:
                        pass
                public = set(_TRACKERS)
                own = [u for u in own if u not in public]
                return list(dict.fromkeys(own + _extra_trackers_for(ti)))

            # 1. Fast resume: only with both pieces present (resume data alone
            # has no file list to verify pieces against), and never for a
            # torrent whose files were moved, because its resume data still
            # describes the pre-move location.
            if ti is not None and 'resume' in entry and not moved:
                try:
                    params = lt.read_resume_data(entry['resume'])
                    params.ti = ti
                    params.trackers = _trackers()
                    if finished:
                        params.flags = _seed_only_flags(params.flags)
                    handle = self._add_torrent(params)
                except Exception as e:
                    # A corrupt/incompatible resume blob (e.g. a libtorrent
                    # version bump changed the format) shouldn't sink the
                    # whole torrent - fall back to the re-adds below.
                    logger.warning(f"Resume data unusable for '{name}', re-adding without it: {e}")
                    handle = None

            try:
                # 2. Saved metadata, no resume data: libtorrent re-hashes what
                # is on disk. Covers torrents added from a .torrent (no magnet
                # to fall back on) and every moved torrent.
                if handle is None and ti is not None:
                    params = lt.add_torrent_params()
                    params.ti = ti
                    params.save_path = save_path
                    params.storage_mode = lt.storage_mode_t(2)
                    params.trackers = _trackers()
                    # The saved resume data can't be used here (its file
                    # paths are stale), but its time counters still are.
                    # Without them a moved torrent's seeding time restarted
                    # at 0 on every restart, so a tracker's minimum seeding
                    # time (_seed_time_owed) could never be reached.
                    # Nor are the files the user unticked: without them a
                    # filed torrent wanted its unticked files again after any
                    # restart, and a finished one then failed as "data
                    # missing" (found upgrading a test library from 1.5.0).
                    chosen = None
                    if 'resume' in entry:
                        try:
                            old = lt.read_resume_data(entry['resume'])
                            params.seeding_time = old.seeding_time
                            params.active_time = old.active_time
                            params.finished_time = old.finished_time
                            saved = [int(x) for x in old.file_priorities]
                            if len(saved) == ti.num_files() and any(x == 0 for x in saved):
                                chosen = saved
                        except Exception:
                            pass
                    if moved:
                        layout = _moved_layout(ti, t)
                        if layout:
                            params.renamed_files = {i: os.path.abspath(d) for i, d in layout.items()}
                    # Without its resume data a torrent finished without the
                    # files nobody had would want them again and fail as
                    # "data missing" (see _check_stuck).
                    if t.get('skipped_files'):
                        skip = _skip_priorities(ti.num_files(), t['skipped_files'])
                        chosen = [0 if s == 0 else p for s, p in zip(skip, chosen or skip)]
                    if chosen:
                        params.file_priorities = chosen
                    if finished:
                        params.flags = _seed_only_flags(params.flags)
                    handle = self._add_torrent(params)
                # 3. Nothing saved but the magnet link.
                elif handle is None and t.get('magnet'):
                    # Same rules as a new magnet; _monitor_download settles the
                    # trackers once the metadata arrives. (This path used to add
                    # the public list unconditionally and never take it off, so
                    # a private magnet restored before its metadata arrived
                    # kept announcing to public trackers.)
                    params = _magnet_params(t['magnet'])
                    params.save_path = save_path
                    params.storage_mode = lt.storage_mode_t(2)
                    if finished:
                        params.flags = _seed_only_flags(params.flags)
                    handle = self._add_torrent(params)
                    waiting_for_layout = moved
                elif handle is None:
                    raise RuntimeError("no magnet link and no saved metadata to restore it from")
                if waiting_for_layout:
                    threading.Thread(
                        target=self._apply_moved_layout_when_ready,
                        args=(name, handle, dict(t)),
                        daemon=True,
                        name=f"layout-{name[:20]}",
                    ).start()
                # A torrent's saved vpn_paused/paused fields reflect
                # whatever was true when the daemon last shut down - if
                # that was a real kill-switch pause and VPN happens to
                # already be connected again by the time this restart
                # runs, the real handle below correctly resumes, but
                # without also updating these display fields they stay
                # stuck showing "vpn paused" forever afterward, even
                # though real bytes are flowing. _on_vpn_change() already
                # clears them on a *live* reconnect event; this is the
                # same reconciliation for "VPN was already up when the
                # daemon started" - confirmed live: a resumed download
                # showing real throughput and peers while still labeled
                # vpn paused, because nothing here had ever re-checked it
                # against the current VPN state.
                if failed_seed:
                    handle.pause()
                    err = t.get('error') or 'stopped by a restart while being checked: recheck it again'
                    self.store.update(name, handle=handle, status='Failed', error=err,
                                      paused=True, prev_bytes=0, prev_time=time.time())
                    logger.warning(f"Restored failed seed (paused): '{name}': {err}")
                    continue
                if t.get('intended_pause', False) or kill_switch_active:
                    handle.pause()
                    vpn_paused = kill_switch_active and not t.get('intended_pause', False)
                else:
                    handle.resume()
                    vpn_paused = False
                self.store.update(name,
                    handle=handle,
                    prev_bytes=0,
                    prev_time=time.time(),
                    vpn_paused=vpn_paused,
                    paused=vpn_paused or t.get('intended_pause', False),
                )
                if t.get('status') == 'Seeding':
                    self._monitor_seeding(name, handle)
                    logger.info(f"Resumed seeding: '{name}'")
                else:
                    threading.Thread(
                        target=self._monitor_download,
                        args=(name, handle, t.get('size', 0)),
                        daemon=True,
                        name=f"dl-{name[:24]}",
                    ).start()
                    logger.info(f"Resumed download: '{name}'")
            except Exception as e:
                logger.error(f"Failed to resume '{name}': {e}")


# RssPoller is defined in rss_poller.py (shared with peer.pyw)


# ---------------------------------------------------------------------------
# Global instances
# ---------------------------------------------------------------------------

store = DaemonStore(path=_TRANSFERS_PATH)
engine = TorrentEngine(store)
rss_poller = RssPoller(engine.add_magnet, add_url_fn=engine.add_torrent_url)
_ws_clients: Set[WebSocket] = set()


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Public IP cache
# ---------------------------------------------------------------------------

_public_ip: str | None = None
_public_ip_ts: float = 0.0
_PUBLIC_IP_TTL = 300  # refresh every 5 minutes


async def _public_ip_refresher() -> None:
    """Background task: fetch public IP every 5 minutes, bound to VPN interface."""
    global _public_ip, _public_ip_ts
    loop = asyncio.get_event_loop()
    # Wait for engine to finish starting (VPN detection) before first fetch
    for _ in range(30):
        if engine and engine.vpn_ip is not None:
            break
        await asyncio.sleep(1)
    while True:
        try:
            vpn_ip = engine.vpn_ip if engine else None
            ip = await loop.run_in_executor(None, lambda: _fetch_public_ip(source_ip=vpn_ip))
            if ip:
                _public_ip = ip
                _public_ip_ts = time.time()
        except Exception:
            pass
        await asyncio.sleep(_PUBLIC_IP_TTL)


# ---------------------------------------------------------------------------
# FastAPI lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup - engine blocks on VPN detection so run in a thread
    threading.Thread(target=engine.start, daemon=True, name="engine-start").start()
    rss_poller.start()
    broadcaster_task = asyncio.create_task(_ws_broadcaster())
    public_ip_task = asyncio.create_task(_public_ip_refresher())
    logger.info("Hydra Daemon starting - API key loaded (see hydra_config.json, not logged here)")
    yield
    # Shutdown
    broadcaster_task.cancel()
    public_ip_task.cancel()
    rss_poller.stop()
    engine.shutdown()


app = FastAPI(
    title="Hydra Torrent Daemon",
    version="0.1",
    description="Headless libtorrent engine with REST API and WebSocket streaming.",
    lifespan=lifespan,
    # No reason to hand an unauthenticated request the full endpoint/schema
    # map for free - this daemon is meant to be reached over LAN/VPN only.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


# ---------------------------------------------------------------------------
# Rate limiting middleware  (60 req / 60 s sliding window per IP)
# ---------------------------------------------------------------------------

_rate_window: dict = defaultdict(list)
RATE_LIMIT = 300      # max requests per window (tray + web UI + GF tray = ~80/min, 300 gives plenty of headroom)
RATE_WINDOW = 60.0    # window size in seconds


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    ip = request.client.host if request.client else "unknown"
    now = time.monotonic()
    # Evict timestamps outside the window
    _rate_window[ip] = [t for t in _rate_window[ip] if now - t < RATE_WINDOW]
    if len(_rate_window[ip]) >= RATE_LIMIT:
        return JSONResponse(
            {"detail": "Rate limit exceeded"},
            status_code=429,
            headers={"Retry-After": "60"},
        )
    _rate_window[ip].append(now)
    return await call_next(request)


# ---------------------------------------------------------------------------
# WebSocket broadcaster  (sync world → async world bridge)
# ---------------------------------------------------------------------------

async def _ws_broadcaster() -> None:
    """
    Broadcasts a fresh snapshot to all clients whenever the store changed.
    At most 10 a second, fewer for a long transfer list (see gap below).
    Sends a heartbeat snapshot every 20 s when idle to prevent NAT from
    dropping the connection on quiet (no active downloads) sessions.
    """
    last_send = 0.0
    last_size = 0
    while True:
        try:
            now = asyncio.get_event_loop().time()
            # Every send is the whole list. With a few thousand torrents that
            # is megabytes, so a big list goes out at most every couple of
            # seconds instead of ten times a second.
            gap = 0.1 if last_size <= 500 else 1.0 if last_size <= 2000 else 2.0
            snapshot = None
            if _ws_clients and now - last_send >= gap and store.take_changed():
                # One snapshot per send, built here rather than on every change
                snapshot = store.transfers_snapshot()
            # Heartbeat: re-send current state if nothing has been sent in 20 s
            elif _ws_clients and now - last_send >= 20.0:
                snapshot = store.transfers_snapshot()
            if snapshot is not None:
                last_size = len(snapshot)

            if snapshot is not None and _ws_clients:
                last_send = now
                dead: Set[WebSocket] = set()
                for ws in list(_ws_clients):
                    try:
                        await ws.send_json(snapshot)
                    except Exception:
                        dead.add(ws)
                _ws_clients.difference_update(dead)
        except Exception:
            pass
        await asyncio.sleep(0.1)


# ---------------------------------------------------------------------------
# WebSocket endpoint
# ---------------------------------------------------------------------------

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    """
    Real-time transfer snapshot stream.

    Protocol:
    1. Client connects.
    2. Client sends {"auth": "<api-key>"} within 5 seconds.
    3. Server sends the current snapshot immediately, then streams updates.
    """
    await websocket.accept()

    # Auth handshake
    try:
        auth_msg = await asyncio.wait_for(websocket.receive_json(), timeout=5.0)
        if auth_msg.get("auth") != API_KEY:
            await websocket.close(code=4001, reason="Invalid API key")
            return
    except asyncio.TimeoutError:
        await websocket.close(code=4002, reason="Auth timeout - send {\"auth\":\"<key>\"} within 5 s")
        return
    except Exception:
        await websocket.close(code=4003, reason="Auth failed")
        return

    _ws_clients.add(websocket)
    # Push current state immediately so the client doesn't have to wait
    try:
        await websocket.send_json(store.transfers_snapshot())
    except Exception:
        _ws_clients.discard(websocket)
        return

    try:
        # Keep connection alive; client may send pings/messages which we ignore
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        _ws_clients.discard(websocket)


# ---------------------------------------------------------------------------
# REST endpoints
# ---------------------------------------------------------------------------

@app.post("/window/show", dependencies=[Depends(_require_api_key)])
def show_window() -> dict:
    """Ask this process's own desktop window to un-hide itself.

    Called by a second, short-lived HydraTorrent.exe launch (e.g. the
    user double-clicking the desktop shortcut again while Hydra's
    already running, hidden in the tray) - see hydra_app.py's
    single-instance handling for why this has to happen from inside
    the owning process rather than via a raw window-handle restore.
    No-ops in server/headless mode, where no callback is ever
    registered.
    """
    if _show_window_callback is not None:
        _show_window_callback()
        return {"shown": True}
    return {"shown": False}


@app.post("/app/quit", dependencies=[Depends(_require_api_key)])
def quit_app(background_tasks: BackgroundTasks) -> dict:
    """Save and close the Windows app, as the tray's Exit does. The uninstaller
    uses it. Does nothing on a server or in Docker, where no app is registered."""
    if _quit_callback is None:
        return {"quitting": False}
    background_tasks.add_task(_quit_callback)       # after this answer is sent
    return {"quitting": True}


@app.get("/status", dependencies=[Depends(_require_api_key)])
def get_status() -> DaemonStatus:
    """Overall daemon status including VPN and aggregate transfer stats."""
    vpn_connected, vpn_iface, vpn_ip = engine.vpn_guard.cached_status()
    ses_status = engine.get_session_status()
    cfg = load_config()
    # The session's rates are averages over the last few seconds; while the
    # kill switch holds everything, nothing moves, so say so at once.
    held = bool(cfg.get('vpn_required', False)) and not vpn_connected
    home_country_code = None
    if _public_ip:
        # Country only (never the IP itself when unprotected), so the peer map
        # has a home point even for users running without a VPN.
        home_country_code = engine._country_for_ip(_public_ip)[1] or None
    return DaemonStatus(
        running=engine.ses is not None,
        vpn=VPNStatus(
            connected=vpn_connected,
            iface=vpn_iface,
            vpn_ip=vpn_ip,
            public_ip=_public_ip if vpn_connected else None,
            country_code=home_country_code,
            kill_switch=bool(cfg.get('vpn_required', False)),
        ),
        total_download_rate=0.0 if held else float(ses_status.get('download_rate', 0)),
        total_upload_rate=0.0 if held else float(ses_status.get('upload_rate', 0)),
        num_torrents=len(store.all_names()) - store.hidden_count(),
        seeding_tab=_seeding_mode(),
        seeding_count=store.long_term_count() if DaemonStore.split else 0,
    )


@app.get("/vpn", dependencies=[Depends(_require_api_key)])
def get_vpn() -> VPNStatus:
    """Current VPN status."""
    connected, iface, ip = engine.vpn_guard.cached_status()
    return VPNStatus(connected=connected, iface=iface, vpn_ip=ip)


@app.get("/health", dependencies=[Depends(_require_api_key)])
def get_health() -> HealthStatus:
    """
    Live reachability of everything that can silently break without a
    user noticing: VPN, Jackett, Plex, Jellyfin. Each optional integration
    reports 'configured: false' rather than an error when unused, so the
    UI can distinguish "not set up" from "set up but broken."
    """
    cfg = load_config()
    vpn_connected, vpn_iface, vpn_ip = engine.vpn_guard.get_status()

    jackett = check_indexer(cfg.get('indexing_server', ''), cfg.get('jackett_api_key', ''))
    plex = check_plex(cfg.get('plex_url', ''), cfg.get('plex_token', ''))
    jellyfin = check_jellyfin(cfg.get('jellyfin_url', ''), cfg.get('jellyfin_api_key', ''))

    return HealthStatus(
        vpn=VPNStatus(connected=vpn_connected, iface=vpn_iface, vpn_ip=vpn_ip),
        jackett=IntegrationHealth(**jackett),
        plex=IntegrationHealth(**plex),
        jellyfin=IntegrationHealth(**jellyfin),
    )


@app.get("/update-check", dependencies=[Depends(_require_api_key)])
def get_update_check() -> UpdateStatus:
    """
    Phase 1 update check - tells the UI whether a newer release exists on
    GitHub. Does not download or install anything (see updater.py).
    """
    result = check_for_update(VERSION, REPO_SLUG)
    return UpdateStatus(**result)


@app.get("/transfers", dependencies=[Depends(_require_api_key)])
def list_transfers() -> List[TransferState]:
    """List all transfers."""
    return [TransferState(**t) for t in store.snapshot()]


@app.get("/transfers/{name}", dependencies=[Depends(_require_api_key)])
def get_transfer(name: str) -> TransferState:
    """Get a single transfer by name."""
    snaps = store.snapshot(name)
    if not snaps:
        raise HTTPException(status_code=404, detail=f"Transfer '{name}' not found")
    return TransferState(**snaps[0])


@app.post("/transfers", status_code=202, dependencies=[Depends(_require_api_key)])
def add_transfer(req: AddMagnetRequest, background_tasks: BackgroundTasks) -> dict:
    """
    Add a magnet link.  Returns 202 immediately.
    Metadata fetch (up to 120 s) runs in the background.
    Monitor progress via GET /transfers or the WebSocket.
    """
    if not req.magnet.startswith("magnet:?"):
        raise HTTPException(status_code=400, detail="Invalid magnet link - must start with 'magnet:?'")

    def _add() -> None:
        try:
            name = engine.add_magnet(req.magnet, req.save_path)
            logger.info(f"Torrent added via API: '{name}'")
        except TimeoutError as e:
            logger.error(f"Magnet metadata timeout: {e}")
        except Exception as e:
            logger.error(f"Failed to add magnet: {e}")

    background_tasks.add_task(_add)
    return {"accepted": True}


@app.post("/transfers/file", status_code=202, dependencies=[Depends(_require_api_key)])
async def upload_torrent_file(background_tasks: BackgroundTasks, file: UploadFile = File(...)) -> dict:
    """
    Add a torrent from a .torrent file upload (multipart/form-data).
    Returns 202 immediately; the torrent is added in the background.
    """
    if not (file.filename or '').lower().endswith('.torrent'):
        raise HTTPException(status_code=400, detail="Only .torrent files are accepted")
    data = await file.read()
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large (max 10 MB)")

    fname = file.filename or 'upload.torrent'

    # Checked before answering. It used to say "accepted" and fail in the
    # background, where only the log ever heard about it.
    try:
        engine.parse_torrent(data)
    except Exception as e:
        logger.warning(f"Not a usable torrent file '{fname}': {e}")
        raise HTTPException(
            status_code=400,
            detail="That file is damaged or isn't a torrent. Try downloading it again.")

    def _add() -> None:
        try:
            name = engine.add_torrent_file(data, fname)
            logger.info(f"Torrent file added via API: '{name}'")
        except Exception as e:
            logger.error(f"Failed to add torrent file '{fname}': {e}")

    background_tasks.add_task(_add)
    return {"accepted": True}


@app.post("/transfers/url", status_code=202, dependencies=[Depends(_require_api_key)])
def add_torrent_from_url(req: AddTorrentUrlRequest, background_tasks: BackgroundTasks) -> dict:
    """
    Fetch a remote .torrent file URL and add it. Used for Jackett results that
    provide a proxy download link instead of a magnet URI.
    Returns 202 immediately; download runs in background.
    """
    def _add() -> None:
        try:
            name = engine.add_torrent_url(req.url)
            logger.info(f"Torrent URL added via API: '{name}'")
        except Exception as e:
            logger.error(f"Failed to add torrent from URL '{req.url}': {e}")

    background_tasks.add_task(_add)
    return {"accepted": True}


@app.post("/transfers/preview", dependencies=[Depends(_require_api_key)])
def preview_transfer(req: PreviewTorrentRequest) -> dict:
    """
    Add a torrent paused and hidden from the transfer list, for the
    Search-tab add dialog: lets the UI show real size/file-list metadata
    and let the user pick files and a save location before anything
    actually starts downloading. Returns immediately with a name to poll
    GET /transfers/{name} against (status becomes 'Metadata ready' once
    the file list is available). Nothing here is visible in the Transfers
    list or persisted across a restart until POST .../commit is called;
    DELETE /transfers/{name} discards it same as any other transfer, safe
    since nothing was ever downloaded.
    """
    if not req.magnet and not req.url:
        raise HTTPException(status_code=400, detail="magnet or url is required")
    try:
        if req.magnet:
            if not req.magnet.startswith("magnet:?"):
                raise HTTPException(status_code=400, detail="Invalid magnet link - must start with 'magnet:?'")
            name = engine.preview_magnet(req.magnet, req.save_path)
        else:
            name = engine.preview_torrent_url(req.url, req.save_path)
    except HTTPException:
        raise
    except DuplicateTorrentError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except VPNRequiredError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        # ValueError here is always one of our own deliberately-worded
        # messages (SSRF guard rejection, etc.) - safe to show verbatim.
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        # Unlike ValueError above, this branch catches genuinely
        # unexpected failures - anything from libtorrent, the network
        # stack, or elsewhere. str(e) on one of these can be an ugly,
        # user-hostile internals leak (confirmed live: a torrent whose
        # name/file list contained a Unicode arrow character surfaced
        # "'charmap' codec can't encode character..." directly in the
        # add-torrent dialog - a real Windows console-encoding artifact,
        # not something a user should ever have to see or make sense
        # of). Log the real exception server-side where it's still
        # fully debuggable (hydra.log, Report-a-Bug's diagnostic log),
        # show a clean message in the UI.
        logger.error(f"preview_transfer failed: {e}")
        raise HTTPException(status_code=500, detail="Could not fetch metadata for this torrent - see hydra.log for details")
    return {"name": name}


@app.post("/transfers/{name}/commit", dependencies=[Depends(_require_api_key)])
def commit_transfer(name: str, req: CommitPreviewRequest) -> dict:
    """Turn a previewed torrent (see POST /transfers/preview) into a real,
    visible, downloading transfer."""
    if store.get(name) is None:
        raise HTTPException(status_code=404, detail=f"Transfer '{name}' not found")
    try:
        real_name = engine.commit_preview(name, req.save_path, req.auto_organize)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Transfer '{name}' not found")
    return {"name": real_name}


def _default_save_path() -> str:
    """
    The real default for a new download's save location: a sibling
    "incomplete" folder next to the configured Plex/Jellyfin library, if
    that library is actually configured AND genuinely reachable from
    here - same mount means the completion move becomes an instant
    rename instead of a slow cross-filesystem copy. DOWNLOAD_DIR_INCOMPLETE
    (a plain local folder) is the fallback, not the default: it's meant
    to catch the "Plex isn't set up, or its path isn't reachable from
    this machine" cases, not to be where every download lands regardless
    of a real, working media library being configured - confirmed live,
    that's exactly what it was doing before this fix.

    A filesystem path can still exist even when the media server itself
    is down or misconfigured (e.g. a wrong Plex URL doesn't take the
    underlying NFS/SMB share with it) - confirmed live, typing a wrong
    Plex IP left this still defaulting to the Plex-adjacent folder,
    which isn't what a user expects once they know Plex itself is
    unreachable. If a media server is actually configured, its own
    reachability gates this too, not just the raw filesystem check - a
    short timeout so a slow/down server doesn't stall opening the
    add-torrent dialog; if it's not configured at all, there's no
    server to check and the plain filesystem check stands alone.
    """
    # Read straight from the config file, not the MEDIA_DIR_MOVIES/
    # MEDIA_DIR_TV/DOWNLOAD_DIR_INCOMPLETE module-level constants -
    # those are frozen once at daemon startup (see config.py), so a
    # PATCH /config change to any of them wouldn't be reflected here
    # until the whole app restarted. Confirmed live: changed these via
    # the API, the file on disk was correct, but the running daemon
    # kept computing the default from the stale in-memory value anyway.
    cfg = load_config()
    plex_url = cfg.get('plex_url', '')
    plex_token = cfg.get('plex_token', '')
    jellyfin_url = cfg.get('jellyfin_url', '')
    jellyfin_key = cfg.get('jellyfin_api_key', '')
    media_dir_movies = cfg.get('media_dir_movies', '')
    media_dir_tv = cfg.get('media_dir_tv', '')
    download_dir_incomplete = cfg.get('download_dir_incomplete') or DOWNLOAD_DIR_INCOMPLETE

    server_configured = bool(plex_url or jellyfin_url)
    server_reachable = False
    if plex_url:
        try:
            server_reachable = server_reachable or check_plex(plex_url, plex_token, timeout=2.0)['reachable']
        except Exception:
            pass
    if jellyfin_url:
        try:
            server_reachable = server_reachable or check_jellyfin(jellyfin_url, jellyfin_key, timeout=2.0)['reachable']
        except Exception:
            pass
    if server_configured and not server_reachable:
        return download_dir_incomplete

    for library_root in (media_dir_movies, media_dir_tv):
        if not library_root:
            continue
        parent = os.path.dirname(library_root.rstrip('\\/'))
        if not parent:
            continue
        candidate = os.path.join(parent, 'incomplete')
        if os.path.isdir(candidate):
            return candidate
    return download_dir_incomplete


@app.get("/disk-space", dependencies=[Depends(_require_api_key)])
def get_disk_space(path: Optional[str] = None) -> dict:
    """
    Free/total bytes for a save-location path, defaulting to the real
    Plex-adjacent incomplete folder when one is configured and reachable
    (see _default_save_path), falling back to Hydra's plain local
    download directory otherwise. Walks up to the nearest existing
    parent directory if the exact path doesn't exist yet (e.g. the user
    is still typing it).
    """
    default_path = _default_save_path()
    check_path = path or default_path
    seen = set()
    while check_path and not os.path.isdir(check_path) and check_path not in seen:
        seen.add(check_path)
        parent = os.path.dirname(check_path.rstrip('\\/'))
        check_path = parent if parent and parent != check_path else default_path
    try:
        usage = shutil.disk_usage(check_path)
        return {"path": path or default_path, "free": usage.free, "total": usage.total}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/check-path", dependencies=[Depends(_require_api_key)])
def check_path(path: str) -> dict:
    """Does this exact folder exist and is it a directory, from Hydra's own
    point of view. Used to verify Movies/TV/download-folder fields in
    Settings - especially the ones auto-filled from Plex/Jellyfin, since
    a path a media server reports (e.g. from inside its own Docker
    container) is not guaranteed to be a real path on the host Hydra
    actually runs on.

    writable: whether Hydra's user may put files there. A library folder that
    isn't passes every other check, and then filing fails with only a line in
    the log: likely once the container runs as a normal user (PUID)."""
    exists = bool(path) and os.path.isdir(path)
    return {"path": path, "exists": exists, "writable": exists and os.access(path, os.W_OK | os.X_OK)}


def _local_plex_identity():
    """The machine id of a Plex running on this same computer, if there is
    one: /identity needs no token. Inside Docker this is the container, so
    usually nothing, and sign-in falls back to the addresses plex.tv knows."""
    try:
        r = _requests_lib.get('http://localhost:32400/identity',
                              headers={'Accept': 'application/json'}, timeout=1.5)
        return r.json().get('MediaContainer', {}).get('machineIdentifier')
    except Exception:
        return None


@app.get("/indexer/local", dependencies=[Depends(_require_api_key)])
def indexer_local() -> dict:
    """A Jackett or Prowlarr on this same computer, for the one-click button
    in Settings. Says what was found and whether it answers; never the key."""
    import indexer_finder
    return {"found": indexer_finder.found()}


@app.post("/indexer/local/use", dependencies=[Depends(_require_api_key)])
def indexer_local_use(req: IndexerChoice) -> dict:
    """Save the address and key of the Jackett/Prowlarr found on this computer."""
    import indexer_finder
    hit = indexer_finder.use(req.kind)
    if not hit:
        raise HTTPException(status_code=404, detail=f"No {req.kind.capitalize()} answering on this computer")
    url, key = hit
    save_config_values({'indexing_server': url, 'jackett_api_key': key})
    logger.info(f"Search set up with the {req.kind.capitalize()} on this computer at {url}")
    return {"kind": req.kind, "url": url}


@app.post("/plex/signin", dependencies=[Depends(_require_api_key)])
def plex_signin_start() -> dict:
    """Step 1 of Sign in with Plex: the page where the person approves Hydra."""
    import plex_signin
    cid = plex_signin.client_id(load_config(), save_config_values)
    try:
        return plex_signin.start(cid, VERSION)
    except Exception as e:
        logger.warning(f'Plex sign-in could not start: {e}')
        raise HTTPException(status_code=502, detail="Couldn't reach plex.tv. Is this computer online?")


@app.get("/plex/signin/{pin_id}", dependencies=[Depends(_require_api_key)])
def plex_signin_check(pin_id: str) -> dict:
    """Step 2, polled: 'waiting', 'expired', or 'done' with the account's servers."""
    import plex_signin
    cid = plex_signin.client_id(load_config(), save_config_values)
    try:
        return plex_signin.check(pin_id, cid, VERSION, _local_plex_identity())
    except Exception as e:
        logger.warning(f'Plex sign-in check failed: {e}')
        raise HTTPException(status_code=502, detail="Couldn't reach plex.tv. Is this computer online?")


@app.post("/plex/signin/{pin_id}/choose", dependencies=[Depends(_require_api_key)])
def plex_signin_choose(pin_id: str, req: PlexChoice) -> dict:
    """Step 3: keep the server, at the first of its addresses that answers."""
    import plex_signin
    try:
        got = plex_signin.choose(pin_id, req.server_id, check_plex)
    except LookupError as e:
        raise HTTPException(status_code=410, detail=str(e))
    except ConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    save_config_values({'plex_url': got['url'], 'plex_token': got['token']})
    logger.info(f"Signed in with Plex: {got['name']} at {got['url']}")
    return {'name': got['name'], 'url': got['url']}


@app.get("/plex/libraries", dependencies=[Depends(_require_api_key)])
def plex_libraries() -> dict:
    """List the current Plex server's libraries (name, type, path) using
    the Plex URL/token already saved in Settings - powers the 'Detect
    from Plex' button so nobody has to hand-type a library folder path
    they may not even know off the top of their head.

    The path Plex reports is Plex's own view of it, which for a
    Dockerized Plex (extremely common - LinuxServer.io images, TrueNAS
    Scale apps, Unraid, Synology) is the path *inside its container*,
    not necessarily the real path on the host Hydra runs on. Returned
    as-is; the frontend checks it against /check-path and explains the
    mismatch if there is one, rather than silently trusting it."""
    import requests as _requests
    cfg = load_config()
    url = (cfg.get('plex_url') or '').rstrip('/')
    token = cfg.get('plex_token') or ''
    if not url or not token:
        raise HTTPException(status_code=400, detail="Plex URL and token must be set in Settings first")

    try:
        resp = _requests.get(
            f"{url}/library/sections",
            params={"X-Plex-Token": token},
            headers={"Accept": "application/json"},
            timeout=10,
        )
        resp.raise_for_status()
        sections = resp.json().get('MediaContainer', {}).get('Directory', [])
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Couldn't reach Plex: {e}")

    libraries = []
    for s in sections:
        locations = s.get('Location') or []
        if not locations:
            continue
        libraries.append({
            'name': s.get('title', ''),
            'type': s.get('type', ''),  # 'movie', 'show', etc.
            'path': locations[0].get('path', ''),
        })
    return {"libraries": libraries}


@app.get("/jellyfin/libraries", dependencies=[Depends(_require_api_key)])
def jellyfin_libraries() -> dict:
    """Same as /plex/libraries but for Jellyfin - lists libraries via
    /Library/VirtualFolders using the Jellyfin URL/API key already saved
    in Settings. Same Docker-path caveat applies."""
    import requests as _requests
    cfg = load_config()
    url = (cfg.get('jellyfin_url') or '').rstrip('/')
    api_key = cfg.get('jellyfin_api_key') or ''
    if not url or not api_key:
        raise HTTPException(status_code=400, detail="Jellyfin URL and API key must be set in Settings first")

    try:
        resp = _requests.get(
            f"{url}/Library/VirtualFolders",
            headers=jellyfin_headers(api_key),
            timeout=10,
        )
        resp.raise_for_status()
        folders = resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Couldn't reach Jellyfin: {e}")

    libraries = []
    for f in folders if isinstance(folders, list) else []:
        locations = f.get('Locations') or []
        if not locations:
            continue
        libraries.append({
            'name': f.get('Name', ''),
            'type': (f.get('CollectionType') or '').lower(),  # 'movies', 'tvshows', etc.
            'path': locations[0],
        })
    return {"libraries": libraries}


@app.post("/transfers/{name}/pause", dependencies=[Depends(_require_api_key)])
def pause_transfer(name: str) -> dict:
    """Pause a transfer."""
    if store.get(name) is None:
        raise HTTPException(status_code=404, detail=f"Transfer '{name}' not found")
    engine.pause(name)
    return {"ok": True}


@app.post("/transfers/{name}/resume", dependencies=[Depends(_require_api_key)])
def resume_transfer(name: str) -> dict:
    """Resume a paused transfer."""
    if store.get(name) is None:
        raise HTTPException(status_code=404, detail=f"Transfer '{name}' not found")
    if load_config().get('vpn_required', False) and not engine.vpn_ip:
        raise HTTPException(status_code=409, detail="VPN kill switch is on but no VPN is connected")
    engine.resume(name)
    return {"ok": True}


@app.post("/transfers/bulk", dependencies=[Depends(_require_api_key)])
def transfers_bulk(req: TransfersBulkRequest) -> dict:
    """Remove, pause or resume several transfers. One that fails doesn't stop
    the rest: it comes back in 'failed'. Names already gone are in 'missing'."""
    if req.action not in ('remove', 'pause', 'resume'):
        raise HTTPException(status_code=400, detail="action must be remove, pause or resume")
    if req.delete_files and req.action != 'remove':
        raise HTTPException(status_code=400, detail="delete_files only goes with remove")
    if req.action == 'resume' and load_config().get('vpn_required', False) and not engine.vpn_ip:
        raise HTTPException(status_code=409, detail="VPN kill switch is on but no VPN is connected")
    done, missing, failed = 0, [], []
    for name in dict.fromkeys(req.names):
        if store.get(name) is None:
            missing.append(name)
            continue
        try:
            if req.action == 'remove':
                engine.remove(name, req.delete_files)
            elif req.action == 'pause':
                engine.pause(name)
            else:
                engine.resume(name)
            done += 1
        except Exception as e:
            logger.warning(f"Transfers {req.action} failed for '{name}': {e}")
            failed.append(name)
    logger.info(f"Transfers: {req.action} {done} torrent(s)" + (", files deleted" if req.delete_files else ""))
    return {'done': done, 'missing': missing, 'failed': failed}


@app.delete("/transfers/{name}", dependencies=[Depends(_require_api_key)])
def delete_transfer(name: str, delete_files: bool = False) -> dict:
    """
    Remove a transfer.
    Pass ?delete_files=true to also wipe the downloaded files from disk.
    """
    if store.get(name) is None:
        raise HTTPException(status_code=404, detail=f"Transfer '{name}' not found")
    engine.remove(name, delete_files)
    return {"ok": True}


# ---------------------------------------------------------------------------
# File priority endpoints
# ---------------------------------------------------------------------------

@app.get("/transfers/{name}/files", dependencies=[Depends(_require_api_key)])
def get_transfer_files(name: str) -> List[TorrentFile]:
    """
    List all files in a torrent with their current download priority.
    priority: 0 = skip, 1 = normal, 7 = high
    Returns 409 if metadata is not yet available (magnet still resolving).
    """
    if store.get(name) is None:
        raise HTTPException(status_code=404, detail=f"Transfer '{name}' not found")

    handle = store.get_handle(name)
    if handle is None:
        raise HTTPException(status_code=409, detail="Torrent handle not available - metadata may still be fetching")

    try:
        ti = handle.get_torrent_info()
    except Exception as e:
        raise HTTPException(status_code=409, detail=f"Torrent info not available: {e}")

    files_obj = ti.files()
    num_files = files_obj.num_files()

    try:
        priorities = list(handle.file_priorities())
    except Exception:
        priorities = [1] * num_files

    result = []
    for i in range(num_files):
        result.append(TorrentFile(
            index=i,
            path=files_obj.file_path(i),
            size=int(files_obj.file_size(i)),
            priority=priorities[i] if i < len(priorities) else 1,
        ))

    return result


@app.get("/transfers/{name}/peers", dependencies=[Depends(_require_api_key)])
def get_transfer_peers(name: str) -> List[PeerInfo]:
    """
    List currently connected peers for a transfer: IP, country, client,
    per-peer speed, and whether they're also running Hydra.
    """
    if store.get(name) is None:
        raise HTTPException(status_code=404, detail=f"Transfer '{name}' not found")
    return [PeerInfo(**p) for p in engine.get_peer_info(name)]


@app.get("/peers", dependencies=[Depends(_require_api_key)])
def get_all_peers() -> List[dict]:
    """Peers of every active transfer in one call, for the dashboard map:
    [{"transfer": name, "status": status, "peers": [...]}]. The map used to
    ask /transfers/{name}/peers once per active transfer every 5 seconds,
    and with 25 or so seeding torrents that alone ran into the rate limit,
    which then also refused the user's own clicks. Same rule for "active" as
    the map: not paused, not held by the kill switch, not failed."""
    result = []
    for t in store.snapshot():
        if t.get('vpn_paused') or t.get('status') in ('Failed', 'Paused'):
            continue
        # A seeding torrent with nobody connected has no peers to show. With
        # 30,000 seeding torrents, asking each for its peer list every 5 s
        # was 30,000 libtorrent calls per map refresh.
        if t.get('status') == 'Seeding' and not t.get('peers') and not t.get('seeds'):
            continue
        result.append({
            'transfer': t['name'],
            'status': t.get('status'),
            'peers': [PeerInfo(**p).model_dump() for p in engine.get_peer_info(t['name'])],
        })
    return result


# ---------------------------------------------------------------------------
# Seeding tab
#
# Built for tens of thousands of torrents: the browser never gets the whole
# list, only a summary and one page of rows. Transfers sending every torrent
# on every update is what froze the UI at 30,000 (benchmarks/seeding-30k).
# ---------------------------------------------------------------------------

_SEED_FILTERS = ('all', 'owed', 'done', 'problems', 'earning', 'attention', 'failed', 'unregistered')
# Most rows one request returns ("show more" grows the list to this). Never
# the whole list: past this, narrow it down with a filter or search.
_SEED_PAGE_MAX = 1000
_SEED_SORTS = {
    'name': lambda r: r['name'].lower(),
    'size': lambda r: r['size'],
    'seeds': lambda r: r['seeds'],
    'peers': lambda r: r['peers'],
    'uploaded': lambda r: r['uploaded'],
    'ratio': lambda r: r['ratio'],
    'seeded': lambda r: r['seeded'] or 0,
    # nothing owed < owed N seconds < owed but the tracker has no rule
    'owes': lambda r: 0 if r['owed'] is None else 1e12 if r['owed'] < 0 else r['owed'],
    'up': lambda r: r['speed_up'],
    'added': lambda r: r['added'] or 0,
}


def _seed_tags(row: dict) -> set:
    """What a Seeding-tab row counts as. owed: still owes its tracker seeding
    time (or its tracker has no rule and it is private). done: owes nothing,
    so it may be removed. problems: failed or erroring. earning: uploading
    now. attention: problems, or owed but paused (heading for a hit-and-run)."""
    tags = set()
    if row['problem']:
        tags.update(('problems', 'failed', 'attention'))
    elif row.get('tracker_state') == 'unregistered':
        tags.update(('problems', 'unregistered', 'attention'))
    elif row['owed'] is not None:
        tags.add('owed')
        if row['paused']:
            tags.add('attention')
    else:
        tags.add('done')
    if row['speed_up'] > 0:
        tags.add('earning')
    return tags


@app.get("/seeding/summary", dependencies=[Depends(_require_api_key)])
def seeding_summary(filter: str = 'all', q: str = '') -> dict:
    """Counts for the Seeding tab: totals, and one line per tracker. With a
    filter or search, each tracker also says how many of its torrents match
    ('matching'), so the tab can show them without fetching any rows."""
    if filter not in _SEED_FILTERS:
        raise HTTPException(status_code=400, detail=f"filter must be one of {', '.join(_SEED_FILTERS)}")
    needle = q.strip().lower()
    totals = {'torrents': 0, 'uploaded': 0, 'speed_up': 0.0, 'trackers': 0, 'matching': 0,
              'owed': 0, 'done': 0, 'problems': 0, 'earning': 0, 'attention': 0,
              'failed': 0, 'unregistered': 0, 'tracker_errors': 0}
    trackers: dict = {}
    for r in engine.seeding_rows():
        tags = _seed_tags(r)
        tr = trackers.setdefault(r['tracker'], {
            'tracker': r['tracker'], 'torrents': 0, 'uploaded': 0, 'speed_up': 0.0, 'matching': 0,
            'private': False, 'owed': 0, 'done': 0, 'problems': 0, 'earning': 0, 'attention': 0,
            'failed': 0, 'unregistered': 0, 'tracker_errors': 0, 'tracker_msg': '', 'tracker_net': False})
        if (filter == 'all' or filter in tags) and (not needle or needle in r['name'].lower()):
            tr['matching'] += 1
            totals['matching'] += 1
        for agg in (totals, tr):
            agg['torrents'] += 1
            agg['uploaded'] += r['uploaded']
            agg['speed_up'] += r['speed_up']
            for tag in tags:
                agg[tag] += 1
            if r['tracker_state'] == 'error':
                agg['tracker_errors'] += 1
        if r['tracker_state'] == 'error' and (not tr['tracker_msg'] or (tr['tracker_net'] and not r['tracker_net'])):
            # One example of what it says; the tracker's own words beat
            # "can't reach the tracker" (some addresses fail, others answer).
            tr['tracker_msg'] = r['tracker_msg']
            tr['tracker_net'] = r['tracker_net']
        tr['private'] = tr['private'] or r['private']
    totals['trackers'] = len(trackers)
    rules = _normalize_tracker_rules(load_config().get('tracker_rules'))
    for tr in trackers.values():
        tr['rule_hours'] = _rule_hours_for(tr['tracker'], rules)
    return {'totals': totals,
            'trackers': sorted(trackers.values(), key=lambda t: (-t['torrents'], t['tracker']))}


def _seed_matching(tracker: Optional[str], filter: str, q: str) -> list:
    """The Seeding-tab rows a tracker / filter / search selects."""
    if filter not in _SEED_FILTERS:
        raise HTTPException(status_code=400, detail=f"filter must be one of {', '.join(_SEED_FILTERS)}")
    needle = q.strip().lower()
    return [r for r in engine.seeding_rows()
            if (tracker is None or r['tracker'] == tracker)
            and (filter == 'all' or filter in _seed_tags(r))
            and (not needle or needle in r['name'].lower())]


@app.get("/seeding/list", dependencies=[Depends(_require_api_key)])
def seeding_list(tracker: Optional[str] = None, filter: str = 'all', q: str = '',
                 sort: str = 'name', dir: str = 'asc', offset: int = 0, limit: int = 100) -> dict:
    """One page of Seeding-tab rows. tracker: a tracker host ('' = unknown,
    omitted = all trackers); filter: all, owed, done, problems, earning or
    attention; q: part of the name; sort: name, size, seeds, peers, uploaded,
    ratio, seeded, owes, up or added."""
    if sort not in _SEED_SORTS:
        raise HTTPException(status_code=400, detail=f"sort must be one of {', '.join(_SEED_SORTS)}")
    offset = max(0, offset)
    limit = max(1, min(limit, _SEED_PAGE_MAX))
    rows = _seed_matching(tracker, filter, q)
    rows.sort(key=_SEED_SORTS[sort], reverse=(dir == 'desc'))
    return {'total': len(rows), 'offset': offset, 'rows': rows[offset:offset + limit]}


@app.post("/seeding/bulk", dependencies=[Depends(_require_api_key)])
def seeding_bulk(req: SeedingBulkRequest) -> dict:
    """Pause, resume, recheck or remove (keeping the files) the selected
    torrents. Returns how many it acted on and the names it could not find."""
    if req.action not in ('pause', 'resume', 'recheck', 'remove'):
        raise HTTPException(status_code=400, detail="action must be pause, resume, recheck or remove")
    if bool(req.names) == bool(req.match):
        raise HTTPException(status_code=400, detail="give either names or match")
    if req.match is not None:
        # "Select all matching": decided now, from the current state, so a
        # torrent that changed (say it finished owing time) since the page
        # was drawn is judged by what it is now.
        engine._seeding_cache = None
        skip = set(req.exclude)
        names = [r['name'] for r in _seed_matching(req.match.tracker, req.match.filter, req.match.q)
                 if r['name'] not in skip]
    else:
        names = req.names
    done, missing = 0, []
    for name in names:
        if store.get(name) is None:
            missing.append(name)
            continue
        try:
            failed = (store.get(name) or {}).get('status') == 'Failed'
            if req.action in ('recheck', 'resume') and failed:
                if not engine.retry_failed_seed(name):
                    missing.append(name)
                    continue
            elif req.action == 'pause':
                engine.pause(name)
            elif req.action == 'resume':
                engine.resume(name)
            elif req.action == 'remove':
                engine.remove(name, delete_files=False)
            else:
                handle = store.get_handle(name)
                if handle is None:
                    missing.append(name)
                    continue
                handle.force_recheck()
            done += 1
        except Exception as e:
            logger.warning(f"Seeding {req.action} failed for '{name}': {e}")
            missing.append(name)
    engine._seeding_cache = None
    logger.info(f"Seeding tab: {req.action} {done} torrent(s)")
    return {'done': done, 'missing': missing}


# ---------------------------------------------------------------------------
# Import from qBittorrent (qbit_import.py reads, TorrentEngine.import_qbit adds)
# ---------------------------------------------------------------------------

_qbit_job: dict = {'phase': 'idle'}
_qbit_job_lock = threading.Lock()


def _qbit_rules(req: QbitImportRequest) -> list:
    rules = []
    for pair in req.remap:
        if len(pair) != 2 or not str(pair[0]).strip():
            raise HTTPException(status_code=400, detail="each path mapping is [from, to]")
        rules.append((str(pair[0]).strip(), str(pair[1]).strip()))
    return rules


def _qbit_folder(path: str) -> str:
    path = os.path.normpath(os.path.expanduser((path or '').strip()))
    if not os.path.isdir(path):
        raise HTTPException(status_code=400, detail=f"Folder not found: {path}")
    return path


def _start_qbit_job(phase: str, work) -> dict:
    if not engine.restored.is_set():
        raise HTTPException(status_code=409, detail="Hydra is still loading its own torrents: try again in a moment")
    with _qbit_job_lock:
        if _qbit_job.get('phase') in ('scanning', 'importing'):
            raise HTTPException(status_code=409, detail="An import is already running")
        _qbit_job.clear()
        _qbit_job.update(phase=phase, done=0, total=0, started=time.time())

    def run():
        try:
            work()
        except Exception as e:
            logger.error(f"qBittorrent import failed: {e}")
            _qbit_job.update(phase='error', error=str(e))
    threading.Thread(target=run, daemon=True, name=f"qbit-{phase}").start()
    return _qbit_public_job()


def _qbit_public_job() -> dict:
    return {k: v for k, v in _qbit_job.items() if k != 'items'}


@app.get("/import/qbit/candidates", dependencies=[Depends(_require_api_key)])
def qbit_candidates() -> dict:
    """qBittorrent BT_backup folders found in the usual places."""
    import qbit_import
    out = []
    for d in qbit_import.candidate_dirs():
        try:
            n = sum(1 for e in os.scandir(d) if e.name.endswith(qbit_import.FASTRESUME))
        except OSError:
            n = 0
        out.append({'path': d, 'torrents': n})
    # The question on an empty Transfers page. None: ask again in a moment, the
    # saved torrents aren't loaded yet, so "empty" would be a guess.
    offer = None
    if engine.restored.is_set():
        unwanted = store.all_names() or load_config().get('qbit_offer') is False
        offer = 0 if unwanted else max((f['torrents'] for f in out), default=0)
    return {'folders': out, 'offer': offer, 'running': qbit_import.is_running()}


@app.post("/import/qbit/no-thanks", dependencies=[Depends(_require_api_key)])
def qbit_no_thanks() -> dict:
    """Don't offer the import again. It stays in Settings."""
    save_config_values({'qbit_offer': False})
    return {'ok': True}


@app.post("/import/qbit/scan", dependencies=[Depends(_require_api_key)])
def qbit_scan(req: QbitImportRequest) -> dict:
    """Read the folder and say what an import would do. Changes nothing."""
    import qbit_import
    folder, rules = _qbit_folder(req.path), _qbit_rules(req)

    def work():
        known = engine.known_hashes()
        items = qbit_import.scan(folder, rules, req.check_files, known,
                                 progress=lambda d, n: _qbit_job.update(done=d, total=n))
        _qbit_job.update(phase='ready', items=items, folder=folder, rules=rules,
                         summary=qbit_import.summarize(items))
    return _start_qbit_job('scanning', work)


@app.post("/import/qbit/start", dependencies=[Depends(_require_api_key)])
def qbit_start(req: QbitImportRequest) -> dict:
    """Import what the last scan found (same folder and path mapping)."""
    folder, rules = _qbit_folder(req.path), _qbit_rules(req)
    with _qbit_job_lock:
        ready = (_qbit_job.get('phase') == 'ready' and _qbit_job.get('folder') == folder
                 and _qbit_job.get('rules') == rules)
        items = _qbit_job.get('items') if ready else None
        summary = _qbit_job.get('summary') if ready else None
    if items is None:
        raise HTTPException(status_code=409, detail="Scan the folder first, with the same path mapping")

    def work():
        _qbit_job.update(summary=summary)
        # Importing a library is what big seeders do: the Seeding tab is where
        # it lands (unless the user turned the tab off themselves).
        _auto_enable_seeding_tab('import')
        result = engine.import_qbit(items, progress=lambda d, n: _qbit_job.update(done=d, total=n),
                                    start_paused=req.start_paused)
        engine._seeding_cache = None
        _qbit_job.update(phase='done', result=result)
    return _start_qbit_job('importing', work)


@app.get("/import/qbit/job", dependencies=[Depends(_require_api_key)])
def qbit_job() -> dict:
    return _qbit_public_job()


@app.get("/stats/countries", dependencies=[Depends(_require_api_key)])
def get_country_stats() -> dict:
    """Lifetime per-country totals for the passport map:
    {"since": ts, "total": n, "countries": {"IS": {"name", "first_seen",
    "last_seen", "peers", "down", "up", "best_down", "best_up",
    "clients": {"qBittorrent": n}}}}. Aggregates only, no IPs."""
    return engine.country_stats.snapshot()


@app.post("/transfers/{name}/files", dependencies=[Depends(_require_api_key)])
def set_file_priorities(name: str, req: SetFilePrioritiesRequest) -> dict:
    """
    Set download priority for one or more files within a torrent.
    Send a list of {index, priority} pairs.  Priority 0 = skip, 1 = normal, 7 = high.
    """
    if store.get(name) is None:
        raise HTTPException(status_code=404, detail=f"Transfer '{name}' not found")

    handle = store.get_handle(name)
    if handle is None:
        raise HTTPException(status_code=409, detail="Torrent handle not available")

    try:
        current_priorities = list(handle.file_priorities())
    except Exception:
        current_priorities = []

    for item in req.files:
        idx = item.index
        prio = max(0, min(7, item.priority))
        while len(current_priorities) <= idx:
            current_priorities.append(1)
        current_priorities[idx] = prio

    try:
        handle.prioritize_files(current_priorities)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to set priorities: {e}")

    # commit_preview() needs to know "did the frontend ever explicitly
    # set file selection for this torrent" - see its own comment for why
    # this can't just re-read handle.file_priorities() back from
    # libtorrent (prioritize_files() is a fire-and-forget async call
    # into the session's internal engine; nothing guarantees the change
    # has actually landed by the time a caller reads it back a moment
    # later, and re-querying it raced in practice - confirmed live: a
    # user's real file exclusions were silently overridden back to
    # "download everything" because the immediately-following commit
    # read priorities back before this call's effect had landed).
    store.update(name, file_priorities_set=True)

    return {"ok": True, "updated": len(req.files)}


# ---------------------------------------------------------------------------
# RSS Auto-Download endpoints
# ---------------------------------------------------------------------------

@app.get("/rss/rules", dependencies=[Depends(_require_api_key)])
def list_rss_rules() -> List[RssRule]:
    """List all RSS auto-download rules (matched_titles stripped from list view)."""
    rules = rss_poller.get_all()
    return [
        RssRule(**{k: v for k, v in r.items() if k != 'matched_titles'}, matched_titles=[])
        for r in rules
    ]


@app.get("/rss/rules/{rule_id}", dependencies=[Depends(_require_api_key)])
def get_rss_rule(rule_id: str) -> RssRule:
    """Get a single rule, including its full matched_titles history (the
    list view strips that field to keep the list payload small)."""
    rule = rss_poller.get_one(rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    return RssRule(**rule)


@app.post("/rss/rules", status_code=201, dependencies=[Depends(_require_api_key)])
def add_rss_rule(req: AddRssRuleRequest) -> RssRule:
    """Create a new RSS watch rule. Triggers an immediate background check."""
    rule = rss_poller.add_rule(req.name, req.quality, req.query,
                               season=req.season, episode_mode=req.episode_mode,
                               start_episode=req.start_episode)
    return RssRule(**rule)


@app.patch("/rss/rules/{rule_id}", dependencies=[Depends(_require_api_key)])
def patch_rss_rule(rule_id: str, req: PatchRssRuleRequest) -> RssRule:
    """Enable/disable or change quality for an existing rule."""
    rule = rss_poller.patch_rule(rule_id, enabled=req.enabled, quality=req.quality)
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    return RssRule(**rule)


@app.delete("/rss/rules/{rule_id}", status_code=204, dependencies=[Depends(_require_api_key)])
def delete_rss_rule(rule_id: str) -> None:
    """Delete an RSS watch rule."""
    if not rss_poller.delete_rule(rule_id):
        raise HTTPException(status_code=404, detail="Rule not found")


@app.post("/rss/rules/{rule_id}/check-now", status_code=202, dependencies=[Depends(_require_api_key)])
def check_rule_now(rule_id: str) -> dict:
    """Trigger an immediate Jackett check for this rule in the background."""
    if not rss_poller.get_one(rule_id):
        raise HTTPException(status_code=404, detail="Rule not found")
    rss_poller.check_now(rule_id)
    return {"accepted": True}


@app.get("/static/{filename}", include_in_schema=False)
def serve_static(filename: str) -> FileResponse:
    """Serve static assets (logo, etc.)."""
    static_dir = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static'))
    # os.path.basename() already strips any directory component from
    # filename (on both '/' and '\' separators), but CodeQL's path-injection
    # check doesn't credit that alone as a full sanitizer - and it's right
    # not to take it on faith. realpath + an explicit "still under
    # static_dir" check afterward is the actually-verifiable version: no
    # matter what filename resolves to, if it didn't land inside static_dir,
    # refuse it outright instead of trusting the join.
    file_path = os.path.realpath(os.path.join(static_dir, os.path.basename(filename)))
    if (not file_path.startswith(static_dir + os.sep)
            or not os.path.isfile(file_path)
            or file_path == os.path.join(static_dir, 'index.html')):
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(file_path)


@app.get("/flags/{code}.svg", include_in_schema=False)
def serve_flag(code: str) -> FileResponse:
    """Country flag for the peer list, from the copy bundled in static/flags
    (flag-icons, MIT). Served by Hydra itself so a peer list never makes the
    browser contact a third-party image host outside the VPN-bound session.

    Like /static, no API key: an <img> tag can't send one, and these are fixed
    public images. Only a two-letter lower-case code is accepted, the path is
    re-checked to stay inside static/flags, and the response is locked down
    (an SVG can in principle carry script, so it may not run any if opened
    directly).
    """
    if not (len(code) == 2 and code.isascii() and code.isalpha() and code.islower()):
        raise HTTPException(status_code=404, detail="Not found")
    flags_dir = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'flags'))
    file_path = os.path.realpath(os.path.join(flags_dir, code + '.svg'))
    if not file_path.startswith(flags_dir + os.sep) or not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(
        file_path,
        media_type='image/svg+xml',
        headers={
            'Cache-Control': 'public, max-age=86400',
            'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; sandbox",
            'X-Content-Type-Options': 'nosniff',
        },
    )


@app.get("/", include_in_schema=False)
def root_redirect() -> RedirectResponse:
    """Bare https://host:8765/ used to 404; send people to the UI instead."""
    return RedirectResponse(url="/ui")


# ---------------------------------------------------------------------------
# Optional web UI password (see ui_auth.py for the design)
# ---------------------------------------------------------------------------

_login_throttle = ui_auth.LoginThrottle()


def _ui_login_needed(request: Request) -> bool:
    """True if this request must sign in before it may receive the API key.

    No password set: never (the old behaviour). The desktop app's own window
    talks to its daemon over loopback and is exempt in desktop mode only -
    a server install behind a same-host reverse proxy also arrives from
    loopback, so exempting loopback there would make the password useless.
    """
    cfg = load_config()
    if not ui_auth.password_required(cfg):
        return False
    client = request.client.host if request.client else None
    if cfg.get('desktop_mode') and ui_auth.is_loopback(client):
        return False
    token = request.cookies.get(ui_auth.COOKIE_NAME)
    return not ui_auth.check_session(token, API_KEY, cfg)


def _login_page() -> HTMLResponse:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'login.html')
    try:
        with open(path, encoding='utf-8') as f:
            html = f.read()
    except FileNotFoundError:
        html = "<h1>Sign in required</h1><p>static/login.html is missing.</p>"
    return HTMLResponse(content=html, status_code=401,
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.post("/login", include_in_schema=False)
async def login(request: Request) -> JSONResponse:
    ip = request.client.host if request.client else "unknown"
    wait = _login_throttle.retry_after(ip)
    if wait:
        return JSONResponse({"detail": f"Too many attempts. Try again in {wait} seconds."},
                            status_code=429, headers={"Retry-After": str(wait)})
    try:
        body = await request.json()
        password = str(body.get('password', ''))
    except Exception:
        password = ''
    cfg = load_config()
    if not ui_auth.password_required(cfg):
        return JSONResponse({"ok": True})
    if not password or not ui_auth.check_password(password, cfg):
        _login_throttle.record_failure(ip)
        logger.warning(f"Failed web UI sign-in from {ip}")
        return JSONResponse({"detail": "Wrong password."}, status_code=401)
    _login_throttle.reset(ip)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        ui_auth.COOKIE_NAME, ui_auth.make_session(API_KEY, cfg),
        max_age=ui_auth.SESSION_TTL, httponly=True, samesite='strict',
        secure=request.url.scheme == 'https', path='/',
    )
    return resp


@app.post("/logout", include_in_schema=False)
def logout() -> JSONResponse:
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(ui_auth.COOKIE_NAME, path='/')
    return resp


@app.post("/ui-password", dependencies=[Depends(_require_api_key)])
async def set_ui_password(request: Request) -> dict:
    """Set, change or remove (empty password) the web UI password."""
    try:
        body = await request.json()
        password = str(body.get('password', ''))
    except Exception:
        raise HTTPException(status_code=400, detail="Send {\"password\": \"...\"}")
    if ui_auth.env_password():
        raise HTTPException(status_code=409,
                            detail=f"The password is set by the {ui_auth.ENV_VAR} environment "
                                   "variable. Change it there and restart Hydra.")
    if password and len(password) < ui_auth.MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400,
                            detail=f"Use at least {ui_auth.MIN_PASSWORD_LENGTH} characters.")
    try:
        if password:
            cfg = save_config_values({'ui_password_hash': ui_auth.hash_password(password)})
        else:
            cfg = save_config_values(remove=('ui_password_hash',))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to write config: {e}")
    logger.info("Web UI password " + ("set" if password else "removed"))
    # Hand the browser that just changed it a fresh session, so setting a
    # password does not immediately lock out the person who set it.
    resp = JSONResponse({"password_set": bool(password)})
    if password:
        resp.set_cookie(
            ui_auth.COOKIE_NAME, ui_auth.make_session(API_KEY, cfg),
            max_age=ui_auth.SESSION_TTL, httponly=True, samesite='strict',
            secure=request.url.scheme == 'https', path='/',
        )
    else:
        resp.delete_cookie(ui_auth.COOKIE_NAME, path='/')
    return resp


@app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
def web_ui(request: Request) -> HTMLResponse:
    """Serve the single-page Web UI with the API key embedded (or the
    sign-in page first, if a web UI password is set)."""
    if _ui_login_needed(request):
        return _login_page()
    ui_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'index.html')
    try:
        with open(ui_path, encoding='utf-8') as f:
            html = f.read().replace('__HYDRA_API_KEY__', API_KEY)
    except FileNotFoundError:
        return HTMLResponse(content="<h1>Web UI not found</h1><p>static/index.html is missing.</p>", status_code=404)
    return HTMLResponse(content=html, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/download/tray", include_in_schema=False)
def download_tray(request: Request) -> StreamingResponse:
    """Serve hydra_tray.exe + pre-configured hydra_config.json as a ready-to-run zip."""
    if _ui_login_needed(request):
        return JSONResponse({"detail": "Sign in at /ui first."}, status_code=401)
    exe_path = os.path.join(BASE_DIR, 'hydra_tray.exe')
    if not os.path.exists(exe_path):
        return JSONResponse(
            {"error": "hydra_tray.exe not found on server. Compile with PyInstaller and place in /opt/hydra/."},
            status_code=404,
        )
    tray_config = json.dumps({"daemon_api_key": API_KEY}, indent=2)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.write(exe_path, 'HydraTray/hydra_tray.exe')
        zf.writestr('HydraTray/hydra_config.json', tray_config)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type='application/zip',
        headers={'Content-Disposition': 'attachment; filename="HydraTray.zip"'},
    )


# ---------------------------------------------------------------------------
# Config endpoints
# ---------------------------------------------------------------------------

_EDITABLE_CONFIG_KEYS = frozenset({
    'plex_url', 'plex_token', 'jellyfin_url', 'jellyfin_api_key', 'jackett_api_key',
    'indexing_server', 'download_dir_incomplete', 'media_dir_movies', 'media_dir_tv',
    'download_dir_other', 'auto_move_to_plex', 'vpn_required', 'seed_ratio',
    'download_rate_limit', 'upload_rate_limit', 'peer_port', 'tracker_rules',
    'seeding_tab',
})


@app.get("/config", dependencies=[Depends(_require_api_key)])
def get_config() -> ConfigResponse:
    """Return the current daemon configuration (editable fields + API key)."""
    cfg = load_config()
    return ConfigResponse(
        plex_url=cfg.get('plex_url', ''),
        plex_token=cfg.get('plex_token', ''),
        jellyfin_url=cfg.get('jellyfin_url', ''),
        jellyfin_api_key=cfg.get('jellyfin_api_key', ''),
        jackett_api_key=cfg.get('jackett_api_key', ''),
        indexing_server=cfg.get('indexing_server', ''),
        # Falls back to the resolved default (not blank) so the field shows
        # where downloads actually land even before anyone customizes it.
        download_dir_incomplete=cfg.get('download_dir_incomplete') or DOWNLOAD_DIR_INCOMPLETE,
        media_dir_movies=cfg.get('media_dir_movies', ''),
        media_dir_tv=cfg.get('media_dir_tv', ''),
        download_dir_other=cfg.get('download_dir_other', ''),
        auto_move_to_plex=bool(cfg.get('auto_move_to_plex', True)),
        vpn_required=bool(cfg.get('vpn_required', False)),
        seed_ratio=float(cfg.get('seed_ratio', 0) or 0),
        tracker_rules=_normalize_tracker_rules(cfg.get('tracker_rules')),
        download_rate_limit=int(cfg.get('download_rate_limit', 0) or 0),
        upload_rate_limit=int(cfg.get('upload_rate_limit', 0) or 0),
        peer_port=port_from_env('HYDRA_PEER_PORT') or int(cfg.get('peer_port', 0) or 0),
        peer_port_fixed=port_from_env('HYDRA_PEER_PORT') is not None,
        seeding_tab=bool(DaemonStore.split),
        seeding_tab_choice=cfg.get('seeding_tab'),
        daemon_api_key=API_KEY,
        platform=platform.platform(),
        ui_password_source=ui_auth.password_source(cfg),
    )


@app.get("/logs/tail", dependencies=[Depends(_require_api_key)])
def get_logs_tail(lines: int = 200) -> dict:
    """
    Last N lines of the daemon log - powers the Settings "Copy diagnostic
    log" button for bug reports. Redacts every currently-configured secret
    (API key, Plex/Jellyfin/Jackett tokens) by exact value before
    returning, not by pattern-matching what a leak might look like - a
    grep across every logger.* call in this codebase turned up no line
    that logs a credential value directly, but that's a property of what's
    written today, not a guarantee for whatever gets added next. Exact-value
    redaction catches a future accidental leak of a *known* secret
    regardless of the log line's wording; it can't catch a secret it
    doesn't know about (a third-party token embedded in some external
    response body, say), so this is defense in depth, not a substitute for
    keeping logger.* calls credential-free in the first place.
    """
    lines = max(1, min(lines, 1000))
    if not os.path.exists(LOG_PATH):
        return {"lines": []}
    try:
        with open(LOG_PATH, 'r', encoding='utf-8', errors='replace') as f:
            tail = f.readlines()[-lines:]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not read log: {e}")

    cfg = load_config()
    secrets = [
        API_KEY,
        cfg.get('plex_token'),
        cfg.get('jellyfin_api_key'),
        cfg.get('jackett_api_key'),
    ]
    text = ''.join(tail)
    for s in secrets:
        if s:
            text = text.replace(s, '[REDACTED]')
    return {"lines": text.splitlines()}


def _apply_live_folder_settings(updates: dict) -> None:
    """Make a changed Movies/TV/"other downloads" folder take effect now.

    config.py reads these once at import and media_organizer.py and this
    module copy them at import too, so a change in Settings was saved to disk
    but finished downloads kept being filed using the old values (or, on a
    first-time setup, were not filed at all) until Hydra was restarted.
    """
    import config as _config
    import media_organizer as _media_organizer

    this_module = sys.modules[__name__]
    for key, const, holders in (
        ('media_dir_movies', 'MEDIA_DIR_MOVIES', (_config, _media_organizer, this_module)),
        ('media_dir_tv', 'MEDIA_DIR_TV', (_config, _media_organizer, this_module)),
        ('download_dir_other', 'DOWNLOAD_DIR_OTHER', (_config, _media_organizer)),
    ):
        if key in updates:
            for holder in holders:
                setattr(holder, const, updates[key] or '')


@app.patch("/config", dependencies=[Depends(_require_api_key)])
def update_config(req: ConfigUpdate) -> dict:
    """Persist a partial config update.  Only editable keys are written."""
    cfg = load_config()
    updates = {k: v for k, v in req.model_dump(exclude_none=True).items()
               if k in _EDITABLE_CONFIG_KEYS}
    if 'peer_port' in updates and port_from_env('HYDRA_PEER_PORT') is not None:
        # The container sets the port, and publishes that one: a second value
        # saved here would never be used, only confuse the next person to look.
        updates.pop('peer_port')
    if not updates:
        return {"saved": []}
    if 'peer_port' in updates and updates['peer_port'] and not 1024 <= updates['peer_port'] <= 65535:
        raise HTTPException(status_code=400, detail="Peer port must be between 1024 and 65535 (or 0 for the default)")
    if 'tracker_rules' in updates:
        rules = updates['tracker_rules']
        for host, hours in rules.items():
            if not _tracker_host(host):
                raise HTTPException(status_code=400, detail=f"'{host}' is not a tracker address")
            if not 0 <= hours <= _MAX_RULE_HOURS:
                raise HTTPException(status_code=400, detail=f"Seeding time for {host} must be 0 to {_MAX_RULE_HOURS} hours")
        if len(rules) > 500:
            raise HTTPException(status_code=400, detail="At most 500 tracker rules")
        updates['tracker_rules'] = _normalize_tracker_rules(rules)
    if 'seeding_tab' in updates:
        updates['seeding_tab_reason'] = ''       # the user chose: no "turned on because" note
    port_changed = 'peer_port' in updates and (updates['peer_port'] or 0) != (cfg.get('peer_port') or 0)
    kill_switch_was_on = bool(cfg.get('vpn_required', False))
    try:
        cfg = save_config_values(updates)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to write config: {e}")
    logger.info(f"Config updated via API: {list(updates.keys())}")
    # Live-apply rate limits if they were changed
    if 'download_rate_limit' in updates or 'upload_rate_limit' in updates:
        engine.apply_rate_limits(
            int(cfg.get('download_rate_limit', 0) or 0),
            int(cfg.get('upload_rate_limit', 0) or 0),
        )
    # Live-apply the VPN kill switch. Turning it on is always applied (it is
    # harmless to repeat); turning it off only when it really changed, so a
    # Settings save that merely re-sends "off" does not rebind the session.
    if 'vpn_required' in updates:
        now_on = bool(updates['vpn_required'])
        if now_on or kill_switch_was_on:
            engine.apply_kill_switch(now_on)
    _apply_live_folder_settings(updates)
    if port_changed:
        engine.apply_peer_port()
    if 'seeding_tab' in updates:
        _apply_seeding_mode(cfg)
    elif updates.get('tracker_rules'):
        _auto_enable_seeding_tab('rules')        # a seeding rule: the Seeding tab is where it shows
    return {"saved": [k for k in updates if k != 'seeding_tab_reason']}


_JACKETT_NOT_SET_UP = ("Search needs Jackett. Add your Jackett URL and API key in "
                       "Settings > Indexer. (Already run Prowlarr? Use that instead.)")


@app.post("/search", dependencies=[Depends(_require_api_key)])
def do_search(req: SearchRequest) -> List[SearchResult]:
    """
    Search for torrents.
    mode: "jackett" (the user's own Jackett or Prowlarr - detected from the URL;
          the mode name predates Prowlarr support and is kept for API clients)
          or "local" (a Hydra index server the user configured themselves).

    Every source is something the user configures themselves; Hydra has no
    built-in knowledge of any particular indexer.
    """
    if req.mode not in ("jackett", "local"):
        raise HTTPException(status_code=400, detail=f"Unknown search mode '{req.mode}' - use 'jackett' or 'local'")
    try:
        if req.mode == "jackett":
            cfg = load_config()
            jackett_url = cfg.get('indexing_server') or cfg.get('jackett_url', 'http://127.0.0.1:9117')
            api_key = cfg.get('jackett_api_key', '')
            if not api_key:
                raise HTTPException(status_code=400, detail=_JACKETT_NOT_SET_UP)
            try:
                raw = search_indexer(jackett_url, req.query, api_key)
            except (_requests_lib.exceptions.ConnectionError, _requests_lib.exceptions.Timeout) as e:
                logger.error(f"Search error (indexer): {e}")
                raise HTTPException(status_code=502, detail=(
                    f"Couldn't reach your indexer at {jackett_url}. Check that it's running "
                    "and the URL in Settings > Indexer (from a Docker container, 127.0.0.1 "
                    "is the container itself: use the server's IP)."))
            except JackettHTTPError as e:
                logger.error(f"Search error (indexer): {e}")
                if e.status in (401, 403):
                    # A Jackett is always detected (and cached) before its key is
                    # tried; a Prowlarr refusing the key is refused at detection.
                    if known_indexer_kind(jackett_url, api_key) == 'jackett':
                        where = "Copy it from the top right of Jackett's page"
                    else:
                        where = "Copy it from Prowlarr's Settings > General"
                    raise HTTPException(status_code=400, detail=(
                        f"Your indexer rejected the API key. {where} into Settings > Indexer."))
                raise
        else:
            server = req.server or 'localhost'
            raw = search_index_server(server, req.query)
    except HTTPException:
        raise
    except Exception as e:
        # Same reasoning as preview_transfer's except Exception branch:
        # raw search results carry arbitrary, remote-controlled title
        # text - don't hand str(e) straight to the UI, log it instead.
        logger.error(f"Search error ({req.mode}): {e}")
        raise HTTPException(status_code=500, detail=f"Search failed ({req.mode}) - see hydra.log for details")

    results = []
    for r in raw:
        results.append(SearchResult(
            name=r.get('filename') or r.get('name', ''),
            size=r.get('size', 0),
            seeders=r.get('seeders', 0),
            leechers=r.get('leechers', 0),
            engine=r.get('source') or r.get('engine', ''),
            engine_url=r.get('engine_url', ''),
            magnet=r.get('magnet'),
            torrent_url=r.get('torrent_url'),
            published=r.get('published'),
        ))
    return results


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    cfg = load_config()
    host = cfg.get('daemon_host', '0.0.0.0')
    port_from_env('HYDRA_PEER_PORT')          # a bad value stops here, not mid-download
    port = port_from_env('HYDRA_WEB_PORT') or int(cfg.get('daemon_port', 8765))
    use_ssl = cfg.get('daemon_use_ssl', True)

    ssl_kwargs: dict = {}
    if use_ssl:
        from certs import ensure_certificates
        ensure_certificates()
        ssl_kwargs = {
            'ssl_keyfile':  str(PRIVKEY_PATH),
            'ssl_certfile': str(FULLCHAIN_PATH),
        }

    scheme = 'https' if use_ssl else 'http'
    print(f"Hydra Daemon v{VERSION}")
    print(f"Listening on:  {scheme}://{host}:{port}")
    # The API key gates every endpoint on this daemon - it used to be
    # printed here in clear text, which meant it also landed in
    # journalctl (StandardOutput=journal on the systemd deployment) and
    # in hydra.log, both of which get shared for debugging and backed up
    # far more casually than hydra_config.json itself. Point at the
    # config file instead of ever putting the real value in a log stream.
    print(f"API key:       (see {CONFIG_FILE})")
    if use_ssl:
        print(f"SSL cert:      {FULLCHAIN_PATH}")
    print()

    uvicorn.run(
        "hydra_daemon:app",
        host=host, port=port,
        reload=False, log_level="info",
        **ssl_kwargs,
    )
