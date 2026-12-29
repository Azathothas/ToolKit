package main

// Tests for ws-dial 0.0.3's protocol-3 session: the ring, offsets, window, acks, fin/half-close, hold/resume,
// resumed + x.rx, refusals and frame coalescing. The test plays the relay over loopback TCP with real WebSocket
// frames (server frames unmasked, as from the Worker) and a loopback TCP target.
//
//	go test ./...

import (
	"bufio"
	"bytes"
	"crypto/rand"
	"errors"
	"io"
	"net"
	"os"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestRing(t *testing.T) {
	r := newRing(10)
	if n := r.write([]byte("abcdefghijkl")); n != 10 {
		t.Fatalf("write %d", n)
	}
	buf := make([]byte, 20)
	if n := r.read(3, buf); string(buf[:n]) != "defghij" {
		t.Fatalf("read %q", buf[:n])
	}
	r.trim(4)
	if r.free() != 4 {
		t.Fatalf("free %d", r.free())
	}
	if n := r.write([]byte("KLMNOP")); n != 4 { // wraps around
		t.Fatalf("write %d", n)
	}
	if n := r.read(4, buf); string(buf[:n]) != "efghijKLMN" {
		t.Fatalf("wrapped read %q", buf[:n])
	}
	if n := r.read(14, buf); n != 0 {
		t.Fatalf("read at end %d", n)
	}
	r.trim(100) // clamped
	if r.base != 14 || r.free() != 10 {
		t.Fatalf("trim clamp base %d free %d", r.base, r.free())
	}
	defer func() {
		if recover() == nil {
			t.Fatal("read below base did not panic")
		}
	}()
	r.read(2, buf)
}

func tcpPair(t *testing.T) (net.Conn, net.Conn) {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	ch := make(chan net.Conn, 1)
	go func() {
		c, _ := l.Accept()
		ch <- c
	}()
	a, err := net.Dial("tcp", l.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	return a, <-ch
}

// relay is the test's side of one leg.
type relay struct {
	t  *testing.T
	c  net.Conn
	br *bufio.Reader
}

func newLeg(t *testing.T) (*wsConn, *relay) {
	a, b := tcpPair(t)
	return &wsConn{c: a, r: bufio.NewReader(a)}, &relay{t: t, c: b, br: bufio.NewReader(b)}
}

func (r *relay) send(s string) {
	r.t.Helper()
	if err := writeFrame(r.c, 0x1, []byte(s)); err != nil {
		r.t.Fatal(err)
	}
}

func (r *relay) sendData(p []byte) {
	r.t.Helper()
	if err := writeFrame(r.c, 0x2, p); err != nil {
		r.t.Fatal(err)
	}
}

// patience is the limit for everything that has to come. It is long, because it only ends a test that has failed: how
// fast a frame, an end or a process comes is a matter of the computer, and no test may read a fault out of that.
const patience = 30 * time.Second

func isAck(op byte, p []byte) bool { return op == 0x1 && strings.HasPrefix(string(p), "x.ack:") }

// next returns the next data or text frame (skipping pings, pongs and the watchdog's "ping"), or op 0 on timeout.
func (r *relay) next(timeout time.Duration) (byte, []byte) {
	r.t.Helper()
	r.c.SetReadDeadline(time.Now().Add(timeout))
	for {
		op, p, err := readFrame(r.br)
		if err != nil {
			var ne net.Error
			if errors.As(err, &ne) && ne.Timeout() {
				return 0, nil
			}
			r.t.Fatalf("relay read: %v", err)
		}
		if op == 0x9 || op == 0xA || (op == 0x1 && string(p) == "ping") {
			continue
		}
		return op, p
	}
}

// quiet returns the first frame other than an x.ack within d (op 0: none), for "nothing may be sent" checks.
func (r *relay) quiet(d time.Duration) (byte, []byte) {
	r.t.Helper()
	end := time.Now().Add(d)
	for {
		left := time.Until(end)
		if left <= 0 {
			return 0, nil
		}
		op, p := r.next(left)
		if isAck(op, p) {
			continue
		}
		return op, p
	}
}

// expectText wants this text next. An ack comes when its timer says so, at any place, so it counts only if it is wanted.
func (r *relay) expectText(want string) {
	r.t.Helper()
	op, p := r.next(patience)
	for isAck(op, p) && !strings.HasPrefix(want, "x.ack:") {
		op, p = r.next(patience)
	}
	if op != 0x1 || string(p) != want {
		r.t.Fatalf("want text %q, got op %d %q", want, op, trunc(p))
	}
}

// readData reads data frames until n bytes arrived (failing on text other than an ack) and returns them.
func (r *relay) readData(n int) []byte {
	r.t.Helper()
	var out []byte
	for len(out) < n {
		op, p := r.next(patience)
		if isAck(op, p) {
			continue
		}
		if op != 0x2 {
			r.t.Fatalf("want data (have %d of %d), got op %d %q", len(out), n, op, trunc(p))
		}
		out = append(out, p...)
	}
	if len(out) != n {
		r.t.Fatalf("data overshoot: %d of %d", len(out), n)
	}
	return out
}

func trunc(p []byte) string {
	if len(p) > 40 {
		return string(p[:40]) + "..."
	}
	return string(p)
}

const testSID = "0123456789abcdef" + "0123456789abcdef"

type harness struct {
	s      *sess
	leg    *relay
	tgt    net.Conn // the test's end of the target connection
	done   chan error
	dials  chan [2]string // (sid, rx) of each resume dial
	next   chan *wsConn   // legs handed to resume dials
	refuse int
	mu     sync.Mutex
}

func start(t *testing.T, W int, coalesce time.Duration) *harness {
	t.Helper()
	return startWith(t, W, coalesce, nil)
}

// startWith is start with a hook to adjust the session config (build 3: lingerPark, goneGrace).
func startWith(t *testing.T, W int, coalesce time.Duration, adjust func(*sessCfg)) *harness {
	t.Helper()
	sessEnd, tgt := tcpPair(t)
	return startOn(t, W, coalesce, adjust, sessEnd, tgt)
}

// startOn is startWith on a given target: sessEnd is the session's end of it, tgt the test's.
func startOn(t *testing.T, W int, coalesce time.Duration, adjust func(*sessCfg), sessEnd, tgt net.Conn) *harness {
	t.Helper()
	w, leg := newLeg(t)
	h := &harness{leg: leg, tgt: tgt, done: make(chan error, 1), dials: make(chan [2]string, 8), next: make(chan *wsConn, 8)}
	cfg := sessCfg{park: 3 * time.Second, coalesce: coalesce, dial: func(sid string, rx int64) (*wsConn, error) {
		h.dials <- [2]string{sid, strconv.FormatInt(rx, 10)}
		h.mu.Lock()
		refuse := h.refuse
		h.mu.Unlock()
		if refuse != 0 {
			return nil, errRefused{refuse}
		}
		select {
		case nw := <-h.next:
			return nw, nil
		case <-time.After(2 * time.Second):
			return nil, errors.New("no leg")
		}
	}}
	if adjust != nil {
		adjust(&cfg)
	}
	h.s = newSess(testSID, W, sessEnd, cfg)
	go func() { h.done <- h.s.run(w) }()
	t.Cleanup(func() { leg.c.Close(); tgt.Close() })
	return h
}

func (h *harness) wait(t *testing.T) error {
	t.Helper()
	select {
	case err := <-h.done:
		return err
	case <-time.After(patience):
		t.Fatal("session did not end")
		return nil
	}
}

func random(n int) []byte {
	b := make([]byte, n)
	rand.Read(b)
	return b
}

// Window, acks, ring trim, fin and the clean close.
func TestWindowAckFinClose(t *testing.T) {
	const W = 64 << 10
	h := start(t, W, 0)
	src := random(200 << 10)
	go func() { h.tgt.Write(src); h.tgt.(*net.TCPConn).CloseWrite() }()
	var got []byte
	for len(got) < len(src) {
		got = append(got, h.leg.readData(min(W, len(src)-len(got)))...)
		if len(got) < len(src) {
			if op, p := h.leg.next(300 * time.Millisecond); op != 0 { // window full: nothing more until an ack
				t.Fatalf("sent past the window at %d: op %d %q", len(got), op, trunc(p))
			}
		}
		h.leg.send("x.ack:" + strconv.Itoa(len(got)-len(got)%1000)) // a partial ack opens part of the window
		if len(got) < len(src) {
			h.leg.send("x.ack:" + strconv.Itoa(len(got)))
		}
	}
	h.leg.expectText("x.fin:" + strconv.Itoa(len(src)))
	if !bytes.Equal(got, src) {
		t.Fatal("stream bytes differ")
	}
	// the peer's own stream: 1000 bytes then its fin; ws-dial delivers, half-closes the target and acks
	peer := random(1000)
	h.leg.sendData(peer)
	h.leg.send("x.fin:1000")
	h.leg.expectText("x.ack:1000")
	h.tgt.SetReadDeadline(time.Now().Add(patience))
	all := make([]byte, 0, 1000)
	tmp := make([]byte, 4096)
	for {
		n, err := h.tgt.Read(tmp)
		all = append(all, tmp[:n]...)
		if err != nil {
			break // EOF: the half-close reached the target
		}
	}
	if !bytes.Equal(all, peer) {
		t.Fatalf("target got %d bytes", len(all))
	}
	h.leg.send("x.ack:" + strconv.Itoa(len(src)))
	op, p := h.leg.next(patience)
	if op != 0x8 || len(p) < 2 || int(p[0])<<8|int(p[1]) != 1000 {
		t.Fatalf("want close 1000, got op %d %v", op, p)
	}
	writeFrame(h.leg.c, 0x8, p[:2])
	if err := h.wait(t); err != nil {
		t.Fatal(err)
	}
	if h.s.r.base != int64(len(src)) || h.s.acked != int64(len(src)) {
		t.Fatalf("ring base %d acked %d", h.s.r.base, h.s.acked)
	}
}

// hold stops new frames; resume:<n> rewinds, answers x.rx first, then retransmits from n.
func TestHoldResume(t *testing.T) {
	h := start(t, 1<<20, 0)
	src := random(300 << 10)
	go h.tgt.Write(src[:100<<10])
	h.leg.readData(100 << 10)
	peer := random(5000)
	h.leg.sendData(peer)
	h.waitDelivered(t, 5000)
	h.leg.send("hold")
	h.until(t, "the hold", func(s *sess) bool { return s.held })
	go h.tgt.Write(src[100<<10:])
	if op, p := h.leg.quiet(300 * time.Millisecond); op != 0 {
		t.Fatalf("frame while held: op %d %q", op, trunc(p))
	}
	h.leg.send("resume:40000") // the peer has only 40000 of the 100 KiB
	if op, p := h.leg.quiet(patience); op != 0x1 || string(p) != "x.rx:5000" {
		t.Fatalf("want x.rx:5000 first, got op %d %q", op, trunc(p))
	}
	got := h.leg.readData(len(src) - 40000)
	if !bytes.Equal(got, src[40000:]) {
		t.Fatal("retransmission does not start at the resume offset")
	}
	if h.s.acked != 40000 || h.s.r.base != 40000 {
		t.Fatalf("acked %d base %d", h.s.acked, h.s.r.base)
	}
	h.leg.send("resume:999999999") // outside the ring: a protocol error ends the session
	if err := h.wait(t); err == nil || !strings.Contains(err.Error(), "outside the replay ring") {
		t.Fatalf("want ring error, got %v", err)
	}
}

// until waits for a state of the session (ok is called with s.mu held). What the test has sent or read does not say how
// far the session is: its goroutines read a frame, and count what they wrote, at some later moment.
func (h *harness) until(t *testing.T, what string, ok func(*sess) bool) {
	t.Helper()
	for end := time.Now().Add(patience); ; time.Sleep(time.Millisecond) {
		h.s.mu.Lock()
		yes := ok(h.s)
		h.s.mu.Unlock()
		if yes {
			return
		}
		if time.Now().After(end) {
			t.Fatalf("the session never had %s", what)
		}
	}
}

// waitDelivered waits until the session has counted n bytes as written. The target has them a moment earlier, and a
// leg cut in that moment reports the older count: the peer sends them again and onData drops them.
func (h *harness) waitDelivered(t *testing.T, n int64) {
	t.Helper()
	h.until(t, "delivered "+strconv.FormatInt(n, 10), func(s *sess) bool { return s.delivered == n })
}

// A cut leg is redialed with the received count; after "resumed" nothing is sent until x.rx:<m>.
func TestCutResumedXrx(t *testing.T) {
	h := start(t, 1<<20, 0)
	src := random(200 << 10)
	go h.tgt.Write(src[:80<<10])
	h.leg.readData(80 << 10)
	peer := random(7777)
	h.leg.sendData(peer)
	h.tgt.SetReadDeadline(time.Now().Add(patience))
	buf := make([]byte, 7777)
	if _, err := ioReadFull(h.tgt, buf); err != nil || !bytes.Equal(buf, peer) {
		t.Fatalf("target: %v", err)
	}
	h.waitDelivered(t, 7777)
	w2, leg2 := newLeg(t)
	h.next <- w2
	h.leg.c.Close() // cut: no close frame
	d := <-h.dials
	if d[0] != testSID || d[1] != "7777" {
		t.Fatalf("resume dial %v", d)
	}
	leg2.send("sid:" + testSID)
	leg2.send("win:1048576")
	leg2.send("resumed")
	go h.tgt.Write(src[80<<10:])
	if op, p := leg2.quiet(300 * time.Millisecond); op != 0 {
		t.Fatalf("sent before x.rx: op %d %q", op, trunc(p))
	}
	leg2.send("x.rx:50000")
	got := leg2.readData(len(src) - 50000)
	if !bytes.Equal(got, src[50000:]) {
		t.Fatal("resumed stream does not start at x.rx")
	}
	if h.s.resumes.Load() != 1 || h.s.cuts.Load() != 1 {
		t.Fatalf("resumes %d cuts %d", h.s.resumes.Load(), h.s.cuts.Load())
	}
	leg2.c.Close()
}

// 404 (and 403) on resume is final: the session ends with an error and the target is closed.
func TestResumeRefused(t *testing.T) {
	h := start(t, 1<<20, 0)
	h.mu.Lock()
	h.refuse = 404
	h.mu.Unlock()
	h.leg.c.Close()
	err := h.wait(t)
	if err == nil || !strings.Contains(err.Error(), "404") {
		t.Fatalf("want refusal, got %v", err)
	}
	h.tgt.SetReadDeadline(time.Now().Add(patience))
	if _, err := h.tgt.Read(make([]byte, 1)); err == nil || errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatalf("target still open: %v", err)
	}
}

// 4002 from the relay is final; a fin that does not match the received count is a protocol error (1011).
func TestSessionLostAndBadFin(t *testing.T) {
	h := start(t, 1<<20, 0)
	writeFrame(h.leg.c, 0x8, []byte{0x0F, 0xA2}) // 4002
	if err := h.wait(t); err == nil || !strings.Contains(err.Error(), "4002") {
		t.Fatalf("want 4002, got %v", err)
	}
	h2 := start(t, 1<<20, 0)
	h2.leg.sendData([]byte("abc"))
	h2.leg.send("x.fin:5")
	if err := h2.wait(t); err == nil || !strings.Contains(err.Error(), "fin at 5") {
		t.Fatalf("want fin error, got %v", err)
	}
}

// burstTarget is a target whose pieces and whose clock belong to the test. It hands out the pieces of a burst one by
// one. After the last one a read with a deadline ends as if that had passed, and a read without one waits for the next
// burst. It notes the deadlines, so the length of the window is checked without waiting for it.
type burstTarget struct {
	deadTarget
	bursts    chan [][]byte
	rest      [][]byte
	deadline  time.Time
	deadlines []time.Time
}

func (b *burstTarget) SetReadDeadline(at time.Time) error {
	if b.deadline = at; !at.IsZero() {
		b.deadlines = append(b.deadlines, at)
	}
	return nil
}

func (b *burstTarget) Read(p []byte) (int, error) {
	if len(b.rest) == 0 {
		if !b.deadline.IsZero() {
			return 0, os.ErrDeadlineExceeded
		}
		next, more := <-b.bursts
		if !more {
			return 0, io.EOF
		}
		b.rest = next
	}
	n := copy(p, b.rest[0])
	b.rest = b.rest[1:]
	return n, nil
}

// Coalescing: the pieces that a target writes within the window leave as one frame, and without a window each piece
// leaves at once. The relay side counts the frames, and no clock has a part in it.
func TestCoalesce(t *testing.T) {
	const pieces, window = 64, 250 * time.Millisecond
	frames := func(window time.Duration, burst int) (int, []time.Time) {
		w, leg := newLeg(t)
		defer leg.c.Close()
		target := &burstTarget{bursts: make(chan [][]byte)}
		s := newSess(testSID, 1<<20, target, sessCfg{park: time.Second, coalesce: window})
		s.cur = w
		go s.sender()
		ended := make(chan struct{})
		go func() { s.targetReader(); close(ended) }()
		count := 0
		for sent := 0; sent < pieces; sent += burst {
			want := random(burst * 4096)
			var parts [][]byte
			for i := 0; i < burst; i++ {
				parts = append(parts, want[i*4096:(i+1)*4096])
			}
			target.bursts <- parts
			var got []byte
			for len(got) < len(want) { // the next burst waits until this one is here
				op, p := leg.next(20 * time.Second)
				if op != 0x2 {
					t.Fatalf("want data, got op %d %q", op, trunc(p))
				}
				got = append(got, p...)
				count++
			}
			if !bytes.Equal(got, want) {
				t.Fatal("stream bytes differ")
			}
		}
		close(target.bursts)
		<-ended
		s.mu.Lock()
		s.stopped = true
		s.cond.Broadcast()
		s.mu.Unlock()
		return count, target.deadlines
	}
	if off, deadlines := frames(0, 1); off != pieces || len(deadlines) != 0 {
		t.Fatalf("without a window: %d frames for %d pieces, %d deadlines", off, pieces, len(deadlines))
	}
	from := time.Now()
	on, deadlines := frames(window, 16)
	to := time.Now()
	if on != pieces/16 {
		t.Fatalf("the window did not join the pieces of a burst: %d frames for %d bursts", on, pieces/16)
	}
	for _, at := range deadlines { // the window is as long as it was asked for
		if at.Before(from.Add(window)) || at.After(to.Add(window)) {
			t.Fatalf("a window ended at %v, not %v after its first piece", at.Sub(from), window)
		}
	}
	if len(deadlines) == 0 {
		t.Fatal("no window was set")
	}
}

func ioReadFull(c net.Conn, b []byte) (int, error) {
	n := 0
	for n < len(b) {
		m, err := c.Read(b[n:])
		n += m
		if err != nil {
			return n, err
		}
	}
	return n, nil
}

// Watchdog: silence counts only while active (an idle leg with an old last frame is not aborted when it becomes
// active), and an active leg that hears nothing is pinged at 4 s and dropped at 6 s, then resumed.
func TestWatchdog(t *testing.T) {
	h := start(t, 1<<20, 0)
	h.s.lastRx.Store(time.Now().Add(-time.Minute).UnixNano()) // as after a long idle hold
	time.Sleep(300 * time.Millisecond)
	go h.tgt.Write([]byte("request"))
	if got := h.leg.readData(7); string(got) != "request" {
		t.Fatalf("got %q", got)
	}
	time.Sleep(time.Second) // active now (sent > acked) and still silent: but only for ~1 s
	if n := h.s.wdAborts.Load(); n != 0 {
		t.Fatalf("aborted an idle-then-active leg: %d", n)
	}
	w2, leg2 := newLeg(t)
	h.next <- w2
	var sawPing bool
	h.leg.c.SetReadDeadline(time.Now().Add(patience))
	for {
		op, p, err := readFrame(h.leg.br)
		if err != nil {
			break // the watchdog dropped the leg
		}
		if op == 0x1 && string(p) == "ping" {
			sawPing = true
		}
	}
	select {
	case d := <-h.dials:
		if d[1] != "0" {
			t.Fatalf("resume dial %v", d)
		}
	case <-time.After(patience):
		t.Fatal("no resume dial after the watchdog abort")
	}
	if !sawPing || h.s.wdAborts.Load() != 1 || h.s.wdPings.Load() < 1 {
		t.Fatalf("ping %v aborts %d pings %d", sawPing, h.s.wdAborts.Load(), h.s.wdPings.Load())
	}
	leg2.c.Close()
}

// ---- build 2

// frameReader collects the relay side's frames in the background: acks advance acked, texts go to a channel.
type frameReader struct {
	mu     sync.Mutex
	acked  int64
	texts  chan string
	closed chan []byte
}

func readFrames(r *relay) *frameReader {
	fr := &frameReader{texts: make(chan string, 64), closed: make(chan []byte, 1)}
	r.c.SetReadDeadline(time.Time{}) // the limit of the last next() is not one for what comes now
	go func() {
		for {
			op, p, err := readFrame(r.br)
			if err != nil {
				close(fr.closed)
				return
			}
			switch {
			case op == 0x8:
				fr.closed <- p
				return
			case op == 0x1 && strings.HasPrefix(string(p), "x.ack:"):
				n, _ := strconv.ParseInt(string(p[6:]), 10, 64)
				fr.mu.Lock()
				fr.acked = max(fr.acked, n)
				fr.mu.Unlock()
			case op == 0x1 && string(p) != "ping":
				fr.texts <- string(p)
			}
		}
	}()
	return fr
}

func (fr *frameReader) ack() int64 {
	fr.mu.Lock()
	defer fr.mu.Unlock()
	return fr.acked
}

func (fr *frameReader) text(t *testing.T, d time.Duration) string {
	t.Helper()
	select {
	case s := <-fr.texts:
		return s
	case <-time.After(d):
		t.Fatalf("no text frame within %v", d)
		return ""
	}
}

// stuckTarget takes some bytes and then no more: the next write stays until the target is closed. How much a real
// connection takes, and when, is a matter of the system: Windows can take more after seconds.
type stuckTarget struct {
	deadTarget
	takes  int
	closed chan struct{}
	once   sync.Once
}

func (s *stuckTarget) Read([]byte) (int, error) { <-s.closed; return 0, net.ErrClosed }

func (s *stuckTarget) Write(p []byte) (int, error) {
	if s.takes >= len(p) {
		s.takes -= len(p)
		return len(p), nil
	}
	<-s.closed
	return 0, net.ErrClosed
}

func (s *stuckTarget) Close() error { s.once.Do(func() { close(s.closed) }); return nil }

// M1: a target that stops reading. The leg reader keeps handling control frames (hold/resume answered at once),
// the queue stays within W, and when the relay drops the leg and refuses the resume, the session ends, the target
// is closed and no goroutine is left.
func TestStalledTargetKeepsControlFlowing(t *testing.T) {
	base := runtime.NumGoroutine()
	const W = 1 << 20
	const del = 512 << 10
	target := &stuckTarget{takes: del, closed: make(chan struct{})}
	h := startOn(t, W, 0, nil, target, target)
	fr := readFrames(h.leg)
	// play a compliant peer: never more than W un-acked, until the target has its bytes and the queue is full
	chunk := random(64 << 10)
	for sent, end := int64(0), time.Now().Add(patience); sent < del+W; {
		if sent-fr.ack() < W {
			h.leg.sendData(chunk)
			sent += int64(len(chunk))
		} else if time.Sleep(time.Millisecond); time.Now().After(end) {
			t.Fatalf("no ack for what the target took: sent %d, acked %d", sent, fr.ack())
		}
	}
	h.until(t, "a full queue behind the stuck target", func(s *sess) bool {
		return s.qBytes == W && s.rx == del+W && s.delivered == del
	})
	// control still flows: the survivor answers resume: with x.rx at once
	h.leg.send("hold")
	h.leg.send("resume:0")
	if got := fr.text(t, patience); got != "x.rx:"+strconv.FormatInt(del, 10) { // the target never reads again
		t.Fatalf("want x.rx:%d, got %q", del, got)
	}
	// the relay gives up on the leg; the resume is refused: the session must end and release everything
	h.mu.Lock()
	h.refuse = 404
	h.mu.Unlock()
	h.leg.c.Close()
	if err := h.wait(t); err == nil || !strings.Contains(err.Error(), "404") {
		t.Fatalf("want refusal, got %v", err)
	}
	h.tgt.Close()
	deadline := time.Now().Add(patience)
	for runtime.NumGoroutine() > base+2 && time.Now().Before(deadline) {
		time.Sleep(50 * time.Millisecond)
	}
	if n := runtime.NumGoroutine(); n > base+2 {
		buf := make([]byte, 1<<16)
		t.Fatalf("goroutines leaked: %d before, %d after\n%s", base, n, buf[:runtime.Stack(buf, true)])
	}
}

// A hold during a bidirectional transfer with a small window and a slow target: nothing deadlocks, every byte of
// both streams arrives once, in order.
func TestHoldDuringBidirectionalSlowTarget(t *testing.T) {
	const W = 256 << 10
	h := start(t, W, 0)
	fr := readFrames(h.leg)
	src := random(1 << 20) // the target's stream to the relay
	go h.tgt.Write(src)
	peer := random(1 << 20) // the relay's stream to the target, read slowly
	got := make(chan []byte, 1)
	go func() {
		var all []byte
		b := make([]byte, 16<<10)
		for len(all) < len(peer) {
			n, err := h.tgt.Read(b)
			all = append(all, b[:n]...)
			if err != nil {
				break
			}
			time.Sleep(2 * time.Millisecond) // about 8 MB/s
		}
		got <- all
	}()
	sent := 0
	for sent < len(peer) {
		if int64(sent)-fr.ack() < W {
			n := min(32<<10, len(peer)-sent)
			h.leg.sendData(peer[sent : sent+n])
			sent += n
		} else {
			time.Sleep(5 * time.Millisecond)
		}
		if sent == 512<<10 {
			h.leg.send("hold") // the far leg was cut meanwhile: the session must keep receiving
		}
	}
	select {
	case all := <-got:
		if !bytes.Equal(all, peer) {
			t.Fatalf("target got %d bytes, not the stream", len(all))
		}
	case <-time.After(patience):
		t.Fatal("target stream stuck")
	}
}

// m2: after a resume dial, binary from the peer before its x.rx is a protocol error (4004), never spliced in.
func TestDataBeforeXrxIsAnError(t *testing.T) {
	h := start(t, 1<<20, 0)
	w2, leg2 := newLeg(t)
	h.next <- w2
	h.leg.c.Close()
	<-h.dials
	leg2.send("sid:" + testSID)
	leg2.send("win:1048576")
	leg2.send("resumed")
	leg2.sendData([]byte("stale"))
	err := h.wait(t)
	if err == nil || !strings.Contains(err.Error(), "before its x.rx") {
		t.Fatalf("want protocol error, got %v", err)
	}
	leg2.expectText("x.abort") // the relay ends the session at once on it
	op, p := leg2.next(patience)
	if op != 0x8 || len(p) < 2 || int(p[0])<<8|int(p[1]) != 4004 {
		t.Fatalf("want close 4004, got op %d %v", op, p)
	}
	// and the peer's own "x.abort" ends this side's session as final
	h2 := start(t, 1<<20, 0)
	h2.leg.send("x.abort")
	if err := h2.wait(t); err == nil || !strings.Contains(err.Error(), "gave up") {
		t.Fatalf("x.abort from the peer: %v", err)
	}
}

// m7: offsets after a resume carry delivered bytes; bytes the peer re-sends below rx are dropped, not duplicated.
func TestResentBytesAreDropped(t *testing.T) {
	s := newSess(testSID, 1<<20, deadTarget{}, sessCfg{park: time.Second})
	s.rx, s.delivered, s.roff = 100, 60, 60 // 40 bytes queued, the peer re-sends from 60
	s.q, s.qBytes = [][]byte{make([]byte, 40)}, 40
	if err := s.onData(make([]byte, 30)); err != nil { // offsets 60-90: all known
		t.Fatal(err)
	}
	if err := s.onData(make([]byte, 30)); err != nil { // 90-120: 20 new
		t.Fatal(err)
	}
	if s.rx != 120 || s.qBytes != 60 || s.dupBytes.Load() != 30 {
		t.Fatalf("rx %d queued %d dup %d", s.rx, s.qBytes, s.dupBytes.Load())
	}
	s.roff = 130 // a gap can never be accepted
	if err := s.onData(make([]byte, 1)); err == nil {
		t.Fatal("gap accepted")
	}
}

// Close codes: 4004 and 4006 and a relay 1001 "lease ..." are final; 4005 is a normal end; a runtime 1001 resumes.
func TestCloseCodes(t *testing.T) {
	closeWith := func(code int, reason string) (*harness, error) {
		h := start(t, 1<<20, 0)
		h.mu.Lock()
		h.refuse = 404
		h.mu.Unlock()
		p := append([]byte{byte(code >> 8), byte(code)}, reason...)
		writeFrame(h.leg.c, 0x8, p)
		return h, h.wait(t)
	}
	for _, c := range []struct {
		code   int
		reason string
		want   string
	}{{4004, "peer gave up", "gave up"}, {4006, "displaced", "another endpoint"}, {1001, "lease revoked", "lease"},
		{1001, "going away", "404"}, {4001, "stalled", "404"}} {
		_, err := closeWith(c.code, c.reason)
		if err == nil || !strings.Contains(err.Error(), c.want) {
			t.Fatalf("close %d %q: want %q, got %v", c.code, c.reason, c.want, err)
		}
	}
	h, err := closeWith(4005, "idle")
	if err != nil || !h.s.idleEnd {
		t.Fatalf("4005: want a normal end, got %v", err)
	}
	h.tgt.SetReadDeadline(time.Now().Add(patience))
	if _, err := h.tgt.Read(make([]byte, 1)); err == nil || errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatalf("target still open after the idle end: %v", err)
	}
}

