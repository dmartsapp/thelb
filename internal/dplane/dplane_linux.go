//go:build linux

// Package dplane is the data plane of the director holding the service VIPs,
// on Linux: the VIPs on their interfaces, announced; IPVS services with their
// backends as direct-routing destinations; each backend's address pinned to
// its MAC address; and the IPVS parameters failover needs. It changes only
// what is theLB's, and Clear removes all of it.
//
// Apply changes only what differs from the plan it applied last - nothing at
// all when the plan is the same - and compares the whole kernel with the plan
// every 10 s, putting back what someone removed or changed: drift repaired,
// and logged.
package dplane

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/netip"
	"os"
	"reflect"
	"slices"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/dmartsapp/go-net/addr"
	"github.com/dmartsapp/go-net/ipvs"
	"github.com/dmartsapp/go-net/neigh"
	"github.com/dmartsapp/thelb/internal/announce"
	"github.com/dmartsapp/thelb/internal/ctlnet"
	"github.com/dmartsapp/thelb/internal/director"
	"github.com/dmartsapp/thelb/internal/hostnet"
	"github.com/dmartsapp/thelb/internal/logx"
	"github.com/dmartsapp/thelb/internal/sysctl"
)

// The IPVS parameters a director holding services sets: a director taking over
// carries on with connections in progress, connections to a removed backend
// end at once, and a drained backend's persistence templates expire.
var params = []struct{ name, want string }{
	{"net/ipv4/vs/sloppy_tcp", "1"},
	{"net/ipv4/vs/expire_nodest_conn", "1"},
	{"net/ipv4/vs/expire_quiescent_template", "1"},
}

type heldVIP struct {
	index  int
	name   string
	cancel context.CancelFunc
}

type pin struct {
	name string // the interface
	mac  string
}

// Plane is the data plane.
type Plane struct {
	log *logx.Logger

	mu       sync.Mutex
	conn     *ipvs.Conn
	vips     map[netip.Addr]heldVIP
	services map[string]ipvs.Service // theLB's, by key
	pins     map[netip.Addr]pin
	params   sysctl.Changes
	tuned    bool

	syncs    map[bool]ipvs.Daemon // the sync daemons this data plane started, by master
	last     *director.Plan       // the plan applied last
	lastFull time.Time            // when the kernel was last compared whole
	dirty    bool                 // the last apply failed: compare whole next time
	fulls    int                  // whole comparisons made, for tests
	lease    time.Duration        // the service VIPs' lease, as the plan says
	renewed  time.Time            // when the service VIPs' leases were last renewed
	renewErr string               // the last renewal's error, said once
	slowSaid time.Time            // when a slow renewal was last said

	statsMu   sync.Mutex
	statsConn *ipvs.Conn // Stats's own
}

// fullEvery is how often Apply compares the whole kernel with the plan.
var fullEvery = 10 * time.Second

// New is an empty data plane.
func New(log *logx.Logger) *Plane {
	p := &Plane{log: log, vips: map[netip.Addr]heldVIP{}, services: map[string]ipvs.Service{}, pins: map[netip.Addr]pin{}, syncs: map[bool]ipvs.Daemon{}, lease: ctlnet.DefaultLease}
	go p.keep()
	return p
}

// keep renews the service VIPs' leases every third of the lease, in a loop of
// its own: a leader slow to build its plan - thousands of services - must not
// let its VIPs lapse.
func (p *Plane) keep() {
	for {
		p.mu.Lock()
		every := p.lease / 3
		p.mu.Unlock()
		time.Sleep(every)
		p.mu.Lock()
		p.renew()
		p.mu.Unlock()
	}
}

func label(ifname string, a netip.Addr) string {
	if l := ifname + ":thelb"; len(l) <= 15 && a.Is4() {
		return l
	}
	return ""
}

