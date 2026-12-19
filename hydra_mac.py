#!/usr/bin/env python3
"""
Hydra Torrent for Mac

Starts the daemon in this process, shows the Web UI in a Mac window, and puts
Hydra in the menu bar. mac/build_app.py turns it into "Hydra Torrent.app".

The Windows app is hydra_app.py + hydra_tray.py + webview_api.py. This is a
separate file because nearly everything in those three is Win32, and because
AppKit wants the window and the menu bar item on the same (main) thread.

Closing the window leaves Hydra running in the menu bar and the Dock, as on
Windows. Cmd+Q, Quit in either menu, and logging out all save first.
"""

import fcntl
import html
import json
import logging
import os
import sys
import threading
import time

# The config has to exist before hydra_daemon is imported, so only config.py's
# idea of where things live is used up here.
from config import BASE_DIR, CONFIG_FILE, LOG_PATH, load_config, save_config_values

import AppKit
import Foundation
import objc
import webview
from PyObjCTools import AppHelper
from webview.platforms.cocoa import BrowserView

logger = logging.getLogger('hydra_torrent')

TITLE = 'Hydra Torrent'
TITLEBAR_HEIGHT = 34        # must match .titlebar in static/index.html
MIN_SIZE = (800, 500)
FROZEN = bool(getattr(sys, 'frozen', False))

_window = None              # pywebview's window
_page_ready = False         # the real page is loaded, not the "Starting" one
_revealed = False
_quitting = False


def resource(name: str) -> str:
    return os.path.join(getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__))), name)


# ---------------------------------------------------------------------------
# One Hydra at a time
# ---------------------------------------------------------------------------
# macOS already brings a running app forward when it is opened again. This is
# for a second copy (an old one in Downloads, a new one in Applications): both
# would use the same port, settings and torrents.

_lock_file = None


