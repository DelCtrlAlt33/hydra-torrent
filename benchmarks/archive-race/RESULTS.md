# 24 Internet Archive torrents: Hydra, Transmission and qBittorrent

Run 2026-12-15, 07:37 to 10:37 UTC. Scripts: `scripts/`. Raw output: `raw/`.

| Finished after | Hydra 1.5.1 | Transmission 4.1.5 | qBittorrent 5.3.1 (libtorrent 2.1.3) |
|---|---|---|---|
| 5 minutes | 18 | 11 | 0 |
| 10 minutes | 23 | 17 | 0 |
| 15 minutes | 23 | 21 | 0 |
| 60 minutes | 23 | 21 | 0 |
| 3 hours (the end) | **24 of 24** | 21 of 24 | 1 of 24 |
| Median time to finish | 3.6 min | 6.4 min | most never finished |

## Rules

- **Torrents:** 24 picked at random by `pick.py` with a fixed seed, before any client ran: 14 from LibriVox and
  10 from the Prelinger films, 15 to 120 MB each, 1316 MB in all. Seeders were not looked at. Items the author's
  own Hydra had already downloaded were left out (three came up, see `raw/pick.log`).
- **Clients:** fresh Docker containers on one machine, each on its own network, all given the torrents at the
  same moment. Default settings, except the login and no limit on how many torrents run at once in qBittorrent
  and Transmission (`setup.sh`, `race.py`).
- **No help from home:** the author's own addresses were blocked for all three clients.
- **Time limit:** 3 hours, set beforehand. Progress was recorded every 30 seconds, so times are good to about that.
- **Finished** means 100% with no files left out. Hydra can finish a download without some extras; that would not
  have counted here. It did not happen.

## The files were checked

`verify.py` read every client's files from disk after the race and compared each piece with the torrent's own
hashes. The complete counts match the clients: 24, 21 and 1 (`raw/verify.txt`).

## What went against Hydra

- One torrent took 75.7 minutes. Two of its web servers did not answer, and Hydra's check of the others used a
  small file that did not reveal where the large ones are. Hydra fetched 28 missing pieces itself, stalled, and
  fetched the last 25 when it tried again an hour later. Transmission stopped at 98.0% on the same torrent and
  qBittorrent at 0%.
- Transmission was faster on 6 of the 24.

## Where the others stopped

- Transmission: 98.0%, 98.9% and 99.8%.
- qBittorrent: 23 unfinished. 22 of them were past 50% and 9 past 90%.

## What this does not show

- It is one kind of download. These torrents often have few or no seeders and come mostly from the Archive's web
  servers, which redirect to other servers. With plenty of seeders, expect all three to finish.
- Hydra 1.5.1 was improved using four earlier races on 20 other Archive torrents, about half of them chosen
  because they were hard. Those 20 are not in this race, and those results are not used here.
- One run, from one connection, on one evening. The Archive's servers vary from day to day.

## Run it yourself

```
python pick.py WORKDIR                # needs libtorrent; the item lists may have changed since
bash setup.sh WORKDIR "IP IP ..."     # addresses to block, or ""
python3 race.py WORKDIR 3
python3 race.py WORKDIR show
python verify.py WORKDIR
```

To use exactly the same torrents, take the item names from `raw/picked.json`. Each also has the .torrent's SHA256.
`raw/hydra_race.log` has the requests from the script that recorded progress taken out; nothing else was changed.
