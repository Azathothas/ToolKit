# SPDX-License-Identifier: 0BSD
"""A Dot room turn that Dot refused is never reported as completed, and a good answer never as refused.

Each case runs the real consumers on the real backend reader: the delegation manager, a project session, HTTP
Messages and the room coordinator.
"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from provider_harness import CATALOG, Harness
from test_r17_p7 import BROKEN, SINGLE, protocol
from test_room_transport import FAST, ROOM, FakeRoom, ScriptedWs, _backend, _manager

from dot_bridge import dot_limits, dots_workers, sessions, ws
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.errors import BackendError, BridgeError
from dot_bridge.messages import notice_code

DAILY = "orbit_daily_limit"
THROUGHPUT = "orbit_subagent_throughput_limit"
MANAGERS = ["delegate", "project", "messages"]
PATHS = [*MANAGERS, "dots"]
MESSAGES_BODY = {"model": CATALOG[0]["slug"], "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}


def _dot(room, parent, text, code=None):
    """One Dot message in the measured shape: the parent in reply_to.message_id, the code in the metadata."""
    msg = room.add("u-dot", text)
    if parent:
        msg["reply_to"] = {"message_id": parent}
    if code:
        msg["message_metadata"] = {"server_notice": code}
    return msg


def _push(parent, code, *, room=ROOM, event=ws.EV_MESSAGE_ADD, mid="pushed"):
    message = {"id": mid, "message_metadata": {"server_notice": code}}
    if parent:
        message["reply_to"] = {"message_id": parent}
    return {"topic": "calpico-chatgpt-messaging", "payload": {"type": event, "room_id": room, "message": message}}


def _events(*pushes):
    return ws.parse_ws_frames(json.dumps(list(pushes)))


def _project(room, sock, ledger=None):
    manager = sessions.ProjectSessionManager(room, Mock(), ws_client=sock, ledger=ledger)
    manager.model_resolver.resolve.return_value = ("model", "low", None)
    manager.room_timing = FAST
    return manager


def _call(home, path, room, sock, *, key=None, manager=None, ledger=None, timeout=4):
    """One turn through `path`. Returns None for an answer, else the error code (Messages: 429 is the refusal)."""
    if path == "messages":
        gateway = Harness(home, force_plane="room")
        gateway.bundle.delegates = manager or _manager(room, sock)
        headers = {"anthropic-version": "2023-06-01", **({"Idempotency-Key": key} if key else {})}
        try:
            reply = gateway.post("/v1/messages", MESSAGES_BODY, headers=headers)
        finally:
            gateway.stop()
        if reply.status_code == 429:
            assert reply.json()["error"]["source"] == "server_notice"
        return {200: None, 429: DAILY}.get(reply.status_code, reply.status_code)
    try:
        if path == "delegate":
            result = (manager or _manager(room, sock)).delegate(
                "ping", mode="room", timeout=timeout, idempotency_key=key
            )
        else:
            result = (manager or _project(room, sock, ledger)).run(
                "project", "ping", plane="room", dot="Intern", timeout=timeout, idempotency_key=key
            )
    except BridgeError as exc:
        return exc.code
    if result["status"] == "completed":
        assert result["complete"] is True and result["text"]
        return None
    assert result["complete"] is False and not result.get("text")
    return result.get("error_code") or result["status"]


def _coordinate(room, sock, post):
    row = dict(
        helpers=["a"],
        turn=1,
        id="alpha",
        model="model",
        effort="low",
        timeout=3,
        dot_receipt=dict(run="run", room=ROOM, after=post, input_tokens=1),
    )
    bundle = SimpleNamespace(backend=room, ws=sock)
    try:
        answer = dots_workers.run_dots(bundle, None, row, "work", [], threading.Event(), lambda *_: None)
    except BridgeError as exc:
        return exc.code
    assert answer[0] == "a\nok"
    return None


REPORT = json.dumps({"run": "run", "workers": [{"name": "a", "answer": "ok", "status": "completed"}]})


def _turn(home, path, build, pushes=lambda post: [], **options):
    """One turn: `pushes(post)` arrive as one frame, then `build(room, post, answer)` stores Dot's messages."""
    room, sock = FakeRoom(home), ScriptedWs()
    stored = room.read_all_after
    client = _backend(home, lambda req: httpx.Response(200, json={"items": stored(ROOM, req.url.params["after"])}))
    room.read_all_after = client.read_all_after
    try:
        if path == "dots":
            post = room.add("u-me", "sent")["id"]

            def stream(**_):
                build(room, post, REPORT)
                yield from _events(*pushes(post), _push(post, None, mid="report"))

            return _coordinate(room, SimpleNamespace(stream_events=stream), post)
        sock.ready()
        sock.live("old", "completed", False)

        def respond(post):
            for event in _events(*pushes(post["id"])):
                sock.q.put(event)
            build(room, post["id"], "reply")
            sock.live("mine", "completed", False)

        room.on_post = respond
        return _call(home, path, room, sock, **options)
    finally:
        client.close()


