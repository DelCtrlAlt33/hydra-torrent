# Seeding at scale: 30,000 torrents, Hydra vs qBittorrent

Measured 2026-12-12. Everything here was run on one machine, by the scripts in `scripts/`, and the raw
output is in `raw/` unless a number is marked otherwise. Numbers that went against Hydra are kept, and so
are the runs that turned out to be wrong (see "Mistakes and invalid runs").

## Short version

With 30,000 seeding torrents loaded, after the fixes made on 2026-12-12:

| | Hydra (engine only, libtorrent 2.1.1 as released) | qBittorrent 5.3.1 (libtorrent 2.1.3) | qBittorrent 5.3.1 (libtorrent 1.2.20) |
|---|---|---|---|
| Launch until all 30,000 seeding | **25.7 to 26.6 s** | 411.6 s | 418.2 s (all seeding by the 415.2 s count) |
| Web API / UI answering | see "Browser UI" below | 410.2 s after launch | 388.4 s after launch |
| Idle CPU, all seeding, 60 s | 4.7 to 5.2% of one core | 4.1% | 2.9% |
| Memory when idle | 616 to 620 MB working set / 613 to 619 MB private | 380 MB / 895 MB | 673 MB / 685 MB |
| Shutdown | **6.3 to 6.5 s** | 103.1 s | 104.6 s |

Hydra column: two runs, `raw/hydra_restart_lt2.1.1_with_trackers.log`, every torrent with its tracker and
announcing, as qBittorrent's were. Earlier Hydra numbers today (23 to 26 s, 3.3 to 3.8%, 360 to 406 MB) are
**not valid for this comparison**: a bug in Hydra's restart left every restored torrent with no tracker, so
none of them announced (see "Mistakes and invalid runs").

What this supports: Hydra restarts with a 30,000-torrent library about 16x faster than the latest
qBittorrent and shuts down about 16x faster. Idle CPU is a little higher than qBittorrent's (4.7 to 5.2% vs
4.1% and 2.9%). Memory is mixed: more resident memory than qBittorrent's libtorrent 2.1 build, less private
memory than it, a little less than the libtorrent 1.2 build.

The browser UI at this size (see "Browser UI"): before the Seeding tab, Transfers froze for about 2
minutes with 30,000 rows. With the Seeding tab (2026-12-12) the page is usable in 1.3 s and never blocks:
no task over 50 ms in either tab, every Seeding-tab action 80 to 120 ms, 6 MB of JS heap. No qBittorrent
UI comparison was made.

## Rerun on 1.5.1, and qBittorrent repeated (2026-12-15)

Same machine, same 30,000 torrents, same scripts. Hydra three times, qBittorrent twice on its default build
and once on its libtorrent 1.2 build (`raw/hydra_restart_v1.5.1.log`, `raw/qb_r20_rerun_2026-12-15.log`,
`raw/qb_r12_rerun_2026-12-15.log`).

| | Hydra 1.5.1 | qBittorrent 5.3.1 (libtorrent 2.1.3) | qBittorrent 5.3.1 (libtorrent 1.2.20) |
|---|---|---|---|
| Launch until all 30,000 seeding | 24.2, 23.8, 25.6 s | 298.9, 178.0 s | 293.3 s |
| Idle CPU, 60 s | 4.1, 4.1, 5.1% | 4.1, 3.2% | 2.1% |
| Working set when idle | 607 to 614 MB | 376 to 377 MB | 701 MB |
| Shutdown | 5.4 to 5.8 s | 91.1, 92.3 s | 95.5 s |

**qBittorrent was much faster than in the first measurement** (411.6 s on 2026-12-12), and its second run was
faster than its first. The cause was not checked; it reads 60,000 small files at start, so what Windows
already has in memory is the likely one. The "about 16x faster" below came from one slow qBittorrent run.
Across all runs on both days: Hydra 24 to 30 s, qBittorrent's default build 178 to 412 s, so 6 to 17 times.

A first attempt at the qBittorrent rerun was lost: the script was given another port than the one saved in
the profile, so it never saw the Web API and gave up.

## Machine and versions

