# SPDX-License-Identifier: 0BSD
"""Exercise the guide against the copy source and the rendezvous PC endpoint."""

import asyncio
import re
import socket
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from dot_bridge import copy_files, copy_peer
from dot_bridge.rendezvous import rdvlib


GUIDE = Path(__file__).resolve().parents[1] / "design" / "RELAY-PROTOCOL.md"


class RelayProtocolTest(unittest.TestCase):
    def test_copy_connector_limits_in_the_guide(self):
        guide = GUIDE.read_text(encoding="utf-8")
        # The program runs on Linux only, so read its number without an import.
        source = Path(copy_files.__file__).with_name("relay_copy.py").read_text(encoding="utf-8")
        (places,) = re.findall(r"^PLACES = (\d+)", source, re.M)
        self.assertIn(f"defaults to {places} places", guide)
        self.assertIn("connector exits 0, 69 and 75", guide)

    def test_receiver_transcript(self):
        block = re.search(r"^```relay-hex\n(.*?)\n```$", GUIDE.read_text(encoding="utf-8"), re.M | re.S)
        self.assertIsNotNone(block, "Missing receiver transcript")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sample").write_bytes(b"abc")
            source, receiver = socket.socketpair()
            with source, receiver, ThreadPoolExecutor(1) as pool:
                source.settimeout(5)
                receiver.settimeout(5)
                server = pool.submit(self.serve, source, root)
                with receiver.makefile("rb") as incoming:
                    for line in block[1].splitlines():
                        direction, values = line.split(" ", 1)
                        data = bytes.fromhex(values)
                        if direction == ">":
                            receiver.sendall(data)
                        else:
                            self.assertEqual(direction, "<")
                            self.assertEqual(incoming.read(len(data)), data)
                    receiver.shutdown(socket.SHUT_WR)
                    server.result(timeout=5)
                    self.assertEqual(incoming.read(1), b"")

    @staticmethod
    def serve(sock, root):
        channel = copy_peer.Channel(sock.recv, sock.sendall)
        copy_peer.ask_secret(channel, b"0" * 64)
        copy_files.serve(channel, root, copy_files.inventory(root), squeeze=True)
        sock.shutdown(socket.SHUT_WR)


class WorkerLeg:
    """One WebSocket message per queue item. Socket loss interrupts recv."""

    def __init__(self):
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()

    async def recv(self):
        message = await self.incoming.get()
        if isinstance(message, Exception):
            raise message
        return message

    async def send(self, data):
        self.outgoing.put_nowait(bytes(data))

    def ctl(self, message):
        self.outgoing.put_nowait(message)

    def abort(self):
        self.incoming.put_nowait(rdvlib.Closed(1006))

    async def close(self, code, reason):
        self.outgoing.put_nowait(code)
        self.incoming.put_nowait(rdvlib.Closed(code, reason))


class RendezvousProtocolTest(unittest.IsolatedAsyncioTestCase):
    async def test_old_worker_pairs_without_a_session_id(self):
        guide = GUIDE.read_text(encoding="utf-8")
        trace = re.search(r"^```legacy-pc\n(.*?)\n```$", guide, re.M | re.S)
        self.assertIsNotNone(trace, "Missing legacy pairing transcript")
        leg = WorkerLeg()
        leg.incoming.put_nowait(trace[1])

        async def dial(resume):
            self.assertIsNone(resume)
            return leg

        async with asyncio.timeout(5):
            with self.assertRaisesRegex(RuntimeError, "no sid/win"):
                await rdvlib.ResumableLeg(dial).start()
            self.assertEqual(await leg.outgoing.get(), 4004)

    async def test_held_pc_answers_before_replaying(self):
        guide = GUIDE.read_text(encoding="utf-8")
        trace = re.search(r"^```resume-wait\n(.*?)\n```$", guide, re.M | re.S)
        self.assertIsNotNone(trace, "Missing held PC transcript")
        messages = trace[1].splitlines()
        self.assertEqual(messages[0], "hold")
        first, back = WorkerLeg(), WorkerLeg()
        sid = "0" * 48

        async def dial(resume):
            if resume is None:
                return first
            self.assertEqual(resume, (sid, 0))
            return back

        for message in [f"sid:{sid}", "win:3145728", "park:45000", "paired"]:
            first.incoming.put_nowait(message)
        session = rdvlib.ResumableLeg(dial, coalesce=False)
        self.addAsyncCleanup(session.aclose)
        async with asyncio.timeout(5):
            await session.start()
            await session.send(b"abc")
            self.assertEqual(await first.outgoing.get(), b"abc")
            first.abort()
            for message in [f"sid:{sid}", "win:3145728", "park:45000", *messages]:
                back.incoming.put_nowait(message)
            self.assertEqual(await back.outgoing.get(), "x.rx:0")
            self.assertEqual(await back.outgoing.get(), b"bc")

    async def test_park_and_replay(self):
        guide = GUIDE.read_text(encoding="utf-8")
        handshake = re.search(r"^```pc-pair\n(.*?)\n```$", guide, re.S | re.M)
        self.assertIsNotNone(handshake, "Missing PC pairing transcript")
        headers = handshake[1].splitlines()
        first, replacement = WorkerLeg(), WorkerLeg()
        attempts = []

        async def dial(resume):
            attempts.append(resume)
            return replacement if resume else first

        for message in headers:
            first.incoming.put_nowait(message)
        session = rdvlib.ResumableLeg(dial, coalesce=False)
        self.addAsyncCleanup(session.aclose)
        async with asyncio.timeout(5):
            await session.start()
            await session.send(b"abc")
            self.assertEqual(await first.outgoing.get(), b"abc")
            first.incoming.put_nowait("x.ack:1")
            first.incoming.put_nowait(OSError("test disconnect"))
            for message in [*headers[:3], "resumed", "x.rx:1"]:
                replacement.incoming.put_nowait(message)
            self.assertEqual(await replacement.outgoing.get(), b"bc")
            self.assertEqual(attempts, [None, (headers[0][4:], 0)])
            session.send_eof()
            self.assertEqual(await replacement.outgoing.get(), "x.fin:3")
            replacement.incoming.put_nowait("x.ack:3")
            replacement.incoming.put_nowait("x.fin:0")
            self.assertEqual(await replacement.outgoing.get(), 1000)
            await session.wait_done()


if __name__ == "__main__":
    unittest.main()
