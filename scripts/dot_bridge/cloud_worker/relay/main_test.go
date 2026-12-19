package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestVerifierAndOrigin(t *testing.T) {
	testLeaseAndOrigin(t, true)
}

func TestLeaseAndOrigin(t *testing.T) {
	testLeaseAndOrigin(t, false)
}

func testLeaseAndOrigin(t *testing.T, useVerifier bool) {
	const origin = "https://lease.chatgpt.site"
	token := strings.Repeat("ab", 32)
	if listen := os.Getenv("DBRELAY_TEST_LISTEN"); listen != "" {
		wsServe([]string{"-listen", listen, "-origin", origin, "-lease", "env-" + strings.Repeat("a", 32), "-port", "20480", "-pid", "7", "-birth", "99"})
		return
	}
	addr, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	listen := addr.Addr().String()
	addr.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^"+t.Name()+"$")
	credential := "DBRELAY_LEASE_TOKEN=" + token
	raw, _ := hex.DecodeString(token)
	verifier := sha256.Sum256(raw)
	if useVerifier {
		credential = "DBRELAY_TOKEN_SHA256=" + hex.EncodeToString(verifier[:])
	}
	cmd.Env = append(os.Environ(), "DBRELAY_TEST_LISTEN="+listen, credential)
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
		{hex.EncodeToString(verifier[:]), origin, http.StatusForbidden},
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

// Hold four authenticated handlers immediately after admission. No SSH session or upstream dial is needed.
type heldResponse struct {
	*httptest.ResponseRecorder
	acquired chan<- struct{}
	finish   <-chan struct{}
}

func (w heldResponse) WriteHeader(status int) {
	w.acquired <- struct{}{}
	<-w.finish
	w.ResponseRecorder.WriteHeader(status)
}

func TestFourConcurrentConnections(t *testing.T) {
	if os.Getenv("DBRELAY_TEST_CAPACITY") == "" {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestFourConcurrentConnections$")
		cmd.Env = append(os.Environ(), "DBRELAY_TEST_CAPACITY=1", "DBRELAY_LEASE_TOKEN="+strings.Repeat("ab", 32))
		if output, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("capacity: %v: %s", err, output)
		}
		return
	}
	const origin = "https://lease.chatgpt.site"
	go wsServe([]string{"-listen", "127.0.0.1:0", "-origin", origin, "-lease", "env-" + strings.Repeat("a", 32), "-port", "20480", "-pid", "7", "-birth", "99"})
	request := func() *http.Request {
		req := httptest.NewRequest("GET", "/ws", nil)
		req.Header.Set("Origin", origin)
		req.Header.Set("X-Dot-Lease-Token", strings.Repeat("ab", 32))
		req.Header.Set("Sec-WebSocket-Version", "13")
		return req
	}
	for {
		_, pattern := http.DefaultServeMux.Handler(request())
		if pattern == "/ws" {
			break
		}
		time.Sleep(time.Millisecond)
	}
	acquired := make(chan struct{}, 4)
	finish := make(chan struct{})
	var group sync.WaitGroup
	for range 4 {
		group.Add(1)
		go func() {
			defer group.Done()
			http.DefaultServeMux.ServeHTTP(heldResponse{httptest.NewRecorder(), acquired, finish}, request())
		}()
	}
	for range 4 {
		<-acquired
	}
	fifth := httptest.NewRecorder()
	http.DefaultServeMux.ServeHTTP(fifth, request())
	close(finish)
	group.Wait()
	if fifth.Code != http.StatusTooManyRequests {
		t.Fatalf("fifth connection returned %d", fifth.Code)
	}
	next := httptest.NewRecorder()
	http.DefaultServeMux.ServeHTTP(next, request())
	if next.Code != http.StatusBadRequest {
		t.Fatalf("capacity was not restored: %d", next.Code)
	}
}