// Apply makes the kernel match the plan: only what differs from the last plan,
// or - every fullEvery, and after a failure - all of it, read from the kernel.
func (p *Plane) Apply(plan director.Plan) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.lease = plan.Lease
	if p.lease < time.Second {
		p.lease = ctlnet.DefaultLease
	}
	full := p.dirty || p.last == nil || time.Since(p.lastFull) >= fullEvery
	if !full && samePlan(*p.last, plan) {
		return nil
	}
	err := p.apply(plan, full)
	cp := clonePlan(plan)
	p.last = &cp
	if full {
		p.lastFull = time.Now()
		p.fulls++
	}
	p.dirty = err != nil
	return err
}

// samePlan is whether two plans hold the same, in whatever order.
func samePlan(a, b director.Plan) bool { return reflect.DeepEqual(canonical(a), canonical(b)) }

func canonical(p director.Plan) director.Plan {
	c := clonePlan(p)
	slices.SortFunc(c.VIPs, func(x, y director.PlanVIP) int { return x.Addr.Compare(y.Addr) })
	slices.SortFunc(c.Pins, func(x, y director.PlanPin) int { return x.Addr.Compare(y.Addr) })
	slices.SortFunc(c.Services, func(x, y director.PlanService) int { return strings.Compare(x.Key(), y.Key()) })
	for i := range c.Services {
		slices.SortFunc(c.Services[i].Dests, func(x, y ipvs.Dest) int {
			return netip.AddrPortFrom(x.Addr, x.Port).Compare(netip.AddrPortFrom(y.Addr, y.Port))
		})
	}
	return c
}

func clonePlan(p director.Plan) director.Plan {
	c := director.Plan{VIPs: slices.Clone(p.VIPs), Pins: slices.Clone(p.Pins), Services: make([]director.PlanService, len(p.Services))}
	for i, s := range p.Services {
		c.Services[i] = director.PlanService{Service: s.Service, Dests: slices.Clone(s.Dests)}
	}
	return c
}

