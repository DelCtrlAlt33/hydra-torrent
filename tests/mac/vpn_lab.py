"""Does Hydra's kill switch hold on a real Mac?

A real WireGuard tunnel (wireguard-go, so a utun interface like every Mac VPN
app makes), Hydra downloading through it, and tcpdump on the real connection.
Then the VPN goes away in each of the ways it does in practice, and nothing of
Hydra's torrent traffic may appear on the real connection.

Changes routes, so only for a throwaway Mac (a CI machine). Needs sudo without
a password, wireguard-go, wireguard-tools and Go.
"""
import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

import psutil

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HERE = os.path.dirname(os.path.abspath(__file__))
VPN_IP, PORT, API = "10.66.0.2", 6001, "http://127.0.0.1:8765"
WORK = tempfile.mkdtemp(prefix="hydra-lab-")
results, t0 = [], time.time()


def say(*a):
    print(f"[{time.time() - t0:6.1f}]", *a, flush=True)


def sh(cmd, check=True):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f"{cmd}\n{r.stdout}{r.stderr}")
    return r.stdout.strip()


def check(ok, what):
    results.append((bool(ok), what))
    say("ok  " if ok else "FAIL", what)
    return ok


def until(cond, timeout):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if cond():
                return True
        except Exception:
            pass
        time.sleep(0.1)
    return False


# ---- the tunnel --------------------------------------------------------------

def clean_up():
    """Whatever state things are in, this Mac gets its internet back."""
    for net in ("0.0.0.0/1", "128.0.0.0/1", "10.66.0.1/32"):
        sh(f"sudo route -q -n delete -inet {net}", check=False)
    sh("sudo pkill wireguard-go; sudo pkill tcpdump; pkill wgserver", check=False)


def watchdog(seconds):
    """A CI machine that loses its internet can't even report that it failed."""
    def bite():
        print("\n!!! took too long", flush=True)
        clean_up()
        os._exit(2)
    t = threading.Timer(seconds, bite)
    t.daemon = True
    t.start()


class Tunnel:
    def __init__(self, server_exe, payload):
        self.exe, self.payload, self.iface = server_exe, payload, None
        self.keys = {}
        for who in ("client", "server"):
            priv = sh("wg genkey")
            self.keys[who] = (priv, sh(f"echo {priv} | wg pubkey"))
        self.server = None

    def up(self, default_route=True):
        hexed = lambda k: base64.b64decode(k).hex()
        self.server = subprocess.Popen(
            [self.exe, hexed(self.keys["server"][0]), hexed(self.keys["client"][1]), "51999", self.payload, "1500000"],
            stdout=subprocess.PIPE, text=True)
        assert self.server.stdout.readline().strip() == "ready", "the test server did not start"
        name = os.path.join(WORK, "utun-name")
        sh(f"sudo rm -f {name}; sudo WG_TUN_NAME_FILE={name} wireguard-go utun")
        self.iface = sh(f"sudo cat {name}")
        conf = os.path.join(WORK, "wg.conf")
        with open(conf, "w") as f:
            f.write(f"[Interface]\nPrivateKey={self.keys['client'][0]}\n[Peer]\nPublicKey={self.keys['server'][1]}\n"
                    "Endpoint=127.0.0.1:51999\nAllowedIPs=0.0.0.0/0\nPersistentKeepalive=5\n")
        sh(f"sudo wg setconf {self.iface} {conf}")
        sh(f"sudo ifconfig {self.iface} inet {VPN_IP} {VPN_IP} mtu 1420 up")
        sh(f"sudo route -q -n add -inet 10.66.0.1/32 -interface {self.iface}")
        if default_route:
            self.routes("add")
        return self.iface

    def routes(self, what):
        # 0/1 and 128/1, as wg-quick and the VPN apps do it.
        for net in ("0.0.0.0/1", "128.0.0.0/1"):
            sh(f"sudo route -q -n {what} -inet {net} -interface {self.iface}")

    def down(self):
        """The app disconnects: the interface, its address and routes all go."""
        sh(f"sudo rm -f /var/run/wireguard/{self.iface}.sock", check=False)
        until(lambda: self.iface not in psutil.net_if_addrs(), 10)
        sh("sudo pkill wireguard-go", check=False)
        sh(f"sudo route -q -n delete -inet 10.66.0.1/32", check=False)
        if self.server:
            self.server.kill()


