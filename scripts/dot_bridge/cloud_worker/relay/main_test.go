package main

import (
	"context"
	"net"
	"net/http"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"
)

func TestLeaseAndOrigin(t *testing.T) {
	const origin = "https://lease.chatgpt.site"
	token := strings.Repeat("ab", 32)
	if listen := os.Getenv("DBRELAY_TEST_LISTEN"); listen != "" {
		wsServe([]string{"-listen", listen, "-origin", origin})
		return
	}
	addr, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	listen := addr.Addr().String()
	addr.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestLeaseAndOrigin$")
	cmd.Env = append(os.Environ(), "DBRELAY_TEST_LISTEN="+listen, "DBRELAY_LEASE_TOKEN="+token)
	if err := cmd.Start(); err != nil {
		cancel()
		t.Fatal(err)
	}
	defer func() { cancel(); cmd.Wait() }()
	client := &http.Client{Timeout: time.Second}
	for _, test := range []struct {
		token, origin string
		status        int
	}{
		{"", origin, http.StatusForbidden},
		{strings.Repeat("cd", 32), origin, http.StatusForbidden},
		{token, "https://another.chatgpt.site", http.StatusForbidden},
		{token, origin, http.StatusBadRequest}, // authenticated, without a WebSocket upgrade
	} {
		req, err := http.NewRequestWithContext(ctx, "GET", "http://"+listen+"/ws", nil)
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Origin", test.origin)
		req.Header.Set("X-Dot-Lease-Token", test.token)
		for {
			resp, err := client.Do(req)
			if err != nil {
				if ctx.Err() != nil {
					t.Fatal(ctx.Err())
				}
				time.Sleep(10 * time.Millisecond)
				continue
			}
			resp.Body.Close()
			if resp.StatusCode != test.status {
				t.Fatalf("got %d, want %d", resp.StatusCode, test.status)
			}
			break
		}
	}
}
