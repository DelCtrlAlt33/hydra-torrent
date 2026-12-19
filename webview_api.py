"""PyWebView JS API and frameless window helpers for Hydra Torrent."""

import ctypes
import ctypes.wintypes
import logging
import os
import threading
import time

import webview

from window_lookup import find_window
from window_placement import fix_placement, maximized_bounds, resize_rect

logger = logging.getLogger("hydra_torrent")

# ── Win32 constants ──────────────────────────────────────────────────────────

WM_GETMINMAXINFO = 0x0024
WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
GWL_STYLE = -16
GWLP_WNDPROC = -4
WS_THICKFRAME = 0x00040000
WS_CAPTION = 0x00C00000
HTCAPTION = 2
HTCLIENT = 1
TITLEBAR_HEIGHT = 34           # px - must match .titlebar height in index.html
TITLEBAR_CONTROLS_WIDTH = 138  # px - space reserved for min/max/close buttons

# Clickable spans inside the title bar (tabs, update badge, VPN badge), as
# [start, end] fractions of the window width, reported by the page through
# set_titlebar_hits(). The title bar is otherwise a Windows caption (drag
# area), which would swallow clicks on anything the page puts there.
# Fractions, not pixels, so they stay right at any display scaling.
_titlebar_click_spans = []
_revealed = False
_titlebar_height_frac = None


def is_titlebar_click(local_x, local_y, win_w, win_h):
    """True when a point in the title bar band is over something clickable."""
    if win_w <= 0:
        return False
    fx = local_x / win_w
    return any(a <= fx <= b for a, b in _titlebar_click_spans)


def in_titlebar_band(local_y, win_h):
    if _titlebar_height_frac is not None and win_h > 0:
        return local_y / win_h < _titlebar_height_frac
    return local_y < TITLEBAR_HEIGHT


# ── Win32 function signatures (64-bit) ───────────────────────────────────────

SetWindowLongPtrW = ctypes.windll.user32.SetWindowLongPtrW
SetWindowLongPtrW.restype = ctypes.c_int64
SetWindowLongPtrW.argtypes = [ctypes.wintypes.HWND, ctypes.c_int, ctypes.c_int64]

CallWindowProcW = ctypes.windll.user32.CallWindowProcW
CallWindowProcW.restype = ctypes.c_int64
CallWindowProcW.argtypes = [ctypes.c_int64, ctypes.wintypes.HWND, ctypes.c_uint,
                            ctypes.c_uint64, ctypes.c_int64]

GetWindowRect = ctypes.windll.user32.GetWindowRect

WNDPROC = ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.wintypes.HWND, ctypes.c_uint,
                           ctypes.c_uint64, ctypes.c_int64)

# ── Window state via Win32 ───────────────────────────────────────────────────
# pywebview's own minimize()/maximize()/move() misbehaved on a 125%-scaled
# display: the window ended up "maximized" at (-26214, 26214) or parked at
# x=26214, i.e. +/-32768 divided by the display scale, invisible but still
# "visible" to Windows, with the min/max buttons seemingly dead. Windows' own
# ShowWindow/SetWindowPos behave correctly there (verified on the affected
# laptop), so min/max/resize go through them directly, and a small watchdog
# rescues a window that still ends up off every screen.

SW_MAXIMIZE = 3
SW_MINIMIZE = 6
SW_RESTORE = 9
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_NOMOVE = 0x0002
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79
SPI_GETWORKAREA = 48
WINDOW_TITLE = 'Hydra Torrent'


def _find_hwnd(title=WINDOW_TITLE):
    """This process's own top-level window with the given title, or 0.

    Never title alone: another program can have a window with the same title
    (a File Explorer tab on a folder called "Hydra Torrent" does), and every
    minimize/maximize/resize then acted on that one. See window_lookup.py.
    """
    return find_window(title, pid=os.getpid())


def _window_rect(hwnd):
    r = ctypes.wintypes.RECT()
    ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r))
    return (r.left, r.top, r.right, r.bottom)


def _work_area():
    r = ctypes.wintypes.RECT()
    ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(r), 0)
    return (r.left, r.top, r.right, r.bottom)