# --- One turn -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    "codes", [[DAILY, THROUGHPUT], [THROUGHPUT, DAILY], [THROUGHPUT, DAILY, "third"], [None, DAILY], [DAILY, None]]
)
def test_a_refusal_counts_in_every_order(tmp_path, path, codes):
    def build(room, post, answer):
        for code in codes:
            _dot(room, post, "Try again at 07:17." if code == DAILY else answer, code)

    assert _turn(tmp_path, path, build) == DAILY


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("codes", [[DAILY, THROUGHPUT], [THROUGHPUT, DAILY]])
def test_a_pushed_refusal_counts_in_every_order(tmp_path, path, codes):
    def pushes(post):
        return [_push(post, code, mid=code) for code in codes]

    assert _turn(tmp_path, path, lambda room, post, answer: _dot(room, post, answer), pushes) == DAILY


@pytest.mark.parametrize("path", PATHS)
def test_a_refusal_after_another_thread(tmp_path, path):
    def build(room, post, answer):
        _dot(room, post, answer)
        _dot(room, "other-post", "for someone else")
        _dot(room, post, "refused", DAILY)

    assert _turn(tmp_path, path, build) == DAILY


@pytest.mark.parametrize("path", PATHS)
def test_a_linked_system_notice_refuses(tmp_path, path):
    def build(room, post, answer):
        _dot(room, post, answer)
        msg = _dot(room, post, "", DAILY)
        del msg["account_user_id"]
        msg.update(role="system", content={"type": "notice", "text": "notice"})

    assert _turn(tmp_path, path, build) == DAILY


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("shape", ["normal", "throughput", "other-thread", "unlinked-after-other-thread"])
def test_a_good_answer_stays_an_answer(tmp_path, path, shape):
    def build(room, post, answer):
        _dot(room, post, answer, THROUGHPUT if shape == "throughput" else None)
        if "other-thread" in shape:
            _dot(room, "other-post", "refused elsewhere", DAILY)
        if shape.startswith("unlinked"):
            _dot(room, None, "refused elsewhere", DAILY)

    assert _turn(tmp_path, path, build) is None


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("shape", ["other-post", "other-room"])
def test_a_pushed_refusal_of_another_turn_is_ignored(tmp_path, path, shape):
    def pushes(post):
        return [_push("other-post", DAILY) if shape == "other-post" else _push(post, DAILY, room="another-room")]

    assert _turn(tmp_path, path, lambda room, post, answer: _dot(room, post, answer), pushes) is None


