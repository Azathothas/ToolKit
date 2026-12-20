# SPDX-License-Identifier: 0BSD
"""Drive the real room consumers with a `room_cases` case (not a test module).

The delegation manager, a project session, HTTP Messages and the dots coordinator each run the case
against one synthetic room: the real backend reader over scripted GET pages, the real WebSocket frame
parser and live watcher over a scripted socket, real keyed receipts on disk. Only public consumer APIs
that 0.1.16 also has are used, so the same driver compares releases. Each run returns the same
categories as `room_cases.expect`.
"""

from __future__ import annotations

import collections
import json
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import room_cases as rc

from dot_bridge import dots_workers, fileio, sessions, ws
from dot_bridge.backend import DotsBackendClient, request_id_for_token
from dot_bridge.delegate import DelegationManager
from dot_bridge.errors import BackendError, BridgeError

DOT = {"id": "dot-1", "display_name": rc.DOT_NAME}
DAILY = rc.DAILY
UNCERTAIN = "room_outcome_uncertain"
UNCERTAIN_MESSAGE = "The room returned contradictory notices for this turn. Read the room before retrying."
TIMING = ws.TurnTiming(
    quiet_seconds=0.05, final_grace=0.0, initial_poll_interval=0.02, max_poll_interval=0.05, live_ready_timeout=0.5
)


class Socket:
    """A scripted Celsius stream. `settled()` waits until every queued event was applied by the reader.

    The stream wakes on a new event or on its reader's stop, never on a timer, so a case costs no
    platform timer granularity.
    """

    def __init__(self) -> None:
        self._q: collections.deque[ws.PushEvent] = collections.deque()
        self._cond = threading.Condition()
        self._idle = False
        self.barrier_error: str | None = None
        self._rev = 0

    def put(self, *events: ws.PushEvent) -> None:
        with self._cond:
            self._q.extend(events)
            self._idle = False
            self._cond.notify_all()

    def stream_events(self, *, cancel_event: threading.Event | None = None, **_: Any):
        stop = cancel_event or threading.Event()
        setter = stop.set

        def wake() -> None:
            setter()
            with self._cond:
                self._cond.notify_all()

        stop.set = wake  # type: ignore[method-assign]
        while True:
            with self._cond:
                while not self._q and not stop.is_set():
                    # The reader asked for more: everything yielded before has been applied.
                    self._idle = True
                    self._cond.notify_all()
                    self._cond.wait(1.0)
                if stop.is_set():
                    return
                item = self._q.popleft()
            yield item

    def settled(self, timeout: float = 2.0) -> None:
        with self._cond:
            if not self._cond.wait_for(lambda: self._idle and not self._q, timeout):
                self.barrier_error = (
                    f"Reader did not settle within {timeout}s: pending={len(self._q)}, idle={self._idle}"
                )
                raise AssertionError(self.barrier_error)

    def ready(self) -> None:
        self.put(ws.PushEvent(f"calpico-room-live:{rc.ROOM}", ws.EV_LIVE_READY, rc.ROOM, {}, subscription_id="sub-1"))

    def live(self, turn: str, status: str, active: bool) -> None:
        self._rev += 1
        thread = {"thread_id": "th", "turn_id": turn, "turn_status": status, "is_active": active}
        self.put(
            ws.PushEvent(
                f"calpico-room-live:{rc.ROOM}",
                ws.EV_LIVE_STATE,
                rc.ROOM,
                {},
                threads=(thread,),
                subscription_id="sub-1",
                revision=self._rev,
            )
        )


def frame_events(frame: list[dict[str, Any]]) -> list[ws.PushEvent]:
    return ws.parse_ws_frames(json.dumps(frame))


