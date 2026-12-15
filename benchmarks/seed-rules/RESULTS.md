# Per-tracker minimum seeding time: no hit-and-runs from the seed ratio

Measured 2026-12-12, libtorrent 2.1.1 (what releases ship), Windows 11. Script: `seed_rules_check.py`.
Raw output: `raw/`.

**Rerun 2026-12-15 on Hydra 1.5.1** (`raw/seed_rules_v1.5.1.log`): same result.

## The problem

Hydra's only automatic removal is the global seed ratio: at ratio N, the torrent is removed. On a popular
torrent that can happen within the hour. Private trackers require a minimum seeding time (often 72 hours)
and count anything removed earlier as a hit-and-run; enough of those get an account warned or banned.

## The rule now

- Settings > Downloads > "Seeding time per tracker": tracker host and hours (e.g. `tracker.example`, 72). A
  rule for `tracker.example` also covers announce hosts under it (`announce.tracker.example`). A full
  announce URL pasted in is reduced to its host.
- The seed ratio removes a torrent only once its tracker's rule is met.
- A **private** torrent whose tracker has no rule is **never** removed automatically: Hydra doesn't know
  what is owed, so it assumes something is. A torrent counts as private if its info dict says so, or if a
  tracker URL carries a passkey.
- A public torrent with no rule is removed at the ratio, as before.
- Seeding time is libtorrent's own count (`seeding_duration`), saved in the resume data, so it survives
  restarts. Torrents moved into the media library are re-added without their (stale) resume data; their
  seeding time is now carried over from it instead of restarting at 0.

## Measured

Seed ratio 1.5, one rule `priv.example: 1 hour`. Four torrents restored after a restart, all already at
ratio 2.0, each with 59 min 45 s of saved seeding time:

| Torrent | This version | Before (commit 535886c) |
|---|---|---|
| private, tracker `priv.example` (1 h rule) | **kept, removed at 15.0 s** (seed time reached 1:00:00) | removed at 0.0 s |
| private, same tracker, moved into the library | **kept, removed at 15.0 s** (seed time carried over) | removed at 0.0 s |
| private, tracker `other.example` (no rule) | **still seeding after 45 s**, never removed | removed at 0.0 s |
| public | removed at 0.0 s | removed at 0.0 s |

Before, every private torrent was removed the moment it reached the ratio: three hit-and-runs.

## A bigger bug this found: restarts dropped each torrent's own tracker

The first run of this check kept the "1 h rule" torrents forever, because Hydra could not see their
tracker. Cause: Hydra saves a torrent's metadata as the bare info dict (no announce URLs), so a torrent's
own tracker survives a restart only in its libtorrent resume data, and the restart code set
`params.trackers` after `read_resume_data()`, which **replaces** every tracker (checked on libtorrent
2.0.11 and 2.1.1):

- **v1.4.45 (released):** set to Hydra's public tracker list. After every restart a torrent added from a
  `.torrent` file lost its own tracker; a private one was announced to the 11 public trackers and never
  to its own, so it silently stopped seeding for its tracker.
- **The next, unreleased version** (the 2026-12-11 private-tracker fix): set to nothing for a private
  torrent, which left it with no tracker at all.

Fixed: the restart now puts back the trackers saved in the resume data (minus Hydra's public list), the
magnet's and any in the torrent info, plus the public list only for public torrents. Tests go through
Hydra's real restart code with real libtorrent resume data (`tests/test_private_trackers.py`).

Torrents a v1.4.45 install has already restarted were saved with the public list instead of their own
tracker, and Hydra keeps no other copy of it. Adding the same `.torrent` again now repairs one: its
trackers go back on and, for a private torrent, the public list comes off.

This bug also made every Hydra 30,000-torrent benchmark run before the fix announce nothing; the numbers
were redone (`../seeding-30k/RESULTS.md`, "Mistakes and invalid runs").

## Not covered

- Trackers that count seeding time differently (e.g. only while connectable, or per calendar day). Hydra
  uses libtorrent's seeding time, which counts while the torrent is seeding and not paused.
- Per-tracker minimum ratio, and rules beyond the seed ratio (nothing else removes torrents automatically).

## Reproducing

    py -3.11 seed_rules_check.py WORKDIR [SECONDS]