- AMD Ryzen 5 7600X (6 cores / 12 threads), 31 GB RAM, Samsung 990 PRO NVMe SSD
- Windows 11 Pro 10.0.26300, Windows Defender real-time protection on
- Hydra 1.4.45 at commit `caee544` plus the fixes described below; Python 3.11.9. libtorrent 2.1.1 for the
  headline numbers (a fresh virtualenv from the repo's `requirements.txt`, which is what releases ship);
  most of the day's work ran on the 2.0.11 installed on this machine (see "libtorrent version").
- qBittorrent 5.3.1 (released 2026-11-24), both official Windows builds: default (libtorrent 2.1.3, Qt 6.11.3)
  and the libtorrent 1.2 build (libtorrent 1.2.20). Installers downloaded from the official SourceForge
  mirror, signatures verified (good signature from sledgehammer_999, key D8F3 DA77 AAC6 7410 5359 9C13 6E4A 2D02 5B7C C9A2),
  extracted with 7-Zip and run from a folder, not installed.
- Browser UI test: Google Chrome 158 headless, driven by Playwright 1.63.

## The dataset

30,000 single-file private torrents (`Some.Movie.00000.1080p.BluRay.x264-GRP.mkv` ...), 64 KB each, 16 KB
pieces, one tracker each (`http://127.0.0.1:9/announce`, nothing listens there), all files present on disk.
Made by `bench_restart.py make`. Both clients seed the same files from the same folder.

Both clients ran bound to 127.0.0.1 with no real peers. DHT, PeX and LSD off for qBittorrent (irrelevant for
private torrents anyway). qBittorrent's queueing was turned off, otherwise it only seeds a handful at a time.

## How the restart test works

The question: a seeder already has 30,000 torrents in their client and restarts it (an update, a reboot).
How long until every torrent is seeding (announcing) again, and what does it cost while running?

- **Hydra** (`hydra_bench.py`): starts a fresh Python process, runs Hydra's real code (`DaemonStore`,
  `TorrentEngine._resume_persisted`, the seeding loop) on the saved `transfers.json` + `resume_data.json`,
  and times from process creation until libtorrent reports all 30,000 as seeding. Then 60 s of idle CPU and
  memory, then the shutdown saves (resume data + `transfers.json`). This is the engine only: no web server,
  no UI. With the web server running and no page open, the daemon idled at 5.0% instead (`raw/ui_30k_before.log`).
- **qBittorrent** (`build_bt.py` then `qb_bench.py restart`): qBittorrent keeps one `.torrent` and one
  `.fastresume` per torrent in `BT_backup`. `build_bt.py` writes those for all 30,000 from Hydra's saved
  libtorrent resume data, with the `qBt-*` keys copied from files qBittorrent 5.3.1 itself wrote, in the
  state qBittorrent writes for a finished torrent (all pieces, `seed_mode 0`, not paused). File names use
  the hash each build expects (truncated v2 hash for the libtorrent 2.x build, v1 hash for the 1.2 build;
  checked against files each build wrote). `qb_bench.py` launches qBittorrent with a throwaway `--profile`,
  times from launch until the Web API reports 30,000 torrents in a seeding state, then idle CPU and memory
  for 60 s, then shuts it down through the API and times the exit.
- **Check that qBittorrent accepted the state**: after the restart all 30,000 were `stalledUP` (seeding,
  no checking) in both builds, and no "fastresume rejected" lines appeared in qBittorrent's own log. If the
  files had been rejected it would have started hash-checking, which on this machine takes about 1 s per
  torrent (see below), so the result could not have been faked fast.
- **Same libtorrent state for Hydra**: Hydra's own resume data had `seed_mode 1`. To rule that out as an
  advantage, all final Hydra numbers use resume data set to `seed_mode 0` like qBittorrent's. (An early
  side-by-side, 24.8 s with `seed_mode 0` vs 29.6 s with `seed_mode 1`, came from the paused runs described
  under "Mistakes", so it only suggests the setting does not help Hydra.)

Polling: `qb_bench.py` asks qBittorrent one cheap question every 2 s (is there a 30,000th seeding torrent?)
and does a full count every 30 s. An earlier version asked about 8 times a second; it was replaced in case
it slowed qBittorrent down (it did not, see below).

## Results in detail

### qBittorrent 5.3.1, libtorrent 2.1.3 (`raw/qb_r20.log`)

- Web API up 410.2 s after launch. qBittorrent restores every torrent before it answers, so the Web UI shows
  nothing for those 7 minutes. It spent about 40 s reading the 60,000 files before restoring the first torrent.
