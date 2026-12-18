import os
import socket
import subprocess
import sys
import threading
import time
import logging

import psutil

logger = logging.getLogger('hydra_torrent')

# Interface name fragments covering all major VPN clients.
# Checked as substrings (case-insensitive) against the adapter name.
_VPN_PATTERNS = [
    # WireGuard (generic)
    'wg',
    # PIA
    'wgpia', 'pia',
    # NordVPN (NordLynx = WireGuard, OpenVPN uses TAP)
    'nordlynx', 'nord',
    # OpenVPN / generic TAP-TUN adapters
    'tun', 'tap', 'ovpn', 'openvpn',
    # Mullvad
    'mullvad',
    # ProtonVPN
    'proton', 'pvpn',
    # ExpressVPN
    'expressvpn', 'xvpn',
    # Tailscale is deliberately NOT here. It is a mesh network: without an
    # exit node it has no route to the internet, so binding torrents to its
    # 100.x address left them with zero peers (and the kill switch armed
    # itself on it). Interface name alone cannot tell an exit-node setup from
    # a plain mesh one, so the safe failure is to not treat it as a VPN.
    # Cisco AnyConnect
    'anyconnect',
    # Generic catch-all
    'vpn',
]

# Adapters that match the patterns above but are NOT VPNs - excluded.
_VPN_EXCLUDE = [
    'vmware', 'virtualbox', 'vbox', 'hyper-v', 'loopback', 'bluetooth',
]


def _configured_ignores():
    """Interface-name fragments the user wants ignored, from hydra_config.json
    ("vpn_ignore_interfaces": a list, or a comma-separated string). For a
    LAN-only tunnel (e.g. a WireGuard link to your home network) whose name
    matches a VPN pattern but which does not route to the internet.
    Never raises: a config problem must not break VPN detection."""
    try:
        from config import load_config
        raw = load_config().get('vpn_ignore_interfaces', [])
    except Exception:
        return []
    if isinstance(raw, str):
        raw = raw.split(',')
    if not isinstance(raw, (list, tuple)):
        return []
    return [s.strip().lower() for s in raw if isinstance(s, str) and s.strip()]


_WG_HANDSHAKE_MAX_AGE = 180  # seconds - tunnel considered dead beyond this

_warned_cannot_verify = set()   # interfaces already warned about, to log once


def _warn_cannot_verify(iface_name):
    if iface_name in _warned_cannot_verify:
        return
    _warned_cannot_verify.add(iface_name)
    logger.warning(
        f"Cannot read the WireGuard handshake time for {iface_name}: 'wg show' needs root and "
        f"this user may not run it through sudo. Treating the tunnel as up. To let Hydra notice "
        f"a tunnel that has silently died, re-run install.sh or see docs/vpn.md."
    )



