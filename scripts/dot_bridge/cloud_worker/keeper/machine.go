package main

import (
	"crypto/ecdh"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"net/http"
	"sort"
	"sync"
	"time"
)

const interval = 10 * time.Minute

var refused = errors.New("refused")

type account struct {
	Token   []byte `json:"token"`
	ID      string `json:"account_id"`
	Expires int64  `json:"expires"`
	Fedramp bool   `json:"fedramp"`
}
type lease struct {
	ID      string `json:"id"`
	Name    string `json:"name"`
	Account string `json:"account"`
	Until   int64  `json:"until"`
}
type list struct {
	Op     string              `json:"op"`
	At     int64               `json:"at"`
	Lead   int64               `json:"keep_lead"`
	Tables []generation        `json:"tables"`
	Keys   map[string]*account `json:"keys"`
	Leases []lease             `json:"leases"`
}

func (a *account) wipe() {
	clear(a.Token[:cap(a.Token)])
	a.Token = nil
}

func (d *list) wipe() {
	for k, a := range d.Keys {
		if a != nil {
			a.wipe()
		}
		delete(d.Keys, k)
	}
}

type result struct {
	End     int64  `json:"end,omitempty"`
	Renewed int64  `json:"renewed,omitempty"`
	Error   string `json:"error,omitempty"`
	Host    string `json:"host,omitempty"`
}
type machine struct {
	mu                         sync.Mutex
	private                    *ecdh.PrivateKey
	pc                         ed25519.PublicKey
	client                     *http.Client
	now                        func() time.Time
	validate                   func(generation) bool
	authority                  string
	wake                       chan struct{}
	serviceDate, serviceSample time.Time
	at, last, lead             int64
	tables                     []generation
	keys                       map[string]*account
	leases                     map[string]lease
	ended                      map[string]string
	sent                       map[string]time.Time
	rows                       map[string]result
}

func hashID(id string) string { h := sha256.Sum256([]byte(id)); return hex.EncodeToString(h[:]) }
func (m *machine) deadlineClock() time.Time {
	now := m.now()
	if !m.serviceDate.IsZero() {
		service := m.serviceDate.Add(time.Since(m.serviceSample))
		if service.After(now) {
			return service
		}
	}
	return now
}
func (m *machine) prune() {
	now := m.deadlineClock().Unix()
	used := map[string]bool{}
	for id, l := range m.leases {
		if k := m.keys[l.Account]; l.Until <= now || k == nil || k.Expires <= now || m.ended[id] != "" {
			delete(m.leases, id)
			delete(m.rows, id)
		} else {
			used[l.Account] = true
		}
	}
	for a, k := range m.keys {
		if !used[a] {
			k.wipe()
			delete(m.keys, a)
		}
	}
}

type dispatch struct {
	ID   string `json:"id"`
	Sent bool   `json:"sent"`
}