- All 30,000 seeding: 411.6 s. Memory then: 537 MB working set, 1,175 MB private.
- States: 30,000 `stalledUP`. Full torrent list over the API: 5.9 s (56 MB of JSON in an earlier run).
- Idle 60 s: 4.1% of one core; 380 MB working set, 895 MB private.
- Shutdown: 103.1 s.

### qBittorrent 5.3.1, libtorrent 1.2.20 (`raw/qb_r12.log`)

- Web API up 388.4 s after launch. All 30,000 seeding by the 415.2 s count; the bench's final check: 418.2 s.
  Memory: 940 MB working set, 939 MB private.
- States: 30,000 `stalledUP`. Full list over the API: 3.9 s.
- Idle 60 s: 2.9% of one core; 673 MB working set, 685 MB private.
- Shutdown: 104.6 s.

### Hydra (`raw/hydra_restart_final.log`)

- Launch until all 30,000 seeding: 24.0 s (Python startup and imports 0.9 s of that). 30,000 not paused.
- Idle 60 s: 3.6% of one core; 360 MB working set, 351 MB private.
- Shutdown saves: 6.2 s.
- Earlier runs the same day with the same code (console output only): 25.6 s / 3.8%, 25.5 s / 3.8%.

## What was fixed in Hydra to get there

Each was found by profiling (`prof_restart.py`, `prof_idle.py`), not guessed.

1. **Restart took about 0.8 s per torrent past the first ~3,000** (about 7 hours for 30,000). 99% of the
   time was `DaemonStore` rewriting the whole 23 MB `transfers.json` inline, once per torrent re-added: each
   re-add changed a "save now" field, the saves were meant to be 0.5 s apart, but one save took 0.8 s so the
   gap had always passed. Fix: saves always run on a background thread, one at a time, changes made during a
   save go into one more save, and the gaps grow with how long a save takes. Also `transfers.json` is written
   without indentation and through the C JSON encoder (`json.dumps` instead of `json.dump`): 0.16 s instead
   of 1.46 s at 30,000 (`enc.py`). Result: 23.4 s to re-add all 30,000.
   The "0.8 s per torrent" figure comes from this session's profiler output and a `hydra.log` that was later
   rotated away by benchmark output, so there is no raw file for it. To reproduce: check out `caee544` and
   run `prof_restart.py` on the dataset.
2. **Idle CPU was 14.7% of one core** with 30,000 seeding (qBittorrent: 4.1% / 2.9%). `prof_idle.py`:
   the seeding thread called `handle.status()` 30,000 times every 5 s, and wrote every torrent to the store
   on every poll (a timestamp always changed), which kept the UI snapshot and a full save of
   `transfers.json` running every 2 s with nothing happening. Fixes: one bulk
   `session.get_torrent_status()` per sweep with no optional fields; the speed bookkeeping kept in the
   seeding loop instead of the store; the store only written when a shown value changes; torrents with
   peers or uploading polled every 5 s, idle ones swept every 5 s up to 10,000 torrents and up to 15 s at
   30,000. Result: 3.6 to 3.8% (libtorrent 2.0.11). The bulk status query was then replaced with one query
   per torrent, because it crashes libtorrent 2.1.1 (see "libtorrent version"). On 2.1.1: 3.3 to 3.8%, but
   those runs had no trackers (see "Mistakes"); with every torrent announcing: 4.7 to 5.2%.
   Side fix: the first upload-speed reading after a download finished was measured against the downloaded
   byte count, so it could be wrong (often negative).

Regression tests for all of this are in `tests/test_seeding_scale.py`, `tests/test_torrent_engine.py`
(store saves never block the caller) and `tests/test_reliability_and_speed.py`.

## Reading tracker replies costs about 2 to 3 seconds at restart

Unregistered detection (2026-12-12) has Hydra read every tracker reply: one alert reader now handles
tracker replies as well as resume data. With 30,000 torrents announcing at start (all to a tracker that
refuses the connection, so 30,000 error replies), launch until all seeding went from 25.7 to 26.6 s to
**28.4 to 29.6 s**; idle CPU 4.5 to 5.7%, about 620 MB, shutdown 5.8 to 6.0 s with all 30,000 resume
entries saved (`raw/hydra_restart_lt2.1.1_with_tracker_status.log`). Still about 14x faster than
qBittorrent's 411.6 s.