class _MonitorInfo(ctypes.Structure):
    _fields_ = [('cbSize', ctypes.wintypes.DWORD), ('rcMonitor', ctypes.wintypes.RECT),
                ('rcWork', ctypes.wintypes.RECT), ('dwFlags', ctypes.wintypes.DWORD)]


class _MinMaxInfo(ctypes.Structure):
    _fields_ = [(name, ctypes.wintypes.POINT) for name in (
        'reserved', 'max_size', 'max_position', 'min_track', 'max_track')]


_MonitorFromWindow = ctypes.windll.user32.MonitorFromWindow
_MonitorFromWindow.restype = ctypes.c_void_p
_MonitorFromWindow.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.DWORD]
_GetMonitorInfoW = ctypes.windll.user32.GetMonitorInfoW
_GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MonitorInfo)]


def _maximize_inside_work_area(hwnd, lparam):
    """Answer WM_GETMINMAXINFO for the monitor the window is on."""
    info = _MonitorInfo(cbSize=ctypes.sizeof(_MonitorInfo))
    if not _GetMonitorInfoW(_MonitorFromWindow(hwnd, 2), ctypes.byref(info)):     # 2: nearest
        return
    m, w = info.rcMonitor, info.rcWork
    x, y, width, height = maximized_bounds((m.left, m.top, m.right, m.bottom),
                                           (w.left, w.top, w.right, w.bottom))
    limits = ctypes.cast(lparam, ctypes.POINTER(_MinMaxInfo)).contents
    limits.max_position.x, limits.max_position.y = x, y
    limits.max_size.x, limits.max_size.y = width, height


def _virtual_screen():
    gm = ctypes.windll.user32.GetSystemMetrics
    left, top = gm(SM_XVIRTUALSCREEN), gm(SM_YVIRTUALSCREEN)
    return (left, top, left + gm(SM_CXVIRTUALSCREEN), top + gm(SM_CYVIRTUALSCREEN))


def ensure_on_screen(include_hidden=False):
    """If the window is visible to Windows but effectively on no screen (or
    bigger than the usable screen), put it back. Returns True if it moved it.
    Skips minimized windows, and hidden ones unless include_hidden (used once
    at startup, to place the window before it is first shown)."""
    user32 = ctypes.windll.user32
    hwnd = _find_hwnd()
    if not hwnd or user32.IsIconic(hwnd):
        return False
    if not include_hidden and not user32.IsWindowVisible(hwnd):
        return False
    maximized = bool(user32.IsZoomed(hwnd))
    fix = fix_placement(_window_rect(hwnd), _virtual_screen(), _work_area(), maximized=maximized)
    if fix is None:
        return False
    if maximized:
        # A maximized window parked off-screen: leave that state first, then
        # place the restored window.
        user32.ShowWindow(hwnd, SW_RESTORE)
        fix = fix_placement(_window_rect(hwnd), _virtual_screen(), _work_area())
        if fix is None:
            return True
    x, y, w, h = fix
    user32.SetWindowPos(hwnd, 0, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE | SWP_SHOWWINDOW)
    return True


def _watch_window_placement():
    while True:
        time.sleep(1.5)
        try:
            ensure_on_screen()
        except Exception:
            pass


# ── Resize overlay JS (injected into page) ───────────────────────────────────

