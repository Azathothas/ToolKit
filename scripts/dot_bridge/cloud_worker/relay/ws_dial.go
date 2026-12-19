package main

import (
	"bufio"
	"crypto/rand"
	"crypto/sha1"
	"crypto/tls"
	"encoding/base64"
	"encoding/binary"
	"errors"
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// ---- log redaction: no hostname of the relay or the proxy reaches a log line

var (
	redactMu    sync.Mutex
	redactHosts []string
	hostRe      = regexp.MustCompile(`(?i)[a-z0-9-]+(\.[a-z0-9-]+)*\.(workers\.dev|cloudflare\.com|trycloudflare\.com)`)
	lookupRe    = regexp.MustCompile(`lookup [^ :]+`)
)

func addRedactHost(h string) {
	if h == "" {
		return
	}
	redactMu.Lock()
	redactHosts = append(redactHosts, h)
	redactMu.Unlock()
}

// safeErr is err's text with every known hostname replaced, for logs.
func safeErr(err error) string {
	if err == nil {
		return ""
	}
	t := err.Error()
	redactMu.Lock()
	for _, h := range redactHosts {
		t = strings.ReplaceAll(t, h, "<host>")
	}
	redactMu.Unlock()
	t = hostRe.ReplaceAllString(t, "<host>")
	return lookupRe.ReplaceAllString(t, "lookup <host>")
}

// ---- client side WebSocket (guest)

type wsConn struct {
	c      net.Conn
	raw    net.Conn // the TCP connection under c (TLS): closing it aborts at once, with no close_notify
	r      *bufio.Reader
	wmu    sync.Mutex
	closed bool // a close frame was sent: nothing may follow it (guarded by wmu)
}

// abort drops the leg's TCP connection without any handshake (a stalled path cannot block it).
func (w *wsConn) abort() {
	if w.raw != nil {
		w.raw.Close()
	}
	w.c.Close()
}

func (w *wsConn) writeMasked(op byte, p []byte) error {
	w.wmu.Lock()
	defer w.wmu.Unlock()
	return w.writeLocked(op, p)
}

var errLegClosed = errors.New("leg closed")

// writeLocked writes one masked frame; the caller holds w.wmu.
func (w *wsConn) writeLocked(op byte, p []byte) error {
	if w.closed {
		return errLegClosed
	}
	if op == 0x8 {
		w.closed = true
	}
	hdr := make([]byte, 0, 14)
	hdr = append(hdr, 0x80|op)
	n := len(p)
	switch {
	case n < 126:
		hdr = append(hdr, 0x80|byte(n))
	case n < 65536:
		hdr = append(hdr, 0x80|126, byte(n>>8), byte(n))
	default:
		hdr = append(hdr, 0x80|127)
		var b [8]byte
		binary.BigEndian.PutUint64(b[:], uint64(n))
		hdr = append(hdr, b[:]...)
	}
	var mask [4]byte
	rand.Read(mask[:])
	hdr = append(hdr, mask[:]...)
	buf := make([]byte, len(hdr)+n)
	copy(buf, hdr)
	for i := 0; i < n; i++ {
		buf[len(hdr)+i] = p[i] ^ mask[i&3]
	}
	_, err := w.c.Write(buf)
	return err
}

func proxyFor(u *url.URL) *url.URL {
	for _, k := range []string{"HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"} {
		if u.Scheme == "ws" && strings.HasPrefix(strings.ToLower(k), "https") {
			continue
		}
		if v := os.Getenv(k); v != "" {
			if p, err := url.Parse(v); err == nil {
				return p
			}
		}
	}
	return nil
}

// dialWS opens one leg. extra holds additional request header lines ("Name: value\r\n"), e.g. a resume.
func dialWS(raw, token, proto, extra string) (*wsConn, error) {
	u, err := url.Parse(raw)
	if err != nil {
		return nil, err
	}
	if u.Scheme != "wss" || u.Hostname() == "" || u.User != nil {
		return nil, errors.New("ws-dial requires a secure WebSocket origin")
	}
	port := u.Port()
	if port == "" {
		port = "443"
	}
	host := u.Hostname()
	addr := net.JoinHostPort(host, port)
	var c net.Conn
	if p := proxyFor(u); p != nil {
		proxyPort := p.Port()
		dialer := &net.Dialer{Timeout: 20 * time.Second}
		switch p.Scheme {
		case "https":
			if proxyPort == "" {
				proxyPort = "443"
			}
			c, err = tls.DialWithDialer(dialer, "tcp", net.JoinHostPort(p.Hostname(), proxyPort),
				&tls.Config{ServerName: p.Hostname(), NextProtos: []string{"http/1.1"}})
		case "http":
			if p.User != nil {
				return nil, errors.New("proxy credentials require HTTPS")
			}
			if proxyPort == "" {
				proxyPort = "80"
			}
			c, err = dialer.Dial("tcp", net.JoinHostPort(p.Hostname(), proxyPort))
		default:
			return nil, errors.New("unsupported proxy scheme")
		}
		if err != nil {
			return nil, err
		}
		req := "CONNECT " + addr + " HTTP/1.1\r\nHost: " + addr + "\r\n"
		if p.User != nil {
			password, _ := p.User.Password()
			req += "Proxy-Authorization: Basic " + base64.StdEncoding.EncodeToString([]byte(p.User.Username()+":"+password)) + "\r\n"
		}
		c.SetDeadline(time.Now().Add(20 * time.Second))
		if _, err = c.Write([]byte(req + "\r\n")); err != nil {
			c.Close()
			return nil, err
		}
		br := bufio.NewReader(c)
		resp, err := http.ReadResponse(br, &http.Request{Method: "CONNECT"})
		if err != nil || resp.StatusCode != 200 {
			c.Close()
			if err == nil {
				err = fmt.Errorf("proxy CONNECT %d", resp.StatusCode)
			}
			return nil, err
		}
	} else {
		c, err = net.DialTimeout("tcp", addr, 20*time.Second)
		if err != nil {
			return nil, err
		}
	}
	tcpConn := c
	if proxyTLS, ok := c.(*tls.Conn); ok {
		tcpConn = proxyTLS.NetConn()
	}
	if u.Scheme == "wss" {
		tc := tls.Client(c, &tls.Config{ServerName: host, NextProtos: []string{"http/1.1"}}) // system roots honour SSL_CERT_FILE
		tc.SetDeadline(time.Now().Add(20 * time.Second))
		if err := tc.Handshake(); err != nil {
			c.Close()
			return nil, err
		}
		tc.SetDeadline(time.Time{})
		c = tc
	}
	var kb [16]byte
	rand.Read(kb[:])
	key := base64.StdEncoding.EncodeToString(kb[:])
	path := u.RequestURI()
	req := "GET " + path + " HTTP/1.1\r\nHost: " + host + "\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n" +
		"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: " + key + "\r\nX-DBR-Token: " + token + "\r\n" +
		"X-DBR-Proto: " + proto + "\r\n" + extra + "\r\n" // protocol 3: resumable sessions (dbr-rendezvous 0.10.1)
	if _, err := c.Write([]byte(req)); err != nil {
		c.Close()
		return nil, err
	}
	br := bufio.NewReaderSize(c, 256*1024)
	resp, err := http.ReadResponse(br, &http.Request{Method: "GET"})
	if err != nil {
		c.Close()
		return nil, err
	}
	h := sha1.Sum([]byte(key + wsGUID))
	if resp.StatusCode != 101 || resp.Header.Get("Sec-WebSocket-Accept") != base64.StdEncoding.EncodeToString(h[:]) {
		c.Close()
		return nil, errRefused{resp.StatusCode}
	}
	return &wsConn{c: c, raw: tcpConn, r: br}, nil
}

// errRefused carries the HTTP status of a refused upgrade, so ws-dial can tell a dead lease from a busy one.
type errRefused struct{ code int }

func (e errRefused) Error() string { return fmt.Sprintf("upgrade refused %d", e.code) }

func wsDial(args []string) {
	fs := flag.NewFlagSet("ws-dial", flag.ExitOnError)
	rawURL := fs.String("url", "", "wss://host/path (wss only)")
	token := fs.String("token", "", "shared secret (default: $DBR_TOKEN)")
	lease := fs.String("lease", "", "lease handle")
	port := fs.Int("port", 0, "certified lease port")
	pid := fs.Int("pid", 0, "certified daemon PID")
	birth := fs.String("birth", "", "certified process start time")
	compat := fs.Bool("v0100", false, "use protocol 2")
	uml := fs.Bool("uml", false, "use the certified UML guest router on loopback port 2022")
	pool := fs.Int("pool", 4, "legs kept open (idle plus paired)")
	ttl := fs.Duration("ttl", 30*time.Minute, "exit after this long")
	buf := fs.Int("buf", 256*1024, "read buffer / max frame size")
	ping := fs.Duration("ping", 25*time.Second, "WebSocket ping interval per leg (0: off); a leg silent for 3 intervals is redialed")
	quit := fs.Int("quit-after", 3, "exit after this many refusals in a row that mean the lease is gone (401/403/404/410)")
	park := fs.Duration("park", 45*time.Second, "park deadline used until the relay announces its own (\"park:\" at pairing)")
	coalesce := fs.Duration("coalesce", 2*time.Millisecond, "after a target read, keep reading what is immediately available for at most this long (up to 1 MiB) before sending (0: off)")
	chaos := fs.Duration("chaos-every", 0, "TEST ONLY: drop a random active leg about this often (0: off)")
	trace := fs.Bool("trace", false, "TEST ONLY: log every control frame a session receives (no sids)")
	lingerPark := fs.Bool("linger-park", false, "build-2 behaviour (fallback): a session whose target has ended waits for the peer's fin or the relay's park deadline (default: build 3 ends it with a clean 1000 once the target is gone and its stream is acked)")
	goneGrace := fs.Duration("gone-grace", defaultGoneGrace, "build 3: after the target's stream ended and was acked, wait at most this long for the peer's fin (while the target takes no bytes) before ending the session; at once when the peer's leg is parked (0 or negative: the default 2s)")
	goneQuiet := fs.String("gone-quiet", "ssh", "build 4: which targets may end on quiescence after their stream ended and was acked: ssh (default: only a target that began with an SSH version line; SSH has no half-close), any (build-3 fallback: every target), off (only a failed write or the peer's fin)")
	noReadyCap := fs.Bool("no-ready-cap", false, "build-3 behaviour (fallback): do not advertise X-DBR-Caps: ready, and send no \"ready\" after the target dial (default: build 4 advertises it; the relay then re-pairs the PC to another idle leg if this one never answers)")
	lendAfter := fs.Duration("lend-after", 3*time.Second, "build 4: a session held this long (the PC's leg is gone) frees its pool slot so the pool refills, and keeps waiting for a resume or the park deadline (0: off, build 3)")
	lendMax := fs.Int("lend-max", -1, "build 4: at most this many pool slots lent at once (default: -pool)")
	fs.Parse(args)
	dial := dialLease
	if *uml {
		dial = dialGuest
	}
	dialTarget := func() (net.Conn, error) { return dial(*lease, certifiedDaemon{*port, *pid, *birth}) }
	if *goneQuiet != "ssh" && *goneQuiet != "any" && *goneQuiet != "off" {
		log.Fatal("ws-dial: -gone-quiet must be ssh, any or off")
	}
	if *lendMax < 0 {
		*lendMax = *pool
	}
	traceCtl = *trace
	if *buf != 256*1024 {
		log.Printf("note: -buf is ignored by protocol 3 (frames adapt to the link, at most %d bytes)", frameMax)
	}
	if !strings.HasPrefix(*rawURL, "wss://") {
		log.Fatal("ws-dial: -url must be wss:// (no plain ws: it would send the token and session id in clear)")
	}
	if u, err := url.Parse(*rawURL); err == nil {
		addRedactHost(u.Hostname())
	}
	for _, k := range []string{"HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"} {
		if p, err := url.Parse(os.Getenv(k)); err == nil && p != nil {
			addRedactHost(p.Hostname())
		}
	}
	endMode := fmt.Sprintf("target-gone end after %v, quiescence for %s targets", *goneGrace, *goneQuiet)
	if *lingerPark {
		endMode = "linger-park (build 2)"
	}
	caps := "ready cap"
	if *noReadyCap || *compat {
		caps = "no ready cap (build 3)"
	}
	lendMode := fmt.Sprintf("lend a held session's slot after %v (at most %d)", *lendAfter, *lendMax)
	if *lendAfter <= 0 {
		lendMode = "no slot lending (build 3)"
	}
	log.Printf("%s ws-dial: pool %d, lease port %d, %s, %s, %s", version, *pool, *port, endMode, caps, lendMode)
	if *chaos > 0 {
		log.Printf("CHAOS: dropping a random active leg about every %v (test knob)", *chaos)
		go chaosLoop(*chaos)
	}
	tok := *token
	if tok == "" {
		tok = os.Getenv("DBR_TOKEN")
	}
	deadline := time.Now().Add(*ttl)
	go func() { time.Sleep(time.Until(deadline)); os.Exit(0) }()
	sem := make(chan struct{}, *pool)
	var mu sync.Mutex
	dead, fails := 0, 0
	// A resume dial reuses the session's pool slot: it never waits for the pool, and the pool refills alone.
	capHdr := "X-DBR-Caps: ready\r\n" // build 4 (SPEC-0.10.1-b4): this leg sends "ready" once its target is dialed
	if *noReadyCap || *compat {
		capHdr = ""
	}
	resumeDialX := func(sid string, rx int64, more string) (*wsConn, error) {
		extra := "X-DBR-Resume: " + sid + "\r\nX-DBR-Rx: " + strconv.FormatInt(rx, 10) + "\r\n" + capHdr + more
		return dialWS(*rawURL, tok, "3", extra)
	}
	resumeDial := func(sid string, rx int64) (*wsConn, error) { return resumeDialX(sid, rx, "") }
	cfg := sessCfg{park: *park, coalesce: *coalesce, ping: *ping, dial: resumeDial, lingerPark: *lingerPark, goneGrace: *goneGrace,
		goneQuiet: *goneQuiet, lendAfter: *lendAfter, dialX: resumeDialX}
	var lent atomic.Int64 // pool slots lent by held sessions (build 4)
	for time.Now().Before(deadline) {
		sem <- struct{}{}
		go func() {
			release := sync.OnceFunc(func() { <-sem })
			defer release()
			t := time.Now()
			proto := "3"
			if *compat {
				proto = "2"
			}
			w, err := dialWS(*rawURL, tok, proto, capHdr)
			if err == nil {
				log.Printf("leg open via wss in %v", time.Since(t).Round(time.Millisecond))
			} else {
				log.Printf("dial wss failed: %s", safeErr(err))
			}
			if err != nil {
				var rf errRefused
				wait := 3 * time.Second
				mu.Lock()
				if errors.As(err, &rf) && (rf.code == 401 || rf.code == 403 || rf.code == 404 || rf.code == 410) {
					dead++
					if dead >= *quit {
						log.Printf("lease refused %d times in a row; exiting", dead)
						mu.Unlock()
						os.Exit(3)
					}
				} else if errors.As(err, &rf) && rf.code == 429 {
					wait = 5 * time.Second
				} else {
					fails++
					wait = time.Duration(min(60, 3<<min(fails, 5))) * time.Second
				}
				mu.Unlock()
				time.Sleep(wait)
				return
			}
			mu.Lock()
			dead, fails = 0, 0
			mu.Unlock()
			if *compat {
				legBridge(w, dialTarget, *buf, *ping)
				return
			}
			c := cfg
			var didLend atomic.Bool
			c.lend = func() bool {
				if lent.Add(1) > int64(*lendMax) {
					lent.Add(-1)
					return false
				}
				didLend.Store(true)
				release() // the pool refills an idle leg; the deferred release is then a no-op
				return true
			}
			legBridge3(w, dialTarget, c, capHdr != "")
			if didLend.Load() {
				lent.Add(-1)
			}
		}()
	}
}

// keepAlive pings the relay every interval (pings are answered by the Cloudflare runtime without waking the
// Durable Object, and are not billed) and arms a read deadline of three intervals, refreshed by every frame.
func keepAlive(w *wsConn, every time.Duration, stop chan struct{}) {
	if every <= 0 {
		return
	}
	w.c.SetReadDeadline(time.Now().Add(3 * every))
	go func() {
		t := time.NewTicker(every)
		defer t.Stop()
		for {
			select {
			case <-stop:
				return
			case <-t.C:
				if w.writeMasked(0x9, []byte("k")) != nil {
					return
				}
			}
		}
	}()
}

// gate pauses the target reader while the relay says "pause" (its queue toward the far end is full) and
// releases it on "resume", so TCP backpressure reaches the target instead of the relay's memory.
type gate struct {
	mu     sync.Mutex
	c      *sync.Cond
	paused bool
	closed bool
}

func newGate() *gate {
	g := &gate{}
	g.c = sync.NewCond(&g.mu)
	return g
}

func (g *gate) set(paused bool) {
	g.mu.Lock()
	g.paused = paused
	g.mu.Unlock()
	g.c.Broadcast()
}

func (g *gate) wait() {
	g.mu.Lock()
	for g.paused && !g.closed {
		g.c.Wait()
	}
	g.mu.Unlock()
}

func (g *gate) close() {
	g.mu.Lock()
	g.closed = true
	g.mu.Unlock()
	g.c.Broadcast()
}

// credit is the relay's send window toward the PC: "credit:+N" frames add N bytes. It is off until the first
// credit frame, so an older relay that sends none sees the original unwindowed behaviour.
type credit struct {
	mu     sync.Mutex
	c      *sync.Cond
	on     bool
	avail  int64
	closed bool
}

func newCredit() *credit {
	k := &credit{}
	k.c = sync.NewCond(&k.mu)
	return k
}

func (k *credit) add(frame []byte) bool {
	s := string(frame)
	if !strings.HasPrefix(s, "credit:+") {
		return false
	}
	var n int64
	if _, err := fmt.Sscanf(s[len("credit:+"):], "%d", &n); err != nil || n <= 0 {
		return true
	}
	k.mu.Lock()
	k.on = true
	k.avail += n
	k.mu.Unlock()
	k.c.Broadcast()
	return true
}

// take blocks until some window is open and returns how many bytes may be read (at most max); 0 means closed.
func (k *credit) take(max int) int {
	k.mu.Lock()
	defer k.mu.Unlock()
	for k.on && k.avail <= 0 && !k.closed {
		k.c.Wait()
	}
	if k.closed {
		return 0
	}
	if !k.on || k.avail >= int64(max) {
		return max
	}
	return int(k.avail)
}

func (k *credit) spend(n int) {
	k.mu.Lock()
	if k.on {
		k.avail -= int64(n)
	}
	k.mu.Unlock()
}

func (k *credit) close() {
	k.mu.Lock()
	k.closed = true
	k.mu.Unlock()
	k.c.Broadcast()
}

// legBridge3 waits for pairing ("sid:", "win:", "go"), dials the target and runs one protocol-3 session over
// this leg and its resumed replacements.
func legBridge3(w *wsConn, dialTarget func() (net.Conn, error), cfg sessCfg, readyCap bool) {
	defer w.c.Close()
	stop := make(chan struct{})
	keepAlive(w, cfg.ping, stop)
	sid, W, park, pg := "", 0, cfg.park, ""
	for {
		op, p, err := readPeerFrame(w.r, false)
		if err != nil {
			close(stop)
			return
		}
		if cfg.ping > 0 {
			w.c.SetReadDeadline(time.Now().Add(3 * cfg.ping))
		}
		if op == 0x9 {
			w.writeMasked(0xA, p)
			continue
		}
		if op == 0x8 {
			close(stop)
			return
		}
		if op != 0x1 {
			continue
		}
		t := string(p)
		if strings.HasPrefix(t, "sid:") {
			sid = t[4:]
		} else if strings.HasPrefix(t, "win:") {
			W, _ = strconv.Atoi(t[4:])
		} else if strings.HasPrefix(t, "park:") {
			if ms, err := strconv.Atoi(t[5:]); err == nil && ms > 0 {
				park = time.Duration(ms) * time.Millisecond
			}
		} else if strings.HasPrefix(t, "pg:") && len(t) <= 3+32 {
			pg = t[3:] // build 4: the pairing generation, echoed on resume dials (X-DBR-Pg)
		} else if t == "go" {
			break
		}
	}
	close(stop) // the session runs its own keepalive per leg
	if len(sid) != 48 || W <= 0 {
		log.Printf("leg: paired without a build-2 sid/win: the relay does not speak this protocol 3")
		w.writeMasked(0x8, []byte{byte(codeAbandon >> 8), byte(codeAbandon & 0xFF)})
		return
	}
	cfg.park = park
	if pg != "" && cfg.dialX != nil {
		dx, hdr := cfg.dialX, "X-DBR-Pg: "+pg+"\r\n"
		cfg.dial = func(sid string, rx int64) (*wsConn, error) { return dx(sid, rx, hdr) }
	}
	var up net.Conn = deadTarget{}
	refused := false
	if c, err := dialTarget(); err != nil {
		refused = true
		log.Printf("leg: target dial failed: %s (the session ends at once with an empty stream)", safeErr(err))
	} else {
		up = c
		if readyCap {
			// Build 4 (SPEC-0.10.1-b4): tell the relay this leg is alive and its target is dialed; it holds the PC's
			// bytes until then, and re-pairs the PC to another idle leg if this never arrives. (After a failed dial the
			// session's own first frame, x.fin:0, proves the leg alive just as well.)
			w.writeMasked(0x1, []byte("ready"))
		}
	}
	s := newSess(sid, W, up, cfg)
	if refused {
		s.targetGone = true // a refused dial is proof the target is gone both ways: end once our empty stream is acked
	}
	chaosRegister(s, true)
	t0 := time.Now()
	err := s.run(w)
	chaosRegister(s, false)
	res := "ok"
	if err != nil {
		res = "error: " + safeErr(err)
	} else if s.moved {
		res = "moved (4007: the relay gave the PC to another leg; this one did not prove alive in time)" // build 4
	} else if refused {
		res = "target refused (dial failed; the session ended with an empty stream)" // build 4 (n6): not "ok"
	} else if s.idleEnd {
		res = "ok (idle reaped)"
	} else if s.targetEnd {
		res = "ok (target gone)"
	}
	s.mu.Lock()
	rx, dup := s.delivered, s.dupBytes.Load()
	s.mu.Unlock()
	log.Printf("session end: %s after %v; to relay %d B in %d frames, from relay %d B (%d B re-sent and dropped); win %d; cuts %d, resumes %d, watchdog pings %d aborts %d, chaos %d; close codes %v (session %d)",
		res, time.Since(t0).Round(time.Millisecond), s.bytesOut.Load(), s.framesOut.Load(), rx, dup, W,
		s.cuts.Load(), s.resumes.Load(), s.wdPings.Load(), s.wdAborts.Load(), s.chaosAborts.Load(), s.codes, s.num)
}

// legBridge is the protocol-2 bridge of ws-dial 0.0.2-rdv, kept for reference (not used by 0.0.3).
func legBridge(w *wsConn, dialTarget func() (net.Conn, error), bufSize int, ping time.Duration) {
	defer w.c.Close()
	stop := make(chan struct{})
	defer close(stop)
	keepAlive(w, ping, stop)
	cr := newCredit()
	defer cr.close()
	var closing atomic.Bool
	fresh := func() {
		if ping > 0 && !closing.Load() {
			w.c.SetReadDeadline(time.Now().Add(3 * ping))
		}
	}
	// Wait for the pairing signal (a text frame) before dialing the target.
	for {
		op, p, err := readPeerFrame(w.r, false)
		if err != nil {
			return
		}
		fresh()
		if op == 0x9 {
			w.writeMasked(0xA, p)
			continue
		}
		if op == 0x8 {
			return
		}
		if op == 0x1 && cr.add(p) {
			continue
		}
		if op == 0x1 && string(p) == "go" {
			break
		}
	}
	up, err := dialTarget()
	if err != nil {
		log.Printf("leg: target dial failed: %v", err)
		return
	}
	defer up.Close()
	t0 := time.Now()
	var sent, recv atomic.Int64
	var tErr, wErr atomic.Value
	g := newGate()
	defer g.close()
	tdone := make(chan struct{}) // target side ended: our close frame is sent
	wdone := make(chan struct{}) // relay side ended
	go func() {
		b := make([]byte, bufSize)
		for {
			g.wait()
			k := cr.take(len(b))
			if k == 0 {
				break
			}
			n, err := up.Read(b[:k])
			cr.spend(n)
			if n > 0 {
				if werr := w.writeMasked(0x2, b[:n]); werr != nil {
					tErr.Store("relay write: " + werr.Error())
					break
				}
				sent.Add(int64(n))
			}
			if err != nil {
				tErr.Store("target read: " + err.Error())
				break
			}
		}
		w.writeMasked(0x8, nil)
		close(tdone)
	}()
	go func() {
		for {
			op, p, err := readPeerFrame(w.r, false)
			if err != nil {
				wErr.Store("relay read: " + err.Error())
				break
			}
			if op == 0x8 {
				code := 0
				if len(p) >= 2 {
					code = int(p[0])<<8 | int(p[1])
				}
				wErr.Store(fmt.Sprintf("relay close %d", code))
				break
			}
			fresh()
			if op == 0x2 || op == 0x0 {
				recv.Add(int64(len(p)))
				if _, err := up.Write(p); err != nil {
					wErr.Store("target write: " + err.Error())
					break
				}
			} else if op == 0x9 {
				w.writeMasked(0xA, p)
			} else if op == 0x1 && !cr.add(p) {
				switch string(p) {
				case "pause":
					g.set(true)
				case "resume":
					g.set(false)
				case "eof":
					// The far side is done sending: pass the end on to the target and keep relaying its
					// answer until it closes (the relay closes this leg if it never does).
					if tc, ok := up.(*net.TCPConn); ok {
						tc.CloseWrite()
					}
				}
			}
		}
		close(wdone)
	}()
	first := "relay"
	defer func() {
		t, _ := tErr.Load().(string)
		r, _ := wErr.Load().(string)
		log.Printf("leg end: %s side first after %v; to relay %d B, from relay %d B; target[%s] relay[%s]",
			first, time.Since(t0).Round(time.Millisecond), sent.Load(), recv.Load(), t, r)
	}()
	select {
	case <-wdone:
	case <-tdone:
		first = "target"
		// Wait for the relay's close frame before closing the socket: closing with unread frames (credits,
		// pongs) in the receive buffer sends a TCP reset, and the edge then drops the stream's last frames.
		closing.Store(true)
		w.c.SetReadDeadline(time.Now().Add(10 * time.Second))
		<-wdone
	}
}
