# Seeding, private trackers and importing from qBittorrent

[Back to the README](../README.md)

If you just download things, you can skip this page: finished torrents stay in Transfers and seed there, exactly as before. Everything here is for people who seed a lot, use private trackers, or are moving a library over from qBittorrent.

## The Seeding tab

With the Seeding tab on, a torrent moves out of Transfers a day after it finishes, into its own tab. Transfers stays short (what is downloading, and what just finished), and the Seeding tab is built for hundreds or thousands of torrents:

- **A summary at the top**, in the same style as the activity log: how many torrents, how many trackers, how many uploading, and how many need attention. Open it with **show all** for the full breakdown. Each line is a link that filters the list.
- **Trackers as groups**, each with a health bar and a plain-words problem, like `tracker.example · can't be reached` or `tracker.example · says "Unregistered torrent"`.
- **Filters:** ALL, OWED (still owes seeding time), DONE (has seeded long enough) and PROBLEMS.
- **Bulk actions:** select a filter's matches (all of them, not just the page) and pause, resume, recheck or remove them, keeping their files.

![The Seeding tab](../screenshots/Seeding.png)

It stays fast at size: tested with 30,000 seeding torrents (see [benchmarks/seeding-30k](../benchmarks/seeding-30k/RESULTS.md)).

### When it turns on

It is off for a new install. Hydra switches it on by itself, once, the first time you:

- import torrents from another client,
- seed a torrent from a private tracker,
- add a seeding-time rule for a tracker.

When that happens, a note under the magnet bar says why, with **Keep everything in Transfers** and **Got it** buttons. You can change it any time in **Settings > Downloads > Seeding tab**. Once you have set it yourself, Hydra never changes it again, with one exception: a library of more than 2,000 finished torrents always uses the Seeding tab, because Transfers is not built for lists that long.

### What it finds for you

- **Unregistered torrents.** When a tracker deletes a torrent, its reply says so ("Unregistered torrent", "Torrent not found", "Trumped"...). Hydra reads its replies and lists those torrents, so "select all unregistered, remove" is one action. It only counts a torrent's own tracker's words, never a network error, and never a message about your client or account.
- **Tracker errors and warnings**, with the tracker's own message. A tracker that can't be reached says exactly that, with the technical detail in the tooltip.
- **Failed seeds.** If a torrent's files were moved or deleted, or a drive or network share wasn't mounted when Hydra started, the torrent is marked Failed with how much of its data is missing. It is not shown as seeding, and it never downloads anything. Put the files back and press **Recheck**: it goes back to seeding.

## Seeding time per tracker

Private trackers count a torrent removed too early as a hit-and-run. In **Settings > Downloads > Seeding time per tracker**, add a tracker's host and the hours it requires (for example `tracker.example`, 72). A pasted announce URL is reduced to its host.

- The seed ratio only removes a torrent once its tracker's time is met.
- A private torrent from a tracker that is not listed is **never** removed automatically.
- Public torrents without a rule are removed at the seed ratio, as before.

Seeding time is kept across restarts, and when a finished download is moved into your Plex or Jellyfin library.

## Private trackers

Hydra never announces a private torrent to DHT, peer exchange, or any tracker but its own, including after a restart and for magnets whose metadata hasn't arrived yet. The upload it reports is what the other side actually received. The details, and what Hydra sends a tracker, are on [hydratorrent.org/trackers.html](https://hydratorrent.org/trackers.html).

Many private trackers only allow clients they have approved. Check your tracker's rules before seeding from Hydra.

## Importing from qBittorrent

Hydra can take over a qBittorrent library: every torrent, with its trackers, seeding time and upload history, without downloading or checking anything again.

1. **Close qBittorrent.** Seed each torrent from one client only: the same torrent seeding from two clients can look like cheating to a private tracker.
2. In Hydra, open **Settings > Downloads > Import torrents**.
3. Hydra looks for qBittorrent's saved torrents (its `BT_backup` folder) in the usual places. If it isn't found, type the folder's path.
4. If the files are at a different path for Hydra than they were for qBittorrent (qBittorrent was in Docker, or on another PC), add a **path mapping**, for example `/downloads` to `/mnt/media`.
5. **Scan.** The preview shows what can be imported, which torrents are complete, which files weren't found (with examples), and which torrents Hydra already has. Nothing changes until you import.
6. **Import.** By default everything comes in **paused**, so nothing announces to a tracker until you have looked it over in the Seeding tab and resumed what you want.

What happens to each torrent:

- **Complete, files found:** seeds straight away, with no hash check, keeping its seeding time and upload total.
- **Complete, files not found:** comes in as a failed seed. Fix the path (or the mapping) and press Recheck.
- **Not finished:** carries on downloading (or stays paused).
- **Already in Hydra:** skipped.

Hydra only reads qBittorrent's folder and never writes to it, so qBittorrent's library is untouched. If you go back, it is all still there.

The usual places Hydra looks for `BT_backup`:

| Where qBittorrent runs | Folder |
|---|---|
| Windows | `%LOCALAPPDATA%\qBittorrent\BT_backup` |
| Linux | `~/.local/share/qBittorrent/BT_backup` |
| macOS | `~/Library/Application Support/qBittorrent/BT_backup` |
| linuxserver/qbittorrent container | `/config/qBittorrent/BT_backup` |
| hotio/qbittorrent container | `/config/data/BT_backup` |

### Importing into Hydra in Docker

Hydra's container can only see folders you mount into it, so give it two things:

- **qBittorrent's config folder, read-only.** For example, if qBittorrent's container stored its config in `/srv/qbittorrent/config`, add `-v /srv/qbittorrent/config:/config:ro` (or under `volumes:` in the compose file: `- /srv/qbittorrent/config:/config:ro`). Hydra then finds `/config/qBittorrent/BT_backup` by itself; otherwise type the path to the `BT_backup` folder.
- **The downloaded files.** Mount them into Hydra's container. If they end up at a different path from the one qBittorrent used, add a path mapping in the import panel (qBittorrent's path to Hydra's path).

Run the scan, check the preview says the files were found, then import.