// The relay's "park:" sets the resume budget; resume dials stop after park + slack, and 400 is final.
func TestParkFromRelayAndFinalRefusals(t *testing.T) {
	h := start(t, 1<<20, 0)
	h.leg.send("park:200")
	h.until(t, "the park of 200 ms", func(s *sess) bool { return s.park == 200*time.Millisecond })
	h.mu.Lock()
	h.refuse = 503
	h.mu.Unlock()
	t0 := time.Now()
	h.leg.c.Close()
	select {
	case err := <-h.done:
		if err == nil || !strings.Contains(err.Error(), "park deadline") {
			t.Fatalf("want deadline, got %v", err)
		}
	case <-time.After(patience):
		t.Fatal("no give-up")
	}
	// park 0.2 s + slack 5 s: dials after 0, 0.25, 0.75, 1.75 and 3.75 s, and 4 s more would pass it. The default park of
	// this test (3 s) allows a sixth one. A slow computer makes fewer dials and never gives up sooner.
	if d, dials := time.Since(t0), len(h.dials); d < 3*time.Second || dials > 5 {
		t.Fatalf("gave up after %v and %d dials; want about park 0.2 s + slack 5 s", d, dials)
	}
	h2 := start(t, 1<<20, 0)
	h2.mu.Lock()
	h2.refuse = 400
	h2.mu.Unlock()
	h2.leg.c.Close()
	if err := h2.wait(t); err == nil || !strings.Contains(err.Error(), "400") {
		t.Fatalf("400 must be final: %v", err)
	}
}

