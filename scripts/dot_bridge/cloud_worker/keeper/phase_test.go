package main

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"strings"
	"testing"
	"time"
)

func TestPhaseIsFinalForThisStart(t *testing.T) {
	for _, phase := range []string{"PHASE_DELETED", "PHASE_STOPPING", "running", "RUNNING"} {
		t.Run(phase, func(t *testing.T) {
			s := &service{end: epoch.Add(time.Hour), phase: phase}
			srv := httptest.NewServer(s)
			defer srv.Close()
			m := testMachine(t, srv.URL, epoch)
			m.round()
			s.phase = "PHASE_RUNNING"
			d := testList(srv.URL, epoch)
			d.At++
			ack, err := m.apply(d)
			if err != nil {
				t.Fatal(err)
			}
			m.round()
			if s.calls != 0 || len(ack["listed"].([]string)) != 0 || len(m.keys) != 0 {
				t.Fatal("lease with a terminal phase survived replacement", s.calls, ack)
			}
		})
	}
}

// Run the PC operation after the keeper's read, just before its next request
// reaches the stand-in service. The clock and both sides of the race are deterministic.
func beforeRequest(m *machine, n int, action func()) {
	transport := m.client.Transport
	calls := 0
	m.client.Transport = roundTripFunc(func(r *http.Request) (*http.Response, error) {
		calls++
		if calls == n {
			action()
		}
		return transport.RoundTrip(r)
	})
}

func (s *service) down() {
	s.Lock()
	defer s.Unlock()
	s.phase = "PHASE_DELETED" // The grant deadline stays in the future.
}

func pcReadPhase(t *testing.T, url, id string) string {
	t.Helper()
	body, err := json.Marshal(map[string]any{"method": "Read", "request": map[string]string{"environment_id": id}})
	if err != nil {
		t.Fatal(err)
	}
	req, err := http.NewRequest("POST", url, bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("X-Account", "account")
	req.Header.Set("Authorization", "Bearer synthetic")
	response, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	var out struct {
		Response struct{ Spec struct{ Phase string } }
	}
	if err := json.NewDecoder(response.Body).Decode(&out); err != nil {
		t.Fatal(err)
	}
	return out.Response.Spec.Phase
}

func TestDownBetweenReadAndResume(t *testing.T) {
	s := &service{end: epoch.Add(time.Hour), phase: "PHASE_RUNNING"}
	srv := httptest.NewServer(s)
	defer srv.Close()
	m := testMachine(t, srv.URL, epoch)
	beforeRequest(m, 2, s.down)
	m.round()
	if s.calls != 1 || s.reads != 2 || s.phase != "PHASE_RUNNING" || !s.end.Equal(epoch.Add(6*time.Hour)) {
		t.Fatalf("expected read, revival with empty response, and readback: phase=%s calls=%d reads=%d end=%v", s.phase, s.calls, s.reads, s.end)
	}
	for i, age := range []time.Duration{0, 59 * time.Second, 60 * time.Second, 60*time.Second + time.Nanosecond} {
		m.now = func() time.Time { return epoch.Add(age) }
		d := testList(srv.URL, epoch)
		d.At += int64(i + 1)
		d.Leases = nil
		d.Keys = nil
		ack, err := m.apply(d)
		if err != nil {
			t.Fatal(err)
		}
		got := ack["dispatches"].([]dispatch)
		if age <= time.Minute {
			if len(got) != 1 || got[0] != (dispatch{"environment-id", true}) {
				t.Fatalf("PC lost renewal at %v: %v", age, ack)
			}
			if age == 0 {
				if phase := pcReadPhase(t, srv.URL, got[0].ID); phase != "PHASE_RUNNING" {
					t.Fatalf("PC read phase %q after down", phase)
				}
				s.down()
			}
		} else if len(got) != 0 {
			t.Fatalf("expired dispatch at %v: %v", age, ack)
		}
	}
	m.round()
	if s.calls != 1 || s.phase != "PHASE_DELETED" {
		t.Fatal("PC reconciliation did not leave the lease deleted")
	}

}

func TestReadbackMakesDeletionFinal(t *testing.T) {
	s := &service{end: epoch.Add(time.Hour), phase: "PHASE_RUNNING"}
	srv := httptest.NewServer(s)
	defer srv.Close()
	m := testMachine(t, srv.URL, epoch)
	beforeRequest(m, 3, s.down)
	m.round()
	if s.calls != 1 || s.reads != 2 || m.ended["environment-id"] == "" {
		t.Fatal("post-renewal phase was ignored")
	}
	d := testList(srv.URL, epoch)
	d.At++
	ack, err := m.apply(d)
	if err != nil || len(ack["listed"].([]string)) != 0 || len(ack["dispatches"].([]dispatch)) != 1 {
		t.Fatal(ack, err)
	}
}

func TestSignedPhaseOverride(t *testing.T) {
	s := &service{end: epoch.Add(time.Hour), phase: "READY"}
	srv := httptest.NewServer(s)
	defer srv.Close()
	m := testMachine(t, srv.URL, epoch)
	d := testList(srv.URL, epoch)
	d.At++
	next := d.Tables[0]
	next.RunningPhase = "READY"
	d.Tables = append([]generation{next}, d.Tables...)
	if _, err := m.apply(d); err != nil {
		t.Fatal(err)
	}
	m.round()
	// Resume returns the measured phase, which this overriding generation does not recognize.
	if s.calls != 1 || m.ended["environment-id"] == "" {
		t.Fatal("signed phase was not enforced on both reads")
	}
}

func TestUncertainResumeReadsBack(t *testing.T) {
	s := &service{end: epoch.Add(time.Hour), phase: "PHASE_RUNNING"}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		recorder := httptest.NewRecorder()
		s.ServeHTTP(recorder, r)
		if recorder.Body.String() == "{}" {
			w.WriteHeader(http.StatusServiceUnavailable)
		} else {
			w.WriteHeader(recorder.Code)
			w.Write(recorder.Body.Bytes())
		}
	}))
	defer server.Close()
	m := testMachine(t, server.URL, epoch)
	m.round()
	d := testList(server.URL, epoch)
	d.At++
	ack, e := m.apply(d)
	if e != nil || len(ack["dispatches"].([]dispatch)) != 1 || s.reads != 2 || s.calls != 1 {
		t.Fatal("lost resume response", ack, e, s.reads, s.calls)
	}
}

