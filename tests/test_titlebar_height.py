"""The slim top bar is drawn by the page, but Windows is told where it is by
webview_api.py: the drag area, and the resize strips beside the buttons."""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(name):
    with open(os.path.join(ROOT, name), encoding='utf-8') as f:
        return f.read()


def test_the_page_and_windows_agree_on_the_top_bar():
    page, api = _read('static/index.html'), _read('webview_api.py')
    height = int(re.search(r'\.titlebar \{[^}]*?height: (\d+)px', page).group(1))
    button = re.search(r'\.titlebar-btn \{\s*width: (\d+)px;\s*height: (\d+)px', page)
    assert int(re.search(r'^TITLEBAR_HEIGHT = (\d+)', api, re.M).group(1)) == height
    assert int(re.search(r'var T = (\d+);', api).group(1)) == height
    assert int(button.group(2)) == height - 1                       # the line under the bar
    controls = int(re.search(r'^TITLEBAR_CONTROLS_WIDTH = (\d+)', api, re.M).group(1))
    assert controls == 3 * int(button.group(1))
    assert int(re.search(r'var C = (\d+);', api).group(1)) == controls + 8
