#!/usr/bin/env python3
"""
Build Hydra Torrent installer for Windows
Creates a standalone .exe with PyInstaller and installer script
"""
import os
import shutil
import subprocess
import sys

print("=" * 70)
print("HYDRA TORRENT INSTALLER BUILDER")
print("=" * 70)

# Check if PyInstaller is installed
try:
    import PyInstaller
except ImportError:
    print("\nPyInstaller not found. Installing...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "pyinstaller"])
    print("PyInstaller installed!")

# Clean previous builds
print("\n[1/3] Cleaning previous builds...")
if os.path.exists("build"):
    shutil.rmtree("build")
if os.path.exists("dist"):
    shutil.rmtree("dist")
if os.path.exists("installer_package"):
    shutil.rmtree("installer_package")

# GeoIP database: not committed to git (see fetch_geoip.py for why), so
# any machine building this for the first time needs it fetched before
# PyInstaller can bundle it.
import fetch_geoip
fetch_geoip.fetch()

# The name and version Windows shows in the exe's Properties, Task Manager and
# the firewall question.
from config import VERSION
import exe_version_info
os.makedirs("build", exist_ok=True)
with open("build/version_info.txt", "w", encoding="utf-8") as f:
    f.write(exe_version_info.text(VERSION))

# Build the .exe
print("\n[2/3] Building Hydra Torrent executable...")
print("This may take a few minutes...\n")

# sys.executable -m PyInstaller, not a bare "pyinstaller": the bare command is
# whichever one is first on PATH, so running this with a clean venv's python
# (without activating the venv) silently built with the global Python instead.
# That happened for v1.4.34: a Python 3.11 exe with numpy inside, 18 MB larger.
pyinstaller_cmd = [
    sys.executable, "-m", "PyInstaller",
    "--name=HydraTorrent",
    "--windowed",  # No console window
    "--onefile",   # Single .exe
    "--icon=image8.ico",
    "--version-file=build/version_info.txt",
    # Data files
    "--add-data=image8.ico;.",
    "--add-data=geoip-country.mmdb;.",
    "--add-data=static;static",
    # Local modules (daemon + dependencies)
    "--add-data=hydra_daemon.py;.",
    "--add-data=hydra_tray.py;.",
    "--add-data=webview_api.py;.",
    "--add-data=window_placement.py;.",
    "--add-data=window_lookup.py;.",
    "--add-data=config.py;.",
    "--add-data=atomic_file.py;.",
    "--add-data=country_stats.py;.",
    "--add-data=certs.py;.",
    "--add-data=search.py;.",
    "--add-data=vpn_guard.py;.",
    "--add-data=media_organizer.py;.",
    "--add-data=rss_poller.py;.",
    "--add-data=daemon_models.py;.",
    "--add-data=health.py;.",
    "--add-data=updater.py;.",
    "--add-data=ssrf_guard.py;.",
    "--add-data=ui_auth.py;.",
    "--add-data=qbit_import.py;.",
    "--add-data=plex_signin.py;.",
    "--add-data=indexer_finder.py;.",
    # Hidden imports - pywebview + GUI
    "--hidden-import=webview",
    "--hidden-import=pystray",
    "--hidden-import=PIL",
    # Hidden imports - daemon
    "--hidden-import=uvicorn",
    "--hidden-import=uvicorn.logging",
    "--hidden-import=uvicorn.loops",
    "--hidden-import=uvicorn.loops.auto",
    "--hidden-import=uvicorn.protocols",
    "--hidden-import=uvicorn.protocols.http",
    "--hidden-import=uvicorn.protocols.http.auto",
    "--hidden-import=uvicorn.lifespan",
    "--hidden-import=uvicorn.lifespan.on",
    "--hidden-import=fastapi",
    "--hidden-import=starlette",
    "--hidden-import=pydantic",
    "--hidden-import=libtorrent",
    "--hidden-import=maxminddb",
    "--hidden-import=psutil",
    "--hidden-import=cryptography",
    # Entry point
    "hydra_app.py"
]

result = subprocess.run(pyinstaller_cmd)
if result.returncode != 0:
    print("\nERROR: PyInstaller build failed!")
    sys.exit(1)

print("\n[OK] Executable built successfully!")

# Package the output. Just the exe: --icon bakes the window/taskbar icon
# into the exe's own PE resources at build time, and --add-data embeds
# image8.ico + geoip-country.mmdb inside the onefile bundle itself
# (extracted internally at runtime, see hydra_daemon._resource_path()) -
# nothing reads either file from beside the exe, so shipping them as loose
# sibling files (and a zip to hold them) was dead weight. One .exe,
# nothing to extract first.
print("\n[3/3] Packaging...")
os.makedirs("installer_package", exist_ok=True)

shutil.copy("dist/HydraTorrent.exe", "installer_package/HydraTorrent.exe")

print("\n" + "=" * 70)
print("BUILD COMPLETE!")
print("=" * 70)
print(f"\nOutput: installer_package/")
print("\nContents:")
for f in os.listdir("installer_package"):
    size = os.path.getsize(os.path.join("installer_package", f))
    print(f"  {f} ({size:,} bytes)")
print("\nUsers just double-click HydraTorrent.exe - it self-installs on first run.")
print("(Creates desktop shortcut, Start Menu entry, config, and firewall rules)")
print("\n" + "=" * 70)
