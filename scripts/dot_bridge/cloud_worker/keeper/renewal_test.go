package main

import (
	"bytes"
	"context"
	"crypto/x509"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

var epoch = time.Unix(1900000000, 0)

type service struct {
	sync.Mutex
	end           time.Time
	phase         string
	reads         int
	calls         int
	sent, release chan struct{}
	beforeRenew   func()
}

func (s *service) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Date", epoch.UTC().Format(http.TimeFormat))
	var req struct {
		Method  string
		Request map[string]string
	}
	if json.NewDecoder(r.Body).Decode(&req) != nil || req.Request["environment_id"] != "environment-id" || r.Header.Get("X-Account") != "account" || r.Header.Get("Authorization") != "Bearer synthetic" {
		http.Error(w, "", 403)
		return
	}
	if req.Method == "Renew" && s.beforeRenew != nil {
		s.beforeRenew()
	}
	s.Lock()
	defer s.Unlock()
	switch req.Method {
	case "Renew":
		s.calls++
		if s.sent != nil {
			close(s.sent)
			<-s.release
		}
		s.end = epoch.Add(6 * time.Hour)
		s.phase = "PHASE_RUNNING"
		w.Write([]byte("{}"))
		return
	case "Read":
		s.reads++
	default:
		http.Error(w, "", 501)
		return
	}
	json.NewEncoder(w).Encode(map[string]any{"response": map[string]any{"spec": map[string]any{"phase": s.phase, "end": s.end.Format(time.RFC3339)}}})
}
func TestRemovalWaitsForDispatchedRenewal(t *testing.T) {
	s := &service{end: epoch.Add(time.Minute), phase: "PHASE_RUNNING", sent: make(chan struct{}), release: make(chan struct{})}
	server := httptest.NewServer(s)
	defer server.Close()
	release := sync.OnceFunc(func() { close(s.release) })
	defer release()
	m := testMachine(t, server.URL, epoch)
	done := make(chan struct{})
	go func() { m.round(); close(done) }()
	select {
	case <-s.sent:
	case <-time.After(3 * time.Second):
		t.Fatal("no renewal")
	}
	ack := make(chan map[string]any, 1)
	go func() {
		d := testList(server.URL, epoch)
		d.At++
		d.Leases = nil
		d.Keys = nil
		a, e := m.apply(d)
		if e != nil {
			t.Error(e)
		}
		ack <- a
	}()
	select {
	case <-ack:
		t.Fatal("early acknowledgement")
	case <-time.After(20 * time.Millisecond):
	}
	release()
	a := <-ack
	<-done
	if len(a["listed"].([]string)) != 0 || a["dispatches"].([]dispatch)[0] != (dispatch{"environment-id", true}) {
		t.Fatal(a)
	}
	m.round()
	if s.calls != 1 {
		t.Fatal(s.calls)
	}
}
func TestStateClockAndWipe(t *testing.T) {
	for _, mode := range []string{"stopped", "late", "key", "wipe", "ample", "lead"} {
		t.Run(mode, func(t *testing.T) {
			s := &service{end: epoch.Add(6 * time.Hour), phase: "PHASE_RUNNING"}
			server := httptest.NewServer(s)
			defer server.Close()
			m := testMachine(t, server.URL, epoch)
			original := m.keys["a"].Token
			switch mode {
			case "stopped":
				s.phase = "PHASE_STOPPED"
				s.end = epoch.Add(time.Minute)
			case "late":
				m.now = func() time.Time { return epoch.Add(time.Hour) }
			case "key":
				m.keys["a"].Expires = epoch.Unix()
			case "wipe":
				_, e := m.apply(&list{Op: "wipe", At: 2})
				if e != nil {
					t.Fatal(e)
				}
			case "lead":
				m.lead = 7 * 3600
			}
			m.round()
			if mode == "lead" {
				if s.calls != 1 {
					t.Fatal(s.calls)
				}
			} else if s.calls != 0 {
				t.Fatal(s.calls)
			}
			if mode == "late" || mode == "key" || mode == "wipe" {
				if !bytes.Equal(original, make([]byte, len(original))) || len(m.keys) > 0 {
					t.Fatal("key retained")
				}
			}
		})
	}
}
func TestTwoKeepers(t *testing.T) {
	s := &service{end: epoch.Add(time.Minute), phase: "PHASE_RUNNING"}
	arrived := make(chan struct{}, 2)
	release := make(chan struct{})
	s.beforeRenew = func() { arrived <- struct{}{}; <-release }
	server := httptest.NewServer(s)
	defer server.Close()
	var wg sync.WaitGroup
	for range 2 {
		m := testMachine(t, server.URL, epoch)
		wg.Go(m.round)
	}
	deadline := time.After(3 * time.Second)
	for range 2 {
		select {
		case <-arrived:
		case <-deadline:
			close(release)
			wg.Wait()
			t.Fatal("both renewals must be in flight")
		}
	}
	close(release)
	wg.Wait()
	if s.calls != 2 || s.end != epoch.Add(6*time.Hour) {
		t.Fatal(s.calls, s.end)
	}
}
func TestServiceErrors(t *testing.T) {
	for _, code := range []string{"moved", "key_ended", "intercepted", "method_unknown", "field_missing", "refused", "network"} {
		t.Run(code, func(t *testing.T) {
			requests := 0
			s := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests++
				switch code {
				case "moved":
					http.Redirect(w, r, "https://changed.invalid/new", 307)
				case "key_ended":
					w.WriteHeader(401)
				case "method_unknown":
					w.Write([]byte(`{"error":{"code":"UNIMPLEMENTED"}}`))
				case "field_missing":
					w.Write([]byte(`{"response":{"unrelated":{"end":"2099-01-01T00:00:00Z"},"spec":{"phase":"PHASE_RUNNING"}}}`))
				case "network":
					w.WriteHeader(503)
				case "refused":
					http.Error(w, "", 403)
				}
			}))
			defer s.Close()
			m := testMachine(t, s.URL, epoch)
			if code != "intercepted" {
				pool := x509.NewCertPool()
				pool.AddCert(s.Certificate())
				m.client = client(pool)
			}
			m.round()
			r := m.rows["environment-id"]
			if r.Error != code || (code == "moved" && (r.Host != "changed.invalid" || requests != 1)) || (code == "intercepted" && requests != 0) {
				t.Fatal(r, requests)
			}
		})
	}
}
func TestStatusUsesNameAndHash(t *testing.T) {
	m := testMachine(t, "standin", epoch)
	b, _ := json.Marshal(m.hello())
	if strings.Contains(string(b), "environment-id") || strings.Contains(string(b), "synthetic") || !strings.Contains(string(b), hashID("environment-id")) {
		t.Fatal("unexpected status fields")
	}
}
func TestDomains(t *testing.T) {
	g := testList("", epoch).Tables[0]
	for _, u := range []string{"https://invalid.test", "https://chatgpt.com.invalid.test", "https://bad@openai.com", "http://api.openai.com"} {
		g.Base = u
		if trusted(g) {
			t.Fatal(u)
		}
	}
	g.Base = "https://api.openai.com/path"
	if !trusted(g) {
		t.Fatal(g.Base)
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestDispatchDeadline(t *testing.T) {
	m := testMachine(t, "https://test.openai.com/grpc", epoch)
	attempted := false
	m.client = &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		var payload struct{ Method string }
		json.NewDecoder(r.Body).Decode(&payload)
		if payload.Method == "Renew" {
			attempted = true
			limit, ok := r.Context().Deadline()
			if !ok || time.Until(limit) > time.Second {
				t.Error("renewal is not bounded by the observed grant")
			}
		}
		body := `{"spec":{"phase":"PHASE_RUNNING","end":"` + epoch.Add(time.Second).Format(time.RFC3339Nano) + `"}}`
		return &http.Response{StatusCode: 200, Header: http.Header{"Date": {epoch.Add(-time.Second).UTC().Format(http.TimeFormat)}}, Body: io.NopCloser(strings.NewReader(body))}, nil
	})}
	m.round()
	if !attempted {
		t.Fatal("no renewal")
	}
}