_RESIZE_JS = """
(function() {
    if (document.getElementById('resize-edges')) return;
    var B = 8;
    // The minimize/maximize/close buttons sit in the top-right of the title
    // bar. These invisible resize strips used to run across the whole top edge
    // and right edge, so a click near the top of a button started a resize drag
    // instead of pressing the button. Keep every strip clear of the controls.
    var T = 34;    // title bar height (TITLEBAR_HEIGHT)
    var C = 146;   // controls width plus margin (TITLEBAR_CONTROLS_WIDTH + 8)
    var edges = [
        {id:'r-left',   css:'left:0;top:0;width:'+B+'px;height:100%;cursor:ew-resize',              dir:'left'},
        {id:'r-right',  css:'right:0;top:'+T+'px;width:'+B+'px;height:calc(100% - '+T+'px);cursor:ew-resize', dir:'right'},
        {id:'r-top',    css:'left:0;top:0;width:calc(100% - '+C+'px);height:'+B+'px;cursor:ns-resize', dir:'top'},
        {id:'r-bottom', css:'left:0;bottom:0;width:100%;height:'+B+'px;cursor:ns-resize',           dir:'bottom'},
        {id:'r-tl',     css:'left:0;top:0;width:'+B*2+'px;height:'+B*2+'px;cursor:nwse-resize',     dir:'topleft'},
        {id:'r-bl',     css:'left:0;bottom:0;width:'+B*2+'px;height:'+B*2+'px;cursor:nesw-resize',  dir:'bottomleft'},
        {id:'r-br',     css:'right:0;bottom:0;width:'+B*2+'px;height:'+B*2+'px;cursor:nwse-resize', dir:'bottomright'},
    ];
    var dragging = null, lastX = 0, lastY = 0;
    edges.forEach(function(e) {
        var el = document.createElement('div');
        el.id = e.id;
        el.style.cssText = 'position:fixed;z-index:9999;' + e.css;
        el.addEventListener('mousedown', function(ev) {
            ev.preventDefault(); ev.stopPropagation();
            dragging = e.dir; lastX = ev.screenX; lastY = ev.screenY;
        });
        document.body.appendChild(el);
    });
    document.addEventListener('mousemove', function(ev) {
        if (!dragging) return;
        var dx = ev.screenX - lastX, dy = ev.screenY - lastY;
        lastX = ev.screenX; lastY = ev.screenY;
        if (window.pywebview && window.pywebview.api) {
            window.pywebview.api.do_resize(dx, dy, dragging);
        }
    });
    document.addEventListener('mouseup', function() { dragging = null; });
    document.body.insertAdjacentHTML('beforeend', '<span id="resize-edges"></span>');
})();
"""


# ── WebViewAPI ───────────────────────────────────────────────────────────────

# --- clipboard (Win32), for the page's right-click menu ---------------------
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002


