"""Shared helpers for the dbr-rendezvous scripts.

- A DPAPI store (Windows, current user) at RDV_STATE_DIR/store.dpapi holds the mint key and the Workers'
  base URLs (production `base_url`, staging `base_url_next`). They are read into memory only; none is printed,
  logged or passed as an argument.
- Worker selection: RDV_WORKER=next talks to the staging Worker `dbr-rendezvous-next`; RDV_WORKER=v0100 to the frozen
  0.10.0 Worker `dbr-rendezvous-v0100` (side by side, base URL `base_url_v0100`); anything else to the production
  Worker `dbr-rendezvous`. All share one MINT_KEY.
- Lease API: mint, status, revoke. Lease ids (not secret) are appended to .state/leases.jsonl with the Worker they
  belong to, so every lease a test minted can be revoked afterwards; tokens never touch disk.
- PC leg, protocol 2 (0.10.0, unchanged): open_leg() + Credit + heartbeat().
- PC leg, protocol 3 (0.10.1): ResumableLeg, a byte stream that survives leg cuts (offsets, replay ring, acks,
  park/resume, fin/half-close, stall watchdog).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import http.client
import json
import os
import random
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Operator state (DPAPI store with MINT_KEY and base URLs, lease ledger): outside the repo via RDV_STATE_DIR,
# else the operator home directory under .dbr-rendezvous/state. Hostnames, account ids and keys are never committed.
STATE = (
    Path(os.environ["RDV_STATE_DIR"]) if os.environ.get("RDV_STATE_DIR") else Path.home() / ".dbr-rendezvous" / "state"
)
STORE = STATE / "store.dpapi"
LEDGER = STATE / "leases.jsonl"
WORKER_DIR = (
    Path(os.environ["RDV_WORKER_DIR"])
    if os.environ.get("RDV_WORKER_DIR")
    else ROOT / "data/rendezvous/worker"
    if (ROOT / "data/rendezvous/worker").is_dir()
    else ROOT.parents[1] / "rendezvous" / "worker"
)
WORKER_NAME = "dbr-rendezvous"
NEXT_NAME = "dbr-rendezvous-next"
V0100_NAME = "dbr-rendezvous-v0100"  # the frozen 0.10.0 Worker side by side (prepared; deployed only on go-ahead)
STORE_KEYS = {"prod": "base_url", "next": "base_url_next", "v0100": "base_url_v0100"}


def target() -> str:
    """'next' (staging Worker) when RDV_WORKER=next, 'v0100' (frozen 0.10.0 side by side) when RDV_WORKER=v0100,
    else 'prod'."""
    w = os.environ.get("RDV_WORKER")
    return w if w in ("next", "v0100") else "prod"


# ---------------------------------------------------------------- DPAPI store


def protocol() -> int:
    return 2 if target() == "v0100" or os.environ.get("RDV_PROTO") == "2" else 3


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data: bytes, protect: bool) -> bytes:
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    inb = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(inb), ctypes.c_wchar_p("dbr-rendezvous"), None, None, None, flags, ctypes.byref(out)
        )
    else:
        ok = crypt32.CryptUnprotectData(ctypes.byref(inb), None, None, None, None, flags, ctypes.byref(out))
    if not ok:
        raise OSError("DPAPI call failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def load_store() -> dict:
    try:
        if not STORE.exists():
            return {}
        return json.loads(_dpapi(bytes.fromhex(STORE.read_text().strip()), protect=False).decode())
    except Exception as exc:
        exc.local_rendezvous_store = True
        raise


def save_store(store: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(_dpapi(json.dumps(store).encode(), protect=True).hex())
    tmp.replace(STORE)


class MissingOrigin(ValueError):
    """This optional rendezvous endpoint has not been configured."""


def base_url() -> str:
    key = STORE_KEYS[target()]
    url = load_store().get(key)
    if not url:
        flag = {"next": " --next", "v0100": " --v0100"}.get(target(), " --prod")
        raise MissingOrigin(f"Missing rendezvous operator setting {key} ({flag.strip()})")
    return url.rstrip("/")


def redact(text: str) -> str:
    text = re.sub(r"https?://[a-z0-9.-]+\.workers\.dev\S*", "https://<redacted>.workers.dev", text)
    text = re.sub(r"\b[0-9a-f]{32,}\b", "<id>", text)  # lease ids, 48-hex session ids
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+", "<email>", text)
    return re.sub(r"dbr1[cp]\.[A-Za-z0-9_-]{20,}", "<token>", text)


# ---------------------------------------------------------------- lease API


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


_lookups = {}
_lookup_lock = threading.Lock()


def _resolve_before(address, deadline):
    """Concurrent attempts share an outstanding system lookup, even if its first caller timed out."""
    from concurrent.futures import Future

    def lookup(result):
        try:
            result.set_result(socket.getaddrinfo(*address, type=socket.SOCK_STREAM))
        except BaseException as exc:
            result.set_exception(exc)
        finally:
            with _lookup_lock:
                del _lookups[address]

    with _lookup_lock:
        result = _lookups.get(address)
        if result is None:
            result = Future()
            threading.Thread(target=lookup, args=(result,), daemon=True).start()
            _lookups[address] = result
    try:
        return result.result(timeout=max(0, deadline - time.monotonic()))
    except TimeoutError as exc:
        raise TimeoutError("Rendezvous address lookup timed out. Check DNS and retry.") from exc


class _DeadlineHTTPS(urllib.request.HTTPSHandler):
    """Interrupt response headers and body together, even when bytes keep arriving."""

    def __init__(self, deadline):
        super().__init__()
        self.deadline = deadline
        self.timer = None

    def https_open(self, req):
        handler = self

        class Connection(http.client.HTTPSConnection):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._create_connection = self.open_socket

            def open_socket(self, address, timeout, source_address):
                deadline = min(handler.deadline, time.monotonic() + timeout)

                def remaining():
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError("Rendezvous preparation deadline expired.")
                    return left

                last = OSError("No TCP address for rendezvous connection.")
                for family, kind, proto, _, destination in _resolve_before(address, deadline):
                    left = remaining()
                    try:
                        sock = socket.socket(family, kind, proto)
                        try:
                            sock.settimeout(left)
                            if source_address:
                                sock.bind(source_address)
                            sock.connect(destination)
                            sock.settimeout(remaining())
                            return sock
                        except BaseException:
                            sock.close()
                            raise
                    except OSError as exc:
                        last = exc
                raise last

            def arm_watchdog(self):
                sock = self.sock

                def interrupt():
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

                handler.timer = threading.Timer(max(0, handler.deadline - time.monotonic()), interrupt)
                handler.timer.daemon = True
                handler.timer.start()

            def _tunnel(self):
                self.arm_watchdog()
                try:
                    super()._tunnel()
                finally:
                    handler.timer.cancel()
                remaining = handler.deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Rendezvous preparation deadline expired.")
                self.sock.settimeout(min(self.timeout, remaining))

            def getresponse(self):
                self.arm_watchdog()
                return super().getresponse()

        return self.do_open(Connection, req, context=self._context)


def _response_body(response, deadline):
    if deadline is None:
        return response.read()
    parts = []
    while time.monotonic() < deadline:
        chunk = response.read1(65536)
        if not chunk:
            if time.monotonic() >= deadline:
                break
            if getattr(response, "length", None):
                raise http.client.IncompleteRead(b"", response.length)
            return b"".join(parts)
        parts.append(chunk)
    raise TimeoutError("Rendezvous preparation deadline expired.")


def _req(
    method: str,
    path: str,
    body: dict | None = None,
    token: str | None = None,
    admin: bool = False,
    timeout: float = 30,
    origin: str | None = None,
):
    from dot_bridge.upstream import current_deadline

    deadline = current_deadline()
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("Rendezvous preparation deadline expired.")
    headers = {"User-Agent": "dbr-rendezvous-client/0.1", "Accept": "application/json"}
    if admin:
        headers["Authorization"] = "Bearer " + load_store()["mint_key"]
    if token:
        headers["X-DBR-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    origin = origin or base_url()
    if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?", origin):
        raise ValueError("Invalid rendezvous HTTPS origin")
    r = urllib.request.Request(origin + path, data=data, method=method, headers=headers)
    guard = _DeadlineHTTPS(deadline) if deadline is not None else None
    handlers = [_NoRedirect()]
    if guard:
        handlers.append(guard)
    opener = urllib.request.build_opener(*handlers)
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("Rendezvous preparation deadline expired.")
    try:
        try:
            response = opener.open(r, timeout=timeout)
        except urllib.error.HTTPError as error:
            with error:
                try:
                    detail = _response_body(error.fp, deadline).decode(errors="replace").strip()
                except (OSError, http.client.HTTPException):
                    from dot_bridge.compute_errors import Outcome, classify_failure

                    if classify_failure(error, scope="receipt") != Outcome.REFUSED:
                        raise
                    # A missing diagnostic cannot override an explicit refusal in the headers.
                    detail = ""
                return error.code, detail
        with response as resp:
            raw = _response_body(resp, deadline)
            try:
                value = json.loads(raw) if raw[:1] in (b"{", b"[") else raw.decode(errors="replace")
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise http.client.HTTPException("Invalid rendezvous JSON response.") from exc
            return resp.status, value
    except (ConnectionError, TimeoutError, urllib.error.URLError):
        raise
    except OSError as exc:
        # Only opening/reading the remote response is in this block. Local store
        # and ledger errors must never turn into a retry on another transport.
        raise http.client.HTTPException("Rendezvous transport interrupted.") from exc
    finally:
        if guard and guard.timer:
            guard.timer.cancel()


class MintLedgerError(OSError):
    """The remote mint succeeded. The caller still owns this cleanup obligation."""

    local_rendezvous_store = True

    def __init__(self, minted):
        super().__init__("Could not append the rendezvous mint receipt.")
        self.minted = minted


class MintReplyError(RuntimeError):
    def __init__(self, status, detail):
        super().__init__(f"mint failed: HTTP {status} {redact(str(detail))[:120]}")
        self.status_code = status


# A mint that stalls is asked for again after the first time. The second one has the 30 s that a mint always had, so a
# slow line that got its answer before still gets it.
MINT_TIMEOUTS = 5.0, 30.0


def asked(ttl_s):
    """Write down that a mint is on its way. Returns what takes the note away once its answer is known.

    The Worker names a lease itself and has no list of them. So a lease whose answer was lost has no name here, and the
    note is all that anybody can know. Nobody has its tokens either, and it ends by itself at `until`."""
    now, folder = time.time(), STATE / "asked"
    path = folder / (secrets.token_hex(8) + ".json")
    row = {"asked": int(now), "until": int(now + (ttl_s or 43200)), "worker": target()}
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(json.dumps(row), encoding="utf-8")
    except OSError:
        pass  # The ledger below says it if this folder cannot be written.
    return lambda: path.unlink(missing_ok=True)


def unanswered(worker=None):
    """The mints without an answer that can still be alive. Older notes go."""
    rows, folder = [], STATE / "asked"
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else ():
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if row["until"] <= time.time():
                path.unlink(missing_ok=True)
            elif worker is None or row["worker"] == worker:
                rows.append(row)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return rows


def mint(*, origin=None, refresh_ttl=None, **params) -> dict:
    """Mint a lease. The returned dict holds both tokens: keep it in memory, never print it."""
    body = {k: v for k, v in params.items() if v is not None}
    t = time.monotonic()
    from dot_bridge.upstream import request_deadline

    # Bound the whole response, including a stalled body. Never repeat a
    # successful POST because of a local journal or receipt error.
    for attempt, seconds in enumerate(MINT_TIMEOUTS):
        if attempt and refresh_ttl is not None:
            body = {**body, "ttl_s": refresh_ttl(seconds)}
        known = asked(body.get("ttl_s"))
        try:
            with request_deadline(time.monotonic() + seconds):
                code, out = _req("POST", "/v1/lease", body, admin=True, origin=origin)
            if code < 500:
                known()  # Made, and then the ledger has it, or refused. A 503 can come after the Worker stored it.
        except (ConnectionError, TimeoutError, urllib.error.URLError) as exc:
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if attempt or not isinstance(cause, (ConnectionError, TimeoutError)):
                raise
            continue
        if code != 503:
            break
    if code != 200 or not isinstance(out, dict):
        raise MintReplyError(code, out)
    out["mint_seconds"] = round(time.monotonic() - t, 3)
    # Read and serialize the remote fields before entering the local journal boundary.
    entry = json.dumps(
        {"lease": out["lease"], "expires_at": out["expires_at"], "minted": int(time.time()), "worker": target()}
    )
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with LEDGER.open("a", encoding="utf-8") as f:
            f.write(entry + "\n")
    except Exception as exc:
        raise MintLedgerError(out) from exc
    return out


def status(lease: str, token: str | None = None, *, origin=None):
    return _req("GET", f"/v1/lease/{lease}", token=token, admin=token is None, origin=origin)


def revoke(lease: str, token: str | None = None, *, origin=None):
    return _req("DELETE", f"/v1/lease/{lease}", token=token, admin=token is None, origin=origin)


def ledger(worker: str | None = None) -> list[dict]:
    """Ledger rows; with worker='prod' or 'next', only that Worker's leases (rows before 0.10.1 are prod)."""
    if not LEDGER.exists():
        return []
    rows = [json.loads(x) for x in LEDGER.read_text(encoding="utf-8").splitlines() if x.strip()]
    return rows if worker is None else [r for r in rows if r.get("worker", "prod") == worker]