class Room:
    """One synthetic room for a case: our post, the case rows, scripted pages, failures and cancellation."""

    def __init__(self, home: Path, case: dict[str, Any], consumer: str) -> None:
        self.auth = SimpleNamespace(
            codex_home=home, read=lambda **_: SimpleNamespace(access_token="tok", account_id="acct")
        )
        self.user_agent = "test"
        self.case = case
        self.consumer = consumer
        self.rows: list[dict[str, Any]] = [dict(r) for r in case["rows"]]
        self.visible = consumer != "dots"
        self.report = "report"
        self.posted = False
        self.request_id: str | None = None
        self.posts = 0
        self.sock: Socket | None = None
        self.step: dict[str, Any] = {"fail": None, "cancel": False}
        self.cancel_event: threading.Event | None = None
        self.cancel_manager: Any = None
        self.nonempty = 0
        self.turns = 0
        self._lock = threading.Lock()
        self.read_all_after = DotsBackendClient.read_all_after.__get__(self)

    # --- the backend surface the consumers use -------------------------------------------------------
    def resolve_dot(self, name: Any = None, **_: Any) -> tuple[dict[str, Any], str]:
        return DOT, rc.ROOM

    def get_room_authors(self, *_: Any, **__: Any) -> dict[str, str]:
        return {"u-dot": rc.DOT_NAME, "u-me": "me"}

    def _after(self, cursor: str) -> list[dict[str, Any]]:
        if not (self.posted and self.visible):
            return []
        rows = rc.render(self.rows, self.report)
        if cursor == rc.POST:
            return rows
        ids = [r.get("id") for r in rows]
        return rows[ids.index(cursor) + 1 :] if cursor in ids else []

    def _new_turn(self) -> None:
        if self.sock is not None:
            self.turns += 1
            self.sock.live(f"turn-{self.turns}", "completed", False)
            self.sock.settled()

    def send_message(self, text: str, *, dot_name: Any = None, idempotency_token: str | None = None, **_: Any):
        self.posts += 1
        self.posted = True
        self.request_id = request_id_for_token(idempotency_token or "x")
        if self.consumer == "dots":
            task = json.loads(text.splitlines()[-1])
            worker = {"name": "a", "answer": "ok", "status": "completed"}
            self.report = json.dumps({"run": task["run"], "workers": [worker]})
        elif self.sock is not None:
            for frame in self.case["frames"]:
                self.sock.put(*frame_events(frame))
            self._new_turn()
        return {"message_id": rc.POST, "request_id": self.request_id}

    def find_message_by_request_id(self, room_id: str, request_id: str) -> dict[str, Any] | None:
        if not (self.posted and request_id == self.request_id):
            return None
        if self.sock is not None:
            # A retry's own pushes arrive while it looks up its post, before its turn completes.
            for frame in self.step.get("frames", []):
                self.sock.put(*frame_events(frame))
        self._new_turn()
        return {"id": rc.POST, "request_id": request_id}

    def read_messages_raw(self, room_id: str, limit: int = 20, after: str | None = None, **_: Any) -> dict[str, Any]:
        cursor, index = str(after), 0
        if cursor.startswith(rc.PAGE_TOKEN):
            cursor, _, page = cursor[len(rc.PAGE_TOKEN) :].rpartition("|")
            index = int(page)
        rows = self._after(cursor)
        got = rc.pages(rows, self.case["page"], self.case["overlap"])
        if index == 0:
            with self._lock:
                self.nonempty += bool(rows)
                self.first = bool(rows) and self.nonempty == 1
            if self.first and self.step.get("cancel"):
                if self.cancel_event is not None:
                    self.cancel_event.set()
                if self.cancel_manager is not None:
                    # Cancel the delegation itself, as the first step of DelegationManager.cancel does. The
                    # public call then waits for the run, which is this read, so it cannot be used here.
                    for rec in list(self.cancel_manager._records.values()):
                        rec.cancel_event.set()
        fail = self.step.get("fail")
        if self.first and fail and index == fail[0] and fail[0] < len(got):
            raise BackendError("history unavailable", status_code=fail[1])
        out: dict[str, Any] = {"items": got[index] if index < len(got) else []}
        if index + 1 < len(got):
            out["next_cursor"] = f"{rc.PAGE_TOKEN}{cursor}|{index + 1}"
        return out

    def begin_step(self, step: dict[str, Any], sock: Socket | None) -> None:
        self.step, self.sock, self.nonempty, self.first = step, sock, 0, False
        self.cancel_event = self.cancel_manager = None


# --- categories ----------------------------------------------------------------------------------------------


def _manager_result(r: dict[str, Any]) -> tuple[str, ...]:
    status, code = r.get("status"), r.get("error_code")
    if status == "completed" and r.get("complete") is not False:
        return ("completed", str(r.get("text") or ""))
    if status == "cancelled":
        return ("cancelled",)
    if DAILY in (code, r.get("server_notice")):
        return ("daily",)
    if code == UNCERTAIN:
        return ("uncertain",)
    return ("failed",)


def _http_text(data: dict[str, Any]) -> str:
    """The reply text of a Messages or Responses body."""
    if isinstance(data.get("content"), list):
        return "".join(b.get("text", "") for b in data["content"] if isinstance(b, dict))
    parts = []
    for item in data.get("output") or []:
        for block in item.get("content") or [] if isinstance(item, dict) else []:
            if isinstance(block, dict) and block.get("type") == "output_text":
                parts.append(block.get("text", ""))
    return "".join(parts)