func (p *Plane) apply(plan director.Plan, full bool) error {
	var errs []error
	// What was applied last: in a whole comparison, what the kernel lacks of
	// it was removed by someone else - drift, repaired and logged as such.
	lastServices := map[string]director.PlanService{}
	if p.last != nil {
		for _, ps := range p.last.Services {
			lastServices[ps.Key()] = ps
		}
	}
	lastDest := func(key string, ap netip.AddrPort) (ipvs.Dest, bool) {
		for _, d := range lastServices[key].Dests {
			if netip.AddrPortFrom(d.Addr, d.Port) == ap {
				return d, true
			}
		}
		return ipvs.Dest{}, false
	}

	if len(plan.Services) > 0 {
		if p.conn == nil {
			c, err := ipvs.OpenAsRoot()
			if err != nil {
				return err
			}
			p.conn = c
		}
		if !p.tuned || full {
			for _, x := range params {
				old, changed, err := p.params.Ensure(x.name, x.want)
				if err != nil {
					errs = append(errs, err)
					continue
				}
				switch {
				case changed && p.tuned:
					p.log.Warn("drift repaired: a kernel parameter was changed; set again", "name", x.name, "value", x.want, "was", old)
				case changed:
					p.log.OK("kernel parameter set", "name", x.name, "value", x.want, "was", old)
				}
			}
			p.tuned = len(errs) == 0
		}
	}

	// The VIPs that go, first: nothing more arrives for what goes next.
	want := map[netip.Addr]string{}
	for _, v := range plan.VIPs {
		want[v.Addr] = v.Interface
	}
	for a, h := range p.vips {
		if ifname, ok := want[a]; !ok || ifname != h.name {
			p.dropVIP(a, h)
		}
	}

	// The pinned backends.
	pins := map[netip.Addr]director.PlanPin{}
	for _, x := range plan.Pins {
		pins[x.Addr] = x
	}
	for a, old := range p.pins {
		if x, ok := pins[a]; !ok || x.MAC != old.mac {
			_ = neigh.UnpinAsRoot(a, neigh.On(old.name))
			delete(p.pins, a)
		}
	}
	for a, x := range pins {
		if held, ok := p.pins[a]; ok {
			if !full {
				continue
			}
			if e, found, err := neigh.Lookup(a, neigh.On(held.name)); err != nil || (found && e.State&neigh.Permanent != 0 && e.MAC.String() == held.mac) {
				continue
			}
			delete(p.pins, a)
			p.log.Warn("drift repaired: a backend's pinned neighbour entry was removed or changed; pinning it again", "address", a, "mac", x.MAC)
		}
		ifc, err := net.InterfaceByName(x.Interface)
		mac, merr := net.ParseMAC(x.MAC)
		if err != nil || merr != nil {
			errs = append(errs, fmt.Errorf("pinning %s: %v %v", a, err, merr))
			continue
		}
		if err := neigh.PinAsRoot(a, mac, neigh.On(ifc.Name)); err != nil {
			errs = append(errs, fmt.Errorf("pinning %s to %s: %w", a, x.MAC, err))
			continue
		}
		p.pins[a] = pin{name: ifc.Name, mac: x.MAC}
		p.log.OK("backend pinned", "address", a, "mac", x.MAC, "interface", x.Interface)
	}
	// IPVS.
	if p.conn != nil {
		// What the kernel has: read from it in a whole comparison, taken from
		// the last plan applied otherwise.
		have := map[string]ipvs.Service{}
		if full {
			if list, err := p.conn.Services(); err == nil {
				for _, s := range list {
					have[s.Key()] = s
				}
			} else {
				errs = append(errs, err)
			}
		} else {
			for k, ps := range lastServices {
				have[k] = ps.Service
			}
		}
		desired := map[string]bool{}
		for _, ps := range plan.Services {
			key := ps.Key()
			desired[key] = true
			cur, exists := have[key]
			if !exists {
				if err := p.conn.AddService(ps.Service); err != nil {
					errs = append(errs, err)
					continue
				}
				if _, had := lastServices[key]; had && full {
					p.log.Warn("drift repaired: an IPVS service was removed; added again", "service", key, "scheduler", ps.Scheduler)
				} else {
					p.log.OK("IPVS service added", "service", key, "scheduler", ps.Scheduler, "method", "direct")
				}
			} else if cur.Scheduler != ps.Scheduler {
				if err := p.conn.UpdateService(ps.Service); err != nil {
					errs = append(errs, err)
				}
			}
			p.services[key] = ps.Service
			var dests []ipvs.Dest
			switch {
			case !exists: // just added: none yet
			case full:
				var err error
				if dests, err = p.conn.Dests(ps.Service); err != nil {
					errs = append(errs, err)
					continue
				}
			default:
				dests = lastServices[key].Dests
			}
			got := map[netip.AddrPort]ipvs.Dest{}
			for _, d := range dests {
				got[netip.AddrPortFrom(d.Addr, d.Port)] = d
			}
			wanted := map[netip.AddrPort]bool{}
			for _, d := range ps.Dests {
				ap := netip.AddrPortFrom(d.Addr, d.Port)
				wanted[ap] = true
				cur, ok := got[ap]
				switch {
				case !ok:
					if err := p.conn.AddDest(ps.Service, d); err != nil {
						errs = append(errs, err)
					} else if _, had := lastDest(key, ap); had && full && exists {
						p.log.Warn("drift repaired: an IPVS destination was removed; added again", "service", key, "backend", ap, "weight", d.Weight)
					} else {
						p.log.OK("IPVS destination added", "service", key, "backend", ap, "weight", d.Weight, "method", method(d))
					}
				case cur.Forward != d.Forward:
					// The forwarding method is the destination's: remove and add it again.
					if err := p.conn.DelDest(ps.Service, cur); err != nil {
						errs = append(errs, err)
					} else if err := p.conn.AddDest(ps.Service, d); err != nil {
						errs = append(errs, err)
					} else {
						p.log.OK("IPVS destination's method changed", "service", key, "backend", ap, "tunnel", d.Forward == ipvs.Tunnel)
					}
				case cur.Weight != d.Weight:
					if err := p.conn.UpdateDest(ps.Service, d); err != nil {
						errs = append(errs, err)
					} else if was, had := lastDest(key, ap); had && full && was.Weight == d.Weight {
						p.log.Warn("drift repaired: an IPVS weight was changed; set again", "service", key, "backend", ap, "weight", d.Weight, "was", cur.Weight)
					} else {
						p.log.OK("IPVS weight changed", "service", key, "backend", ap, "weight", d.Weight, "was", cur.Weight)
					}
				}
			}
			for ap, d := range got {
				if !wanted[ap] {
					if err := p.conn.DelDest(ps.Service, d); err != nil {
						errs = append(errs, err)
					} else if _, had := lastDest(key, ap); !had && full {
						p.log.Warn("drift repaired: an IPVS destination theLB did not add was in its service; removed", "service", key, "backend", ap)
					} else {
						p.log.OK("IPVS destination removed", "service", key, "backend", ap)
					}
				}
			}
		}
		for key, s := range p.services {
			if !desired[key] {
				if err := p.conn.DelService(s); err != nil {
					errs = append(errs, err)
					continue
				}
				delete(p.services, key)
				p.log.OK("IPVS service removed", "service", key)
			}
		}
	}

	// The VIPs that come, last: a packet a VIP takes in finds IPVS ready for it.
	// In a whole comparison, a VIP held but no longer on its interface was
	// removed by someone: it is added, and announced, again.
	// By interface and address: a director's host that is also a backend has
	// the VIP on thelb0 too.
	type on struct {
		index int
		addr  netip.Addr
	}
	var present map[on]bool
	if full && len(p.vips) > 0 {
		if addrs, err := addr.List(); err == nil {
			present = map[on]bool{}
			for _, x := range addrs {
				present[on{x.Index, x.Prefix.Addr()}] = true
			}
		} else {
			errs = append(errs, err)
		}
	}
	for a, ifname := range want {
		if h, ok := p.vips[a]; ok {
			if present == nil || present[on{h.index, a}] {
				continue
			}
			h.cancel()
			delete(p.vips, a)
			p.log.Warn("drift repaired: a service VIP was removed from its interface; adding it again", "vip", a, "interface", ifname)
		}
		ifc, err := net.InterfaceByName(ifname)
		if err != nil {
			errs = append(errs, fmt.Errorf("the VIP %s's interface %s: %w", a, ifname, err))
			continue
		}
		if err := p.put(ifname, a); err != nil {
			errs = append(errs, fmt.Errorf("adding the VIP %s to %s: %w", a, ifname, err))
			continue
		}
		ctx, cancel := context.WithCancel(context.Background())
		p.vips[a] = heldVIP{index: ifc.Index, name: ifname, cancel: cancel}
		go p.announce(ctx, ifc, a)
		p.log.OK("service VIP taken", "vip", a, "interface", ifname)
	}

	return errors.Join(errs...)
}

