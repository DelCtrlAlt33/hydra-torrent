# Security policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue:
**[Report a vulnerability](https://github.com/DelCtrlAlt33/hydra-torrent/security/advisories/new)**
(the Security tab, then "Report a vulnerability").

Include what you found, how to reproduce it, and which version you ran
(it's shown next to the logo, top left). You'll get a
reply within a few days. Fixes ship as a new release, and the report is
credited in the release notes unless you'd rather not be named.

## Supported versions

Only the latest release gets fixes. Docker `:latest`, the Unraid template
and the Windows exe on the Releases page are all the latest release.

## What's in scope

Anything that lets someone who isn't you:

- reach Hydra's API or web UI without the API key or password
- read or write files outside your download and library folders
- send BitTorrent traffic outside the VPN while the kill switch is on
- leak your real IP through search, .torrent fetches or the tracker

## By design

- Hydra is built to run on your LAN or behind your VPN. Don't port-forward
  the web UI (8765) to the internet: use a VPN or Tailscale to reach it
  from outside.
- The web UI page hands the browser its API key. The boundary is network
  reach, plus the optional web UI password.
- The web UI uses a self-signed certificate.
