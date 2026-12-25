package main

// Protocol 3 (dbr-rendezvous 0.10.1): a resumable session between ws-dial and a PC client, carried over a
// sequence of WebSocket legs (SPEC-0.10.1 section 2; the same contract as rdvlib.ResumableLeg and the Worker).
//
//   - binary frames carry the stream; each direction has implicit offsets from 0 and no frame headers;
//   - "x."-prefixed text is end to end: "x.ack:<delivered>", "x.fin:<total>", "x.rx:<delivered>";
//   - relay control: "sid:", "win:", "park:", "go", "hold", "resume:<n>", "resumed", "pong".
//
// Build 2: the leg reader never writes to the target. Received bytes are accepted into a queue of at most W bytes
// and written by a delivery goroutine, so acks, control frames, the relay's close and the watchdog keep flowing
// while a target is slow or stops reading. Offsets: rx counts peer bytes accepted in order, delivered counts bytes
// written to the target; acks, X-DBR-Rx and x.rx carry delivered, and bytes the peer re-sends below rx are dropped,
// so the queue never exceeds W. The sender keeps (acked, sent] in a ring of capacity W and never has more than W
// unacknowledged. A cut leg (no close frame, 4001, any abnormal code) is replaced by a resume dial (X-DBR-Resume,
// X-DBR-Rx); after a resume dial no peer byte is accepted until the peer's x.rx has arrived. Lock order: s.mu, then
// the leg's write lock, so a frame chosen under s.mu reaches the wire before any frame chosen after it (an "x.rx"
// always precedes the retransmission it announces). No network or target write is made while s.mu is held, except
// the x.rx answer to resume:, which follows the frame in flight (the survivor is held, so at most one).

import (
	"errors"
	"fmt"
	"io"
	"log"
	"math/rand/v2"
	"net"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	ackDelay   = 200 * time.Millisecond
	wdTick     = 250 * time.Millisecond
	wdPing     = 4 * time.Second
	wdAbort    = 6 * time.Second
	activeRx   = 15 * time.Second
	closeWait  = 10 * time.Second
	frameMax   = 1 << 20  // largest data frame (and coalescing limit)
	frameMin   = 16 << 10 // smallest frame cap on a slow link
	parkSlack  = 5 * time.Second
	drainWait  = 10 * time.Second // a clean end waits this long for the target to take the last bytes
	rateInit   = 128 << 10        // bytes/s assumed before the first acks: 64 KiB frames
	frameSlice = 2                // frame cap = rate / frameSlice (half a second of observed throughput)
)

var resumeBackoff = []time.Duration{250 * time.Millisecond, 500 * time.Millisecond, time.Second, 2 * time.Second, 4 * time.Second}

// ackEvery is the ack threshold for window W: clamp(W/8, 256 KiB, 1 MiB), at most W/4 (tiny test windows).
func ackEvery(W int) int64 {
	a := min(max(W/8, 256<<10), 1<<20)
	return int64(min(a, max(W/4, 1)))
}

// ring holds the own stream's bytes [base, end): base = acked, end = written; capacity W.
type ring struct {
	buf  []byte
	base int64
	end  int64
}

func newRing(capacity int) *ring { return &ring{buf: make([]byte, capacity)} }

func (r *ring) free() int { return len(r.buf) - int(r.end-r.base) }

// write copies as much of p as fits and returns the count.
func (r *ring) write(p []byte) int {
	n := min(len(p), r.free())
	for done := 0; done < n; {
		i := int((r.end + int64(done)) % int64(len(r.buf)))
		done += copy(r.buf[i:], p[done:n])
	}
	r.end += int64(n)
	return n
}

// trim drops bytes below upto (clamped to [base, end]).
func (r *ring) trim(upto int64) {
	r.base = max(r.base, min(upto, r.end))
}

// read copies bytes from offset start into dst (base <= start <= end) and returns the count.
func (r *ring) read(start int64, dst []byte) int {
	if start < r.base || start > r.end {
		panic(fmt.Sprintf("ring read %d outside [%d, %d]", start, r.base, r.end))
	}
	n := int(min(int64(len(dst)), r.end-start))
	for done := 0; done < n; {
		i := int((start + int64(done)) % int64(len(r.buf)))
		done += copy(dst[done:n], r.buf[i:])
	}
	return n
}

// deadTarget stands in for a target that refused the connection: an empty stream that discards input, so the
// PC sees an immediate, clean end instead of waiting out a park deadline.
type deadTarget struct{}

func (deadTarget) Read([]byte) (int, error)         { return 0, io.EOF }
func (deadTarget) Write(p []byte) (int, error)      { return len(p), nil }
func (deadTarget) Close() error                     { return nil }
func (deadTarget) LocalAddr() net.Addr              { return nil }
func (deadTarget) RemoteAddr() net.Addr             { return nil }
func (deadTarget) SetDeadline(time.Time) error      { return nil }
func (deadTarget) SetReadDeadline(time.Time) error  { return nil }
func (deadTarget) SetWriteDeadline(time.Time) error { return nil }

