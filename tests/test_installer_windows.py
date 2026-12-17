"""The Windows first-run installer in hydra_app.py.

Found on a fresh Windows 11 install: the first run popped up two Windows
Terminal windows and made no shortcuts. Console programs started from a
windowed exe get a visible console unless CREATE_NO_WINDOW is set, and the
first PowerShell a new user runs is slow enough to hit the old 10 second limit.

hydra_app.py can't be imported off Windows, so these tests read its source and
run the installer's own functions out of it with a stand-in for PowerShell.
"""
import ast
import os
import re

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _source():
    with open(os.path.join(HERE, "hydra_app.py"), encoding="utf-8") as f:
        return f.read()


def _functions(*names, **namespace):
    tree = ast.parse(_source())
    wanted = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert {n.name for n in wanted} == set(names)
    ns = {"os": os, **namespace}
    exec(compile(ast.Module(body=wanted, type_ignores=[]), "hydra_app.py", "exec"), ns)
    return ns


def test_every_console_program_the_app_starts_runs_without_a_window():
    src = _source()
    def body_of(name):
        b = src[src.index(f"def {name}("):]
        return b[:b.index("\ndef ", 1)]

    calls = re.findall(r"subprocess\.(?:run|Popen|call|check_call|check_output)\(", src)
    # Console programs only through _run_hidden, or hidden the same way when
    # they have to outlive Hydra (_uninstall). The one other start is Hydra
    # itself (a windowed exe, so no console) in _relaunch_installed.
    assert len(calls) == 3
    assert "subprocess.Popen(" in body_of("_uninstall") and "CREATE_NO_WINDOW" in body_of("_uninstall")
    assert "subprocess.run(" in body_of("_run_hidden") and "CREATE_NO_WINDOW" in body_of("_run_hidden")
    assert "subprocess.Popen(" in body_of("_relaunch_installed")


def test_shortcuts_are_made_by_one_powershell_with_room_to_start(tmp_path, monkeypatch):
    runs = []

    def fake_run_hidden(cmd, timeout):
        script = cmd[cmd.index("-File") + 1]
        with open(script, "rb") as f:
            runs.append((cmd, timeout, f.read()))

    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    ns = _functions("_ps_quote", "_create_shortcuts", _run_hidden=fake_run_hidden)

    links = [r"C:\Users\José\Desktop\Hydra Torrent.lnk",
             r"C:\Users\José\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Hydra Torrent.lnk"]
    ns["_create_shortcuts"](links, r"C:\Users\José\AppData\Local\HydraTorrent\HydraTorrent.exe",
                            r"C:\Users\José\AppData\Local\HydraTorrent", r"C:\x\image8.ico")

    assert len(runs) == 1
    cmd, timeout, raw = runs[0]
    assert timeout >= 60
    # A BOM, so Windows PowerShell 5.1 reads it as UTF-8 and José survives.
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    for lnk in links:
        assert f"CreateShortcut('{lnk}')" in text
    assert text.count("$s.Save()") == 2
    # The script is cleaned up afterwards.
    assert not list(tmp_path.glob("hydra_shortcut.ps1"))


def test_paths_are_quoted_so_powershell_expands_nothing():
    ns = _functions("_ps_quote")
    q = ns["_ps_quote"]
    assert q(r"C:\Users\Jo$e\x") == r"'C:\Users\Jo$e\x'"
    assert q("C:\\Users\\O'Brien") == "'C:\\Users\\O''Brien'"
    assert q("a`b") == "'a`b'"


def test_no_shortcuts_asked_for_runs_nothing():
    runs = []
    ns = _functions("_ps_quote", "_create_shortcuts", _run_hidden=lambda *a, **k: runs.append(a))
    ns["_create_shortcuts"]([], "t", "w", "i")
    assert runs == []


class _Kernel32:
    def __init__(self, log):
        self.log = log

    def CloseHandle(self, h):
        self.log.append(("close", h))

    def CreateMutexW(self, *a):
        self.log.append(("create",) + a)
        return "new-mutex"


class _Ctypes:
    def __init__(self, log):
        self.windll = type("W", (), {"kernel32": _Kernel32(log)})()


def _relaunch(tmp_path, monkeypatch, popen):
    import subprocess
    log = []
    (tmp_path / "HydraTorrent.exe").write_bytes(b"MZ")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: popen(log, *a, **k))
    ns = _functions("_relaunch_installed", ctypes=_Ctypes(log), _INSTALL_DIR=str(tmp_path),
                    _mutex_handle="old-mutex", _MUTEX_NAME="HydraTorrentSingleInstance")
    return ns, ns["_relaunch_installed"](), log


