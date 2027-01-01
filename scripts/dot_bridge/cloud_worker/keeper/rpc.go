package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	_ "embed"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptrace"
	"net/url"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
)

//go:embed roots.pem
var roots []byte

//go:embed domains.txt
var domains string

type generation struct {
	Base         string            `json:"base_url"`
	Prefix       string            `json:"prefix"`
	Read         string            `json:"read"`
	Resume       string            `json:"resume"`
	Headers      map[string]string `json:"headers"`
	Account      string            `json:"account_header"`
	Fedramp      string            `json:"fedramp_header"`
	End          []string          `json:"end_path"`
	RunningPhase string            `json:"running_phase"`
	State        []string          `json:"state_path"`
}

func (g generation) authority() string {
	u, e := url.Parse(g.Base)
	if e != nil {
		return ""
	}
	port := u.Port()
	if port == "" {
		port = "443"
	}
	return strings.ToLower(u.Hostname()) + ":" + port
}

func trusted(g generation) bool {
	u, err := url.Parse(g.Base)
	if err != nil || u.Scheme != "https" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || len(g.End) == 0 || len(g.State) == 0 || g.RunningPhase == "" || g.RunningPhase == "PHASE_DELETED" || g.Read == "" || g.Resume == "" || g.Account == "" || g.Fedramp == "" {
		return false
	}
	for _, d := range strings.Fields(domains) {
		if u.Hostname() == d || strings.HasSuffix(u.Hostname(), "."+d) {
			return true
		}
	}
	return false
}
func client(pool *x509.CertPool) *http.Client {
	return &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }, Transport: &http.Transport{TLSClientConfig: &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS12}, ForceAttemptHTTP2: true, IdleConnTimeout: time.Minute, DisableCompression: true}}
}

type failure struct{ code, host string }

func fail(code string) *failure { return &failure{code: code} }

type rpcReply struct {
	data          map[string]any
	date, started time.Time
}

