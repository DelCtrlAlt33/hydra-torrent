# Hydra Torrent

[![release](https://img.shields.io/github/v/release/DelCtrlAlt33/hydra-torrent?label=release&color=brightgreen)](https://github.com/DelCtrlAlt33/hydra-torrent/releases)
[![platform](https://img.shields.io/static/v1?label=platform&message=Windows%20%7C%20Mac%20%7C%20Linux%20%7C%20Docker%20%7C%20Browser&color=lightgrey)](#install)
[![license: MIT](https://img.shields.io/static/v1?label=license&message=MIT&color=blue)](LICENSE)
[![last commit](https://img.shields.io/github/last-commit/DelCtrlAlt33/hydra-torrent?label=last%20commit)](https://github.com/DelCtrlAlt33/hydra-torrent/commits/main)

**One app instead of qBittorrent, Sonarr, Radarr and a VPN container.**

Hydra is a free, open-source torrent client with a live world map and a VPN kill switch built in. Paste a magnet link and go. No ads, no account.

Got Plex or Jellyfin? Hydra also picks up new episodes with RSS rules, files finished downloads into your library and tells the server to scan. Search runs through your own Jackett or Prowlarr. No media server? You don't need one.

**[hydratorrent.org](https://hydratorrent.org/)** · **[Discord](https://discord.gg/9rhFPTmRrJ)**

![Three Ubuntu downloads start in Hydra: lines fly in from peers around a neon world map, countries light up as they join, and the map changes through several themes](screenshots/Map.gif)

*Watch your torrents arrive from around the world. Real Ubuntu downloads, sped up about four times.*

![Search for a film in Hydra, it downloads through the VPN, and it shows up in Plex ready to play](screenshots/Demo.gif)

*Search, download, and it's in Plex: the [one-minute demo](https://hydratorrent.org/#demo) at normal speed. Sintel &copy; Blender Foundation, CC BY 3.0.*

> "I used it as a regular torrent client and, honestly, it worked great."
>
> Andrés López, [Uptodown review](https://hydra-torrent.en.uptodown.com/windows)

**Tested, with the method and raw logs in the repo:**

- **24 of 24** Internet Archive downloads finished in a 3 hour race. Transmission finished 21 and qBittorrent 1. ([results](benchmarks/archive-race/RESULTS.md))
- **30,000 torrents** all seeding again about 25 seconds after a restart. ([results](benchmarks/seeding-30k/RESULTS.md))
- **About a second** to get off the real network when the VPN was cut mid-download. ([how it was tested](https://hydratorrent.org/kill-switch.html))

## Install

Pick one. Everything works out of the box. Plex, search and VPN are all optional extras you can add later.

### Windows

**[Download HydraTorrent.exe](https://github.com/DelCtrlAlt33/hydra-torrent/releases/latest)** and double-click it. It installs itself (desktop shortcut, Start Menu entry, tray icon). No Python, no terminal.

Windows may show a SmartScreen warning because the exe is not code-signed. Click **More info**, then **Run anyway**. From 1.5.3 on, the exe is built by GitHub from the public code, and you can check that: `gh attestation verify HydraTorrent.exe --repo DelCtrlAlt33/hydra-torrent`.

### Mac

**[Download HydraTorrent-mac.dmg](https://github.com/DelCtrlAlt33/hydra-torrent/releases/latest/download/HydraTorrent-mac.dmg)**, open it and drag Hydra into Applications. It is signed and approved by Apple, so it opens like any other app, and it lives in your menu bar. Needs an Apple silicon Mac (M1 or newer) with macOS 14 or newer. More at [hydratorrent.org/mac.html](https://hydratorrent.org/mac.html).

The dmg is built by GitHub from the public code: `gh attestation verify HydraTorrent-mac.dmg --repo DelCtrlAlt33/hydra-torrent`.

### Docker

```bash
mkdir hydra-torrent && cd hydra-torrent
curl -O https://raw.githubusercontent.com/DelCtrlAlt33/hydra-torrent/main/docker-compose.yml
docker compose up -d
```

Or as a one-liner: `docker run -d --name hydra-torrent -p 8765:8765 -p 6001:6001 -p 6001:6001/udp -v "$PWD/data:/data" ghcr.io/delctrlalt33/hydra-torrent:latest`. Images are published for x86-64 and ARM64 (Raspberry Pi 4/5, ARM NAS boxes).

**Built-in VPN:** put your provider's WireGuard config in `./data/wireguard/` and add `--cap-add=NET_ADMIN` (or uncomment `cap_add` in the compose file). Hydra brings up the tunnel itself, routes everything through it, and won't start without it. Details in [docs/vpn.md](docs/vpn.md#docker-and-unraid-built-in-wireguard).

Settings and downloads live in `./data` (finished and in-progress downloads are in `./data/downloads`). By default the container runs as root, so those files are root-owned. To run it as your own user instead, set `PUID` and `PGID` in the compose file (your numbers are in the output of `id`). Hydra then owns `./data` as that user, and the built-in VPN still works. If you get a permission error running `docker`, use `sudo docker compose up -d` or add yourself to the `docker` group.

### Unraid

Open the **Apps** tab, search for **Hydra Torrent** and press Install. For the built-in VPN, put your provider's WireGuard config in `/mnt/user/appdata/hydra-torrent/wireguard/` and restart the container.

### Linux (Ubuntu, Debian, LXC, VM)

```bash
git clone https://github.com/DelCtrlAlt33/hydra-torrent.git
cd hydra-torrent
sudo bash install.sh
```

It installs everything, starts Hydra as a service, and prints the address when it finishes. Running inside a Proxmox LXC? See [PROXMOX.md](PROXMOX.md).

### Any other OS (Python 3.10 to 3.13)

```bash
git clone https://github.com/DelCtrlAlt33/hydra-torrent.git
cd hydra-torrent
pip install -r requirements.txt
python hydra_daemon.py
```

### Then open it

Go to **https://localhost:8765/ui** (or the address `install.sh` printed, e.g. `https://192.168.1.50:8765/ui`).

Your browser will show a certificate warning the first time. That is expected: Hydra makes its own certificate. Choose **Advanced**, then **Proceed**. Everything else is set up in the **Settings** tab, and nothing is required.

> **Set a password, and keep it on your own network.** Out of the box anyone who can reach port 8765 can control Hydra. Turn on **Settings > Web UI password** (or set `HYDRA_PASSWORD` in Docker) and other devices must sign in first; the desktop app's own window never asks. Even with a password, don't expose port 8765 to the internet (no router port-forward). To reach it from outside your home, use a VPN such as WireGuard or Tailscale, or a reverse proxy that adds its own authentication.

## Why Hydra?

**If your VPN drops, Hydra stops.** It auto-detects your VPN (any provider: WireGuard, OpenVPN, NordVPN, Mullvad, PIA, whatever), binds to it, and if the VPN goes down every torrent pauses instantly. When it reconnects, they resume. Nothing to set up: the kill switch turns itself on the first time Hydra sees your VPN (you can switch it off in Settings, Require VPN to download). Without a VPN Hydra still works, and the header shows a red warning.

![VPN Kill Switch](screenshots/VPN.gif)

**A download finishes. Now you have to move it, rename it, figure out if it's a movie or TV show, put it in the right library folder, and trigger a scan.** Hydra does all of that automatically. It detects movies vs TV vs anime, files it into the right folder, and tells Plex and/or Jellyfin to scan.

**You want new episodes of a show grabbed automatically.** Set up a rule with the show name, season, and quality, and Hydra downloads new releases as they drop, from the same app, with nothing else to run.

![Auto-DL Rules](screenshots/Auto-DL.png)

**Search and download in seconds.** Search your own Jackett or Prowlarr, click a result, and it starts downloading.

![Search to download](screenshots/Search.gif)

**You seed, maybe on private trackers, maybe thousands of torrents.** Hydra keeps private torrents off DHT and public trackers, holds each torrent until its tracker's required seeding time is met, and finds torrents a tracker has deleted or whose files went missing. Big libraries get their own Seeding tab, tested with 30,000 torrents (after a restart they are all seeding again in about 25 seconds; qBittorrent took 3 to 7 minutes on the same machine). Coming from qBittorrent? Import its library, with seeding time and upload history, without re-checking a thing. If you just download, none of this gets in your way: the Seeding tab stays hidden until you need it. Details in [docs/seeding.md](docs/seeding.md).

![The Seeding tab: torrents grouped by tracker, with what needs attention in plain words](screenshots/Seeding.png)

**On your phone, from the couch.** Open Hydra in your phone's browser: the map, your downloads, search and every setting work on a small screen, and a single tap opens a search result.

![Hydra on a phone: transfers with the live map, search results, and the theme picker](screenshots/Phone.png)

## Features

- Browser UI from any device on your network
- Search torrents from the UI (via your own Jackett or Prowlarr)
- VPN kill switch: turns on by itself when a VPN is first detected, and pauses every download if the VPN drops
- Live peer map showing which countries your peers are in (country level, not city)
- Passport: every country you've traded with lights up, with a card per country (first peer, data each way, which clients people there use)
- Built-in WireGuard for Docker and Unraid: drop in your provider's config, no separate VPN container
- Pick which files to download from a torrent
- Seed ratio limits with auto-remove, and a minimum seeding time per tracker so nothing is removed too early (no hit-and-runs)
- Private torrents stay private: never announced to DHT, peer exchange or any tracker but their own
- A Seeding tab for big libraries: grouped by tracker, finds unregistered torrents and missing files, bulk actions, fast at 30,000 torrents
- Import from qBittorrent: takes over its torrents with their seeding time and upload history, no re-check
- RSS rules that grab new episodes as they drop
- Auto-sort to Plex and/or Jellyfin with a library scan on completion
- HTTPS (self-signed certificate), rate limiting, and an optional web UI password with brute-force lockout
- Windows system tray app and a Mac menu bar app, both with notifications
- Sign in with Plex: finds your server and library folders without copying a token
- 27 themes, from quiet to fluoro (Kill Switch, Hot Pink Riot, Acid Rave, Glitch...), each repainting the map too

![Hydra Torrent - Downloads](screenshots/Downloads.png)

![Passport map](screenshots/Passport.png)

![Four of the themes: Kill Switch, Hot Pink Riot, Acid Rave and Glitch](screenshots/Themes.png)

## Hydra or an *arr stack?

Hydra is the short path: one app instead of a torrent client plus Sonarr, Radarr and the glue between them. It is not trying to replace everything those tools do, so here is the honest split.

| | Hydra | qBittorrent + Sonarr + Radarr |
|---|---|---|
| Apps to install and keep talking to each other | 1 | 3 or more |
| Search through your own Jackett or Prowlarr | Yes | Yes (via Prowlarr/Jackett) |
| Grab new episodes from RSS | Yes, simple name/season/quality rules | Yes, with full quality profiles |
| File into Plex/Jellyfin and trigger a scan | Yes | Yes |
| VPN kill switch built into the client | Yes, bound to the VPN interface | Usually a separate VPN container |
| VPN built into the Docker image | Yes, drop in a WireGuard config | Separate VPN container (gluetun) |
| Upgrade an existing file to better quality later | No | Yes |
| Calendar, missing-episode tracking, metadata | No | Yes |
| Works with other *arr tools as a download client | No | Yes |

If you want "add a show, it lands in Plex" with the fewest moving parts, Hydra fits. If you want fine-grained quality management for a large library, the *arr stack is the better tool.

## Optional setup

None of this is needed to download torrents. Add what you want, when you want it.

| I want to... | Guide |
|--------------|-------|
| Protect my IP with a VPN and the kill switch | [docs/vpn.md](docs/vpn.md) |
| Auto-file downloads into Plex or Jellyfin | [docs/plex-jellyfin.md](docs/plex-jellyfin.md) |
| Search torrents and set up auto-download rules | [docs/search-jackett.md](docs/search-jackett.md) |
| Keep my library on a NAS (SMB and NFS) | [docs/nas-storage.md](docs/nas-storage.md) |
| Seed a lot, use private trackers, or import from qBittorrent | [docs/seeding.md](docs/seeding.md) |
| Run Hydra and Jackett together behind a VPN in Docker | [docs/recommended-setup.md](docs/recommended-setup.md) |
| Update to a new version | [docs/updating.md](docs/updating.md) |
| Uninstall | [docs/uninstall.md](docs/uninstall.md) |
| Fix a problem | [docs/troubleshooting.md](docs/troubleshooting.md) |

![Settings](screenshots/Settings1.png)

## Install with an AI assistant

An AI coding assistant with shell access (Claude Code, Cursor, and similar) can install Hydra for you. Give it this prompt:

```text
Install Hydra Torrent from https://github.com/DelCtrlAlt33/hydra-torrent on this machine.
Read README.md and AGENTS.md first and follow AGENTS.md. Pick the right install method for
this OS. When it is running, tell me the URL, then run the verification checklist in
AGENTS.md and report each check as pass, fail, or "could not test", with evidence.
Ask me for any tokens, keys, or paths you don't have. Do not guess them.
```

An assistant can't know your Plex token, Jackett key, VPN credentials or your real media folder paths. Have those ready. [AGENTS.md](AGENTS.md) tells it how to verify the install properly.

## Status

Works. Runs on Docker, bare-metal Linux, Windows and Mac. Battle-tested on my homelab, shipping it for yours. Issues and pull requests are welcome on [GitHub](https://github.com/DelCtrlAlt33/hydra-torrent/issues), and there's a [Discord](https://discord.gg/9rhFPTmRrJ) for questions, ideas and showing off your setup.

## Privacy

No accounts, no analytics, no tracking. What Hydra does connect to, and why: [hydratorrent.org/privacy.html](https://hydratorrent.org/privacy.html).

## License

MIT

IP-to-country data for peer/VPN country flags is from [DB-IP](https://db-ip.com), licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Fetched automatically on install/build (`fetch_geoip.py`), so there is nothing to configure.

Country flag images in the peer list are from [flag-icons](https://github.com/lipis/flag-icons) (MIT, licence in `static/flags/LICENSE-flag-icons.txt`), bundled with Hydra and served locally.