// put adds a service VIP, or renews it, leased from the kernel: a leader that is
// killed, or hangs, stops renewing, and its kernel removes the VIP when the
// lease lapses - nothing is left answering for it.
func (p *Plane) put(ifname string, a netip.Addr) error {
	return addr.PutAsRoot(netip.PrefixFrom(a, a.BitLen()), p.lease, vipOptions(ifname, a)...)
}

// vipOptions are how a service VIP goes on its interface: theLB's address
// protocol, its label, and - IPv6 - no duplicate address detection: the
// cluster, not DAD, keeps a VIP unique.
func vipOptions(ifname string, a netip.Addr) []addr.Option {
	opts := []addr.Option{addr.On(ifname), addr.Label(label(ifname, a)), addr.Proto(ctlnet.Proto)}
	if a.Is6() {
		opts = append(opts, addr.NoDAD)
	}
	return opts
}

// renew renews the lease of every service VIP held, every third of it - and
// puts back, announced again, one someone removed. p.mu is held.
func (p *Plane) renew() {
	start := time.Now()
	p.renewed = start
	if len(p.vips) == 0 {
		return
	}
	defer func() {
		if took := time.Since(start); took > p.lease/3 && time.Since(p.slowSaid) > time.Minute {
			p.slowSaid = time.Now()
			p.log.Warn("renewing the service VIPs' leases took more than a third of the lease: they may lapse - lengthen it (thelb admin lease)", "vips", len(p.vips), "took", took.Round(time.Millisecond), "lease", p.lease)
		}
	}()
	type on struct {
		index int
		addr  netip.Addr
	}
	present := map[on]bool{}
	addrs, err := addr.List()
	if err == nil {
		for _, x := range addrs {
			present[on{x.Index, x.Prefix.Addr()}] = true
		}
	}
	var errs []error
	// One batch per interface and family: the options (interface, label,
	// DAD) are the same within one.
	type batch struct {
		name string
		v6   bool
	}
	batches := map[batch][]netip.Prefix{}
	for a, h := range p.vips {
		b := batch{h.name, a.Is6()}
		batches[b] = append(batches[b], netip.PrefixFrom(a, a.BitLen()))
	}
	failed := map[netip.Addr]error{}
	err = nil // from here, the batches' error: List's only left present unknown
	for b, ps := range batches {
		f, berr := addr.PutAllAsRoot(ps, p.lease, vipOptions(b.name, ps[0].Addr())...)
		for a, ferr := range f {
			failed[a] = ferr
		}
		if berr != nil {
			err = errors.Join(err, berr)
		}
	}
	if err != nil {
		errs = append(errs, err)
	}
	for a, h := range p.vips {
		if ferr, ok := failed[a]; ok {
			errs = append(errs, fmt.Errorf("%s: %w", a, ferr))
			continue
		}
		if err != nil {
			continue // the batch failed part way: none is known renewed
		}
		if addrs != nil && !present[on{h.index, a}] {
			h.cancel()
			ifc, ierr := net.InterfaceByIndex(h.index)
			ctx, cancel := context.WithCancel(context.Background())
			h.cancel = cancel
			p.vips[a] = h
			if ierr == nil {
				go p.announce(ctx, ifc, a)
			}
			p.log.Warn("drift repaired: a service VIP was removed from its interface; adding it again", "vip", a, "interface", h.name)
		}
	}
	msg := ""
	if err := errors.Join(errs...); err != nil {
		msg = err.Error()
	}
	if msg != "" && msg != p.renewErr {
		p.log.Error("renewing service VIPs' leases failed: the kernel removes them when their leases lapse", "error", msg)
	}
	p.renewErr = msg
}