func TestRefuseUnsafePort(t *testing.T) {
	if value := os.Getenv("DBRELAY_TEST_PORT"); value != "" {
		args := []string{"-origin", "https://lease.chatgpt.site"}
		if value != "absent" {
			args = append(args, "-ssh-port", value)
		}
		wsServe(args)
		return
	}
	for _, port := range []string{"absent", "0", "22", "65536"} {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestRefuseUnsafePort$")
		cmd.Env = append(os.Environ(), "DBRELAY_TEST_PORT="+port, "DBRELAY_LEASE_TOKEN="+strings.Repeat("ab", 32))
		output, err := cmd.CombinedOutput()
		cancel()
		if err == nil || !(strings.Contains(string(output), "requires a lease handle") || strings.Contains(string(output), "flag provided but not defined")) {
			t.Fatalf("unsafe port %s: %s", port, output)
		}
	}
}

func TestListenerOwnership(t *testing.T) {
	dir := t.TempDir()
	netDir, fdDir := filepath.Join(dir, "net"), filepath.Join(dir, "fd")
	os.Mkdir(netDir, 0o700)
	os.Mkdir(fdDir, 0o700)
	if err := os.Symlink("socket:[4242]", filepath.Join(fdDir, "3")); err != nil {
		t.Skip("symlinks unavailable")
	}
	header := "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
	row := func(addr, inode string) string {
		return "   0: " + addr + ":4F50 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 " + inode + "\n"
	}
	write := func(v4, v6 string) {
		os.WriteFile(filepath.Join(netDir, "tcp"), []byte(header+v4), 0o600)
		os.WriteFile(filepath.Join(netDir, "tcp6"), []byte(header+v6), 0o600)
	}
	write(row("0100007F", "4242"), "")
	if err := ownsListenerAt(netDir, fdDir, 0x4F50); err != nil {
		t.Fatalf("owned loopback listener refused: %v", err)
	}
	write(row("0100007F", "9999"), "")
	if ownsListenerAt(netDir, fdDir, 0x4F50) == nil {
		t.Fatal("a listener held by another process was accepted")
	}
	write(row("00000000", "4242"), "")
	if ownsListenerAt(netDir, fdDir, 0x4F50) == nil {
		t.Fatal("a wildcard listener was accepted")
	}
	write("", "")
	if ownsListenerAt(netDir, fdDir, 0x4F50) == nil {
		t.Fatal("no listener was accepted")
	}
	os.Remove(filepath.Join(netDir, "tcp6"))
	os.WriteFile(filepath.Join(netDir, "tcp"), []byte(header+row("0100007F", "4242")), 0o600)
	if ownsListenerAt(netDir, fdDir, 0x4F50) == nil {
		t.Fatal("an incomplete socket table was accepted")
	}
}

func TestDialRefusesAnotherDaemon(t *testing.T) {
	// A lease receipt naming another PID or start time than the certified daemon is refused before any dial.
	for _, c := range []certifiedDaemon{{20480, 0, "99"}, {20480, 7, ""}, {80, 7, "99"}} {
		if _, err := dialLease("env-"+strings.Repeat("a", 32), c); err == nil {
			t.Fatalf("dial accepted an uncertified daemon %+v", c)
		}
	}
}

func TestGuestRejectsOtherLeaseOrPort(t *testing.T) {
	validLease := "env-" + strings.Repeat("a", 32)
	for _, item := range []struct {
		lease    string
		endpoint certifiedDaemon
	}{
		{"../other", certifiedDaemon{2022, 1, "42"}},
		{validLease, certifiedDaemon{22, 1, "42"}},
		{validLease, certifiedDaemon{2022, -1, "42"}},
		{validLease, certifiedDaemon{2022, os.Getpid(), "1"}},
	} {
		if conn, err := dialGuest(item.lease, item.endpoint); err == nil {
			conn.Close()
			t.Fatal("accepted an uncertified router")
		}
	}
}