func TestOnlyUseBootRoute(t *testing.T) {
	m := testMachine(t, "https://first.openai.com/grpc", epoch)
	d := testList("https://first.openai.com/grpc", epoch)
	d.At++
	next := d.Tables[0]
	next.Base = "https://next.openai.com/grpc"
	d.Tables = append(d.Tables, next)
	m.validate = trusted
	m.authority = "next.openai.com:443"
	if _, e := m.apply(d); e != nil || len(m.tables) != 1 || m.tables[0].Base != next.Base {
		t.Fatal("wrong generation for the sole allowed host")
	}
	d = testList("https://first.openai.com/grpc", epoch)
	d.At = 3
	if _, e := m.apply(d); e == nil {
		t.Fatal("accepted a list without a reachable generation")
	}
}

func TestRemovalDuringSpecRead(t *testing.T) {
	reading, release := make(chan struct{}), make(chan struct{})
	svc := &service{end: epoch.Add(time.Hour), phase: "PHASE_RUNNING"}
	var once sync.Once
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		once.Do(func() { close(reading); <-release })
		svc.ServeHTTP(w, r)
	}))
	defer server.Close()
	m := testMachine(t, server.URL, epoch)
	done := make(chan struct{})
	go func() { m.round(); close(done) }()
	select {
	case <-reading:
	case <-done:
		t.Fatal("round completed without a spec read")
	case <-time.After(3 * time.Second):
		t.Fatal("round never reached spec read")
	}
	ack := make(chan map[string]any, 1)
	go func() {
		d := testList(server.URL, epoch)
		d.At++
		d.Leases = nil
		d.Keys = nil
		a, err := m.apply(d)
		if err != nil {
			t.Error(err)
		}
		ack <- a
	}()
	select {
	case a := <-ack:
		if len(a["dispatches"].([]dispatch)) != 0 {
			t.Error("read reported as a renewal")
		}
	case <-time.After(time.Second):
		t.Error("removal waited for an unfinished spec read")
	}
	close(release)
	<-done
	if svc.calls != 0 {
		t.Errorf("removed lease renewed %d time(s)", svc.calls)
	}
}

