# SPDX-License-Identifier: 0BSD
"""Offline tests for the Dot room transport: idempotency, turn correlation, lock priority, Celsius liveness."""

from __future__ import annotations

import json
import queue
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from conftest import write_auth_json
from filelock import FileLock

from dot_bridge import backend as backend_mod
from dot_bridge import delegate as delegate_mod
from dot_bridge import ws
from dot_bridge.auth import AuthManager
from dot_bridge.backend import (
    MAX_PAGE_LIMIT,
    DotsBackendClient,
    RoomError,
    RoomSendUncertainError,
    primary_dot_ref,
    request_id_for_token,
)
from dot_bridge.delegate import (
    AbandonedRegistry,
    DelegationManager,
    RoomBusyError,
    default_background_lock_timeout,
    default_room_timing,
    public_error,
    room_idempotency_token,
    room_turn_lock,
    run_room_turn,
    send_room_message,
)
from dot_bridge.errors import AsbRpcError
from dot_bridge.ws import (
    EV_LIVE_READY,
    EV_LIVE_STATE,
    EV_MESSAGE_ADD,
    EV_MISSED,
    EV_SILENCE,
    TOPIC_MESSAGING,
    CelsiusLiveness,
    DotsWsClient,
    PushEvent,
    RoomLiveWatcher,
    TurnTiming,
    id_hash,
    parse_ws_frames,
    settle_room,
    wait_for_room_turn,
)

DOT = {"id": "dot-1", "display_name": "Intern"}
ROOM = "room-1"
FAST = TurnTiming(
    quiet_seconds=0.3, final_grace=0.5, initial_poll_interval=0.05, max_poll_interval=0.2, live_ready_timeout=1.0
)