def cause_of(exc: BaseException | None) -> str | None:
    """The chained cause of an error (EOF from a FIN, a reset, a local timeout ...), redacted."""
    c = None if exc is None else (exc.__cause__ or exc.__context__)
    return None if c is None else redact(f"{type(c).__name__}: {c}")[:160]


# ---------------------------------------------------------------- PC leg


class Credit:
    """The relay's send window for this leg: "credit:+N" frames add N bytes. Off until the first credit frame,
    so a relay that sends none sees an unwindowed sender."""

    def __init__(self):
        import asyncio

        self.on = False
        self.avail = 0
        self.dead = False
        self.ev = asyncio.Event()

    def add(self, m: str) -> bool:
        if not m.startswith("credit:+"):
            return False
        try:
            n = int(m[len("credit:+") :])
        except ValueError:
            return True
        self.on = True
        self.avail += n
        self.ev.set()
        return True

    async def take(self, n: int) -> None:
        """Wait until n bytes may be sent (n must stay well under the window), then spend them."""
        while self.on and self.avail < n and not self.dead:
            self.ev.clear()
            await self.ev.wait()
        if self.dead:
            raise ConnectionError("leg ended")
        if self.on:
            self.avail -= n

    def kill(self) -> None:
        self.dead = True
        self.ev.set()


def authenticated_connect(url, **options):
    from websockets.asyncio.client import connect
    from websockets.uri import parse_uri

    endpoint = parse_uri(url)
    if not endpoint.secure or endpoint.user_info is not None:
        raise ValueError("Role credentials require a secure WebSocket endpoint.")

    class RoleConnection(connect):
        def process_redirect(self, exc):
            redirect = super().process_redirect(exc)
            if isinstance(redirect, str):
                target = parse_uri(redirect)
                if (
                    not target.secure
                    or target.user_info is not None
                    or (target.host, target.port) != (endpoint.host, endpoint.port)
                ):
                    return exc
            return redirect

    return RoleConnection(url, **options)


