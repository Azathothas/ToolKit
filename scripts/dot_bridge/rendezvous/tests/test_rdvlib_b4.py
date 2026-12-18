"""Build 4 unit tests for rdvlib and rdv_proxy (research/review-b3.md C1, m1, m2, m4, m5, m8, n2), added beside
test_rdvlib.py (which imports these, so `python -m unittest test_rdvlib` runs both).

    python -m unittest test_rdvlib_b4 -v        (from scripts/)
"""

from __future__ import annotations

import asyncio
import io
import os
import random
import sys
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_rdvlib import RELAYS, FakeConn, FakeRelay, drain  # noqa: E402
from test_rdvlib import setUpModule as setUpModule

from dot_bridge.rendezvous import rdvlib as R  # noqa: E402

__all__ = ["PiggybackTests", "KnobTests", "ProxyEndTests"]


def wire_log():
    """Record, per role, the order of everything an endpoint hands its connection: ('ack', n), ('fin', n) or
    ('data', len)."""
    log = []
    o_send, o_ctl = FakeConn.send, FakeConn.ctl

    async def send(self, data, _o=o_send):
        log.append((self.role, "data", len(data)))
        await _o(self, data)

    def ctl(self, text, _o=o_ctl):
        if text.startswith("x.ack:"):
            log.append((self.role, "ack", int(text[6:])))
        elif text.startswith("x.fin:"):
            log.append((self.role, "fin", int(text[6:])))
        _o(self, text)

    FakeConn.send, FakeConn.ctl = send, ctl

    def undo():
        FakeConn.send, FakeConn.ctl = o_send, o_ctl

    return log, undo


class PiggybackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        random.seed(7)
        asyncio.get_running_loop().set_debug(False)
        self.log, self.undo = wire_log()
        self.wait0 = R.COALESCE_WAIT

    async def asyncTearDown(self):
        self.undo()
        R.COALESCE_WAIT = self.wait0
        while RELAYS:
            RELAYS.pop().stop()
        await asyncio.sleep(0)

    async def legs(self, W=1 << 20, **kw):
        relay = FakeRelay(W=W, delay=0)
        kw.setdefault("coalesce", True)  # these tests are about the coalescing sender (whatever RDV_COALESCE says)
        c = R.ResumableLeg(relay.dialer("c"), frame=1 << 20, coalesce=kw["coalesce"])
        p = R.ResumableLeg(relay.dialer("p"), frame=1 << 20, **kw)
        await asyncio.gather(c.start(), p.start())
        return relay, c, p

    def p_wire(self):
        return [(k, v) for r, k, v in self.log if r == "p"]

    async def test_ack_goes_first_on_an_idle_link(self):
        """C1: sshd's tail is delivered (ack pending, 200 ms timer); ssh's answer leaves with the ack just before it."""
        relay, c, p = await self.legs()
        await c.send(b"exit-status+eof+close")
        self.assertEqual(await asyncio.wait_for(p.recv(), 2), b"exit-status+eof+close")
        self.assertEqual(p.last_ack, 0, "no ack yet: the 200 ms timer is pending")
        await asyncio.sleep(0.01)  # the upload link is idle
        await p.send(b"close+disconnect")
        await asyncio.sleep(0.02)
        self.assertEqual(self.p_wire()[:2], [("ack", 21), ("data", 16)])
        self.assertEqual(p.stats["piggyback_acks"], 1)
        self.assertEqual(await asyncio.wait_for(c.recv(), 2), b"close+disconnect")
        while c.acked < 21:  # the ack reached the peer before (or with) the data
            await asyncio.sleep(0.002)
        await c.aclose()
        await p.aclose()

    async def test_fallback_switch_and_send_eof_ack(self):
        os.environ["RDV_ACK_PIGGYBACK"] = "0"
        try:
            relay, c, p = await self.legs()
        finally:
            del os.environ["RDV_ACK_PIGGYBACK"]
        self.assertFalse(p.piggyback)
        await c.send(b"tail")
        await p.recv()
        await asyncio.sleep(0.01)
        await p.send(b"x")
        await asyncio.sleep(0.02)
        self.assertEqual(self.p_wire()[0], ("data", 1), "RDV_ACK_PIGGYBACK=0: build 3's acks (timer)")
        await c.aclose()
        await p.aclose()
        # default: send_eof acks first (ssh closed stdin: it is about to go)
        self.log.clear()
        relay, c, p = await self.legs()
        await c.send(b"tail")
        await p.recv()
        p.send_eof()
        await asyncio.sleep(0.02)
        self.assertEqual(self.p_wire()[:2], [("ack", 4), ("fin", 0)])
        await c.aclose()
        await p.aclose()

    async def test_no_extra_acks_inside_a_burst_or_for_a_download(self):
        """Cost: a bulk upload burst carries no piggybacked acks after its first frame; during a download (large
        unacked amount, last ack recent) ssh's small writes carry none either."""
        R.COALESCE_WAIT = 0.003
        relay, c, p = await self.legs(W=8 << 20)
        # upload burst while the peer trickles small replies (sshd's window adjusts)
        data = os.urandom(2 << 20)
        reader = asyncio.create_task(drain(c))
        for i in range(0, len(data), 6 << 10):
            await p.send(data[i : i + (6 << 10)])
            if i % (96 << 10) == 0:
                await c.send(b"w" * 20)
                await asyncio.sleep(0)
        p.send_eof()
        await asyncio.sleep(0.05)
        self.assertLessEqual(p.stats["piggyback_acks"], 2, p.stats)
        c.send_eof()
        await asyncio.wait_for(reader, 10)
        await c.aclose()
        await p.aclose()
        # download: 600 KiB delivered right after an ack, then a small write: no piggyback (timer/threshold acks)
        relay, c, p = await self.legs(W=8 << 20)
        await c.send(b"a")
        await p.recv()
        p._ack_now()
        await c.send(os.urandom(600 << 10))
        got = 0
        while got < 600 << 10:
            got += len(await asyncio.wait_for(p.recv(), 2))
        await asyncio.sleep(0.01)
        await p.send(b"window-adjust")
        await asyncio.sleep(0.01)
        self.assertEqual(p.stats["piggyback_acks"], 0)
        await asyncio.sleep(R.PIGGY_GAP)
        await p.send(b"window-adjust")  # the last ack is now PIGGY_GAP old: this one carries it
        await asyncio.sleep(0.01)
        self.assertEqual(p.stats["piggyback_acks"], 1)
        await c.aclose()
        await p.aclose()

    async def test_idle_link_sends_at_once_and_fallback(self):
        """m1: a lone write on an idle link leaves without the coalescing wait; RDV_COALESCE_IDLE=0 waits (build 3)."""
        R.COALESCE_WAIT = 0.4  # a wait this long would show
        relay, c, p = await self.legs()
        t0 = time.monotonic()
        await p.send(b"k")
        self.assertEqual(await asyncio.wait_for(c.recv(), 2), b"k")
        self.assertLess(time.monotonic() - t0, 0.1)
        self.assertGreaterEqual(p.stats["idle_sends"], 1)
        await c.aclose()
        await p.aclose()
        relay, c, p = await self.legs(coalesce_idle=False)
        t0 = time.monotonic()
        await p.send(b"k")
        self.assertEqual(await asyncio.wait_for(c.recv(), 2), b"k")
        self.assertGreater(time.monotonic() - t0, 0.3, "RDV_COALESCE_IDLE=0: the build-3 wait")
        await c.aclose()
        await p.aclose()

    async def test_mark_delivered_to_is_idempotent(self):
        relay, c, p = await self.legs(auto_deliver=False)
        await c.send(b"x" * 100)
        await p.recv()
        p.mark_delivered_to(60)
        p.mark_delivered_to(40)
        p.mark_delivered_to(60)
        self.assertEqual(p.delivered, 60)
        p.mark_delivered_to(100)
        self.assertEqual(p.delivered, 100)
        await c.aclose()
        await p.aclose()


class KnobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        while RELAYS:
            RELAYS.pop().stop()
        await asyncio.sleep(0)

    def test_coalesce_knobs_parse(self):
        k = R.coalesce_knobs
        self.assertEqual(k({}), (64 << 10, 0.003))
        self.assertEqual(k({"RDV_COALESCE_KIB": "256", "RDV_COALESCE_MS": "10"}), (256 << 10, 0.01))
        self.assertEqual(k({"RDV_COALESCE_KIB": "99999", "RDV_COALESCE_MS": "500"}), (1024 << 10, 0.05))
        self.assertEqual(k({"RDV_COALESCE_KIB": "0", "RDV_COALESCE_MS": "x"}), (64 << 10, 0.003))
        self.assertEqual(k({"RDV_COALESCE_KIB": "-5", "RDV_COALESCE_MS": "1.5"}), (64 << 10, 0.0015))
        self.assertEqual(k({"RDV_COALESCE_MS": "0"}), (64 << 10, 0.0))

    def test_env_fallbacks(self):
        for name, attr in (
            ("RDV_TARGET_GONE_OK", "target_gone_ok"),
            ("RDV_ACK_PIGGYBACK", "piggyback"),
            ("RDV_COALESCE_IDLE", "coalesce_idle"),
        ):
            self.assertTrue(getattr(R.ResumableLeg(None), attr), name)
            os.environ[name] = "0"
            try:
                self.assertFalse(getattr(R.ResumableLeg(None), attr), name)
                self.assertTrue(getattr(R.ResumableLeg(None, **{attr: True}), attr), "an explicit argument wins")
            finally:
                del os.environ[name]

    async def test_fine_timer_refcount_and_opt_out(self):
        calls = []
        fake = types.SimpleNamespace(
            windll=types.SimpleNamespace(
                winmm=types.SimpleNamespace(
                    timeBeginPeriod=lambda n: calls.append(("begin", n)),
                    timeEndPeriod=lambda n: calls.append(("end", n)),
                )
            )
        )
        real = R.ctypes
        R.ctypes = fake
        try:
            if os.name != "nt":
                self.skipTest("Windows only")
            relay = FakeRelay(W=1 << 20, delay=0)
            a = R.ResumableLeg(relay.dialer("c"), coalesce=True)
            b = R.ResumableLeg(relay.dialer("p"), coalesce=True)
            self.assertEqual(calls, [], "not taken at construction")
            await asyncio.gather(a.start(), b.start())
            self.assertEqual(calls, [("begin", 1)])
            a._release_timer()  # what a leg does when its session ends (_run) or on aclose()
            self.assertEqual(calls, [("begin", 1)], "still held by the other leg")
            b._release_timer()
            b._release_timer()
            self.assertEqual(calls, [("begin", 1), ("end", 1)], "released once, when the last leg ended")
            await a.aclose()
            await b.aclose()
            self.assertEqual(len(calls), 2)
            os.environ["RDV_FINE_TIMER"] = "0"
            try:
                relay = FakeRelay(W=1 << 20, delay=0)
                x = R.ResumableLeg(relay.dialer("c"), coalesce=True)
                y = R.ResumableLeg(relay.dialer("p"), coalesce=True)
                await asyncio.gather(x.start(), y.start())
                await x.aclose()
                await y.aclose()
            finally:
                del os.environ["RDV_FINE_TIMER"]
            self.assertEqual(len(calls), 2, "RDV_FINE_TIMER=0: never asked")
        finally:
            R.ctypes = real

    async def test_both_fallbacks_give_build2_send(self):
        relay = FakeRelay(W=1 << 20, delay=0)
        c = R.ResumableLeg(relay.dialer("c"))
        p = R.ResumableLeg(relay.dialer("p"), coalesce=False, target_gone_ok=False)
        await asyncio.gather(c.start(), p.start())
        used = []
        orig = p._send_b2

        async def spy(d):
            used.append(len(d))
            await orig(d)

        p._send_b2 = spy
        await p.send(b"abc")
        self.assertEqual(used, [3])
        self.assertEqual(await asyncio.wait_for(c.recv(), 2), b"abc")
        await c.aclose()
        await p.aclose()


class _Stdin:
    def __init__(self, fd):
        self.buffer = types.SimpleNamespace(raw=io.FileIO(fd, "rb", closefd=True))