def _error_result(exc: BaseException) -> tuple[str, ...]:
    code = getattr(exc, "code", None)
    return ("daily",) if code == DAILY else ("uncertain",) if code == UNCERTAIN else ("failed",)


# Analytics are not part of a room verdict: a ledger without a home records nothing and keeps no clocks.
LEDGER = SimpleNamespace(codex_home=None, record_turn=lambda **_: None, record=lambda *_, **__: None)


class LocalLock:
    """An in-process stand-in for filelock.FileLock: one re-entrant lock per path, same timeouts."""

    _locks: dict[str, threading.RLock] = {}
    _guard = threading.Lock()

    def __init__(self, path: Any, timeout: float = -1, **_: Any) -> None:
        self.path, self.timeout, self.held = str(path), timeout, 0
        with self._guard:
            self.lock = self._locks.setdefault(self.path, threading.RLock())

    def acquire(self, timeout: float | None = None, **_: Any) -> LocalLock:
        from filelock import Timeout

        wait = self.timeout if timeout is None else timeout
        if not self.lock.acquire(timeout=-1 if wait is None or wait < 0 else wait):
            raise Timeout(self.path)
        self.held += 1
        return self

    def release(self, force: bool = False) -> None:
        self.held -= 1
        self.lock.release()

    @property
    def is_locked(self) -> bool:
        return self.held > 0

    def __enter__(self) -> LocalLock:
        return self.acquire()

    def __exit__(self, *_: Any) -> None:
        self.release()


def fast_disk() -> Any:
    """Platform shortcuts for the generated cases, which run in one process. Receipts are still written
    and read; only what no verdict depends on is replaced: fsync (crash durability), owner-only ACLs
    (file permissions), cross-process file locks (an in-process lock per path keeps the same mutual
    exclusion), the cross-process room gate, and re-creating a private folder that already exists. The
    rest of the suite exercises all of them. Returns the restore function."""
    import os

    from dot_bridge import analytics, delegate

    made: set[str] = set()
    ensure = analytics._ensure_private_dir

    def ensure_once(path: Any) -> Any:
        if str(path) not in made:
            made.add(str(path))
            return ensure(path)
        return None

    class Gate:
        def close(self) -> None:
            pass

    patches = [
        (os, "fsync", lambda _fd: None),
        (fileio, "_windows_owner_only", lambda _path, **_: None),
        (delegate, "FileLock", LocalLock),
        (sessions, "FileLock", LocalLock),
        (dots_workers, "FileLock", LocalLock),
        (delegate, "_shared_room_gate", lambda _path: Gate()),
        (analytics, "_ensure_private_dir", ensure_once),
        (delegate, "_ensure_private_dir", ensure_once),
        (sessions, "_ensure_private_dir", ensure_once),
    ]
    saved = [(owner, name, getattr(owner, name)) for owner, name, _ in patches if hasattr(owner, name)]
    for owner, name, value in patches:
        if hasattr(owner, name):
            setattr(owner, name, value)

    def restore() -> None:
        for owner, name, value in saved:
            setattr(owner, name, value)

    return restore