def only_one() -> bool:
    global _lock_file
    _lock_file = open(os.path.join(BASE_DIR, 'running.lock'), 'a+')
    try:
        fcntl.flock(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def daemon_address(cfg: dict) -> tuple:
    host = cfg.get('daemon_host', '127.0.0.1')
    # 0.0.0.0 means "listen everywhere", it is not somewhere to connect to
    connect = '127.0.0.1' if host in ('0.0.0.0', '') else host
    return host, connect, int(cfg.get('daemon_port', 8765)), bool(cfg.get('daemon_use_ssl', False))


def show_the_other_one() -> None:
    import requests
    cfg = load_config()
    _, host, port, ssl = daemon_address(cfg)
    try:
        requests.post(f"{'https' if ssl else 'http'}://{host}:{port}/window/show",
                      headers={'X-API-Key': cfg.get('daemon_api_key', '')}, timeout=3, verify=False)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------

def first_run() -> None:
    if not os.path.isfile(CONFIG_FILE):
        save_config_values({
            'daemon_host': '127.0.0.1', 'daemon_port': 8765, 'daemon_use_ssl': False,
            'desktop_mode': True, 'search_mode': 'jackett',
        })


def run_daemon(host: str, port: int, ssl: bool) -> None:
    import uvicorn
    import hydra_daemon
    extra = {}
    if ssl:
        from certs import ensure_certificates
        from config import FULLCHAIN_PATH, PRIVKEY_PATH
        ensure_certificates()
        extra = {'ssl_certfile': str(FULLCHAIN_PATH), 'ssl_keyfile': str(PRIVKEY_PATH)}
    hydra_daemon.set_show_window_callback(show_window)
    hydra_daemon.set_quit_callback(lambda: AppHelper.callAfter(AppKit.NSApp.terminate_, None))
    uvicorn.run(hydra_daemon.app, host=host, port=port, log_level='info', **extra)


def start_and_open() -> None:
    """Runs beside the window, so the Dock icon isn't frozen while Hydra starts."""
    AppHelper.callAfter(add_menus)
    first_run()
    cfg = load_config()
    host, connect, port, ssl = daemon_address(cfg)
    url = f"{'https' if ssl else 'http'}://{connect}:{port}"
    problem = []

    def daemon():
        try:
            run_daemon(host, port, ssl)
        except BaseException as e:             # uvicorn leaves with SystemExit if the port is taken
            logger.exception('Hydra could not start')
            if not isinstance(e, SystemExit):   # that one only says "1"
                problem.append(str(e) or type(e).__name__)
    thread = threading.Thread(target=daemon, daemon=True, name='hydra-daemon')
    thread.start()

    import requests
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline and thread.is_alive():
        try:
            if requests.get(f'{url}/status', timeout=2, verify=False).status_code in (200, 401, 403):
                global _page_ready
                if ssl:
                    webview.settings['IGNORE_SSL_ERRORS'] = True     # our own certificate
                _page_ready = True
                _window.load_url(f'{url}/ui')
                threading.Thread(target=reveal_anyway, daemon=True).start()
                return
        except requests.RequestException:
            time.sleep(0.25)
    why = html.escape(problem[0]) + '<br><br>' if problem else ''
    _window.load_html(message_page(
        'Hydra could not start',
        f'{why}Another program may be using port {port}, or another Hydra is running.'
        f'<br><br>Details are in<br>{html.escape(LOG_PATH)}'))
    reveal()


def add_menus() -> None:
    """pywebview makes the app, Edit and View menus. A Mac user also expects
    Undo, and a Window menu with Cmd+W and Cmd+M."""
    main_menu = AppKit.NSApp.mainMenu()
    edit = main_menu.itemAtIndex_(1).submenu()
    edit.insertItemWithTitle_action_keyEquivalent_atIndex_('Undo', 'undo:', 'z', 0)
    edit.insertItemWithTitle_action_keyEquivalent_atIndex_('Redo', 'redo:', 'Z', 1)
    edit.insertItem_atIndex_(AppKit.NSMenuItem.separatorItem(), 2)
    window_menu = AppKit.NSMenu.alloc().initWithTitle_('Window')
    window_menu.addItemWithTitle_action_keyEquivalent_('Close', 'performClose:', 'w')
    window_menu.addItemWithTitle_action_keyEquivalent_('Minimize', 'performMiniaturize:', 'm')
    window_menu.addItemWithTitle_action_keyEquivalent_('Zoom', 'performZoom:', '')
    holder = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_('Window', None, '')
    holder.setSubmenu_(window_menu)
    main_menu.addItem_(holder)
    AppKit.NSApp.setWindowsMenu_(window_menu)


def message_page(title: str, text: str) -> str:
    return (f'<body style="background:#060606;color:#b8c4b8;font:14px -apple-system;display:grid;'
            f'place-items:center;height:100vh;margin:0;text-align:center;line-height:1.5">'
            f'<div><h2 style="font-weight:500">{title}</h2><p>{text}</p></div></body>')


# ---------------------------------------------------------------------------
# Start at login
# ---------------------------------------------------------------------------
# SMAppService (macOS 13+) puts "Hydra Torrent" in System Settings > General >
# Login Items, where people look for it. It needs the real .app, so a run from
# source says no.

def _login_service():
    if not FROZEN:
        return None
    try:
        objc.loadBundle('ServiceManagement', {},
                        bundle_path='/System/Library/Frameworks/ServiceManagement.framework')
        for name in (b'registerAndReturnError:', b'unregisterAndReturnError:'):
            objc.registerMetaDataForSelector(b'SMAppService', name, {
                'retval': {'type': b'Z'},
                'arguments': {2: {'type': b'o^@', 'null_accepted': True}},
            })
        return objc.lookUpClass('SMAppService').mainAppService()
    except Exception as e:
        logger.warning(f'Start at login is not available: {e}')
        return None


def login_enabled() -> bool:
    service = _login_service()
    return service is not None and service.status() == 1       # SMAppServiceStatusEnabled


def notifications_state() -> str:
    """'on', 'off' (someone said no, or closed the question: macOS then never
    asks again), or 'not asked'. Settings says so when it is off, since nothing
    else would tell them why finished downloads stay quiet."""
    if not FROZEN:
        return 'not asked'
    import UserNotifications as UN
    answer, done = {}, threading.Event()

    def got(settings):
        answer['status'] = settings.authorizationStatus()
        done.set()
    UN.UNUserNotificationCenter.currentNotificationCenter().getNotificationSettingsWithCompletionHandler_(got)
    if not done.wait(3):
        logger.warning('macOS did not say whether notifications are on')
        return 'not asked'
    state = {0: 'not asked', 1: 'off'}.get(answer['status'], 'on')
    logger.info(f'Notifications: {state}')
    return state


def open_notification_settings() -> None:
    AppKit.NSWorkspace.sharedWorkspace().openURL_(Foundation.NSURL.URLWithString_(
        'x-apple.systempreferences:com.apple.Notifications-Settings.extension'))


def startup_choice() -> dict:
    on = login_enabled()
    return {'on': on, 'os': 'mac', 'notifications': notifications_state(),
            'ask': FROZEN and not on and not load_config().get('tray_startup_initialized')}


def set_startup(on: bool) -> dict:
    service = _login_service()
    if service is not None and login_enabled() != on:
        call = service.registerAndReturnError_ if on else service.unregisterAndReturnError_
        ok, error = call(None)
        if not ok:
            logger.warning(f'macOS did not change start at login: {error}')
    save_config_values({'tray_startup_initialized': True})
    return startup_choice()


# ---------------------------------------------------------------------------
# Window
# ---------------------------------------------------------------------------

def ns_window():
    return _window.native if _window is not None else None


def is_full_screen() -> bool:
    return bool(ns_window().styleMask() & AppKit.NSWindowStyleMaskFullScreen)


def show_window() -> None:
    def show():
        w = ns_window()
        if w.isMiniaturized():
            w.deminiaturize_(None)
        w.makeKeyAndOrderFront_(None)
        AppKit.NSApp.activateIgnoringOtherApps_(True)
    AppHelper.callAfter(show)


def reveal() -> None:
    """The window is made hidden, and shown once, at its final size."""
    global _revealed
    if not _revealed:
        _revealed = True
        show_window()


def reveal_anyway() -> None:
    """A page error must not leave Hydra invisible."""
    time.sleep(8)
    reveal()


def place_buttons() -> None:
    """Centre close/minimise/zoom in the page's own top bar, which is taller
    than a Mac title bar. macOS puts them back whenever the window changes."""
    w = ns_window()
    if w is None or is_full_screen():
        return
    buttons = [w.standardWindowButton_(b) for b in (
        AppKit.NSWindowCloseButton, AppKit.NSWindowMiniaturizeButton, AppKit.NSWindowZoomButton)]
    bar = buttons[0].superview().superview()          # the title bar's container
    frame = bar.frame()
    frame.size.height = TITLEBAR_HEIGHT
    frame.origin.y = w.frame().size.height - TITLEBAR_HEIGHT
    bar.setFrame_(frame)
    for n, b in enumerate(buttons):
        b.setHidden_(False)
        b.setFrameOrigin_((14 + n * 20, (TITLEBAR_HEIGHT - b.frame().size.height) / 2))


class MacAPI:
    """What the page can call as pywebview.api. The same names as the Windows
    one (webview_api.py); calls arrive on their own threads."""

    def __init__(self):
        self._spans = []

    def size_to_content(self, width, height):
        def size():
            w = ns_window()
            if getattr(self, '_sized', False) or is_full_screen():
                return
            self._sized = True
            if w.setFrameUsingName_('main'):            # where it was last time
                w.setFrameAutosaveName_('main')
                return
            room = (w.screen() or AppKit.NSScreen.mainScreen()).visibleFrame()
            wide = min(float(width), room.size.width)
            high = min(float(height), room.size.height)
            w.setFrame_display_(((room.origin.x + (room.size.width - wide) / 2,
                                  room.origin.y + (room.size.height - high) / 2), (wide, high)), True)
            w.setFrameAutosaveName_('main')
        AppHelper.callAfter(size)

    def reveal(self):
        reveal()

    def set_titlebar_hits(self, spans, height_frac=None):
        """Which parts of the top bar are clickable; the rest moves the window."""
        self._spans = [(float(a), float(b)) for a, b in spans or []]

    def startup_choice(self):
        return startup_choice()

    def set_startup(self, on):
        return set_startup(bool(on))

    def open_notification_settings(self):
        open_notification_settings()

    def read_clipboard(self):
        """Text on the clipboard, for the page's own right-click menu:
        pywebview empties the Mac's, Paste included."""
        text = AppKit.NSPasteboard.generalPasteboard().stringForType_(AppKit.NSPasteboardTypeString)
        return str(text) if text is not None else ''

    def write_clipboard(self, text):
        board = AppKit.NSPasteboard.generalPasteboard()
        board.clearContents()
        return bool(board.setString_forType_(str(text or ''), AppKit.NSPasteboardTypeString))

    def open_plex_signin(self, url):
        """The page can't open a browser itself in the app, so open Plex's
        approval page in the real one. Only that page, nothing else."""
        if not str(url).startswith('https://app.plex.tv/auth#?'):
            return False
        return bool(AppKit.NSWorkspace.sharedWorkspace().openURL_(
            Foundation.NSURL.URLWithString_(url)))

    def browse_folder(self, current_path=''):
        try:
            picked = _window.create_file_dialog(webview.FileDialog.FOLDER, directory=current_path or '')
        except Exception as e:
            logger.warning(f'Folder picker failed: {e}')
            return None
        return picked[0] if picked else None


def title_bar_click(api, event):
    """The page's top bar works like a Mac title bar: drag to move, double-click
    for whatever System Settings says. Returns None for a click used up here."""
    w = ns_window()
    if not _page_ready or event.window() != w or is_full_screen():
        return event
    size, at = w.frame().size, event.locationInWindow()
    if at.y < size.height - TITLEBAR_HEIGHT or at.y > size.height - 4:     # the top 4 px resize
        return event
    if at.x < 78 or at.x > size.width - 4:             # close, minimise, zoom
        return event
    across = at.x / size.width
    if any(a <= across <= b for a, b in api._spans):
        return event
    if event.clickCount() == 2:
        wish = Foundation.NSUserDefaults.standardUserDefaults().stringForKey_('AppleActionOnDoubleClick')
        if wish == 'Minimize':
            w.miniaturize_(None)
        elif wish != 'None':
            w.zoom_(None)
    else:
        w.performWindowDragWithEvent_(event)
    return None


# ---------------------------------------------------------------------------
# Menu bar
# ---------------------------------------------------------------------------

class HydraMenuBar(AppKit.NSObject):

    def init(self):
        self = objc.super(HydraMenuBar, self).init()
        if self is None:
            return None
        self.vpn_text = 'VPN: checking...'
        self.alert = None
        self.item = AppKit.NSStatusBar.systemStatusBar().statusItemWithLength_(
            AppKit.NSVariableStatusItemLength)
        picture = AppKit.NSImage.alloc().initWithContentsOfFile_(resource('mac/menubar.png'))
        sharp = AppKit.NSImageRep.imageRepWithContentsOfFile_(resource('mac/menubar@2x.png'))
        sharp.setSize_(picture.size())
        picture.addRepresentation_(sharp)
        picture.setTemplate_(True)                  # black or white to suit the menu bar
        self.item.button().setImage_(picture)
        self.item.button().setToolTip_(TITLE)
        self.item.button().setAccessibilityLabel_(TITLE)
        menu = AppKit.NSMenu.alloc().init()
        menu.setDelegate_(self)
        menu.setAutoenablesItems_(False)
        self.item.setMenu_(menu)
        self.status_line = menu.addItemWithTitle_action_keyEquivalent_(self.vpn_text, None, '')
        self.status_line.setEnabled_(False)
        menu.addItem_(AppKit.NSMenuItem.separatorItem())
        for title, action in (('Open Hydra', 'openHydra:'), ('Pause All', 'pauseAll:'),
                              ('Resume All', 'resumeAll:')):
            menu.addItemWithTitle_action_keyEquivalent_(title, action, '').setTarget_(self)
        menu.addItem_(AppKit.NSMenuItem.separatorItem())
        self.login_line = menu.addItemWithTitle_action_keyEquivalent_('Start at Login', 'toggleLogin:', '')
        self.login_line.setTarget_(self)
        menu.addItem_(AppKit.NSMenuItem.separatorItem())
        menu.addItemWithTitle_action_keyEquivalent_('Quit Hydra', 'terminate:', '').setTarget_(AppKit.NSApp)
        return self

    def menuWillOpen_(self, menu):
        self.login_line.setState_(int(login_enabled()))

    def openHydra_(self, sender):
        show_window()

    def pauseAll_(self, sender):
        threading.Thread(target=bulk, args=('pause',), daemon=True).start()

    def resumeAll_(self, sender):
        threading.Thread(target=bulk, args=('resume',), daemon=True).start()

    def toggleLogin_(self, sender):
        def change():
            choice = set_startup(not login_enabled())
            if _page_ready:
                _window.evaluate_js(f'window.showStartup && showStartup({json.dumps(choice)})')
        threading.Thread(target=change, daemon=True).start()

    @objc.python_method
    def update(self, text, alert):
        if text != self.vpn_text:
            self.vpn_text = text
            self.status_line.setTitle_(text)
            self.item.button().setToolTip_(f'{TITLE}\n{text}')
        if alert != self.alert:
            self.alert = alert
            self.item.button().setContentTintColor_(AppKit.NSColor.systemRedColor() if alert else None)


def vpn_line(connected: bool, vpn_ip, required: bool) -> tuple:
    """(menu text, red icon?). Red only when the kill switch is holding traffic
    back: for someone who chose not to use a VPN it would be red for ever."""
    if connected:
        return (f'VPN: protected ({vpn_ip})' if vpn_ip else 'VPN: protected'), False
    if required:
        return 'VPN: down, downloads are held back', True
    return 'VPN: not connected', False


def bulk(action: str) -> None:
    import hydra_daemon
    from daemon_models import TransfersBulkRequest
    names = [t.name for t in hydra_daemon.list_transfers() if bool(t.paused) == (action == 'resume')]
    for n in range(0, len(names), 500):
        try:
            hydra_daemon.transfers_bulk(TransfersBulkRequest(names=names[n:n + 500], action=action))
        except Exception as e:
            logger.warning(f'Menu bar: {action} all: {getattr(e, "detail", e)}')
            return


# ---------------------------------------------------------------------------
# "Download finished" notifications
# ---------------------------------------------------------------------------

def finished_text(t) -> str:
    """The same words as the Windows notification (hydra_tray.py)."""
    if t.moved_to_plex and t.plex_path:
        return 'Moved to Plex ' + ('TV' if '/tv' in t.plex_path.lower() else 'Movies')
    return 'Download finished'


def newly_finished(transfers, seen):
    """(those that finished since last time, the new 'seen'). status, never raw
    progress: see the note in hydra_tray._check_completions."""
    done = {t.name: t for t in transfers if t.status in ('Seeding', 'Finished')}
    here = {t.name for t in transfers}
    if seen is None:
        return [], set(done)
    # Finishing long ago isn't news: see hydra_tray._just_finished.
    fresh = [t for name, t in done.items() if name not in seen
             and (t.completed_at is None or time.time() - t.completed_at < 600)]
    return fresh, (seen & here) | set(done)


def notify(title: str, text: str) -> None:
    """macOS asks the user the first time, so it is first asked when there is
    something to tell."""
    if not FROZEN:
        return
    import UserNotifications as UN
    centre = UN.UNUserNotificationCenter.currentNotificationCenter()

    def added(error):
        if error is not None:
            logger.warning(f'macOS did not show a notification: {error}')

    def answered(allowed, error):
        logger.info(f'Notifications allowed: {bool(allowed)}')
        if not allowed:
            logger.info(f'macOS does not allow notifications: {error}')
            return
        note = UN.UNMutableNotificationContent.alloc().init()
        note.setTitle_(title[:100])
        note.setBody_(text)
        centre.addNotificationRequest_withCompletionHandler_(
            UN.UNNotificationRequest.requestWithIdentifier_content_trigger_(title, note, None), added)
    centre.requestAuthorizationWithOptions_completionHandler_(
        UN.UNAuthorizationOptionAlert, answered)


def watch(menu_bar) -> None:
    """Every few seconds: the VPN line in the menu, and finished downloads."""
    seen = None
    while not _quitting:
        time.sleep(3)
        if not _page_ready:
            continue
        try:
            import hydra_daemon
            connected, _iface, ip = hydra_daemon.engine.vpn_guard.cached_status()
            line = vpn_line(connected, ip, bool(load_config().get('vpn_required', False)))
            AppHelper.callAfter(menu_bar.update, *line)
            fresh, seen = newly_finished(hydra_daemon.list_transfers(), seen)
            for t in fresh[:5]:
                notify(t.name, finished_text(t))
        except Exception as e:
            logger.warning(f'Menu bar: {e}')


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

class HydraAppDelegate(BrowserView.AppDelegate):
    """pywebview's own refuses to quit while our window hides on close, which
    would also stop the Mac from logging out or shutting down."""

    def applicationShouldTerminate_(self, app):
        global _quitting
        _quitting = True
        logger.info('Quitting')
        try:
            if 'hydra_daemon' in sys.modules:
                sys.modules['hydra_daemon'].engine.shutdown()
        except Exception as e:
            logger.error(f'Could not save before quitting: {e}')
        logging.shutdown()
        os._exit(0)

    def applicationShouldHandleReopen_hasVisibleWindows_(self, app, visible):
        if _revealed:
            show_window()                  # the Dock icon was clicked
        return False

    def windowChanged_(self, note):
        if note.object() == ns_window():
            place_buttons()

    def fullScreenChanged_(self, note):
        if note.object() != ns_window():
            return
        full = is_full_screen()
        place_buttons()
        threading.Thread(target=_window.evaluate_js, daemon=True, args=(
            f"document.body.classList.toggle('mac-full', {'true' if full else 'false'})",)).start()
        if not full and getattr(self, 'hide_next', False):
            self.hide_next = False
            ns_window().orderOut_(None)


def on_closing():
    """The red button and Cmd+W hide the window."""
    w = ns_window()
    if is_full_screen():
        # Hiding a full screen window leaves an empty black screen behind.
        BrowserView._shared_app_delegate.hide_next = True
        w.toggleFullScreen_(None)
    else:
        w.orderOut_(None)
    return False


def on_loaded():
    if _page_ready:
        _window.evaluate_js("document.body.classList.add('frameless', 'mac');"
                            "window.hydraSizeAndReveal ? hydraSizeAndReveal() : pywebview.api.reveal()")


def main() -> None:
    global _window
    if not only_one():
        show_the_other_one()
        return
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:
        pass

    api = MacAPI()
    _window = webview.create_window(
        TITLE, html=message_page('Starting Hydra', ''),
        width=1440, height=900, min_size=MIN_SIZE,
        frameless=True, easy_drag=False, hidden=True,
        js_api=api, background_color='#060606',
    )
    # The page marks its top bar as a drag area for other platforms. Here
    # title_bar_click does that, the way a Mac title bar does.
    webview.settings['DRAG_REGION_SELECTOR'] = '.not-used-on-mac'
    _window.events.closing += on_closing
    _window.events.loaded += on_loaded

    delegate = HydraAppDelegate.alloc().init()
    BrowserView._shared_app_delegate = delegate
    keep = []                                # AppKit doesn't hold on to these

    def before_show():
        """On the main thread, once the window exists and before it is shown."""
        centre = Foundation.NSNotificationCenter.defaultCenter()
        for name in (AppKit.NSWindowDidResizeNotification, AppKit.NSWindowDidBecomeKeyNotification,
                     AppKit.NSWindowDidResignKeyNotification):
            centre.addObserver_selector_name_object_(delegate, 'windowChanged:', name, None)
        for name in (AppKit.NSWindowDidEnterFullScreenNotification,
                     AppKit.NSWindowDidExitFullScreenNotification):
            centre.addObserver_selector_name_object_(delegate, 'fullScreenChanged:', name, None)
        keep.append(AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskLeftMouseDown, lambda event: title_bar_click(api, event)))
        # macOS slows down an app with no window showing ("App Nap"). Seeding
        # carries on at full speed. The Mac may still go to sleep.
        keep.append(Foundation.NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
            Foundation.NSActivityUserInitiatedAllowingIdleSystemSleep, 'Downloading and seeding'))
        bar = HydraMenuBar.alloc().init()
        keep.append(bar)
        threading.Thread(target=watch, args=(bar,), daemon=True, name='menu-bar').start()
        place_buttons()
    _window.events.before_show += before_show

    # private_mode wipes the chosen theme at every start
    webview.start(start_and_open, private_mode=False)


if __name__ == '__main__':
    main()