// Conns are the connections IPVS forwards now, from its table.
func (p *Plane) Conns() ([]director.Conn, error) {
	b, err := os.ReadFile("/proc/net/ip_vs_conn")
	if err != nil {
		return nil, err
	}
	return director.ParseConns(string(b)), nil
}

// ProbeAll asks the network, on each VIP's interface, who has it - all at
// once: a MAC address for each VIP another machine answers for.
func (p *Plane) ProbeAll(ctx context.Context, vips []director.PlanVIP) (map[netip.Addr]string, error) {
	byIfc := map[string][]netip.Addr{}
	for _, v := range vips {
		byIfc[v.Interface] = append(byIfc[v.Interface], v.Addr)
	}
	wait := time.Second
	if d, ok := ctx.Deadline(); ok && time.Until(d) < wait {
		wait = time.Until(d)
	}
	out := map[netip.Addr]string{}
	for ifname, addrs := range byIfc {
		ifc, err := net.InterfaceByName(ifname)
		if err != nil {
			return out, err
		}
		var src netip.Addr
		if local, err := hostnet.For(addrs[0], ifname); err == nil {
			src = local.Prefix.Addr()
		}
		m, err := announce.ProbeAll(ifc.Index, ifc.HardwareAddr, src, addrs, wait)
		if err != nil {
			return out, err
		}
		for a, who := range m {
			out[a] = who
		}
	}
	return out, nil
}

func method(d ipvs.Dest) string {
	if d.Forward == ipvs.Tunnel {
		return "tunnel"
	}
	return "direct"
}

