"""HYDRA_VPN_REQUIRED=1 (built-in WireGuard container) forces the kill switch."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402


def _use(tmp_path, monkeypatch, data):
    path = tmp_path / 'hydra_config.json'
    path.write_text(json.dumps(data), encoding='utf-8')
    monkeypatch.setattr(config, 'CONFIG_FILE', str(path))
    config._cfg_cache['key'] = None
    return path


def test_env_forces_kill_switch_on(tmp_path, monkeypatch):
    _use(tmp_path, monkeypatch, {'vpn_required': False})
    monkeypatch.setenv('HYDRA_VPN_REQUIRED', '1')
    assert config.load_config()['vpn_required'] is True


def test_without_env_the_saved_setting_counts(tmp_path, monkeypatch):
    _use(tmp_path, monkeypatch, {'vpn_required': False})
    monkeypatch.delenv('HYDRA_VPN_REQUIRED', raising=False)
    assert config.load_config()['vpn_required'] is False


def test_forced_value_is_not_written_back(tmp_path, monkeypatch):
    path = _use(tmp_path, monkeypatch, {'vpn_required': False, 'seed_ratio': 1})
    monkeypatch.setenv('HYDRA_VPN_REQUIRED', '1')
    config.save_config('seed_ratio', 2)
    saved = json.loads(path.read_text(encoding='utf-8'))
    assert saved == {'vpn_required': False, 'seed_ratio': 2}


def test_no_config_file_still_forced(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'CONFIG_FILE', str(tmp_path / 'missing.json'))
    config._cfg_cache['key'] = None
    monkeypatch.setenv('HYDRA_VPN_REQUIRED', '1')
    assert config.load_config() == {'vpn_required': True}


def test_status_model_reports_kill_switch():
    from daemon_models import VPNStatus
    assert VPNStatus(connected=False).kill_switch is False
    assert VPNStatus(connected=False, kill_switch=True).model_dump()['kill_switch'] is True