def test_the_first_run_hands_over_to_the_installed_copy(tmp_path, monkeypatch):
    def popen(log, cmd, **kw):
        log.append(("start", cmd, kw["cwd"], kw["env"].get("PYINSTALLER_RESET_ENVIRONMENT")))
    ns, ok, log = _relaunch(tmp_path, monkeypatch, popen)
    assert ok
    # The mutex goes first, or the new copy would hand straight back to us.
    assert log[0] == ("close", "old-mutex")
    assert log[1] == ("start", [str(tmp_path / "HydraTorrent.exe")], str(tmp_path), "1")
    # And main() exits once the installed copy is on its way.
    src = _source()
    assert "if _relaunch_installed():\n            sys.exit(0)" in src


def test_if_the_installed_copy_will_not_start_this_one_carries_on(tmp_path, monkeypatch):
    def popen(log, cmd, **kw):
        raise OSError("blocked")
    ns, ok, log = _relaunch(tmp_path, monkeypatch, popen)
    assert not ok
    # It takes the single-instance mutex back, since it is still the one running.
    assert ("create", None, False, "HydraTorrentSingleInstance") in log
    assert ns["_mutex_handle"] == "new-mutex"


def test_nothing_installed_means_no_relaunch(tmp_path, monkeypatch):
    ns = _functions("_relaunch_installed", ctypes=_Ctypes([]), _INSTALL_DIR=str(tmp_path / "none"),
                    _mutex_handle="m", _MUTEX_NAME="x")
    assert ns["_relaunch_installed"]() is False


def _other_build(tmp_path, running, installed, frozen=True, same_path=False):
    inst = tmp_path / "HydraTorrent"
    inst.mkdir()
    if installed is not None:
        (inst / "HydraTorrent.exe").write_bytes(installed)
    exe = inst / "HydraTorrent.exe" if same_path else tmp_path / "HydraTorrent (1).exe"
    if not same_path:
        exe.write_bytes(running)
    fake_sys = type("S", (), {"frozen": frozen, "executable": str(exe)})()
    return _functions("_is_other_build", sys=fake_sys, _INSTALL_DIR=str(inst))["_is_other_build"]()


def test_a_new_version_opened_over_a_running_one_is_noticed(tmp_path):
    assert _other_build(tmp_path, b"new build", b"old build") is True


def test_the_same_build_opened_again_just_shows_the_window(tmp_path):
    assert _other_build(tmp_path, b"build", b"build") is False


def test_the_installed_copy_itself_is_never_another_build(tmp_path):
    assert _other_build(tmp_path, None, b"build", same_path=True) is False


def test_no_installed_copy_or_not_an_exe_is_not_another_build(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert _other_build(tmp_path / "a", b"build", None) is False
    assert _other_build(tmp_path / "b", b"new", b"old", frozen=False) is False


def test_another_build_says_so_before_handing_over_to_the_running_one():
    src = _source()
    check = src.index("if _is_other_build():\n        _say_exit_first()\n        sys.exit(0)")
    assert src.index("ERROR_ALREADY_EXISTS") < check < src.index("/window/show")


def _silent(frozen, install):
    fake_sys = type("S", (), {"frozen": frozen})()
    return _functions("_silent_install", sys=fake_sys, _self_install=install, _EXIT_FAILED=1)["_silent_install"]()


def test_a_silent_install_reports_how_it_went():
    done = []
    assert _silent(True, lambda: done.append(1)) == 0 and done == [1]

    def fails():
        raise OSError("disk full")
    assert _silent(True, fails) == 1
    assert _silent(False, lambda: done.append(2)) == 1 and done == [1]   # no exe to install


def test_a_silent_install_shows_nothing_and_starts_nothing():
    src = _source()
    # While Hydra runs: an exit code, before the message box or the window.
    running = src.index("if _SILENT:\n        # The installed exe is in use")
    assert src.index("ERROR_ALREADY_EXISTS") < running < src.index("if _is_other_build():\n        _say_exit_first()")
    # Otherwise it ends before anything is started.
    main = src[src.index("def main():"):]
    assert main.index("sys.exit(_silent_install())") < main.index("_relaunch_installed()")