def test_a_refusal_pushed_before_our_post_is_ignored(tmp_path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    for event in _events(_push(None, DAILY)):
        sock.q.put(event)
    sock.ready()
    sock.live("old", "completed", False)

    def respond(post):
        _dot(room, post["id"], "reply")
        sock.live("mine", "completed", False)

    room.on_post = respond
    assert _call(tmp_path, "delegate", room, sock) is None


def test_rest_and_push_read_one_typed_code():
    for message, code in [
        ({"message_metadata": {"server_notice": DAILY}}, DAILY),
        ({"server_notice": DAILY}, None),
        ({"server_notice": THROUGHPUT}, THROUGHPUT),
        ({"message_metadata": {"server_notice": None}}, None),
        ({}, None),
    ]:
        frame = dict(topic="t", payload=dict(type=ws.EV_MESSAGE_ADD, room_id=ROOM, message=message))
        assert notice_code(message) == ws.parse_ws_frames(json.dumps(frame))[0].server_notice == code


@pytest.mark.parametrize("path", MANAGERS)
@pytest.mark.parametrize("status", [502, 504])
@pytest.mark.parametrize("state", [("completed", False), ("in_progress", True)])
def test_a_failed_read_does_not_hide_a_pushed_refusal(tmp_path, path, status, state):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)

    def respond(post):
        for event in _events(_push(post["id"], DAILY)):
            sock.q.put(event)
        sock.live("mine", *state)
        time.sleep(0.1)

    room.on_post = respond
    room.read_all_after = Mock(side_effect=BackendError("history unavailable", status_code=status))
    assert _call(tmp_path, path, room, sock) == DAILY


@pytest.mark.parametrize("event", [ws.EV_MESSAGE_ADD, ws.EV_HEARTBEAT])
def test_a_failed_read_does_not_hide_a_refusal_pushed_to_the_coordinator(tmp_path, event):
    room = FakeRoom(tmp_path)
    post = room.add("u-me", "sent")["id"]
    room.read_all_after = Mock(side_effect=[[], *[BackendError("history unavailable", status_code=502)] * 50])
    sock = SimpleNamespace(stream_events=lambda **_: iter(_events(_push(post, DAILY, event=event))))
    assert _coordinate(room, sock, post) == DAILY


def test_a_failed_read_still_fails_the_coordinator_without_a_refusal(tmp_path):
    room = FakeRoom(tmp_path)
    post = room.add("u-me", "sent")["id"]
    room.read_all_after = Mock(side_effect=[[], *[BackendError("history unavailable", status_code=502)] * 50])
    sock = SimpleNamespace(stream_events=lambda **_: iter(_events(_push(post, THROUGHPUT), _push("other", DAILY))))
    assert _coordinate(room, sock, post) == "backend_error"


def test_a_seen_refusal_ends_the_turn_before_a_later_read_can_fail(tmp_path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)
    stored, reads = room.read_all_after, []

    def read(*args, **kwargs):
        reads.append(1)
        if len(reads) > 1:
            raise BackendError("history unavailable", status_code=502)
        return stored(*args, **kwargs)

    room.read_all_after = read

    def respond(post):
        _dot(room, post["id"], "refused", DAILY)
        sock.live("mine", "in_progress", True)

    room.on_post = respond
    assert _call(tmp_path, "delegate", room, sock) == DAILY


@pytest.mark.parametrize("path", ["delegate", "project"])
@pytest.mark.parametrize("code", [None, DAILY])
def test_a_lost_stream_changes_no_outcome(tmp_path, path, code):
    room = FakeRoom(tmp_path)
    room.on_post = lambda post: _dot(room, post["id"], "reply", code)
    sock = SimpleNamespace(stream_events=Mock(side_effect=OSError("stream lost")))
    assert _call(tmp_path, path, room, sock) == code


def test_project_history_names_the_refusal(tmp_path):
    ledger = AnalyticsLedger(tmp_path)

    def build(room, post, answer):
        _dot(room, post, "busy", THROUGHPUT)
        _dot(room, post, "refused", DAILY)

    assert _turn(tmp_path, "project", build, ledger=ledger) == DAILY
    row = [r for r in ledger.read_records() if r.get("status") == "failed"][-1]
    assert (row["error_code"], row["server_notice"]) == (DAILY, DAILY)


# --- The coordinator reads one turn in several waits -----------------------------------------------------------