class FakeRoom:
    """In-memory room: our posts, Dot messages, request_id echo and cursor reads."""

    def __init__(self, home: Path) -> None:
        self.auth = SimpleNamespace(
            codex_home=home, read=lambda **_: SimpleNamespace(access_token="tok", account_id="acct")
        )
        self.user_agent = "test"
        self.messages: list[dict[str, Any]] = []
        self.posts: list[str] = []
        self.on_post: Any = None
        self.fail_after_store: BaseException | None = None
        self.post_delay = 0.0
        self._lock = threading.Lock()
        self._n = 0

    def resolve_dot(self, name: Any = None, **_: Any) -> tuple[dict[str, Any], str]:
        return DOT, ROOM

    def get_room_authors(self, *_: Any, **__: Any) -> dict[str, str]:
        return {"u-dot": "Intern", "u-me": "me"}

    def add(self, author: str, text: str, request_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            self._n += 1
            msg: dict[str, Any] = {
                "id": f"m{self._n:03d}",
                "created_at": f"2026-01-01T00:00:{self._n:02d}Z",
                "role": "user",
                "account_user_id": author,
                "content": {"text": text},
                "request_id": request_id,
            }
            if author == "u-dot":
                msg["message_metadata"] = {"turn_trigger": "chatgpt_messaging"}
            self.messages.append(msg)
            return msg

    def send_message(self, text: str, *, dot_name: Any = None, idempotency_token: str | None = None, **_: Any):
        time.sleep(self.post_delay)
        rid = request_id_for_token(idempotency_token or "x")
        self.posts.append(text)
        msg = self.add("u-me", text, rid)
        if self.on_post:
            self.on_post(msg)
        if self.fail_after_store is not None:
            exc, self.fail_after_store = self.fail_after_store, None
            raise exc
        return {"message_id": msg["id"], "request_id": rid}

    def find_message_by_request_id(self, room_id: str, request_id: str) -> dict[str, Any] | None:
        return next((m for m in reversed(self.messages) if m.get("request_id") == request_id), None)

    def read_all_after(self, room_id: str, after: str, **_: Any) -> list[dict[str, Any]]:
        with self._lock:
            ids = [m["id"] for m in self.messages]
            return list(self.messages[ids.index(after) + 1 :]) if after in ids else []

    def read_messages_raw(self, room_id: str, limit: int = 20, **_: Any) -> dict[str, Any]:
        return {"items": self.messages[-limit:]}


class ScriptedWs:
    """Stands in for DotsWsClient.stream_events; tests push events into the queue."""

    def __init__(self) -> None:
        self.q: queue.Queue[PushEvent] = queue.Queue()
        self.streams = 0
        self.rev = 0

    def stream_events(self, *, cancel_event: threading.Event | None = None, **_: Any):
        self.streams += 1
        while not (cancel_event is not None and cancel_event.is_set()):
            try:
                yield self.q.get(timeout=0.02)
            except queue.Empty:
                continue

    def ready(self, sub: str = "sub-1") -> None:
        self.q.put(PushEvent(f"calpico-room-live:{ROOM}", EV_LIVE_READY, ROOM, {}, subscription_id=sub))

    def live(self, turn: str | None, status: str | None, active: bool | None, sub: str = "sub-1") -> None:
        self.rev += 1
        thread = {"thread_id": "th", "turn_id": turn, "turn_status": status, "is_active": active}
        self.q.put(
            PushEvent(
                f"calpico-room-live:{ROOM}",
                EV_LIVE_STATE,
                ROOM,
                {},
                threads=(thread,),
                subscription_id=sub,
                revision=self.rev,
            )
        )

    def message(self) -> None:
        self.q.put(PushEvent(TOPIC_MESSAGING, EV_MESSAGE_ADD, ROOM, {}))


def _later(delay: float, fn: Any) -> None:
    timer = threading.Timer(delay, fn)
    timer.daemon = True
    timer.start()


def _autoreply(room: FakeRoom, sock: ScriptedWs, texts: list[str], turn: str) -> None:
    def respond(_msg: dict[str, Any]) -> None:
        sock.live(turn, "in_progress", True)

        def post() -> None:
            for text in texts:
                room.add("u-dot", text)
                sock.message()
                time.sleep(0.05)
            sock.live(turn, "completed", False)

        _later(0.1, post)

    room.on_post = respond


def _manager(room: FakeRoom, sock: ScriptedWs) -> DelegationManager:
    return DelegationManager(room, Mock(), ws_client=sock, room_timing=FAST)  # type: ignore[arg-type]


# --- Idempotency ---------------------------------------------------------------------------------------------


def test_token_is_deterministic_per_room_and_key() -> None:
    a = room_idempotency_token(ROOM, "k1")
    assert a == room_idempotency_token(ROOM, "k1")
    assert a != room_idempotency_token("room-2", "k1")
    assert room_idempotency_token(ROOM, None) != room_idempotency_token(ROOM, None)
    assert request_id_for_token(a) == a


def test_uncertain_send_is_reconciled_not_reposted(tmp_path: Path) -> None:
    room = FakeRoom(tmp_path)
    room.fail_after_store = RoomSendUncertainError("lost response")
    token = room_idempotency_token(ROOM, "k")
    mid, rid, reconciled = send_room_message(
        room, dot_id="dot-1", room_id=ROOM, text="q", token=token, keyed=True, sleep_fn=lambda _: None
    )
    assert reconciled is True and rid == request_id_for_token(token)
    assert room.posts == ["q"] and mid == room.messages[0]["id"]


def test_uncertain_send_absent_after_reconcile_reposts_same_token(tmp_path: Path) -> None:
    room = FakeRoom(tmp_path)
    tokens: list[str | None] = []
    calls = {"n": 0}

    def send(text: str, **kw: Any) -> dict[str, Any]:
        tokens.append(kw.get("idempotency_token"))
        calls["n"] += 1
        if calls["n"] == 1:
            raise RoomSendUncertainError("timeout before store")
        return {"message_id": room.add("u-me", text, request_id_for_token(kw["idempotency_token"]))["id"]}

    room.send_message = send  # type: ignore[method-assign]
    mid, _, reconciled = send_room_message(
        room, dot_id="dot-1", room_id=ROOM, text="q", token="tok-1", keyed=True, sleep_fn=lambda _: None
    )
    assert reconciled is False and mid
    assert tokens == ["tok-1", "tok-1"]


def test_idempotent_retry_posts_once(tmp_path: Path) -> None:
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("T0", "completed", False)
    room.fail_after_store = RoomSendUncertainError("lost")
    _autoreply(room, sock, ["pong"], "T1")
    mgr = _manager(room, sock)
    first = mgr.delegate("ping", mode="room", dot="Intern", timeout=10, idempotency_key="req-1")
    assert first["status"] == "completed" and first["text"] == "pong" and first["complete"] is True
    assert first["reconciled"] is True
    again = mgr.delegate("ping", mode="room", dot="Intern", timeout=10, idempotency_key="req-1")
    assert again["deduplicated"] is True and again["text"] == "pong"
    # A new process (fresh manager) with the same key finds the stored post and never posts again.
    sock.ready()
    sock.live("T1", "completed", False)
    third = _manager(room, sock).delegate("ping", mode="room", dot="Intern", timeout=10, idempotency_key="req-1")
    assert third["status"] == "completed" and third["text"] == "pong" and third["reconciled"] is True
    assert third["completion"] == "quiet_period"
    assert room.posts == ["ping"]


def test_duplicate_in_flight_collapses(tmp_path: Path) -> None:
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("T0", "completed", False)
    room.post_delay = 0.3
    _autoreply(room, sock, ["one answer"], "T1")
    mgr = _manager(room, sock)
    results: list[dict[str, Any]] = []
    threads = [
        threading.Thread(
            target=lambda: results.append(
                mgr.delegate("q", mode="room", dot="Intern", timeout=10, idempotency_key="same")
            )
        )
        for _ in range(2)
    ]
    for th in threads:
        th.start()
        time.sleep(0.05)
    for th in threads:
        th.join(timeout=10)
    assert len(results) == 2 and room.posts == ["q"]
    assert {r["text"] for r in results} == {"one answer"}
    assert sum(1 for r in results if r.get("deduplicated")) == 1


# --- Reply correctness ---------------------------------------------------------------------------------------


def test_multi_message_reply_waits_for_turn_completion(tmp_path: Path) -> None:
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("T0", "completed", False)

    def respond(_msg: dict[str, Any]) -> None:
        sock.live("T1", "in_progress", True)

        def post() -> None:
            room.add("u-dot", "part one")
            sock.message()
            time.sleep(0.6)  # longer than the quiet period: only the live state may end the turn
            room.add("u-dot", "part two")
            sock.message()
            sock.live("T1", "completed", False)

        _later(0.1, post)

    room.on_post = respond
    res = run_room_turn(room, dot_obj=DOT, room_id=ROOM, text="q", timeout=10, ws_client=sock, timing=FAST)
    assert res.status == "completed" and res.complete is True and res.completion == "turn_state"
    assert res.text == "part one\n\npart two"


def test_failed_turn_is_never_complete(tmp_path: Path) -> None:
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("T0", "completed", False)

    def respond(_msg: dict[str, Any]) -> None:
        sock.live("T1", "in_progress", True)
        room.add("u-dot", "partial")
        sock.message()
        _later(0.1, lambda: sock.live("T1", "failed", False))

    room.on_post = respond
    res = run_room_turn(room, dot_obj=DOT, room_id=ROOM, text="q", timeout=10, ws_client=sock, timing=FAST)
    assert res.status == "failed" and res.complete is False and res.error_code == "room_turn_failed"


def test_quiet_period_fallback_with_fake_clock() -> None:
    room = FakeRoom(Path("."))
    sent = room.add("u-me", "q")
    room.add("u-dot", "answer")
    clock = SimpleNamespace(t=0.0)
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.t += seconds

    res = wait_for_room_turn(
        room,  # type: ignore[arg-type]
        dot=DOT,
        room_id=ROOM,
        message_id=sent["id"],
        watcher=None,
        pre_turns=frozenset(),
        pre_known=False,
        deadline=100.0,
        timing=TurnTiming(quiet_seconds=6.0, initial_poll_interval=2.0),
        clock=lambda: clock.t,
        sleep_fn=sleep,
    )
    assert res.status == "completed" and res.completion == "quiet_period" and res.text == "answer"
    assert 6.0 <= clock.t < 7.0


def test_quiet_period_never_fires_while_live_turn_active() -> None:
    room = FakeRoom(Path("."))
    sent = room.add("u-me", "q")
    room.add("u-dot", "progress note")
    watcher = RoomLiveWatcher(room, ROOM, ws_client=ScriptedWs())  # type: ignore[arg-type]
    watcher.handle(PushEvent("t", EV_LIVE_READY, ROOM, {}, subscription_id="s"))
    watcher.handle(
        PushEvent(
            "t",
            EV_LIVE_STATE,
            ROOM,
            {},
            subscription_id="s",
            revision=1,
            threads=({"turn_id": "T1", "turn_status": "in_progress", "is_active": True},),
        )
    )
    start = time.monotonic()
    res = wait_for_room_turn(
        room,  # type: ignore[arg-type]
        dot=DOT,
        room_id=ROOM,
        message_id=sent["id"],
        watcher=watcher,
        pre_turns=frozenset({"T0"}),
        pre_known=True,
        deadline=start + 1.0,
        timing=FAST,
    )
    assert res.status == "timeout" and res.complete is False and res.text == "progress note"


def test_cancelled_turn_late_reply_never_reaches_next_turn(tmp_path: Path) -> None:
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    # Turn 1 starts on the Dot, then the caller cancels before any reply.
    sock.ready()
    sock.live("T0", "completed", False)
    cancel = threading.Event()

    def start_turn_a(_msg: dict[str, Any]) -> None:
        sock.live("TA", "in_progress", True)
        _later(0.2, cancel.set)

    room.on_post = start_turn_a
    first = run_room_turn(
        room, dot_obj=DOT, room_id=ROOM, text="q1", timeout=10, ws_client=sock, timing=FAST, cancel_event=cancel
    )
    assert first.status == "cancelled" and first.complete is False
    assert AbandonedRegistry(tmp_path).get(ROOM) is not None

    # Turn 2: the abandoned turn is still running; its late reply lands while turn 2 settles.
    sock.ready("sub-2")
    sock.live("TA", "in_progress", True, sub="sub-2")

    def late_reply() -> None:
        room.add("u-dot", "late answer to q1")
        sock.message()
        sock.live("TA", "completed", False, sub="sub-2")

    _later(0.4, late_reply)

    def start_turn_b(_msg: dict[str, Any]) -> None:
        sock.live("TB", "in_progress", True, sub="sub-2")

        def answer() -> None:
            room.add("u-dot", "answer to q2")
            sock.message()
            sock.live("TB", "completed", False, sub="sub-2")

        _later(0.1, answer)

    room.on_post = start_turn_b
    second = run_room_turn(room, dot_obj=DOT, room_id=ROOM, text="q2", timeout=10, ws_client=sock, timing=FAST)
    assert second.status == "completed" and second.complete is True
    assert second.text == "answer to q2"
    texts = [m["content"]["text"] for m in room.messages]
    assert texts.index("late answer to q1") < texts.index("q2")
    assert AbandonedRegistry(tmp_path).get(ROOM) is None


def test_attaching_view_is_not_a_baseline() -> None:
    """The first live frame has no turn id yet; an older finished turn must not be attributed to our send."""
    watcher = RoomLiveWatcher(FakeRoom(Path(".")), ROOM, ws_client=ScriptedWs())  # type: ignore[arg-type]
    watcher.handle(
        PushEvent(
            "t",
            EV_LIVE_STATE,
            ROOM,
            {},
            revision=1,
            threads=({"turn_id": None, "turn_status": None, "stream_state": "attaching"},),
        )
    )
    _later(
        0.2,
        lambda: watcher.handle(
            PushEvent(
                "t",
                EV_LIVE_STATE,
                ROOM,
                {},
                revision=2,
                threads=({"turn_id": "T-old", "turn_status": "completed", "stream_state": "attached"},),
            )
        ),
    )
    turns, known, busy = settle_room(watcher, deadline=time.monotonic() + 5, background=False, timing=FAST)
    assert known and not busy and turns == frozenset({"T-old"})


def test_settle_waits_for_turn_after_abandoned_send() -> None:
    watcher = RoomLiveWatcher(FakeRoom(Path(".")), ROOM, ws_client=ScriptedWs())  # type: ignore[arg-type]
    watcher.handle(
        PushEvent("t", EV_LIVE_STATE, ROOM, {}, revision=1, threads=({"turn_id": "T0", "turn_status": "completed"},))
    )
    pending = frozenset({id_hash("T0")})
    now = time.monotonic()
    _, known, busy = settle_room(
        watcher, deadline=now + 5, background=True, pending_turn_hashes=pending, abandoned_pending=True
    )
    assert known and busy  # the abandoned message has not been answered yet
    _later(
        0.2,
        lambda: watcher.handle(
            PushEvent(
                "t", EV_LIVE_STATE, ROOM, {}, revision=2, threads=({"turn_id": "TA", "turn_status": "completed"},)
            )
        ),
    )
    turns, known, busy = settle_room(
        watcher, deadline=now + 5, background=False, pending_turn_hashes=pending, abandoned_pending=True
    )
    assert known and not busy and turns == frozenset({"TA"})


def test_unknown_trigger_is_kept_and_logged_once(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="dot_bridge.room")
    room = FakeRoom(tmp_path)
    sent = room.add("u-me", "q")
    other = room.add("u-dot", "reply via a new trigger")
    other["message_metadata"] = {"turn_trigger": "renamed_trigger"}
    for _ in range(2):
        replies, unknown = ws.collect_dot_replies(
            room,  # type: ignore[arg-type]
            room_id=ROOM,
            after=sent["id"],
            author_map=room.get_room_authors(),
            dot_name="Intern",
        )
    assert [m["id"] for m in replies] == [other["id"]] and unknown == 1
    assert sum("renamed_trigger" in r.getMessage() for r in caplog.records) == 1


# --- Live state tracking -------------------------------------------------------------------------------------


def test_watcher_drops_stale_revisions_and_foreign_subscriptions() -> None:
    watcher = RoomLiveWatcher(FakeRoom(Path(".")), ROOM, ws_client=ScriptedWs())  # type: ignore[arg-type]
    watcher.handle(PushEvent("t", EV_LIVE_READY, ROOM, {}, subscription_id="mine"))

    def state(rev: int, status: str, sub: str = "mine") -> PushEvent:
        return PushEvent(
            "t",
            EV_LIVE_STATE,
            ROOM,
            {},
            subscription_id=sub,
            revision=rev,
            threads=({"turn_id": "T1", "turn_status": status},),
        )

    watcher.handle(state(4, "completed"))
    watcher.handle(state(3, "in_progress"))
    watcher.handle(state(9, "in_progress", sub="other-client"))
    snap = watcher.snapshot()
    assert snap.known and not snap.active and snap.threads[0]["turn_status"] == "completed"


def test_subscribe_reply_replays_catchups_only_when_recovered() -> None:
    catchup = {"type": "message", "topic_id": TOPIC_MESSAGING, "payload": {"type": EV_MESSAGE_ADD, "room_id": ROOM}}
    ok = parse_ws_frames(
        json.dumps(
            [
                {
                    "id": 2,
                    "type": "reply",
                    "reply": {
                        "type": "subscribe",
                        "topic_id": TOPIC_MESSAGING,
                        "recovered": True,
                        "last_offset": "9",
                        "catchups": [catchup],
                    },
                }
            ]
        )
    )
    assert [e.event_type for e in ok] == [EV_MESSAGE_ADD, "celsius-subscribed"]
    lost = parse_ws_frames(
        json.dumps(
            [
                {
                    "id": 2,
                    "type": "reply",
                    "reply": {
                        "type": "subscribe",
                        "topic_id": TOPIC_MESSAGING,
                        "recovered": False,
                        "catchups": [catchup],
                    },
                }
            ]
        )
    )
    assert [e.event_type for e in lost] == [EV_MISSED, "celsius-subscribed"]


def test_unknown_event_names_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="dot_bridge.room")
    frame = json.dumps({"type": "message", "topic_id": "x", "payload": {"type": "calpico-brand-new", "room_id": "r"}})
    parse_ws_frames(frame)
    parse_ws_frames(frame)
    hits = [r for r in caplog.records if "calpico-brand-new" in r.getMessage()]
    assert len(hits) == 1 and '"r"' not in hits[0].getMessage()