func TestDeletedPhaseCannotAuthorizeRenewal(t *testing.T) {
	g := testList("https://test.openai.com", epoch).Tables[0]
	g.RunningPhase = "PHASE_DELETED"
	if trusted(g) {
		t.Fatal("a signed table could classify an already deleted lease as running")
	}
}

func TestReceiptWindowStartsAtRequestWrite(t *testing.T) {
	now := epoch
	m := testMachine(t, "https://test.openai.com", now)
	m.now = func() time.Time { return now }
	m.client.Transport = roundTripFunc(func(r *http.Request) (*http.Response, error) {
		var p struct{ Method string }
		if err := json.NewDecoder(r.Body).Decode(&p); err != nil {
			t.Fatal(err)
		}
		body := `{"spec":{"phase":"PHASE_RUNNING","end":"` + epoch.Add(time.Hour).Format(time.RFC3339) + `"}}`
		if p.Method == "Renew" {
			now = epoch.Add(3 * time.Second) // Time spent establishing the connection.
			if trace := httptrace.ContextClientTrace(r.Context()); trace != nil && trace.WroteRequest != nil {
				trace.WroteRequest(httptrace.WroteRequestInfo{})
			}
			now = epoch.Add(4 * time.Second) // The reply arrives later.
			body = "{}"
		}
		return &http.Response{StatusCode: 200, Header: http.Header{"Date": {epoch.Add(-time.Second).UTC().Format(http.TimeFormat)}}, Body: io.NopCloser(strings.NewReader(body))}, nil
	})
	m.round()
	for i, age := range []time.Duration{63 * time.Second, 63*time.Second + time.Nanosecond} {
		now = epoch.Add(age)
		ack, err := m.apply(&list{Op: "wipe", At: int64(i + 2)})
		if err != nil {
			t.Fatal(err)
		}
		if receipts := ack["dispatches"].([]dispatch); len(receipts) != 1-i {
			t.Fatalf("receipt at %v: %v", age, receipts)
		}
	}
}

func TestMissingPhaseAndTerminalStatus(t *testing.T) {
	m := testMachine(t, "fixture", epoch)
	body := `{"spec":{"end":"2099-01-01T00:00:00Z"}}`
	m.client.Transport = roundTripFunc(func(r *http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 200, Header: http.Header{"Date": {epoch.Add(-time.Second).UTC().Format(http.TimeFormat)}}, Body: io.NopCloser(strings.NewReader(body))}, nil
	})
	m.round()
	if m.rows["environment-id"].Error != "field_missing" || len(m.keys) != 1 {
		t.Fatal("missing phase removed lease")
	}
	body = `{"spec":{"phase":"PHASE_DELETED"}}`
	m.round()
	encoded, _ := json.Marshal(m.status())
	var status struct{ Retired map[string]string }
	json.Unmarshal(encoded, &status)
	if status.Retired[hashID("environment-id")] != "PHASE_DELETED" || len(m.keys) != 0 {
		t.Fatal(string(encoded))
	}
}

func TestUnrelatedSpecCannotAuthorizeOrRetire(t *testing.T) {
	for _, phase := range []string{"PHASE_RUNNING", "PHASE_DELETED"} {
		m := testMachine(t, "fixture", epoch)
		calls := 0
		m.client.Transport = roundTripFunc(func(r *http.Request) (*http.Response, error) {
			calls++
			body := `{"spec":{"environmentId":"other","phase":"` + phase + `","end":"` + epoch.Add(time.Minute).Format(time.RFC3339) + `"}}`
			return &http.Response{StatusCode: 200, Header: http.Header{"Date": {epoch.Add(-time.Second).UTC().Format(http.TimeFormat)}}, Body: io.NopCloser(strings.NewReader(body))}, nil
		})
		m.round()
		if calls != 1 || len(m.keys) != 1 || m.rows["environment-id"].Error != "refused" {
			t.Fatalf("phase %s requests %d", phase, calls)
		}
	}
}