func (p *Plane) announce(ctx context.Context, ifc *net.Interface, a netip.Addr) {
	start := time.Now()
	for _, at := range []time.Duration{0, time.Second, 2 * time.Second} {
		select {
		case <-ctx.Done():
			return
		case <-time.After(time.Until(start.Add(at))):
		}
		if err := announce.Announce(ifc.Index, ifc.HardwareAddr, a); err != nil {
			p.log.Warn("announcing a service VIP failed", "vip", a, "interface", ifc.Name, "error", err)
			return
		}
	}
}

func (p *Plane) dropVIP(a netip.Addr, h heldVIP) {
	h.cancel()
	if err := addr.DeleteAsRoot(a, addr.On(h.name)); err != nil && !errors.Is(err, syscall.EADDRNOTAVAIL) {
		p.log.Error("removing a service VIP failed", "vip", a, "interface", h.name, "error", err)
	} else {
		p.log.OK("service VIP released", "vip", a, "interface", h.name)
	}
	delete(p.vips, a)
}

// Stats are IPVS's counters for theLB's services.
// It reads them on a connection of its own, without the data plane's lock: a
// thousand services are a thousand reads, and the data plane - and the VIPs'
// leases - must not wait for them.
func (p *Plane) Stats() map[string]ipvs.Stats {
	p.mu.Lock()
	services := make([]ipvs.Service, 0, len(p.services))
	for _, s := range p.services {
		services = append(services, s)
	}
	p.mu.Unlock()
	out := map[string]ipvs.Stats{}
	if len(services) == 0 {
		return out
	}
	p.statsMu.Lock()
	defer p.statsMu.Unlock()
	if p.statsConn == nil {
		c, err := ipvs.OpenAsRoot()
		if err != nil {
			return out
		}
		p.statsConn = c
	}
	for _, s := range services {
		dests, err := p.statsConn.Dests(s)
		if err != nil {
			continue
		}
		for _, d := range dests {
			out[director.DestKey(s, netip.AddrPortFrom(d.Addr, d.Port))] = d.Stats
		}
	}
	return out
}

// Clear removes every service, VIP and pin theLB added, and restores the
// parameters it changed.
func (p *Plane) Clear() {
	p.mu.Lock()
	defer p.mu.Unlock()
	for key, s := range p.services {
		if err := p.conn.DelService(s); err != nil {
			p.log.Error("removing an IPVS service failed", "service", key, "error", err)
		} else {
			p.log.OK("IPVS service removed", "service", key)
		}
		delete(p.services, key)
	}
	for a, h := range p.vips {
		p.dropVIP(a, h)
	}
	for a, x := range p.pins {
		_ = neigh.UnpinAsRoot(a, neigh.On(x.name))
		delete(p.pins, a)
	}
	p.last, p.dirty = nil, false
	for _, r := range p.params.Restore() {
		if r.Err != nil {
			p.log.Error("restoring a kernel parameter failed", "name", r.Name, "value", r.Value, "error", r.Err)
		} else {
			p.log.OK("kernel parameter restored", "name", r.Name, "value", r.Value)
		}
	}
	p.tuned = false
}

