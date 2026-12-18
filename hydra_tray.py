#!/usr/bin/env python3
"""
Hydra Torrent System Tray

Works in two modes:
  Desktop mode (desktop_mode=True):
    - Daemon runs locally (in-process or localhost)
    - "Open" reopens the pywebview window via a callback
    - "Exit" kills everything (daemon thread + app)

  Remote/Server mode (desktop_mode=False, default):
    - Daemon runs on a remote server
    - "Open Web UI" opens the browser
    - "Exit" stops the tray only

Usage:
    python hydra_tray.py          # standalone remote mode
    pythonw hydra_tray.py         # no console window
"""

import ctypes
import json
import os
import sys
import threading
import time
import webbrowser
import winreg
from typing import Callable, Optional
from urllib.parse import quote as url_quote

import pystray
import requests
from PIL import Image, ImageDraw
from pystray import MenuItem as Item, Menu

from cert_pinning import verify_daemon_identity

# Suppress InsecureRequestWarning - we use self-signed cert with verify=False
try:
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except Exception:
    pass


# ---------------------------------------------------------------------------
# Hide console FIRST, before anything else runs
# ---------------------------------------------------------------------------

def _hide_console() -> None:
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:
        pass

_hide_console()


# ---------------------------------------------------------------------------
# Paths / constants
# ---------------------------------------------------------------------------

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def resource_path(name: str) -> str:
    """Resolve a bundled resource (works in both script and PyInstaller)."""
    try:
        base = sys._MEIPASS  # type: ignore[attr-defined]
    except AttributeError:
        base = _SCRIPT_DIR
    return os.path.join(base, name)


_INSTALL_DIR = os.path.join(os.environ.get('LOCALAPPDATA', _SCRIPT_DIR), 'HydraTorrent')
_CONFIG_FILE = os.path.join(_INSTALL_DIR, 'hydra_config.json') if getattr(sys, 'frozen', False) \
    else os.path.join(_SCRIPT_DIR, 'hydra_config.json')

_STARTUP_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_STARTUP_REG_VALUE = "HydraTorrent"

_ICON_SIZE = 64    # tray icon canvas size (px)
_DOT_RADIUS = 8    # status dot radius (px)

# Status sentinel values
_STATUS_STARTING = 'starting'   # daemon not yet responding - orange
_STATUS_HEALTHY  = 'healthy'    # VPN connected - green
_STATUS_NO_VPN   = 'no_vpn'    # daemon up, VPN gone - red
_STATUS_DEAD     = 'dead'       # daemon not responding - red

