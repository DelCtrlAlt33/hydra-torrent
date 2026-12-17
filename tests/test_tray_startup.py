"""The startup registry command the tray writes.

A packaged build used to register `"<running exe>" "<_MEIxxxx>\\hydra_tray.py"`:
the running exe could be a copy in Downloads, and the script path is inside
PyInstaller's temp folder, which no longer exists after exit.
"""
import pytest

pytest.importorskip("winreg")   # hydra_tray is Windows-only

import hydra_tray


class _FakeWinreg:
    HKEY_CURRENT_USER = "HKCU"
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self):
        self.written = {}

    # Not OpenKey, which fails for a new Windows user who has no Run key yet.
    def CreateKeyEx(self, *a, **k):
        class _Ctx:
            def __enter__(s):
                return s

            def __exit__(s, *x):
                return False
        return _Ctx()

    def SetValueEx(self, key, name, _r, _t, value):
        self.written[name] = value


@pytest.fixture
def fake_reg(monkeypatch):
    reg = _FakeWinreg()
    monkeypatch.setattr(hydra_tray, "winreg", reg)
    return reg


def test_packaged_build_registers_the_installed_exe_with_no_script_argument(fake_reg, monkeypatch, tmp_path):
    installed = tmp_path / "HydraTorrent.exe"
    installed.write_bytes(b"x")
    downloads_copy = tmp_path / "Downloads" / "HydraTorrent-latest.exe"
    monkeypatch.setattr(hydra_tray, "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(hydra_tray.sys, "frozen", True, raising=False)
    monkeypatch.setattr(hydra_tray.sys, "executable", str(downloads_copy))

    hydra_tray._enable_startup()

    assert fake_reg.written["HydraTorrent"] == f'"{installed}"'


def test_packaged_build_without_installed_copy_uses_running_exe(fake_reg, monkeypatch, tmp_path):
    running = tmp_path / "hydra_tray.exe"       # e.g. the standalone remote tray client
    monkeypatch.setattr(hydra_tray, "_INSTALL_DIR", str(tmp_path / "nothing_here"))
    monkeypatch.setattr(hydra_tray.sys, "frozen", True, raising=False)
    monkeypatch.setattr(hydra_tray.sys, "executable", str(running))

    hydra_tray._enable_startup()

    assert fake_reg.written["HydraTorrent"] == f'"{running}"'


# Up to 1.5.2 the first run switched starting with Windows on without asking.

@pytest.fixture
def choice(monkeypatch, tmp_path):
    state = {"on": False}
    monkeypatch.setattr(hydra_tray, "_CONFIG_FILE", str(tmp_path / "hydra_config.json"))
    monkeypatch.setattr(hydra_tray, "_startup_enabled", lambda: state["on"])
    monkeypatch.setattr(hydra_tray, "_enable_startup", lambda: state.update(on=True))
    monkeypatch.setattr(hydra_tray, "_disable_startup", lambda: state.update(on=False))
    return state


def test_a_new_install_is_asked_and_nothing_is_switched_on(choice):
    assert hydra_tray.startup_choice() == {"on": False, "ask": True}
    assert choice["on"] is False


@pytest.mark.parametrize("answer", [True, False])
def test_the_answer_sticks_and_it_is_only_asked_once(choice, answer):
    assert hydra_tray.set_startup(answer) == {"on": answer, "ask": False}
    assert hydra_tray.startup_choice() == {"on": answer, "ask": False}


def test_someone_updating_keeps_what_they_had_and_is_not_asked(choice):
    choice["on"] = True                                   # 1.5.2 switched it on
    assert hydra_tray.startup_choice() == {"on": True, "ask": False}
    hydra_tray._save_config_values({"tray_startup_initialized": True})
    choice["on"] = False                                  # and they switched it off
    assert hydra_tray.startup_choice() == {"on": False, "ask": False}


def test_starting_the_tray_never_switches_it_on(choice, monkeypatch):
    monkeypatch.setattr(hydra_tray, "_verify_daemon_identity", lambda *a: True)
    monkeypatch.setattr(hydra_tray.HydraTray, "_refresh_status", lambda self: None)
    monkeypatch.setattr(hydra_tray.HydraTray, "_poll_loop", lambda self: None)

    class _Icon:
        def __init__(self, **kw):
            pass

        def run(self):
            pass
    monkeypatch.setattr(hydra_tray.pystray, "Icon", _Icon)
    hydra_tray.HydraTray(desktop_mode=True).run()
    assert choice["on"] is False
