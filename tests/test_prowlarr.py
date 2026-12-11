"""Prowlarr support: the one Indexer URL can point at Jackett or Prowlarr.

Prowlarr is what most people replacing Sonarr/Radarr already run, with their
indexers set up in it. Response shapes below are Prowlarr's real
/api/v1/system/status, /api/v1/search and /api/v1/indexer formats.
"""
from unittest.mock import Mock, patch

import pytest
import requests

import search
from health import check_indexer, check_prowlarr
from search import (JackettHTTPError, detect_indexer_kind, search_indexer,
                    search_prowlarr)


@pytest.fixture(autouse=True)
def _clear_cache():
    search._kind_cache.clear()
    yield
    search._kind_cache.clear()


def _resp(status=200, json_data=None, text=""):
    r = Mock()
    r.status_code = status
    r.text = text
    if json_data is None:
        r.json.side_effect = ValueError("not json")
    else:
        r.json.return_value = json_data
    return r


PROWLARR_STATUS = {"appName": "Prowlarr", "version": "1.28.2.4885"}

RELEASES = [
    {"protocol": "torrent", "title": "Sintel.2010.1080p", "size": 1234,
     "indexer": "MyTracker", "magnetUrl": "magnet:?xt=urn:btih:abc",
     "downloadUrl": "http://prowlarr:9696/1/download?link=x",
     "seeders": 50, "leechers": 3, "publishDate": "2026-12-01T10:20:30Z",
     "infoUrl": "https://tracker.example/t/1"},
    {"protocol": "torrent", "title": "Sintel &amp; Friends", "size": 99,
     "indexer": "Other", "downloadUrl": "http://prowlarr:9696/2/download?link=y",
     "seeders": 2, "leechers": 0, "publishDate": "2026-11-01T00:00:00Z"},
    {"protocol": "usenet", "title": "Sintel.nzb", "size": 5,
     "downloadUrl": "http://prowlarr:9696/3/download?link=z"},
    {"protocol": "torrent", "title": "no links at all"},
]


# --- detection -------------------------------------------------------------

def test_detects_prowlarr_from_its_status_route():
    with patch("search.requests.get", return_value=_resp(200, PROWLARR_STATUS)):
        assert detect_indexer_kind("http://h:9696", "k") == "prowlarr"


def test_jackett_404_on_that_route_means_jackett():
    # Checked against a real Jackett: /api/v1/system/status is a 404.
    with patch("search.requests.get", return_value=_resp(404)):
        assert detect_indexer_kind("http://h:9117", "k") == "jackett"


def test_detection_is_cached_so_searches_probe_once():
    get = Mock(return_value=_resp(200, PROWLARR_STATUS))
    with patch("search.requests.get", get):
        detect_indexer_kind("http://h:9696/", "k")
        detect_indexer_kind("http://h:9696", "k")
    assert get.call_count == 1


def test_prowlarr_wrong_key_is_reported_not_mistaken_for_jackett():
    with patch("search.requests.get", return_value=_resp(401)):
        with pytest.raises(JackettHTTPError) as e:
            detect_indexer_kind("http://h:9696", "wrong")
    assert e.value.status == 401
    assert search._kind_cache == {}


def test_unreachable_is_not_cached():
    with patch("search.requests.get", side_effect=requests.exceptions.ConnectionError()):
        assert detect_indexer_kind("http://h:9696", "k") == "jackett"
    assert search._kind_cache == {}


# --- search ----------------------------------------------------------------

def test_prowlarr_results_parse_and_skip_usenet_and_linkless():
    with patch("search.requests.get", return_value=_resp(200, RELEASES)) as get:
        out = search_prowlarr("http://h:9696/", "sintel", "k")
    assert get.call_args.kwargs["headers"] == {"X-Api-Key": "k"}
    assert get.call_args.args[0] == "http://h:9696/api/v1/search"
    assert [r["filename"] for r in out] == ["Sintel.2010.1080p", "Sintel & Friends"]
    first, second = out
    assert first["magnet"] == "magnet:?xt=urn:btih:abc" and first["torrent_url"] is None
    assert first["seeders"] == 50 and first["source"] == "MyTracker"
    assert first["published"] == "2026-12-01T10:20:30"
    assert first["engine_url"] == "https://tracker.example/t/1"
    # No magnet: fall back to Prowlarr's proxy download link (a .torrent or
    # a redirect to a magnet, which add-from-URL already handles).
    assert second["magnet"] is None
    assert second["torrent_url"].startswith("http://prowlarr:9696/2/download")


def test_one_malformed_prowlarr_release_does_not_sink_the_search():
    bad = {"protocol": "torrent", "title": "x", "magnetUrl": "magnet:?x",
           "seeders": "lots"}
    with patch("search.requests.get", return_value=_resp(200, [bad, RELEASES[0]])):
        out = search_prowlarr("http://h:9696", "q", "k")
    assert [r["filename"] for r in out] == ["Sintel.2010.1080p"]


def test_prowlarr_http_error_raises_with_status():
    with patch("search.requests.get", return_value=_resp(401)):
        with pytest.raises(JackettHTTPError) as e:
            search_prowlarr("http://h:9696", "q", "k")
    assert e.value.status == 401


def test_search_indexer_routes_by_kind(monkeypatch):
    monkeypatch.setattr(search, "search_prowlarr", lambda *a: ["p"])
    monkeypatch.setattr(search, "search_jackett", lambda *a: ["j"])
    search._kind_cache[("http://a", "k")] = "prowlarr"
    search._kind_cache[("http://b", "k")] = "jackett"
    assert search_indexer("http://a", "q", "k") == ["p"]
    assert search_indexer("http://b", "q", "k") == ["j"]


# --- health ----------------------------------------------------------------

def test_prowlarr_health_ok_with_a_torrent_indexer():
    idx = [{"name": "MyTracker", "enable": True, "protocol": "torrent"}]
    with patch("health.requests.get", return_value=_resp(200, idx)):
        assert check_prowlarr("http://h:9696", "k") == {
            "configured": True, "reachable": True, "error": None}


def test_prowlarr_with_no_torrent_indexers_says_so():
    idx = [{"name": "Usenet", "enable": True, "protocol": "usenet"}]
    with patch("health.requests.get", return_value=_resp(200, idx)):
        r = check_prowlarr("http://h:9696", "k")
    assert r["reachable"] is False and "no torrent indexers" in r["error"]


def test_prowlarr_health_wrong_key():
    with patch("health.requests.get", return_value=_resp(401)):
        assert check_prowlarr("http://h:9696", "k")["error"] == "invalid API key"


def test_check_indexer_names_the_kind(monkeypatch):
    search._kind_cache[("http://h:9696", "k")] = "prowlarr"
    idx = [{"enable": True, "protocol": "torrent"}]
    with patch("health.requests.get", return_value=_resp(200, idx)):
        r = check_indexer("http://h:9696", "k")
    assert r["kind"] == "prowlarr" and r["reachable"] is True


def test_check_indexer_wrong_prowlarr_key():
    with patch("search.requests.get", return_value=_resp(401)):
        r = check_indexer("http://h:9696", "bad")
    assert r == {"configured": True, "reachable": False,
                 "error": "invalid API key", "kind": "prowlarr"}


def test_check_indexer_not_configured():
    assert check_indexer("", "")["configured"] is False
