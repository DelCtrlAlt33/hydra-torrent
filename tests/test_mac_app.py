"""The parts of the Mac app that can be checked without a Mac. The app itself is
tested on one by tests/mac/app_test.py, which clicks and looks."""
import ast
import os
import re
import subprocess
import time
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(name):
    with open(os.path.join(ROOT, name), encoding='utf-8') as f:
        return f.read()


@pytest.fixture(scope='module')
def mac():
    """hydra_mac.py's plain functions: importing the file needs AppKit."""
    wanted = {'vpn_line', 'newly_finished', 'finished_text', 'daemon_address'}
    tree = ast.parse(_read('hydra_mac.py'))
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    space = {'time': time}
    exec(compile(tree, 'hydra_mac.py', 'exec'), space)
    assert wanted <= set(space)
    return SimpleNamespace(**{n: space[n] for n in wanted})


def _t(name, status, **more):
    return SimpleNamespace(name=name, status=status, **{'moved_to_plex': False, 'plex_path': None, 'completed_at': None, **more})


def test_menu_icon_is_red_only_when_the_kill_switch_holds_traffic_back(mac):
    assert mac.vpn_line(True, '10.2.0.2', True) == ('VPN: protected (10.2.0.2)', False)
    assert mac.vpn_line(False, None, True)[1] is True
    assert mac.vpn_line(False, None, False) == ('VPN: not connected', False)


def test_only_new_finishes_are_announced(mac):
    fresh, seen = mac.newly_finished([_t('old', 'Seeding'), _t('new', 'Downloading')], None)
    assert fresh == []                                     # done before Hydra started
    fresh, seen = mac.newly_finished([_t('old', 'Seeding'), _t('new', 'Seeding')], seen)
    assert [t.name for t in fresh] == ['new']
    fresh, seen = mac.newly_finished([_t('old', 'Seeding'), _t('new', 'Finished')], seen)
    assert fresh == []
    _, seen = mac.newly_finished([], seen)                 # removed, then added again
    fresh, _ = mac.newly_finished([_t('new', 'Seeding')], seen)
    assert [t.name for t in fresh] == ['new']


def test_a_recheck_does_not_announce_again(mac):
    _, seen = mac.newly_finished([_t('a', 'Seeding')], None)
    _, seen = mac.newly_finished([_t('a', 'Checking')], seen)
    fresh, _ = mac.newly_finished([_t('a', 'Seeding')], seen)
    assert fresh == []


def test_finished_text_only_claims_plex_when_it_moved_there(mac):
    assert mac.finished_text(_t('a', 'Seeding', plex_path='/Users/x/Downloads/a')) == 'Download finished'
    assert mac.finished_text(_t('a', 'Seeding', plex_path='/Volumes/m/TV/a', moved_to_plex=True)) == 'Moved to Plex TV'


def test_listening_everywhere_is_not_an_address_to_open(mac):
    assert mac.daemon_address({'daemon_host': '0.0.0.0'}) == ('0.0.0.0', '127.0.0.1', 8765, False)


def test_top_bar_height_matches_the_page():
    height = int(re.search(r'^TITLEBAR_HEIGHT = (\d+)', _read('hydra_mac.py'), re.M).group(1))
    assert re.search(r'\.titlebar \{[^}]*?height: (\d+)px', _read('static/index.html')).group(1) == str(height)


def test_the_page_finds_every_function_it_calls_on_a_mac():
    """The page checks for some of these first. Those may be missing."""
    page = _read('static/index.html')
    api = next(n for n in ast.parse(_read('hydra_mac.py')).body
               if isinstance(n, ast.ClassDef) and n.name == 'MacAPI')
    have = {f.name for f in api.body if isinstance(f, ast.FunctionDef)}
    called = set(re.findall(r'pywebview\.api\.(\w+)\(', page))
    guarded = {'minimize', 'maximize', 'close', 'is_maximized'}     # buttons the Mac page hides
    assert called - guarded <= have, called - guarded - have


def test_both_apps_are_the_same_pywebview():
    pin = re.compile(r'^pywebview==\S+', re.M)
    assert pin.search(_read('requirements-mac.txt')).group() == pin.search(_read('requirements-build.txt')).group()


def test_git_has_everything_the_mac_build_needs():
    """.gitignore hides *.spec and *.png, so these went missing twice."""
    if not os.path.isdir(os.path.join(ROOT, '.git')):
        pytest.skip('not a git checkout')
    have = subprocess.run(['git', 'ls-files', 'mac'], cwd=ROOT, capture_output=True, text=True).stdout.split()
    assert {'mac/Hydra.spec', 'mac/Hydra.icns', 'mac/menubar.png', 'mac/menubar@2x.png', 'mac/dmg.png', 'mac/dmg@2x.png'} <= set(have)


def test_a_library_brought_over_is_not_announced(mac):
    old, now = _t('old', 'Seeding', completed_at=1700000100.0), _t('now', 'Seeding', completed_at=time.time())
    fresh, seen = mac.newly_finished([old, now, _t('when', 'Seeding', completed_at=0.0)], set())
    assert [t.name for t in fresh] == ['now'] and seen == {'old', 'now', 'when'}
