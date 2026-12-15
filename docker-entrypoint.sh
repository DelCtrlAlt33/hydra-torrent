#!/bin/bash
# Container start: bring up WireGuard first if a config was provided, then run
# Hydra. With a config present Hydra never starts without the tunnel: any
# failure here stops the container instead of letting it download over the
# real connection.
#
# Config: the first *.conf in $HYDRA_BASE/wireguard (/data/wireguard), or the
# file named by HYDRA_WG_CONFIG. Any provider's WireGuard file works (PIA,
# Mullvad, Proton, AirVPN, your own server).
#
# Routing: the default route goes into the tunnel. The VPN server itself and
# your LAN (HYDRA_LAN_SUBNETS, default all private ranges) stay on the
# container's own network, so the web UI, Jackett and Plex stay reachable.
# The tunnel is set up with plain `ip`/`wg` rather than wg-quick, which needs
# a sysctl and iptables that a container usually does not have.
#
# User: root by default. PUID/PGID make Hydra run as that user instead: this
# script still starts as root, sets up the tunnel, gives that user the data
# folder, and then drops root for good. Starting the container as another user
# (docker run --user, compose user:) works too, without the built-in WireGuard,
# because only root can create the tunnel.
set -euo pipefail

log() { echo "[wireguard] $*"; }
die() { echo "[wireguard] ERROR: $*" >&2; exit 1; }

BASE="${HYDRA_BASE:-/data}"
uid="${PUID:-0}"; gid="${PGID:-$uid}"
[[ "$uid" =~ ^[0-9]+$ && "$gid" =~ ^[0-9]+$ ]] || { echo "[user] ERROR: PUID and PGID must be numbers, got '$uid' and '$gid'" >&2; exit 1; }
if [[ "$(id -u)" != 0 && ! -w "$BASE" ]]; then
  echo "[user] ERROR: the container runs as user $(id -u):$(id -g), which cannot write to $BASE. Give that user the folder on the host (chown $(id -u):$(id -g)), or start as root and set PUID and PGID, which does it for you." >&2
  exit 1