# ---- Hydra -------------------------------------------------------------------

class Hydra:
    def __init__(self, name, **config):
        self.base = os.path.join(WORK, name)
        os.makedirs(self.base)
        with open(os.path.join(self.base, "hydra_config.json"), "w") as f:
            json.dump({"daemon_host": "127.0.0.1", "daemon_port": 8765, "daemon_use_ssl": False,
                       "daemon_api_key": "lab", "peer_port": PORT, **config}, f)
        env = dict(os.environ, HYDRA_BASE=self.base)
        self.out = open(os.path.join(self.base, "out.txt"), "w")
        self.p = subprocess.Popen([sys.executable, "hydra_daemon.py"], cwd=ROOT, env=env, stdout=self.out, stderr=self.out)
        if not until(lambda: self.get("/status"), 60):
            print(open(self.out.name).read()[-3000:])
            raise RuntimeError("Hydra did not start")

    def get(self, path):
        r = urllib.request.Request(API + path, headers={"X-API-Key": "lab"})
        return json.load(urllib.request.urlopen(r, timeout=5))

    def add(self, torrent):
        data = open(torrent, "rb").read()
        body = (b'--X\r\nContent-Disposition: form-data; name="file"; filename="t.torrent"\r\n\r\n' + data + b"\r\n--X--\r\n")
        r = urllib.request.Request(API + "/transfers/file", data=body, method="POST",
                                   headers={"X-API-Key": "lab", "Content-Type": "multipart/form-data; boundary=X"})
        urllib.request.urlopen(r, timeout=10)

    def vpn(self):
        return self.get("/status")["vpn"]

    def transfer(self):
        t = self.get("/transfers")
        return t[0] if t else {}

    def sockets(self):
        """Local addresses of its torrent sockets (not its own web page)."""
        seen = set()
        for c in psutil.Process(self.p.pid).net_connections(kind="inet"):
            if c.laddr and c.laddr.port != 8765 and not (c.raddr and c.raddr.port == 443):
                seen.add(c.laddr.ip)
        return seen

    def log(self, n=12):
        with open(os.path.join(self.base, "hydra.log")) as f:
            return "".join(f.readlines()[-n:])

    def stop(self):
        self.p.terminate()
        try:
            self.p.wait(15)
        except subprocess.TimeoutExpired:
            self.p.kill()
        self.out.close()


