#!/usr/bin/env python3
"""
Hydra Torrent - Desktop App Launcher

This is the entry point for desktop users who install Hydra Torrent as an app.
It starts the daemon in-process, opens the Web UI in a frameless pywebview
window, and shows a system tray icon.

Usage:
    python hydra_app.py       # normal
    pythonw hydra_app.py      # no console window
    HydraTorrent.exe /S       # install or update without showing anything
                              # (also --silent). Doesn't start Hydra. Exit code
                              # 0 done, 1 failed, 2 Hydra is running.
    HydraTorrent.exe --uninstall      # what Settings > Apps > Uninstall runs.
                              # With /S it asks nothing and keeps the settings.
                              # 1602 means the user changed their mind.
"""

import ctypes
import json
import os
import sys
import threading
import time

# ---------------------------------------------------------------------------
# PyInstaller bundle support
# ---------------------------------------------------------------------------
# When bundled as --onefile, PyInstaller extracts data files to a temp dir
# stored in sys._MEIPASS. We need that on sys.path so uvicorn can import
# hydra_daemon and its dependencies.

if getattr(sys, 'frozen', False):
    _BUNDLE_DIR = sys._MEIPASS
    if _BUNDLE_DIR not in sys.path:
        sys.path.insert(0, _BUNDLE_DIR)
    # Config lives next to the .exe, not in the temp extraction dir
    _EXE_DIR = os.path.dirname(sys.executable)
else:
    _BUNDLE_DIR = os.path.dirname(os.path.abspath(__file__))
    _EXE_DIR = _BUNDLE_DIR

# ---------------------------------------------------------------------------
# Paths / config
# ---------------------------------------------------------------------------
# Defined before the single-instance check below, which needs _load_config()
# to reach the already-running daemon's own API.

_INSTALL_DIR = os.path.join(os.environ.get('LOCALAPPDATA', _EXE_DIR), 'HydraTorrent')
_SCRIPT_DIR = _BUNDLE_DIR
_CONFIG_FILE = os.path.join(_INSTALL_DIR, 'hydra_config.json')