# --- Lock priority -------------------------------------------------------------------------------------------


def test_background_fails_fast_while_interactive_holds_room(tmp_path: Path) -> None:
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    mgr = _manager(room, sock)
    with room_turn_lock(tmp_path, "interactive", 5):
        started = time.monotonic()
        res = mgr.delegate("title please", mode="room", dot="Intern", priority="background", lock_timeout=0.2)
        assert time.monotonic() - started < 1.5
    assert res["status"] == "failed" and res["error_code"] == "room_busy" and res["retry_after"] > 0
    assert room.posts == []


def test_background_busy_across_processes_via_file_lock(tmp_path: Path) -> None:
    folder = tmp_path / ".dot_bridge"
    folder.mkdir()
    other_process = FileLock(str(folder / "room-turn.lock"))
    other_process.acquire()
    try:
        with pytest.raises(RoomBusyError) as info, room_turn_lock(tmp_path, "background", 0.2):
            pass
        assert info.value.code == "room_busy" and info.value.retry_after > 0
    finally:
        other_process.release()


def test_cancelled_wait_releases_room_lock(tmp_path: Path) -> None:
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("T0", "completed", False)
    cancel = threading.Event()
    room.on_post = lambda _m: _later(0.2, cancel.set)
    mgr = _manager(room, sock)
    try:  # the observer either sees the cancel first (raises) or the finished record (returns it)
        mgr.delegate("never answered", mode="room", dot="Intern", timeout=30, cancel_event=cancel)
    except delegate_mod.CancelledError:
        pass
    (rec,) = mgr._records.values()
    assert rec.done_event.wait(5) and rec.status == "cancelled" and rec.to_dict()["complete"] is False
    with room_turn_lock(tmp_path, "background", 0.2):
        pass