async def _edge(url, previous, proxy=True):
    """On a direct redial change only the TCP destination. Keep TLS and Host bound to the URL."""
    import asyncio
    from websockets.asyncio.client import get_proxy
    from websockets.uri import parse_uri

    if not previous:
        return {}
    endpoint = parse_uri(url)
    if proxy is True:
        proxy = get_proxy(endpoint)
    if proxy:
        return {}
    addresses = await asyncio.get_running_loop().getaddrinfo(endpoint.host, endpoint.port, type=socket.SOCK_STREAM)
    for *_, address in addresses:
        if address[0] != previous[0]:
            return {"host": address[0], "proxy": None}
    return {}


async def _pair(dial, handshake, wait_paired):
    """Only the first upgrade is outside the pairing budget. Discard partial handshakes."""
    import asyncio
    import ssl
    from websockets.exceptions import InvalidMessage

    start = time.monotonic()
    attempt = 0
    async with asyncio.timeout(None) as budget:
        while True:
            try:
                conn = await dial(None)
            except Refused as exc:
                if exc.status < 500 or attempt >= 3:
                    raise
                await asyncio.sleep(0.5 * (attempt + 1))
                attempt += 1
                continue
            except InvalidMessage as exc:
                if budget.when() is None or not isinstance(exc.__cause__, EOFError):
                    raise
            except OSError as exc:
                if budget.when() is None or isinstance(exc, ssl.SSLError):
                    raise
            else:
                opened = time.monotonic() - start
                if budget.when() is None:
                    budget.reschedule(asyncio.get_running_loop().time() + wait_paired)
                try:
                    await handshake(conn)
                    return conn, opened
                except BaseException as exc:
                    conn.abort()
                    if not (
                        isinstance(exc, Closed)
                        and exc.code in (1006, 1011, 1012, 1013)
                        or isinstance(exc, ConnectionError)
                    ):
                        raise
            delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
            await asyncio.sleep(random.uniform(delay / 2, delay))
            attempt += 1


async def open_leg(url: str, token: str, *, wait_paired: float = 35.0, write_limit: int = 4 << 20):
    """Open one secure WebSocket PC leg and wait for the relay's "paired" frame.

    Returns (websocket, timings); websocket.dbr_credit is the leg's send window. Text frames are the relay's
    control channel: callers feed "credit:+N" to dbr_credit.add(), stop on "eof", ignore the rest, send only
    after dbr_credit.take(len(frame)), and run heartbeat() beside the leg.
    """
    from websockets.exceptions import InvalidMessage, InvalidStatus

    t0 = time.monotonic()
    previous = None
    opened = False
    hdrs = {"X-DBR-Token": token} if os.environ.get("RDV_PROTO") == "1" else {"X-DBR-Token": token, "X-DBR-Proto": "2"}

    async def dial(resume):
        nonlocal previous, opened
        edge, previous = previous, None
        try:
            ws = await authenticated_connect(
                url,
                additional_headers=hdrs,
                compression=None,
                max_size=None,
                ping_interval=None if os.environ.get("RDV_WSPING") == "0" else 20,
                ping_timeout=60,
                write_limit=write_limit,
                open_timeout=30,
                user_agent_header="dbr-rendezvous-client/0.1",
                **await _edge(url, edge),
            )
        except Exception as exc:
            if opened and isinstance(exc, InvalidStatus) and exc.response.status_code >= 500:
                raise Refused(exc.response.status_code) from exc
            if opened and isinstance(exc, (OSError, InvalidMessage)):
                raise
            raise RuntimeError(f"leg open failed: {type(exc).__name__}: {redact(str(exc))[:160]}") from exc
        opened = True
        previous = ws.remote_address
        return WsConn(ws)

    async def handshake(conn):
        conn.ws.dbr_credit = Credit()
        while True:
            m = await conn.recv()
            if isinstance(m, bytes):
                raise RuntimeError("binary frame before pairing")
            if m == "paired":
                return
            conn.ws.dbr_credit.add(m)

    conn, t_open = await _pair(dial, handshake, wait_paired)
    return conn.ws, {"open_s": round(t_open, 3), "paired_s": round(time.monotonic() - t0, 3), "scheme": "wss"}


async def heartbeat(ws, every: float = 20.0):
    """Send the relay's heartbeat until the leg ends. The relay answers "ping" with "pong" through a
    Durable Object auto-response, which neither wakes nor bills the object, and closes a heartbeating PC leg
    that goes quiet (Cloudflare does not always report a vanished PC)."""
    import asyncio

    if os.environ.get("RDV_HB") == "0":
        return
    try:
        while True:
            await asyncio.sleep(every)
            await ws.send("ping")
    except Exception:  # noqa: BLE001
        return


# ---------------------------------------------------------------- protocol 3: resumable legs (0.10.1)
#
# Wire contract (SPEC-0.10.1 section 2, shared with the Worker and ws-dial 0.0.3, build 2):
# - binary frames: stream bytes, implicit offsets from 0 per direction, no headers;
# - "x."-prefixed text: end to end ("x.ack:<delivered>", "x.fin:<total>", "x.rx:<delivered>"), forwarded verbatim;
# - other text: relay control ("sid:", "win:", "park:", "paired"/"go", "hold", "resume:<n>", "resumed", "pong").
# Offsets: `rx` counts peer bytes accepted in order (queued in-process or delivered); `delivered` counts bytes handed
# to the target and drives x.ack. Resumes report delivered (X-DBR-Rx, x.rx), and bytes the peer re-sends below rx are
# dropped on receipt, so the in-process queue never holds more than W. After a resume dial no peer byte is accepted
# until the peer's x.rx has arrived (the offsets are exchanged first).

ACK_DELAY = 0.2  # ack this long after an un-acked delivery (or at ack_every(W) bytes, or at the fin)
FRAME = 1 << 20  # largest data frame sent
FRAME_MIN = 16 << 10  # smallest frame cap on a slow link
RATE_INIT = 128 << 10  # bytes/s assumed before the first acks (64 KiB frames)
WD_PING = 4.0  # endpoint watchdog: active and silent this long -> text "ping"
WD_ABORT = 6.0  # still silent -> abort the leg and resume (Cloudflare cuts stalled legs at ~12.5 s)
ACTIVE_RX = 15.0  # data received this recently (and no fin yet) makes a leg active
HEARTBEAT = 20.0  # idle heartbeat ("ping", auto-answered "pong" without waking the object)
PARK_S = 45.0  # park deadline used until the relay announces its own ("park:<ms>" at pairing)
PARK_SLACK = 5.0  # resume dials keep trying this long past the park deadline
WRITE_LIMIT = 1 << 20  # websockets write buffer: control frames never queue behind more than this
BACKOFF = (0.25, 0.5, 1.0, 2.0, 4.0)
# Build 3 (SPEC-0.10.1-b3 section 4): coalesce small writes (ssh hands rdv_proxy ~6 KiB at a time) into one data
# frame: wait at most COALESCE_WAIT for COALESCE_MAX (or the adaptive frame cap, if smaller) to gather; flush at once
# on fin, on a rewind (resume), when the writer would block on the window, and on close. RDV_COALESCE=0 restores build
# 2 (one frame per write as soon as the sender runs).
COALESCE_MAX = 64 << 10
COALESCE_WAIT = 0.003


def coalesce_knobs(env=None) -> tuple:
    """(COALESCE_MAX, COALESCE_WAIT) from the live re-run tuning knobs RDV_COALESCE_KIB (1-1024) and RDV_COALESCE_MS
    (0-50); missing or malformed values keep the spec's 64 KiB / 3 ms. Frames never exceed the adaptive cap."""
    env = os.environ if env is None else env
    size, wait = 64 << 10, 0.003
    kib = env.get("RDV_COALESCE_KIB", "")
    if kib.isdigit() and int(kib) > 0:
        size = min(int(kib), 1024) << 10
    ms = env.get("RDV_COALESCE_MS", "")
    if ms.replace(".", "", 1).isdigit():
        wait = min(float(ms), 50.0) / 1000
    return size, wait


