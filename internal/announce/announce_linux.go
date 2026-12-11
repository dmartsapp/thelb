//go:build linux

// Package announce tells the link who holds a VIP, and asks who does - ARP for
// IPv4, neighbour discovery for IPv6 - through go-net's neigh module. It keeps
// the answers as theLB's director passes them around: a holder's MAC address
// as text, "unknown" for an IPv6 holder that did not say, "" for none.
package announce

import (
	"fmt"
	"net"
	"net/netip"
	"time"

	"github.com/dmartsapp/go-net/neigh"
)

// on names the interface with that index, for go-net's options, which take
// interfaces by name.
func on(index int) (neigh.Option, error) {
	ifc, err := net.InterfaceByIndex(index)
	if err != nil {
		return nil, fmt.Errorf("announce: interface %d: %w", index, err)
	}
	return neigh.On(ifc.Name), nil
}

// Announce sends one round of announcements that vip is at mac, on the
// interface. The caller repeats it: switches and hosts miss single packets.
func Announce(index int, mac net.HardwareAddr, vip netip.Addr) error {
	o, err := on(index)
	if err != nil {
		return err
	}
	return neigh.AnnounceAsRoot(vip, o, neigh.MAC(mac))
}

// Probe asks the link who has vip, from src (this node's address on the
// interface, for IPv6), waiting up to wait. It returns the MAC address of a host
// that has vip, or "" if none answered.
func Probe(index int, mac net.HardwareAddr, src, vip netip.Addr, wait time.Duration) (string, error) {
	o, err := on(index)
	if err != nil {
		return "", err
	}
	who, answered, err := neigh.ProbeAsRoot(vip, wait, o, neigh.MAC(mac), neigh.Source(src))
	if !answered {
		return "", err
	}
	return holder(who), err
}

// ProbeAll asks the link who has each of vips at once, and returns the MAC
// address that answered for each VIP answered for.
func ProbeAll(index int, mac net.HardwareAddr, src netip.Addr, vips []netip.Addr, wait time.Duration) (map[netip.Addr]string, error) {
	o, err := on(index)
	if err != nil {
		return nil, err
	}
	m, err := neigh.ProbeAllAsRoot(vips, wait, o, neigh.MAC(mac), neigh.Source(src))
	out := make(map[netip.Addr]string, len(m))
	for a, who := range m {
		out[a] = holder(who)
	}
	return out, err
}

func holder(who net.HardwareAddr) string {
	if who == nil {
		return "unknown"
	}
	return who.String()
}
