# Search and Auto-Download

Optional. Needed only for the Search tab and Auto-DL rules.

[Back to the README](../README.md)

Hydra searches torrents through [Jackett](https://github.com/Jackett/Jackett) - a free app that connects to hundreds of torrent sites and gives Hydra one place to search them all. If you want search or auto-download rules to work, you need Jackett running somewhere on your network.

1. Install Jackett ([instructions](https://github.com/Jackett/Jackett#installation)) - it runs on Windows, Mac, Linux, or Docker
2. Add some indexers (torrent sites) in Jackett's web UI
3. **Jackett on the same computer as Hydra?** Open Settings > Indexer in Hydra and press **Use Jackett on this computer**. Hydra reads the address and key from Jackett's own settings and checks they work. Done.
4. **Jackett somewhere else** (another machine, or Docker): copy the API key from the top of Jackett's dashboard, then in Hydra's Settings > Indexer paste Jackett's URL (e.g. `http://192.168.1.10:9117`) and the key

That's it - the Search tab and Auto-DL rules will work.

## Already run Prowlarr?

If you use Sonarr or Radarr you probably already have [Prowlarr](https://github.com/Prowlarr/Prowlarr) with your indexers set up in it. Hydra can search through that instead, with nothing new to install:

1. If Prowlarr runs on the same computer as Hydra, press **Use Prowlarr on this computer** in Settings > Indexer and skip the rest
2. Otherwise, in Prowlarr go to Settings > General and copy the API key
3. In Hydra's Settings > Indexer, paste Prowlarr's URL (e.g. `http://192.168.1.10:9696`) and that key

Hydra works out whether the URL is Jackett or Prowlarr by itself, and searches every torrent indexer you've added in Prowlarr (Usenet indexers are skipped). The Indexer badge in Settings shows which one it found.
 If you don't use Jackett, everything else still works fine - you just add torrents manually via magnet links or .torrent files.
