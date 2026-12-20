# SPDX-License-Identifier: 0BSD
"""The shared room outcome against the REV-H18c reproductions, through the real consumers.

Each finding of `rev-h18c.md` has a named test here. The fixtures are synthetic room histories, pushes
and disk receipts: they assert local reconciliation only, never how often a shape occurs in external
traffic. Paths: the delegation manager, a project session, HTTP Messages (or Responses) and the dots
coordinator. The generated cases and their counterexamples are in `test_h18d_generated.py`.
"""

from __future__ import annotations

import copy
import json
import threading
from unittest.mock import Mock

import pytest
from provider_harness import Harness
from test_h18b_room_outcome import INFO, PATHS, VALID, _coordinator, _dot, _drive
from test_h18c_room_outcome import MESSAGES_BODY, D, _backend, _invoke, _ok, _refusal, _timeout_turn
from test_r17_p7 import BROKEN, SINGLE, protocol
from test_room_transport import FAST, ROOM, FakeRoom, ScriptedWs, _manager

from dot_bridge import delegate, room_outcome, sessions, ws
from dot_bridge.errors import BackendError, BridgeError
from dot_bridge.http_server import _room_text_or_raise

# --- Blocker 1: a corrected answer survives a saved refusal of its correction post -------------------------


def test_cached_correction_never_overrides_a_saved_refusal(tmp_path):
    room = FakeRoom(tmp_path)
    texts = iter([BROKEN, SINGLE])
    sockets = [ScriptedWs() for _ in range(3)]
    managers = [_manager(room, s) for s in sockets]

    def respond(post):
        _dot(room, post["id"], next(texts))
        sockets[0].live(post["id"], "completed", False)

    room.on_post = respond

    def invoke(i):
        turn = protocol()
        sockets[i].ready()
        sockets[i].live("old", "completed", False)
        r = managers[i].delegate(turn.prompt, protocol=turn, mode="room", timeout=8, idempotency_key="correct")
        return r["status"], r.get("error_code")

    assert invoke(0) == ("completed", None) and len(room.posts) == 2
    # Manager B recovers the key and saves a daily notice linked to the correction post.
    _dot(room, room.messages[2]["id"], "daily", D)
    assert invoke(1)[1] == D
    room.messages.pop()
    assert invoke(2)[1] == D
    assert invoke(0)[1] == D
    assert len(room.posts) == 2


def test_receipt_check_reads_the_correction_post():
    token = delegate.room_idempotency_token(ROOM, "k")
    assert delegate.correction_token(token) != token
    assert delegate.correction_token(token) == delegate.correction_token(token)


# --- Blocker 2: an unreadable receipt never authorizes a cached success ------------------------------------


@pytest.mark.parametrize("path", ["delegate", "messages"])
def test_unreadable_receipt_never_shares_a_cached_completion(tmp_path, path):
    room = FakeRoom(tmp_path)
    sockets = [ScriptedWs() for _ in range(3)]
    managers = [_manager(room, s) for s in sockets]

    def respond(post):
        _dot(room, post["id"], "answer")
        sockets[0].live("mine", "completed", False)

    room.on_post = respond

    def run(i):
        sockets[i].ready()
        sockets[i].live("old", "completed", False)
        return _invoke(tmp_path, path, room, sockets[i], key="cache", manager=managers[i])

    assert run(0) == _ok(path)
    _dot(room, room.messages[0]["id"], "refused", D)
    assert run(1) == _refusal(path)
    room.messages.pop()
    (shard,) = (tmp_path / ".dot_bridge" / "room-replies").glob("*.json")
    shard.write_text("{")
    # The verified rolling view still records the refusal: both the fresh and the caching manager refuse.
    assert run(2) == _refusal(path)
    assert run(0) == _refusal(path)
    assert len(room.posts) == 1


