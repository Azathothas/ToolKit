package main

// Build 4 tests (research/review-b3.md C1, M1, m8; SPEC-0.10.1-b4): the target-gone end on a real OpenSSH exit order,
// the strict end for targets that are not SSH, SSH detection, a held session lending its pool slot, and a refused
// target. The build-3 tests in session_test.go pin the -gone-quiet any fallback.

import (
	"net"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const banner = "SSH-2.0-OpenSSH_10.2\r\n"

// sshTalk plays sshd's side of a session up to its end: banner and session traffic, all acked by the PC.
func sshTalk(t *testing.T, h *harness) int {
	t.Helper()
	pre := banner + "kex-auth-channel"
	h.tgt.Write([]byte(pre))
	h.leg.readData(len(pre))
	h.leg.send("x.ack:" + strconv.Itoa(len(pre)))
	return len(pre)
}

// C1, the real OpenSSH order with build 4's PC: sshd's tail is delivered at the PC, ssh answers (CHANNEL_CLOSE +
// DISCONNECT) and the PC sends its pending ack immediately before those bytes; sshd reads the DISCONNECT and closes;
// the PC is killed (hold). The fin counts as acked because every data byte was acked before it: the session ends at
// once (SSH target, held), not after the grace and never after the park.
func TestB4OpenSSHOrderPiggybackedAckEndsAtOnce(t *testing.T) {
	h := startWith(t, 1<<20, 0, func(c *sessCfg) { c.goneGrace = 10 * patience; c.park = 10 * patience })
	n := sshTalk(t, h)
	h.tgt.Write([]byte("exit-status+eof+close")) // sshd's tail
	h.leg.readData(21)
	n += 21
	h.leg.send("x.ack:" + strconv.Itoa(n))     // build 4 PC: the ack goes first ...
	h.leg.sendData([]byte("close+disconnect")) // ... then ssh's last bytes
	h.tgt.SetReadDeadline(time.Now().Add(patience))
	ioReadFull(h.tgt, make([]byte, 16))
	h.tgt.Close() // sshd read the DISCONNECT and exits
	h.leg.expectText("x.fin:" + strconv.Itoa(n))
	h.leg.send("hold") // ssh terminated the proxy: the relay parked the session
	if code, _ := waitClose(t, h.leg, patience); code != 1000 {
		t.Fatalf("want 1000 after hold, long before the grace and the park, got %d", code)
	}
	if err := h.wait(t); err != nil || !h.s.targetEnd || !h.s.sshTarget {
		t.Fatalf("err %v targetEnd %v ssh %v", err, h.s.targetEnd, h.s.sshTarget)
	}
}

// Without the hold (the PC leg is still attached, e.g. its fin is in flight) an SSH target ends after the grace.
func TestB4SSHTargetNotHeldEndsAfterGrace(t *testing.T) {
	const grace = 300 * time.Millisecond
	h := startWith(t, 1<<20, 0, func(c *sessCfg) { c.goneGrace = grace })
	n := sshTalk(t, h)
	t0 := time.Now() // the grace starts with the end of the target, at some moment after this one
	h.tgt.Close()
	h.leg.expectText("x.fin:" + strconv.Itoa(n))
	code, at := waitClose(t, h.leg, patience)
	if code != 1000 || at.Sub(t0) < grace {
		t.Fatalf("want 1000 after the grace, got %d after %v", code, at.Sub(t0))
	}
	if err := h.wait(t); err != nil || !h.s.targetEnd {
		t.Fatalf("err %v targetEnd %v", err, h.s.targetEnd)
	}
}

// The reviewer's repro, kept as a guard: an UNACKED tail must never give a clean end (a merely cut PC would take the
// 410 as clean and accept a truncated download). The held session waits for the relay (resume or 4002).
func TestB4UnackedTailNeverArms(t *testing.T) {
	h := startWith(t, 1<<20, 0, func(c *sessCfg) { c.goneGrace = 300 * time.Millisecond; c.park = 45 * time.Second })
	n := sshTalk(t, h)
	h.leg.sendData([]byte("disconnect"))
	h.tgt.SetReadDeadline(time.Now().Add(patience))
	ioReadFull(h.tgt, make([]byte, 10))
	h.tgt.Write([]byte("exit-status")) // delivered at the PC, never acked (single-process proxy killed first)
	h.leg.readData(11)
	h.tgt.Close()
	h.leg.expectText("x.fin:" + strconv.Itoa(n+11))
	h.leg.send("hold")
	if code, _ := waitClose(t, h.leg, 1500*time.Millisecond); code != 0 {
		t.Fatalf("an unacked tail ended the session with %d", code)
	}
	writeFrame(h.leg.c, 0x8, []byte{0x0F, 0xA2}) // the relay's 4002 at the park deadline
	if err := h.wait(t); err == nil || !strings.Contains(err.Error(), "4002") {
		t.Fatalf("want 4002, got %v", err)
	}
}

// M1: a target that half-closes but keeps reading, and a PC leg cut for longer than the grace: build 4 keeps the
// session (no proof the target is gone; the PC may still send). The relay's 4002 ends it, as in build 2.
func TestB4HalfClosedReadingTargetCutPCIsKept(t *testing.T) {
	const grace = 300 * time.Millisecond
	for _, mode := range []string{"ssh", "off", "any"} {
		t.Run(mode, func(t *testing.T) {
			h := startWith(t, 1<<20, 0, func(c *sessCfg) { c.goneGrace = grace; c.park = 45 * time.Second; c.goneQuiet = mode })
			h.tgt.Write([]byte("hdr"))
			h.tgt.(*net.TCPConn).CloseWrite()
			h.leg.readData(3)
			h.leg.expectText("x.fin:3")
			h.leg.send("x.ack:3")
			go func() {
				b := make([]byte, 4096)
				h.tgt.SetReadDeadline(time.Now().Add(10 * time.Second))
				for {
					if _, err := h.tgt.Read(b); err != nil {
						return
					}
				}
			}()
			for i := 0; i < 3; i++ {
				h.leg.sendData(random(1000))
				time.Sleep(50 * time.Millisecond)
			}
			h.leg.send("hold") // a real cut of the PC leg: the PC is alive and redialing
			limit := 4 * grace // nothing may come
			if mode == "any" {
				limit = patience
			}
			code, _ := waitClose(t, h.leg, limit)
			if mode == "any" {
				if code != 1000 {
					t.Fatalf("-gone-quiet any (build 3 fallback): want 1000, got %d", code)
				}
				h.wait(t)
				return
			}
			if code != 0 {
				t.Fatalf("mode %s: a half-closed reading target with a cut PC was ended (%d)", mode, code)
			}
			writeFrame(h.leg.c, 0x8, []byte{0x0F, 0xA2})
			if err := h.wait(t); err == nil || h.s.targetEnd {
				t.Fatalf("want the park's 4002, got %v (targetEnd %v)", err, h.s.targetEnd)
			}
		})
	}
}

// A target that is not SSH ends only on proof: it closed both ways and a write of the peer's bytes failed.
func TestB4NonSSHTargetEndsOnFailedWrite(t *testing.T) {
	h := startWith(t, 1<<20, 0, func(c *sessCfg) { c.goneGrace = 200 * time.Millisecond; c.park = 45 * time.Second })
	h.tgt.Write([]byte("resp"))
	h.leg.readData(4)
	h.tgt.Close() // gone both ways
	h.leg.expectText("x.fin:4")
	h.leg.send("x.ack:4")
	if code, _ := waitClose(t, h.leg, 600*time.Millisecond); code != 0 {
		t.Fatalf("no proof yet, but closed %d", code)
	}
	var code int
	for end := time.Now().Add(patience); code == 0 && time.Now().Before(end); { // the first write may still be accepted; a later one fails (RST)
		h.leg.sendData(random(4096))
		code, _ = waitClose(t, h.leg, 150*time.Millisecond)
	}
	if code != 1000 {
		t.Fatalf("want 1000 once a write failed, got %d", code)
	}
	if err := h.wait(t); err != nil || !h.s.targetEnd || !h.s.targetGone {
		t.Fatalf("err %v targetEnd %v targetGone %v", err, h.s.targetEnd, h.s.targetGone)
	}
}

// -gone-quiet off: even an SSH target ends only on proof (or the peer's fin).
func TestB4GoneQuietOff(t *testing.T) {
	h := startWith(t, 1<<20, 0, func(c *sessCfg) { c.goneGrace = 200 * time.Millisecond; c.goneQuiet = "off" })
	n := sshTalk(t, h)
	h.tgt.Close()
	h.leg.expectText("x.fin:" + strconv.Itoa(n))
	h.leg.send("hold")
	if code, _ := waitClose(t, h.leg, 800*time.Millisecond); code != 0 {
		t.Fatalf("-gone-quiet off ended on quiescence (%d)", code)
	}
	h.leg.send("resume:" + strconv.Itoa(n)) // the PC came back and finishes normally
	h.leg.expectText("x.rx:0")
	h.leg.send("x.fin:0")
	if code, _ := waitClose(t, h.leg, patience); code != 1000 {
		t.Fatalf("want the normal 1000, got %d", code)
	}
	if err := h.wait(t); err != nil || h.s.targetEnd {
		t.Fatalf("err %v targetEnd %v", err, h.s.targetEnd)
	}
}

func TestB4SSHDetection(t *testing.T) {
	cases := []struct {
		parts []string
		ssh   bool
	}{
		{[]string{"SSH-2.0-OpenSSH_9.5\r\n"}, true},
		{[]string{"SS", "H-2.0-x", "\r\n"}, true},
		{[]string{"SSH-1.99-old\n"}, true},
		{[]string{"hello\r\nbanner line\r\nSSH-2.0-x\r\n"}, true}, // RFC 4253 section 4.2: other lines may come first
		{[]string{"HTTP/1.1 200 OK\r\n\r\n"}, false},
		{[]string{"ssh-2.0-lower\r\n"}, false},
		{[]string{"xSSH-2.0-mid\r\n"}, false},
		{[]string{strings.Repeat("a", 1100) + "\nSSH-2.0-late\n"}, false}, // decided within the first 1 KiB
	}
	for i, c := range cases {
		s := newSess(testSID, 1<<16, deadTarget{}, sessCfg{})
		for _, p := range c.parts {
			s.noteHead([]byte(p), false)
		}
		if s.sshTarget != c.ssh {
			t.Fatalf("case %d %q: ssh %v", i, c.parts, s.sshTarget)
		}
	}
	s := newSess(testSID, 1<<16, deadTarget{}, sessCfg{})
	s.noteHead([]byte("abc"), true) // the target ended: decided, not SSH
	if !s.headDone || s.sshTarget || s.head != nil {
		t.Fatal("an ended target must be decided")
	}
}

// The residual C1 case (the proxy died before forwarding anything; sshd never ends): the held session lends its pool
// slot after lendAfter, once, and keeps waiting; a resume before lendAfter lends nothing; a refused lend is retried.
func TestB4HeldSessionLendsItsSlot(t *testing.T) {
	var calls, okAfter atomic.Int32
	okAfter.Store(1) // the first lend attempt is refused (the cap), the next one succeeds
	h := startWith(t, 1<<20, 0, func(c *sessCfg) {
		c.lendAfter = 10 * patience // no timer of the first hold runs out in this test
		c.lend = func() bool { return calls.Add(1) > okAfter.Load() }
	})
	h.leg.send("hold")
	h.until(t, "the hold", func(s *sess) bool { return s.held })
	h.s.maybeLend()        // as a timer that came too early
	h.leg.send("resume:0") // back before lendAfter
	h.leg.expectText("x.rx:0")
	h.s.maybeLend() // the timer of the first hold
	if calls.Load() != 0 {
		t.Fatalf("lent before its time or after a resume: %d", calls.Load())
	}
	const lendAfter = 50 * time.Millisecond
	h.s.mu.Lock()
	h.s.cfg.lendAfter = lendAfter
	h.s.mu.Unlock()
	h.leg.send("hold")
	h.until(t, "a refused lend and then a lent slot", func(s *sess) bool { return calls.Load() == 2 && s.lent })
	h.s.maybeLend()
	time.Sleep(4 * lendAfter)
	if calls.Load() != 2 {
		t.Fatalf("lent more than once: %d", calls.Load())
	}
	writeFrame(h.leg.c, 0x8, []byte{0x0F, 0xA2}) // the session still ends only at the relay's deadline
	if err := h.wait(t); err == nil || !strings.Contains(err.Error(), "4002") {
		t.Fatalf("want 4002, got %v", err)
	}
}

// A refused target dial is proof it is gone: the session ends at once after its empty stream (n6: logged as
// "target refused", not "ok").
func TestB4RefusedTargetEndsAtOnce(t *testing.T) {
	w, leg := newLeg(t)
	defer leg.c.Close() // keeps the test's end reachable (a collected conn is closed by its finalizer)
	s := newSess(testSID, 1<<20, deadTarget{}, sessCfg{park: 10 * patience, goneGrace: 10 * patience,
		dial: func(string, int64) (*wsConn, error) { return nil, errRefused{404} }})
	s.targetGone = true
	done := make(chan error, 1)
	go func() { done <- s.run(w) }()
	if code, _ := waitClose(t, leg, patience); code != 1000 {
		t.Fatalf("want 1000 long before the grace and the park, got %d", code)
	}
	if err := <-done; err != nil {
		t.Fatalf("%v (codes %v)", err, s.codes)
	}
}

// The ready cap (SPEC-0.10.1-b4): a build-4 leg sends "ready" after its target dial, before any session frame (the
// X-DBR-Caps: ready header is checked against the staging Worker by smoke.py and probes.py deadleg).
func TestB4ReadyCapHeaderAndFrame(t *testing.T) {
	tl, err := net.Listen("tcp", "127.0.0.1:0") // the target
	if err != nil {
		t.Fatal(err)
	}
	defer tl.Close()
	go func() {
		c, err := tl.Accept()
		if err == nil {
			defer c.Close()
			c.Write([]byte(banner))
			time.Sleep(2 * time.Second)
		}
	}()
	w, leg := newLeg(t)
	defer leg.c.Close()
	cfg := sessCfg{park: 3 * time.Second, dial: func(string, int64) (*wsConn, error) { return nil, errRefused{404} }}
	go legBridge3(w, func() (net.Conn, error) { return net.Dial("tcp", tl.Addr().String()) }, cfg, true)
	sid := strings.Repeat("ab", 24)
	for _, m := range []string{"sid:" + sid, "win:65536", "park:3000", "go"} {
		leg.send(m)
	}
	leg.expectText("ready")
	if got := leg.readData(len(banner)); string(got) != banner {
		t.Fatalf("banner %q", got)
	}
}

// The pairing generation (build 4): a ready-cap leg gets "pg:<g>" before "go" and echoes it on every resume dial
// (X-DBR-Pg), so the relay can refuse a leg its session was moved away from.
func TestB4PairingGenerationOnResumeDials(t *testing.T) {
	tl, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer tl.Close()
	go func() {
		if c, err := tl.Accept(); err == nil {
			defer c.Close()
			time.Sleep(3 * time.Second)
		}
	}()
	w, leg := newLeg(t)
	got := make(chan string, 4)
	cfg := sessCfg{park: 2 * time.Second,
		dial: func(string, int64) (*wsConn, error) { got <- "(plain dial)"; return nil, errRefused{404} },
		dialX: func(sid string, rx int64, extra string) (*wsConn, error) {
			got <- extra
			return nil, errRefused{404}
		}}
	go legBridge3(w, func() (net.Conn, error) { return net.Dial("tcp", tl.Addr().String()) }, cfg, true)
	for _, m := range []string{"sid:" + strings.Repeat("cd", 24), "win:65536", "park:2000", "pg:0a1b2c3d", "go"} {
		leg.send(m)
	}
	leg.expectText("ready")
	leg.c.Close() // a cut: the session redials with its generation
	select {
	case x := <-got:
		if x != "X-DBR-Pg: 0a1b2c3d\r\n" {
			t.Fatalf("resume dial extra %q", x)
		}
	case <-time.After(patience):
		t.Fatal("no resume dial")
	}
}

// 4007 ("no ready": the relay moved this pairing to another leg) is final: no resume dial; the session ends without
// an error (logged "moved"): the PC is served by another leg.
func TestB4NoReady4007IsFinal(t *testing.T) {
	h := startWith(t, 1<<20, 0, nil)
	writeFrame(h.leg.c, 0x8, []byte{0x0F, 0xA7, 'n', 'o'})
	if err := h.wait(t); err != nil || !h.s.moved {
		t.Fatalf("want the final, non-error 4007 end (moved), got %v moved %v", err, h.s.moved)
	}
	select {
	case d := <-h.dials:
		t.Fatalf("redialed after 4007: %v", d)
	default:
	}
}