class Sniffer:
    """Anything of Hydra's torrent engine on the real connection: from its
    port, carrying the VPN's address, or to the trackers and web seeds that only
    the test torrent knows. It sends itself a packet at both ends of a
    measurement, because a sniffer that sees nothing might just be broken."""

    SELF = "203.0.113.200"

    def __init__(self, iface):
        self.lines = []
        self.p = subprocess.Popen(
            ["sudo", "tcpdump", "-l", "-n", "-tt", "-i", iface, f"(src host {VPN_IP}) or (src port {PORT}) or (dst net 203.0.113.0/24)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        say("sniffer:", self.p.stderr.readline().strip())
        threading.Thread(target=self.p.stderr.read, daemon=True).start()
        threading.Thread(target=self._read, daemon=True).start()
        assert until(lambda: self._ping() or self._pings(), 10), "the sniffer sees nothing"

    def _ping(self):
        # main() gave this address a route of its own, so it skips the VPN.
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.sendto(b"lab", (self.SELF, 9))
        s.close()
        time.sleep(0.3)

    def _pings(self):
        return sum(self.SELF in x for x in self.lines)

    def _read(self):
        for line in self.p.stdout:
            self.lines.append(line.strip())

    def since(self, when):
        """Its packets since then. Fails if the sniffer stopped working."""
        had = self._pings()
        assert until(lambda: self._ping() or self._pings() > had, 10), "the sniffer went blind"
        return [x for x in list(self.lines) if x[:1].isdigit() and float(x.split()[0]) >= when and self.SELF not in x]

    def stop(self):
        time.sleep(1)
        sh("sudo pkill tcpdump", check=False)


def make_torrent(payload):
    import libtorrent as lt
    fs = lt.file_storage()
    fs.add_file(os.path.basename(payload), os.path.getsize(payload))
    c = lt.create_torrent(fs, flags=lt.create_torrent.v1_only)
    c.add_url_seed("http://10.66.0.1/" + os.path.basename(payload))
    # Reasons to talk to the internet, by address so that no DNS is needed.
    # 203.0.113.0/24 is reserved for documentation: nobody is there.
    for n in range(10, 16):
        c.add_tracker(f"udp://203.0.113.{n}:6969/announce", 2 * n)       # each its own tier, so all are tried
        c.add_tracker(f"http://203.0.113.{n}:8080/announce", 2 * n + 1)
        c.add_url_seed(f"http://203.0.113.{n}/" + os.path.basename(payload))
    lt.set_piece_hashes(c, os.path.dirname(payload))
    path = os.path.join(WORK, "lab.torrent")
    with open(path, "wb") as f:
        f.write(lt.bencode(c.generate()))
    return path


# ---- libtorrent by itself ----------------------------------------------------

def binding(real, server_exe, payload, torrent, to):
    """What if Hydra never noticed? The session stays bound as it was, and the
    route now leads to the real connection."""
    import libtorrent as lt
    tun = Tunnel(server_exe, payload)
    iface = tun.up()
    to = {"name": iface, "address": VPN_IP, "nothing": ""}[to]
    ses = lt.session({"listen_interfaces": f"{to or '0.0.0.0'}:{PORT}", "outgoing_interfaces": to, "enable_lsd": False,
                      "enable_upnp": False, "enable_natpmp": False, "announce_to_all_trackers": True,
                      "announce_to_all_tiers": True, "urlseed_wait_retry": 3})
    p = lt.add_torrent_params()
    p.ti = lt.torrent_info(torrent)
    p.save_path = os.path.join(WORK, "bind-" + (to or "nothing"))
    h = ses.add_torrent(p)
    got = until(lambda: h.status().total_done > 1_000_000, 30)
    sniff = Sniffer(real)
    when = time.time()
    tun.routes("delete")
    h.force_reannounce()
    time.sleep(20)
    leaked = sniff.since(when)
    say(f"info  bound to {to or 'nothing'}, downloads={got}, left running: {len(leaked)} packets on {real}")
    for x in leaked[:4]:
        say("   ", x)
    sniff.stop()
    ses.pause()
    del h, ses
    tun.down()
    return got, len(leaked)


# ---- the scenarios -----------------------------------------------------------

def downloading(h, torrent):
    h.add(torrent)
    return until(lambda: h.transfer().get("downloaded", 0) > 2_000_000 or h.transfer().get("progress", 0) > 1, 60)


def scenario(title, real, server_exe, payload, torrent, break_it, mend=None, config=None, expect_leak=False):
    print(f"\n=== {title}", flush=True)
    tun, h, sniff = Tunnel(server_exe, payload), None, None
    try:
        iface = tun.up()
        say(f"tunnel {iface} up; route to the internet: {sh('route -n get 1.1.1.1 | grep interface')}")
        h = Hydra(re.sub(r"\W+", "-", title)[:30], **(config or {}))
        check(until(lambda: h.vpn()["connected"], 20) and h.vpn()["iface"] == iface, f"Hydra finds the VPN ({h.vpn().get('iface')})")
        if not check(downloading(h, torrent), "a torrent downloads through it"):
            say("transfer", h.transfer(), "\n" + h.log())
            return
        check(h.sockets() <= {VPN_IP, "127.0.0.1", "::1"}, f"its sockets are on the VPN only {sorted(h.sockets())}")
        sniff = Sniffer(real)
        before = len(sniff.since(0))
        when = time.time()
        break_it(tun)
        took = None
        if until(lambda: not h.vpn()["connected"], 10):
            took = time.time() - when
        say(f"noticed after {took and round(took, 2)}s")
        time.sleep(20)                      # DHT and retries would show by now
        leaked = sniff.since(when)
        if expect_leak:
            check(leaked, f"(control) with the kill switch off the sniffer sees Hydra: {len(leaked)} packets")
        else:
            check(not leaked and not before, f"nothing left over {real} ({len(leaked)} packets)")
            for x in leaked[:8]:
                say("   ", x)
            check(took is not None and took < 5, f"Hydra noticed within 5 seconds ({took and round(took, 2)})")
            st = h.transfer()
            check(st.get("paused"), f"the torrent is paused ({st.get('status')})")
            check(h.sockets() <= {"127.0.0.1", "::1"}, f"no torrent socket outside this Mac {sorted(h.sockets())}")
        if mend and not expect_leak:
            had = h.transfer().get("progress", 0)
            mend(tun)
            check(until(lambda: h.vpn()["connected"], 30), "the VPN comes back and Hydra sees it")
            check(until(lambda: h.transfer().get("progress", 0) > had + 0.5, 60), "and the download carries on")
        if not all(ok for ok, _ in results):
            say("log:\n" + h.log(20))
    finally:
        if sniff:
            sniff.stop()
        if h:
            h.stop()
        tun.down()
        time.sleep(1)


def main():
    say(sh("sw_vers -productVersion"), sh("uname -m"))
    real = re.search(r"interface: (\S+)", sh("route -n get 1.1.1.1")).group(1)
    say("the real connection is", real)
    print(sh("netstat -rn -f inet | head -12"))
    print({n: [a.address for a in v if a.family.name in ("AF_INET", "AF_INET6")] for n, v in psutil.net_if_addrs().items()})
    gateway = re.search(r"gateway: (\S+)", sh("route -n get 1.1.1.1")).group(1)
    sh(f"sudo route -q -n add -host {Sniffer.SELF} {gateway}")
    exe = os.path.join(WORK, "wgserver")
    sh(f"cd {HERE}/wgserver && go build -o {exe} .")
    os.makedirs(os.path.join(WORK, "src"))
    payload = os.path.join(WORK, "src", "lab.bin")
    with open(payload, "wb") as f:
        for _ in range(150):
            f.write(os.urandom(1 << 20))
    torrent = make_torrent(payload)
    args = (real, exe, payload, torrent)

    def reconnect(tun):
        tun.up()

    def kill_peer(tun):
        tun.server.kill()

    print("\n=== libtorrent alone, if nobody notices", flush=True)
    check(binding(*args, to="nothing")[1], "(control) the sniffer sees a session that is bound to nothing")
    check(not binding(*args, to="address")[1], "bound to the VPN's address, nothing gets out even then")
    binding(*args, to="name")

    scenario("The VPN disconnects", *args, break_it=Tunnel.down, mend=reconnect)
    scenario("Its routes go but its address stays", *args,
             break_it=lambda t: t.routes("delete"), mend=lambda t: t.routes("add"))
    scenario("Control, kill switch off", *args, break_it=Tunnel.down,
             config={"vpn_required": False, "vpn_kill_switch_auto_armed": True}, expect_leak=True)

    print("\n=== A mesh VPN (Tailscale) is not a VPN that hides you")
    tun = Tunnel(exe, payload)
    tun.up(default_route=False)
    h = Hydra("mesh")
    time.sleep(4)
    check(not h.vpn()["connected"], "Hydra does not call it protected")
    h.stop()
    tun.down()

    failed = [w for ok, w in results if not ok]
    print(f"\n{len(results) - len(failed)} ok, {len(failed)} failed")
    for w in failed:
        print("  FAIL", w)
    shutil.rmtree(WORK, ignore_errors=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    watchdog(600)
    try:
        main()
    finally:
        clean_up()
