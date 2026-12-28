# SPDX-License-Identifier: 0BSD
"""One WebSocket to the owner portal, on an event loop in a thread of its own.

The keepalive has to work while a send is blocked: the other side can stand still for minutes, and only its pings
and pongs tell it from a dead network. Any byte of the peer counts as a sign of life, so a peer that takes no data
is kept as long as it answers, and a silent network ends the connection after SILENCE_S. A relay that never pings
answers nothing while its machine takes no data, so with data under way it gets STALL_S.
"""

import asyncio
import os
import threading
import time
from concurrent.futures import CancelledError
from contextlib import suppress

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import (
    ConnectionClosed,
    InvalidHandshake,
    InvalidProxyStatus,
    InvalidStatus,
)
from websockets.frames import Opcode

PING_S = 20
SILENCE_S = 60
STALL_S = 900  # As long as podportal waits for a machine that stands still (--stall-after).
UPLOAD = 256 << 10  # So much without an answer is an upload to a machine that stands still, and no typing.
LOOK_S = 1
SLEPT_S = 5  # So long without a look means that this PC slept, or that it was too busy to say anything about the peer.
# Closed without a word about a fault: normal, or a frame without a code.
DONE = (1000, 1005)
FINISH_S = 1  # So soon after the other side ssh ends too, if it was at its end.


class Unreachable(ConnectionError):
    """The portal was not reached, or what answered was no portal. That says nothing about the lease."""


class Heard(ClientConnection):
    """Notes when the last byte of the peer came, how much of our data it has not answered, and whether it pings.

    Only its answer to a ping of ours says that the data before that ping arrived. A greeting, output or an answer to
    an older ping can cross an upload on its way, and says nothing about it."""

    heard, sent, taken, pings = 0.0, 0, 0, False

    def __init__(self, *args, **options):
        super().__init__(*args, **options)
        self.asked = {}  # {payload of a ping: how much was sent before it}

    @property
    def unanswered(self):
        return self.sent - self.taken

    def data_received(self, data):
        self.heard = time.monotonic()
        super().data_received(data)

    async def ping(self, data=None):
        data = os.urandom(8) if data is None else data
        self.asked[data] = self.sent
        return await super().ping(data)

    def process_event(self, event):
        opcode = getattr(event, "opcode", None)
        self.pings = self.pings or opcode is Opcode.PING
        if opcode is Opcode.PONG and (before := self.asked.get(bytes(event.data))) is not None:
            self.taken = max(self.taken, before)
            self.asked = {ping: sent for ping, sent in self.asked.items() if sent > before}
        super().process_event(event)


class Dial(connect):
    def process_redirect(self, exc):
        """A redirect is a refusal. Following it would send the lease token to another address."""
        return exc