COALESCE_MAX, COALESCE_WAIT = coalesce_knobs()  # read once at import, as in build 3

# Build 4 (research/review-b3.md C1, m1, m4, m5). Each changed default names its fallback (env "0" restores build 3):
# - RDV_COALESCE_IDLE: a write that finds the upload link idle (no data frame for COALESCE_WAIT) leaves at once; only
#   writes inside a burst are coalesced (ssh's final DISCONNECT, keystrokes: no 3 ms wait). 0: always wait (build 3).
# - RDV_ACK_PIGGYBACK: a pending x.ack goes out immediately before a data frame that leaves an idle link, so ssh's
#   last bytes (CHANNEL_CLOSE + DISCONNECT) carry an ack that covers all of sshd's bytes; also at send_eof(). Inside a
#   burst, and for a large unacked amount acked less than PIGGY_GAP ago, acks stay threshold/timer driven (bulk
#   cost unchanged: during a download ssh's window adjusts would otherwise each carry one). 0: build 3's acks.
# - RDV_TARGET_GONE_OK: 0 restores build 2's error for a peer that ends cleanly while our stream is open.
# - RDV_FINE_TIMER: 0 never asks Windows for a 1 ms timer period (the 3 ms wait then degrades to ~15 ms).
PIGGY_SMALL = 64 << 10  # an unacked amount at most this big is always piggybacked (when the link was idle)
PIGGY_GAP = 0.1  # a larger one only if the last ack left at least this long ago


def _env_on(name: str) -> bool:
    return os.environ.get(name, "1") != "0"


def coalesce_default() -> bool:
    """Coalescing is on unless RDV_COALESCE=0 (the build-2 fallback)."""
    return os.environ.get("RDV_COALESCE", "1") != "0"


_TIMER_SET = False  # (build 3 name, kept) True while this process holds the 1 ms period
_TIMER_REFS = 0


def _fine_timer() -> None:
    """Windows' default timer tick (15.6 ms) turns asyncio's 3 ms coalescing wait into ~15 ms (measured: median
    15.5 ms; with a 1 ms period 3.6 ms). Build 4: reference-counted per started coalescing leg (taken at start(),
    released when the leg ends; _fine_timer_release()), and RDV_FINE_TIMER=0 opts out."""
    global _TIMER_SET, _TIMER_REFS
    if os.name != "nt" or not _env_on("RDV_FINE_TIMER"):
        return
    _TIMER_REFS += 1
    if _TIMER_SET:
        return
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
        _TIMER_SET = True
    except Exception:  # noqa: BLE001
        pass


def _fine_timer_release() -> None:
    global _TIMER_SET, _TIMER_REFS
    if _TIMER_REFS <= 0:
        return
    _TIMER_REFS -= 1
    if _TIMER_REFS == 0 and _TIMER_SET:
        _TIMER_SET = False
        try:
            ctypes.windll.winmm.timeEndPeriod(1)
        except Exception:  # noqa: BLE001
            pass


CODE_LEASE, CODE_LOST, CODE_ABANDON, CODE_IDLE, CODE_DISPLACED = 1001, 4002, 4004, 4005, 4006