type sessCfg struct {
	park     time.Duration                               // default park deadline until the relay sends "park:"
	coalesce time.Duration                               // after a target read, keep reading this long (0: off)
	ping     time.Duration                               // protocol ping interval per leg (0: off)
	dial     func(sid string, rx int64) (*wsConn, error) // resume dial
	// Build 3 (SPEC-0.10.1-b3 section 1): end a session whose target is gone at once (close 1000) instead of waiting for
	// the peer's fin or the park deadline. lingerPark (flag -linger-park) restores build 2's behaviour.
	lingerPark bool
	goneGrace  time.Duration // how long a target that has ended waits for the peer's in-flight fin (0: defaultGoneGrace)
	// Build 4 (review-b3 M1): which targets may end on quiescence (no proof that the target is gone both ways):
	// "ssh" (default, also ""): only a target whose stream began with an SSH version line (SSH has no half-close:
	// once the server's stream has ended the client's further bytes are moot); "any": every target (build 3);
	// "off": none (only a failed write after the target's end, or the peer's fin, ends the session).
	goneQuiet string
	// Build 4 (review-b3 C1, residual): a session held this long (the peer's leg is gone) lends its pool slot: lend()
	// frees it so the pool refills an idle leg while the session waits for a resume or the park deadline. lend
	// reports false when no slot may be lent now (the cap); 0 or nil: off (build 3).
	lendAfter time.Duration
	lend      func() bool
	// Build 4: the resume dial with extra request header lines (the pairing generation "X-DBR-Pg: <g>"); used instead
	// of dial once legBridge3 has a generation.
	dialX func(sid string, rx int64, extra string) (*wsConn, error)
}

const (
	defaultGoneGrace = 2 * time.Second
	gonePoll         = 50 * time.Millisecond // the target-gone check polls only between the target's end and the session's end
)

// Close codes (SPEC-0.10.1 section 2).
const (
	codeNormal    = 1000
	codeLease     = 1001 // with a reason starting "lease": expired or revoked (final)
	codeLost      = 4002 // park deadline passed (final)
	codeAbandon   = 4004 // an endpoint gave up (final; the relay closes the peer with it at once)
	codeIdle      = 4005 // idle pair reaped by the relay (final, normal)
	codeDisplaced = 4006 // another endpoint resumed this role (final)
	codeNoReady   = 4007 // build 4: the relay moved this pairing to another leg (this leg never proved alive in time; final)
)

type sess struct {
	mu   sync.Mutex
	cond *sync.Cond
	cfg  sessCfg
	sid  string
	num  int64 // local session number for logs
	W    int
	r    *ring
	park time.Duration

	sent, acked int64
	finTotal    int64 // own stream length once the target's read side ended; -1 before
	finSent     bool
	rx          int64    // peer bytes accepted in order (queued or written)
	delivered   int64    // peer bytes written to the target
	roff        int64    // offset of the next peer byte the current leg carries
	q           [][]byte // accepted, not yet written (at most W bytes)
	qBytes      int
	targetGone  bool // the target's write side failed after its read side ended: further bytes are discarded
	halfClosed  bool
	peerFin     int64 // -1 before the peer's x.fin
	lastAck     int64
	ackTimer    *time.Timer
	flowing     bool
	waitingRx   bool // after "resumed": rewind to the peer's x.rx
	awaitRx     bool // the current leg came from a resume dial: no peer byte before the peer's x.rx
	gen         int
	cur         *wsConn
	closing     *wsConn
	done        bool
	stopped     bool
	gaveUp      bool // giveUp sent "x.abort" and 4004; the leg is dropped a little later
	idleEnd     bool
	err         error
	cutAt       time.Time
	target      net.Conn
	rate        float64 // acked bytes per second, for the frame size
	rateT       time.Time
	rateB       int64
	held        bool      // build 3: the relay said "hold" (the peer's leg is gone) and no "resume:" followed yet
	lastDeliv   time.Time // build 3: the last write of peer bytes to the target
	targetEnd   bool      // build 3: the session was ended because its target is gone (close 1000 without the peer's fin)
	head        []byte    // build 4: the target's first bytes, until its SSH version line is seen (or ruled out)
	headDone    bool      // build 4: the SSH check is decided
	sshTarget   bool      // build 4: the target's stream began with an SSH version line ("SSH-2.0-", "SSH-1.99-")
	heldAt      time.Time // build 4: start of the current hold (zero when not held)
	lent        bool      // build 4: this session's pool slot was lent (it is held, or was)
	moved       bool      // build 4: the relay moved this pairing to another leg (4007) before the leg proved alive

	// read without s.mu by the watchdog and the chaos knob
	curA     atomic.Pointer[wsConn]
	sentA    atomic.Int64
	ackedA   atomic.Int64
	peerFinA atomic.Int64
	lastRx   atomic.Int64 // unix nanos of the last frame received
	lastData atomic.Int64 // unix nanos of the last data frame received
	lastOut  atomic.Int64 // unix nanos of the last data frame the kernel accepted (the uplink is moving)

	framesOut, bytesOut, resumes, cuts, wdAborts, wdPings, chaosAborts, dupBytes atomic.Int64
	codes                                                                        []int
}

func newSess(sid string, W int, target net.Conn, cfg sessCfg) *sess {
	s := &sess{cfg: cfg, sid: sid, W: W, r: newRing(W), finTotal: -1, peerFin: -1, target: target, flowing: true,
		park: cfg.park, rate: rateInit, num: sessSeq.Add(1)}
	s.cond = sync.NewCond(&s.mu)
	s.peerFinA.Store(-1)
	now := time.Now().UnixNano()
	s.lastRx.Store(now)
	return s
}

// mirror publishes the fields the lock-free watchdog reads (call with s.mu held).
func (s *sess) mirror() {
	s.sentA.Store(s.sent)
	s.ackedA.Store(s.acked)
	s.peerFinA.Store(s.peerFin)
	s.curA.Store(s.cur)
}

func (s *sess) finished() bool {
	return s.finTotal >= 0 && s.acked >= s.finTotal && s.peerFin >= 0 && s.delivered >= s.peerFin
}