def _clipboard_api():
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    user32.OpenClipboard.argtypes = [ctypes.wintypes.HWND]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.GetClipboardData.argtypes = [ctypes.wintypes.UINT]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [ctypes.wintypes.UINT, ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [ctypes.wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    return user32, kernel32


def _open_clipboard(user32) -> bool:
    for _ in range(10):                 # another program may hold it a moment
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.02)
    return False


def clipboard_text() -> str:
    user32, kernel32 = _clipboard_api()
    if not _open_clipboard(user32):
        return ''
    try:
        handle = user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return ''
        ptr = kernel32.GlobalLock(handle)
        try:
            return ctypes.wstring_at(ptr) if ptr else ''
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def set_clipboard_text(text: str) -> bool:
    user32, kernel32 = _clipboard_api()
    data = ctypes.create_unicode_buffer(text)
    size = ctypes.sizeof(data)
    mem = kernel32.GlobalAlloc(_GMEM_MOVEABLE, size)
    if not mem:
        return False
    ptr = kernel32.GlobalLock(mem)
    ctypes.memmove(ptr, data, size)
    kernel32.GlobalUnlock(mem)
    if not _open_clipboard(user32):
        kernel32.GlobalFree(mem)
        return False
    try:
        user32.EmptyClipboard()
        if user32.SetClipboardData(_CF_UNICODETEXT, mem):
            return True             # the clipboard owns the memory now
        kernel32.GlobalFree(mem)
        return False
    finally:
        user32.CloseClipboard()


class WebViewAPI:
    """JS-callable API for pywebview window controls (min/max/close)."""

    def __init__(self, hide_on_close: bool = False):
        self._window = None
        self._hide_on_close = hide_on_close

    def set_window(self, window):
        self._window = window

    def minimize(self):
        hwnd = _find_hwnd()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, SW_MINIMIZE)
        elif self._window:
            self._window.minimize()

    def maximize(self):
        hwnd = _find_hwnd()
        if hwnd:
            user32 = ctypes.windll.user32
            user32.ShowWindow(hwnd, SW_RESTORE if user32.IsZoomed(hwnd) else SW_MAXIMIZE)
        elif self._window:
            if self._window.maximized:
                self._window.restore()
            else:
                self._window.maximize()

    def is_maximized(self):
        """For the title bar: lets the page show the "restore" icon instead of
        "maximize" while the window is maximized (however it got maximized:
        the button, a title-bar double-click, Win+Up)."""
        hwnd = _find_hwnd()
        if hwnd:
            return bool(ctypes.windll.user32.IsZoomed(hwnd))
        return bool(self._window and self._window.maximized)

    def close(self):
        if self._window:
            if self._hide_on_close:
                self._window.hide()
            else:
                self._window.destroy()

    def size_to_content(self, width, height):
        """Resize the window to fit the page's actual rendered content
        (called once on first load with document.documentElement.scrollHeight)
        instead of guessing a fixed pixel size that's wrong on some
        screen/DPI/content-state combination. No-op if already maximized -
        respect that instead of fighting it."""
        if not self._window or self._window.maximized:
            return
        # Windows' own SetWindowPos, not pywebview's resize(): that one passes
        # SWP_SHOWWINDOW, which made the still-hidden window pop up halfway
        # through sizing. Same pixel values pywebview would have used.
        try:
            hwnd = _find_hwnd()
            if hwnd:
                if ctypes.windll.user32.IsZoomed(hwnd):
                    return
                ctypes.windll.user32.SetWindowPos(
                    hwnd, 0, 0, 0, int(width), int(height),
                    SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE)
            else:
                self._window.resize(int(width), int(height))
        except Exception:
            pass
        # The content can be taller than a small/scaled screen: fit it.
        try:
            ensure_on_screen(include_hidden=True)
        except Exception:
            pass

    def reveal(self):
        """First show of the window. It is created hidden so the frame
        styling and the size-to-content pass happen out of sight, instead of
        the user watching it change size several times as it opens. Called by
        the page once it has sized itself, or by the startup fallback timer."""
        global _revealed
        if _revealed or not self._window:
            return
        try:
            ensure_on_screen(include_hidden=True)
        except Exception:
            pass
        # Raises when the window isn't up yet, so it only counts as shown
        # after this. Marking it first hid Hydra for good on a slow PC: the
        # fallback came too early, failed, and the page's own call, two
        # minutes later, was ignored.
        self._window.show()
        _revealed = True

    def set_titlebar_hits(self, spans, height_frac=None):
        """From the page: which horizontal spans of the title bar are
        clickable (fractions of the window width) and how tall the bar is
        (fraction of the window height)."""
        global _titlebar_click_spans, _titlebar_height_frac
        clean = []
        for span in spans or []:
            try:
                a, b = float(span[0]), float(span[1])
            except (TypeError, ValueError, IndexError):
                continue
            if 0 <= a < b <= 1:
                clean.append((a, b))
        _titlebar_click_spans = clean
        try:
            hf = float(height_frac) if height_frac is not None else None
        except (TypeError, ValueError):
            hf = None
        _titlebar_height_frac = hf if hf is not None and 0 < hf < 1 else None

    def startup_choice(self):
        """{'on': starts with Windows, 'ask': the user hasn't been asked yet}"""
        import hydra_tray
        return hydra_tray.startup_choice()

    def set_startup(self, on):
        import hydra_tray
        return hydra_tray.set_startup(bool(on))

    def read_clipboard(self):
        """Text on the clipboard, for the page's own right-click menu:
        pywebview turns WebView2's off, Paste included."""
        return clipboard_text()

    def write_clipboard(self, text):
        return set_clipboard_text(str(text or ''))

    def open_plex_signin(self, url):
        """The page can't open a browser itself in the app, so open Plex's
        approval page in the real one. Only that page, nothing else."""
        if not str(url).startswith('https://app.plex.tv/auth#?'):
            return False
        import webbrowser
        return webbrowser.open(url)

    def browse_folder(self, current_path=''):
        """Native folder picker for the add-torrent dialog's Save at field.
        Returns the chosen path, or None if cancelled or no window/dialog
        support (e.g. accessed as a plain web page instead of the desktop app)."""
        if not self._window:
            return None
        try:
            result = self._window.create_file_dialog(
                webview.FOLDER_DIALOG, directory=current_path or '')
        except Exception:
            return None
        return result[0] if result else None


