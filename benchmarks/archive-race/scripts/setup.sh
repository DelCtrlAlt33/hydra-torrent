#!/bin/bash
# Fresh Hydra, qBittorrent and Transmission in Docker, each on its own network.
#   bash setup.sh WORKDIR "IP IP ..."
# The addresses are blocked for all three, so no client can get data from the
# author's own Hydra or from another client through the home address.
set -e
W=$1; mkdir -p $W; cd $W
for ip in $2; do for d in -d -s; do iptables -C DOCKER-USER $d $ip -j DROP 2>/dev/null || iptables -I DOCKER-USER $d $ip -j DROP; done; done
for n in hydra qb tr; do docker network inspect race_$n >/dev/null 2>&1 || docker network create race_$n >/dev/null; done
mkdir -p hydra qb/config/qBittorrent qb/downloads tr/config tr/downloads
# Defaults, apart from the login and no limit on how many torrents run at once.
cat > qb/config/qBittorrent/qBittorrent.conf <<'Q'
[LegalNotice]
Accepted=true

[BitTorrent]
Session\DefaultSavePath=/downloads
Session\Port=16881
Session\QueueingSystemEnabled=false

[Preferences]
WebUI\AuthSubnetWhitelistEnabled=true
WebUI\AuthSubnetWhitelist=0.0.0.0/0
WebUI\LocalHostAuth=false
WebUI\HostHeaderValidation=false
WebUI\CSRFProtection=false
WebUI\Port=8080
Q
docker run -d --name race-hydra --network race_hydra -p 127.0.0.1:18765:8765 -p 16001:6001 -p 16001:6001/udp \
  -v $W/hydra:/data -e TZ=UTC ghcr.io/delctrlalt33/hydra-torrent:1.5.1 >/dev/null
docker run -d --name race-qb --network race_qb -p 127.0.0.1:18080:8080 -p 16881:16881 -p 16881:16881/udp \
  -v $W/qb/config:/config -v $W/qb/downloads:/downloads \
  -e PUID=0 -e PGID=0 -e TZ=UTC -e WEBUI_PORT=8080 -e TORRENTING_PORT=16881 lscr.io/linuxserver/qbittorrent:latest >/dev/null
docker run -d --name race-tr --network race_tr -p 127.0.0.1:19091:9091 -p 51413:51413 -p 51413:51413/udp \
  -v $W/tr/config:/config -v $W/tr/downloads:/downloads \
  -e PUID=0 -e PGID=0 -e TZ=UTC lscr.io/linuxserver/transmission:latest >/dev/null
sleep 30
docker ps --format '{{.Names}} {{.Image}} {{.Status}}'
