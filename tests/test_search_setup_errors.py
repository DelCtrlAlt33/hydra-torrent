"""Search tells a new user what to set up instead of "see hydra.log".

Found by installing the Unraid template fresh (2026-12-09): the first thing a
new user tries is a search, and with no Jackett configured it answered
"Search failed (jackett) - see hydra.log for details", after trying
127.0.0.1:9117 with an empty API key.
"""

import pytest
import requests
from fastapi import HTTPException

import hydra_daemon as hd
from daemon_models import SearchRequest
from search import JackettHTTPError


@pytest.fixture
def cfg(monkeypatch):
    c = {}
    monkeypatch.setattr(hd, "load_config", lambda: dict(c))
    return c


def _search():
    with pytest.raises(HTTPException) as exc:
        hd.do_search(SearchRequest(query="sintel", mode="jackett"))
    return exc.value


def test_no_api_key_says_set_up_jackett_without_trying(cfg, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not contact Jackett without an API key")
    monkeypatch.setattr(hd, "search_indexer", boom)
    e = _search()
    assert e.status_code == 400
    assert "Settings > Indexer" in e.detail and "Jackett" in e.detail


def test_unreachable_jackett_names_the_url(cfg, monkeypatch):
    cfg.update(indexing_server="http://127.0.0.1:9117", jackett_api_key="k")
    def refuse(*a, **k):
        raise requests.exceptions.ConnectionError("refused")
    monkeypatch.setattr(hd, "search_indexer", refuse)
    e = _search()
    assert e.status_code == 502
    assert "http://127.0.0.1:9117" in e.detail and "server's IP" in e.detail


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_key_says_so(cfg, monkeypatch, status):
    cfg.update(indexing_server="http://jackett:9117", jackett_api_key="wrong")
    def reject(*a, **k):
        raise JackettHTTPError(status)
    monkeypatch.setattr(hd, "search_indexer", reject)
    e = _search()
    assert e.status_code == 400
    assert "API key" in e.detail


def test_other_jackett_errors_stay_generic(cfg, monkeypatch):
    cfg.update(indexing_server="http://jackett:9117", jackett_api_key="k")
    def broken(*a, **k):
        raise JackettHTTPError(500)
    monkeypatch.setattr(hd, "search_indexer", broken)
    e = _search()
    assert e.status_code == 500
    assert "see hydra.log" in e.detail


def test_rejected_key_names_where_jackett_keeps_it(cfg, monkeypatch):
    cfg.update(indexing_server="http://jackett:9117", jackett_api_key="wrong")
    monkeypatch.setattr(hd, "known_indexer_kind", lambda *a: "jackett")
    monkeypatch.setattr(hd, "search_indexer", lambda *a: (_ for _ in ()).throw(JackettHTTPError(401)))
    e = _search()
    assert "Jackett's page" in e.detail and "Prowlarr" not in e.detail


def test_rejected_key_names_where_prowlarr_keeps_it(cfg, monkeypatch):
    cfg.update(indexing_server="http://prowlarr:9696", jackett_api_key="wrong")
    monkeypatch.setattr(hd, "known_indexer_kind", lambda *a: None)
    monkeypatch.setattr(hd, "search_indexer", lambda *a: (_ for _ in ()).throw(JackettHTTPError(401)))
    e = _search()
    assert "Prowlarr's Settings > General" in e.detail and "Jackett" not in e.detail