// Sync makes IPVS's connection-synchronisation daemons what s says: each of the
// master and the backup started, with s's interface and sync ID, or stopped. A
// daemon this data plane did not start was left by an earlier run (a crash
// leaves the kernel threads behind, like the VIPs): it is replaced, or removed,
// and said so; one it started and finds gone was stopped by someone else, and is
// started again - drift, repaired.
func (p *Plane) Sync(s director.SyncState) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.conn == nil {
		if !s.Master && !s.Backup && len(p.syncs) == 0 {
			return nil // nothing started, nothing to stop: IPVS need not be there
		}
		c, err := ipvs.OpenAsRoot()
		if err != nil {
			return err
		}
		p.conn = c
	}
	running, err := p.conn.Daemons()
	if err != nil {
		return err
	}
	have := map[bool]ipvs.Daemon{}
	for _, d := range running {
		have[d.Master] = d
	}
	var errs []error
	for _, master := range []bool{true, false} {
		want := ipvs.Daemon{Master: master, Interface: s.Interface, SyncID: s.SyncID}
		wanted := (master && s.Master) || (!master && s.Backup)
		cur, on := have[master]
		mine, started := p.syncs[master]
		ours := started && on && cur == mine
		switch {
		case on && (!wanted || cur != want):
			if err := p.conn.DelDaemon(master); err != nil {
				errs = append(errs, err)
				continue
			}
			if ours {
				p.log.OK("IPVS connection sync stopped", "role", cur.Role())
			} else {
				p.log.Warn("removed an IPVS connection sync daemon an earlier run left", "role", cur.Role(), "interface", cur.Interface, "sync_id", cur.SyncID)
			}
			delete(p.syncs, master)
			on = false
		case !on && started && !wanted:
			delete(p.syncs, master)
		}
		if wanted && on && !started {
			p.syncs[master] = cur // left by an earlier run, as wanted: kept
			p.log.OK("IPVS connection sync running, as an earlier run left it", "role", cur.Role(), "interface", cur.Interface, "sync_id", cur.SyncID)
		}
		if wanted && !on {
			if err := p.conn.AddDaemon(want); err != nil {
				errs = append(errs, err)
				continue
			}
			if started && mine == want && !ours {
				p.log.Warn("drift repaired: the IPVS connection sync daemon was stopped; started again", "role", want.Role(), "interface", want.Interface, "sync_id", want.SyncID)
			} else {
				p.log.OK("IPVS connection sync started", "role", want.Role(), "interface", want.Interface, "sync_id", want.SyncID)
			}
			p.syncs[master] = want
		}
	}
	return errors.Join(errs...)
}

// Leftovers removes the plan's IPVS services and pinned backends that the
// kernel has and this data plane did not add.
func (p *Plane) Leftovers(plan director.Plan) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	var errs []error
	if len(plan.Services) > 0 || len(plan.Pools) > 0 {
		c, err := ipvs.OpenAsRoot()
		if err == nil {
			// The cluster's services, wherever their VIPs are; and any service
			// on a pool's address - theLB's, though the cluster no longer has it.
			known := map[string]bool{}
			for _, ps := range plan.Services {
				known[ps.Key()] = true
			}
			inPool := func(a netip.Addr) bool {
				for i := range plan.Pools {
					if plan.Pools[i].Contains(a) {
						return true
					}
				}
				return false
			}
			list, _ := c.Services()
			for _, s := range list {
				key := s.Key()
				if _, ours := p.services[key]; ours || (!known[key] && !inPool(s.Addr)) {
					continue
				}
				if err := c.DelService(s); err != nil {
					errs = append(errs, err)
					continue
				}
				p.log.Warn("removed an IPVS service an earlier run left", "service", key)
			}
		}
	}
	for _, x := range plan.Pins {
		if _, ours := p.pins[x.Addr]; ours {
			continue
		}
		ifc, err := net.InterfaceByName(x.Interface)
		if err != nil {
			continue
		}
		e, ok, err := neigh.Lookup(x.Addr, neigh.On(ifc.Name))
		if err != nil || !ok || e.State&neigh.Permanent == 0 || e.MAC.String() != x.MAC {
			continue
		}
		if err := neigh.UnpinAsRoot(x.Addr, neigh.On(ifc.Name)); err != nil {
			errs = append(errs, err)
			continue
		}
		p.log.Warn("removed a backend's pin an earlier run left", "address", x.Addr, "interface", x.Interface)
	}
	return errors.Join(errs...)
}

// Probe asks the network, on the interface that reaches addr, who has it.
func (p *Plane) Probe(ctx context.Context, addr netip.Addr) (string, error) {
	local, err := hostnet.For(addr, "")
	if err != nil {
		return "", err
	}
	ifc, err := net.InterfaceByName(local.Interface)
	if err != nil {
		return "", err
	}
	wait := time.Second
	if d, ok := ctx.Deadline(); ok && time.Until(d) < wait {
		wait = time.Until(d)
	}
	return announce.Probe(ifc.Index, ifc.HardwareAddr, local.Prefix.Addr(), addr, wait)
}
