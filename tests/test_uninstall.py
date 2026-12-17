"""Uninstalling Hydra from Windows. The rule it must never break: downloads
stay, wherever they are, including inside Hydra's own folder."""
import os
import subprocess
import sys

import pytest

import uninstall
from config import VERSION

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _everything(folder):
    return sorted(os.path.relpath(os.path.join(d, f), folder).replace("\\", "/")
                  for d, _, files in os.walk(folder) for f in files)


DOWNLOADS = [
    "downloads/A Film/film.mkv",
    "downloads_incomplete/half.iso",
    "Loose Film.mkv",                      # the folder itself chosen as the download folder
    "certs/not ours.txt",
    "shared_files/holiday.jpg",
    "transfers.json.txt",
    ".transfers.json.notes",
]


@pytest.fixture
def installed(tmp_path):
    folder = tmp_path / "HydraTorrent"
    for name in [*DOWNLOADS, *uninstall.APP_FILES, *uninstall.SETTINGS_FILES, ".transfers.json.ab12.tmp"]:
        p = folder / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    return folder


def test_with_settings_everything_of_ours_goes_and_nothing_else(installed):
    assert uninstall.remove_files(str(installed), settings=True) == []
    assert _everything(installed) == sorted(DOWNLOADS)


def test_keeping_the_settings_keeps_them(installed):
    uninstall.remove_files(str(installed), settings=False)
    left = _everything(installed)
    assert "hydra_config.json" in left and "transfers.json" in left and "certs/privkey.pem" in left
    assert "image8.ico" not in left
    assert set(DOWNLOADS) <= set(left)


def test_empty_folders_go_too(tmp_path):
    for name in uninstall.EMPTY_FOLDERS:
        (tmp_path / name).mkdir()
    uninstall.remove_files(str(tmp_path), settings=True)
    assert os.listdir(tmp_path) == []


def test_a_missing_folder_is_fine(tmp_path):
    assert uninstall.remove_files(str(tmp_path / "gone"), settings=True) == []


def test_every_file_hydra_writes_there_is_known():
    """A new state file has to be added to SETTINGS_FILES, or it is left behind."""
    import re
    found = set()
    for name in ("config.py", "hydra_daemon.py", "rss_poller.py", "country_stats.py"):
        with open(os.path.join(ROOT, name), encoding="utf-8") as f:
            found |= set(re.findall(r"os\.path\.join\(BASE_DIR, '([\w.]+\.(?:json|log))'\)", f.read()))
    assert found and found <= set(uninstall.SETTINGS_FILES)


def test_the_entry_windows_shows():
    exe = r"C:\Users\José\AppData\Local\HydraTorrent\HydraTorrent.exe"
    e = uninstall.registration(exe, "1.5.3")
    assert e["DisplayName"] == "Hydra Torrent" and e["DisplayVersion"] == "1.5.3"
    assert e["UninstallString"] == f'"{exe}" --uninstall'
    assert e["QuietUninstallString"] == f'"{exe}" --uninstall /S'
    assert uninstall.bundled_version(ROOT) == VERSION


def _ps_quote(s):
    return "'" + s.replace("'", "''") + "'"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell")
@pytest.mark.parametrize("download_inside", [True, False])
def test_the_last_step_deletes_the_exe_and_only_an_empty_folder(tmp_path, download_inside):
    folder = tmp_path / "José's $HOME"
    folder.mkdir()
    exe = folder / "HydraTorrent.exe"
    exe.write_bytes(b"MZ")
    if download_inside:
        (folder / "Film.mkv").write_text("x")
    script = uninstall.write_last_step(str(exe), _ps_quote)
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script],
                   cwd=str(tmp_path), timeout=90)
    assert not exe.exists() and not os.path.exists(script)
    assert folder.exists() is download_inside
    if download_inside:
        assert os.listdir(folder) == ["Film.mkv"]


class _Proc:
    def __init__(self, pid, exe, log):
        self.pid, self.info, self._log = pid, {"exe": exe}, log
        self.alive = True

    def kill(self):
        self._log.append(self.pid)
        self.alive = False


def _stop(monkeypatch, procs, ask, me=1, parents=()):
    import psutil
    monkeypatch.setattr(os, "getpid", lambda: me)
    parent_procs = [type("P", (), {"pid": p})() for p in parents]
    monkeypatch.setattr(psutil, "Process", lambda: type("M", (), {"parents": lambda self: parent_procs})())
    monkeypatch.setattr(psutil, "process_iter", lambda attrs: [p for p in procs if p.alive])
    return uninstall.stop_running("/x/HydraTorrent.exe", ask, wait=0.1)


def test_it_asks_first_and_only_ends_the_installed_hydra(monkeypatch):
    log = []
    procs = [_Proc(1, "/x/HydraTorrent.exe", log), _Proc(2, "/x/HydraTorrent.exe", log),     # us and our parent
             _Proc(3, "/x/HydraTorrent.exe", log), _Proc(4, "/other/qbittorrent.exe", log), _Proc(5, None, log)]
    assert _stop(monkeypatch, procs, lambda: log.append("asked"), me=1, parents=(2,)) is True
    assert log == ["asked", 3]


def test_if_hydra_quits_when_asked_nothing_is_killed(monkeypatch):
    log = []
    p = _Proc(3, "/x/HydraTorrent.exe", log)
    assert _stop(monkeypatch, [p], lambda: setattr(p, "alive", False)) is True
    assert log == []