func (m *machine) apply(d *list) (map[string]any, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if d.At <= m.at || (d.Op != "list" && d.Op != "wipe") {
		return nil, refused
	}
	leases := map[string]lease{}
	used := map[string]bool{}
	if d.Op == "wipe" {
		if len(d.Keys)+len(d.Leases) != 0 {
			return nil, refused
		}
	} else {
		if len(d.Tables) < 1 || len(d.Tables) > 2 || d.Lead < 0 {
			return nil, refused
		}
		tables := make([]generation, 0, len(d.Tables))
		for _, g := range d.Tables {
			if !m.validate(g) {
				return nil, refused
			}
			if m.authority == "" || g.authority() == m.authority {
				tables = append(tables, g)
			}
		}
		if len(tables) == 0 {
			return nil, refused
		}
		d.Tables = tables
		for _, l := range d.Leases {
			k := d.Keys[l.Account]
			if l.ID == "" || l.Name == "" || l.Account == "" || leases[l.ID].ID != "" || k == nil || k.ID == "" || len(k.Token) == 0 || l.Until <= 0 || k.Expires <= 0 {
				return nil, refused
			}
			used[l.Account] = true
			leases[l.ID] = l
		}
		if len(used) != len(d.Keys) {
			return nil, refused
		}
	}
	for _, a := range m.keys {
		a.wipe()
	}
	m.keys = d.Keys
	d.Keys = nil
	m.at, m.lead, m.tables, m.leases = d.At, max(18000, d.Lead), d.Tables, leases
	for id := range m.rows {
		if _, ok := leases[id]; !ok {
			delete(m.rows, id)
		}
	}
	m.prune()
	ids := []string{}
	for id := range m.leases {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	sent := []dispatch{}
	cutoff := m.now().Add(-time.Minute)
	for id, when := range m.sent {
		if when.Before(cutoff) {
			delete(m.sent, id)
		} else {
			sent = append(sent, dispatch{id, true})
		}
	}
	sort.Slice(sent, func(i, j int) bool { return sent[i].ID < sent[j].ID })
	select {
	case m.wake <- struct{}{}:
	default:
	}
	return map[string]any{"at": m.at, "listed": ids, "dispatches": sent, "wiped": len(m.keys) == 0}, nil
}
func (m *machine) status() map[string]any {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.prune()
	rows := map[string]any{}
	for id, l := range m.leases {
		rows[hashID(id)] = map[string]any{"name": l.Name, "until": l.Until, "key_end": m.keys[l.Account].Expires, "result": m.rows[id]}
	}
	retired := make(map[string]string, len(m.ended))
	for id, phase := range m.ended {
		retired[hashID(id)] = phase
	}
	return map[string]any{"retired": retired, "empty": len(m.keys) == 0, "at": m.at, "last_round": m.last, "leases": rows}
}

// Only a dispatched renewal holds the list lock across a service call. A spec
// read can finish after a replacement, so recheck its sequence before acting.
func (m *machine) visit(id string, version int64) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.prune()
	l, ok := m.leases[id]
	if !ok || version != m.at {
		return
	}
	k := m.keys[l.Account]
	row := m.rows[id]
	defer m.prune()
	row.Error = ""
	row.Host = ""
	defer func() {
		if version == m.at && m.ended[id] == "" {
			m.rows[id] = row
		}
	}()
	for i, g := range m.tables {
		before, f := m.spec(g, l, k)
		if version != m.at || m.ended[id] != "" {
			return
		}
		if f != nil {
			if i+1 < len(m.tables) && (f.code == "method_unknown" || f.code == "field_missing") {
				continue
			}
			row.Error, row.Host = f.code, f.host
			return
		}
		row.End = before.Unix()
		now := m.deadlineClock()
		if now.Unix() >= min(k.Expires, l.Until) || row.End-now.Unix() >= m.lead {
			return
		}
		_, resumeFailure := m.call(g, g.Resume, l, k, before)
		// Even an unanswered resume can have revived a lease. Read the phase
		// and end again before reporting success or considering another method.
		after, f := m.spec(g, l, k)
		if version != m.at || m.ended[id] != "" {
			return
		}
		if resumeFailure != nil {
			if f == nil && i+1 < len(m.tables) && resumeFailure.code == "method_unknown" {
				continue
			}
			row.Error, row.Host = resumeFailure.code, resumeFailure.host
			return
		}
		if f != nil {
			row.Error, row.Host = f.code, f.host
			return
		}
		row.End = after.Unix()
		if !after.After(before) {
			row.Error = "refused"
			return
		}
		row.Renewed = m.now().Unix()
		return
	}
}
func (m *machine) round() {
	m.mu.Lock()
	v := m.at
	ids := make([]string, 0, len(m.leases))
	for id := range m.leases {
		ids = append(ids, id)
	}
	m.mu.Unlock()
	sort.Strings(ids)
	for _, id := range ids {
		m.visit(id, v)
	}
	m.mu.Lock()
	m.last = m.now().Unix()
	m.mu.Unlock()
}
func (m *machine) run() {
	for {
		m.round()
		m.mu.Lock()
		delay := interval
		for _, l := range m.leases {
			delay = min(delay, time.Unix(min(l.Until, m.keys[l.Account].Expires), 0).Sub(m.deadlineClock()))
		}
		m.mu.Unlock()
		timer := time.NewTimer(delay)
		select {
		case <-m.wake:
			timer.Stop()
		case <-timer.C:
		}
		m.mu.Lock()
		m.prune()
		m.mu.Unlock()
	}
}