## libtorrent version: a crash found before release

Released Hydra builds pin libtorrent 2.1.1 (`requirements.txt`, `requirements-docker.txt`). This machine's
Python had 2.0.11, and every test and benchmark before the 2.1.1 rerun used it. Rerunning on 2.1.1 found a
crash in the first version of the idle-CPU fix: it fetched every torrent's status with one
`session.get_torrent_status(filter, 0)` call, and on libtorrent 2.1.1 that call crashes the whole process
(Windows access violation) with any Python filter, a lambda as well as `bool`; on 2.0.11 it works. A
10-line script reproduces it. The sweep now asks each torrent for its status on its own (`handle.status(0)`),
and a test fails if the seeding loop ever calls `get_torrent_status` again. It was never released. The
full test suite (491 tests) passes on both 2.0.11 and 2.1.1, and the 2.1.1 numbers are in the table above.

## Browser UI (`raw/ui_30k_before.log`)

Measured on libtorrent 2.0.11, before the 2.1.1 fix (the UI cost is in the transfer list, not the engine).
The full daemon (web server + WebSocket broadcaster) on the same 30,000 torrents, in its own folder
(`HYDRA_BASE`) and port, with today's Transfers tab opened in headless Chrome (`ui_test.py`):

- Daemon CPU, no page open: 5.0% of one core.
- Page shell loaded in 1.0 s. Then the page was frozen for about 118 s and all 30,000 rows appeared at
  once at 119.9 s.
- After that, over 32 s: the page's main thread was blocked 90% of the time (longest single freeze 6.5 s,
  worst response 9.0 s). Each WebSocket push is the whole list: 16.7 MB, 3 pushes in 32 s. JS heap 63 MB.
- Daemon CPU with the page open: 17.8%. In the 30 s after the page closed it was still 12.0% (not
  explained; possibly a send still in flight).

Causes visible in the code: every push sends and re-processes all 30,000 transfers; `renderTransfers` checks
each existing row with a linear `names.includes()` (about 900 million comparisons per push at 30,000) and
runs a fresh `querySelectorAll` for each new row on first load. Decision (2026-12-12): long-term seeds move
to the planned Seeding tab, built for this size from the start; Transfers keeps what is happening now.

## Browser UI after the Seeding tab (`raw/seeding_tab_30k.log`)

Same 30,000 torrents (with trackers), the full daemon on libtorrent 2.1.1, headless Chrome 158
(`seeding_ui_test.py`). Finished torrents move from Transfers to the Seeding tab a day after they finish
(torrents already seeding when Hydra is upgraded count as finished long ago). The WebSocket only carries
Transfers; the Seeding tab fetches a summary (341 bytes) and one page of 100 rows (30 KB) at a time.

| | Before (Transfers, everything) | After |
|---|---|---|
| Page usable | frozen about 118 s | 1.3 s |
| Main thread blocked, steady | 90%, longest task 6.5 s | 0%, no long task (both tabs) |
| WebSocket pushes | 16.7 MB each | under 1 KB |
| JS heap | 63 MB | 6 MB |
| Open the tab / a tracker / sort / next page / filter | n/a | 106 / 119 / 113 / 115 / 80 to 96 ms |
| Search 30,000 names | n/a | 369 ms |
| Daemon CPU, page open | 17.8% | 8.3% (Transfers), 9.2% (Seeding); 4.4 to 10% with no page open |

Two more costs found and fixed on the way: the map's `/peers` and the passport sampler asked every
seeding torrent for its peer list (30,000 libtorrent calls each time), and now skip torrents nobody is
connected to; and a change to a long-term seed no longer wakes the Transfers broadcaster. Building the
Seeding summary over 30,000 torrents takes about 0.16 s (it was 0.35 s before reading only the fields it
needs); the tab refreshes every 10 s above 10,000 torrents, every 5 s below. Daemon CPU readings over 60 s
vary by several points with the 15 s seeding sweep, so small differences between them are noise.

## Other findings

- **qBittorrent 5.3.1 ignores `skip_checking=true` when torrents are added through its Web API**, in both
  builds: 20 torrents added to a fresh profile, no load, all fully hash-checked (`qb_probe.py`). It also
  writes `seed_mode 0` into their resume files. Not tested: the "skip hash check" box in its desktop add dialog.
