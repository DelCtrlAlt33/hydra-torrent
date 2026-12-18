// The far end of the test VPN: a WireGuard peer that lives in this program only
// (no network interface of its own), serving one file at a limited speed.
//
//	wgserver <private key hex> <client public key hex> <udp port> <file> <bytes per second>
package main

import (
	"fmt"
	"log"
	"net/http"
	"net/netip"
	"os"
	"path/filepath"
	"strconv"
	"time"

	"golang.zx2c4.com/wireguard/conn"
	"golang.zx2c4.com/wireguard/device"
	"golang.zx2c4.com/wireguard/tun/netstack"
)

type slow struct {
	http.ResponseWriter
	perSecond int
}

func (s slow) Write(b []byte) (int, error) {
	done := 0
	for done < len(b) {
		n := min(16384, len(b)-done)
		w, err := s.ResponseWriter.Write(b[done : done+n])
		done += w
		if err != nil {
			return done, err
		}
		time.Sleep(time.Duration(n) * time.Second / time.Duration(s.perSecond))
	}
	return done, nil
}

func main() {
	speed, _ := strconv.Atoi(os.Args[5])
	tun, tnet, err := netstack.CreateNetTUN([]netip.Addr{netip.MustParseAddr("10.66.0.1")}, nil, 1420)
	if err != nil {
		log.Fatal(err)
	}
	dev := device.NewDevice(tun, conn.NewDefaultBind(), device.NewLogger(device.LogLevelError, "wg "))
	if err := dev.IpcSet(fmt.Sprintf("private_key=%s\nlisten_port=%s\npublic_key=%s\nallowed_ip=0.0.0.0/0\n",
		os.Args[1], os.Args[3], os.Args[2])); err != nil {
		log.Fatal(err)
	}
	if err := dev.Up(); err != nil {
		log.Fatal(err)
	}
	l, err := tnet.ListenTCPAddrPort(netip.MustParseAddrPort("10.66.0.1:80"))
	if err != nil {
		log.Fatal(err)
	}
	fmt.Println("ready")
	log.Fatal(http.Serve(l, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f, err := os.Open(os.Args[4])
		if err != nil {
			http.Error(w, "gone", 500)
			return
		}
		defer f.Close()
		http.ServeContent(slow{w, speed}, r, filepath.Base(os.Args[4]), time.Unix(0, 0), f)
	})))
}
