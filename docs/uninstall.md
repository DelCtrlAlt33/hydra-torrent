# Uninstalling

[Back to the README](../README.md)

Removing Hydra never deletes your downloads, unless you delete their folder yourself.

## Windows

Open **Settings > Apps > Installed apps**, find **Hydra Torrent** and choose **Uninstall**. It closes Hydra, removes it, and asks whether you want to keep your settings and list of torrents.

Your downloads are in the `HydraTorrent` folder inside **Downloads**, unless you chose another folder.

From a script: `"%LOCALAPPDATA%\HydraTorrent\HydraTorrent.exe" --uninstall /S`. It asks nothing and keeps the settings.

If Windows asked you to allow Hydra through the firewall, that rule stays, because removing it needs administrator rights. It is harmless without Hydra. To delete it, look for **Hydra Torrent** or **hydratorrent.exe** in Windows Defender Firewall, under Advanced settings, Inbound Rules.

**1.5.2 and older** have no Uninstall button. Install the newest version first, then uninstall that.

## Docker

```bash
docker compose down
docker rmi ghcr.io/delctrlalt33/hydra-torrent
```

Your settings and downloads stay in `./data`. Delete that folder only if you don't want them.

## Unraid

In the **Docker** tab, click Hydra Torrent, then **Remove**. Its settings stay in `/mnt/user/appdata/hydra-torrent`.

## Linux

```bash
sudo systemctl disable --now hydra-torrent
sudo rm -f /etc/systemd/system/hydra-torrent.service /etc/sudoers.d/hydra-wg
sudo systemctl daemon-reload
sudo userdel hydra
```

Hydra itself is in `/opt/hydra`. **Your downloads are in there too** (`/opt/hydra/downloads`) unless you chose another folder, so move them out before you delete it.