func (s *sess) fail(err error) {
	if s.err == nil && !s.done {
		s.err = err
	}
	s.cond.Broadcast()
}

// frameCap: half a second of the observed (acked) throughput, 16 KiB to 1 MiB, so a slow link still sees a whole
// frame (and its ack) well inside the watchdog's 4 s, and a fast one gets 1 MiB frames (call with s.mu held).
func (s *sess) frameCap() int {
	return min(max(int(s.rate/frameSlice), frameMin), frameMax)
}

// noteAck updates the throughput estimate from acks: it rises at once and decays gently (call with s.mu held).
func (s *sess) noteAck(prev int64) {
	now := time.Now()
	if s.rateT.IsZero() {
		s.rateT, s.rateB = now, prev
	}
	el := now.Sub(s.rateT)
	if el < 100*time.Millisecond {
		return
	}
	inst := float64(s.acked-s.rateB) / el.Seconds()
	if inst > s.rate {
		s.rate = inst
	} else {
		s.rate = 0.7*s.rate + 0.3*inst
	}
	s.rateT, s.rateB = now, s.acked
}

// rewind restarts the own stream at offset n, the peer's delivered count (call with s.mu held).
func (s *sess) rewind(n int64) error {
	if n < s.r.base || n > s.r.end {
		return fmt.Errorf("resume offset %d outside the replay ring [%d, %d]", n, s.r.base, s.r.end)
	}
	s.r.trim(n)
	s.acked = max(s.acked, n)
	s.sent = n
	s.gen++
	s.finSent = false
	s.flowing = true
	s.waitingRx = false
	s.mirror()
	s.cond.Broadcast()
	return nil
}

// checkDone closes the current leg with 1000 once finished (call with s.mu held). The session ends when that
// close completes, the peer closes 1000, or the relay no longer knows the session.
func (s *sess) checkDone() {
	if s.done || s.err != nil || !s.finished() || s.cur == nil || s.closing == s.cur {
		return
	}
	w := s.cur
	s.closing = w
	go func() {
		w.writeMasked(0x8, []byte{0x03, 0xE8})
		w.c.SetReadDeadline(time.Now().Add(closeWait))
	}()
}

// ---- build 3: clean end when the target is gone (SPEC-0.10.1-b3 section 1)
//
// ssh terminates its ProxyCommand when the session ends, often before the PC client has sent its fin and its clean
// close, so the relay parks the session and (in build 2) this end held it, and its pool slot, until the park
// deadline (4002). Once the target has ended its own stream and the peer has acked all of it (x.fin acked), the
// peer's remaining stream has nowhere useful to go when the target is gone, so the session is closed 1000 here:
//   - at once if a write to the target failed after its end (targetGone);
//   - at once if the peer's leg is gone (the relay said "hold") and the target has taken no peer byte for the grace;
//   - otherwise after the grace with no peer byte written to the target, which leaves time for the peer's fin in
//     flight, so a normal session still ends with both fins exchanged.
// A target that keeps reading (a half-closing server, not sshd) keeps the session open while bytes reach it, and a
// queue the target has not taken yet is never dropped, except after a failed write. The peer learns at once: the
// relay passes the 1000 on (or, if the peer's leg was parked, ends the session at once and answers a later resume
// 410); a build-3 peer treats that as a clean end whose own remaining bytes were moot.
//
// Build 4 (review-b3 M1): the two quiescence branches (held + quiet, and the grace) apply only where they are provably
// safe: to an SSH target (its stream began with an SSH version line; SSH has no half-close, so once the server's
// stream has ended the client's further bytes are moot), where a held session now ends at once. Any other target ends
// only on proof that it is gone both ways (a failed write after its end) or on the peer's fin; a held session then
// waits for its resume or the park deadline, as in build 2, and lends its pool slot meanwhile. -gone-quiet any restores
// build 3 for every target; -gone-quiet off allows proof only. Arming is unchanged: the peer must have acked the
// target's whole stream (acked >= finTotal); an ack that arrives before the target's end counts, since the fin
// carries no data.

// goneArmed: the target ended its own stream, the peer acked all of it, and the peer's stream is not finished here
// (call with s.mu held).
func (s *sess) goneArmed() bool {
	return s.finTotal >= 0 && s.acked >= s.finTotal && !(s.peerFin >= 0 && s.delivered >= s.peerFin)
}

func (s *sess) goneGrace() time.Duration {
	if s.cfg.goneGrace > 0 {
		return s.cfg.goneGrace
	}
	return defaultGoneGrace
}

// quietMode is the -gone-quiet mode ("ssh", "any" or "off").
func (s *sess) quietMode() string {
	switch s.cfg.goneQuiet {
	case "any", "off":
		return s.cfg.goneQuiet
	}
	return "ssh"
}

// noteHead records the target's first bytes until an SSH version line is seen or ruled out (RFC 4253 section 4.2: the
// server may send other lines first; the version line starts "SSH-") (call with s.mu held).
func (s *sess) noteHead(p []byte, ended bool) {
	if s.headDone {
		return
	}
	s.head = append(s.head, p[:min(len(p), 1024-len(s.head))]...)
	for rest := s.head; ; {
		i := strings.IndexByte(string(rest), '\n')
		line := rest
		if i >= 0 {
			line = rest[:i]
		}
		if strings.HasPrefix(string(line), "SSH-2.0-") || strings.HasPrefix(string(line), "SSH-1.99-") {
			s.sshTarget, s.headDone = true, true
			break
		}
		if i < 0 {
			break
		}
		rest = rest[i+1:]
	}
	if ended || len(s.head) >= 1024 {
		s.headDone = true
	}
	if s.headDone {
		s.head = nil
	}
}