class PortalSocket:
    """Blocking send, recv and close for the threads that copy stdio."""

    def __init__(self, uri, **options):
        self.first = None  # The answer to the first byte of a login that is still to come.
        self.receiving = None  # Since when a recv waits. Without one, silence is our own.
        self.sending = 0
        self.silent = None  # For how many seconds the peer was silent when it was given up.
        self.loop = asyncio.new_event_loop()
        self.loop.set_exception_handler(lambda loop, context: None)  # stderr has one line, and that is ours.
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True, name="portal")
        self.thread.start()
        try:
            self.ws = self._wait(self._open(uri, options))
        except BaseException:
            self.stop()
            raise

    def _wait(self, coroutine):
        if not self.thread.is_alive():
            coroutine.close()
            raise ConnectionError("The connection has ended.")
        return self._result(asyncio.run_coroutine_threadsafe(coroutine, self.loop))

    @staticmethod
    def _result(future):
        try:
            return future.result()
        except CancelledError as exc:
            raise ConnectionError("The connection has ended.") from exc

    def stop(self):
        """End the event loop. Only for the thread that receives: a recv of a stopped loop never returns."""
        with suppress(Exception):
            self._wait(self._settle())  # A task that is left behind would write its own message to stderr.
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(2)
        if not self.thread.is_alive():
            self.loop.close()

    async def _settle(self):
        rest = asyncio.all_tasks() - {asyncio.current_task()}
        for task in rest:
            task.cancel()
        await asyncio.gather(*rest, return_exceptions=True)

    async def _open(self, uri, options):
        options = dict(ping_interval=PING_S, ping_timeout=None, happy_eyeballs_delay=0.25, **options)
        try:
            ws = await Dial(uri, create_connection=Heard, **options)
        except InvalidStatus:
            raise  # An answer of the portal.
        except InvalidProxyStatus as exc:
            raise Unreachable(f"the web proxy of this PC answered HTTP {exc.response.status_code}") from exc
        except (OSError, EOFError, InvalidHandshake, ConnectionClosed) as exc:
            # Names, addresses, TLS, a closed connection or half an answer. The kind differs with the system and the
            # proxy, and none of them is an answer of the portal.
            raise Unreachable(f"no answer from the portal ({type(exc).__name__}). Check the network") from exc
        ws.heard = time.monotonic()
        self.watcher = asyncio.create_task(self._watch(ws))
        return ws

    async def _watch(self, ws):
        looked = time.monotonic()
        while True:
            await asyncio.sleep(LOOK_S)
            now = time.monotonic()
            if now - looked > SLEPT_S:
                ws.heard = now  # This PC slept. The peer gets the whole time again.
            looked = now
            limit = self._patience(ws)
            if self.receiving is not None and now - max(ws.heard, self.receiving) > limit:
                self.silent = limit
                ws.transport.abort()
                return

    def _patience(self, ws):
        """podportal pings whatever its machine does. dbrelay does not, and it answers our pings only after what we
        sent before them went to the machine. So there an unanswered upload is no dead network."""
        if ws.pings or not ws.unanswered:
            return SILENCE_S
        return STALL_S if self.sending or ws.unanswered >= UPLOAD else SILENCE_S * 1.5

    async def _recv(self):
        self.receiving = time.monotonic()
        try:
            return await self.ws.recv()
        finally:
            self.receiving = None

    def recv(self):
        first, self.first = self.first, None
        return self._result(first) if first else self._wait(self._recv())

    def wait_ahead(self):
        """Wait for a login that is still to come, or False: this server has reached its target already."""
        if self.ws.response.headers.get("X-Podportal-Dial") != "lazy":
            return False
        self.first = asyncio.run_coroutine_threadsafe(self._recv(), self.loop)
        return True

    def fresh(self, quiet):
        """Still waiting, and the server was heard in the last `quiet` seconds."""
        return not self.first.done() and time.monotonic() - self.ws.heard < quiet

    async def _send(self, data):
        self.ws.sent += len(data)
        self.sending += 1
        begun = time.monotonic()
        try:
            await self.ws.send(data)
        finally:
            self.sending -= 1
        if time.monotonic() - begun > LOOK_S:
            self.ws.heard = time.monotonic()  # It was blocked, and somebody took the data.

    def send(self, data):
        self._wait(self._send(data))

    def close(self):
        with suppress(Exception):
            self._wait(self.ws.close())

    @property
    def lost(self):
        """Why the connection ended although neither side finished, or None."""
        if self.silent:
            return f"the portal was silent for {round(self.silent)} s"
        received = self.ws.protocol.close_rcvd
        if received is None:
            return "the connection to the portal broke"
        if received.code in DONE:  # Also what the relay says to a client that it takes for dead.
            return "the lease ended the connection before ssh did"
        return f"the portal ended the connection ({int(received.code)})"


def pump(ws, source, sink, chunk):
    """Copy source -> ws in coalesced frames and ws -> sink until either side ends. Returns why it was lost, if so."""
    from .compute_ask import write_chunk

    finished = threading.Event()

    def upload():
        try:
            while data := source.read(chunk):
                ws.send(data)
            finished.set()
        except (ConnectionClosed, OSError, ValueError):
            return
        ws.close()

    threading.Thread(target=upload, daemon=True).start()
    lost = None
    try:
        while True:
            data = ws.recv()
            if not isinstance(data, bytes):
                lost = "the portal sent text"
                break
            write_chunk(sink, data)
    except ConnectionClosed:
        lost = None if finished.wait(FINISH_S) else ws.lost
    except (OSError, ValueError):
        pass  # The SSH client is gone.
    finally:
        ws.close()
        ws.stop()
    return lost