- **Hash-checking costs about 1 s per torrent on this machine, in both clients' engines.** qBittorrent
  checked at about 1 torrent/s (and the same with nothing polling it). libtorrent 2.0 from Python (Hydra's
  engine) checked 40 of the same torrents in 40.45 s, while plain reads of the same 40 files took 0.005 s
  (`lt_check.py`). So this is not a qBittorrent problem and was left out of the comparison.
- qBittorrent took the 30,000 adds through its API in about 3 minutes (`raw/qb_lt20_add.log`; that run was
  then lost, see below). Hydra's add path through its own API was not measured, so there is no comparison.

## Mistakes and invalid runs

- **Hydra's restored torrents had no tracker in every Hydra run before the fix** (found by the seed-time
  rule check, `../seed-rules`). Hydra saves a torrent's metadata as the bare info dict, so its own tracker
  survives a restart only in the resume data, and the restart code replaced the resume data's trackers
  (`params.trackers` after `read_resume_data()` replaces them all): with Hydra's public list in v1.4.45,
  with nothing in the next, unreleased version. The benchmark's own shutdown save then wrote the tracker-less
  state back into the dataset. So in those runs Hydra's 30,000 torrents never announced, while
  qBittorrent's did. After the fix, with the dataset rebuilt from the untouched original (one tracker per
  torrent, checked) and every run starting from a pristine copy: restart 25.7 to 26.6 s (was 23), idle CPU
  4.7 to 5.2% (was 3.3 to 3.8%), memory about 620 MB (was about 400). The earlier claims "uses similar or
  less memory" and "idles at about the same CPU" were withdrawn.

- **Hydra runs before the kill-switch fix were all paused.** The real config on this machine has
  `vpn_required = true` and the benchmark has no VPN, so every Hydra torrent sat paused (libtorrent still
  reports a paused complete torrent as "seeding"). qBittorrent's were active. All Hydra scripts now override
  `vpn_required` to false (benchmark only) and `hydra_bench.py` prints the paused count. Rerun with all
  30,000 active, the numbers barely moved (30.0 s / 14.7% before the idle fix), and every Hydra number in
  this document is from active runs.
- **The first qBittorrent add run (libtorrent 2.1) was lost**: stopping the polling script also killed the
  qBittorrent it had launched. It had shown the full re-check described above.
- **An earlier poller asked qBittorrent about 8 times a second.** Re-tested without it: the check rate was
  the same, so it had not slowed qBittorrent down.
- qBittorrent's own log rotated about 45 times during each 30,000-torrent restart; `raw/qbittorrent_*_own.log`
  only holds the tail (restore end, shutdown). In those two files the temp folder path was replaced with
  `<scratch>`; nothing else in `raw/` was edited, apart from dropping the repeated false "add failed"
  lines from `qb_lt20_add.log` (qBittorrent 5.3 answers adds with JSON, which that version of the script
  misread as a failure).

## Limits

- One machine, Windows only, loopback, no real peers, a tracker that never answers, 64 KB files. This
  measures startup, bookkeeping and idle cost, not transfer speed or behaviour with live swarms.
- Hydra's restart numbers are the engine only; qBittorrent's include its desktop window. The UI at this
  size is covered separately above and is currently bad.
- One run per qBittorrent build. Hydra, final (libtorrent 2.1.1, with trackers): two runs, 25.7 to 26.6 s,
  4.7 to 5.2%.

## Reproducing

Run the scripts from `scripts/`; they find Hydra's code at the repo root by themselves and take every
other path as an argument.

1. `bench_restart.py make 30000 WORKDIR` (seeds 30,000 torrents in Hydra and saves state like a shutdown).
2. `gen_torrents.py WORKDIR/resume_data.json OUT_DIR` (the same torrents as .torrent files).
3. `build_bt.py WORKDIR/resume_data.json OUT_DIR PROFILE v2 WORKDIR/data` (libtorrent 2.x build), or `v1`
   in place of `v2` for the 1.2 build.
4. `qb_bench.py restart PATH\qbittorrent.exe PROFILE PORT`.
5. `hydra_bench.py WORKDIR`.
6. UI: run the daemon with `HYDRA_BASE` pointing at a folder holding the state files and a config with
   `daemon_use_ssl: false` and a free port, then `ui_test.py http://127.0.0.1:PORT/ui DAEMON_PID`.
