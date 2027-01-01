package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestNeverRevive(t *testing.T) {
	now := time.Unix(1900000000, 0)
	var count atomic.Int32
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req struct{ Method string }
		json.NewDecoder(r.Body).Decode(&req)
		if strings.HasSuffix(req.Method, "Renew") {
			count.Add(1)
		}
		json.NewEncoder(w).Encode(map[string]any{"response": map[string]any{"spec": map[string]any{"phase": "PHASE_RUNNING", "end": now.Format(time.RFC3339)}}})
	}))
	defer s.Close()
	m := testMachine(t, s.URL, now)
	m.round()
	if len(m.leases) != 0 || count.Load() != 0 {
		t.Fatal("ended lease retained or renewed")
	}
	d := testList(s.URL, now)
	d.At++
	if _, err := m.apply(d); err != nil {
		t.Fatal(err)
	}
	if len(m.leases) != 0 {
		t.Fatal("ended lease restored")
	}
}

func testList(url string, now time.Time) *list {
	return &list{Op: "list", At: 1, Tables: []generation{{Base: url, Read: "Read", Resume: "Renew", Account: "X-Account", Fedramp: "X-Fed", End: []string{"spec", "end"}, State: []string{"spec", "phase"}, RunningPhase: "PHASE_RUNNING"}}, Keys: map[string]*account{"a": {ID: "account", Token: []byte("synthetic"), Expires: now.Unix() + 7200}}, Leases: []lease{{ID: "environment-id", Account: "a", Name: "test", Until: now.Unix() + 3600}}}
}
func testMachine(t *testing.T, url string, now time.Time) *machine {
	t.Helper()
	m, e := newMachine(make([]byte, 32))
	if e != nil {
		t.Fatal(e)
	}
	m.now = func() time.Time { return now }
	m.validate = func(g generation) bool { return g.Base == url }
	if _, e = m.apply(testList(url, now)); e != nil {
		t.Fatal(e)
	}
	return m
}

func TestDiscardedTokenStorage(t *testing.T) {
	storage := []byte("current-and-prior-bytes")
	d := testList("fixture", epoch)
	d.Keys["a"].Token = storage[:7]
	d.wipe()
	for _, b := range storage {
		if b != 0 {
			t.Fatal("discarded account retains bytes")
		}
	}
}