def _wg_handshake_ok(iface_name):
    """
    Returns True if a WireGuard interface has a live peer handshake.
    A handshake timestamp of 0 means never connected; anything older than
    _WG_HANDSHAKE_MAX_AGE seconds means the tunnel has silently died.
    Falls back to True on any error so non-wg interfaces aren't affected.
    Tries sudo if the direct call is denied (service may lack CAP_NET_ADMIN)
    - Linux only. If sudo itself refuses (no rule for this user: the usual
    state of a fresh install, since nothing but install.sh creates one), that
    is "can't verify" too, not "tunnel is dead": answering False there made a
    perfectly good WireGuard VPN look permanently disconnected, so with the
    kill switch on nothing ever downloaded. Nothing can leak either way,
    because the session is bound to the tunnel's own address.
    WireGuard-for-Windows restricts `wg show` to an elevated
    process instead, and Windows offers no reasonable non-interactive way
    to escalate (its own `sudo` is disabled by default, and even enabled
    it would block on a UAC prompt) - so on Windows, a denied query means
    "can't verify," not "tunnel is dead." Getting this wrong was a real,
    live bug: it made the kill switch treat every genuinely-connected
    Windows WireGuard tunnel as disconnected.
    """
    def _run(cmd):
        # On Windows, spawning a console-subsystem program (wg.exe) from a
        # windowed/no-console app briefly flashes a new console window for
        # the child unless CREATE_NO_WINDOW is set. This runs on every
        # VPNGuard poll (every 2s on Windows) whenever a wg-pattern
        # interface is present - without this flag it's a visible flicker
        # every couple of seconds, not a one-off.
        kwargs = {}
        if os.name == 'nt':
            # getattr, not a direct attribute access: CREATE_NO_WINDOW only
            # exists in the subprocess module's namespace on real Windows,
            # so a test (or any other code) that merely monkeypatches
            # os.name to simulate Windows on a Linux/Mac interpreter would
            # otherwise hit a raw AttributeError here.
            kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5, **kwargs)

    try:
        result = _run(['wg', 'show', iface_name, 'latest-handshakes'])
        if result.returncode != 0:
            if os.name == 'nt':
                return True  # can't elevate non-interactively - trust the OS-level "up" check
            # -n: never prompt. Without a matching sudoers rule this fails at
            # once instead of waiting on a password nobody can type.
            result = _run(['sudo', '-n', 'wg', 'show', iface_name, 'latest-handshakes'])
            if result.returncode != 0 and (result.stderr or '').lstrip().startswith('sudo:'):
                _warn_cannot_verify(iface_name)
                return True
        if result.returncode != 0:
            return False
        now = time.time()
        for line in result.stdout.strip().splitlines():
            parts = line.split()
            if len(parts) >= 2:
                ts = int(parts[1])
                if ts > 0 and (now - ts) <= _WG_HANDSHAKE_MAX_AGE:
                    return True
        return False
    except FileNotFoundError:
        return True  # wg binary not available (Windows client), skip check
    except Exception:
        return True  # can't verify, assume ok


# ---------------------------------------------------------------------------
# macOS
# ---------------------------------------------------------------------------
# Every VPN app's tunnel there is called utunN (or ipsecN), and so are a few of
# the system's own, so the name says nothing. What counts is where the Mac would
# send traffic for the internet right now: if that is a tunnel, the VPN is up.
# It also tells a VPN from a mesh network such as Tailscale (no exit node), which
# has a utun too but doesn't carry internet traffic.

_MAC = sys.platform == 'darwin'
# Not ppp: that can be an ordinary broadband connection.
_MAC_TUNNELS = ('utun', 'ipsec', 'tun', 'tap')
# One in each half of the address space: VPNs often route the two separately.
_MAC_PROBES = ('1.1.1.1', '198.41.0.4')


