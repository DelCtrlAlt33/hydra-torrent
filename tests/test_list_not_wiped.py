"""Hydra stopping before it has read transfers.json must not write over it.

Found while testing the Mac app with its port taken. uvicorn gives up, the
engine's shutdown saves, and the engine's start, on its own thread, had not got
to reading the file: five torrents before, none after."""
import json
import os
import socket
import subprocess
import sys

import pytest

import hydra_daemon

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _entry(n):
    return {'name': f'torrent {n}', 'status': 'Paused', 'paused': True, 'intended_pause': True,
            'magnet': f'magnet:?xt=urn:btih:{n:040x}'}


@pytest.fixture
def saved(tmp_path):
    path = tmp_path / 'transfers.json'
    path.write_text(json.dumps({f'torrent {n}': _entry(n) for n in range(1, 6)}))
    return path


def _names(path):
    return sorted(json.loads(path.read_text()))


def test_saving_before_loading_leaves_the_file(saved):
    before = _names(saved)
    hydra_daemon.DaemonStore().save(str(saved))
    assert _names(saved) == before


def test_removing_the_last_one_after_loading_is_still_saved(saved):
    store = hydra_daemon.DaemonStore()
    store.load(str(saved))
    for name in list(store._data):
        store._data.pop(name)
    store.save(str(saved))
    assert _names(saved) == []


def test_a_new_install_saves(tmp_path):
    store, path = hydra_daemon.DaemonStore(), tmp_path / 'transfers.json'
    store.load(str(path))
    for n in (1, 2):
        store._data[f'torrent {n}'] = _entry(n)
        store.save(str(path))
    assert _names(path) == ['torrent 1', 'torrent 2']


@pytest.mark.parametrize('how', ['port taken', 'stopped while starting'])
def test_the_real_program_keeps_the_list(saved, tmp_path, how):
    with socket.socket() as other:
        other.bind(('127.0.0.1', 0))
        other.listen()
        (tmp_path / 'hydra_config.json').write_text(json.dumps({
            'daemon_host': '127.0.0.1', 'daemon_port': other.getsockname()[1], 'daemon_use_ssl': False,
            'download_dir_incomplete': str(tmp_path / 'downloads')}))
        run = ['hydra_daemon.py'] if how == 'port taken' else ['-c', 'import hydra_daemon as h; h.engine.shutdown()']
        subprocess.run([sys.executable, *run], cwd=ROOT, env=dict(os.environ, HYDRA_BASE=str(tmp_path)),
                       capture_output=True, timeout=90)
    assert len(_names(saved)) == 5
