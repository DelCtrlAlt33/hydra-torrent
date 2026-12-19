"""The container can set Hydra's ports (HYDRA_PEER_PORT, HYDRA_WEB_PORT).

Asked for by the TrueNAS app review (truenas/apps PR 6948): TrueNAS publishes
the ports itself, so the port set there has to be the one Hydra listens on.
With the listening port also editable in Hydra's settings, the two could
disagree, "a recipe for bug reports". When the container sets it, it wins,
the settings field is locked, and a value sent from the page is not saved.
"""
import pytest

import config
import hydra_daemon as hd
from daemon_models import ConfigUpdate


@pytest.fixture
def fake_config(monkeypatch):
    cfg = {}
    monkeypatch.setattr(hd, "load_config", lambda: dict(cfg))
    saved = {}
    monkeypatch.setattr(hd, "save_config_values", lambda values=None, remove=(): saved.update(values or {}) or dict(cfg), raising=False)
    cfg["_saved"] = saved
    return cfg


@pytest.mark.parametrize("raw,expected", [
    (None, None), ("", None), ("  ", None),
    ("51413", 51413), (" 6881 ", 6881), ("80", 80), ("65535", 65535),
])
def test_port_from_env(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("HYDRA_PEER_PORT", raising=False)
    else:
        monkeypatch.setenv("HYDRA_PEER_PORT", raw)
    assert config.port_from_env("HYDRA_PEER_PORT") == expected


@pytest.mark.parametrize("raw", ["0", "70000", "-1", "six"])
def test_a_bad_port_stops_hydra_with_the_reason(monkeypatch, raw):
    monkeypatch.setenv("HYDRA_WEB_PORT", raw)
    with pytest.raises(SystemExit, match="HYDRA_WEB_PORT"):
        config.port_from_env("HYDRA_WEB_PORT")


def test_the_container_port_wins_over_the_saved_one(monkeypatch, fake_config):
    fake_config["peer_port"] = 51413
    monkeypatch.setenv("HYDRA_PEER_PORT", "30111")
    assert hd._peer_port() == 30111
    monkeypatch.delenv("HYDRA_PEER_PORT")
    assert hd._peer_port() == 51413


def test_settings_show_the_container_port_as_fixed(monkeypatch, fake_config):
    fake_config["peer_port"] = 51413
    monkeypatch.setenv("HYDRA_PEER_PORT", "30111")
    cfg = hd.get_config()
    assert cfg.peer_port == 30111
    assert cfg.peer_port_fixed is True
    monkeypatch.delenv("HYDRA_PEER_PORT")
    cfg = hd.get_config()
    assert cfg.peer_port == 51413
    assert cfg.peer_port_fixed is False


def test_a_port_from_the_page_is_not_saved_when_the_container_sets_it(monkeypatch, fake_config):
    monkeypatch.setenv("HYDRA_PEER_PORT", "30111")
    applied = []
    monkeypatch.setattr(hd.engine, "apply_peer_port", lambda: applied.append(True), raising=False)
    result = hd.update_config(ConfigUpdate(peer_port=40000))
    assert "peer_port" not in fake_config["_saved"]
    assert "peer_port" not in result.get("saved", [])
    assert not applied