# ── ResizeAPI ────────────────────────────────────────────────────────────────

class ResizeAPI(WebViewAPI):
    """Extends WebViewAPI with edge-resize support via JS overlay divs."""

    def do_resize(self, dx, dy, direction):
        """Called from JS mousemove handler on edge overlay divs."""
        # Windows' own rectangle and SetWindowPos, not pywebview's x/y/move,
        # which misreport positions on scaled displays (see ensure_on_screen).
        hwnd = _find_hwnd()
        if not hwnd:
            return
        user32 = ctypes.windll.user32
        if user32.IsZoomed(hwnd) or user32.IsIconic(hwnd):
            return
        x, y, w, h = resize_rect(_window_rect(hwnd), dx, dy, direction)
        user32.SetWindowPos(hwnd, 0, int(x), int(y), int(w), int(h),
                            SWP_NOZORDER | SWP_NOACTIVATE)


# ── Frameless window helper ──────────────────────────────────────────────────

_WINDOW_WAIT = 300          # seconds for the window to exist at all


def _keep_trying(show, tries: int = 30, gap: float = 2.0) -> bool:
    """Call show until it works: it raises while the window is still starting."""
    for _ in range(tries):
        try:
            show()
            return True
        except Exception:
            time.sleep(gap)
    return False


class _BrowserFailure(logging.Handler):
    """Notices pywebview reporting that WebView2 did not start. It logs that
    and does nothing else: no event, no second try."""

    def __init__(self):
        super().__init__(logging.ERROR)
        self.failed = threading.Event()

    def emit(self, record):
        if 'WebView2 initialization failed' in str(record.msg):
            self.failed.set()


def _replace_browser(window) -> None:
    """Put a new WebView2 in the window. Asking the failed one to start again
    does not work, even once whatever stopped it is gone."""
    from System import Func, Type
    from webview.platforms import edgechromium, winforms
    form = window.native

    def swap():
        old = form.browser
        form.Controls.Remove(old.webview)
        old.webview.Dispose()
        form.browser = edgechromium.EdgeChrome(form, window, winforms.cache_dir)
    form.Invoke(Func[Type](swap))


def _keep_browser_alive(loaded, failure, replace, tries: int = 5, gap: float = 10.0) -> bool:
    """Until the page has loaded once, start WebView2 again each time Windows
    failed to. On a test VM busy with Windows Update it gave up, and Hydra's
    window stayed black for good. True once the page has loaded."""
    while tries > 0 and not loaded.is_set():
        if not failure.failed.wait(timeout=1.0):
            continue
        tries -= 1
        if loaded.wait(timeout=gap):
            break
        failure.failed.clear()
        logger.warning("Windows could not start WebView2, which shows Hydra's window. Trying again.")
        try:
            replace()
        except Exception as e:
            logger.warning(f"Could not start WebView2 again: {e}")
            failure.failed.set()
    return loaded.is_set()