def _mac_source_ip(dest):
    """The address this Mac would use to reach dest. Connecting a UDP socket only
    looks the route up: nothing is sent."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((dest, 53))
        return s.getsockname()[0]
    except OSError:
        return None                      # no route at all
    finally:
        s.close()


def _detect_vpn_mac():
    sources = {_mac_source_ip(dest) for dest in _MAC_PROBES}
    if len(sources) != 1 or None in sources:
        return None, None                # offline, or only half of it is tunnelled
    ip = sources.pop()
    stats = psutil.net_if_stats()
    ignored = _configured_ignores()
    for name, addresses in psutil.net_if_addrs().items():
        if not any(a.family == socket.AF_INET and a.address == ip for a in addresses):
            continue
        lower = name.lower()
        if (lower.startswith(_MAC_TUNNELS) and not any(i in lower for i in ignored)
                and (name not in stats or stats[name].isup)):
            return name, ip
    return None, None


def _mac_notify_thread(wake_event, stop_event):
    """Wakes the monitor when macOS changes a route, an address or an interface,
    which it announces on a routing socket. Without it the poll still works."""
    changes = {0x1, 0x2, 0x3, 0xc, 0xd, 0xe}    # RTM_ADD DELETE CHANGE NEWADDR DELADDR IFINFO
    try:
        s = socket.socket(socket.AF_ROUTE, socket.SOCK_RAW, 0)
        s.settimeout(1.0)
    except (OSError, AttributeError) as e:
        logger.warning(f"No route notices from macOS ({e}) - polling only")
        return
    try:
        while not stop_event.is_set():
            try:
                msg = s.recv(2048)
            except socket.timeout:
                continue
            except OSError:
                time.sleep(0.5)          # e.g. it overflowed: the next read is fine
                wake_event.set()
                continue
            if len(msg) > 3 and msg[3] in changes:
                wake_event.set()
    finally:
        s.close()


def detect_vpn_interface():
    """
    Find any active VPN interface.
    Works with PIA, NordVPN, ExpressVPN, Mullvad, ProtonVPN, OpenVPN,
    WireGuard, Cisco AnyConnect, and any adapter whose name contains a
    known VPN keyword. Adapters listed in hydra_config.json's
    "vpn_ignore_interfaces" are skipped.

    For WireGuard interfaces, also verifies that at least one peer has
    completed a handshake within the last 3 minutes - a stale wg interface
    that looks "up" but has a dead tunnel is treated as disconnected.

    Returns (interface_name, ip_address) or (None, None).
    """
    try:
        if _MAC:
            return _detect_vpn_mac()
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
        excludes = _VPN_EXCLUDE + _configured_ignores()

        for iface_name, addr_list in addrs.items():
            iface_lower = iface_name.lower()

            # Must match a VPN pattern
            if not any(pat in iface_lower for pat in _VPN_PATTERNS):
                continue

            # Must NOT be a known non-VPN virtual adapter, or one the user
            # told us to ignore
            if any(ex in iface_lower for ex in excludes):
                continue

            # Interface must be up
            if iface_name in stats and not stats[iface_name].isup:
                continue

            # For WireGuard interfaces, verify the tunnel is actually alive
            if 'wg' in iface_lower and not _wg_handshake_ok(iface_name):
                logger.warning(
                    f"WireGuard interface {iface_name} is up but tunnel is dead "
                    f"(no handshake in {_WG_HANDSHAKE_MAX_AGE}s) - treating as disconnected"
                )
                continue

            # Find the IPv4 address
            for addr in addr_list:
                if addr.family == socket.AF_INET and addr.address:
                    return iface_name, addr.address
    except Exception as e:
        logger.error(f"VPN detection error: {e}")

    return None, None


# Backward-compat alias
detect_pia_interface = detect_vpn_interface


class VPNRequiredError(RuntimeError):
    """A fetch was refused because it would have left over the real connection."""


def _is_local_address(ip: str) -> bool:
    import ipaddress
    try:
        a = ipaddress.ip_address(ip.split('%')[0])
    except ValueError:
        return False
    return a.is_private or a.is_loopback or a.is_link_local


def link_route(resolved_ips, vpn_ip, kill_switch):
    """How to fetch a URL whose host resolves to resolved_ips.

    'direct': the host is on this machine or the LAN (Jackett, usually). The
              tunnel can't reach the LAN, and nothing leaves home anyway.
    'vpn':    a public host and the VPN is up: bind the request to the VPN IP.
    'refuse': a public host, no VPN, kill switch on. Fetching anyway would
              show the host your real IP, which is what the kill switch is for.
    'direct' is also the answer for a public host with no VPN and the kill
    switch off: the user has chosen to run without a VPN.
    """
    ips = [ip for ip in (resolved_ips or []) if ip]
    if ips and all(_is_local_address(ip) for ip in ips):
        return 'direct'
    if vpn_ip:
        return 'vpn'
    return 'refuse' if kill_switch else 'direct'


def link_session(url, vpn_ip, kill_switch):
    """A requests session for fetching url without leaking the real IP.

    Used for .torrent links. Before this, they were fetched with a plain
    requests.get, which follows the default route, not the VPN (the VPN's
    policy routing only covers traffic sent FROM the VPN address). Measured
    2026-11-22 on LXC 108: adding a torrent by URL fetched it over the home
    connection's real IPv6 address, VPN up or down.
    """
    import socket
    from urllib.parse import urlparse
    import requests
    from requests.adapters import HTTPAdapter

    host = urlparse(url).hostname or ''
    try:
        ips = [info[4][0] for info in socket.getaddrinfo(host, None)]
    except OSError:
        ips = []
    route = link_route(ips, vpn_ip, kill_switch)
    if route == 'refuse':
        raise VPNRequiredError(
            f"VPN is down and the kill switch is on - not fetching {host} over your real connection")
    session = requests.Session()
    if route == 'vpn':
        class _Bound(HTTPAdapter):
            def init_poolmanager(self, *args, **kwargs):
                # Binding to the (IPv4) VPN address also rules out IPv6:
                # an AF_INET6 socket can't bind it, so only IPv4 is tried.
                kwargs['source_address'] = (vpn_ip, 0)
                super().init_poolmanager(*args, **kwargs)
        adapter = _Bound()
        session.mount('https://', adapter)
        session.mount('http://', adapter)
    return session


def get_public_ip(timeout=5, source_ip=None):
    """
    Fetch the current public IP as seen by the internet.
    If source_ip is given, bind the outgoing request to that address so the
    request exits through the VPN interface rather than the default route.
    Tries two services for reliability. Returns an IP string or None.
    """
    import requests
    from requests.adapters import HTTPAdapter

    class SourceIPAdapter(HTTPAdapter):
        def __init__(self, source_address, **kwargs):
            self._source_address = source_address
            super().__init__(**kwargs)

        def init_poolmanager(self, *args, **kwargs):
            kwargs['source_address'] = (self._source_address, 0)
            super().init_poolmanager(*args, **kwargs)

    session = requests.Session()
    if source_ip:
        adapter = SourceIPAdapter(source_ip)
        session.mount('https://', adapter)
        session.mount('http://', adapter)

    for url in ('https://api.ipify.org', 'https://icanhazip.com'):
        try:
            resp = session.get(url, timeout=timeout)
            ip = resp.text.strip()
            if ip:
                return ip
        except Exception:
            continue
    return None


def _win_notify_thread(wake_event, stop_event):
    """
    Windows-only daemon thread.

    Calls NotifyAddrChange() in a loop - each call blocks until Windows
    detects any IP address change (interface up/down, DHCP renewal, VPN
    connect/disconnect).  Sets wake_event immediately so the monitor loop
    fires within milliseconds instead of waiting for the next poll cycle.

    Falls back silently if the Win32 API is unavailable.

    IMPORTANT: when WaitForSingleObject times out we MUST call
    CancelIPChangeNotify before the overlapped struct goes out of scope.
    If we don't, the kernel holds a dangling pointer to the freed ctypes
    struct and writes completion data to it when the next IP change occurs,
    causing a crash/access violation.
    """
    try:
        import ctypes
        import ctypes.wintypes as wt

        kernel32  = ctypes.WinDLL('kernel32',  use_last_error=True)
        iphlpapi  = ctypes.WinDLL('iphlpapi',  use_last_error=True)

        class OVERLAPPED(ctypes.Structure):
            _fields_ = [
                ('Internal',     ctypes.c_ulong),
                ('InternalHigh', ctypes.c_ulong),
                ('Offset',       wt.DWORD),
                ('OffsetHigh',   wt.DWORD),
                ('hEvent',       wt.HANDLE),
            ]

        WAIT_OBJECT_0    = 0x00000000

        while not stop_event.is_set():
            # Fresh auto-reset event for each notification cycle
            h_event = kernel32.CreateEventW(None, False, False, None)
            if not h_event:
                time.sleep(1)
                continue

            overlapped        = OVERLAPPED()
            overlapped.hEvent = h_event
            handle            = wt.HANDLE()

            # Arms an async notification - returns ERROR_IO_PENDING (997)
            iphlpapi.NotifyAddrChange(ctypes.byref(handle), ctypes.byref(overlapped))

            # Use a 30 s timeout so the loop can respond to stop_event without
            # timing out on every normal network change.
            wait_result = kernel32.WaitForSingleObject(h_event, 30000)

            if wait_result != WAIT_OBJECT_0:
                # Timed out (or error) - the kernel still has a pointer to
                # `overlapped`.  Cancel the pending IO BEFORE this local
                # variable goes out of scope, otherwise we get a crash when
                # the next network event fires.
                iphlpapi.CancelIPChangeNotify(ctypes.byref(overlapped))

            kernel32.CloseHandle(h_event)

            if stop_event.is_set():
                break

            if wait_result == WAIT_OBJECT_0:
                # Windows just told us an IP address changed - wake the monitor NOW
                wake_event.set()

    except Exception as e:
        logger.warning(f"Win32 NotifyAddrChange unavailable, relying on polling: {e}")


class VPNGuard:
    """
    Monitors VPN connectivity and fires a callback when status changes.

    On Windows, detection is near-instant (<100 ms) via NotifyAddrChange().
    A 2-second polling loop runs as a fallback on all platforms.
    """

    def __init__(self, check_interval=None):
        if check_interval is None:
            # Windows: Win32 NotifyAddrChange fires instantly, 2s is just a safety fallback.
            # Linux: pure polling - 30s is sufficient for a kill switch and avoids
            # flooding journald with sudo PAM entries (~90 writes/min at 2s).
            # macOS: route notices, with 2s as the fallback. Looking up a route is cheap.
            check_interval = 2 if os.name == 'nt' or _MAC else 30
        self.check_interval = check_interval
        self._callback      = None
        self._thread        = None
        self._stop          = threading.Event()
        self._wake          = threading.Event()   # set by Win32 notify thread
        self._last_connected = None
        self._last_ip        = None
        self._last_iface     = None

    def get_status(self):
        """Returns (is_connected: bool, iface_name: str | None, ip: str | None)"""
        iface, ip = detect_vpn_interface()
        return (iface is not None), iface, ip

    def cached_status(self):
        """The status the monitor last saw, without detecting again.

        Detection lists every adapter and, with a WireGuard adapter, runs
        `wg show`. /status is polled every 5 seconds by each open window, on
        top of the monitor's own polling. The monitor's answer is also the
        one the kill switch acts on. Before start() this detects directly.
        """
        if self._last_connected is None:
            return self.get_status()
        return bool(self._last_connected), self._last_iface, self._last_ip

    def is_connected(self):
        iface, _ = detect_vpn_interface()
        return iface is not None

    def start(self, on_change_callback):
        """
        Start background monitoring.
        on_change_callback(is_connected, iface, ip) fires on every status change.
        """
        self._callback = on_change_callback
        connected, iface, ip = self.get_status()
        self._last_connected = connected
        self._last_ip = ip if connected else None
        self._last_iface = iface if connected else None
        self._stop.clear()
        self._wake.clear()

        # Windows: instant notification thread
        if os.name == 'nt':
            threading.Thread(
                target=_win_notify_thread,
                args=(self._wake, self._stop),
                daemon=True,
                name="vpn-guard-notify",
            ).start()
        elif _MAC:
            threading.Thread(target=_mac_notify_thread, args=(self._wake, self._stop),
                             daemon=True, name="vpn-guard-notify").start()

        self._thread = threading.Thread(
            target=self._monitor_loop,
            daemon=True,
            name="vpn-guard",
        )
        self._thread.start()

        notify_mode = "Win32 NotifyAddrChange + " if os.name == 'nt' else "route notices + " if _MAC else ""
        logger.info(
            f"VPNGuard started - initial: {'connected' if connected else 'disconnected'} "
            f"({notify_mode}{self.check_interval}s fallback poll)"
        )

    def stop(self):
        self._stop.set()
        self._wake.set()   # unblock the waiting monitor loop immediately

    def _monitor_loop(self):
        while not self._stop.is_set():
            # Block until Win32 wakes us OR the fallback poll interval expires
            self._wake.wait(timeout=self.check_interval)
            self._wake.clear()

            if self._stop.is_set():
                break

            try:
                connected, iface, ip = self.get_status()
                # A change of address while still "connected" counts too. A VPN
                # that reconnects faster than the poll (30s on Linux) comes
                # back with a new tunnel address, and comparing only
                # connected/disconnected missed it: the session stayed bound to
                # an address that no longer existed, with zero peers, until
                # Hydra was restarted.
                ip_changed = connected and self._last_connected and ip != self._last_ip
                if connected != self._last_connected or ip_changed:
                    self._last_connected = connected
                    self._last_ip = ip if connected else None
                    self._last_iface = iface if connected else None
                    if self._callback:
                        try:
                            self._callback(connected, iface, ip)
                        except Exception as e:
                            logger.error(f"VPNGuard callback error: {e}")
                    logger.info(
                        f"VPN {'address changed' if ip_changed else 'status changed'}: "
                        f"{'connected (' + str(ip) + ')' if connected else 'DISCONNECTED'}"
                    )
            except Exception as e:
                logger.error(f"VPNGuard monitor error: {e}")
