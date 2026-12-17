"""The name and version Windows shows for HydraTorrent.exe."""
import os

import exe_version_info
from config import VERSION

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_it_carries_the_version_in_both_forms():
    text = exe_version_info.text("1.5.3")
    assert "filevers=(1, 5, 3, 0)" in text and "prodvers=(1, 5, 3, 0)" in text
    assert "StringStruct('ProductVersion', '1.5.3')" in text
    assert "StringStruct('ProductName', 'Hydra Torrent')" in text


def test_the_real_version_fits_and_the_build_uses_it():
    compile(exe_version_info.text(VERSION).strip(), "version_info", "eval")
    with open(os.path.join(ROOT, "build_installer.py"), encoding="utf-8") as f:
        assert '"--version-file=build/version_info.txt"' in f.read()