def test_cancel_while_waiting_for_lock_raises_and_holds_nothing(tmp_path: Path) -> None:
    cancel = threading.Event()
    with room_turn_lock(tmp_path, "interactive", 5):
        _later(0.1, cancel.set)
        with (
            pytest.raises(delegate_mod.CancelledError),
            room_turn_lock(tmp_path, "interactive", 5, cancel_event=cancel),
        ):
            pass
    with room_turn_lock(tmp_path, "background", 0.2):
        pass


# --- Celsius liveness ----------------------------------------------------------------------------------------


def test_liveness_state_machine() -> None:
    live = CelsiusLiveness(0.0)
    assert live.action(9.9) is None and live.action(10.0) == "presence"
    live.sent_presence(10.0)
    live.on_frame(10.1)
    assert live.action(70.0) == "presence"
    live.sent_presence(70.0)
    assert live.action(70.2) == "probe"
    live.sent_presence(70.2, probe=True)
    assert live.action(80.2) == "presence"  # renewal continues while the probe is outstanding
    live.sent_presence(80.2)
    assert live.action(85.1) is None and live.action(85.2) == "replace"
    live.on_frame(80.0)
    assert live.action(85.2) is None


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class _TimedSocket:
    def __init__(self, clock: _Clock, script: list[tuple[float, Any]]) -> None:
        self.clock = clock
        self.script = list(script)
        self.sent: list[tuple[float, Any]] = []

    def __enter__(self) -> _TimedSocket:
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def send(self, data: str) -> None:
        self.sent.append((self.clock.t, json.loads(data)))

    def recv(self, timeout: float | None = None) -> Any:
        horizon = self.clock.t + (timeout or 0.0)
        if self.script and self.script[0][0] <= horizon:
            at, frame = self.script.pop(0)
            self.clock.t = max(self.clock.t, at)
            return frame
        self.clock.t = horizon
        raise TimeoutError


