# Private torrents and honest stats: what Hydra sends, checked

Measured 2026-12-12 on Hydra 1.4.45 (Windows 11, the same machine as `../seeding-30k`), with libtorrent 2.1.1
(what releases ship) and 2.0.11. Scripts: `private_check.py` (.torrent files), `magnet_check.py` (magnet links).
Raw output: `raw/`.

**Rerun 2026-12-13 on Hydra 1.5.0, libtorrent 2.1.1** (`raw/private_check_lt2.1.1_v1.5.0.log`): same result. Private torrent 0 DHT lookups (public control 600), only its own tracker, `uploaded=2,097,152` reported for 2,097,152 bytes received, sent as peer_id `-HY1500-`, User-Agent `HydraTorrent/1.5.0`.

**Rerun 2026-12-15 on Hydra 1.5.1, libtorrent 2.1.1** (`raw/private_check_lt2.1.1_v1.5.1.log`, `raw/magnet_*_v1.5.1.log`): same
result. Private torrent 0 DHT lookups (public control 315), only its own tracker, `uploaded=2,097,152` for 2,097,152 bytes
received, peer_id `-HY1510-`, User-Agent `HydraTorrent/1.5.1`. Private magnets, new and restored: 0 DHT lookups (controls 374
and 486), only their own tracker.

## Short version

| Check | libtorrent 2.1.1 | libtorrent 2.0.11 |
|---|---|---|
| DHT lookups for the **private** torrent (announces forced 3 times) | **0** | **0** |
| DHT lookups for the public control torrent, same session | 546 | 285 |
| Trackers on the private torrent | only its own | only its own |
| Trackers on the public torrent | its own + Hydra's 11 public extras | same |
| `uploaded` Hydra reported to the tracker vs bytes the other client received | 2,097,152 = 2,097,152 | 2,097,152 = 2,097,152 |
| What Hydra sends a tracker | peer_id `-HY1445-`, User-Agent `HydraTorrent/1.4.45` | same |

## How it was checked

`private_check.py` runs Hydra's real `TorrentEngine` with Hydra's normal session settings (DHT on with the
public bootstrap routers, local peer discovery off), in its own folder (`HYDRA_BASE`), with the VPN kill switch
turned off for the test only. It adds two torrents through Hydra's real `add_torrent_file()`, the path a
private tracker's `.torrent` takes:

- a **private** torrent (private flag set, 2 MB) and a **public** one (256 KB), both announcing to a small
  stub tracker run by the script, which logs every announce: info-hash, peer_id, User-Agent, uploaded,
  downloaded, left, event;
- every DHT `get_peers` lookup libtorrent sends is counted per torrent. libtorrent spreads routine DHT
  announces over 15 minutes, so once the DHT has nodes the script asks both torrents to announce now
  (`force_dht_announce()`), 3 times. That goes through the same check as routine announces, so the public
  torrent is the control: it must show lookups, the private one must not;
- then a separate plain libtorrent client downloads the private torrent from Hydra through the stub tracker,
  and Hydra's next announce is compared with what that client actually received.

The test torrents are hybrid v1+v2 (what libtorrent 2.x creates), so Hydra announces each to the tracker
twice, once per hash. Torrents from a private tracker are normally v1 only and announce once.

## Why it comes out this way (source, libtorrent 2.1.1 / 2.0.11)

- DHT: `torrent::should_announce_dht()` returns false for a torrent whose info dict has the private flag
  (`src/torrent.cpp` line 763 / 703, comment "don't announce private torrents"). Forced announces go
  through the same function.
- Local peer discovery: `torrent::lsd_announce()` returns early for private torrents (line 2878 / 2715).
  Hydra also turns local peer discovery off for every torrent (`enable_lsd: False`).
- Peer exchange: `create_ut_pex_plugin()` returns no plugin for a private torrent (`src/ut_pex.cpp`
  line 605 / 635). Not tested live: it needs real peers exchanging peer lists.