@pytest.mark.parametrize(
    "damage",
    ["truncated", "wrong-key", "bad-version", "empty-row", "bad-count", "bad-notices", "bad-item", "range-marker"],
)
def test_unreadable_receipt_without_a_saved_refusal_is_unknown(tmp_path, damage):
    room = FakeRoom(tmp_path)
    sock = ScriptedWs()
    mgr = _manager(room, sock)

    def respond(post):
        _dot(room, post["id"], "answer")
        sock.live("mine", "completed", False)

    room.on_post = respond
    sock.ready()
    sock.live("old", "completed", False)
    assert _invoke(tmp_path, "delegate", room, sock, key="k", manager=mgr) is None
    assert delegate.saved_refusal(room, ROOM, "k") == delegate.CLEAR
    (shard,) = (tmp_path / ".dot_bridge" / "room-replies").glob("*.json")
    envelope = json.loads(shard.read_bytes())
    if damage == "wrong-key":
        envelope["key"] = "other"
    elif damage == "bad-version":
        envelope["version"] = True
    elif damage == "empty-row":
        envelope["row"] = {}
    elif damage == "bad-count":
        envelope["row"]["count"] = -1
    elif damage == "bad-notices":
        envelope["row"]["notices"] = None
    elif damage == "bad-item":
        envelope["row"]["notices"] = [["invalid", "info"]]
    elif damage == "range-marker":
        envelope["row"]["replies"] = delegate.REFUSED_RANGE
    shard.write_text("{" if damage == "truncated" else json.dumps(envelope))
    assert delegate.saved_refusal(room, ROOM, "k") == delegate.UNKNOWN
    # The caching manager takes the receipt path, which cannot verify the receipt: a typed failure.
    sock.ready()
    sock.live("old", "completed", False)
    assert _invoke(tmp_path, "delegate", room, sock, key="k", manager=mgr) == "room_send_uncertain"
    assert len(room.posts) == 1


# --- Blocker 3, Major 9: notice ancestry is independent of the text boundary --------------------------------


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    "shape", ["after-boundary", "earlier-child", "space-daily", "filtered-tie-first", "filtered-tie-last"]
)
def test_one_read_shapes(tmp_path, path, shape):
    def build(room, post, normal):
        p = post["id"]
        _dot(room, p, normal)
        if shape == "space-daily":
            _dot(room, p, "daily", " " + D + " ")
        elif shape.startswith("filtered"):
            # A same-ID, same-stamp system message_error copy is no observation of the visible daily notice.
            m = _dot(room, p, "daily", D, system=True)
            error = dict(m, content={"type": "message_error"}, message_metadata={})
            room.messages.insert(-1, error) if shape.endswith("first") else room.messages.append(error)
        else:
            if shape == "after-boundary":
                _dot(room, "other", "different thread")
            parent = _dot(room, p, "progress")
            child = _dot(room, parent["id"], "daily", D)
            child["reply_root_message_id"] = p
            if shape == "earlier-child":
                child["created_at"], parent["created_at"] = parent["created_at"], child["created_at"]

    assert _drive(tmp_path, path, build)[:2] == ("failed", D)


@pytest.mark.parametrize("with_foreign", [False, True])
def test_coordinator_searches_past_a_foreign_row_in_a_later_wait(tmp_path, with_foreign):
    room = FakeRoom(tmp_path)
    post = room.add("u-me", "sent")["id"]
    prev = _dot(room, post, "progress", INFO)["id"]
    original = room.read_all_after

    def read(room_id, after, **kw):
        if after == prev and len(room.messages) == 2:
            if with_foreign:
                _dot(room, "other-post", "foreign")
            _dot(room, prev, VALID)
        return original(room_id, after, **kw)

    room.read_all_after = read
    sock = Mock()
    sock.stream_events.return_value = iter([])
    assert _coordinator(room, sock, post)[0] == "a\nok"


# --- Blocker 5: a short replay keeps the refusal of a surviving, verified post ------------------------------