func (m *machine) call(g generation, method string, l lease, k *account, grant time.Time) (*rpcReply, *failure) {
	body, _ := json.Marshal(map[string]any{"method": g.Prefix + method, "request": map[string]string{"environment_id": l.ID}})
	now := m.deadlineClock()
	if now.Unix() >= k.Expires {
		return nil, fail("key_ended")
	}
	end := time.Unix(min(k.Expires, l.Until), 0)
	if !grant.IsZero() && grant.Before(end) {
		end = grant
	}
	if !now.Before(end) {
		return nil, fail("refused")
	}
	budget := 15 * time.Second
	if !grant.IsZero() {
		budget = 10 * time.Second
	}
	ctx, cancel := context.WithTimeout(context.Background(), min(end.Sub(now), budget))
	defer cancel()
	r, err := http.NewRequestWithContext(ctx, "POST", g.Base, bytes.NewReader(body))
	if err != nil {
		return nil, fail("refused")
	}
	for h, v := range g.Headers {
		r.Header.Set(h, v)
	}
	r.Header.Set(g.Account, k.ID)
	if k.Fedramp {
		r.Header.Set(g.Fedramp, "true")
	}
	r.Header.Set("Authorization", "Bearer "+string(k.Token))
	// A spec read is side-effect free. Once the request owns its headers, a
	// replacement may erase the old account and acknowledge removal immediately.
	// The caller checks the list sequence again before using the reply.
	if grant.IsZero() {
		m.mu.Unlock()
		defer m.mu.Lock()
	} else {
		// Connection setup may take seconds. Keep the full receipt window
		// after the transport writes the request, even if its reply is lost.
		var written atomic.Pointer[time.Time]
		clock := m.now
		trace := &httptrace.ClientTrace{WroteRequest: func(httptrace.WroteRequestInfo) {
			at := clock()
			written.Store(&at)
		}}
		r = r.WithContext(httptrace.WithClientTrace(r.Context(), trace))
		defer func() {
			if at := written.Load(); at != nil {
				m.sent[l.ID] = *at
			} else {
				// A transport error can leave the write outcome unknown.
				m.sent[l.ID] = clock()
			}
		}()
	}
	started := time.Now()
	res, err := m.client.Do(r)
	if err != nil {
		var cert *tls.CertificateVerificationError
		if errors.As(err, &cert) {
			return nil, fail("intercepted")
		}
		return nil, fail("network")
	}
	defer res.Body.Close()
	if res.StatusCode >= 300 && res.StatusCode < 400 {
		host := ""
		if u, e := res.Location(); e == nil {
			host = u.Hostname()
		}
		return nil, &failure{"moved", host}
	}
	if res.StatusCode == 401 {
		return nil, fail("key_ended")
	}
	if res.StatusCode == 501 {
		return nil, fail("method_unknown")
	}
	if res.StatusCode >= 500 || res.StatusCode == 429 {
		return nil, fail("network")
	}
	raw, e := io.ReadAll(io.LimitReader(res.Body, (4<<20)+1))
	defer clear(raw)
	if e != nil {
		return nil, fail("network")
	}
	var reply map[string]any
	if len(raw) > 4<<20 || json.Unmarshal(raw, &reply) != nil {
		return nil, fail("refused")
	}
	detail, _ := reply["error"].(map[string]any)
	if detail == nil {
		detail = reply
	}
	code := detail["code"]
	if code == nil {
		code = detail["status"]
	}
	switch code {
	case "UNIMPLEMENTED", float64(12):
		return nil, fail("method_unknown")
	case "UNAUTHENTICATED", float64(16):
		return nil, fail("key_ended")
	case "UNAVAILABLE", float64(14), "RESOURCE_EXHAUSTED", float64(8):
		return nil, fail("network")
	}
	if res.StatusCode != 200 || reply["error"] != nil || reply["code"] != nil {
		return nil, fail("refused")
	}
	if resp, ok := reply["response"].(map[string]any); ok {
		reply = resp
	}
	date, _ := http.ParseTime(res.Header.Get("Date"))
	return &rpcReply{reply, date, started}, nil
}
func field(m map[string]any, path []string) any {
	var v any = m
	for _, part := range path {
		obj, _ := v.(map[string]any)
		v = obj[part]
	}
	return v
}
func timestamp(v any) (time.Time, bool) {
	switch x := v.(type) {
	case string:
		t, e := time.Parse(time.RFC3339Nano, x)
		return t, e == nil
	case map[string]any:
		var sec int64
		switch s := x["seconds"].(type) {
		case string:
			var err error
			sec, err = strconv.ParseInt(s, 10, 64)
			if err != nil {
				return time.Time{}, false
			}
		case float64:
			sec = int64(s)
			if float64(sec) != s {
				return time.Time{}, false
			}
		default:
			return time.Time{}, false
		}
		var ns int64
		if v, ok := x["nanos"]; ok {
			n, ok := v.(float64)
			ns = int64(n)
			if !ok || n != float64(ns) || ns < 0 || ns >= 1e9 {
				return time.Time{}, false
			}
		}
		return time.Unix(sec, ns), true
	}
	return time.Time{}, false
}

// Both the preflight and readback use the same signed generation. Record
// terminal observations even when a list was replaced while reading.
func (m *machine) spec(g generation, l lease, k *account) (time.Time, *failure) {
	reply, f := m.call(g, g.Read, l, k, time.Time{})
	if f != nil {
		return time.Time{}, f
	}
	spec, _ := reply.data["spec"].(map[string]any)
	for _, name := range []string{"environment_id", "environmentId"} {
		if id, present := spec[name]; present && id != l.ID {
			return time.Time{}, fail("refused")
		}
	}
	phase, ok := field(reply.data, g.State).(string)
	end, hasEnd := timestamp(field(reply.data, g.End))
	if !ok || phase == "" {
		return time.Time{}, fail("field_missing")
	}
	if !reply.date.IsZero() {
		// Date has one-second precision. Counting the complete round trip
		// conservatively bounds the time at which a renewal can be sent.
		observed := reply.date.Add(time.Second + time.Since(reply.started))
		if m.serviceDate.IsZero() || observed.After(m.serviceDate.Add(time.Since(m.serviceSample))) {
			m.serviceDate, m.serviceSample = observed, time.Now()
		}
	}
	if phase != g.RunningPhase || (hasEnd && !end.After(m.deadlineClock())) {
		m.ended[l.ID] = phase
		m.prune()
		return time.Time{}, fail("refused")
	}
	if !hasEnd {
		return time.Time{}, fail("field_missing")
	}
	if reply.date.IsZero() {
		return time.Time{}, fail("clock_unverified")
	}
	return end, nil
}