- Extra trackers: libtorrent does not stop a client adding trackers to a private torrent, so Hydra has to.
  For a `.torrent` file it checks the private flag before adding its public tracker list
  (`_extra_trackers_for` in `hydra_daemon.py`); that is what the test above exercised.
- Stats: Hydra sets none of libtorrent's `report_*` settings, so trackers get libtorrent's own counters.

## Magnet links (fixed 2026-12-12)

**The bug.** A magnet has no private flag until its metadata arrives. Hydra added its public tracker list
to every magnet up front, to find a peer with the metadata faster, and removed it once the metadata showed the
torrent was private. Two problems:

- libtorrent never hands out a private torrent's metadata to peers (`src/ut_metadata.cpp`, "don't add this
  extension if the torrent is private"), so behind libtorrent-based seeders (qBittorrent, Deluge, Hydra) a
  private magnet's metadata may never arrive, and the public trackers and DHT lookups never stopped;
- a magnet restored after a restart before its metadata arrived got the public list again, and nothing
  removed it even if the metadata did arrive.

**The fix.** A private tracker's announce URL carries the user's passkey (UNIT3D `.../announce/<key>`,
Gazelle `/<key>/announce`, or `?passkey=`, `?torrent_pass=`, `?pid=` and similar). Public tracker URLs do
not. A magnet whose own trackers include such a URL is added with none of Hydra's public trackers and with
libtorrent's per-torrent switches for DHT, local discovery and peer exchange off, set before the torrent
starts. If its metadata arrives and says it is public, the switches go back on and the public list is added.
All three magnet paths (add, preview, restore after a restart) go through the same function, and restored
magnets are settled when their metadata arrives. The limit: a magnet is recognised only by its tracker URLs. A
private tracker whose announce URL carries no passkey-like part (a run of 16+ letters and digits, or one of the
parameter names above) would be treated as public, as before. The URL formats checked are in
`tests/test_private_trackers.py`; the live test used `?passkey=`.

**Measured** (`magnet_check.py`, libtorrent 2.1.1): a plain libtorrent client seeds a private torrent
(tracker URL with `?passkey=`) and a public one through the stub tracker; Hydra gets both as magnets.

| | private magnet | public magnet (control) |
|---|---|---|
| New magnet (`add_magnet`): DHT lookups | **0** | 388 |
| New magnet: trackers, private guard | its own only, guard on | own + Hydra's 11, no guard |
| Restored after a restart, no metadata yet: DHT lookups | **0** | 449 |
| Restored: trackers, private guard | its own only, guard on | own + Hydra's 11, metadata then arrived |
| **Same restore test on the code before the fix** | **383 lookups, own + Hydra's 11 public trackers** | 543 |

The private magnet's metadata never arrived in these runs, for the libtorrent reason above, so the guard
held for the whole run. The step "metadata arrives and shows a private torrent, guard stays on" is covered
by a unit test on real libtorrent objects (`tests/test_private_trackers.py`).

## Nothing else in Hydra announces torrents

Checked in the source on 2026-12-12: the daemon's other network calls go to the user's own Plex, Jellyfin,
Jackett or Prowlarr, to GitHub's releases API (update check), and to ipify / icanhazip (public IP, for the
VPN check). None of them carries an info-hash or a torrent name.

## Not covered

- The `stopped` event at shutdown, and respecting the tracker's `min interval`: libtorrent's job, not
  measured here.
- Peer exchange live (see above). One machine, Windows, loopback tracker.

## Reproducing

    py -3.11 private_check.py WORKDIR [DHT_SECONDS]

WORKDIR is any empty folder; the script writes a test config there and never touches a real install.
Needs internet access for DHT. `NO_FORCE_DHT=1` leaves DHT announces to libtorrent's own schedule.
    py -3.11 magnet_check.py WORKDIR {add|restore}