// Slow links: the frame size follows the acked throughput (half a second of it), 16 KiB to 1 MiB; acks come every
// clamp(W/8, 256 KiB, 1 MiB).
func TestFrameSizeFollowsThroughput(t *testing.T) {
	s := newSess(testSID, 8<<20, deadTarget{}, sessCfg{park: time.Second})
	if c := s.frameCap(); c != 64<<10 {
		t.Fatalf("initial frame %d", c)
	}
	s.rate = 37500 // 300 kbit/s
	if c := s.frameCap(); c != 18750 {
		t.Fatalf("slow frame %d", c)
	}
	s.rate = 1000
	if c := s.frameCap(); c != frameMin {
		t.Fatalf("floor %d", c)
	}
	s.acked = 0
	s.noteAck(0)
	s.rateT = time.Now().Add(-500 * time.Millisecond)
	s.acked = 50 << 20 // 50 MiB acked in 0.5 s
	s.noteAck(0)
	if c := s.frameCap(); c != frameMax {
		t.Fatalf("fast frame %d (rate %.0f)", c, s.rate)
	}
	for _, c := range []struct{ W, want int }{{8 << 20, 1 << 20}, {3 << 20, 384 << 10}, {1 << 20, 256 << 10}, {64 << 10, 16 << 10}} {
		if got := ackEvery(c.W); got != int64(c.want) {
			t.Fatalf("ackEvery(%d) = %d, want %d", c.W, got, c.want)
		}
	}
}