_DOT_COLOUR = {
    _STATUS_STARTING: '#FFA500',
    _STATUS_HEALTHY:  '#00CC44',
    _STATUS_NO_VPN:   '#FF3333',
    _STATUS_DEAD:     '#FF3333',
}


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def _load_config() -> dict:
    try:
        with open(_CONFIG_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def _get_api_key() -> str:
    return _load_config().get('daemon_api_key', '')


def _build_daemon_url(cfg: dict) -> str:
    """Build daemon base URL from config."""
    host = cfg.get('daemon_host', '127.0.0.1')
    if host == '0.0.0.0':
        host = '127.0.0.1'
    port = cfg.get('daemon_port', 8765)
    scheme = 'https' if cfg.get('daemon_use_ssl', False) else 'http'
    return f"{scheme}://{host}:{port}"


def _save_config_values(values: dict) -> None:
    """Write just these keys onto the config as it is on disk right now.

    This used to write back the whole dict loaded when this process started,
    which undid anything changed since (Settings, the daemon's own writes),
    and it wrote in place, so a crash mid-write left a broken config. A
    config that exists but cannot be parsed is left alone, not overwritten.
    """
    if not values:
        return
    try:
        import atomic_file
        with atomic_file.lock_for(_CONFIG_FILE):
            try:
                with open(_CONFIG_FILE, 'r', encoding='utf-8') as f:
                    cfg = json.load(f)
            except FileNotFoundError:
                cfg = {}
            if not isinstance(cfg, dict):
                return
            cfg.update(values)
            atomic_file.write_json(_CONFIG_FILE, cfg, indent=2)
    except Exception:
        pass


def _verify_daemon_identity(cfg: dict, host: str, port) -> bool:
    """Wraps cert_pinning.verify_daemon_identity: prints the result and
    persists a newly-pinned fingerprint. See that module's docstring for
    why this matters here specifically - this tray's default mode is
    Remote/Server (daemon on a different machine), exactly where
    verify=False's blanket cert-acceptance is a real problem."""
    trusted, updated_cfg, message = verify_daemon_identity(cfg, host, port)
    if message:
        print(f"[tray] {message}")
    if updated_cfg is not cfg:
        changed = {k: v for k, v in updated_cfg.items() if cfg.get(k) != v}
        cfg.update(updated_cfg)
        _save_config_values(changed)
    return trusted


# ---------------------------------------------------------------------------
# Tray icon drawing
# ---------------------------------------------------------------------------

def _make_icon(status: str) -> Image.Image:
    """Return a 64x64 RGBA image: Hydra logo + small coloured status dot."""
    ico_path = resource_path('image8.ico')
    try:
        base = Image.open(ico_path).convert('RGBA').resize(
            (_ICON_SIZE, _ICON_SIZE), Image.LANCZOS
        )
    except Exception:
        # Fallback: plain blue circle with 'H'
        base = Image.new('RGBA', (_ICON_SIZE, _ICON_SIZE), (30, 60, 100, 255))
        d = ImageDraw.Draw(base)
        d.ellipse([4, 4, _ICON_SIZE - 4, _ICON_SIZE - 4], fill=(60, 120, 200, 255))
        d.text((_ICON_SIZE // 2 - 6, _ICON_SIZE // 2 - 10), 'H', fill='white')

    # Status dot - bottom-right corner
    draw = ImageDraw.Draw(base)
    colour = _DOT_COLOUR.get(status, '#888888')
    margin = 4
    x0 = _ICON_SIZE - _DOT_RADIUS * 2 - margin
    y0 = _ICON_SIZE - _DOT_RADIUS * 2 - margin
    x1 = _ICON_SIZE - margin
    y1 = _ICON_SIZE - margin
    draw.ellipse([x0 - 2, y0 - 2, x1 + 2, y1 + 2], fill='white')   # white outline
    draw.ellipse([x0, y0, x1, y1], fill=colour)

    return base


# ---------------------------------------------------------------------------
# Windows startup registry
# ---------------------------------------------------------------------------

def _startup_enabled() -> bool:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _STARTUP_REG_KEY, 0, winreg.KEY_READ
        ) as key:
            winreg.QueryValueEx(key, _STARTUP_REG_VALUE)
        return True
    except FileNotFoundError:
        return False
    except Exception:
        return False


def _enable_startup() -> None:
    """Write startup registry entry (no console window on login)."""
    if getattr(sys, 'frozen', False):
        # Packaged build: the command is just the exe. __file__ here points
        # into PyInstaller's temp extraction folder (_MEIxxxxxx), which is gone
        # after exit, so it must never be written as an argument. And point at
        # the INSTALLED desktop exe, not whichever copy happens to be running
        # (e.g. one launched from Downloads, which may be deleted later).
        exe = sys.executable
        installed = os.path.join(_INSTALL_DIR, 'HydraTorrent.exe')
        if os.path.basename(exe).lower().startswith('hydratorrent') and os.path.isfile(installed):
            exe = installed
        value = f'"{exe}"'
    else:
        python_exe = sys.executable
        pythonw = os.path.join(os.path.dirname(python_exe), 'pythonw.exe')
        if not os.path.exists(pythonw):
            pythonw = python_exe
        value = f'"{pythonw}" "{os.path.abspath(__file__)}"'
    try:
        # Create, not open: a new Windows user may not have this key yet.
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, _STARTUP_REG_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, _STARTUP_REG_VALUE, 0, winreg.REG_SZ, value)
    except Exception as e:
        print(f"[tray] Failed to enable startup: {e}", file=sys.stderr)


def _disable_startup() -> None:
    """Remove startup registry entry."""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _STARTUP_REG_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.DeleteValue(key, _STARTUP_REG_VALUE)
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[tray] Failed to disable startup: {e}", file=sys.stderr)


# ---------------------------------------------------------------------------
# HydraTray
# ---------------------------------------------------------------------------

def startup_choice() -> dict:
    """For the desktop window: is Hydra set to start with Windows, and has the
    user been asked yet?"""
    on = _startup_enabled()
    return {'on': on, 'ask': not on and not _load_config().get('tray_startup_initialized')}


def set_startup(on: bool) -> dict:
    """Start with Windows or not, and remember that the user has chosen."""
    if on:
        _enable_startup()
    else:
        _disable_startup()
    _save_config_values({'tray_startup_initialized': True})
    return startup_choice()


def _just_finished(completed_at, now: Optional[float] = None) -> bool:
    """Finishing long ago isn't news: a library brought over from qBittorrent
    sent one notification per torrent. None: an older daemon, which doesn't say."""
    return completed_at is None or (now or time.time()) - completed_at < 600


class HydraTray:

    def __init__(
        self,
        desktop_mode: bool = False,
        open_callback: Optional[Callable] = None,
    ) -> None:
        self._desktop_mode = desktop_mode
        self._open_callback = open_callback  # callable to reopen pywebview window
        self._api_key: str = ''
        self._daemon_url: str = ''
        self._icon: Optional[pystray.Icon] = None
        self._status: str = _STATUS_STARTING
        self._vpn_text: str = 'VPN: Checking...'
        self._lock = threading.Lock()
        self._notified: Optional[set] = None

    # ── Status polling ────────────────────────────────────────────────────────

    def _poll_loop(self) -> None:
        """Background thread: refresh status + check for completed downloads every 5 s."""
        while True:
            self._refresh_status()
            transfers = self._fetch_transfers()
            if transfers is not None:
                self._check_completions(transfers)
            time.sleep(5)

    def _fetch_transfers(self) -> Optional[list]:
        """Fetch current transfer list from daemon. Returns None on failure."""
        try:
            r = requests.get(
                f"{self._daemon_url}/transfers",
                headers={"X-API-Key": self._api_key},
                timeout=3,
                verify=False,
            )
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        return None

    def _check_completions(self, transfers: list) -> None:
        """Fire a Windows toast for any transfer that just finished downloading."""
        if self._notified is None:
            # status, not raw progress - see the loop below for why.
            self._notified = {
                t['name'] for t in transfers
                if t.get('status') in ('Seeding', 'Finished')
            }
            return

        current_names = {t['name'] for t in transfers}
        for t in transfers:
            name = t['name']
            if name in self._notified:
                continue
            # status alone, not "or progress >= 100" - progress is written
            # from libtorrent's raw s.progress every poll regardless of
            # whether the daemon's own completion check has accepted it
            # yet (see hydra_daemon.py's _monitor_download first_pass/
            # total_done gating), so it can transiently read 100 while a
            # real download is still genuinely in progress and status
            # correctly still says 'Downloading'. Confirmed live: a real,
            # healthily-progressing download fired "Download finished"
            # immediately, well before it actually was. status is the
            # signal the daemon guarantees is honest; a second, uncoordinated
            # heuristic on top of it isn't needed and was the actual bug.
            if t.get('status') in ('Seeding', 'Finished'):
                if _just_finished(t.get('completed_at')):
                    self._fire_notification(name, t)
                self._notified.add(name)

        self._notified.intersection_update(current_names)

    def _fire_notification(self, name: str, transfer: dict) -> None:
        """Show a Windows toast notification for a completed download."""
        try:
            plex_path = transfer.get('plex_path')
            # plex_path is set for both a genuine Plex/Jellyfin-organized
            # move AND the safe general-downloads fallback (no library
            # configured/reachable) - moved_to_plex is the field that
            # actually distinguishes them (see hydra_daemon.py's
            # _is_under_library_root). Checking plex_path alone here was
            # the same false-claim bug already fixed for the transfer
            # row's on-screen label, just in the Windows toast instead -
            # confirmed live, a fallback move fired "Moved to Plex" too.
            if transfer.get('moved_to_plex') and plex_path:
                dest = 'TV' if ('/tv' in plex_path or '\\tv' in plex_path) else 'Movies'
                msg = f"Moved to Plex {dest}"
            else:
                msg = "Download finished"
            if self._icon:
                self._icon.notify(msg, title=name[:64])
        except Exception as e:
            print(f"[tray] Notification error: {e}", file=sys.stderr)

    def _refresh_status(self) -> None:
        api_key = _get_api_key() or self._api_key
        if api_key:
            self._api_key = api_key

        try:
            r = requests.get(
                f"{self._daemon_url}/status",
                headers={"X-API-Key": self._api_key},
                timeout=3,
                verify=False,
            )
            if r.status_code == 200:
                data = r.json()
                vpn = data.get('vpn', {})
                connected = vpn.get('connected', False)
                vpn_ip = vpn.get('vpn_ip')
                new_status = _STATUS_HEALTHY if connected else _STATUS_NO_VPN
                new_vpn_text = (
                    f"VPN: Protected ({vpn_ip})" if (connected and vpn_ip)
                    else "VPN: EXPOSED"
                )
            else:
                new_status = _STATUS_DEAD
                new_vpn_text = "VPN: Unknown (daemon error)"
        except Exception:
            new_status = _STATUS_DEAD
            new_vpn_text = "VPN: Unknown (daemon unreachable)"

        label = "Local" if self._desktop_mode else "Remote"

        with self._lock:
            changed = (new_status != self._status or new_vpn_text != self._vpn_text)
            self._status = new_status
            self._vpn_text = new_vpn_text

        if changed and self._icon:
            self._icon.icon = _make_icon(new_status)
            self._icon.title = {
                _STATUS_HEALTHY:  f"Hydra Torrent ({label}) - OK",
                _STATUS_NO_VPN:   f"Hydra Torrent ({label}) - VPN DOWN",
                _STATUS_DEAD:     f"Hydra Torrent ({label}) - DAEMON UNREACHABLE",
                _STATUS_STARTING: f"Hydra Torrent ({label}) - Connecting...",
            }.get(new_status, f"Hydra Torrent ({label})")
            self._icon.update_menu()

    def _get_vpn_text(self) -> str:
        with self._lock:
            return self._vpn_text

    # ── Menu actions ──────────────────────────────────────────────────────────

    def _action_open_web_ui(self, icon, item) -> None:
        if self._desktop_mode and self._open_callback:
            self._open_callback()
        else:
            webbrowser.open(f"{self._daemon_url}/ui")

    def _bulk_action(self, action: str, only_paused: bool) -> None:
        """POST /transfers/<name>/<action> for every transfer that is (or, for
        pause, is not) currently paused.

        Each transfer is handled on its own. This used to be one try/except
        around the whole loop, so a single timeout or error on one transfer
        silently abandoned every transfer after it: with ten torrents and a
        failure on the third, "Pause All" paused two and stopped.
        """
        label = action.capitalize()
        try:
            r = requests.get(
                f"{self._daemon_url}/transfers",
                headers={"X-API-Key": self._api_key},
                timeout=3,
                verify=False,
            )
            if r.status_code != 200:
                return
            transfers = r.json()
        except Exception as e:
            print(f"[tray] {label} all error: {e}", file=sys.stderr)
            return

        failed = 0
        for t in transfers:
            name = t.get('name', '')
            if not name or bool(t.get('paused', False)) != only_paused:
                continue
            try:
                requests.post(
                    f"{self._daemon_url}/transfers/{url_quote(name, safe='')}/{action}",
                    headers={"X-API-Key": self._api_key},
                    timeout=3,
                    verify=False,
                )
            except Exception as e:
                failed += 1
                print(f"[tray] {label} failed for '{name}': {e}", file=sys.stderr)
        if failed:
            print(f"[tray] {label} all: {failed} transfer(s) could not be updated", file=sys.stderr)

    def _action_pause_all(self, icon, item) -> None:
        self._bulk_action('pause', only_paused=False)

    def _action_resume_all(self, icon, item) -> None:
        self._bulk_action('resume', only_paused=True)

    def _action_toggle_startup(self, icon, item) -> None:
        set_startup(not _startup_enabled())
        if self._icon:
            self._icon.update_menu()

    def _action_exit(self, icon, item) -> None:
        print("[tray] Exit")
        if self._icon:
            self._icon.stop()
        if self._desktop_mode:
            # os._exit skips the daemon's normal shutdown, which is where
            # fast-resume data and transfer state get saved. Without this,
            # every tray Exit meant a full re-hash of every in-progress torrent
            # on the next start. shutdown() is bounded (resume-data wait is
            # capped at a few seconds), so it can't hang the exit.
            try:
                import hydra_daemon
                hydra_daemon.engine.shutdown()
            except Exception as e:
                print(f"[tray] Could not save state before exit: {e}", file=sys.stderr)
            # Kill everything - daemon thread, pywebview, the lot
            os._exit(0)

    # ── Menu building ──────────────────────────────────────────────────────────

    def _build_menu(self) -> pystray.Menu:
        return pystray.Menu(
            Item(lambda item: self._get_vpn_text(), None, enabled=False),
            Menu.SEPARATOR,
            Item("Open Web UI" if not self._desktop_mode else "Open",
                 self._action_open_web_ui),
            Item("Pause All",   self._action_pause_all),
            Item("Resume All",  self._action_resume_all),
            Menu.SEPARATOR,
            Item(
                lambda item: "Disable startup" if _startup_enabled() else "Enable startup",
                self._action_toggle_startup,
            ),
            Menu.SEPARATOR,
            Item("Exit", self._action_exit),
        )

    # ── Entry point ────────────────────────────────────────────────────────────

    def run(self) -> None:
        # 1. Load config and build daemon URL
        cfg = _load_config()
        self._daemon_url = _build_daemon_url(cfg)
        self._api_key = _get_api_key()

        label = "Local" if self._desktop_mode else "Remote"
        print(f"[tray] Connecting to daemon at {self._daemon_url} ({label} mode)")

        # 1b. Pin (or verify) the daemon's TLS certificate before trusting it
        # with the API key - see _verify_daemon_identity's docstring. Only
        # blocks startup on an actual mismatch, never on "can't check yet".
        host = cfg.get('daemon_host', '127.0.0.1')
        if host == '0.0.0.0':
            host = '127.0.0.1'
        port = cfg.get('daemon_port', 8765)
        if not _verify_daemon_identity(cfg, host, port):
            self._status = _STATUS_DEAD
            self._icon = pystray.Icon(
                name="HydraTorrent",
                icon=_make_icon(self._status),
                title="Hydra Torrent (certificate changed - see console)",
                menu=pystray.Menu(
                    Item("Daemon certificate changed - refusing to connect", None, enabled=False),
                    Item("Exit", self._action_exit),
                ),
            )
            self._icon.run()
            return

        # 2. Starting with Windows is the user's choice: the window asks once
        # (startup_choice), and the menu and Settings can change it. Up to 1.5.2
        # the first run switched it on without asking.
        if _startup_enabled():
            _enable_startup()          # on: keep it pointing at the installed exe

        # 3. Do first status check immediately so icon starts with correct colour
        self._refresh_status()

        # 4. Create and show the tray icon
        self._icon = pystray.Icon(
            name="HydraTorrent",
            icon=_make_icon(self._status),
            title=f"Hydra Torrent ({label})",
            menu=self._build_menu(),
        )

        # 5. Start background status poll thread
        threading.Thread(
            target=self._poll_loop,
            daemon=True,
            name="tray-poll",
        ).start()

        # 6. Run pystray (blocks until icon.stop() is called)
        self._icon.run()


# ---------------------------------------------------------------------------
# Entry point (standalone remote mode)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    HydraTray(desktop_mode=False).run()
