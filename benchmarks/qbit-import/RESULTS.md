# Importing a qBittorrent library

Measured 2026-12-12, Hydra (libtorrent 2.1.1, as released) on Windows 11, headless Chrome through Hydra's own
UI (`import_ui_test.py`). Raw output: `raw/import_30k_ui.log`.

## What it does

Seeding tab -> "import from qBittorrent". Hydra reads qBittorrent's `BT_backup` folder (one `.fastresume`
and one `.torrent` per torrent) and takes the torrents over:

- **No re-download and no hash check.** qBittorrent's resume data says which pieces are there; Hydra uses it
  as is. Seeding time, all-time upload, trackers, added and finished times, renamed files, category and
  tags carry over.
- **qBittorrent's folder is only read.** Nothing in it is changed.
- **Path mapping** for a qBittorrent that saw its files under other paths (Docker, another PC):
  `/downloads -> /mnt/media/downloads`. The scan checks each complete torrent's files are there (by size)
  before anything is imported, and shows where qBittorrent saved things.
- Complete torrents whose files are not found come in as failed seeds under PROBLEMS (fix the path or put
  the files back, then recheck). Incomplete ones carry on downloading, or stay paused if they were. A magnet
  qBittorrent never got metadata for comes in paused.
- Torrents Hydra already has are skipped; scanning waits until Hydra has finished loading its own torrents.
- A warning to stop qBittorrent first: the same torrents seeding from two clients can look like cheating to
  a private tracker.

## Measured: 30,000 torrents into an empty Hydra

The BT_backup is the 30,000-torrent library from `../seeding-30k` in qBittorrent 5.3.1's format.

| Step | Result |
|---|---|
| Scan (read 60,000 files, check every torrent's file is there) | 22.4 s |
| Preview | 30,000 can be imported, all complete, 0 files missing |
| Import | 35.9 s: 30,000 seeding |
| Hash checks | none: a check runs at about 1 torrent/s on this machine (`../seeding-30k`), so 30,000 would take over 8 hours |
| Where they land | Seeding tab (all 30,000), Transfers empty |
| After an abrupt stop and restart | all 30,000 back, no restore failures |

The first scan of a folder can be much slower on Windows: Windows Defender scans files on first read (a
first scan of the same 60,000 files took 153 s).

## Found while testing, fixed before release

- A library that finished recently was imported into Transfers (finished in the last day), the list that
  freezes the page at that size. Imported torrents now go straight to the Seeding tab.
- A scan right after Hydra started recognised only 10 of 20 torrents it already had (its own torrents were
  still being re-added), so an import would have added duplicates. Scanning now waits until Hydra has
  finished loading.
- A magnet without metadata had no info-hash (libtorrent leaves it empty without a `.torrent`), which
  crashed the import; it is now read from the resume file.

## Not covered

- qBittorrent's SQLite resume storage (an experimental setting; the default is files).
- qBittorrent's own share limits are not carried over; Hydra's seed ratio and per-tracker seeding time
  apply instead.
- Tested with qBittorrent 5.3.1 files (both builds) and generated ones; older qBittorrent versions write the
  same format but were not tested.