func TestSafeErrRedactsHosts(t *testing.T) {
	addRedactHost("relay.example.test")
	e := errors.New("dial tcp: lookup relay.example.test: no such host; x509: certificate is valid for foo.bar.workers.dev")
	got := safeErr(e)
	if strings.Contains(got, "example.test") || strings.Contains(got, "workers.dev") {
		t.Fatalf("not redacted: %s", got)
	}
}

// After a rewind to the peer's delivered count, an ack already in flight can cover more than that: the ring must
// not be trimmed above sent (the build-2 chaos run stalled here: the sender read below the ring), and the bytes
// re-sent are the ones the peer drops as duplicates.
func TestAckBeyondSentAfterRewind(t *testing.T) {
	h := start(t, 1<<20, 0)
	src := random(300 << 10)
	go h.tgt.Write(src[:200<<10])
	h.leg.readData(200 << 10)
	h.leg.send("hold")
	h.leg.send("resume:100000") // the peer delivered 100000 (it holds more, undelivered)
	if op, p := h.leg.quiet(patience); op != 0x1 || !strings.HasPrefix(string(p), "x.rx:") {
		t.Fatalf("want x.rx, got op %d %q", op, trunc(p))
	}
	h.leg.send("x.ack:150000") // then its deliverer catches up and acks: beyond the rewound sent
	go h.tgt.Write(src[200<<10:])
	got := h.leg.readData(len(src) - 100000)
	if !bytes.Equal(got, src[100000:]) {
		t.Fatal("stream after an ack beyond sent is not the re-send from the resume offset")
	}
	h.until(t, "the ack of 150000", func(s *sess) bool { return s.acked == 150000 }) // the bytes can be here before it is read
	h.s.mu.Lock()
	defer h.s.mu.Unlock()
	if h.s.err != nil || h.s.r.base < 100000 || h.s.r.base > 150000 {
		t.Fatalf("err %v ring base %d", h.s.err, h.s.r.base)
	}
}

