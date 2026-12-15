"""Hydra's window must appear, however slowly Windows starts it.

Found on a Windows 11 test VM: WebView2 took two minutes to start the first
time. The fallback had already tried to show the window, failed, and marked it
as shown, so the page's own call did nothing. Hydra ran, with a tray icon and
no window.
"""
import sys
import types

import pytest

if sys.platform != "win32":
    pytest.skip("Hydra's own window is Windows only", allow_module_level=True)

# pywebview is only in the Windows build, and nothing here needs the real one.
if "webview" not in sys.modules:
    try:
        import webview  # noqa: F401
    except ImportError:
        sys.modules["webview"] = types.ModuleType("webview")
wa = pytest.importorskip("webview_api")


class _Window:
    def __init__(self, fails):
        self.fails, self.shown = fails, 0

    def show(self):
        if self.fails:
            self.fails -= 1
            raise RuntimeError("Main window failed to start")
        self.shown += 1


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(wa, "_revealed", False)
    monkeypatch.setattr(wa, "ensure_on_screen", lambda *a, **k: None)

    def make(fails):
        a = wa.WebViewAPI()
        a._window = _Window(fails)
        return a
    return make


def test_a_failed_try_does_not_count_as_shown(api):
    a = api(1)
    with pytest.raises(RuntimeError):
        a.reveal()
    a.reveal()                      # the page, once it is ready
    assert a._window.shown == 1
    a.reveal()
    assert a._window.shown == 1, "shown once, or it would pop back up after being closed to the tray"


def test_the_fallback_keeps_trying(api):
    a = api(3)
    assert wa._keep_trying(a.reveal, tries=5, gap=0)
    assert a._window.shown == 1
    b = api(99)
    wa._revealed = False
    assert not wa._keep_trying(b.reveal, tries=5, gap=0)


def test_a_failed_webview_start_is_tried_again():
    # pywebview only logs the failure. On the test VM that left a black window.
    import logging
    import threading
    loaded, failure, tries = threading.Event(), wa._BrowserFailure(), []
    log = logging.Logger("pywebview-test")
    log.addHandler(failure)

    def replace():
        tries.append(1)
        if len(tries) < 3:
            log.error("WebView2 initialization failed with exception:\n timed out")
        else:
            loaded.set()

    log.error("Something else went wrong")
    assert not failure.failed.is_set()
    log.error("WebView2 initialization failed with exception:\n timed out")
    assert wa._keep_browser_alive(loaded, failure, replace, tries=5, gap=0)
    assert len(tries) == 3


def test_it_gives_up_after_a_few_tries():
    import threading
    failure, tries = wa._BrowserFailure(), []
    failure.failed.set()

    def replace():
        tries.append(1)
        failure.failed.set()

    assert not wa._keep_browser_alive(threading.Event(), failure, replace, tries=4, gap=0)
    assert len(tries) == 4