def _ws_client(clock: _Clock, sock: _TimedSocket) -> DotsWsClient:
    backend = SimpleNamespace(
        get_ws_url=lambda: "wss://ws.chatgpt.com/socket",
        auth=SimpleNamespace(read=lambda **_: SimpleNamespace(access_token="tok", account_id="acct")),
        user_agent="test",
    )
    return DotsWsClient(backend, ws_connector=lambda *a, **k: sock, activate_room_live=False, clock=clock)  # type: ignore[arg-type]


def _commands(sock: _TimedSocket, kind: str) -> list[float]:
    return [t for t, batch in sock.sent for item in batch if item["command"]["type"] == kind]


def test_silent_socket_is_probed_then_replaced_without_unsubscribe() -> None:
    clock = _Clock()
    connect_reply = json.dumps([{"id": 1, "type": "reply", "reply": {"type": "connect"}}])
    sock = _TimedSocket(clock, [(0.1, connect_reply)])
    events = list(_ws_client(clock, sock).stream_events(room_id=ROOM, timeout_seconds=200))
    assert events[-1].event_type == EV_SILENCE
    presence = _commands(sock, "presence")
    assert presence[:5] == pytest.approx([10.0, 20.0, 30.0, 40.0, 50.0], abs=0.2)
    assert any(abs(t - 60.1) < 0.2 for t in presence)  # silence probe
    assert 75.0 <= clock.t <= 75.5
    assert _commands(sock, "unsubscribe") == []


