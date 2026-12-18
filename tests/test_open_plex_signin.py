"""Sign in with Plex must open Plex's page in the real browser from the app.

Found on the Mac: inside the app's window a page can't open the browser by
itself, so the button did nothing. The Windows window is the same. Both apps
now open it themselves, and only Plex's sign-in page, so the page can't use
this to open anything else.
"""
import sys
import types

import pytest

if sys.platform != "win32":
    pytest.skip("Hydra's own window is Windows only", allow_module_level=True)

if "webview" not in sys.modules:
    try:
        import webview  # noqa: F401
    except ImportError:
        sys.modules["webview"] = types.ModuleType("webview")
wa = pytest.importorskip("webview_api")

PLEX = "https://app.plex.tv/auth#?clientID=abc&code=xyz&context%5Bdevice%5D%5Bproduct%5D=Hydra+Torrent"


@pytest.fixture
def opened(monkeypatch):
    import webbrowser
    seen = []
    monkeypatch.setattr(webbrowser, "open", lambda url: seen.append(url) or True)
    return seen


def test_opens_the_plex_page(opened):
    assert wa.WebViewAPI().open_plex_signin(PLEX) is True
    assert opened == [PLEX]


@pytest.mark.parametrize("url", [
    "https://example.com/",
    "file:///C:/Windows/System32/calc.exe",
    "http://app.plex.tv/auth#?code=1",              # not https
    "https://app.plex.tv.evil.example/auth#?code=1",
    "https://app.plex.tv/desktop",                  # Plex, but not the sign-in page
    "",
    None,
])
def test_opens_nothing_else(opened, url):
    assert wa.WebViewAPI().open_plex_signin(url) is False
    assert opened == []
