"""Jackett or Prowlarr on this computer, found and set up in one click.

Copying Jackett's API key into Hydra was the fiddliest step left when Hydra
was set up on a Mac (2026-12-18). indexer_finder reads their own settings
files and checks the server really answers with that key before offering it.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

import indexer_finder as f

KEY = "abc123key"


class _Fake(BaseHTTPRequestHandler):
    """Answers like Jackett's Torznab caps and Prowlarr's status, for KEY only."""
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path.endswith("/api/v2.0/indexers/all/results/torznab/api") and q.get("apikey") == [KEY]:
            body, kind = b'<?xml version="1.0"?><caps><server title="Jackett"/></caps>', "application/xml"
        elif u.path.endswith("/api/v1/system/status") and self.headers.get("X-Api-Key") == KEY:
            body, kind = json.dumps({"appName": "Prowlarr"}).encode(), "application/json"
        else:
            self.send_response(401); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def _jackett_file(tmp_path, port, key=KEY, base=None, name="ServerConfig.json"):
    p = tmp_path / name
    p.write_text(json.dumps({"Port": port, "APIKey": key, "BasePathOverride": base, "AllowExternal": False}),
                 encoding="utf-8")
    return str(p)


def _prowlarr_file(tmp_path, port, key=KEY, base=""):
    p = tmp_path / "config.xml"
    p.write_text(f"<Config><Port>{port}</Port><ApiKey>{key}</ApiKey><UrlBase>{base}</UrlBase></Config>",
                 encoding="utf-8")
    return str(p)


def _free_port():
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    return port


def test_reads_jackett_settings_with_a_base_path(tmp_path):
    url, key = f.read_jackett(_jackett_file(tmp_path, 9118, base="/jackett/"))
    assert (url, key) == ("http://127.0.0.1:9118/jackett", KEY)


def test_reads_prowlarr_settings(tmp_path):
    url, key = f.read_prowlarr(_prowlarr_file(tmp_path, 9697, base="prowlarr"))
    assert (url, key) == ("http://127.0.0.1:9697/prowlarr", KEY)


def test_a_running_jackett_is_found_and_the_key_stays_out_of_the_answer(tmp_path, server, monkeypatch):
    monkeypatch.setattr(f, "_candidates", lambda: [("jackett", _jackett_file(tmp_path, server))])
    hits = f.found()
    assert hits == [{"kind": "jackett", "url": f"http://127.0.0.1:{server}", "running": True}]
    assert KEY not in json.dumps(hits)
    assert f.use("jackett") == (f"http://127.0.0.1:{server}", KEY)


def test_a_running_prowlarr_is_found(tmp_path, server, monkeypatch):
    monkeypatch.setattr(f, "_candidates", lambda: [("prowlarr", _prowlarr_file(tmp_path, server))])
    assert f.found() == [{"kind": "prowlarr", "url": f"http://127.0.0.1:{server}", "running": True}]


def test_a_key_the_server_refuses_is_not_offered(tmp_path, server, monkeypatch):
    monkeypatch.setattr(f, "_candidates", lambda: [("jackett", _jackett_file(tmp_path, server, key="stale"))])
    assert f.found()[0]["running"] is False
    assert f.use("jackett") is None


def test_installed_but_not_running(tmp_path, monkeypatch):
    monkeypatch.setattr(f, "_candidates", lambda: [("jackett", _jackett_file(tmp_path, _free_port()))])
    assert f.found()[0]["running"] is False
    assert f.use("jackett") is None


def test_missing_or_broken_files_are_skipped(tmp_path, monkeypatch):
    broken = tmp_path / "ServerConfig.json"
    broken.write_text("{not json", encoding="utf-8")
    empty_key = _jackett_file(tmp_path, 9117, key="", name="other.json")
    monkeypatch.setattr(f, "_candidates", lambda: [("jackett", str(tmp_path / "missing.json")),
                                                   ("jackett", str(broken)),
                                                   ("jackett", empty_key)])
    assert f.found() == []


def test_every_system_has_places_to_look():
    kinds = {k for k, _ in f._candidates()}
    assert kinds == {"jackett", "prowlarr"}
