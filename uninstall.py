"""Removing Hydra from Windows: the entry under Settings > Apps, and what its
Uninstall button does (HydraTorrent.exe --uninstall).

The install folder can hold downloads: early versions kept them there, and
anyone can choose it. So nothing here deletes a folder and what is in it. Only
Hydra's own files go, by name, and a folder only once it is empty.
"""
import os
import re
import tempfile
import time

REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\HydraTorrent"
APP_FILES = ("image8.ico", "geoip-country.mmdb", "GeoLite2-Country.mmdb")
SETTINGS_FILES = (
    "hydra_config.json", "transfers.json", "resume_data.json", "country_stats.json", "rss_rules.json",
    "hydra.log", "hydra.log.1", "hydra.log.2", "hydra.log.3",
    os.path.join("certs", "fullchain.pem"), os.path.join("certs", "privkey.pem"), os.path.join("certs", "chain.pem"),
)
# What an interrupted save leaves behind (atomic_file.py), e.g. .transfers.json.ab12.tmp
_LEFTOVER = re.compile(r"^\.(hydra_config|transfers|resume_data|country_stats|rss_rules)\.json\..+\.tmp$")
EMPTY_FOLDERS = ("certs", "shared_files", "downloads", "downloads_incomplete", "downloads_complete")


def bundled_version(bundle_dir: str) -> str:
    """VERSION out of config.py. Importing config creates folders and a log."""
    with open(os.path.join(bundle_dir, "config.py"), encoding="utf-8") as f:
        return re.search(r'^VERSION = "([^"]+)"', f.read(), re.M).group(1)


def registration(exe: str, version: str) -> dict:
    """The entry Windows lists under Settings > Apps."""
    folder = os.path.dirname(exe)
    try:
        size_kb = os.path.getsize(exe) // 1024
    except OSError:
        size_kb = 0
    return {
        "DisplayName": "Hydra Torrent",
        "DisplayVersion": version,
        "Publisher": "Hydra Torrent",
        "DisplayIcon": exe,
        "InstallLocation": folder,
        "URLInfoAbout": "https://hydratorrent.org",
        "UninstallString": f'"{exe}" --uninstall',
        "QuietUninstallString": f'"{exe}" --uninstall /S',
        "EstimatedSize": size_kb,
        "NoModify": 1,
        "NoRepair": 1,
    }


def register(exe: str, version: str) -> None:
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, REG_KEY, 0, winreg.KEY_SET_VALUE) as key:
        for name, value in registration(exe, version).items():
            kind = winreg.REG_DWORD if isinstance(value, int) else winreg.REG_SZ
            winreg.SetValueEx(key, name, 0, kind, value)


def unregister() -> None:
    import winreg
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, REG_KEY)
    except FileNotFoundError:
        pass


def remove_files(install_dir: str, settings: bool) -> list:
    """Delete Hydra's own files, except the exe, which may be the one running.
    Returns the ones that could not be deleted."""
    names = list(APP_FILES)
    if settings:
        names += SETTINGS_FILES
        try:
            names += [n for n in os.listdir(install_dir) if _LEFTOVER.match(n)]
        except OSError:
            pass
    failed = []
    for name in names:
        path = os.path.join(install_dir, name)
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            failed.append(path)
    for name in EMPTY_FOLDERS:
        try:
            os.rmdir(os.path.join(install_dir, name))      # only ever an empty one
        except OSError:
            pass
    return failed


def stop_running(exe: str, ask_to_quit, wait: float = 20.0) -> bool:
    """Close the installed Hydra: ask it to first, so it saves, then end it.
    True once none is left. Never this process or the one that unpacked it."""
    import psutil
    mine = {os.getpid()} | {p.pid for p in psutil.Process().parents()}

    def running():
        found = []
        for p in psutil.process_iter(["exe"]):
            path = p.info["exe"]
            if path and p.pid not in mine and os.path.normcase(path) == os.path.normcase(exe):
                found.append(p)
        return found

    if not running():
        return True
    try:
        ask_to_quit()
    except Exception:
        pass
    deadline = time.monotonic() + wait
    while running() and time.monotonic() < deadline:
        time.sleep(0.5)
    for p in running():
        try:
            p.kill()
        except psutil.Error:
            pass
    time.sleep(0.5)
    return not running()


def last_step_script(exe: str, quote) -> str:
    """PowerShell that waits for this exe to end, then deletes it, its folder if
    nothing is left in it, and itself. An exe can't delete itself while it runs."""
    folder = os.path.dirname(exe)
    return "\n".join([
        "$ErrorActionPreference = 'SilentlyContinue'",
        f"$exe = {quote(exe)}",
        "for ($i = 0; $i -lt 120 -and (Test-Path -LiteralPath $exe); $i++) {",
        "    Remove-Item -LiteralPath $exe -Force",
        "    Start-Sleep -Milliseconds 500",
        "}",
        f"try {{ [IO.Directory]::Delete({quote(folder)}) }} catch {{ }}      # fails unless it is empty",
        "Remove-Item -LiteralPath $PSCommandPath -Force",
        "",
    ])


def write_last_step(exe: str, quote) -> str:
    fd, path = tempfile.mkstemp(prefix="hydra_uninstall_", suffix=".ps1")
    # With a BOM, or Windows PowerShell 5.1 mangles a name like José.
    with os.fdopen(fd, "w", encoding="utf-8-sig") as f:
        f.write(last_step_script(exe, quote))
    return path