def test_answered_presence_keeps_socket_and_unsubscribes_on_our_close() -> None:
    clock = _Clock()
    replies = [
        (t + 0.05, json.dumps([{"id": 9, "type": "reply", "reply": {"type": "presence"}}])) for t in range(10, 100, 10)
    ]
    sock = _TimedSocket(clock, replies)
    events = list(_ws_client(clock, sock).stream_events(room_id=ROOM, timeout_seconds=100))
    assert all(e.event_type != EV_SILENCE for e in events)
    assert len(_commands(sock, "presence")) == 9
    last = sock.sent[-1][1]
    assert [c["command"]["topic_id"] for c in last] == [TOPIC_MESSAGING, f"calpico-room-live:{ROOM}"]
    assert all(c["command"]["type"] == "unsubscribe" for c in last)


def test_peer_close_sends_no_unsubscribe() -> None:
    clock = _Clock()
    sock = _TimedSocket(clock, [(1.0, None)])
    assert list(_ws_client(clock, sock).stream_events(room_id=ROOM, timeout_seconds=100)) == []
    assert _commands(sock, "unsubscribe") == []


# --- Backend headers, warm-up, errors, primary Dot -----------------------------------------------------------


def _backend(tmp_path: Path, handler: Any, **kw: Any) -> DotsBackendClient:
    home = tmp_path / "home"
    write_auth_json(home)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    be = DotsBackendClient(AuthManager(home), http_client=client, sleep_fn=lambda _: None, **kw)
    be._cache.set(
        "dots:list", [{"id": "dot-1", "display_name": "Intern", "is_primary": True, "messaging_room_id": ROOM}]
    )
    return be