def _load_config() -> dict:
    try:
        with open(_CONFIG_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Single-instance enforcement
# ---------------------------------------------------------------------------
# If another instance is already running, show its window and exit.
#
# The raw ShowWindow/SetForegroundWindow approach used to be the whole
# story here, but it silently does nothing once the window's been closed
# to tray at least once: pywebview's WinForms .Hide() leaves the window
# DWM-cloaked (confirmed live: DWMWA_CLOAKED reads 1 even though
# IsWindowVisible still reports 1), and cloak state can only be cleared
# by the owning process - DwmSetWindowAttribute from here returns
# E_ACCESSDENIED (0x80070005), confirmed live against a real cloaked
# window. No combination of window-handle tricks from outside the
# process can undo that. The only thing that actually works is asking
# the *other* process to call its own window.show()/.restore() from
# inside itself - which is exactly what the tray's "Open" menu item
# already does via _open_callback. So this hits that same already-
# running daemon's own local API (stdlib urllib only - avoid importing
# the heavier `requests`/`webview` this early, since this path exits
# immediately in the common case and shouldn't pay for imports it never
# uses) to trigger the same callback from the process that actually
# owns the window. Best-effort: if the daemon isn't reachable for any
# reason, still try the old raw restore as a harmless fallback (it does
# work for a plain-minimized, never-hidden-to-tray window) before exiting.

_MUTEX_NAME = "HydraTorrentSingleInstance"

# Package managers (winget and the like) install with no one at the screen.
_SILENT = any(a.lower() in ('/s', '--silent') for a in sys.argv[1:])
_UNINSTALL = '--uninstall' in (a.lower() for a in sys.argv[1:])
_EXIT_FAILED, _EXIT_RUNNING, _EXIT_CANCELLED = 1, 2, 1602


def _post_to_running(path: str) -> None:
    """Ask the Hydra that is already running to do something. Raises if it
    can't be reached."""
    import urllib.request
    cfg = _load_config()
    scheme = 'https' if cfg.get('daemon_use_ssl', False) else 'http'
    host = cfg.get('daemon_host', '127.0.0.1')
    if host == '0.0.0.0':
        host = '127.0.0.1'
    req = urllib.request.Request(
        f"{scheme}://{host}:{int(cfg.get('daemon_port', 8765))}{path}",
        method="POST",
        headers={"X-API-Key": cfg.get('daemon_api_key', '')},
    )
    ctx = None
    if scheme == 'https':
        import ssl
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    urllib.request.urlopen(req, timeout=3, context=ctx)


def _is_other_build() -> bool:
    """True if this exe is not the build that is installed: someone opened a
    newly downloaded Hydra while the installed one was still running."""
    if not getattr(sys, 'frozen', False):
        return False
    installed = os.path.join(_INSTALL_DIR, 'HydraTorrent.exe')
    try:
        if os.path.normcase(os.path.abspath(sys.executable)) == os.path.normcase(os.path.abspath(installed)):
            return False
        import filecmp
        return not filecmp.cmp(sys.executable, installed, shallow=False)
    except OSError:
        return False


def _say_exit_first() -> None:
    """Opening a new version over a running one can't update it (its exe is in
    use). It used to just show the old window, so people thought they had
    updated. Hydra starts with Windows, so that was the usual case."""
    ctypes.windll.user32.MessageBoxW(
        None,
        "Another version of Hydra is already running, so nothing was updated.\n\n"
        "To switch to this one, right-click the Hydra icon by the clock, "
        "choose Exit, then open this file again.\n\n"
        "Your downloads and settings are kept.",
        "Hydra Torrent",
        0x40 | 0x10000 | 0x40000,  # information icon, to the front, on top
    )


# An uninstall closes the running Hydra itself, so it doesn't count as one.
_mutex_handle = None if _UNINSTALL else ctypes.windll.kernel32.CreateMutexW(None, False, _MUTEX_NAME)
if not _UNINSTALL and ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
    if _SILENT:
        # The installed exe is in use, so it can't be replaced.
        sys.exit(_EXIT_RUNNING)
    if _is_other_build():
        _say_exit_first()
        sys.exit(0)
    try:
        _post_to_running("/window/show")
    except Exception:
        # Fallback: works for a plain-minimized window, harmless no-op
        # for a cloaked one. Only a window owned by another running copy of
        # Hydra: a title alone also matches other programs (a File Explorer tab
        # on a folder called "Hydra Torrent" has a window with that exact
        # title), and restoring and focusing that would be wrong.
        try:
            from window_lookup import find_window
            hwnd = find_window("Hydra Torrent",
                               exe_prefix="hydratorrent" if getattr(sys, 'frozen', False) else "python")
        except Exception:
            hwnd = 0
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 9)   # SW_RESTORE
            ctypes.windll.user32.SetForegroundWindow(hwnd)
    sys.exit(0)

import requests
import webview

from cert_pinning import verify_daemon_identity

# ---------------------------------------------------------------------------
# Hide console immediately
# ---------------------------------------------------------------------------

def _hide_console():
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:
        pass