def apply_frameless(window, title='Hydra Torrent'):
    """Apply Win32 frameless styling to a pywebview window.

    - Removes the Windows title bar (WS_CAPTION)
    - Keeps resize capability (WS_THICKFRAME)
    - Eliminates the 1px DWM border (WM_NCCALCSIZE returns 0)
    - Enables drag from the custom HTML title bar (WM_NCHITTEST → HTCAPTION)
    - Injects JS resize overlays at all edges
    - Adds body.frameless class to show the custom HTML title bar

    Must be called AFTER the window's HWND exists (use in a background thread
    with a short delay, or from the window's shown/loaded event).
    """
    # We need to keep the callback alive for the lifetime of the window
    # so we store it on the window object itself.
    _old_proc = [0]

    def _wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_GETMINMAXINFO:
            result = CallWindowProcW(_old_proc[0], hwnd, msg, wparam, lparam)
            _maximize_inside_work_area(hwnd, lparam)
            return result
        if msg == WM_NCCALCSIZE and wparam:
            return 0  # client area = full window → no border
        if msg == WM_NCHITTEST:
            x = lparam & 0xFFFF
            if x > 32767:
                x -= 65536
            y = (lparam >> 16) & 0xFFFF
            if y > 32767:
                y -= 65536
            rect = ctypes.wintypes.RECT()
            GetWindowRect(hwnd, ctypes.byref(rect))
            local_y = y - rect.top
            local_x = x - rect.left
            win_w = rect.right - rect.left
            win_h = rect.bottom - rect.top
            if (in_titlebar_band(local_y, win_h)
                    and local_x < (win_w - TITLEBAR_CONTROLS_WIDTH)
                    and not is_titlebar_click(local_x, local_y, win_w, win_h)):
                return HTCAPTION
            return HTCLIENT
        return CallWindowProcW(_old_proc[0], hwnd, msg, wparam, lparam)

    callback = WNDPROC(_wndproc)
    callback_ptr = ctypes.cast(callback, ctypes.c_void_p).value

    loaded = threading.Event()

    def _apply():
        # The window starts hidden (see WebViewAPI.reveal), so all of this
        # restyling and resizing happens before the user ever sees it.
        loaded.wait(timeout=10)
        hwnd = 0
        # Windows can take minutes to start WebView2 the first time on a slow
        # PC (two, on a test VM), and until then there is no window.
        deadline = time.monotonic() + _WINDOW_WAIT
        while time.monotonic() < deadline:
            hwnd = _find_hwnd(title)
            if hwnd:
                break
            time.sleep(0.5)
        if not hwnd:
            _reveal_now()
            return
        # Add thick frame (resize), remove caption (title bar)
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_STYLE)
        style |= WS_THICKFRAME
        style &= ~WS_CAPTION
        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_STYLE, style)
        # Subclass the window proc
        _old_proc[0] = SetWindowLongPtrW(hwnd, GWLP_WNDPROC, callback_ptr)
        # Force redraw with new style
        ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0037)
        # SWP_FRAMECHANGED recalculates the non-client area but doesn't
        # trigger a real WM_SIZE, so the embedded WebView2 surface never
        # gets told to repaint - it can be left showing solid black
        # (background_color) even though the page is fully loaded and
        # live underneath. A 1px grow-then-shrink forces an actual size
        # change WebView2 has to repaint for, invisible to the user.
        rect = ctypes.wintypes.RECT()
        GetWindowRect(hwnd, ctypes.byref(rect))
        win_w = rect.right - rect.left
        win_h = rect.bottom - rect.top
        SWP_NOMOVE_NOZORDER = 0x0002 | 0x0004
        ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, win_w, win_h + 1, SWP_NOMOVE_NOZORDER)
        ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, win_w, win_h, SWP_NOMOVE_NOZORDER)
        # Frame is final: let the page measure itself and size the window,
        # then it calls api.reveal(). Fallback: show it anyway after a few
        # seconds so a page error can never leave the app invisible. Started
        # first, because asking the page waits for the page.
        threading.Thread(target=_fallback, daemon=True).start()
        loaded.wait(timeout=600)
        try:
            window.evaluate_js('window.hydraSizeAndReveal && hydraSizeAndReveal()')
        except Exception:
            pass

    def _fallback():
        loaded.wait(timeout=60)
        time.sleep(6.0)
        _reveal_now()

    def _reveal_now():
        api = getattr(window, '_js_api', None)
        _keep_trying(api.reveal if isinstance(api, WebViewAPI) else window.show)

    def _on_loaded():
        window.evaluate_js('document.body.classList.add("frameless")')
        window.evaluate_js(_RESIZE_JS)
        loaded.set()

    # Store callback reference so it doesn't get garbage-collected
    window._frameless_callback = callback

    window.events.loaded += _on_loaded
    failure = _BrowserFailure()
    logging.getLogger('pywebview').addHandler(failure)
    threading.Thread(target=_keep_browser_alive, daemon=True,
                     args=(loaded, failure, lambda: _replace_browser(window))).start()
    threading.Thread(target=_apply, daemon=True).start()
    threading.Thread(target=_watch_window_placement, daemon=True).start()