// goneDue decides whether a target-gone end is due now; armedAt is when goneArmed() first held (call with s.mu held).
func (s *sess) goneDue(now, armedAt time.Time) bool {
	if s.cur == nil || s.closing == s.cur {
		return false // our own leg is being resumed, or already closing
	}
	if s.targetGone {
		return true // a write failed after the target's end: it is gone both ways
	}
	if s.qBytes > 0 {
		return false // the target still has peer bytes to take
	}
	mode := s.quietMode()
	if mode == "off" || (mode == "ssh" && !s.sshTarget) {
		// Build 4 (M1): no proof the target is gone both ways (a half-closing target may still be reading, and a cut
		// peer may still send): only a failed write or the peer's fin ends the session; a held session waits for its
		// resume or the park deadline, and lends its pool slot meanwhile (-lend-after).
		return false
	}
	if mode == "ssh" && s.held {
		// An SSH server whose stream ended (and was acked) has closed the connection: SSH has no half-close, so the
		// peer's remaining bytes are moot, and with its leg gone there is no fin in flight to wait for.
		return true
	}
	grace := s.goneGrace()
	quiet := s.lastDeliv.IsZero() || now.Sub(s.lastDeliv) >= grace
	if s.held && quiet {
		return true // the peer's leg is gone (parked): there is no fin in flight to wait for
	}
	since := armedAt
	if s.lastDeliv.After(since) {
		since = s.lastDeliv
	}
	return now.Sub(since) >= grace
}