@pytest.mark.parametrize(
    "shape", ["refusal", "refusal-before-report", "report", "unlinked-report", "reply-to-progress"]
)
def test_the_turn_stays_ours_after_a_progress_message(tmp_path, shape):
    room = FakeRoom(tmp_path)
    post = room.add("u-me", "sent")["id"]
    progress = _dot(room, post, "waiting for the helpers", THROUGHPUT)["id"]
    stored = room.read_all_after

    def read(room_id, after, **options):
        if after == progress and len(room.messages) == 2:
            if shape.startswith("refusal"):
                _dot(room, post, "refused", DAILY)
            if shape != "refusal":
                parent = {"report": post, "reply-to-progress": progress}.get(shape)
                _dot(room, parent, REPORT)
        return stored(room_id, after, **options)

    room.read_all_after = read
    sock = SimpleNamespace(stream_events=lambda **_: iter([]))
    assert _coordinate(room, sock, post) == (DAILY if shape.startswith("refusal") else None)


# --- Keyed retries --------------------------------------------------------------------------------------------


class Keyed:
    """One key in one room, called through three managers as three processes on one profile would."""

    def __init__(self, home, path):
        self.home, self.path = home, path
        self.room = FakeRoom(home)
        self.socks = [ScriptedWs() for _ in range(3)]
        make = _project if path == "project" else _manager
        self.managers = [make(self.room, sock) for sock in self.socks]
        self.answers = ["answer"]
        self.pushes = []

        def respond(post):
            for event in _events(*(_push(post["id"], code) for code in self.pushes)):
                self.socks[0].q.put(event)
            for text in self.answers:
                _dot(self.room, post["id"], text)
            self.socks[0].live("mine", "completed", False)

        self.room.on_post = respond

    def call(self, i):
        self.socks[i].ready()
        self.socks[i].live("old", "completed", False)
        return _call(self.home, self.path, self.room, self.socks[i], key="key", manager=self.managers[i])

    @property
    def post(self):
        return self.room.messages[0]["id"]

    @property
    def receipt(self):
        (path,) = (self.home / ".dot_bridge" / "room-replies").glob("*.json")
        return path


@pytest.mark.parametrize("path", MANAGERS)
def test_a_saved_refusal_is_final_for_every_process(tmp_path, path):
    turn = Keyed(tmp_path, path)
    assert turn.call(0) is None
    _dot(turn.room, turn.post, "refused", DAILY)
    assert turn.call(1) == DAILY
    turn.room.messages.pop()
    # Also for the process that still holds the answer in memory.
    assert [turn.call(2), turn.call(0)] == [DAILY, DAILY]
    assert len(turn.room.posts) == 1
    saved = turn.receipt.read_text()
    assert json.loads(saved)["row"]["refused"] is True and turn.post not in saved


@pytest.mark.parametrize("path", MANAGERS)
def test_a_pushed_refusal_without_a_reply_survives_a_retry(tmp_path, path):
    turn = Keyed(tmp_path, path)
    turn.answers, turn.pushes = [], [DAILY]
    assert [turn.call(0), turn.call(1)] == [DAILY, DAILY]
    _dot(turn.room, turn.post, "a late answer")
    assert turn.call(2) == DAILY and len(turn.room.posts) == 1


@pytest.mark.parametrize("path", MANAGERS)
@pytest.mark.parametrize("stored", ["no-row", "reply-to-another-post", "after-another-question"])
def test_an_unlinked_pushed_refusal_is_not_final_for_the_key(tmp_path, path, stored):
    """Nothing ties the push to our post, so a retry judges the history and can still return the answer."""
    turn = Keyed(tmp_path, path)
    respond = turn.room.on_post

    def refused_elsewhere(post):
        for event in _events(_push(None, DAILY)):
            turn.socks[0].q.put(event)
        respond(post)
        if stored == "after-another-question":
            turn.room.add("u-me", "another question")
        if stored != "no-row":
            _dot(turn.room, "other-post" if stored == "reply-to-another-post" else None, "refused", DAILY)

    turn.room.on_post = refused_elsewhere
    assert [turn.call(0), turn.call(1), turn.call(0), turn.call(2)] == [DAILY, None, None, None]
    assert len(turn.room.posts) == 1