// The same with a fixed order: the ack is handled before a byte is re-sent, which the test above meets only when the
// sender is slower than the reader. Nothing that is not sent again may leave the ring, or the peer would miss it.
func TestAckBeyondSentKeepsWhatIsNotSentAgain(t *testing.T) {
	w, leg := newLeg(t)
	defer leg.c.Close()
	s := newSess(testSID, 1<<20, deadTarget{}, sessCfg{park: time.Second})
	s.cur = w
	src := random(200 << 10)
	s.r.write(src)
	s.sent = int64(len(src)) // all of it was sent once, on the leg before
	for _, frame := range []string{"hold", "resume:100000", "x.ack:150000"} {
		if err := s.onText(w, frame); err != nil {
			t.Fatal(err)
		}
	}
	if s.sent != 100000 || s.acked != 150000 || s.r.base != 100000 {
		t.Fatalf("sent %d acked %d ring base %d", s.sent, s.acked, s.r.base)
	}
	go s.sender()
	leg.expectText("x.rx:0")
	if got := leg.readData(len(src) - 100000); !bytes.Equal(got, src[100000:]) {
		t.Fatal("the re-send does not start at the resume offset")
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.stopped = true
	s.cond.Broadcast()
	if s.err != nil {
		t.Fatal(s.err)
	}
}

// ---- build 3: clean end when the target is gone (SPEC-0.10.1-b3 section 1)

// waitClose reads the relay side until a close frame arrives (skipping data, acks and other text), answers it as the
// edge does, and returns its code and when it arrived; code 0 when none arrived within d.
func waitClose(t *testing.T, r *relay, d time.Duration) (int, time.Time) {
	t.Helper()
	end := time.Now().Add(d)
	for {
		left := time.Until(end)
		if left <= 0 {
			return 0, time.Time{}
		}
		r.c.SetReadDeadline(time.Now().Add(left))
		op, p, err := readFrame(r.br)
		if err != nil {
			return 0, time.Time{}
		}
		if op == 0x8 {
			at := time.Now()
			code := 1005
			if len(p) >= 2 {
				code = int(p[0])<<8 | int(p[1])
			}
			writeFrame(r.c, 0x8, p[:min(2, len(p))])
			return code, at
		}
	}
}

// targetEnds makes the target send its last bytes and close both ways (sshd ending), reads them and the fin on the
// relay side, and acks them: the session is then armed for a target-gone end. It returns the time just before the ack
// was sent, which is before the session can count its grace.
func targetEnds(t *testing.T, h *harness, last []byte) time.Time {
	t.Helper()
	h.tgt.Write(last)
	h.tgt.Close()
	got := h.leg.readData(len(last))
	if !bytes.Equal(got, last) {
		t.Fatal("last bytes differ")
	}
	h.leg.expectText("x.fin:" + strconv.Itoa(len(last)))
	before := time.Now()
	h.leg.send("x.ack:" + strconv.Itoa(len(last)))
	return before
}

// The target closes, its fin is acked and the peer sends no fin: a clean 1000 after the grace (not a park), the
// session ends without error, the target connection is closed and run returns (the pool slot is free).
func TestTargetGoneCleanEndAfterGrace(t *testing.T) {
	const grace = 400 * time.Millisecond
	h := startWith(t, 1<<20, 0, func(c *sessCfg) { c.goneGrace = grace; c.goneQuiet = "any"; c.park = 10 * patience }) // build 4: pins the build-3 fallback
	h.leg.sendData([]byte("ssh-request"))                                                                              // the peer's stream so far (delivered to the target before it ends)
	h.tgt.SetReadDeadline(time.Now().Add(patience))
	ioReadFull(h.tgt, make([]byte, 11))
	acked := targetEnds(t, h, []byte("exit-status"))
	code, at := waitClose(t, h.leg, patience) // the park is ten times as long
	if code != 1000 {
		t.Fatalf("want close 1000 after the grace, got %d", code)
	}
	if d := at.Sub(acked); d < grace {
		t.Fatalf("closed %v after the fin was acked; want the grace %v first", d, grace)
	}
	if err := h.wait(t); err != nil {
		t.Fatalf("want a clean end, got %v", err)
	}
	if !h.s.targetEnd || h.s.peerFin >= 0 {
		t.Fatalf("targetEnd %v peerFin %d", h.s.targetEnd, h.s.peerFin)
	}
}

// Within the grace the peer's fin arrives: a normal end with both fins exchanged (no target-gone end).
func TestTargetGoneGraceLetsPeerFinArrive(t *testing.T) {
	h := startWith(t, 1<<20, 0, func(c *sessCfg) { c.goneGrace = 10 * patience })
	targetEnds(t, h, []byte("bye"))
	time.Sleep(200 * time.Millisecond)
	h.leg.send("x.fin:0") // the peer's (empty) stream ends: ws-dial acks it and closes 1000 as in build 2
	code, _ := waitClose(t, h.leg, patience)
	if code != 1000 {
		t.Fatalf("want 1000, got %d", code)
	}
	if err := h.wait(t); err != nil || h.s.targetEnd {
		t.Fatalf("want a normal end, got err %v targetEnd %v", err, h.s.targetEnd)
	}
}

// The PC leg is already dead (the relay parked the session: "hold") when the target closes: the session ends at once,
// not after the 45 s park and not after the grace.
func TestTargetGoneWhileHeldEndsAtOnce(t *testing.T) {
	h := startWith(t, 1<<20, 0, func(c *sessCfg) { c.goneGrace = 10 * patience; c.park = 10 * patience; c.goneQuiet = "any" })
	targetEnds(t, h, []byte("bye"))
	h.leg.send("hold") // ssh killed the PC client: its leg dropped (1006) and the relay parked the session
	if code, _ := waitClose(t, h.leg, patience); code != 1000 {
		t.Fatalf("want close 1000 long before the grace and the park, got %d", code)
	}
	if err := h.wait(t); err != nil || !h.s.targetEnd {
		t.Fatalf("want a clean target-gone end, got err %v targetEnd %v", err, h.s.targetEnd)
	}
}

// -linger-park keeps build 2's behaviour: no target-gone end; the held session waits for the relay, which ends it
// 4002 at the park deadline.
func TestLingerParkKeepsBuild2Behaviour(t *testing.T) {
	h := startWith(t, 1<<20, 0, func(c *sessCfg) { c.lingerPark = true; c.goneGrace = 200 * time.Millisecond })
	targetEnds(t, h, []byte("bye"))
	h.leg.send("hold")
	if code, _ := waitClose(t, h.leg, 1500*time.Millisecond); code != 0 {
		t.Fatalf("-linger-park: closed %d", code)
	}
	writeFrame(h.leg.c, 0x8, []byte{0x0F, 0xA2}) // the relay's 4002 at the park deadline
	if err := h.wait(t); err == nil || !strings.Contains(err.Error(), "4002") || h.s.targetEnd {
		t.Fatalf("want the build-2 4002, got %v (targetEnd %v)", err, h.s.targetEnd)
	}
}

// A target that half-closes but keeps reading (not sshd) is not cut while the peer's bytes keep reaching it; once
// it stops taking bytes for the grace, the session ends. The grace is long until all bytes are there, and then short.
func TestHalfClosedTargetStillReadingIsKept(t *testing.T) {
	h := startWith(t, 1<<20, 0, func(c *sessCfg) { c.goneGrace = 10 * patience; c.goneQuiet = "any" }) // build 4: the build-3 fallback
	h.tgt.Write([]byte("hdr"))
	h.tgt.(*net.TCPConn).CloseWrite()
	h.leg.readData(3)
	h.leg.expectText("x.fin:3")
	h.leg.send("x.ack:3")
	h.until(t, "an acked end of the target", (*sess).goneArmed)
	fr := readFrames(h.leg)
	b := make([]byte, 1000)
	h.tgt.SetReadDeadline(time.Now().Add(patience))
	for i := 0; i < 8; i++ {
		want := random(1000)
		h.leg.sendData(want)
		if _, err := ioReadFull(h.tgt, b); err != nil || !bytes.Equal(b, want) {
			t.Fatalf("piece %d did not reach the target: %v", i, err)
		}
	}
	h.waitDelivered(t, 8000)
	time.Sleep(4 * gonePoll) // the session has looked meanwhile
	select {
	case p := <-fr.closed:
		t.Fatalf("closed %v while the target was still reading", p)
	default:
	}
	h.s.mu.Lock()
	h.s.cfg.goneGrace = time.Millisecond
	h.s.mu.Unlock()
	select {
	case p := <-fr.closed:
		if len(p) < 2 || int(p[0])<<8|int(p[1]) != 1000 {
			t.Fatalf("want 1000, got %v", p)
		}
		writeFrame(h.leg.c, 0x8, p[:2])
	case <-time.After(patience):
		t.Fatal("no end after the target stopped taking bytes")
	}
	if err := h.wait(t); err != nil || !h.s.targetEnd {
		t.Fatalf("err %v targetEnd %v", err, h.s.targetEnd)
	}
}

// The rule behind it, with a clock of its own: each byte that the target takes starts the grace again.
func TestGraceStartsAgainWithEachDelivery(t *testing.T) {
	const grace = 600 * time.Millisecond
	s := newSess(testSID, 1<<20, deadTarget{}, sessCfg{goneGrace: grace, goneQuiet: "any"})
	s.cur = &wsConn{}
	armed := time.Now()
	now := armed
	for i := 0; i < 8; i++ { // four graces, a delivery at every half
		now = now.Add(grace / 2)
		if s.goneDue(now, armed) {
			t.Fatalf("due %v after the last delivery", now.Sub(s.lastDeliv))
		}
		s.lastDeliv = now
	}
	if s.goneDue(now.Add(grace-1), armed) {
		t.Fatal("due before the grace has passed")
	}
	s.qBytes = 1
	if s.goneDue(now.Add(10*grace), armed) {
		t.Fatal("due although the target still has bytes to take")
	}
	s.qBytes = 0
	if !s.goneDue(now.Add(grace), armed) {
		t.Fatal("not due after a quiet grace")
	}
}
