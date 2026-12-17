# Updating

[Back to the README](../README.md)

**Windows:** the app checks for a newer release on launch and shows an update badge (top-right in the browser/web UI, top-left of the title bar in the desktop app) when a newer version is out. Click it, download the new `HydraTorrent.exe`, and run it - but fully quit the running instance first (right-click the tray icon and choose Exit, not just the window's close button, which only hides it to the tray). If the old version is still running, nothing is updated: from 1.5.1 on the new exe says so, and anything older just shows the old window again.

To install or update from a script, run `HydraTorrent.exe /S`. It shows nothing and doesn't start Hydra. The exit code is 0 when it worked, 1 when it failed, and 2 when Hydra is running and has to be closed first.

**Docker:**
```bash
docker compose pull
docker compose up -d
```
`./data` stays mounted as a volume, so config/certs/transfers survive the update untouched. (Built from source with `build: .` instead? Then it is `git pull` followed by `docker compose up -d --build`.)

**Linux:**
```bash
cd hydra-torrent
git pull
sudo bash install.sh
```
Re-running `install.sh` **is** the update step. It copies the new code into `/opt/hydra` (the folder the service actually runs from), refreshes the dependencies, and restarts the service. Your settings, transfers and downloads are kept.

A plain `git pull` plus `systemctl restart` does **not** update an `install.sh` install: the service runs from `/opt/hydra`, not from the folder you cloned into, so it would keep running the old code. To check which version is running, look at the version shown in the app, or run `grep VERSION /opt/hydra/config.py`.

**Manual:**
```bash
cd hydra-torrent
git pull
pip install -r requirements.txt
python hydra_daemon.py
```