_hide_console()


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
    why this exists - the short version is that verify=False on its own
    accepts any certificate, and daemon_host is user-configurable."""
    trusted, updated_cfg, message = verify_daemon_identity(cfg, host, port)
    if message:
        print(f"[app] {message}", file=sys.stderr if not trusted else sys.stdout)
    if updated_cfg is not cfg:
        changed = {k: v for k, v in updated_cfg.items() if cfg.get(k) != v}
        cfg.update(updated_cfg)
        _save_config_values(changed)
    return trusted


# ---------------------------------------------------------------------------
# First-run self-install
# ---------------------------------------------------------------------------

def _needs_install() -> bool:
    """True if there's no installed copy yet, or the exe currently running
    isn't the installed one - i.e. this is a freshly downloaded build the
    user launched directly (from Downloads, an extracted zip, etc.)
    rather than via the Desktop/Start Menu shortcut. Either way the
    install dir needs to be (re)synced, otherwise the shortcut keeps
    pointing at whatever version happened to install first and silently
    never gets updated, no matter how many newer releases get run."""
    installed_exe = os.path.join(_INSTALL_DIR, 'HydraTorrent.exe')
    if not os.path.isfile(installed_exe):
        return True
    running_exe = sys.executable if getattr(sys, 'frozen', False) else __file__
    return os.path.abspath(running_exe) != os.path.abspath(installed_exe)


def _shortcut_paths() -> list:
    """Desktop and Start Menu"""
    links = [os.path.join(os.path.expanduser('~'), 'Desktop', 'Hydra Torrent.lnk')]
    start_menu = os.path.join(os.environ.get('APPDATA', ''), 'Microsoft', 'Windows', 'Start Menu', 'Programs')
    if os.path.isdir(start_menu):
        links.append(os.path.join(start_menu, 'Hydra Torrent.lnk'))
    return links


def _self_install() -> None:
    """Copy exe + assets to %LOCALAPPDATA%\\HydraTorrent, create shortcuts
    and firewall rules. Runs silently on first launch."""
    import shutil

    os.makedirs(_INSTALL_DIR, exist_ok=True)

    # Copy exe
    exe_src = sys.executable if getattr(sys, 'frozen', False) else __file__
    exe_dst = os.path.join(_INSTALL_DIR, 'HydraTorrent.exe')
    if os.path.abspath(exe_src) != os.path.abspath(exe_dst):
        shutil.copy2(exe_src, exe_dst)

    # Copy bundled assets next to installed exe
    for asset in ('image8.ico', 'geoip-country.mmdb'):
        src = os.path.join(_BUNDLE_DIR, asset) if getattr(sys, 'frozen', False) else os.path.join(_EXE_DIR, asset)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(_INSTALL_DIR, asset))

    # Create default config if none exists
    if not os.path.isfile(_CONFIG_FILE):
        with open(_CONFIG_FILE, 'w', encoding='utf-8') as f:
            json.dump({
                "daemon_host": "127.0.0.1",
                "daemon_port": 8765,
                "daemon_use_ssl": False,
                "desktop_mode": True,
                "search_mode": "jackett",
            }, f, indent=2)

    icon_path = os.path.join(_INSTALL_DIR, 'image8.ico')
    _create_shortcuts(_shortcut_paths(), exe_dst, _INSTALL_DIR, icon_path)

    # The entry under Settings > Apps
    try:
        import uninstall
        uninstall.register(exe_dst, uninstall.bundled_version(_BUNDLE_DIR))
    except Exception:
        pass

    # Firewall rules need admin. Without it netsh can only fail, and Windows
    # asks the user about the firewall itself the first time Hydra listens.
    try:
        if not ctypes.windll.shell32.IsUserAnAdmin():
            return
    except Exception:
        return
    try:
        # libtorrent listens on config.PEER_PORT (6001) for both peer TCP and DHT
        # UDP. Older builds opened 6002 and 6881, which nothing listens on, so
        # inbound peers were blocked. Remove those stale rules, then add the
        # real port. Literal here because importing config this early has
        # side effects (see the single-instance note above); kept in step with
        # config.PEER_PORT by tests/test_firewall_port.py.
        peer_port = '6001'
        for stale in ('Hydra Torrent', 'Hydra Torrent DHT'):
            _run_hidden(
                ['netsh', 'advfirewall', 'firewall', 'delete', 'rule', f'name={stale}'],
                timeout=10,
            )
        for proto in ('TCP', 'UDP'):
            _run_hidden(
                ['netsh', 'advfirewall', 'firewall', 'add', 'rule',
                 'name=Hydra Torrent', 'dir=in', 'action=allow',
                 f'protocol={proto}', f'localport={peer_port}', 'profile=any',
                 'description=Hydra Torrent BitTorrent client'],
                timeout=10,
            )
    except Exception:
        pass  # best effort: Windows asks the user about the firewall instead


def _silent_install() -> int:
    """Install or update, then stop. Returns the exit code."""
    if not getattr(sys, 'frozen', False):
        return _EXIT_FAILED            # there is no exe to install
    try:
        _self_install()
    except Exception:
        return _EXIT_FAILED
    return 0


def _ask(text: str, flags: int) -> int:
    return ctypes.windll.user32.MessageBoxW(None, text, "Hydra Torrent", flags | 0x10000 | 0x40000)


def _uninstall() -> int:
    """Remove the installed Hydra. Downloads are never touched. Returns the
    exit code."""
    import subprocess
    import tempfile
    import uninstall
    if not getattr(sys, 'frozen', False):
        return _EXIT_FAILED
    yes, no_is_default, question, information = 6, 0x100, 0x4 | 0x20, 0x40
    settings_too = False
    if not _SILENT:
        if _ask("Remove Hydra Torrent from this PC?\n\nYour downloads are kept.", question) != yes:
            return _EXIT_CANCELLED
        settings_too = _ask(
            "Delete your Hydra settings and list of torrents too?\n\n"
            "Choose No if you might install Hydra again. Your downloads are kept either way.",
            question | no_is_default) == yes

    os.chdir(tempfile.gettempdir())        # a folder in use can't be removed
    exe = os.path.join(_INSTALL_DIR, 'HydraTorrent.exe')
    if not uninstall.stop_running(exe, lambda: _post_to_running("/app/quit")):
        if not _SILENT:
            _ask("Hydra is still running and could not be closed, so nothing was removed.\n\n"
                 "Right-click its icon by the clock, choose Exit, and try again.", 0x30)
        return _EXIT_RUNNING

    import hydra_tray
    hydra_tray._disable_startup()
    if not settings_too and os.path.isfile(_CONFIG_FILE):
        # Installed again later, it should ask about starting with Windows again.
        _save_config_values({'tray_startup_initialized': False})
    for link in _shortcut_paths():
        try:
            os.remove(link)
        except OSError:
            pass
    uninstall.remove_files(_INSTALL_DIR, settings_too)
    if os.path.isfile(exe):
        script = uninstall.write_last_step(exe, _ps_quote)
        subprocess.Popen(
            ['powershell', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', script],
            cwd=tempfile.gettempdir(), close_fds=True,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    uninstall.unregister()
    if not _SILENT:
        _ask("Hydra Torrent has been removed. Your downloads are still where they were.", information)
    return 0


def _relaunch_installed() -> bool:
    """Start the installed copy and let this one (in Downloads) exit.

    Windows Firewall remembers the user's Allow for one exe path. If the copy
    in Downloads keeps running, the question is about that path, and every
    later start from the shortcut (the installed path) asks it all over again:
    seen on a fresh Windows 11 install. Running the installed copy from the
    first start means Windows only ever asks about one Hydra.

    Returns False, and this copy carries on as before, if the start fails."""
    import subprocess
    installed = os.path.join(_INSTALL_DIR, 'HydraTorrent.exe')
    if not os.path.isfile(installed):
        return False
    # The new copy must not find this one's single-instance mutex, or it
    # would hand over to us and exit.
    global _mutex_handle
    try:
        ctypes.windll.kernel32.CloseHandle(_mutex_handle)
    except Exception:
        pass
    # PyInstaller: a frozen app starting another copy of itself must reset
    # its environment, or the child reuses this copy's unpack folder, which
    # is deleted when this copy exits.
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT='1')
    try:
        subprocess.Popen(
            [installed], cwd=_INSTALL_DIR, env=env, close_fds=True,
            creationflags=getattr(subprocess, 'DETACHED_PROCESS', 0)
                          | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0),
        )
        return True
    except Exception:
        try:
            _mutex_handle = ctypes.windll.kernel32.CreateMutexW(None, False, _MUTEX_NAME)
        except Exception:
            pass
        return False


def _run_hidden(cmd: list, timeout: float):
    """Run a console program without a console window.

    Hydra is a windowed exe, so a console program it starts gets a new console,
    and on Windows 11 that opens a Windows Terminal window in front of the user
    (seen on a fresh install: two terminal windows popped up during the first
    run). CREATE_NO_WINDOW stops that, as vpn_guard already does for wg."""
    import subprocess
    return subprocess.run(cmd, capture_output=True, timeout=timeout,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def _ps_quote(s: str) -> str:
    """A PowerShell single-quoted string: nothing inside is expanded, so a
    path with $ or a backtick in it stays as it is."""
    return "'" + s.replace("'", "''") + "'"


def _create_shortcuts(lnk_paths: list, target: str, workdir: str, icon: str) -> None:
    """Create Windows .lnk shortcuts with one temporary PowerShell script.

    One PowerShell for all of them: the first PowerShell a new Windows user
    ever runs prepares its modules and can take well over 10 seconds, which
    used to time out and leave a fresh install with no shortcuts at all. The
    script is written with a BOM because Windows PowerShell 5.1 reads a file
    without one in the old code page, which mangles a name like José."""
    import tempfile
    if not lnk_paths:
        return
    ps_file = os.path.join(tempfile.gettempdir(), 'hydra_shortcut.ps1')
    try:
        lines = ['$ws = New-Object -ComObject WScript.Shell']
        for lnk in lnk_paths:
            lines += [
                f'$s = $ws.CreateShortcut({_ps_quote(lnk)})',
                f'$s.TargetPath = {_ps_quote(target)}',
                f'$s.WorkingDirectory = {_ps_quote(workdir)}',
                f'$s.IconLocation = {_ps_quote(icon)}',
                '$s.Save()',
            ]
        with open(ps_file, 'w', encoding='utf-8-sig') as f:
            f.write('\n'.join(lines) + '\n')
        _run_hidden(
            ['powershell', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', ps_file],
            timeout=90,
        )
    except Exception:
        pass
    finally:
        try:
            os.remove(ps_file)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Daemon (runs in a background thread)
# ---------------------------------------------------------------------------

def _start_daemon(host: str, port: int, use_ssl: bool) -> None:
    """Start the Hydra daemon in-process on a background thread."""
    import uvicorn

    ssl_args = {}
    if use_ssl:
        # Same certificate files the standalone daemon uses (certs.py writes
        # fullchain.pem/privkey.pem under BASE_DIR/certs). This used to look
        # for hydra.crt/hydra.key, which nothing creates, so daemon_use_ssl
        # silently fell back to plain HTTP.
        try:
            from certs import ensure_certificates
            from config import FULLCHAIN_PATH, PRIVKEY_PATH
            ensure_certificates()
            ssl_args = {'ssl_certfile': str(FULLCHAIN_PATH), 'ssl_keyfile': str(PRIVKEY_PATH)}
        except Exception as e:
            print(f"[app] SSL certs unavailable ({e}), falling back to HTTP", file=sys.stderr)
            use_ssl = False

    uvicorn.run(
        "hydra_daemon:app",
        host=host,
        port=port,
        log_level="info",
        **ssl_args,
    )


def _wait_for_daemon(url: str, api_key: str, cfg: dict, host: str, port,
                      timeout: float = 120.0, thread=None) -> bool:
    """Poll the daemon until it responds, its thread ends, or timeout is
    reached. The first start on a slow PC can take most of a minute, and a
    window opened before then shows an error page that never reloads.

    Returns False (refuses to proceed) if the daemon does come up but its
    TLS certificate doesn't match what was pinned on an earlier run - see
    _verify_daemon_identity.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = requests.get(
                f"{url}/status",
                headers={"X-API-Key": api_key},
                timeout=2,
                verify=False,
            )
            if r.status_code in (200, 401):
                return _verify_daemon_identity(cfg, host, port)
        except Exception:
            pass
        if thread is not None and not thread.is_alive():
            return False
        time.sleep(0.5)
    return False


