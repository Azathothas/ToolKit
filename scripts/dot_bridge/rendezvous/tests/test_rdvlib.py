"""Unit tests for rdvlib's protocol-3 ResumableLeg against a fake transport (no network, no Worker).

    python -m unittest test_rdvlib -v        (from scripts/)

FakeRelay models the Durable Object's protocol-3 rules (SPEC-0.10.1 section 2): fresh pairing (sid, win, go/paired),
x.-frame forwarding, park + hold on a cut, resume with X-DBR-Rx, the survivor's binary gated until its x.rx,
both-legs-dead parking, 404/409 refusals, the park deadline (4002) and the clean-close rule. Frames from an
endpoint reach the relay after a random delay, so frames in flight across a cut are exercised.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import random
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dot_bridge.rendezvous import rdvlib as R  # noqa: E402


def setUpModule():
    from unittest.mock import patch

    clean = {k: v for k, v in os.environ.items() if not k.startswith("RDV_")}
    unittest.enterModuleContext(patch.dict(os.environ, clean, clear=True))


class FakeConn:
    def __init__(self, relay, role):
        self.relay, self.role = relay, role
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.outq: asyncio.Queue = asyncio.Queue()
        self.inraw: asyncio.Queue = asyncio.Queue()
        self.dead = False
        self.prog = 0.0  # last time bytes moved on this "TCP connection" (either way)
        self.pump = asyncio.create_task(self._pump())
        self.inpump = asyncio.create_task(self._inpump()) if relay.rate else None
        relay.conns.append(self)

    async def _transit(self, n):
        """A slow link: binary frames move at relay.rate, in steps that each count as progress."""
        step = max(1024, int(self.relay.rate * 0.05))
        left = n
        while left > 0 and not self.dead:
            k = min(left, step)
            await asyncio.sleep(k / self.relay.rate)
            if self.relay.progress:
                self.prog = time.monotonic()
            left -= k

    async def _pump(self):
        while True:
            m = await self.outq.get()
            if self.relay.rate and not isinstance(m, str):
                await self._transit(len(m))  # text frames queue behind data, as on one TCP connection
            elif self.relay.delay and random.random() < 0.3:
                await asyncio.sleep(random.uniform(0, self.relay.delay))
            if not self.dead:
                self.relay.from_endpoint(self, m)

    async def _inpump(self):
        while True:
            m = await self.inraw.get()
            if not isinstance(m, (str, R.Closed)):
                await self._transit(len(m))
            if not self.dead or isinstance(m, R.Closed):
                self.inbox.put_nowait(m)

    def progress(self, now):
        return self.prog

    def stop(self):
        for t in (self.pump, self.inpump):
            if t is not None:
                t.cancel()

    # endpoint side
    async def send(self, data):
        if self.dead:
            raise ConnectionError("dead")
        self.outq.put_nowait(bytes(data))
        await asyncio.sleep(0)

    def ctl(self, text):
        if not self.dead:
            self.outq.put_nowait(text)

    async def recv(self):
        m = await self.inbox.get()
        if isinstance(m, R.Closed):
            self.inbox.put_nowait(m)
            raise m
        return m

    def abort(self):
        self.relay.cut(self)

    async def close(self, code=1000, reason=""):
        while not self.outq.empty() and not self.dead:  # queued frames go before the close, as on a socket
            await asyncio.sleep(0.001)
        await asyncio.sleep(self.relay.delay)
        if not self.dead:
            self.dead = True
            self.relay.closed(self, code)
            self.inbox.put_nowait(R.Closed(code))

    # relay side
    def deliver(self, m):
        if not self.dead:
            (self.inraw if self.relay.rate else self.inbox).put_nowait(m)


RELAYS: list = []


class FakeRelay:
    def __init__(self, W=64 << 10, park_s=5.0, delay=0.002, notice=0.0, rate=None, progress=True):
        self.W, self.park_s, self.delay, self.notice = W, park_s, delay, notice
        self.rate, self.progress = rate, progress  # a slow link (bytes/s), and whether it shows partial progress
        self.conns = []
        RELAYS.append(self)
        self.cut_resumed = 0  # cut this many "resumed" legs before the survivor's x.rx reaches them
        self.sid = "ab" * 24
        self.legs = {"c": None, "p": None}
        self.parked = False
        self.lost = False
        self.rx = {}
        self.gate = {}  # conn -> resume:<n> frames sent to it whose x.rx has not come back yet
        self.fresh = {}
        self.deadline = None
        self.counts = {"parks": 0, "resumes": 0, "refused": 0, "dropped": 0, "acks": 0}
        self.park_gen = 0
        self.done_role = None

    def dialer(self, role):
        async def dial(resume):
            await asyncio.sleep(0.001)
            if resume is None:
                c = FakeConn(self, role)
                self.fresh[role] = c
                if len(self.fresh) == 2:
                    self.legs = dict(self.fresh)
                    for r, conn in self.legs.items():
                        for m in (
                            f"sid:{self.sid}",
                            f"win:{self.W}",
                            f"park:{int(self.park_s * 1000)}",
                            "go" if r == "c" else "paired",
                        ):
                            conn.deliver(m)
                return c
            sid, rx = resume
            if sid == self.sid and self.done_role and not self.lost:
                raise R.Refused(410)  # the peer ended cleanly ("peer done")
            if sid != self.sid or self.lost:
                self.counts["refused"] += 1
                raise R.Refused(404)
            old = self.legs[role]
            if old is not None and not old.dead:
                self.counts["refused"] += 1
                raise R.Refused(409)
            if old is not None:  # cut but not yet noticed: a resume dial proves it gone
                self._park(old)
            c = FakeConn(self, role)
            self.legs[role] = c
            other = self.legs["c" if role == "p" else "p"]
            self.counts["resumes"] += 1
            for m in (f"sid:{self.sid}", f"win:{self.W}", f"park:{int(self.park_s * 1000)}"):
                c.deliver(m)
            if other is not None and other.role in self.rx_wait():
                # both dead: the other is holding; both get resume:<other's rx>
                other.deliver(f"resume:{rx}")
                c.deliver(f"resume:{self.rx[other.role]}")
                self.gate[other] = self.gate.get(other, 0) + 1
                self.gate[c] = 1
                self.rx.clear()
                self.parked = False
            elif other is not None:
                other.deliver(f"resume:{rx}")
                self.gate[other] = self.gate.get(other, 0) + 1
                c.deliver("resumed")
                self.parked = False
                if self.cut_resumed > 0:  # the resumed leg dies before the survivor's x.rx reaches it
                    self.cut_resumed -= 1
                    asyncio.get_running_loop().call_later(random.uniform(0, 0.004), self.cut, c)
            else:
                self.rx[role] = rx
                c.deliver("hold")
            return c

        return dial

    def rx_wait(self):
        return set(self.rx)

    def peer(self, conn):
        o = self.legs["c" if conn.role == "p" else "p"]
        return o if o is not None and not o.dead else None

    def from_endpoint(self, conn, m):
        if self.legs.get(conn.role) is not conn:
            self.counts["dropped"] += 1
            return
        if isinstance(m, str):
            if m == "ping":
                conn.deliver("pong")
                return
            if m == "x.abort":  # the endpoint gives up: the relay closes the peer 4004 at once
                self.closed(conn, 4004)
                return
            if not m.startswith("x."):
                return
            if m.startswith("x.ack:"):
                self.counts["acks"] += 1
        if conn in self.gate:
            # a survivor's frames sent before it saw resume:<n> (data, x.fin, x.ack) are stale: drop all until x.rx
            # each resume:<n> gets exactly one x.rx, in order: only the reply to the latest one opens the gate
            if isinstance(m, str) and m.startswith("x.rx:"):
                self.gate[conn] -= 1
                if self.gate[conn] == 0:
                    del self.gate[conn]
                else:
                    self.counts["dropped"] += 1
                    return
            else:
                self.counts["dropped"] += 1
                return
        p = self.peer(conn)
        if p is not None and conn.role not in self.rx:
            p.deliver(m)
        else:
            self.counts["dropped"] += 1

    def stop(self):
        for c in self.conns:
            c.stop()

    def cut(self, conn):
        if conn.dead:
            return
        conn.dead = True
        conn.inbox.put_nowait(R.Closed(1006))
        loop = asyncio.get_running_loop()
        loop.call_later(self.notice, self._park, conn)

    def _park(self, conn):
        if self.legs.get(conn.role) is not conn:
            return
        self.legs[conn.role] = None
        self.gate.pop(conn, None)
        self.counts["parks"] += 1
        self.parked = True
        p = self.legs["c" if conn.role == "p" else "p"]
        if p is not None and p.role not in self.rx:
            p.deliver("hold")
        self.park_gen += 1
        asyncio.get_running_loop().call_later(self.park_s, self._expire, self.park_gen)

    def _expire(self, gen):
        if (
            gen == self.park_gen
            and self.parked
            and not self.lost
            and (self.legs["c"] is None or self.legs["p"] is None or self.rx)
        ):
            self.lost = True
            for c in self.legs.values():
                if c is not None and not c.dead:
                    c.dead = True
                    c.inbox.put_nowait(R.Closed(4002))

    def closed(self, conn, code):
        if self.legs.get(conn.role) is not conn:
            return
        if code == 4004:  # the endpoint gave up: the peer is told at once, the session is gone
            self.legs[conn.role] = None
            self.lost = True
            p = self.peer(conn)
            if p is not None:
                p.dead = True
                p.inbox.put_nowait(R.Closed(4004))
            return
        if code == 1000:
            self.legs[conn.role] = None
            self.done_role = conn.role
            p = self.peer(conn)
            if p is not None:
                p.dead = True
                p.inbox.put_nowait(R.Closed(1000))
        else:
            self._park(conn)


def pair(relay, **kw):
    c = R.ResumableLeg(relay.dialer("c"), park_s=relay.park_s, frame=kw.get("frame", 16 << 10))
    p = R.ResumableLeg(relay.dialer("p"), park_s=relay.park_s, frame=kw.get("frame", 16 << 10))
    return c, p


async def pump_send(leg, data, piece):
    for i in range(0, len(data), piece):
        await leg.send(data[i : i + piece])
    leg.send_eof()


async def drain(leg):
    h = hashlib.sha256()
    n = 0
    while True:
        d = await leg.recv()
        if not d:
            return n, h.hexdigest()
        h.update(d)
        n += len(d)


class RingTests(unittest.TestCase):
    def test_append_read_trim(self):
        r = R.Ring(100)
        r.append(b"abcdefghij")
        r.append(b"klmnop")
        self.assertEqual(r.read(0, 100), b"abcdefghijklmnop")
        self.assertEqual(r.read(8, 4), b"ijkl")
        r.trim(3)
        self.assertEqual((r.base, r.end, r.free()), (3, 16, 87))
        self.assertEqual(r.read(3, 5), b"defgh")
        r.trim(12)
        self.assertEqual(r.read(12, 100), b"mnop")
        self.assertEqual(r.read(16, 10), b"")
        with self.assertRaises(ValueError):
            r.read(2, 1)
        r.trim(1000)  # clamped to end
        self.assertEqual((r.base, r.end), (16, 16))

    def test_capacity(self):
        r = R.Ring(10)
        r.append(b"x" * 10)
        with self.assertRaises(ValueError):
            r.append(b"y")
        r.trim(4)
        r.append(b"y" * 4)
        self.assertEqual(r.read(4, 100), b"x" * 6 + b"y" * 4)


class LegTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        random.seed(1234)

    async def asyncTearDown(self):
        while RELAYS:
            RELAYS.pop().stop()
        await asyncio.sleep(0)

    async def run_pair(self, relay, size_c, size_p, chaos=None, piece=7000, timeout=60):
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        dc, dp = os.urandom(size_c), os.urandom(size_p)
        stop = asyncio.Event()

        async def chaos_task():
            while not stop.is_set():
                await asyncio.sleep(random.uniform(*chaos))
                leg = random.choice([c, p])
                if leg.conn is not None and not leg.done:
                    leg.conn.abort()

        ct = asyncio.create_task(chaos_task()) if chaos else None
        try:
            res = await asyncio.wait_for(
                asyncio.gather(pump_send(c, dc, piece), pump_send(p, dp, piece * 3), drain(c), drain(p)), timeout
            )
            stop.set()
            await asyncio.wait_for(asyncio.gather(c.wait_done(), p.wait_done()), 10)
        finally:
            stop.set()
            if ct:
                ct.cancel()
            await c.aclose()
            await p.aclose()
        self.assertEqual(res[2], (len(dp), hashlib.sha256(dp).hexdigest()))
        self.assertEqual(res[3], (len(dc), hashlib.sha256(dc).hexdigest()))
        return c, p

    async def test_handshake_and_offsets(self):
        relay = FakeRelay()
        c, p = await self.run_pair(relay, 300_000, 200_000)
        self.assertEqual((c.sid, c.W), (relay.sid, relay.W))
        self.assertEqual((c.sent, c.acked, c.fin_total), (300_000, 300_000, 300_000))
        self.assertEqual((p.rx, p.delivered, p.peer_fin), (300_000, 300_000, 300_000))
        self.assertEqual((c.rx, p.sent), (200_000, 200_000))
        self.assertTrue(c.done and p.done)
        self.assertEqual(relay.counts["parks"], 0)

    async def test_window_bounds_unacked(self):
        relay = FakeRelay(W=32 << 10)
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        t = asyncio.create_task(c.send(os.urandom(200 << 10)))
        await asyncio.sleep(0.2)  # nobody reads at p: the sender must stop at W
        self.assertLessEqual(c.ring.end - c.acked, 32 << 10)
        self.assertFalse(t.done())
        got = 0
        while got < (200 << 10):
            got += len(await p.recv())
            self.assertLessEqual(c.sent - c.acked, 32 << 10)
        await t
        await c.aclose()
        await p.aclose()

    async def test_ack_cadence(self):
        relay = FakeRelay(W=1 << 20)
        c, p = await self.run_pair(relay, 1 << 20, 0, piece=64 << 10)
        # 1 MiB delivered in 64 frames: about 4 acks of 256 KiB plus the fin ack, not one per frame
        self.assertEqual(c.stats["frames_out"], 64)
        self.assertLessEqual(relay.counts["acks"], 8)

    async def test_resume_after_cut_mid_stream(self):
        relay = FakeRelay(W=64 << 10)
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        data = os.urandom(600_000)
        sender = asyncio.create_task(pump_send(c, data, 5000))
        reader = asyncio.create_task(drain(p))
        while p.rx < 200_000:
            await asyncio.sleep(0.001)
        p.conn.abort()  # the PC leg is cut; c must be held, p resumes, c replays from p.rx
        n, h = await asyncio.wait_for(reader, 30)
        await sender
        p.send_eof()
        await drain(c)
        await asyncio.wait_for(asyncio.gather(c.wait_done(), p.wait_done()), 10)
        self.assertEqual((n, h), (len(data), hashlib.sha256(data).hexdigest()))
        self.assertEqual(p.stats["resumes"], 1)
        self.assertEqual(relay.counts["resumes"], 1)
        await c.aclose()
        await p.aclose()

    async def test_resume_late_notice_gets_409_then_succeeds(self):
        relay = FakeRelay(W=64 << 10, notice=0.6)  # the relay learns of the cut 0.6 s late
        orig = relay.dialer

        def dialer(role):
            d = orig(role)

            async def dial(resume):
                if resume and relay.legs[role] is not None and relay.legs[role].dead:
                    relay.counts["refused"] += 1  # the DO before it noticed: old leg still attached and healthy
                    raise R.Refused(409)
                return await d(resume)

            return dial

        relay.dialer = dialer
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        data = os.urandom(500_000)
        sender = asyncio.create_task(pump_send(c, data, 5000))
        reader = asyncio.create_task(drain(p))
        while p.rx < 100_000:
            await asyncio.sleep(0.001)
        c.conn.abort()  # the container leg this time
        n, h = await asyncio.wait_for(reader, 30)
        await sender
        p.send_eof()
        await drain(c)
        await asyncio.wait_for(asyncio.gather(c.wait_done(), p.wait_done()), 10)
        self.assertEqual((n, h), (len(data), hashlib.sha256(data).hexdigest()))
        self.assertGreaterEqual(relay.counts["refused"], 1)
        self.assertEqual(c.stats["resumes"], 1)
        await c.aclose()
        await p.aclose()

    async def test_chaos_both_directions(self):
        relay = FakeRelay(W=48 << 10, park_s=10)
        c, p = await self.run_pair(relay, 3_000_000, 2_000_000, chaos=(0.02, 0.08), timeout=120)
        self.assertGreater(c.stats["resumes"] + p.stats["resumes"], 3)
        self.assertGreater(relay.counts["dropped"], 0)  # frames in flight across cuts were dropped, not misplaced

    async def test_both_legs_dead(self):
        relay = FakeRelay(W=64 << 10)
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        dc, dp = os.urandom(300_000), os.urandom(300_000)
        tasks = [asyncio.create_task(x) for x in (pump_send(c, dc, 4000), pump_send(p, dp, 4000), drain(c), drain(p))]
        while c.rx < 50_000 or p.rx < 50_000:
            await asyncio.sleep(0.001)
        c.conn.abort()
        p.conn.abort()
        res = await asyncio.wait_for(asyncio.gather(*tasks), 30)
        await asyncio.wait_for(asyncio.gather(c.wait_done(), p.wait_done()), 10)
        self.assertEqual(res[2][1], hashlib.sha256(dp).hexdigest())
        self.assertEqual(res[3][1], hashlib.sha256(dc).hexdigest())
        await c.aclose()
        await p.aclose()

    async def test_half_close_each_way(self):
        relay = FakeRelay()
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        await c.send(b"request")
        c.send_eof()  # c's half-close: p sees EOF, yet p can still answer
        self.assertEqual(await p.recv(), b"request")
        self.assertEqual(await p.recv(), b"")
        await p.send(b"answer" * 1000)
        p.send_eof()
        self.assertEqual(await drain(c), (6000, hashlib.sha256(b"answer" * 1000).hexdigest()))
        await asyncio.wait_for(asyncio.gather(c.wait_done(), p.wait_done()), 5)
        await c.aclose()
        await p.aclose()

    async def test_park_deadline_is_final(self):
        relay = FakeRelay(park_s=0.5)
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        await c.send(os.urandom(10_000))
        await asyncio.sleep(0.05)

        async def bad(resume):
            raise OSError("network down")

        p._dial = bad
        p.conn.abort()
        with self.assertRaises(R.SessionLost):
            await asyncio.wait_for(c.wait_done(), 5)
        with self.assertRaises(R.SessionLost):
            await asyncio.wait_for(p.wait_done(), 5)
        await c.aclose()
        await p.aclose()

    async def test_unknown_sid_is_final(self):
        relay = FakeRelay()
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        p.sid = "cd" * 16  # wrong sid: 404 on resume
        p.conn.abort()
        with self.assertRaises(R.SessionLost):
            await asyncio.wait_for(p.wait_done(), 5)
        self.assertEqual(p.stats["refusals"], 1)
        await c.aclose()
        await p.aclose()

    async def test_watchdog_counts_silence_only_while_active(self):
        # an idle leg whose last frame is old must not be aborted the moment it becomes active
        relay = FakeRelay()
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        old = R.WD_ABORT
        c.last_rx_t -= 60  # as after a long idle hold with no frames
        p.last_rx_t -= 60
        await c.send(b"request")
        c.send_eof()
        self.assertEqual(await p.recv(), b"request")
        await asyncio.sleep(0.6)
        self.assertEqual((c.stats["watchdog_aborts"], p.stats["watchdog_aborts"]), (0, 0))
        self.assertEqual(old, R.WD_ABORT)
        await c.aclose()
        await p.aclose()

    async def test_watchdog_aborts_a_silent_active_leg(self):
        relay = FakeRelay()
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        R.WD_PING, R.WD_ABORT = 0.3, 0.6
        try:
            relay.from_endpoint = lambda conn, m: None  # the path stalls: nothing arrives anywhere
            await c.send(b"x" * 1000)
            await asyncio.sleep(1.5)
            self.assertGreaterEqual(c.stats["watchdog_pings"], 1)
            self.assertGreaterEqual(c.stats["watchdog_aborts"], 1)
        finally:
            R.WD_PING, R.WD_ABORT = 4.0, 6.0
            await c.aclose()
            await p.aclose()

    async def test_rewind_outside_ring_is_an_error(self):
        leg = R.ResumableLeg(None)
        leg.ring = R.Ring(100)
        leg.ring.append(b"x" * 50)
        leg.ring.trim(10)
        with self.assertRaises(R.SessionLost):
            leg._rewind(5)
        with self.assertRaises(R.SessionLost):
            leg._rewind(60)
        leg._rewind(30)
        self.assertEqual((leg.sent, leg.acked, leg.ring.base), (30, 30, 30))

    async def test_fin_mismatch_is_an_error(self):
        leg = R.ResumableLeg(None)
        leg.ring = R.Ring(100)
        leg._on_data(b"abc")
        with self.assertRaises(R.SessionLost):
            leg._on_text(None, "x.fin:5")

    # ------------------------------------------------------------------ build 2

    async def test_cut_during_resume_handshake_repeated(self):
        # C1 at the endpoints: the resumed leg dies before the survivor's x.rx reaches it, several times in a row
        relay = FakeRelay(W=64 << 10, park_s=10)
        relay.cut_resumed = 4
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        data = os.urandom(500_000)
        sender = asyncio.create_task(pump_send(c, data, 5000))
        reader = asyncio.create_task(drain(p))
        while p.rx < 100_000:
            await asyncio.sleep(0.001)
        p.conn.abort()
        n, h = await asyncio.wait_for(reader, 30)
        await sender
        p.send_eof()
        await drain(c)
        await asyncio.wait_for(asyncio.gather(c.wait_done(), p.wait_done()), 10)
        self.assertEqual((n, h), (len(data), hashlib.sha256(data).hexdigest()))
        self.assertGreaterEqual(p.stats["resumes"], 5)
        self.assertEqual(relay.cut_resumed, 0)
        await c.aclose()
        await p.aclose()

    async def test_ack_beyond_sent_after_rewind(self):
        # found by the staging chaos run: x.rx carries delivered, so an ack in flight may cover bytes past the
        # rewound sent; trimming the ring above sent killed the sender task (a silent stall)
        leg = R.ResumableLeg(None)
        leg.ring = R.Ring(1000)
        leg.ring.append(b"x" * 500)
        leg.sent, leg.acked = 500, 100
        leg.waiting_rx = True
        leg._on_text(None, "x.rx:300")  # the survivor delivered 300 (it has accepted more)
        leg._on_text(None, "x.ack:450")  # then its deliverer caught up
        self.assertEqual((leg.sent, leg.acked, leg.ring.base), (300, 450, 300))
        self.assertEqual(len(leg.ring.read(leg.sent, 1000)), 200)  # the re-send the peer drops as duplicates

    async def test_slow_survivor_with_repeated_sender_cuts(self):
        # the same race end to end: a receiver whose target delivers slowly, the sender's leg cut again and again
        relay = FakeRelay(W=64 << 10, park_s=10)
        c, p = pair(relay)
        p.auto_deliver = False
        await asyncio.gather(c.start(), p.start())
        data = os.urandom(600_000)
        sender = asyncio.create_task(pump_send(c, data, 9000))
        h = hashlib.sha256()
        got = 0

        async def consume():
            nonlocal got
            while True:
                d = await p.recv()
                if not d:
                    return
                await asyncio.sleep(0.003)
                h.update(d)
                got += len(d)
                p.mark_delivered(len(d))

        cons = asyncio.create_task(consume())
        for _ in range(8):
            await asyncio.sleep(0.05)
            if c.conn is not None:
                c.conn.abort()
        await asyncio.wait_for(asyncio.gather(sender, cons), 30)
        p.send_eof()
        await drain(c)
        await asyncio.wait_for(asyncio.gather(c.wait_done(), p.wait_done()), 10)
        self.assertEqual((got, h.hexdigest()), (len(data), hashlib.sha256(data).hexdigest()))
        self.assertGreater(c.stats["resumes"], 0)
        await c.aclose()
        await p.aclose()

    async def test_data_before_xrx_is_an_error(self):
        # m2: after a resume dial, peer binary before its x.rx must fail loudly, never be spliced in
        leg = R.ResumableLeg(None)
        leg.ring = R.Ring(100)
        leg.await_rx = True
        with self.assertRaises(R.SessionLost):
            leg._on_data(b"stale")
        leg._on_text(None, "x.rx:0")
        leg._on_data(b"fresh")
        self.assertEqual(leg.rx, 5)

    async def test_resent_bytes_are_dropped(self):
        # m7: offsets after a resume carry delivered bytes; re-sent bytes below rx are dropped, not duplicated
        leg = R.ResumableLeg(None)
        leg.ring = R.Ring(100)
        leg.rx, leg.delivered, leg.roff = 100, 60, 60
        leg._on_data(b"x" * 30)  # 60-90: known
        leg._on_data(b"y" * 30)  # 90-120: 20 new
        self.assertEqual((leg.rx, leg.stats["dup_bytes"], leg.inq.qsize()), (120, 40, 1))
        self.assertEqual(leg.inq.get_nowait(), b"y" * 20)
        leg.roff = 130
        with self.assertRaises(R.SessionLost):
            leg._on_data(b"z")  # a gap is never accepted

    async def test_queue_never_exceeds_window_across_resumes(self):
        # m7: a receiver whose target delivers nothing holds at most W in-process, however often its leg is cut
        relay = FakeRelay(W=64 << 10)
        c, p = pair(relay)
        p.auto_deliver = False
        await asyncio.gather(c.start(), p.start())
        t = asyncio.create_task(c.send(os.urandom(400 << 10)))
        for _ in range(4):
            await asyncio.sleep(0.15)
            if p.conn is not None:
                p.conn.abort()
        await asyncio.sleep(0.3)
        queued = sum(len(x) for x in list(p.inq._queue) if x)
        self.assertLessEqual(queued, 64 << 10)
        self.assertEqual(queued, p.rx - p.delivered)
        self.assertGreater(p.stats["resumes"], 0)
        t.cancel()
        await c.aclose()
        await p.aclose()

    async def test_slow_link_does_not_livelock(self):
        # M2: a slow but healthy link (watchdog scaled 10x down: 0.4 s ping / 0.6 s abort; 200 KB/s link). Old
        # behaviour, 256 KiB frames that take 1.3 s with no visible progress, aborted forever; build 2 sees partial
        # progress and sizes frames from the acked throughput.
        old = (R.WD_PING, R.WD_ABORT)
        R.WD_PING, R.WD_ABORT = 0.4, 0.6
        try:
            relay = FakeRelay(W=1 << 20, park_s=10, delay=0, rate=200_000)
            c = R.ResumableLeg(relay.dialer("c"), park_s=10)
            p = R.ResumableLeg(relay.dialer("p"), park_s=10)
            await asyncio.gather(c.start(), p.start())
            dc, dp = os.urandom(300_000), os.urandom(300_000)
            res = await asyncio.wait_for(
                asyncio.gather(pump_send(c, dc, 64 << 10), pump_send(p, dp, 64 << 10), drain(c), drain(p)), 30
            )
            await asyncio.wait_for(asyncio.gather(c.wait_done(), p.wait_done()), 10)
            self.assertEqual(res[2][1], hashlib.sha256(dp).hexdigest())
            self.assertEqual(res[3][1], hashlib.sha256(dc).hexdigest())
            self.assertEqual((c.stats["watchdog_aborts"], p.stats["watchdog_aborts"]), (0, 0))
            await c.aclose()
            await p.aclose()
            # control: fixed 256 KiB frames and no partial progress -> the watchdog aborts (the build-1 livelock)
            relay2 = FakeRelay(W=1 << 20, park_s=10, delay=0, rate=200_000, progress=False)
            c2 = R.ResumableLeg(relay2.dialer("c"), park_s=10, frame=256 << 10)
            p2 = R.ResumableLeg(relay2.dialer("p"), park_s=10, frame=256 << 10)
            c2.frame_min = 256 << 10
            await asyncio.gather(c2.start(), p2.start())
            t = asyncio.create_task(c2.send(os.urandom(512 << 10)))
            await asyncio.sleep(3)
            self.assertGreater(c2.stats["watchdog_aborts"] + p2.stats["watchdog_aborts"], 0)
            t.cancel()
            await c2.aclose()
            await p2.aclose()
        finally:
            R.WD_PING, R.WD_ABORT = old

    async def test_close_codes(self):
        for code, reason, want in (
            (4004, "peer gave up", "gave up"),
            (4006, "displaced", "another endpoint"),
            (1001, "lease revoked", "lease"),
        ):
            relay = FakeRelay()
            c, p = pair(relay)
            await asyncio.gather(c.start(), p.start())
            c.conn.inbox.put_nowait(R.Closed(code, reason))
            with self.assertRaisesRegex(R.SessionLost, want):
                await asyncio.wait_for(c.wait_done(), 5)
            await c.aclose()
            await p.aclose()
        # 4005 (idle reap): a final, normal end; recv() sees the end of the stream
        relay = FakeRelay()
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        c.conn.inbox.put_nowait(R.Closed(4005, "idle"))
        await asyncio.wait_for(c.wait_done(), 5)
        self.assertTrue(c.idle_end)
        self.assertEqual(await c.recv(), b"")
        # a 1001 that is not the relay's lease close (the runtime going away) is resumed
        relay = FakeRelay()
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        old = c.conn
        old.dead = True
        relay._park(old)
        old.inbox.put_nowait(R.Closed(1001, "going away"))
        for _ in range(200):
            if c.stats["resumes"]:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(c.stats["resumes"], 1)
        await c.aclose()
        await p.aclose()

    async def test_giving_up_tells_the_peer_at_once(self):
        # m4: aclose() of an unfinished session closes 4004; the peer fails at once instead of after the park
        relay = FakeRelay(park_s=30)
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        await c.send(b"x" * 1000)
        t0 = time.monotonic()
        await c.aclose()
        with self.assertRaisesRegex(R.SessionLost, "gave up"):
            await asyncio.wait_for(p.wait_done(), 5)
        self.assertLess(time.monotonic() - t0, 2)
        await p.aclose()

    async def test_fail_from_outside_does_not_redial(self):
        # m6: _fail() (e.g. from rdv_proxy's stdout thread) ends the session; it must not redial into it
        relay = FakeRelay()
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        before = relay.counts["resumes"]
        c._fail(BrokenPipeError("ssh went away"))
        await asyncio.sleep(0.3)
        self.assertEqual(relay.counts["resumes"], before)
        self.assertEqual(c.stats["resumes"], 0)
        with self.assertRaises(R.SessionLost):
            await asyncio.wait_for(p.wait_done(), 5)  # and the peer learned (4004)
        await c.aclose()
        await p.aclose()

    async def test_park_deadline_comes_from_the_relay(self):
        relay = FakeRelay(park_s=0.3)
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())
        self.assertEqual(p.park_s, 0.3)  # from "park:300", not a constant

        async def bad(resume):
            raise OSError("network down")

        old = R.PARK_SLACK
        R.PARK_SLACK = 0.2
        try:
            p._dial = bad
            t0 = time.monotonic()
            p.conn.abort()
            with self.assertRaises(R.SessionLost):
                await asyncio.wait_for(p.wait_done(), 5)
            self.assertLess(time.monotonic() - t0, 1.5)
        finally:
            R.PARK_SLACK = old
        await c.aclose()
        await p.aclose()

    async def test_resume_400_is_final(self):
        relay = FakeRelay()
        c, p = pair(relay)
        await asyncio.gather(c.start(), p.start())

        async def bad(resume):
            raise R.Refused(400)

        p._dial = bad
        p.conn.abort()
        with self.assertRaisesRegex(R.SessionLost, "400"):
            await asyncio.wait_for(p.wait_done(), 2)
        self.assertEqual(p.stats["refusals"], 1)
        await c.aclose()
        await p.aclose()

    async def test_window_smaller_than_frame_does_not_deadlock(self):
        relay = FakeRelay(W=8 << 10)
        c = R.ResumableLeg(relay.dialer("c"), frame=64 << 10)
        p = R.ResumableLeg(relay.dialer("p"), frame=64 << 10)
        await asyncio.gather(c.start(), p.start())
        data = os.urandom(100_000)
        res = await asyncio.wait_for(asyncio.gather(pump_send(c, data, 50_000), drain(p)), 10)
        self.assertEqual(res[1][1], hashlib.sha256(data).hexdigest())
        await c.aclose()
        await p.aclose()

    async def test_chaos_env_is_not_read_by_the_library(self):
        os.environ["RDV_CHAOS_EVERY"] = "0.01"
        try:
            leg = R.ResumableLeg(None)
            self.assertIsNone(leg.chaos_every)
        finally:
            del os.environ["RDV_CHAOS_EVERY"]

    async def test_frame_size_and_ack_cadence_rules(self):
        leg = R.ResumableLeg(None)
        self.assertEqual(leg._frame_cap(), 64 << 10)
        leg.rate = 37_500  # 300 kbit/s
        self.assertEqual(leg._frame_cap(), 18_750)
        leg.rate = 100e6
        self.assertEqual(leg._frame_cap(), 1 << 20)
        self.assertEqual(
            [R.ack_every(w) for w in (8 << 20, 3 << 20, 1 << 20, 64 << 10)], [1 << 20, 384 << 10, 256 << 10, 16 << 10]
        )


def frame_log(leg_conn_cls=FakeConn):
    """Record (time, size) of every data frame an endpoint sends (all FakeConns), for the coalescing tests."""
    log = []
    orig = leg_conn_cls.send

    async def send(self, data, _orig=orig):
        log.append((time.monotonic(), len(data), self.role))
        await _orig(self, data)

    leg_conn_cls.send = send
    return log, lambda: setattr(leg_conn_cls, "send", orig)


class CoalesceTests(unittest.IsolatedAsyncioTestCase):
    """Build 3 (SPEC-0.10.1-b3 section 4): small writes merge into frames of up to 64 KiB within 3 ms; RDV_COALESCE=0
    sends one frame per write; flush at once on fin, when the window would block, and on a resume; offsets stay
    exact."""

    async def asyncSetUp(self):
        random.seed(99)
        asyncio.get_running_loop().set_debug(False)  # unittest's debug loop is slow enough to blur 3 ms timings
        self.log, self.unpatch = frame_log()
        self.wait0 = R.COALESCE_WAIT

    async def asyncTearDown(self):
        self.unpatch()
        R.COALESCE_WAIT = self.wait0
        while RELAYS:
            RELAYS.pop().stop()
        await asyncio.sleep(0)

    async def legs(self, W=1 << 20, coalesce=True, frame=1 << 20, **relay_kw):
        relay = FakeRelay(W=W, delay=0, **relay_kw)
        c = R.ResumableLeg(relay.dialer("c"), frame=frame, coalesce=coalesce)
        p = R.ResumableLeg(relay.dialer("p"), frame=frame, coalesce=coalesce)
        await asyncio.gather(c.start(), p.start())
        return relay, c, p

    async def ssh_like(self, leg, n, piece=6 << 10, gap=0.0):
        """Writes of `piece` bytes, as ssh hands rdv_proxy its stdin (each write one loop turn apart)."""
        data = os.urandom(n)
        for i in range(0, n, piece):
            await leg.send(data[i : i + piece])
            await asyncio.sleep(gap)
        return data

    def p_frames(self):
        return [s for _, s, r in self.log if r == "p"]

    async def test_merges_small_writes_up_to_64k(self):
        relay, c, p = await self.legs()
        reader = asyncio.create_task(drain(c))
        data = await self.ssh_like(p, 768 << 10)
        p.send_eof()
        c.send_eof()
        n, h = await asyncio.wait_for(reader, 10)
        await asyncio.wait_for(asyncio.gather(c.wait_done(), p.wait_done()), 10)
        fr = self.p_frames()
        self.assertEqual((n, h), (len(data), hashlib.sha256(data).hexdigest()))
        self.assertLessEqual(max(fr), 64 << 10, "a coalesced frame stays within 64 KiB (and the frame cap)")
        self.assertLessEqual(len(fr), 2 * (768 // 64), f"{len(fr)} frames for 128 writes")
        self.assertGreater(p.stats["coalesce_waits"], 0)
        await c.aclose()
        await p.aclose()

    async def test_waits_at_most_3ms(self):
        relay, c, p = await self.legs()
        t0 = time.monotonic()
        await p.send(b"k")  # a keystroke: nothing follows it
        got = await asyncio.wait_for(c.recv(), 2)
        dt = time.monotonic() - t0
        self.assertEqual(got, b"k")
        self.assertLess(dt, 0.030, f"a lone write waited {dt * 1000:.1f} ms")
        # writes 20 ms apart never merge: each goes out after at most the 3 ms wait
        self.log.clear()
        await self.ssh_like(p, 5 * 100, piece=100, gap=0.02)
        await asyncio.sleep(0.05)
        self.assertEqual(self.p_frames(), [100] * 5)
        await c.aclose()
        await p.aclose()

    async def test_rdv_coalesce_0_sends_per_write(self):
        old = os.environ.get("RDV_COALESCE")
        os.environ["RDV_COALESCE"] = "0"
        try:
            relay, c, p = await self.legs(coalesce=None)  # the default comes from the environment
        finally:
            # build 4: restore (build 3 deleted it, so a whole-suite run under RDV_COALESCE=0 fell back to "on" here)
            if old is None:
                del os.environ["RDV_COALESCE"]
            else:
                os.environ["RDV_COALESCE"] = old
        self.assertFalse(p.coalesce)
        reader = asyncio.create_task(drain(c))
        data = await self.ssh_like(p, 384 << 10)
        p.send_eof()
        c.send_eof()
        n, h = await asyncio.wait_for(reader, 10)
        self.assertEqual((n, h), (len(data), hashlib.sha256(data).hexdigest()))
        self.assertEqual(self.p_frames(), [6 << 10] * 64, "one frame per write (build 2)")
        self.assertEqual(p.stats["coalesce_waits"], 0)
        await c.aclose()
        await p.aclose()

    async def test_flush_on_fin_and_when_the_window_blocks(self):
        R.COALESCE_WAIT = 1.0  # a wait this long would show: every case below must flush at once
        relay, c, p = await self.legs()
        t0 = time.monotonic()
        await p.send(b"x" * 1000)
        p.send_eof()  # fin: flush now
        self.assertEqual(await asyncio.wait_for(c.recv(), 2), b"x" * 1000)
        self.assertEqual(await asyncio.wait_for(c.recv(), 2), b"")
        self.assertLess(time.monotonic() - t0, 0.3)
        await c.aclose()
        await p.aclose()
        # window 16 KiB < 64 KiB target: the writer would block, so frames go at once
        relay, c, p = await self.legs(W=16 << 10)
        t0 = time.monotonic()
        reader = asyncio.create_task(drain(c))
        data = await self.ssh_like(p, 40 << 10, piece=4 << 10)
        p.send_eof()
        n, h = await asyncio.wait_for(reader, 5)
        self.assertEqual((n, h), (len(data), hashlib.sha256(data).hexdigest()))
        self.assertLess(time.monotonic() - t0, 0.5, "window-blocked writes did not wait out the coalescing")
        await c.aclose()
        await p.aclose()

    async def test_flush_on_resume_and_offsets_exact(self):
        R.COALESCE_WAIT = 0.05  # long waits: many writes merge, so a cut lands inside coalesced frames
        relay, c, p = await self.legs(W=256 << 10)
        reader = asyncio.create_task(drain(c))
        data = os.urandom(1 << 20)
        cut_done = False
        for i in range(0, len(data), 3000):
            await p.send(data[i : i + 3000])
            if not cut_done and i > 300_000:
                p.conn.abort()  # cut: the survivor is held, p resumes and replays from c's delivered offset
                cut_done = True
            await asyncio.sleep(0)
        p.send_eof()
        c.send_eof()
        n, h = await asyncio.wait_for(reader, 20)
        await asyncio.wait_for(asyncio.gather(c.wait_done(), p.wait_done()), 10)
        self.assertEqual((n, h), (len(data), hashlib.sha256(data).hexdigest()))
        self.assertEqual(p.stats["resumes"], 1)
        self.assertEqual((p.sent, p.acked, c.rx, c.delivered), (len(data),) * 4)
        await c.aclose()
        await p.aclose()
        # a rewind marks its backlog: it is sent without coalescing waits
        leg = R.ResumableLeg(None, coalesce=True)
        leg.ring = R.Ring(1 << 20)
        leg.ring.append(b"y" * 5000)
        leg.sent = 5000
        leg._rewind(1000)
        self.assertTrue(leg._flush_now(), "the replay backlog is flushed at once")
        leg.sent = 5000
        leg._last_data_out = time.monotonic()  # build 4: a busy link (an idle one sends its first write at once)
        self.assertFalse(leg._flush_now())

    async def test_target_gone_peer_end_is_clean(self):
        """ws-dial build 3 closes 1000 when its target is gone, after its own fin was acked, with our stream open."""
        for via in ("close", "resume_410"):
            relay, c, p = await self.legs()
            await c.send(b"exit-status")
            c.send_eof()  # "ws-dial": the target's stream ended
            self.assertEqual(await asyncio.wait_for(p.recv(), 2), b"exit-status")
            self.assertEqual(await asyncio.wait_for(p.recv(), 2), b"")  # the peer's fin
            await p.send(b"more ssh bytes")  # our stream is still open (ssh was killed before its stdin EOF)
            while c.acked < 11:
                await asyncio.sleep(0.005)
            if via == "resume_410":
                p.conn.abort()  # the PC was only cut; the peer ends meanwhile, the resume is answered 410
                await asyncio.sleep(0.01)
            c.closing = c.conn
            await c.conn.close(1000)
            await asyncio.wait_for(p.wait_done(), 5)
            self.assertTrue(p.target_gone, via)
            self.assertIsNone(p.error)
            self.assertEqual(p.stats["target_gone_end"], 1)
            await p.send(b"moot")  # never raises after a target-gone end
            await c.aclose()
            await p.aclose()
        # target_gone_ok=False: build 2's error
        relay = FakeRelay(W=1 << 20, delay=0)
        c = R.ResumableLeg(relay.dialer("c"))
        p = R.ResumableLeg(relay.dialer("p"), target_gone_ok=False)
        await asyncio.gather(c.start(), p.start())
        await c.send(b"x")
        c.send_eof()
        await p.recv()
        await p.recv()
        while c.acked < 1:
            await asyncio.sleep(0.005)
        c.closing = c.conn
        await c.conn.close(1000)
        with self.assertRaisesRegex(R.SessionLost, "before both streams finished"):
            await asyncio.wait_for(p.wait_done(), 5)
        await c.aclose()
        await p.aclose()


from test_rdvlib_b4 import *  # noqa: E402,F401,F403  (build 4 tests, added beside)

if __name__ == "__main__":
    unittest.main()