def ack_every(W: int) -> int:
    """Ack threshold: clamp(W/8, 256 KiB, 1 MiB), at most W/4 (tiny test windows)."""
    return min(min(max(W // 8, 256 << 10), 1 << 20), max(W // 4, 1))


def final_close(code: int, reason: str) -> str | None:
    """The reason a close code ends the session (no resume), or None to resume."""
    if code == CODE_LEASE and (reason or "").startswith("lease"):
        return "lease expired or revoked (1001)"
    return {
        CODE_LOST: "session lost: park deadline passed (4002)",
        CODE_ABANDON: "the peer gave up (4004)",
        CODE_DISPLACED: "another endpoint resumed this session (4006)",
    }.get(code)


class Refused(Exception):
    """A leg upgrade refused with an HTTP status (404 unknown sid, 403 auth, 409 attached, 429 busy ...)."""

    def __init__(self, status: int):
        super().__init__(f"upgrade refused {status}")
        self.status = status


class Closed(Exception):
    """A leg ended: code is the close code received, or 1006 when no close frame arrived."""

    def __init__(self, code: int, reason: str = ""):
        super().__init__(f"leg closed {code} {reason}".strip())
        self.code = code
        self.reason = reason


class _PeerDone(Exception):
    """A resume was answered 410: the peer ended the session cleanly while this leg was cut."""


class SessionLost(RuntimeError):
    """The session cannot continue: park deadline, 400/403/404 on resume, 4002, 4004, 4006, a lease 1001, or a peer
    that ended early. (Not an OSError: it must never be mistaken for a cut leg.)"""


class Ring:
    """Outgoing bytes from offset `base` (acked) to `end` (written), at most `cap` of them, kept as chunks so
    trimming acked bytes never moves memory."""

    def __init__(self, cap: int):
        self.cap = cap
        self.base = 0
        self.end = 0
        self.chunks: deque = deque()
        self.skip = 0  # bytes of chunks[0] below base

    def free(self) -> int:
        return self.cap - (self.end - self.base)

    def append(self, data) -> None:
        if len(data) > self.free():
            raise ValueError("ring overflow")
        if len(data):
            self.chunks.append(bytes(data))
            self.end += len(data)

    def trim(self, upto: int) -> None:
        """Drop bytes below offset `upto` (clamped to [base, end])."""
        upto = min(max(upto, self.base), self.end)
        k = upto - self.base
        while k:
            avail = len(self.chunks[0]) - self.skip
            if k >= avail:
                self.chunks.popleft()
                self.skip = 0
                k -= avail
            else:
                self.skip += k
                k = 0
        self.base = upto

    def read(self, start: int, n: int) -> bytes:
        """Up to n bytes from offset start (base <= start <= end)."""
        if not self.base <= start <= self.end:
            raise ValueError(f"offset {start} outside ring [{self.base}, {self.end}]")
        stop = min(self.end, start + n)
        out = []
        pos = self.base
        first = True
        for c in self.chunks:
            lo = self.skip if first else 0
            first = False
            clen = len(c) - lo
            if pos + clen <= start:
                pos += clen
                continue
            a = lo + max(0, start - pos)
            b = lo + min(clen, stop - pos)
            out.append(c[a:b])
            pos += clen
            if pos >= stop:
                break
        return b"".join(out)


class WsConn:
    """A protocol-3 leg on a websockets connection. ctl() writes a text frame at once, without waiting for the
    socket to drain, so control frames keep their order relative to data frames already written (behind at most
    WRITE_LIMIT of queued data). progress() tells the watchdog when bytes last moved on the TCP connection, either
    way: received (even inside a large frame not yet complete) or leaving the local write buffer. A received close
    frame ends recv() at once (not after websockets' close_timeout)."""

    def __init__(self, ws):
        self.ws = ws
        self.last_in = time.monotonic()
        self.last_out = 0.0
        self.written = 0
        self._left = 0
        self._shut = False
        orig = ws.data_received

        def data_received(data, _orig=orig):
            self.last_in = time.monotonic()
            _orig(data)
            # Measured on the staging edge: after a close handshake the TCP connection stays open, and websockets
            # would raise the close from recv() only after its 10 s close_timeout. Act on the close frame itself:
            # once it has been received (and answered), close the TCP connection (graceful: the answer leaves first).
            if not self._shut and ws.protocol.close_rcvd is not None:
                self._shut = True
                try:
                    ws.transport.close()
                except Exception:  # noqa: BLE001
                    pass

        try:
            ws.data_received = data_received  # the transport looks the method up on each read
        except Exception:  # noqa: BLE001
            pass

    async def send(self, data) -> None:
        self.written += len(data)
        await self.ws.send(data)

    def ctl(self, text: str) -> None:
        from websockets.protocol import State

        ws = self.ws
        if ws.protocol.state is State.OPEN:
            self.written += len(text)
            ws.protocol.send_text(text.encode())
            ws.send_data()

    def progress(self, now: float) -> float:
        try:
            left = self.written - self.ws.transport.get_write_buffer_size()
            if left > self._left:
                self._left = left
                self.last_out = now
        except Exception:  # noqa: BLE001
            pass
        return max(self.last_in, self.last_out)

    async def recv(self):
        from websockets.exceptions import ConnectionClosed

        try:
            return await self.ws.recv()
        except ConnectionClosed as e:
            raise Closed(e.rcvd.code if e.rcvd else 1006, e.rcvd.reason if e.rcvd else "") from e

    def abort(self) -> None:
        try:
            self.ws.transport.abort()  # drop the TCP connection: no close handshake on a stalled path
        except Exception:  # noqa: BLE001
            pass

    async def close(self, code: int = 1000, reason: str = "") -> None:
        try:
            await self.ws.close(code, reason)
        except Exception:  # noqa: BLE001
            pass


def ws_dialer(url: str, token: str, *, write_limit: int = WRITE_LIMIT, proxy=True):
    """Dialer for ResumableLeg: fresh legs, or resume legs with X-DBR-Resume / X-DBR-Rx (headers only)."""

    previous = None

    async def dial(resume):
        nonlocal previous
        from websockets.exceptions import InvalidStatus

        edge, previous = previous if not resume else None, None

        hdrs = {"X-DBR-Token": token, "X-DBR-Proto": "3"}
        if resume:
            hdrs["X-DBR-Resume"], hdrs["X-DBR-Rx"] = resume[0], str(resume[1])
        try:
            ws = await authenticated_connect(
                url,
                additional_headers=hdrs,
                compression=None,
                max_size=None,
                ping_interval=None if os.environ.get("RDV_WSPING") == "0" else 20,
                ping_timeout=60,
                write_limit=write_limit,
                open_timeout=20,
                user_agent_header="dbr-rendezvous-client/0.3",
                **({"proxy": proxy} | await _edge(url, edge, proxy)),
            )
        except InvalidStatus as e:
            raise Refused(e.response.status_code) from e
        previous = ws.remote_address
        return WsConn(ws)

    return dial


class ResumableLeg:
    """One protocol-3 session from this end: a reliable, ordered, half-closable byte stream over a sequence of
    WebSocket legs. A cut leg (no close frame, 1006, 4001, any abnormal code) is replaced by a resume dial;
    offsets make the replay exact. Use:

        leg = await ResumableLeg.open(url, token)
        await leg.send(b"...");  leg.send_eof()
        data = await leg.recv()            # b"" at the peer's fin (or an idle reap, 4005: leg.idle_end)
        await leg.wait_done()              # both fins delivered and acked; the leg is closed with 1000

    With auto_deliver=False, bytes count as delivered (and are acked) only when mark_delivered(n) is called, for
    a target that writes in another thread (rdv_proxy's stdout writer).
    Test knob: chaos_every=<s> aborts the active leg at random about every s seconds (callers that want it, such as
    rdv_raw.py under RDV_CHAOS_EVERY, pass it; it is never read from the environment here).

    Build 3: coalesce (default: on unless RDV_COALESCE=0) merges small writes into frames of up to COALESCE_MAX,
    waiting at most COALESCE_WAIT. target_gone_ok (default True): a peer that ends cleanly (1000, or 410 on a resume)
    after its own stream ended, while ours has not, ended because its target is gone (ws-dial build 3): a clean end
    whose remaining own bytes are moot (stats["target_gone_end"]). False restores build 2's error.

    Build 4: target_gone_ok defaults to RDV_TARGET_GONE_OK (on unless "0"); piggyback (RDV_ACK_PIGGYBACK) and
    coalesce_idle (RDV_COALESCE_IDLE) as described at COALESCE_*; mark_delivered_to(total) for a writer thread that
    counts what it handed on. With RDV_COALESCE=0 and RDV_TARGET_GONE_OK=0 together send() is build 2's.
    """

    def __init__(
        self,
        dial,
        *,
        frame: int = FRAME,
        park_s: float = PARK_S,
        auto_deliver: bool = True,
        chaos_every: float | None = None,
        log=None,
        trace: bool = False,
        coalesce: bool | None = None,
        target_gone_ok: bool | None = None,
        piggyback: bool | None = None,
        coalesce_idle: bool | None = None,
    ):
        import asyncio

        self.coalesce = coalesce_default() if coalesce is None else coalesce
        self.target_gone_ok = _env_on("RDV_TARGET_GONE_OK") if target_gone_ok is None else target_gone_ok
        self.piggyback = _env_on("RDV_ACK_PIGGYBACK") if piggyback is None else piggyback  # build 4
        self.coalesce_idle = _env_on("RDV_COALESCE_IDLE") if coalesce_idle is None else coalesce_idle  # build 4
        self.target_gone = False  # build 3: the peer ended cleanly with our stream unfinished (its target is gone)
        self._flush_to = 0  # build 3: bytes below this offset (a rewind's backlog) are sent without waiting
        self._send_blocked = False  # build 3: send() waits for window room: flush at once
        self._co_deadline = None  # build 3: end of the current coalescing wait (loop time)
        self._last_data_out = 0.0  # build 4: when the last data frame was handed to the leg (monotonic)
        self._last_ack_t = 0.0  # build 4: when the last x.ack left
        self._timer_held = False  # build 4: this leg holds a reference on the 1 ms timer period
        self._dial = dial
        self.trace = trace  # log every control frame received (test harnesses)
        self.frame = frame
        self.frame_min = min(FRAME_MIN, frame)
        self.park_s = park_s
        self.auto_deliver = auto_deliver
        self.chaos_every = chaos_every
        self.log = log or (lambda m: None)
        self.sid = None
        self.W = None
        self.ring: Ring | None = None
        self.sent = 0  # next own offset to transmit
        self.acked = 0  # own bytes the peer has delivered
        self.fin_total = None  # own stream length once the source ended
        self.fin_sent = False  # x.fin sent since the last rewind
        self.rx = 0  # peer bytes accepted in order
        self.roff = 0  # offset of the next peer byte the current leg carries
        self.delivered = 0  # peer bytes handed to the target
        self.peer_fin = None  # peer stream length, from x.fin
        self.last_ack = 0
        self.flowing = False  # may transmit (false while held, or resumed and waiting for x.rx)
        self.waiting_rx = False  # after "resumed": rewind to the peer's x.rx
        self.await_rx = False  # the current leg came from a resume dial: no peer byte before the peer's x.rx
        self.gen = 0  # rewind generation
        self.conn = None
        self.remote_done = False  # the peer closed 1000: it delivered our fin and we hold its whole stream
        self.idle_end = False  # the relay reaped the session idle (4005): a final, normal end
        self.closing = None  # the leg we closed with 1000
        self.done = False
        self.error: BaseException | None = None
        self.cut_t = None  # start of the current outage
        self.last_cut_cause = None
        self.rate = float(RATE_INIT)  # acked bytes per second, for the frame size
        self._rate_t = None
        self._rate_b = 0
        self.inq: asyncio.Queue = asyncio.Queue()
        self._ev = asyncio.Event()
        self._ack_handle = None
        self._tasks: list = []
        now = time.monotonic()
        self.last_rx_t = now
        self.last_data_t = 0.0
        self.ping_t = 0.0
        self.stats = {
            "resumes": 0,
            "cuts": 0,
            "watchdog_aborts": 0,
            "watchdog_pings": 0,
            "chaos_aborts": 0,
            "frames_out": 0,
            "frames_in": 0,
            "refusals": 0,
            "dup_bytes": 0,
            "close_codes": [],
            "bytes_out": 0,
            "coalesce_waits": 0,
            "target_gone_end": 0,
            "piggyback_acks": 0,
            "idle_sends": 0,
        }

    # ---------------------------------------------------------- public API

    @classmethod
    async def open(cls, url: str, token: str, **kw) -> ResumableLeg:
        leg = cls(
            ws_dialer(url, token, write_limit=kw.pop("write_limit", WRITE_LIMIT), proxy=kw.pop("proxy", True)), **kw
        )
        await leg.start()
        return leg

    async def start(self, wait_paired: float = 35.0) -> dict:
        import asyncio

        t0 = time.monotonic()

        async def handshake(conn):
            sid = window = None
            park = self.park_s
            while True:
                m = await conn.recv()
                if not isinstance(m, str):
                    await conn.close(1008, "binary before pairing")
                    raise RuntimeError("binary frame before pairing")
                if m.startswith("sid:"):
                    sid = m[4:]
                elif m.startswith("win:"):
                    window = int(m[4:])
                elif m.startswith("park:"):
                    park = int(m[5:]) / 1000
                elif m in ("paired", "go"):
                    self.sid, self.W, self.park_s = sid, window, park
                    return

        conn, t_open = await _pair(self._dial, handshake, wait_paired)
        if not self.sid or not self.W:
            await conn.close(CODE_ABANDON, "not protocol 3")
            raise RuntimeError("relay did not speak protocol 3 (no sid/win)")
        self.ring = Ring(self.W)
        self.conn = conn
        self.flowing = True
        self.last_rx_t = time.monotonic()
        if self.coalesce and not self._timer_held:
            self._timer_held = True  # build 4 (m5): taken by a started coalescing leg, released when it ends
            _fine_timer()
        self._tasks = [asyncio.create_task(f()) for f in (self._run, self._sender, self._watchdog, self._heartbeat)]
        if self.chaos_every:
            self._tasks.append(asyncio.create_task(self._chaos()))
        self.timings = {"open_s": round(t_open, 3), "paired_s": round(time.monotonic() - t0, 3), "scheme": "wss"}
        return self.timings

    async def send(self, data) -> None:
        if not self.target_gone_ok and not self.coalesce:
            await self._send_b2(data)  # build 4 (n2): both fallbacks selected: exactly build 2's send()
            return
        gone_ok = self.target_gone_ok
        if self.target_gone and gone_ok:
            return  # build 3: the peer's target is gone; our remaining bytes are moot
        if self.fin_total is not None:
            raise RuntimeError("send after send_eof")
        mv = memoryview(data)
        while len(mv):
            if self.done and gone_ok:
                return  # build 3: the peer ended because its target is gone: our remaining bytes are moot
            want = min(len(mv), self.frame, self.W)  # never wait for more room than the ring can ever have
            if self.ring.free() < want:
                self._send_blocked = self.coalesce  # the window would block: the sender flushes without coalescing
                self._kick()
                try:
                    await self._until(lambda want=want: self.ring.free() >= want or (self.done and gone_ok))
                finally:
                    self._send_blocked = False
                if self.done and gone_ok:
                    return
            n = min(len(mv), self.ring.free(), self.frame)
            self.ring.append(mv[:n])
            mv = mv[n:]
            self._kick()

    async def _send_b2(self, data) -> None:
        """build 2's send(), verbatim (scripts/b2/rdvlib.py)."""
        if self.fin_total is not None:
            raise RuntimeError("send after send_eof")
        mv = memoryview(data)
        while len(mv):
            want = min(len(mv), self.frame, self.W)  # never wait for more room than the ring can ever have
            await self._until(lambda want=want: self.ring.free() >= want)
            n = min(len(mv), self.ring.free(), self.frame)
            self.ring.append(mv[:n])
            mv = mv[n:]
            self._kick()

    def send_eof(self) -> None:
        if self.fin_total is None:
            self.fin_total = self.ring.end
            if self.piggyback:
                self._ack_now()  # build 4: ack what we delivered before our fin (ssh is about to go)
            self._kick()

    async def recv(self) -> bytes:
        """Next bytes of the peer's stream; b"" once its fin has been reached (or the relay reaped it idle)."""
        if self.inq.empty() and self.error:
            raise self.error
        d = await self.inq.get()
        if d is None:
            self.inq.put_nowait(None)
            if self.error:
                raise self.error
            return b""
        if self.auto_deliver:
            self.mark_delivered(len(d))
        return d

    def mark_delivered(self, n: int) -> None:
        self.delivered += n
        received_fin = self.peer_fin is not None and self.delivered >= self.peer_fin
        if received_fin or self.delivered - self.last_ack >= ack_every(self.W):
            self._ack_now()
        elif self._ack_handle is None:
            import asyncio

            self._ack_handle = asyncio.get_running_loop().call_later(ACK_DELAY, self._ack_now)
        self._check_done()

    def mark_delivered_to(self, total: int) -> None:
        """Build 4: delivered becomes max(delivered, total), for a writer thread that counts every byte it handed on
        (idempotent: rdv_proxy calls it from the thread's callback and, before each upload write, from its counter)."""
        if total > self.delivered:
            self.mark_delivered(total - self.delivered)

    async def wait_done(self, timeout: float | None = None) -> None:
        import asyncio

        await asyncio.wait_for(self._until(lambda: self.done, raise_error=True), timeout)

    def _release_timer(self) -> None:
        if self._timer_held:
            self._timer_held = False
            _fine_timer_release()

    async def aclose(self) -> None:
        """Stop everything; an unfinished session ends with 4004 (the relay tells the peer at once)."""
        import asyncio

        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._release_timer()
        if self._ack_handle:
            self._ack_handle.cancel()
        if self.conn is not None and not self.done:
            try:
                self.conn.ctl("x.abort")  # the relay ends the session at once and tells the peer (4004)
                await asyncio.wait_for(self.conn.close(CODE_ABANDON, "endpoint gave up"), 5)
            except Exception:  # noqa: BLE001
                self.conn.abort()

    # ---------------------------------------------------------- internals

    def _kick(self) -> None:
        self._ev.set()

    async def _until(self, pred, raise_error: bool = True) -> None:
        while not pred():
            if self.error and raise_error:
                raise self.error
            self._ev.clear()
            await self._ev.wait()

    def _fail(self, exc: BaseException) -> None:
        """End the session with an error (also from another thread via call_soon_threadsafe). It never redials:
        the supervisor stops as soon as it sees the error. The leg is closed with 4004 so the peer learns at once."""
        if self.error is None and not self.done:
            self.error = exc if isinstance(exc, SessionLost) else SessionLost(f"{type(exc).__name__}: {exc}")
            if self.error is not exc:
                self.error.__cause__ = exc
            self.inq.put_nowait(None)
            conn = self.conn
            if conn is not None:
                import asyncio

                async def give_up():
                    try:
                        conn.ctl("x.abort")  # the relay acts on it at once (a close frame reaches it ~10 s later)
                        await asyncio.wait_for(conn.close(CODE_ABANDON, "endpoint gave up"), 2)
                    except BaseException:  # noqa: BLE001
                        pass
                    conn.abort()

                try:
                    self._tasks.append(asyncio.get_running_loop().create_task(give_up()))
                except RuntimeError:
                    conn.abort()
        self._kick()

    def _ack_now(self) -> None:
        self._ack_handle and self._ack_handle.cancel()
        self._ack_handle = None
        if self.conn is not None and self.delivered > self.last_ack:
            self.conn.ctl(f"x.ack:{self.delivered}")
            self.last_ack = self.delivered
            self._last_ack_t = time.monotonic()

    def _frame_cap(self) -> int:
        """Half a second of the observed (acked) throughput, FRAME_MIN to frame: a slow link still completes a frame
        (and gets its ack) well inside the watchdog, a fast one gets 1 MiB frames."""
        return min(max(int(self.rate / 2), self.frame_min), self.frame)

    def _note_ack(self, prev: int) -> None:
        now = time.monotonic()
        if self._rate_t is None:
            self._rate_t, self._rate_b = now, prev
        el = now - self._rate_t
        if el < 0.1:
            return
        inst = (self.acked - self._rate_b) / el
        self.rate = inst if inst > self.rate else 0.7 * self.rate + 0.3 * inst
        self._rate_t, self._rate_b = now, self.acked

    def _finished(self) -> bool:
        """Our fin is acked and the peer's fin is delivered: nothing of either stream is outstanding here."""
        return (
            self.fin_total is not None
            and self.acked >= self.fin_total
            and self.peer_fin is not None
            and self.delivered >= self.peer_fin
        )

    def _set_done(self) -> None:
        self.done = True
        self._kick()

    def _check_done(self) -> None:
        """Close with 1000 once finished. The session ends only when that close completes, the peer closes 1000,
        or the relay no longer knows the session: until then a cut leg is still resumed, because the peer may
        still need our last ack."""
        if self.done or self.error:
            return
        if self.remote_done:
            if self.peer_fin is not None and self.delivered >= self.peer_fin:
                self._set_done()
            return
        if self._finished() and self.conn is not None and self.closing is not self.conn:
            import asyncio

            self.closing = self.conn
            self._tasks.append(asyncio.create_task(self.conn.close(1000, "done")))

    def _rewind(self, n: int) -> None:
        if not self.ring.base <= n <= self.ring.end:
            raise SessionLost(f"resume offset {n} outside the replay ring [{self.ring.base}, {self.ring.end}]")
        self.ring.trim(n)
        self.acked = max(self.acked, n)
        self.sent = n
        self._flush_to = self.ring.end  # build 3: the replay backlog goes out without coalescing waits
        self._co_deadline = None
        self.gen += 1
        self.fin_sent = False
        self.flowing = True
        self.waiting_rx = False
        self._kick()
        self._check_done()

    def _on_data(self, m) -> None:
        if self.await_rx:
            raise SessionLost("peer data before its x.rx after a resume")
        start = self.roff
        self.roff += len(m)
        if start > self.rx:
            raise SessionLost(f"data at offset {start} but only {self.rx} received")
        self.last_data_t = time.monotonic()
        self.stats["frames_in"] += 1
        if self.roff <= self.rx:
            self.stats["dup_bytes"] += len(m)  # a retransmission of bytes already accepted
            return
        if self.peer_fin is not None:
            raise SessionLost("data after the peer's fin")
        if start < self.rx:
            self.stats["dup_bytes"] += self.rx - start
            m = m[self.rx - start :]
        self.rx += len(m)
        self.inq.put_nowait(bytes(m))

    def _on_text(self, conn, m: str) -> None:
        if self.trace and not m.startswith("x.ack:") and m != "pong":
            shown = "sid:\u2026" if m.startswith("sid:") else m
            self.log(f"recv {shown} (sent={self.sent} acked={self.acked} rx={self.rx} delivered={self.delivered})")
        if m.startswith("x.ack:"):
            n = int(m[6:])
            if n > self.acked:
                prev = self.acked
                self.acked = n
                # Never trim above `sent`: after a rewind to the peer's delivered count, an ack in flight may
                # already cover bytes we are about to re-send; the peer drops them as duplicates, and our offsets
                # must stay in step with its count of the stream.
                self.ring.trim(min(n, self.sent))
                self._note_ack(prev)
                self._kick()
                self._check_done()
        elif m.startswith("x.fin:"):
            t = int(m[6:])
            if self.peer_fin is None:
                if t != self.rx:
                    raise SessionLost(f"fin at {t} but {self.rx} bytes received")
                self.peer_fin = t
                self.inq.put_nowait(None)
                if self.delivered >= t:
                    self._ack_now()
                    self._check_done()
        elif m.startswith("x.rx:"):
            n = int(m[5:])
            self.await_rx = False  # the offsets are exchanged: peer data may follow
            if self.waiting_rx:
                self._rewind(n)
        elif m == "hold":
            self.flowing = False
        elif m.startswith("resume:"):
            self._rewind(int(m[7:]))
            if not self.await_rx:
                self.roff = self.delivered  # a survivor: the peer re-sends from what we delivered (dupes dropped)
            conn.ctl(f"x.rx:{self.roff}")  # before any retransmitted byte: the relay forwards ours only after it
            self.await_rx = False  # offsets exchanged: the peer's next byte is at roff
        elif m == "resumed":
            self.waiting_rx = True
            self.flowing = False
        elif m.startswith("park:"):
            self.park_s = int(m[5:]) / 1000
        elif m.startswith("sid:"):
            if m[4:] != self.sid:
                raise SessionLost("resumed into another session")
        elif m == "x.abort":
            raise SessionLost("the peer gave up (x.abort)")
        # "win:", "pong" and anything else: nothing to do

    async def _read(self, conn):
        try:
            while True:
                m = await conn.recv()
                self.last_rx_t = time.monotonic()
                if self.error:
                    return 1006, ""
                if isinstance(m, str):
                    self._on_text(conn, m)
                else:
                    self._on_data(m)
        except Closed as e:
            if e.code != 1000:
                self.last_cut_cause = f"{e.code}: {cause_of(e) or e}"
            return e.code, getattr(e, "reason", "") or ""
        except OSError as e:
            self.last_cut_cause = redact(f"1006: {type(e).__name__}: {e}")[:160]
            return 1006, ""

    async def _run(self) -> None:
        import asyncio

        try:
            while True:
                conn = self.conn
                code, reason = await self._read(conn)
                self.stats["close_codes"].append(code)
                if self.done or self.error:
                    return  # ended meanwhile (or _fail from outside): never redial
                if code == 1000 and self.closing is conn:
                    self.conn = None
                    self._set_done()  # our clean close completed
                    return
                if code == 1000:
                    self._peer_ended_clean()
                    return
                if code == CODE_IDLE:
                    self.conn = None
                    self.idle_end = True  # reaped idle by the relay: a final, normal end
                    self.inq.put_nowait(None)
                    self._set_done()
                    return
                final = final_close(code, reason)
                if final:
                    self.conn = None
                    if self._finished():
                        self._set_done()
                        return
                    raise SessionLost(final)
                self.stats["cuts"] += 1
                self.log(f"leg cut ({code}, {self.last_cut_cause}); resuming at delivered={self.delivered}")
                self.conn = None
                self.flowing = False
                self.waiting_rx = False
                self.rate = max(self.rate / 4, 2.0 * self.frame_min)
                if self.cut_t is None:
                    self.cut_t = time.monotonic()
                self._kick()
                try:
                    conn, rx = await self._redial()
                except _PeerDone:
                    self._peer_ended_clean()
                    return
                except SessionLost:
                    if self._finished():  # the peer finished and left; nothing of ours is outstanding
                        self._set_done()
                        return
                    raise
                if self.error or self.done:
                    conn.abort()
                    return
                self.conn = conn
                self.roff = rx  # the peer re-sends from the offset this dial reported
                self.await_rx = True  # and nothing of it is accepted before its x.rx
                self.cut_t = None  # the relay restarted its deadline (or holds the session)
                self.last_rx_t = time.monotonic()
                self.stats["resumes"] += 1
                self._kick()
        except asyncio.CancelledError:
            raise
        except BaseException as e:  # noqa: BLE001
            self._fail(e)
        finally:
            self._release_timer()  # build 4 (m5): the session is over (done, error or stopped)

    def _peer_ended_clean(self) -> None:
        """The peer closed 1000 (or a resume got 410). It does so only after our fin was delivered to it and its own
        fin was acked by us, that is after we had accepted its whole stream (acks carry delivered bytes, so rx is
        its total). An x.fin or our last ack lost in a cut changes nothing: infer them. Only a peer that ends before
        our own stream ended is an error."""
        self.conn = None
        if self.fin_total is None:
            if not self.target_gone_ok:
                raise SessionLost("the peer ended the session before both streams finished")
            # Build 3: a ws-dial ends this way only after its target (sshd) has gone, its own stream ended and we
            # delivered all of it (its fin acked), so rx is its whole stream; ours has nowhere to go any more.
            self.target_gone = True
            self.stats["target_gone_end"] += 1
            self.log(f"peer ended cleanly with our stream open (its target is gone); delivered={self.delivered}")
            self.fin_total = self.sent  # nothing more of ours is sent; the bytes still buffered are moot
        if self.peer_fin is None:
            self.peer_fin = self.rx
            self.inq.put_nowait(None)
        self.acked = max(self.acked, self.fin_total)
        self.remote_done = True
        self._check_done()

    async def _redial(self):
        import asyncio

        i = 0
        while True:
            err = None
            rx = self.delivered
            try:
                return await self._dial((self.sid, rx)), rx
            except Refused as e:
                self.stats["refusals"] += 1
                if e.status == 410:
                    raise _PeerDone() from e
                if e.status in (400, 403, 404):
                    raise SessionLost(f"resume refused {e.status}") from e
                err = e
            except (TimeoutError, OSError, Closed) as e:
                err = e
            except Exception as e:  # noqa: BLE001  (websockets handshake errors)
                err = e
            if self.error:
                raise self.error
            delay = BACKOFF[min(i, len(BACKOFF) - 1)]
            i += 1
            if time.monotonic() - self.cut_t + delay > self.park_s + PARK_SLACK:
                raise SessionLost("resume failed until the park deadline") from err
            self.log(f"resume dial failed ({redact(str(err))[:80]}); retry in {delay}s")
            await asyncio.sleep(delay)

    async def _sender(self) -> None:
        def ready():
            if self.done or self.error:
                return True
            if not (self.flowing and self.conn is not None):
                return False
            return self.sent < self.ring.end or (
                self.fin_total is not None and not self.fin_sent and self.sent >= self.fin_total
            )

        while True:
            await self._until(ready, raise_error=False)
            if self.done or self.error:
                return
            conn, gen = self.conn, self.gen
            if self.sent < self.ring.end:
                idle = self._idle_link()  # build 4: this frame starts a burst on an idle upload link
                if self.coalesce and await self._coalesce_wait(conn, gen):
                    continue  # held, cut, rewound or ended while gathering: decide again
                self._co_deadline = None
                try:
                    chunk = self.ring.read(self.sent, self._frame_cap())
                except ValueError as e:  # an offset bug must end the session loudly, never stall it silently
                    self._fail(SessionLost(f"sender: {e}"))
                    return
                if idle and self._piggyback_due():
                    self.stats["piggyback_acks"] += 1
                    self._ack_now()  # build 4 (C1): the ack leaves just before our bytes, on the same connection
                self._last_data_out = time.monotonic()
                try:
                    await conn.send(chunk)
                except Exception:  # noqa: BLE001  (the reader sees the cut; wait for the next leg or a rewind)
                    await self._until(
                        lambda conn=conn, gen=gen: self.done or self.error or self.conn is not conn or self.gen != gen,
                        raise_error=False,
                    )
                    continue
                if gen == self.gen and conn is self.conn:
                    self.sent += len(chunk)
                    self.stats["frames_out"] += 1
                    self.stats["bytes_out"] += len(chunk)
            else:
                conn.ctl(f"x.fin:{self.fin_total}")
                self.fin_sent = True

    def _coalesce_target(self) -> int:
        return min(COALESCE_MAX, self._frame_cap())

    def _idle_link(self) -> bool:
        """Build 4: no data frame left for COALESCE_WAIT (or ever): the next write starts a burst."""
        return time.monotonic() - self._last_data_out >= COALESCE_WAIT

    def _piggyback_due(self) -> bool:
        """Build 4 (C1): an ack is pending, and either it is small or the last ack is PIGGY_GAP old (so a download's
        window adjusts do not each carry one)."""
        if not self.piggyback or self.conn is None:
            return False
        unacked = self.delivered - self.last_ack
        return unacked > 0 and (unacked <= PIGGY_SMALL or time.monotonic() - self._last_ack_t >= PIGGY_GAP)

    def _flush_now(self) -> bool:
        """Send what is buffered without waiting: a frame's worth is there, the stream ended, the writer would block
        on the window (or the ring cannot take a frame's worth more), or this is a rewind's replay backlog. Build 4:
        also the first write on an idle link (m1; RDV_COALESCE_IDLE=0 restores build 3)."""
        avail = self.ring.end - self.sent
        target = self._coalesce_target()
        if self.coalesce_idle and self._co_deadline is None and self._idle_link():
            self.stats["idle_sends"] += 1
            return True
        return (
            avail >= target
            or self.fin_total is not None
            or self._send_blocked
            or self.ring.free() < target - avail
            or self.sent < self._flush_to
        )

    async def _coalesce_wait(self, conn, gen) -> bool:
        """Build 3: gather small writes for at most COALESCE_WAIT (from the first wait for this frame). Returns True
        when the leg's state changed meanwhile (the caller re-checks), False to send now."""
        import asyncio

        loop = asyncio.get_running_loop()
        while not self._flush_now():
            if self.done or self.error or not self.flowing or self.conn is not conn or self.gen != gen:
                return True
            now = loop.time()
            if self._co_deadline is None:
                self._co_deadline = now + COALESCE_WAIT
                self.stats["coalesce_waits"] += 1
            left = self._co_deadline - now
            if left <= 0:
                return False
            self._ev.clear()
            try:
                await asyncio.wait_for(self._ev.wait(), left)
            except TimeoutError:
                pass
        return self.done or self.error or not self.flowing or self.conn is not conn or self.gen != gen

    def _active(self, now: float) -> bool:
        return self.sent > self.acked or (now - self.last_data_t < ACTIVE_RX and self.peer_fin is None)

    async def _watchdog(self) -> None:
        import asyncio

        ref = time.monotonic()  # silence counts only while active: from the later of the last frame and activation
        while not (self.done or self.error):
            await asyncio.sleep(0.25)
            conn = self.conn
            now = time.monotonic()
            if conn is None or not self._active(now):
                ref = now
                continue
            # Silence: no frame, no byte received (a large frame may be arriving), no byte leaving our buffer.
            prog = getattr(conn, "progress", None)
            heard = max(self.last_rx_t, ref, prog(now) if prog else 0.0)
            silent = now - heard
            if silent >= WD_ABORT:
                self.stats["watchdog_aborts"] += 1
                self.log(f"watchdog: silent {silent:.1f}s while active; aborting the leg")
                conn.abort()
                self.last_rx_t = now
            elif silent >= WD_PING and self.ping_t < heard:
                self.stats["watchdog_pings"] += 1
                conn.ctl("ping")
                self.ping_t = now

    async def _heartbeat(self) -> None:
        import asyncio

        if os.environ.get("RDV_HB") == "0":
            return
        while not (self.done or self.error):
            await asyncio.sleep(HEARTBEAT)
            if self.conn is not None:
                self.conn.ctl("ping")

    async def _chaos(self) -> None:
        import asyncio

        while not (self.done or self.error):
            await asyncio.sleep(self.chaos_every * random.uniform(0.5, 1.5))
            conn = self.conn
            if conn is not None and self.flowing and self._active(time.monotonic()):
                self.stats["chaos_aborts"] += 1
                self.log("chaos: aborting the leg")
                conn.abort()