fi
# Create the folder the docs tell people to drop their .conf into, so it is
# there to find on a fresh install (Unraid: appdata/hydra-torrent/wireguard).
mkdir -p "$BASE/wireguard" 2>/dev/null || true
conf="${HYDRA_WG_CONFIG:-}"
if [[ -z "$conf" ]]; then
  for f in "$BASE"/wireguard/*.conf; do
    if [[ -f "$f" ]]; then conf="$f"; break; fi
  done
fi

if [[ -n "$conf" ]]; then
  [[ -f "$conf" ]] || die "HYDRA_WG_CONFIG=$conf does not exist"
  log "using $conf"
  [[ "$(id -u)" == 0 ]] || die "only root can create the tunnel, and this container runs as user $(id -u). Remove the user setting and set PUID and PGID instead: Hydra then runs as that user once the tunnel is up."

  # Values from the [Interface] section, comma lists flattened.
  iface_values() {
    awk -v want="$1" '
      /^[[:space:]]*\[/ { section = tolower($0) }
      section ~ /\[interface\]/ {
        line = $0; sub(/#.*/, "", line)
        split(line, kv, "=")
        key = tolower(kv[1]); gsub(/[[:space:]]/, "", key)
        if (key == want) { sub(/^[^=]*=/, "", line); gsub(/[[:space:]]/, "", line); n = split(line, v, ","); for (i = 1; i <= n; i++) if (v[i] != "") print v[i] }
      }' "$conf"
  }
  peer_values() {
    awk -v want="$1" '
      /^[[:space:]]*\[/ { section = tolower($0) }
      section ~ /\[peer\]/ {
        line = $0; sub(/#.*/, "", line)
        split(line, kv, "=")
        key = tolower(kv[1]); gsub(/[[:space:]]/, "", key)
        if (key == want) { sub(/^[^=]*=/, "", line); gsub(/[[:space:]]/, "", line); n = split(line, v, ","); for (i = 1; i <= n; i++) if (v[i] != "") print v[i] }
      }' "$conf"
  }

  mapfile -t addresses < <(iface_values address)
  mapfile -t dns_entries < <(iface_values dns)
  mtu="$(iface_values mtu | head -n1)"
  mapfile -t allowed < <(peer_values allowedips)
  endpoint="$(peer_values endpoint | head -n1)"
  [[ ${#addresses[@]} -gt 0 ]] || die "no Address in [Interface] of $conf"
  [[ -n "$endpoint" ]] || die "no Endpoint in [Peer] of $conf"

  has_v6=0
  if [[ -f /proc/net/if_inet6 && "$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null || echo 1)" == "0" ]]; then
    has_v6=1
  fi

  gw="$(ip -4 route show default | awk '{print $3; exit}')"
  dev="$(ip -4 route show default | awk '{print $5; exit}')"
  [[ -n "$gw" && -n "$dev" ]] || die "the container has no default route to reach the VPN server"

  # Endpoint host (or [v6]) and port; resolve a hostname before the tunnel
  # takes the default route.
  ep_host="${endpoint%:*}"; ep_port="${endpoint##*:}"
  ep_host="${ep_host#[}"; ep_host="${ep_host%]}"
  if [[ "$ep_host" =~ ^[0-9.]+$ ]]; then
    ep_ip="$ep_host"
  elif [[ "$ep_host" == *:* ]]; then
    die "the Endpoint is an IPv6 address; use the provider's IPv4 endpoint"
  else
    ep_ip="$(getent ahostsv4 "$ep_host" | awk '{print $1; exit}' || true)"
    [[ -n "$ep_ip" ]] || die "cannot resolve the Endpoint host $ep_host"
  fi

  # wg setconf only takes the keys wg understands, so strip the wg-quick
  # extras (Address, DNS, MTU, Table, Pre/PostUp...) and pin the endpoint to
  # the resolved address.
  mkdir -p /run/hydra-wg && chmod 700 /run/hydra-wg
  awk -v ep="$ep_ip:$ep_port" '
    /^[[:space:]]*\[/ { print; next }
    {
      line = $0; split(line, kv, "=")
      key = tolower(kv[1]); gsub(/[[:space:]]/, "", key)
      if (key == "address" || key == "dns" || key == "mtu" || key == "table" || key == "saveconfig" ||
          key == "preup" || key == "postup" || key == "predown" || key == "postdown") next
      if (key == "endpoint") { print "Endpoint = " ep; next }
      print
    }' "$conf" > /run/hydra-wg/wg0.conf

  ip link del wg0 2>/dev/null || true
  ip link add wg0 type wireguard 2>/dev/null || die "cannot create a WireGuard interface. Give the container the NET_ADMIN capability (docker run --cap-add=NET_ADMIN; Unraid: Extra Parameters), on a host whose kernel has WireGuard (Linux 5.6 or newer)."
  wg setconf wg0 /run/hydra-wg/wg0.conf || die "WireGuard rejected the keys in $conf"

  v4_addr=""
  for a in "${addresses[@]}"; do
    if [[ "$a" == *:* ]]; then
      if [[ $has_v6 == 1 ]]; then ip -6 address add "$a" dev wg0; fi
    else
      [[ "$a" == */* ]] || a="$a/32"
      ip -4 address add "$a" dev wg0
      v4_addr="${v4_addr:-${a%/*}}"
    fi
  done
  [[ -n "$v4_addr" ]] || die "no IPv4 Address in $conf"
  ip link set mtu "${mtu:-1420}" up dev wg0

  # The VPN server and the LAN keep using the container's own network.
  ip -4 route replace "$ep_ip/32" via "$gw" dev "$dev"
  IFS=',' read -ra lan <<< "${HYDRA_LAN_SUBNETS:-10.0.0.0/8,172.16.0.0/12,192.168.0.0/16}"
  for net in "${lan[@]}"; do
    net="${net// /}"
    [[ -n "$net" ]] && ip -4 route replace "$net" via "$gw" dev "$dev"
  done

  # Everything the peer covers goes into the tunnel; a full tunnel replaces
  # the default route.
  v6_routed=0
  for net in "${allowed[@]}"; do
    if [[ "$net" == *:* ]]; then
      [[ $has_v6 == 1 ]] || continue
      if [[ "$net" == "::/0" ]]; then ip -6 route replace default dev wg0; else ip -6 route replace "$net" dev wg0; fi
      v6_routed=1
    elif [[ "$net" == "0.0.0.0/0" ]]; then
      ip -4 route replace default dev wg0
    else
      ip -4 route replace "$net" dev wg0
    fi
  done
  # IPv6 the tunnel does not carry would bypass it: block it instead.
  if [[ $has_v6 == 1 && $v6_routed == 0 ]]; then
    ip -6 route replace unreachable default 2>/dev/null || true
  fi

  # DNS through the tunnel too, unless asked to keep Docker's resolver (needed
  # to reach other containers by name, e.g. http://jackett:9117).
  dns_ips=()
  for d in "${dns_entries[@]}"; do
    if [[ "$d" =~ ^[0-9.]+$ ]]; then dns_ips+=("$d"); fi
  done
  if [[ ${#dns_ips[@]} -gt 0 && "${HYDRA_WG_DNS:-vpn}" != "docker" ]]; then
    for d in "${dns_ips[@]}"; do ip -4 route replace "$d/32" dev wg0; done
    { for d in "${dns_ips[@]}"; do echo "nameserver $d"; done; } > /etc/resolv.conf \
      || log "could not write /etc/resolv.conf; DNS stays on Docker's resolver"
    log "DNS: ${dns_ips[*]} (through the tunnel)"
  fi

  # WireGuard only handshakes once something is sent: send one connection
  # attempt, then wait for the handshake.
  (timeout 4 bash -c 'echo > /dev/tcp/1.1.1.1/443' 2>/dev/null || true) &
  ok=0
  for _ in $(seq 1 20); do
    hs="$(wg show wg0 latest-handshakes | awk '{print $2; exit}')"
    if [[ -n "$hs" && "$hs" != "0" ]]; then ok=1; break; fi
    sleep 0.5
  done
  if [[ $ok == 1 ]]; then
    log "tunnel up: $v4_addr via $ep_ip:$ep_port"
  else
    log "WARNING: no handshake with $ep_ip:$ep_port yet. Hydra starts with the kill switch on and will not download until the tunnel works. Check the keys and that the server is reachable."
  fi

  export HYDRA_VPN_REQUIRED=1
fi

if [[ "$(id -u)" != 0 || "$uid" == 0 ]]; then
  exec python3 hydra_daemon.py
fi

# Only what is not that user's yet, so it costs nothing after the first start.
# Library folders (/movies, /tv) are left alone: they are not Hydra's to change.
find "$BASE" \( ! -uid "$uid" -o ! -gid "$gid" \) -exec chown -h "$uid:$gid" {} + \
  || echo "[user] WARNING: could not give $uid:$gid everything in $BASE" >&2
echo "[user] running as $uid:$gid"
drop=(setpriv --reuid "$uid" --regid "$gid" --clear-groups --no-new-privs)
setpriv "${drop[@]:1}" test -w "$BASE" \
  || { echo "[user] ERROR: user $uid:$gid cannot write to $BASE" >&2; exit 1; }
if [[ -n "$conf" ]]; then
  # Reading the tunnel's last handshake, which is how Hydra notices a dead
  # tunnel, needs this one capability.
  drop+=(--inh-caps +net_admin --ambient-caps +net_admin)
fi
export HOME="$BASE"
exec "${drop[@]}" python3 hydra_daemon.py