func TestRPCBudgets(t *testing.T) {
	m := testMachine(t, "https://test.invalid", epoch)
	var got []time.Duration
	m.client.Transport = roundTripFunc(func(r *http.Request) (*http.Response, error) {
		deadline, ok := r.Context().Deadline()
		if !ok {
			t.Fatal("missing deadline")
		}
		got = append(got, time.Until(deadline).Round(time.Second))
		body := `{"spec":{"phase":"PHASE_RUNNING","end":"` + epoch.Add(time.Minute).Format(time.RFC3339) + `"}}`
		return &http.Response{StatusCode: 200, Header: http.Header{"Date": {epoch.Add(-time.Second).UTC().Format(http.TimeFormat)}}, Body: io.NopCloser(strings.NewReader(body))}, nil
	})
	m.round()
	if len(got) != 3 || got[0] != 15*time.Second || got[1] != 10*time.Second || got[2] != 15*time.Second {
		t.Fatal(got)
	}
}

// Observe the forwarded stream before service TLS terminates. Only the trusted
// endpoint can check the token and the environment ID in the request body.
func TestRelayCarriesServiceTLS(t *testing.T) {
	svc := &service{end: epoch.Add(time.Hour), phase: "PHASE_RUNNING"}
	endpoint := httptest.NewTLSServer(svc)
	defer endpoint.Close()
	pool := x509.NewCertPool()
	pool.AddCert(endpoint.Certificate())
	m := testMachine(t, endpoint.URL, epoch)
	m.client = client(pool)
	relay, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer relay.Close()
	stream := make(chan []byte, 1)
	go func() {
		var request, response bytes.Buffer
		defer func() { stream <- append(request.Bytes(), response.Bytes()...) }()
		down, err := relay.Accept()
		if err != nil {
			return
		}
		defer down.Close()
		up, err := net.DialTimeout("tcp", endpoint.Listener.Addr().String(), time.Second)
		if err != nil {
			return
		}
		defer up.Close()
		down.SetDeadline(time.Now().Add(5 * time.Second))
		up.SetDeadline(time.Now().Add(5 * time.Second))
		returned := make(chan struct{})
		go func() {
			defer close(returned)
			io.Copy(io.MultiWriter(down, &response), up)
		}()
		io.Copy(io.MultiWriter(up, &request), down)
		up.Close()
		<-returned
	}()
	m.client.Transport.(*http.Transport).DialContext = func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "tcp", relay.Addr().String())
	}
	m.round()
	m.client.CloseIdleConnections()
	packet := <-stream
	if len(packet) == 0 || packet[0] != 22 || svc.calls != 1 {
		t.Fatal("expected TLS handshake and one authenticated renewal")
	}
	for _, plain := range []string{"Authorization", "Bearer synthetic", "environment-id", "PHASE_RUNNING", "HTTP/1.1"} {
		if bytes.Contains(packet, []byte(plain)) {
			t.Fatal("plaintext at relay")
		}
	}
}

func TestSlowClockCannotRenewPastContact(t *testing.T) {
	for _, date := range []string{epoch.Add(time.Hour).UTC().Format(http.TimeFormat), ""} {
		m := testMachine(t, "fixture", epoch)
		calls := 0
		m.client.Transport = roundTripFunc(func(r *http.Request) (*http.Response, error) {
			calls++
			body := `{"spec":{"phase":"PHASE_RUNNING","end":"` + epoch.Add(2*time.Hour).Format(time.RFC3339) + `"}}`
			return &http.Response{StatusCode: 200, Header: http.Header{"Date": {date}}, Body: io.NopCloser(strings.NewReader(body))}, nil
		})
		m.round()
		if calls != 1 {
			t.Fatalf("renewed without a verified contact window: %d requests", calls)
		}
	}
}