@pytest.mark.parametrize("path", MANAGERS)
def test_a_retry_finds_the_stored_row_of_an_unlinked_push(tmp_path, path):
    """The push came first and named no target. The stored notice then makes the refusal final."""
    turn = Keyed(tmp_path, path)
    respond, turn.answers = turn.room.on_post, []

    def refuse(post):
        for event in _events(_push(None, DAILY)):
            turn.socks[0].q.put(event)
        respond(post)

    turn.room.on_post = refuse
    assert turn.call(0) == DAILY and "refused" not in json.loads(turn.receipt.read_text())["row"]
    _dot(turn.room, turn.post, "refused", DAILY)
    assert turn.call(1) == DAILY and json.loads(turn.receipt.read_text())["row"]["refused"] is True
    turn.room.messages.pop()
    assert turn.call(2) == DAILY and len(turn.room.posts) == 1


@pytest.mark.parametrize("path", MANAGERS)
@pytest.mark.parametrize("gone", ["not-on-the-page", "lookup-fails", "room-busy"])
def test_a_saved_refusal_needs_no_read(tmp_path, path, gone):
    turn = Keyed(tmp_path, path)
    turn.answers, turn.pushes = [], [DAILY]
    assert turn.call(0) == DAILY
    if gone == "room-busy":
        turn.socks[1].ready()
        turn.socks[1].live("someone else's turn", "in_progress", True)
        assert _call(tmp_path, path, turn.room, turn.socks[1], key="key", manager=turn.managers[1]) == DAILY
    else:
        failed = BackendError("history unavailable", status_code=502)
        turn.room.find_message_by_request_id = Mock(
            return_value=None, side_effect=failed if gone == "lookup-fails" else None
        )
        assert turn.call(1) == DAILY
    assert len(turn.room.posts) == 1


@pytest.mark.parametrize("path", MANAGERS)
@pytest.mark.parametrize("old", ["refusal", "answer"])
def test_a_saved_outcome_does_not_change_the_limit_state(tmp_path, monkeypatch, path, old):
    """The receipt repeats what Dot said then. Only what Dot says now may change the reported limit."""
    seen = []
    monkeypatch.setattr(dot_limits, "remember", lambda *_, **__: seen.append("refused"))
    monkeypatch.setattr(dot_limits, "room_success", lambda *_: seen.append("served"))
    turn = Keyed(tmp_path, path)
    if old == "refusal":
        turn.answers, turn.pushes = [], [DAILY]
    first, state = (DAILY, "refused") if old == "refusal" else (None, "served")
    assert turn.call(0) == first and seen == [state]
    assert turn.call(1) == first and seen == [state]