@pytest.mark.parametrize("path", ["delegate", "project", "messages"])
def test_short_replay_keeps_a_refusal(tmp_path, path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()

    def respond(post):
        _dot(room, post["id"], "one")
        _dot(room, post["id"], "two")
        sock.live("mine", "completed", False)

    room.on_post = respond

    def run():
        sock.ready()
        sock.live("old", "completed", False)
        return _invoke(tmp_path, path, room, sock, key="range")

    a = run()
    original = copy.deepcopy(room.messages)
    room.messages.pop()
    room.messages[-1]["message_metadata"]["server_notice"] = D
    b = run()
    room.messages[:] = original
    c = run()
    assert (a, b, c) == (_ok(path), _refusal(path), _refusal(path))
    assert len(room.posts) == 1


def test_short_replay_without_a_refusal_stays_uncertain(tmp_path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()

    def respond(post):
        _dot(room, post["id"], "one")
        _dot(room, post["id"], "two")
        sock.live("mine", "completed", False)

    room.on_post = respond

    def run():
        sock.ready()
        sock.live("old", "completed", False)
        return _invoke(tmp_path, "delegate", room, sock, key="range")

    assert run() is None
    removed = room.messages.pop()
    assert run() == "room_send_uncertain"
    room.messages.append(removed)
    assert run() is None


# --- Blocker 6: failed reads keep the evidence already delivered --------------------------------------------


@pytest.mark.parametrize("path", ["delegate", "project", "messages"])
def test_timeout_on_page_two_keeps_page_one(tmp_path, path):
    clients = []

    def factory(room, original):
        cli = _backend(tmp_path, lambda req: None)
        clients.append(cli)

        def page(room_id, after, **kw):
            if after == "next-page":
                raise BackendError("history timeout", status_code=504)
            return {"items": original(room_id, after), "next_cursor": "next-page"}

        cli.read_messages_raw = page
        return cli.read_all_after

    try:
        assert _timeout_turn(tmp_path, path, "read", factory) == (_refusal(path),) * 2
    finally:
        for c in clients:
            c.close()


@pytest.mark.parametrize("path", ["delegate", "project", "messages"])
def test_bad_gateway_after_a_refusal_keeps_it(tmp_path, path):
    def factory(room, original):
        calls = []

        def read(*a, **kw):
            if not calls:
                calls.append(True)
                return original(*a, **kw)
            raise BackendError("history unavailable", status_code=502)

        return read

    assert _timeout_turn(tmp_path, path, "read", factory) == (_refusal(path),) * 2


def test_bad_gateway_without_evidence_stays_an_error(tmp_path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()

    def respond(post):
        _dot(room, post["id"], "ordinary answer")
        sock.live("mine", "completed", False)

        def read(*a, **kw):
            raise BackendError("history unavailable", status_code=502)

        room.read_all_after = read

    room.on_post = respond
    sock.ready()
    sock.live("old", "completed", False)
    code = _invoke(tmp_path, "delegate", room, sock)
    assert code not in (None, D)


@pytest.mark.parametrize("short", [True, False])
def test_project_retry_keeps_a_refusal(tmp_path, short):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    original = room.read_all_after

    def respond(post):
        _dot(room, post["id"], "one")
        _dot(room, post["id"], "two", None if short else D)
        sock.live("mine", "completed" if short else "in_progress", not short)
        calls = []

        def read(*a, **kw):
            if not calls:
                calls.append(1)
                return original(*a, **kw)
            raise BackendError("read unavailable", status_code=502)

        if not short:
            room.read_all_after = read

    room.on_post = respond

    def run():
        sock.ready()
        sock.live("old", "completed", False)
        try:
            return _invoke(tmp_path, "project", room, sock, key="retry")
        except BridgeError as exc:
            return exc.code

    result = [run()]
    if short:
        removed = room.messages.pop()
        room.messages[-1]["message_metadata"]["server_notice"] = D
        result.append(run())
        room.messages[-1]["message_metadata"].pop("server_notice")
        room.messages.append(removed)
    else:
        room.read_all_after = original
        room.messages[-1]["message_metadata"].pop("server_notice")
    result.append(run())
    assert result[-2:] == [D, D]
    assert len(room.posts) == 1


# --- Blocker 7, Major 12, Major 13: WebSocket envelopes ------------------------------------------------------


def _frame(shape, post):
    outer_room, inner_room = (ROOM, "foreign-room") if shape == "own-outer" else ("foreign-room", ROOM)
    m = {"message_metadata": {"server_notice": D}, "id": "n", "reply_to_message_id": post}
    b = {"type": ws.EV_MESSAGE_ADD, "room_id": ROOM, "message": m}
    if "outer" in shape:
        b["room_id"] = outer_room
        inner = {"id": "other", "message_metadata": {"server_notice": INFO}}
        b["payload"] = {"type": ws.EV_MESSAGE_ADD, "room_id": inner_room, "message": inner}
    if shape == "message-error":
        m.update(role="system", content={"type": "message_error"})
    if shape == "space-daily":
        m["message_metadata"]["server_notice"] = " " + D + " "
    return ws.parse_ws_frames(json.dumps([{"topic": "calpico-messaging", "payload": b}]))


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("shape", ["own-outer", "foreign-outer", "message-error", "space-daily"])
def test_pushed_envelopes(tmp_path, path, shape):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)
    if path == "dots":
        p = room.add("u-me", "post")["id"]

        def events(**kw):
            _dot(room, p, VALID)
            yield from _frame(shape, p)

        sock.stream_events = events
        try:
            _coordinator(room, sock, p)
            code = None
        except BridgeError as exc:
            code = exc.code
    else:

        def respond(post):
            for ev in _frame(shape, post["id"]):
                sock.q.put(ev)
            _dot(room, post["id"], "answer")
            sock.live("mine", "completed", False)

        room.on_post = respond
        code = _invoke(tmp_path, path, room, sock)
        code = {200: None, 429: D}.get(code, code)
    assert code == (D if shape in ("own-outer", "space-daily") else None)


def test_each_notice_keeps_its_own_envelope_room():
    (event,) = _frame("own-outer", "post")
    rooms = {n.code: n.room for n in event.notices}
    assert rooms == {D: ROOM, INFO: "foreign-room"}
    assert ws.notice_in_room(next(n for n in event.notices if n.code == D), event, ROOM)
    (event,) = _frame("message-error", "post")
    assert event.notices == ()


@pytest.mark.parametrize("where", ["metadata", "top-level"])
def test_padded_codes(where):
    padded = " " + D + " "
    message = {"message_metadata": {"server_notice": padded}} if where == "metadata" else {"server_notice": padded}
    from dot_bridge.messages import notice_code

    # The daily refusal still counts only in message_metadata.
    assert notice_code(message) == (D if where == "metadata" else None)
    assert notice_code({"message_metadata": {"server_notice": " " + INFO + " "}}) == INFO


# --- Major 8: an unreferenced replacement never poisons a successful receipt --------------------------------


@pytest.mark.parametrize("path", ["delegate", "project", "messages"])
def test_unreferenced_replacement_is_not_a_permanent_refusal(tmp_path, path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()

    def respond(post):
        _dot(room, post["id"], "the original answer")
        sock.live("mine", "completed", False)

    room.on_post = respond

    def run():
        sock.ready()
        sock.live("old", "completed", False)
        try:
            return _invoke(tmp_path, path, room, sock, key="same-answer")
        except BridgeError as exc:
            return exc.code

    a = run()
    saved = copy.deepcopy(room.messages)
    room.messages.pop()
    _dot(room, None, "daily", D)
    b = run()
    room.messages[:] = saved
    c = run()
    assert a == _ok(path)
    assert b in (500, "room_send_uncertain")
    assert c == _ok(path)
    assert len(room.posts) == 1


# --- Major 10: project HTTP keeps cancellation before a refusal ---------------------------------------------


def test_project_http_cancellation_beats_a_refusal(tmp_path):
    """The real project Responses request: the session says cancelled, so the route never says 429."""
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)
    h = Harness(tmp_path, force_plane="room")
    p = sessions.ProjectSessionManager(room, Mock(), ws_client=sock)
    p.model_resolver.resolve.return_value = ("model", "low", None)
    p.model_resolver.get_catalog.return_value = []
    p.room_timing = FAST
    running = p.run
    events, results = [], []

    def run(*a, **kw):
        events.append(kw["cancel_event"])
        results.append(running(*a, **kw))
        return results[-1]

    p.run = run
    h.bundle.sessions = p
    original = room.read_all_after

    def read(*a, **kw):
        rows = original(*a, **kw)
        if rows:
            events[0].set()
        return rows

    room.read_all_after = read

    def respond(post):
        _dot(room, post["id"], "daily", D)
        sock.live("mine", "in_progress", True)

    room.on_post = respond
    try:
        body = {"model": MESSAGES_BODY["model"], "input": "hi", "project_id": "project"}
        r = h.post("/v1/responses", body, headers={"anthropic-version": "2023-06-01"})
    finally:
        h.stop()
    assert events and results and results[0]["status"] == "cancelled"
    assert r.status_code != 429


def test_room_mapping_keeps_cancellation_before_a_refusal():
    from dot_bridge.http_server import _GenerationCancelled

    with pytest.raises(_GenerationCancelled):
        _room_text_or_raise({"status": "cancelled", "server_notice": D, "error_code": "cancelled"})
    with pytest.raises(BridgeError) as exc:
        _room_text_or_raise({"status": "failed", "server_notice": D, "error_code": D})
    assert exc.value.code == D


@pytest.mark.parametrize("path", ["project", "delegate"])
def test_session_cancellation_beats_a_refusal(tmp_path, path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)
    stop = threading.Event()
    manager = _manager(room, sock)
    original = room.read_all_after

    def read(*a, **kw):
        result = original(*a, **kw)
        if result:
            stop.set()
            # The delegation's own event, as DelegationManager.cancel sets it first. An outside event reaches
            # the record through an observer every 0.1 s, so it would race this fast turn.
            for rec in list(manager._records.values()):
                rec.cancel_event.set()
        return result

    room.read_all_after = read

    def respond(post):
        _dot(room, post["id"], "daily", D)
        sock.live("mine", "in_progress", True)

    room.on_post = respond
    if path == "project":
        p = sessions.ProjectSessionManager(room, Mock(), ws_client=sock)
        p.model_resolver.resolve.return_value = ("model", "low", None)
        p.room_timing = FAST
        r = p.run("project", "ping", plane="room", dot="Intern", timeout=4, cancel_event=stop)
    else:
        r = manager.delegate("ping", mode="room", timeout=4)
    assert r["status"] == "cancelled"


# --- Major 11: a zero-count refusal is rollback safe -------------------------------------------------------


def test_zero_count_refusal_is_rejected_by_the_released_zero_count_check(tmp_path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()

    def respond(post):
        sock.q.put(ws.PushEvent("topic", ws.EV_MESSAGE_ADD, ROOM, {"reply_to": post["id"]}, server_notice=D))
        sock.live("mine", "completed", False)

    room.on_post = respond
    sock.ready()
    sock.live("old", "completed", False)
    assert _invoke(tmp_path, "delegate", room, sock, key="zero") == D
    (shard,) = (tmp_path / ".dot_bridge" / "room-replies").glob("*.json")
    row = json.loads(shard.read_text())["row"]
    assert row["count"] == 0 and row["refused"] is True
    # 0.1.16 raises room_send_uncertain for a zero-count row whose `replies` is not the empty digest.
    assert row["replies"] == delegate.REFUSED_RANGE != delegate._digest(None)
    # This version still reads it as the final refusal, even after an ordinary reply appears.
    _dot(room, room.messages[0]["id"], "ordinary")
    sock.ready()
    sock.live("old", "completed", False)
    assert _invoke(tmp_path, "delegate", room, sock, key="zero") == D
    assert len(room.posts) == 1


# --- Minor 14: first-observed notice order across transports -----------------------------------------------


def test_notices_are_listed_in_arrival_order(tmp_path):
    room = FakeRoom(tmp_path)
    p = room.add("u-me", "post")["id"]
    sock = Mock()

    def events(**kw):
        yield ws.PushEvent(
            "topic", ws.EV_HEARTBEAT, ROOM, {"message": {"id": "A", "reply_to": p}}, server_notice="first"
        )
        b = room.add("u-dot", "OK")
        b["message_metadata"]["server_notice"] = "second"
        b["reply_to_message_id"] = p
        yield ws.PushEvent("topic", ws.EV_MESSAGE_ADD, ROOM, {})

    sock.stream_events.side_effect = events
    telemetry = {}
    dot = {"id": "dot-1", "display_name": "Intern"}
    ws.wait_for_dot_reply(room, dot=dot, room_id=ROOM, after=p, wait_seconds=2, ws_client=sock, telemetry_out=telemetry)
    assert telemetry["server_notices"] == ["first", "second"]


def test_evidence_order_follows_observation():
    evidence = room_outcome.TurnEvidence("post")
    evidence.add_push(room_outcome.PushNotice("first", "A", "post"))
    row = {"id": "B", "role": "assistant", "reply_to_message_id": "post", "server_notice": "second"}
    evidence.select([row], {}, "Dot")
    assert evidence.outcome().notices == ("first", "second")


# --- Note: an ID-less linked daily row beside a normal answer -----------------------------------------------


@pytest.mark.parametrize("path", PATHS)
def test_idless_daily_row_refuses(tmp_path, path):
    def build(room, post, normal):
        _dot(room, post["id"], normal)
        _dot(room, post["id"], "refused", D)["id"] = None

    assert _drive(tmp_path, path, build)[:2] == ("failed", D)