// goneWatch runs for the session's life; it polls (gonePoll) only while goneArmed() holds.
func (s *sess) goneWatch() {
	if s.cfg.lingerPark {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	var armedAt time.Time
	for {
		for !(s.done || s.err != nil || s.stopped) && !s.goneArmed() {
			armedAt = time.Time{}
			s.cond.Wait()
		}
		if s.done || s.err != nil || s.stopped {
			return
		}
		now := time.Now()
		if armedAt.IsZero() {
			armedAt = now
		}
		if s.goneDue(now, armedAt) {
			w := s.cur
			s.closing = w
			s.targetEnd = true
			log.Printf("session %d: target gone (its stream ended and was acked; peer fin %v, held %v, write failed %v, ssh %v): closing 1000",
				s.num, s.peerFin >= 0, s.held, s.targetGone, s.sshTarget)
			go func() {
				w.writeMasked(0x8, []byte{0x03, 0xE8})
				w.c.SetReadDeadline(time.Now().Add(closeWait))
			}()
		}
		if m := s.quietMode(); m == "off" || (m == "ssh" && !s.sshTarget) {
			// build 4: no time-based end for this target: only a state change (a failed write, the peer's fin, a new
			// leg, the end) can make it due, and each of those broadcasts. No polling while armed.
			s.cond.Wait()
			continue
		}
		s.mu.Unlock()
		time.Sleep(gonePoll)
		s.mu.Lock()
	}
}

// ---- build 4: lend the pool slot of a held session (review-b3 C1, the residual case)
//
// When ssh terminates its ProxyCommand before the PC forwarded anything (not even ssh's DISCONNECT), sshd never ends,
// so no target-gone end can fire, and a cut PC that is still alive must be able to resume within the park: the
// session must stay. What must not stay is its claim on the pool: after lendAfter of hold, the session frees its pool
// slot (cfg.lend) so a new idle leg is dialed, and keeps running until it resumes or the relay's park deadline ends
// it. No byte is dropped; only the pool's capacity is restored. The total stays within pool + -lend-max legs, and the
// relay's max_legs cap (429) bounds it too.

// armLend schedules the lend check for the hold that just started (call with s.mu held).
func (s *sess) armLend() {
	if s.cfg.lendAfter > 0 && s.cfg.lend != nil && !s.lent {
		time.AfterFunc(s.cfg.lendAfter, s.maybeLend)
	}
}

func (s *sess) maybeLend() {
	s.mu.Lock()
	ok := s.held && !s.lent && !s.done && s.err == nil && !s.stopped && !s.heldAt.IsZero() &&
		time.Since(s.heldAt) >= s.cfg.lendAfter-time.Millisecond
	if ok {
		s.lent = true
	}
	held := s.held
	s.mu.Unlock()
	if !ok {
		return
	}
	if s.cfg.lend() {
		log.Printf("session %d: held %v (the peer's leg is gone): its pool slot is lent; the session waits for a resume or the park deadline",
			s.num, s.cfg.lendAfter)
		return
	}
	s.mu.Lock()
	s.lent = false // no slot may be lent now (the cap): try again later while the hold lasts
	if held && s.held && !s.done && !s.stopped {
		time.AfterFunc(s.cfg.lendAfter, s.maybeLend)
	}
	s.mu.Unlock()
}

func (s *sess) sendAck() {
	s.mu.Lock()
	if s.ackTimer != nil {
		s.ackTimer.Stop()
		s.ackTimer = nil
	}
	w, n := s.cur, s.delivered
	if w == nil || n <= s.lastAck {
		s.mu.Unlock()
		return
	}
	s.lastAck = n
	s.mu.Unlock()
	w.writeMasked(0x1, []byte("x.ack:"+strconv.FormatInt(n, 10))) // cumulative: order among acks is irrelevant
}

// giveUp ends the session from this side: the error is kept, and the current leg is closed with 4004 so the relay
// tells the peer at once (call without s.mu).
func (s *sess) giveUp(err error) {
	s.mu.Lock()
	s.fail(err)
	s.gaveUp = true
	w := s.cur
	s.mu.Unlock()
	if w != nil {
		// "x.abort" first: the relay acts on it at once (a client's close frame reaches it only ~10 s later).
		w.writeMasked(0x1, []byte("x.abort"))
		w.writeMasked(0x8, []byte{byte(codeAbandon >> 8), byte(codeAbandon & 0xFF)})
		time.AfterFunc(2*time.Second, w.abort) // let the frames leave, then drop the connection
	}
}

// ---- goroutines

// targetReader moves target bytes into the ring, coalescing what is immediately available (up to 1 MiB, or
// cfg.coalesce after the first read) into one append, so one target write burst becomes one data frame.
func (s *sess) targetReader() {
	buf := make([]byte, frameMax)
	for {
		n, err := s.target.Read(buf)
		if n > 0 && err == nil && s.cfg.coalesce > 0 && n < len(buf) {
			deadline := time.Now().Add(s.cfg.coalesce)
			for n < len(buf) {
				s.target.SetReadDeadline(deadline)
				m, e := s.target.Read(buf[n:])
				n += m
				if e != nil {
					var ne net.Error
					if !(errors.As(e, &ne) && ne.Timeout()) {
						err = e
					}
					break
				}
			}
			s.target.SetReadDeadline(time.Time{})
		}
		p := buf[:n]
		s.mu.Lock()
		s.noteHead(p, err != nil) // build 4: is the target an SSH server?
		for len(p) > 0 {
			for s.r.free() == 0 && !s.done && s.err == nil && !s.stopped {
				s.cond.Wait()
			}
			if s.done || s.err != nil || s.stopped {
				s.mu.Unlock()
				return
			}
			p = p[s.r.write(p):]
			s.cond.Broadcast()
		}
		if err != nil {
			s.finTotal = s.r.end
			s.cond.Broadcast()
			s.mu.Unlock()
			return
		}
		s.mu.Unlock()
	}
}

func (s *sess) sender() {
	buf := make([]byte, frameMax)
	ready := func() bool {
		if s.done || s.err != nil || s.stopped {
			return true
		}
		if !s.flowing || s.cur == nil {
			return false
		}
		return s.sent < s.r.end || (s.finTotal >= 0 && !s.finSent && s.sent >= s.finTotal)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for {
		for !ready() {
			s.cond.Wait()
		}
		if s.done || s.err != nil || s.stopped {
			return
		}
		w, gen := s.cur, s.gen
		var err error
		if s.sent < s.r.base {
			// an offset bug must end the session loudly, never panic the process or stall
			e := fmt.Errorf("sender at %d below the replay ring [%d, %d]", s.sent, s.r.base, s.r.end)
			s.mu.Unlock()
			s.giveUp(e)
			s.mu.Lock()
			return
		}
		if s.sent < s.r.end {
			n := s.r.read(s.sent, buf[:s.frameCap()])
			w.wmu.Lock()
			s.mu.Unlock()
			err = w.writeLocked(0x2, buf[:n])
			w.wmu.Unlock()
			s.mu.Lock()
			if err == nil {
				s.lastOut.Store(time.Now().UnixNano())
			}
			if err == nil && gen == s.gen && w == s.cur {
				s.sent += int64(n)
				s.framesOut.Add(1)
				s.bytesOut.Add(int64(n))
				s.mirror()
			}
		} else {
			msg := []byte("x.fin:" + strconv.FormatInt(s.finTotal, 10))
			w.wmu.Lock()
			s.mu.Unlock()
			err = w.writeLocked(0x1, msg)
			w.wmu.Unlock()
			s.mu.Lock()
			if err == nil && gen == s.gen && w == s.cur {
				s.finSent = true
			}
		}
		if err != nil {
			if !errors.Is(err, errLegClosed) {
				w.abort() // the reader sees it and the supervisor resumes; wait for the next leg or a rewind
			}
			// build 4: errLegClosed means our own close frame (a clean end) left first: never abort that leg, or its
			// close handshake becomes a 1006 and a resume; wait for the close to complete instead.
			for !(s.done || s.err != nil || s.stopped || s.cur != w || s.gen != gen) {
				s.cond.Wait()
			}
		}
	}
}

// deliverer writes accepted peer bytes to the target, outside every lock, acks them once written, and passes the
// peer's fin on as a half-close once everything before it is written.
func (s *sess) deliverer() {
	s.mu.Lock()
	defer s.mu.Unlock()
	for {
		if s.err != nil || s.stopped {
			return
		}
		if len(s.q) > 0 {
			p := s.q[0]
			s.q[0] = nil
			s.q = s.q[1:]
			gone := s.targetGone
			s.mu.Unlock()
			var err error
			if !gone {
				_, err = s.target.Write(p)
			}
			s.mu.Lock()
			s.qBytes -= len(p)
			wrote := !gone && err == nil
			if err != nil && s.finTotal >= 0 {
				// The target already ended its own side (sshd closed): the peer's last bytes have nowhere to go.
				// Discard them instead of failing the session on a benign end-of-session reset.
				s.targetGone, err = true, nil
			}
			if err != nil {
				if s.stopped {
					return
				}
				s.mu.Unlock()
				s.giveUp(fmt.Errorf("target write: %w", err))
				s.mu.Lock()
				return
			}
			s.delivered += int64(len(p))
			if wrote {
				s.lastDeliv = time.Now() // the target took bytes: it is still reading
			}
			due := s.delivered-s.lastAck >= ackEvery(s.W)
			if !due && s.ackTimer == nil {
				s.ackTimer = time.AfterFunc(ackDelay, s.sendAck)
			}
			s.cond.Broadcast()
			if due {
				s.mu.Unlock()
				s.sendAck()
				s.mu.Lock()
			}
			s.checkDone()
			continue
		}
		if s.peerFin >= 0 && s.delivered >= s.peerFin && !s.halfClosed {
			s.halfClosed = true
			s.mu.Unlock()
			if tc, ok := s.target.(interface{ CloseWrite() error }); ok {
				tc.CloseWrite() // the peer is done sending: pass the half-close on to the target
			}
			s.sendAck()
			s.mu.Lock()
			s.checkDone()
			continue
		}
		s.cond.Wait()
	}
}

// watchdog: active and silent for wdPing -> text "ping" (auto-answered "pong"); for wdAbort -> drop the leg.
// Silence means no frame received and no data frame accepted by the kernel (an uplink that is moving, however
// slowly, is alive). It takes no lock, so a write blocked on a stalled path can never stop it.
func (s *sess) watchdog(stop chan struct{}) {
	t := time.NewTicker(wdTick)
	defer t.Stop()
	var pingAt int64
	ref := time.Now().UnixNano() // silence counts only while active: from the later of the last frame and activation
	for {
		select {
		case <-stop:
			return
		case <-t.C:
		}
		now := time.Now().UnixNano()
		w := s.curA.Load()
		active := w != nil && (s.sentA.Load() > s.ackedA.Load() ||
			(now-s.lastData.Load() < int64(activeRx) && s.peerFinA.Load() < 0))
		if !active {
			ref = now
			continue
		}
		heard := max(s.lastRx.Load(), s.lastOut.Load(), ref)
		silent := now - heard
		if silent >= int64(wdAbort) {
			s.wdAborts.Add(1)
			log.Printf("session %d: watchdog: silent %v while active; dropping the leg", s.num, time.Duration(silent).Round(time.Millisecond))
			s.lastRx.Store(now)
			w.abort() // first, and without s.mu: a writer blocked on the dead path holds locks until this
			// (the supervisor shrinks the frame size when it sees the cut)
		} else if silent >= int64(wdPing) && pingAt < heard {
			s.wdPings.Add(1)
			pingAt = now
			go w.writeMasked(0x1, []byte("ping"))
		}
	}
}

// ---- one leg

// readLeg handles one leg's frames until it ends and returns the close code (1006 without a close frame) and
// reason.
func (s *sess) readLeg(w *wsConn) (int, string) {
	stop := make(chan struct{})
	defer close(stop)
	keepAlive(w, s.cfg.ping, stop)
	for {
		op, p, err := readPeerFrame(w.r, false)
		if err != nil {
			return 1006, ""
		}
		s.lastRx.Store(time.Now().UnixNano())
		if s.cfg.ping > 0 {
			s.mu.Lock()
			if s.closing != w {
				w.c.SetReadDeadline(time.Now().Add(3 * s.cfg.ping))
			}
			s.mu.Unlock()
		}
		switch op {
		case 0x8:
			code, reason := 1005, ""
			if len(p) >= 2 {
				code = int(p[0])<<8 | int(p[1])
				reason = string(p[2:])
			}
			w.writeMasked(0x8, p[:min(2, len(p))]) // answer the close handshake
			return code, reason
		case 0x9:
			go w.writeMasked(0xA, p)
		case 0x0, 0x2:
			s.lastData.Store(time.Now().UnixNano())
			if err := s.onData(p); err != nil {
				s.giveUp(err)
				return codeAbandon, ""
			}
		case 0x1:
			if err := s.onText(w, string(p)); err != nil {
				s.giveUp(err)
				return codeAbandon, ""
			}
			s.mu.Lock()
			ended := s.err != nil // the peer's "x.abort"
			s.mu.Unlock()
			if ended {
				return codeAbandon, "peer gave up"
			}
		}
	}
}

// onData accepts the peer's bytes into the delivery queue; it never blocks on the target.
func (s *sess) onData(p []byte) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.awaitRx {
		return errors.New("peer data before its x.rx after a resume")
	}
	start := s.roff
	s.roff += int64(len(p))
	if start > s.rx {
		return fmt.Errorf("data at offset %d but only %d received", start, s.rx)
	}
	if s.roff <= s.rx {
		s.dupBytes.Add(int64(len(p))) // a retransmission of bytes already accepted
		return nil
	}
	if s.peerFin >= 0 {
		return errors.New("data after the peer's fin")
	}
	p = p[s.rx-start:]
	if s.qBytes+len(p) > s.W {
		return fmt.Errorf("the peer overran the window: %d queued + %d > %d", s.qBytes, len(p), s.W)
	}
	s.q = append(s.q, p)
	s.qBytes += len(p)
	s.rx += int64(len(p))
	s.cond.Broadcast()
	return nil
}

// traceCtl (test flag -trace) logs every control frame a session receives, with a local session number (no sid).
var traceCtl bool
var sessSeq atomic.Int64

func (s *sess) onText(w *wsConn, t string) error {
	num := func(prefix string) (int64, error) { return strconv.ParseInt(t[len(prefix):], 10, 64) }
	s.mu.Lock()
	defer s.mu.Unlock()
	if traceCtl && !strings.HasPrefix(t, "x.ack:") && t != "pong" {
		shown := t
		if strings.HasPrefix(t, "sid:") {
			shown = "sid:\u2026"
		}
		log.Printf("session %d: recv %s (sent %d acked %d rx %d delivered %d q %d flowing %v awaitRx %v waitingRx %v)",
			s.num, shown, s.sent, s.acked, s.rx, s.delivered, s.qBytes, s.flowing, s.awaitRx, s.waitingRx)
	}
	switch {
	case strings.HasPrefix(t, "x.ack:"):
		n, err := num("x.ack:")
		if err != nil {
			return fmt.Errorf("bad %q", t)
		}
		if n > s.acked {
			prev := s.acked
			s.acked = n
			// Never trim above sent: after a rewind to the peer's delivered count, an ack in flight may already
			// cover bytes we are about to re-send; the peer drops them as duplicates, and our offsets must stay in
			// step with its count of the stream.
			s.r.trim(min(n, s.sent))
			s.noteAck(prev)
			s.mirror()
			s.cond.Broadcast()
			s.checkDone()
		}
	case strings.HasPrefix(t, "x.fin:"):
		n, err := num("x.fin:")
		if err != nil {
			return fmt.Errorf("bad %q", t)
		}
		if s.peerFin < 0 {
			if n != s.rx {
				return fmt.Errorf("fin at %d but %d bytes received", n, s.rx)
			}
			s.peerFin = n
			s.mirror()
			s.cond.Broadcast() // the deliverer half-closes the target once it has written up to n
		}
	case strings.HasPrefix(t, "x.rx:"):
		n, err := num("x.rx:")
		if err != nil {
			return fmt.Errorf("bad %q", t)
		}
		s.awaitRx = false // the offsets are exchanged: peer data may follow
		if s.waitingRx {
			if err := s.rewind(n); err != nil {
				return err
			}
		}
		s.checkDone()
	case t == "hold":
		s.flowing = false
		s.held = true
		if s.heldAt.IsZero() {
			s.heldAt = time.Now()
			s.armLend()
		}
		s.cond.Broadcast() // build 3: a held session whose target is gone ends at once (goneWatch)
	case strings.HasPrefix(t, "resume:"):
		n, err := num("resume:")
		if err != nil {
			return fmt.Errorf("bad %q", t)
		}
		s.held = false
		s.heldAt = time.Time{}
		if err := s.rewind(n); err != nil {
			return err
		}
		if !s.awaitRx {
			// A survivor: the peer re-sends from what we delivered; the bytes we already queued are dropped.
			s.roff = s.delivered
		}
		// The relay forwards this leg's frames only after its x.rx: write it before any retransmission (the
		// sender needs s.mu to pick its next frame, and takes the write lock after it).
		s.awaitRx = false // offsets exchanged: the peer's next byte is at roff
		w.wmu.Lock()
		msg := []byte("x.rx:" + strconv.FormatInt(s.roff, 10))
		s.mu.Unlock()
		w.writeLocked(0x1, msg)
		w.wmu.Unlock()
		s.mu.Lock()
		s.checkDone()
	case t == "resumed":
		s.waitingRx = true
		s.flowing = false
	case strings.HasPrefix(t, "park:"):
		if ms, err := num("park:"); err == nil && ms > 0 {
			s.park = time.Duration(ms) * time.Millisecond
		}
	case strings.HasPrefix(t, "sid:"):
		if t[4:] != s.sid {
			return errors.New("resumed into another session")
		}
	case t == "x.abort":
		s.fail(errors.New("the peer gave up (x.abort)"))
	}
	return nil
}

// ---- supervisor

// run drives the session over first and its replacements until it ends; it returns nil for a clean end.
func (s *sess) run(first *wsConn) error {
	stop := make(chan struct{})
	defer close(stop)
	s.mu.Lock()
	s.cur = first
	s.mirror()
	s.mu.Unlock()
	go s.targetReader()
	go s.sender()
	go s.deliverer()
	go s.watchdog(stop)
	go s.goneWatch()
	w := first
	for {
		code, reason := s.readLeg(w)
		s.mu.Lock()
		if !s.gaveUp {
			w.abort() // (after giving up, the leg is dropped 2 s later, once "x.abort" and 4004 have left)
		}
		s.codes = append(s.codes, code)
		if s.err != nil {
			break
		}
		if code == codeNormal && s.closing == w {
			s.done = true // our clean close completed
			break
		}
		if code == codeNormal {
			s.peerEndedClean()
			break
		}
		if code == codeNoReady {
			// build 4: this leg did not prove alive in time (a stalled open or a cut after "go"); the relay gave the
			// PC to another leg, which carries the session from offset 0. Nothing of the PC reached us: end, no resume.
			s.done, s.moved = true, true
			log.Printf("session %d: the relay moved this pairing to another leg (4007 no ready)", s.num)
			break
		}
		if code == codeIdle {
			s.done, s.idleEnd = true, true // reaped idle by the relay: a final, normal end
			log.Printf("session: idle pair reaped by the relay (4005)")
			break
		}
		if final := finalClose(code, reason); final != "" {
			if s.finished() {
				s.done = true
			} else {
				s.fail(errors.New(final))
			}
			break
		}
		s.cuts.Add(1)
		s.cur = nil
		s.flowing = false
		s.waitingRx = false
		s.held = false // the peer's state is unknown until the resume answers "resumed" or "hold"
		s.heldAt = time.Time{}
		s.rate = max(s.rate/4, float64(frameMin*frameSlice))
		if s.cutAt.IsZero() {
			s.cutAt = time.Now()
		}
		s.mirror()
		s.cond.Broadcast()
		s.mu.Unlock()
		nw, rx, err := s.redial()
		s.mu.Lock()
		if errors.Is(err, errPeerDone) {
			s.peerEndedClean()
			break
		}
		if err != nil {
			if s.finished() {
				s.done = true // the peer finished and left; nothing of ours is outstanding
			} else {
				s.fail(err)
			}
			break
		}
		s.cur = nw
		s.roff = rx           // the peer re-sends from the offset this dial reported
		s.awaitRx = true      // and nothing of it is accepted before its x.rx
		s.cutAt = time.Time{} // the relay restarted its deadline (or holds the session): a new cut is a new outage
		s.lastRx.Store(time.Now().UnixNano())
		s.resumes.Add(1)
		s.mirror()
		s.cond.Broadcast()
		s.mu.Unlock()
		w = nw
	}
	if s.ackTimer != nil {
		s.ackTimer.Stop()
	}
	err := s.err
	if err == nil {
		s.done = true
		// a clean end has written everything; otherwise give the target a bounded moment for the last bytes
		end := time.Now().Add(drainWait)
		for s.qBytes > 0 && s.err == nil && time.Now().Before(end) {
			s.mu.Unlock()
			time.Sleep(20 * time.Millisecond)
			s.mu.Lock()
		}
	}
	s.stopped = true
	s.cur = nil
	s.mirror()
	s.cond.Broadcast()
	s.mu.Unlock()
	s.target.Close() // unblocks a target write or read in progress: no goroutine outlives the session
	return err
}

// finalClose names a close code that ends the session (no resume), or returns "".
func finalClose(code int, reason string) string {
	switch {
	case code == codeLease && strings.HasPrefix(reason, "lease"):
		return "lease expired or revoked (1001)"
	case code == codeLost:
		return "session lost: park deadline passed (4002)"
	case code == codeAbandon:
		return "the peer gave up (4004)"
	case code == codeDisplaced:
		return "another endpoint resumed this session (4006)"
	case code == codeNoReady:
		return "the relay moved this pairing to another leg (4007: no ready in time)"
	}
	return "" // 1006, 4001, 1011, 1013, a 1001 from the runtime ... : resume
}

var errPeerDone = errors.New("the peer ended the session cleanly (410)")

// peerEndedClean: the peer closed 1000 (or a resume got 410). It does so only after our fin was delivered to it and
// its own fin was acked by us, that is after we had accepted its whole stream (acks carry delivered bytes, so rx is
// its total). An x.fin or our last ack lost in a cut changes nothing: infer them; the deliverer still writes what is
// queued and half-closes the target. Only a peer that ends before our own stream ended is an error (call with s.mu
// held).
func (s *sess) peerEndedClean() {
	if s.finTotal < 0 {
		s.fail(errors.New("the peer ended the session before both streams finished"))
		return
	}
	if s.peerFin < 0 {
		s.peerFin = s.rx
	}
	s.acked = max(s.acked, s.finTotal)
	s.mirror()
	s.done = true
	s.cond.Broadcast()
}

// redial resumes the session on a fresh leg until the relay's park deadline (plus slack) has passed since the cut.
// It returns the leg and the offset it reported (X-DBR-Rx: bytes delivered to the target).
func (s *sess) redial() (*wsConn, int64, error) {
	for i := 0; ; i++ {
		s.mu.Lock()
		rx, cutAt, park := s.delivered, s.cutAt, s.park
		s.mu.Unlock()
		w, err := s.cfg.dial(s.sid, rx)
		if err == nil {
			return w, rx, nil
		}
		var rf errRefused
		if errors.As(err, &rf) && rf.code == 410 {
			return nil, 0, errPeerDone
		}
		if errors.As(err, &rf) && (rf.code == 400 || rf.code == 403 || rf.code == 404) {
			return nil, 0, fmt.Errorf("resume refused %d", rf.code)
		}
		delay := resumeBackoff[min(i, len(resumeBackoff)-1)]
		if time.Since(cutAt)+delay > park+parkSlack {
			return nil, 0, fmt.Errorf("resume failed until the park deadline: %s", safeErr(err))
		}
		log.Printf("session: resume dial failed (%s); retry in %v", safeErr(err), delay)
		time.Sleep(delay)
	}
}

// ---- chaos (test knob: -chaos-every)

var chaosSet = struct {
	sync.Mutex
	m map[*sess]struct{}
}{m: map[*sess]struct{}{}}

func chaosRegister(s *sess, on bool) {
	chaosSet.Lock()
	defer chaosSet.Unlock()
	if on {
		chaosSet.m[s] = struct{}{}
	} else {
		delete(chaosSet.m, s)
	}
}

// chaosLoop aborts the leg of a random active session about every `every` (uniform 0.5-1.5 x).
func chaosLoop(every time.Duration) {
	for {
		time.Sleep(time.Duration(float64(every) * (0.5 + rand.Float64())))
		chaosSet.Lock()
		var pick []*sess
		now := time.Now().UnixNano()
		for s := range chaosSet.m {
			if s.curA.Load() != nil && (s.sentA.Load() > s.ackedA.Load() || now-s.lastData.Load() < int64(2*time.Second)) {
				pick = append(pick, s)
			}
		}
		chaosSet.Unlock()
		if len(pick) > 0 {
			s := pick[rand.IntN(len(pick))]
			if w := s.curA.Load(); w != nil {
				s.chaosAborts.Add(1)
				log.Printf("session %d: chaos: dropping a leg", s.num)
				w.abort()
			}
		}
	}
}