# ---------------------------------------------------------------------------
# PyWebView window management
# ---------------------------------------------------------------------------

_window = None   # type: webview.Window | None
_daemon_url = ''


def _open_callback():
    """Called from tray 'Open' to show the window."""
    if _window is not None:
        _window.show()
        _window.restore()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    global _daemon_url

    if _UNINSTALL:
        sys.exit(_uninstall())
    if _SILENT:
        sys.exit(_silent_install())

    # WebView2's embedded Chromium process doesn't necessarily inherit the
    # same color-management/rasterization path a standalone Edge/Chrome tab
    # uses - reported as the UI looking visibly duller/less saturated in the
    # wrapped desktop window than the identical page in a real browser.
    # Must be set before the window (and its underlying WebView2 browser
    # process) is created, so this goes as early in main() as possible.
    os.environ.setdefault(
        'WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS',
        '--force-color-profile=srgb --enable-gpu-rasterization',
    )

    # Suppress InsecureRequestWarning
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:
        pass

    # 0. First-run self-install / update-in-place if a newer exe was just run
    if getattr(sys, 'frozen', False) and _needs_install():
        _self_install()
        if _relaunch_installed():
            sys.exit(0)

    # 1. Load config
    cfg = _load_config()
    host = cfg.get('daemon_host', '127.0.0.1')
    port = int(cfg.get('daemon_port', 8765))
    use_ssl = cfg.get('daemon_use_ssl', False)
    api_key = cfg.get('daemon_api_key', '')

    scheme = 'https' if use_ssl else 'http'
    # daemon_host is what the daemon LISTENS on. "0.0.0.0" (all interfaces, the
    # documented way to allow LAN access) is not an address anything can connect
    # to on Windows, so the window and the readiness check below must use
    # loopback instead, as the tray and the single-instance check already do.
    # Using it as-is opened the app on an error page.
    connect_host = '127.0.0.1' if host in ('0.0.0.0', '') else host
    _daemon_url = f"{scheme}://{connect_host}:{port}"

    print("[app] Hydra Torrent Desktop starting...")
    print(f"[app] Daemon: {_daemon_url}")

    # 2. Start daemon in background thread
    daemon_thread = threading.Thread(
        target=_start_daemon,
        args=(host, port, use_ssl),
        daemon=True,
        name="hydra-daemon",
    )
    daemon_thread.start()

    # 3. Wait for daemon to be ready
    print("[app] Waiting for daemon to start...")
    if not _wait_for_daemon(_daemon_url, api_key, cfg, connect_host, port, thread=daemon_thread):
        print("[app] ERROR: daemon failed to start, or its TLS "
              "certificate didn't match what was pinned on an earlier run "
              "(see the WARNING above)", file=sys.stderr)
        # Still try to open - the page will show an error but at least the app opens
    else:
        print("[app] Daemon is ready")

    # 4. Create the frameless pywebview window
    from webview_api import ResizeAPI, apply_frameless

    global _window
    api = ResizeAPI(hide_on_close=True)

    w = webview.create_window(
        'Hydra Torrent',
        url=f'{_daemon_url}/ui',
        # Fallback only - the frontend measures its own real content
        # height on first load and calls pywebview.api.size_to_content()
        # to resize precisely (see checkForUpdate's caller in
        # static/index.html). Maximizing was tried and reverted: the
        # Transfers pane has a deliberate max-width so it doesn't stretch
        # absurdly wide on large monitors, which just left a big empty
        # void past that cap instead. Width here matches that same
        # max-width plus margin, so even if JS resize never fires this
        # still looks reasonable rather than randomly guessed.
        width=1440,
        height=900,
        min_size=(800, 500),
        frameless=True,
        easy_drag=False,
        js_api=api,
        background_color='#060606',
        # Shown by api.reveal() once styled and sized, so it opens once at
        # its final size instead of visibly resizing several times.
        hidden=True,
    )
    api.set_window(w)
    apply_frameless(w)
    _window = w

    # Registers _open_callback with the already-running daemon module
    # (imported in-process by the uvicorn thread above) so a second,
    # short-lived process launched via the shortcut can ask *this*
    # process's daemon to show the window from the inside - see the
    # single-instance handling near the top of this file for why that's
    # necessary instead of poking the window handle from outside.
    try:
        import hydra_daemon
        hydra_daemon.set_show_window_callback(_open_callback)
    except Exception:
        pass

    # Intercept Alt+F4 / taskbar close - hide instead of destroy
    def _on_closing():
        w.hide()
        return False  # prevent actual destruction

    w.events.closing += _on_closing

    # 5. Start tray icon on a background thread
    from hydra_tray import HydraTray
    tray = HydraTray(desktop_mode=True, open_callback=_open_callback)
    try:
        hydra_daemon.set_quit_callback(lambda: tray._action_exit(None, None))
    except Exception:
        pass
    threading.Thread(
        target=tray.run,
        daemon=True,
        name="hydra-tray",
    ).start()

    # 6. Run pywebview on the main thread (blocks forever because the window
    #    is never destroyed - it just hides/shows). Tray "Exit" calls
    #    os._exit(0) to terminate the process.
    webview.start()


if __name__ == "__main__":
    main()