def test_expected_account_header_on_every_request(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"items": []})

    be = _backend(tmp_path, handler)
    be.read_messages_raw(ROOM, limit=500)
    assert seen[0].headers["X-OpenAI-Expected-Account-Id"] == "acct-test-001"
    assert seen[0].url.params["limit"] == str(MAX_PAGE_LIMIT) == "32"
    assert "oai-client-version" not in seen[0].headers


def test_room_send_headers_and_prepare_route_echo(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/aeon/prepare"):
            return httpx.Response(200, json={}, headers={"x-openai-thread-route": "route-jwt"})
        return httpx.Response(200, json={"id": "m-1", "created_at": "t"})

    be = _backend(tmp_path, handler, client_version="26.1.0", room_prepare=True)
    out = be.send_message("hi", idempotency_token="tok-1")
    prepare, post = seen
    assert prepare.url.path == f"/backend-api/messaging/rooms/{ROOM}/aeon/prepare"
    assert post.headers["x-openai-thread-route"] == "route-jwt"
    assert post.headers["oai-client-version"] == "26.1.0"
    body = json.loads(post.content)
    assert body["idempotency_token"] == "tok-1" and body["request_id"] == request_id_for_token("tok-1")
    assert out["request_id"] == body["request_id"]
    be.send_message("again")
    assert [r.url.path.rsplit("/", 1)[-1] for r in seen[2:]] == ["messages"]  # route cached for 25 s


def test_prepare_conflict_is_tolerated(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/aeon/prepare"):
            return httpx.Response(409, json={"detail": "busy"})
        return httpx.Response(200, json={"id": "m-1"})

    be = _backend(tmp_path, handler, room_prepare=True)
    assert be.send_message("hi")["message_id"] == "m-1"


def test_room_defaults_are_conservative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "DOT_BRIDGE_ROOM_PREPARE",
        "DOT_BRIDGE_OAI_CLIENT_VERSION",
        "DOT_BRIDGE_ROOM_QUIET_SECONDS",
        "DOT_BRIDGE_ROOM_BACKGROUND_LOCK_TIMEOUT",
    ):
        monkeypatch.delenv(name, raising=False)
    be = _backend(tmp_path, lambda r: httpx.Response(200, json={}))
    assert be.room_prepare is False and be.client_version is None
    assert default_room_timing() == TurnTiming(quiet_seconds=6.0)
    assert default_background_lock_timeout() == 2.0
    client = DotsWsClient(be)
    assert (client.presence_interval, client.silence_probe_after, client.probe_reply_timeout) == (10.0, 60.0, 15.0)


def test_aeon_delivery_rejected_maps_to_typed_code(tmp_path: Path) -> None:
    body = {"detail": {"code": "aeon_delivery_rejected", "allowed_approval_policies": ["on-request"]}}
    be = _backend(tmp_path, lambda r: httpx.Response(403, json=body))
    with pytest.raises(RoomError) as info:
        be.send_message("hi")
    assert info.value.code == "room_delivery_rejected" and info.value.retryable is False
    assert ROOM not in str(info.value) and "approval" in str(info.value)
    assert info.value.details["server_code"] == "aeon_delivery_rejected"


@pytest.mark.parametrize("failure", ["timeout", 500, 503, 307])
def test_room_send_is_never_replayed(tmp_path: Path, failure: Any) -> None:
    posts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(1)
        if failure == "timeout":
            raise httpx.ReadTimeout("lost", request=request)
        return httpx.Response(failure, headers={"Location": "/x"})

    be = _backend(tmp_path, handler)
    with pytest.raises(RoomSendUncertainError) as info:
        be.send_message("hi")
    assert len(posts) == 1 and info.value.code == "room_send_uncertain"


def test_room_read_errors_never_carry_room_ids(tmp_path: Path) -> None:
    be = _backend(tmp_path, lambda r: httpx.Response(422, json={"detail": "bad"}))
    room_id = "0123456789abcdef" * 2
    with pytest.raises(RoomError) as info:
        be.read_messages_raw(room_id)
    assert room_id[:8] not in str(info.value) and info.value.code == "room_error"
    assert backend_mod.safe_path(f"/messaging/rooms/{room_id}/live") == ("/messaging/rooms/{id}/live")


@pytest.mark.parametrize(
    "primary",
    [
        {"tbo_id": "dot-2"},
        {"id": "dot-2", "messaging_room_id": "room-2"},
        {
            "profile": {"id": "dot-2", "messaging_room_id": "room-2", "active_root_thread_id": "thr"},
            "selection": {"aeon_id": "dot-2", "thread_id": "thr", "messaging_room_id": "room-2"},
        },
        {"selection": {"aeon_id": "dot-2", "messaging_room_id": "room-2"}},
    ],
)
def test_primary_dot_fallback_reads_old_and_new_shapes(tmp_path: Path, primary: dict[str, Any]) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/backend-api/tbo/primary":
            return httpx.Response(200, json=primary)
        if request.url.path == "/backend-api/tbo/dot-2/messaging-room":
            return httpx.Response(200, json={"id": "room-2"})
        return httpx.Response(404)

    be = _backend(tmp_path, handler)
    be._cache.set(
        "dots:list",
        [
            {"id": "dot-1", "display_name": "Other"},
            {"id": "dot-2", "display_name": "Main", "active_root_thread_id": "t"},
        ],
    )
    dot, room = be.resolve_dot(None)
    assert dot["id"] == "dot-2" and room == "room-2"
    assert dot.get("active_root_thread_id") == "t"
    if "selection" in primary or "messaging_room_id" in primary:
        assert "/backend-api/tbo/dot-2/messaging-room" not in calls
    assert primary_dot_ref(primary)[0] == "dot-2"


# --- C03 -----------------------------------------------------------------------------------------------------


def test_public_error_hides_internal_rpc_paths() -> None:
    exc = AsbRpcError("/oaiproto.codex_app_server_backend.ThreadService/Prewarm failed: boom", method="x")
    code, text = public_error(exc)
    assert code == "asb_rpc_error" and "oaiproto" not in text and "Prewarm" not in text
    code, text = public_error(RuntimeError("C:\\secret\\path /oaiproto.x.Y/Z"))
    assert code == "internal_error" and "oaiproto" not in text


def test_subagent_failure_record_has_code_not_rpc_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    room = FakeRoom(tmp_path)
    asb = Mock()
    asb.run_turn.side_effect = AsbRpcError("/oaiproto.codex_app_server_backend.ThreadService/AddUserMessage: 500")
    mgr = DelegationManager(room, asb, model_resolver=Mock(), allow_codex_credits=True)  # type: ignore[arg-type]
    monkeypatch.setattr(delegate_mod, "check_model", lambda *a, **k: ("m", "high", None))
    res = mgr.delegate("task", mode="subagent", timeout=5)
    assert res["status"] == "failed" and res["error_code"] == "asb_rpc_error"
    assert "oaiproto" not in json.dumps(res)