class Drivers:
    """Runs cases through the consumers. One HTTP gateway is shared by every Messages case."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.harness: Any = None
        self.http: Any = None
        self.n = 0
        self.last_notices: list[str] | None = None

    def close(self) -> None:
        if self.http is not None:
            self.http.close()
            self.http = None
        if self.harness is not None:
            self.harness.stop()
            self.harness = None

    def _home(self) -> Path:
        # One profile home per driver: its folders and lock files stay, and every piece of state a case
        # can leave behind (receipts, abandoned turns, project sessions) is removed after the case.
        home = self.root / "home"
        home.mkdir(parents=True, exist_ok=True)
        return home

    @staticmethod
    def _clean(home: Path) -> None:
        state = home / ".dot_bridge"
        for name in ("room-replies.json", "room-replies.good.json", "room-abandoned.json", "sessions.json"):
            (state / name).unlink(missing_ok=True)
        shutil.rmtree(state / "room-replies", ignore_errors=True)

    def run(self, case: dict[str, Any], consumer: str) -> list[tuple[str, ...]]:
        self.n += 1
        home = self._home()
        try:
            if consumer == "dots":
                return [self._dots(home, case)]
            return self._turns(home, case, consumer)
        finally:
            self._clean(home)

    # --- delegation manager, project sessions, HTTP Messages ---------------------------------------------
    def _turns(self, home: Path, case: dict[str, Any], consumer: str) -> list[tuple[str, ...]]:
        room = Room(home, case, consumer)
        managers: dict[int, Any] = {}
        results: list[tuple[str, ...]] = []
        self.last_notices = None
        key = f"key-{case['id']}" if case["keyed"] else None
        for step in case["steps"]:
            if "mutate" in step:
                ops = step["mutate"]
                room.rows = rc.apply_mutations(room.rows, [o for o in ops if o[0] != "corrupt"], case["rows"])
                if any(o[0] == "corrupt" for o in ops):
                    for shard in (home / ".dot_bridge" / "room-replies").glob("*.json"):
                        shard.write_text("{", encoding="utf-8")
                continue
            sock = Socket()
            sock.ready()
            room.turns += 1
            sock.live(f"turn-{room.turns}", "completed", False)
            room.begin_step(step, sock)
            if step["run"] not in managers:
                managers[step["run"]] = self._consumer(room, consumer)
            target = managers[step["run"]]
            target.ws_client = sock
            try:
                results.append(self._invoke(home, room, target, consumer, key))
            finally:
                # Managers and gateways can translate a backend exception into an ordinary failed result.
                if sock.barrier_error:
                    raise AssertionError(f"{consumer} {case['id']}: {sock.barrier_error}")
        return results

    def _consumer(self, room: Room, consumer: str) -> Any:
        if consumer in ("project", "project-http"):
            p = sessions.ProjectSessionManager(room, Mock(), ws_client=None, ledger=LEDGER)
            p.model_resolver = Mock()
            p.model_resolver.resolve.return_value = ("model", "low", None)
            p.model_resolver.get_catalog.return_value = []
            p.room_timing = TIMING
            return p
        return DelegationManager(room, Mock(), ws_client=None, room_timing=TIMING, ledger=LEDGER)  # type: ignore[arg-type]

    def _invoke(self, home: Path, room: Room, target: Any, consumer: str, key: str | None) -> tuple[str, ...]:
        if consumer == "delegate":
            room.cancel_manager = target
            try:
                r = target.delegate("ping", mode="room", timeout=4, idempotency_key=key)
                if r.get("status") in ("queued", "running"):
                    r = target.status(r["id"], wait=True, timeout=30)
            except BridgeError as exc:
                return _error_result(exc)
            self.last_notices = r.get("server_notices")
            return _manager_result(r)
        if consumer == "project":
            room.cancel_event = threading.Event()
            try:
                r = target.run(
                    "project",
                    "ping",
                    plane="room",
                    dot=rc.DOT_NAME,
                    timeout=4,
                    idempotency_key=key,
                    cancel_event=room.cancel_event,
                )
            except BridgeError as exc:
                return _error_result(exc)
            return _manager_result(r)
        return self._http(room, target, key, consumer)

    def _http(self, room: Room, target: Any, key: str | None, consumer: str) -> tuple[str, ...]:
        """One request to the gateway: Messages or Responses on the manager, or project Responses."""
        import httpx
        from provider_harness import CATALOG, TOKEN, Harness

        if self.harness is None:
            gateway = self.root / "gateway"
            gateway.mkdir(parents=True, exist_ok=True)
            # The gateway's own request rate limit is not under test: thousands of cases share one token.
            self.harness = Harness(gateway, force_plane="room", log_file=None, rate_limit_per_min=10**9)
            # One client for every request: a new client per request reloads the CA bundle.
            self.http = httpx.Client(base_url=self.harness.base, timeout=15.0)
        headers = {"Authorization": f"Bearer {TOKEN}", **({"Idempotency-Key": key} if key else {})}
        if consumer == "project-http":
            running = target.run

            def run(*args: Any, **kwargs: Any) -> dict[str, Any]:
                # The route's own cancellation event reaches the session directly.
                room.cancel_event = kwargs.get("cancel_event")
                return running(*args, **kwargs)

            target.run = run
            self.harness.bundle.sessions = target
            path, body = "/v1/responses", {"model": CATALOG[0]["slug"], "input": "hi", "project_id": "project"}
        else:
            room.cancel_manager = target
            self.harness.bundle.delegates = target
            if consumer == "responses":
                path, body = "/v1/responses", {"model": CATALOG[0]["slug"], "input": "hi"}
            else:
                path = "/v1/messages"
                body = {"model": CATALOG[0]["slug"], "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
                headers["anthropic-version"] = "2023-06-01"
        try:
            r = self.http.post(path, json=body, headers=headers)
        finally:
            if consumer == "project-http":
                target.run = running
        data = r.json() if r.content else {}
        if r.status_code == 200:
            return ("completed", _http_text(data))
        err = data.get("error") or {}
        if r.status_code == 429 and err.get("type") == "rate_limit_error" and err.get("source") == "server_notice":
            return ("daily",)
        if r.status_code == 499:
            return ("cancelled",)
        # Messages errors carry no code; Responses errors must carry the typed one.
        if r.status_code >= 500 and err.get("message") == UNCERTAIN_MESSAGE and err.get("code") in (None, UNCERTAIN):
            return ("uncertain",)
        self.last_http = (r.status_code, err)
        return ("failed",)

    # --- dots coordinator, on a virtual clock ------------------------------------------------------------
    def _dots(self, home: Path, case: dict[str, Any]) -> tuple[str, ...]:
        room = Room(home, case, "dots")
        step = case["steps"][0]
        clock = VirtualClock()
        stop = VirtualEvent(clock)
        room.begin_step(step, None)
        room.cancel_event = stop
        streams = [0]

        def stream_events(**_: Any):
            streams[0] += 1
            if streams[0] > 1 or not room.posted:
                return
            for frame in case["frames"]:
                yield from frame_events(frame)
            room.visible = True
            yield ws.PushEvent(ws.TOPIC_MESSAGING, ws.EV_MESSAGE_ADD, rc.ROOM, {})

        sock = SimpleNamespace(stream_events=stream_events)
        # A long virtual turn budget (three waits): the coordinator reads until a report or its fixed point.
        row = dict(helpers=["a"], turn=1, id="alpha", model="model", effort="low", timeout=3, turn_timeout_s=60)
        restore = install_clocks() if ws.time is not CLOCKS else None
        CLOCKS.local.clock = clock
        try:
            answer = dots_workers.run_dots(
                SimpleNamespace(backend=room, ws=sock), home, row, "work", [], stop, lambda *_: None
            )
        except BridgeError as exc:
            return _error_result(exc)
        except Exception as exc:  # concurrent.futures.CancelledError and friends
            return ("cancelled",) if type(exc).__name__ == "CancelledError" else ("failed",)
        finally:
            CLOCKS.local.clock = None
            if restore is not None:
                restore()
        return ("completed", answer[0])


class _Clocks:
    """Replaces `time` in ws and dots_workers: a thread with a virtual clock sees it, others see real time."""

    local = threading.local()

    def monotonic(self) -> float:
        clock = getattr(self.local, "clock", None)
        return clock.now if clock is not None else time.monotonic()

    def sleep(self, seconds: float) -> None:
        clock = getattr(self.local, "clock", None)
        if clock is None:
            time.sleep(seconds)
        else:
            clock.now += max(0.0, seconds)

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


CLOCKS = _Clocks()


def install_clocks() -> Any:
    """Route ws and dots_workers time through CLOCKS; returns the restore function."""
    saved = dots_workers.time, ws.time
    dots_workers.time = ws.time = CLOCKS  # type: ignore[assignment]

    def restore() -> None:
        dots_workers.time, ws.time = saved

    return restore


class VirtualClock:
    """A stand-in for the `time` module: monotonic time advances only when something waits."""

    def __init__(self) -> None:
        self.now = time.monotonic()

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


class VirtualEvent(threading.Event):
    def __init__(self, clock: VirtualClock) -> None:
        super().__init__()
        self.clock = clock

    def wait(self, timeout: float | None = None) -> bool:
        if not self.is_set() and timeout:
            self.clock.now += timeout
        return self.is_set()


def run_many(
    cases: list[dict[str, Any]], consumers: tuple[str, ...], root: Path, workers: int = 8
) -> list[tuple[dict[str, Any], dict[str, list[tuple[str, ...]]], dict[str, Any]]]:
    """Run every case through `consumers` on `workers` threads, each with its own drivers and gateway.

    Returns (case, {consumer: outcomes}, extras) in case order; extras holds the delegation manager's
    notice codes for single runs.
    """
    import concurrent.futures

    local = threading.local()
    made: list[Drivers] = []
    lock = threading.Lock()

    def drivers() -> Drivers:
        if getattr(local, "drivers", None) is None:
            with lock:
                local.drivers = Drivers(root / f"w{len(made)}")
                made.append(local.drivers)
        return local.drivers

    def one(case: dict[str, Any]) -> tuple[dict[str, Any], dict[str, list[tuple[str, ...]]], dict[str, Any]]:
        d = drivers()
        out, extras = {}, {}
        for consumer in consumers:
            out[consumer] = d.run(case, consumer)
            if consumer == "delegate":
                extras["notices"] = d.last_notices
        return case, out, extras

    restore_disk, restore_clocks = fast_disk(), install_clocks()
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(one, cases))
    finally:
        restore_clocks()
        restore_disk()
        for d in made:
            d.close()