class _Stdout:
    def __init__(self, fd):
        self.buffer = io.BufferedWriter(io.FileIO(fd, "wb", closefd=True))


class ProxyEndTests(unittest.IsolatedAsyncioTestCase):
    """rdv_proxy.bridge() against the fake relay with OS pipes for ssh's stdin/stdout (m8: the early fin, m2)."""

    async def asyncSetUp(self):
        from dot_bridge.rendezvous import rdv_proxy

        self.P = rdv_proxy
        self.relay = FakeRelay(W=1 << 20, delay=0)
        self.saved = (sys.stdin, sys.stdout, R.ws_dialer)
        R.ws_dialer = lambda url, token, _r=self.relay: _r.dialer("p")
        self.in_r, self.in_w = os.pipe()
        self.out_r, self.out_w = os.pipe()
        sys.stdin, sys.stdout = _Stdin(self.in_r), _Stdout(self.out_w)
        self.c = R.ResumableLeg(self.relay.dialer("c"))

    async def asyncTearDown(self):
        inp = sys.stdin.buffer.raw
        out = sys.stdout.buffer
        sys.stdin, sys.stdout, R.ws_dialer = self.saved
        for fd in (self.in_w, self.out_r):
            try:
                os.close(fd)
            except OSError:
                pass
        inp.close()
        out.close()
        await self.c.aclose()
        while RELAYS:
            RELAYS.pop().stop()
        await asyncio.sleep(0)

    async def read_out(self, n, timeout=3):
        loop = asyncio.get_running_loop()
        buf = b""
        end = time.monotonic() + timeout
        while len(buf) < n and time.monotonic() < end:
            buf += await asyncio.wait_for(loop.run_in_executor(None, os.read, self.out_r, n - len(buf)), timeout)
        return buf

    async def test_early_fin_after_sshd_ends(self):
        """sshd's stream ends; the proxy writes it out, then sends what ssh wrote and its fin without stdin EOF."""
        os.environ.pop("RDV_WAIT_STDIN_EOF", None)
        br = asyncio.create_task(self.P.bridge("u", "t"))
        await self.c.start()
        os.write(self.in_w, b"ssh-request")
        self.assertEqual(await asyncio.wait_for(self.c.recv(), 3), b"ssh-request")
        await self.c.send(b"exit-status")
        self.c.send_eof()
        self.assertEqual(await self.read_out(11), b"exit-status")
        self.assertEqual(await asyncio.wait_for(self.c.recv(), 3), b"", "the proxy's fin, without stdin EOF")
        await asyncio.wait_for(br, 5)
        await asyncio.wait_for(self.c.wait_done(), 5)

    async def test_blocked_send_skips_the_early_fin(self):
        """m2: a send still blocked 2 s after sshd's end is never cut in two: no early fin; stdin EOF finishes."""
        os.environ.pop("RDV_WAIT_STDIN_EOF", None)
        self.relay.W = 64 << 10  # a small window, and the peer never reads: the proxy's send blocks
        br = asyncio.create_task(self.P.bridge("u", "t"))
        await self.c.start()
        self.c.auto_deliver = False
        big = os.urandom(256 << 10)
        os.write(self.in_w, big[: 60 << 10])
        await asyncio.sleep(0.2)
        writer = asyncio.get_running_loop().run_in_executor(None, os.write, self.in_w, big[60 << 10 :])
        await asyncio.sleep(0.3)
        await self.c.send(b"bye")
        self.c.send_eof()
        self.assertEqual(await self.read_out(3), b"bye")
        await asyncio.sleep(2.5)  # past the 2 s early-fin deadline: the blocked send was not cancelled
        got = b""
        while len(got) < len(big):  # now the peer reads everything
            m = await asyncio.wait_for(self.c.recv(), 5)
            self.c.mark_delivered(len(m))
            got += m
        self.assertEqual(got, big, "no write was cut in two")
        await writer
        os.close(self.in_w)  # stdin EOF: the fin
        self.in_w = -1
        self.assertEqual(await asyncio.wait_for(self.c.recv(), 5), b"")
        await asyncio.wait_for(br, 5)