def test_a_refusal_first_seen_by_a_retry_changes_the_limit_state(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(dot_limits, "remember", lambda *_, **__: seen.append("refused"))
    monkeypatch.setattr(dot_limits, "room_success", lambda *_: seen.append("served"))
    turn = Keyed(tmp_path, "delegate")
    assert turn.call(0) is None
    _dot(turn.room, turn.post, "refused", DAILY)
    assert [turn.call(1), turn.call(2)] == [DAILY, DAILY] and seen == ["served", "refused"]


@pytest.mark.parametrize("gone", ["refusal-row", "not-on-the-page", "lookup-fails"])
def test_a_refused_correction_withdraws_the_cached_answer(tmp_path, gone):
    turn = Keyed(tmp_path, "delegate")
    replies = iter([BROKEN, SINGLE])
    respond = turn.room.on_post

    def next_reply(post):
        turn.answers = [next(replies)]
        respond(post)

    turn.room.on_post = next_reply

    def call(i):
        turn.socks[i].ready()
        turn.socks[i].live("old", "completed", False)
        request = protocol()
        result = turn.managers[i].delegate(
            request.prompt, protocol=request, mode="room", timeout=8, idempotency_key="key"
        )
        return result.get("error_code")

    assert call(0) is None and len(turn.room.posts) == 2
    _dot(turn.room, turn.room.messages[2]["id"], "refused", DAILY)
    assert call(1) == DAILY
    if gone == "refusal-row":
        turn.room.messages.pop()
    else:
        failed = BackendError("history unavailable", status_code=502)
        turn.room.find_message_by_request_id = Mock(
            return_value=None, side_effect=failed if gone == "lookup-fails" else None
        )
    assert [call(2), call(0)] == [DAILY, DAILY] and len(turn.room.posts) == 2


@pytest.mark.parametrize("path", MANAGERS)
@pytest.mark.parametrize("damage", ["truncated", "null-row", "other-key", "missing"])
def test_without_its_receipt_an_answer_is_not_repeated(tmp_path, path, damage):
    turn = Keyed(tmp_path, path)
    assert turn.call(0) is None
    saved = json.loads(turn.receipt.read_text())
    if damage == "missing":
        turn.receipt.unlink()
    elif damage == "truncated":
        turn.receipt.write_text("{")
    else:
        turn.receipt.write_text(json.dumps({**saved, **({"row": None} if damage == "null-row" else {"key": "x"})}))
    uncertain = 500 if path == "messages" else "room_send_uncertain"
    assert [turn.call(0), turn.call(1)] == [uncertain, uncertain]
    assert len(turn.room.posts) == 1


@pytest.mark.parametrize("path", MANAGERS)
def test_an_old_receipt_index_is_ignored(tmp_path, path):
    turn = Keyed(tmp_path, path)
    folder = tmp_path / ".dot_bridge"
    folder.mkdir(exist_ok=True)
    (folder / "room-replies.json").write_text("null")
    (folder / "room-replies.good.json").write_text("{")
    assert turn.call(0) is None
    _dot(turn.room, turn.post, "refused", DAILY)
    assert [turn.call(1), turn.call(2), turn.call(0)] == [DAILY] * 3
    assert len(turn.room.posts) == 1


def test_an_older_receipt_reads_the_refusal_again(tmp_path):
    turn = Keyed(tmp_path, "delegate")
    assert turn.call(0) is None
    answer = turn.receipt.read_bytes()
    _dot(turn.room, turn.post, "refused", DAILY)
    assert turn.call(1) == DAILY
    turn.receipt.write_bytes(answer)
    assert turn.call(2) == DAILY


@pytest.mark.parametrize("path", MANAGERS)
@pytest.mark.parametrize("later", ["nothing", "other-thread", "unlinked", "next-turn"])
def test_a_retry_repeats_a_good_answer(tmp_path, path, later):
    turn = Keyed(tmp_path, path)
    assert turn.call(0) is None
    if later == "next-turn":
        turn.room.add("u-me", "another question")
    if later != "nothing":
        _dot(turn.room, "other-post" if later == "other-thread" else None, "refused", DAILY)
    assert [turn.call(1), turn.call(0)] == [None, None]
    assert len(turn.room.posts) == 1


def test_a_short_replay_is_uncertain_unless_it_shows_a_refusal(tmp_path):
    turn = Keyed(tmp_path, "delegate")
    turn.answers = ["one", "two"]
    assert turn.call(0) is None
    removed = turn.room.messages.pop()
    assert turn.call(1) == "room_send_uncertain"
    turn.room.messages.append(removed)
    assert turn.call(1) is None
    turn.room.messages.pop()
    _dot(turn.room, turn.post, "refused", DAILY)
    assert turn.call(2) == DAILY


# --- Cancellation --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("code", [None, DAILY])
@pytest.mark.parametrize("path", ["delegate", "project"])
def test_a_cancelled_turn_returns_its_record(tmp_path, path, code):
    room, sock, stop = FakeRoom(tmp_path), ScriptedWs(), threading.Event()
    sock.ready()
    sock.live("old", "completed", False)
    stored = room.read_all_after

    def read(*args, **kwargs):
        rows = stored(*args, **kwargs)
        if rows and not stop.is_set():
            # The cancellation arrives while this read is open.
            stop.set()
            time.sleep(0.35)
        return rows

    room.read_all_after = read

    def respond(post):
        _dot(room, post["id"], "text", code)
        sock.live("mine", "in_progress", True)

    room.on_post = respond
    if path == "delegate":
        result = _manager(room, sock).delegate("ping", mode="room", timeout=4, cancel_event=stop)
    else:
        result = _project(room, sock).run("project", "ping", plane="room", dot="Intern", timeout=4, cancel_event=stop)
    assert result["status"] == "cancelled" and result["message_id"] and not result.get("text")
