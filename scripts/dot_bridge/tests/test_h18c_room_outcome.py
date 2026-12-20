# SPDX-License-Identifier: 0BSD
"""The shared room outcome against the REV-H18b reproductions, through the real consumers.

Each case reaches the delegation manager, a project session, HTTP Messages and, where the shape
applies, the dots coordinator. The shapes are synthetic: null references, tied copies, equal creation
times, edits and timeouts. They assert local reconciliation only, never the frequency of any shape in
external traffic. Codes are literal so that the module also runs against releases without room_outcome.
"""

from __future__ import annotations

import json
import time
from unittest.mock import Mock

import httpx
import pytest
from provider_harness import CATALOG, Harness
from test_h18b_room_outcome import INFO, PATHS, VALID, U, _coordinator, _dot, _drive
from test_room_transport import FAST, ROOM, FakeRoom, ScriptedWs, _backend, _manager

from dot_bridge import messages, sessions, ws
from dot_bridge.errors import BackendError, BridgeError

D = "orbit_daily_limit"
MESSAGES_BODY = {"model": CATALOG[0]["slug"], "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}


def _invoke(tmp_path, path, room, sock, *, key=None, manager=None, timeout=4):
    """One turn through `path`. Returns the error code, None for success, or the HTTP status for Messages."""
    if path == "messages":
        h = Harness(tmp_path, force_plane="room")
        h.bundle.delegates = manager or _manager(room, sock)
        headers = {"anthropic-version": "2023-06-01", **({"Idempotency-Key": key} if key else {})}
        try:
            return h.post("/v1/messages", MESSAGES_BODY, headers=headers).status_code
        finally:
            h.stop()
    if path == "delegate":
        mgr = manager or _manager(room, sock)
        r = mgr.delegate("ping", mode="room", timeout=timeout, idempotency_key=key)
        if r["status"] in ("queued", "running"):
            # A loaded host can outlast the caller's wait; the verdict is the finished record's.
            r = mgr.status(r["id"], wait=True, timeout=30)
    else:
        p = sessions.ProjectSessionManager(room, Mock(), ws_client=sock)
        p.model_resolver.resolve.return_value = ("model", "low", None)
        p.room_timing = FAST
        r = p.run("project", "ping", plane="room", dot="Intern", timeout=timeout, idempotency_key=key)
    if r["status"] != "completed":
        assert r["complete"] is False
    if r.get("error_code") in (D, U):
        assert not r.get("messages") and not r.get("text")
    # Never read an unfinished or unexplained status as success.
    return None if r["status"] == "completed" else (r.get("error_code") or r["status"])


def _ok(path):
    return 200 if path == "messages" else None


def _refusal(path):
    return 429 if path == "messages" else D


# --- Blocker 1: a cached completion must not override a saved refusal --------------------------------------


@pytest.mark.parametrize("mode", ["direct", "http"])
def test_cached_completion_never_overrides_a_saved_refusal(tmp_path, mode):
    room = FakeRoom(tmp_path)
    current = [None]

    def respond(post):
        _dot(room, post["id"], "original")
        current[0].live("mine", "completed", False)

    room.on_post = respond
    socks = [ScriptedWs(), ScriptedWs(), ScriptedWs()]
    managers = {id(s): _manager(room, s) for s in socks}

    def invoke(sock):
        current[0] = sock
        sock.ready()
        sock.live("old", "completed", False)
        if mode == "http":
            return _invoke(tmp_path, "messages", room, sock, key="stale", manager=managers[id(sock)])
        r = managers[id(sock)].delegate("ping", mode="room", timeout=4, idempotency_key="stale")
        return r.get("error_code") or r["status"]

    a, b, c = socks
    sequence = [invoke(a)]
    # A separate daily notice replying to the post: manager B recovers the key and saves the refusal.
    _dot(room, room.messages[0]["id"], "daily", D)
    sequence.append(invoke(b))
    room.messages.pop()
    sequence += [invoke(c), invoke(a)]
    assert len(room.posts) == 1
    assert sequence == ([200, 429, 429, 429] if mode == "http" else ["completed", D, D, D])


# --- Blocker 2, Major live events, Minor extractor: pushed notice shapes -----------------------------------

PUSH_SHAPES = ["null", "omitted", "empty", "empty-object", "foreign", "matched", "error", "heartbeat", "noid", "mixed"]


def _push_frame(shape, post):
    msg = dict(id="notice", message_metadata={"server_notice": D})
    if shape == "null":
        msg.update(reply_to_message_id=None, reply_root_message_id=None)
    if shape == "empty":
        msg.update(reply_to="")
    if shape == "empty-object":
        msg.update(reply_to={}, root_message_id="  ")
    if shape == "foreign":
        msg.update(reply_to="other")
    if shape in ("matched", "heartbeat", "error"):
        msg.update(reply_to=post)
    if shape == "noid":
        msg.pop("id")
    event = {"heartbeat": ws.EV_HEARTBEAT, "error": ws.EV_LIVE_ERROR}.get(shape, ws.EV_MESSAGE_ADD)
    payload = dict(type=event, room_id=ROOM, message=msg)
    if shape == "mixed":
        # The outer envelope owns a daily message; the nested envelope owns an informational one.
        inner = dict(id="info", reply_to=post, message_metadata={"server_notice": INFO})
        payload["payload"] = dict(type=event, room_id=ROOM, message=inner)
    return ws.parse_ws_frames(json.dumps([dict(topic="calpico-messaging", payload=payload)]))


@pytest.mark.parametrize("shape", PUSH_SHAPES)
@pytest.mark.parametrize("path", PATHS)
def test_pushed_notice_shapes(tmp_path, path, shape):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)
    if path == "dots":
        post = room.add("u-me", "sent")["id"]

        def events(**_):
            _dot(room, post, VALID)
            yield from _push_frame(shape, post)

        sock.stream_events = events
        try:
            _coordinator(room, sock, post)
            code = None
        except BridgeError as exc:
            code = exc.code
    else:

        def respond(p):
            for ev in _push_frame(shape, p["id"]):
                sock.q.put(ev)
            _dot(room, p["id"], "valid reply")
            sock.live("mine", "completed", False)

        room.on_post = respond
        code = _invoke(tmp_path, path, room, sock)
        code = {200: None, 429: D}.get(code, code)
    assert code == (None if shape == "foreign" else D)


def test_rest_and_websocket_share_one_typed_extractor():
    shapes = [
        {"message_metadata": {"server_notice": D}},
        {"server_notice": D},
        {"server_notice": INFO},
        {"message_metadata": {"server_notice": " " + INFO + " "}},
        {"message_metadata": {"server_notice": None}, "server_notice": INFO},
        {},
    ]
    for message in shapes:
        rest = messages.notice_code(message)
        assert ws._extract_server_notice({"message": message}) == rest
        assert ws._extract_server_notice(message) == rest
        frame = json.dumps(dict(topic="t", payload=dict(type=ws.EV_MESSAGE_ADD, room_id=ROOM, message=message)))
        (event,) = ws.parse_ws_frames(frame)
        assert event.server_notice == rest
        assert [n.code for n in event.notices] == ([rest] if rest else [])


def test_nested_envelopes_keep_each_owner_with_its_code():
    outer = dict(id="a", message_metadata={"server_notice": D})
    inner = dict(id="b", reply_to="post", message_metadata={"server_notice": INFO})
    payload = dict(type=ws.EV_MESSAGE_ADD, room_id=ROOM, message=outer, payload=dict(message=inner))
    (event,) = ws.parse_ws_frames(json.dumps(dict(topic="t", payload=payload)))
    owners = {(n.message_id, n.code, n.parent) for n in event.notices}
    assert owners == {("a", D, None), ("b", INFO, "post")}
    assert event.server_notice == D


# --- Blocker 3: the coordinator keeps a direct reply to the previous accepted message ---------------------


@pytest.mark.parametrize("shape", ["rootless-report", "rootless-daily", "rooted-daily", "rooted-report"])
def test_coordinator_direct_reply_to_previous_message(tmp_path, shape):
    room = FakeRoom(tmp_path)
    post = room.add("u-me", "sent")["id"]
    prev = _dot(room, post, "progress", INFO)["id"]
    original = room.read_all_after

    def read(room_id, after, **kw):
        if after == prev and len(room.messages) == 2:
            if "daily" in shape:
                _dot(room, None, VALID)
                m = _dot(room, prev, "refused", D)
            else:
                m = _dot(room, prev, VALID)
            if shape.startswith("rooted"):
                m["reply_root_message_id"] = post
        return original(room_id, after, **kw)

    room.read_all_after = read
    sock = Mock()
    sock.stream_events.return_value = iter([])
    try:
        outcome = _coordinator(room, sock, post)[0]
    except BridgeError as exc:
        outcome = exc.code
    assert outcome == (D if "daily" in shape else "a\nok")


# --- Blocker 4: a timeout exception keeps the evidence and saves the receipt -------------------------------


def _timeout_turn(tmp_path, path, source, read_factory):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    original = room.read_all_after

    def respond(post):
        m = _dot(room, post["id"], "ordinary answer")
        if source == "read":
            m["message_metadata"]["server_notice"] = D
        if source == "push":
            sock.q.put(ws.PushEvent("topic", ws.EV_MESSAGE_ADD, ROOM, {"reply_to": post["id"]}, server_notice=D))
        sock.live("mine", "in_progress", True)
        time.sleep(0.055)
        room.read_all_after = read_factory(room, original)

    room.on_post = respond

    def invoke():
        sock.ready()
        sock.live("mine" if room.posts else "old", "completed", False)
        return _invoke(tmp_path, path, room, sock, key="timeout", timeout=3)

    first = invoke()
    room.read_all_after = original
    room.messages[-1]["message_metadata"].pop("server_notice", None)
    second = invoke()
    assert len(room.posts) == 1
    return first, second


def _gateway_timeouts(source):
    def factory(room, original):
        calls = [0]

        def read(room_id, after, **kw):
            calls[0] += 1
            if calls[0] == 1 and source == "read":
                return original(room_id, after, **kw)
            raise BackendError("history timeout", status_code=504)

        return read

    return factory


@pytest.mark.parametrize("source", ["push", "read"])
@pytest.mark.parametrize("path", ["delegate", "project", "messages"])
def test_timeout_keeps_refusal_evidence(tmp_path, path, source):
    assert _timeout_turn(tmp_path, path, source, _gateway_timeouts(source)) == (_refusal(path),) * 2


@pytest.mark.parametrize("source", ["push", "read"])
@pytest.mark.parametrize("path", ["delegate", "project"])
def test_timeout_keeps_refusal_evidence_with_the_real_reader(tmp_path, path, source):
    clients = []

    def factory(room, original):
        calls = [0]

        def handler(req):
            calls[0] += 1
            if calls[0] == 1 and source == "read":
                return httpx.Response(200, json={"items": original(ROOM, room.messages[0]["id"])})
            raise httpx.ReadTimeout("history timeout", request=req)

        clients.append(_backend(tmp_path, handler))
        return clients[-1].read_all_after

    try:
        assert _timeout_turn(tmp_path, path, source, factory) == (D, D)
    finally:
        for client in clients:
            client.close()


@pytest.mark.parametrize("path", ["delegate", "project"])
def test_timeout_without_evidence_stays_a_timeout(tmp_path, path):
    first, second = _timeout_turn(tmp_path, path, "control", _gateway_timeouts("control"))
    assert (first, second) == ("timeout", None)


# --- Blocker 5 and Major: replay with edits, deletions and rows beyond the saved range ---------------------


@pytest.mark.parametrize("change", ["edited", "appended", "unlinked", "deleted", "control"])
@pytest.mark.parametrize("path", ["delegate", "project", "messages"])
def test_replay_never_downgrades_a_verified_refusal(tmp_path, path, change):
    room, sock = FakeRoom(tmp_path), ScriptedWs()

    def respond(post):
        _dot(room, post["id"], "answer", D if change == "deleted" else None)
        sock.live("mine", "completed", False)

    room.on_post = respond

    def invoke():
        sock.ready()
        sock.live("old", "completed", False)
        return _invoke(tmp_path, path, room, sock, key="recheck")

    a = invoke()
    m = room.messages[-1]
    if change == "edited":
        m["message_metadata"]["server_notice"] = D
        m["updated_at"] = "2026-01-01T00:01:00Z"
    if change == "deleted":
        m["deleted_at"] = "2026-01-01T00:01:00Z"
    if change in ("appended", "unlinked"):
        _dot(room, room.messages[0]["id"] if change == "appended" else None, "refusal", D)
    b = invoke()
    if change == "edited":
        # A newer edit that only drops the metadata is not an authoritative removal.
        m["message_metadata"].pop("server_notice")
        m["updated_at"] = "2026-01-01T00:02:00Z"
    if change in ("appended", "unlinked"):
        room.messages.pop()
    c = invoke()
    assert len(room.posts) == 1
    assert a == (_refusal(path) if change == "deleted" else _ok(path))
    assert b == c == (_refusal(path) if change in ("edited", "deleted", "appended") else _ok(path))


@pytest.mark.parametrize("shape", ["delete", "edit", "added", "ambiguous", "edited-to-refusal", "unchanged", "foreign"])
def test_keyed_retry_after_a_change(tmp_path, shape):
    room, sock = FakeRoom(tmp_path), ScriptedWs()

    def respond(p):
        _dot(room, p["id"], "reply", D if shape in ("delete", "edit") else None)
        sock.live("mine", "completed", False)

    room.on_post = respond

    def run():
        sock.ready()
        sock.live("old", "completed", False)
        r = _manager(room, sock).delegate("ping", mode="room", timeout=3, idempotency_key="retry")
        return r["status"], r.get("error_code")

    run()
    m = room.messages[-1]
    if shape == "delete":
        m["deleted_at"] = "2026-01-01T01:00:00Z"
    if shape == "edit":
        m["content"]["text"] = "different"
        m["message_metadata"].pop("server_notice")
    if shape == "edited-to-refusal":
        m["message_metadata"]["server_notice"] = D
    if shape in ("added", "ambiguous", "foreign"):
        parent = {"added": room.messages[0]["id"], "ambiguous": None, "foreign": "other"}[shape]
        _dot(room, parent, "refused", D)
    second = run()
    assert len(room.posts) == 1
    assert second == (("completed", None) if shape in ("unchanged", "foreign", "ambiguous") else ("failed", D))


# --- Blockers 6, 7 and Major system rows: copies, chains and system rows in one read -----------------------

ROW_SHAPES = [
    "linked-first",
    "foreign-first",
    "system-raw",
    "system-account",
    "filtered-error",
    "same-stamp-link",
    "independent",
]


@pytest.mark.parametrize("shape", ROW_SHAPES)
@pytest.mark.parametrize("path", PATHS)
def test_rows_in_one_read(tmp_path, path, shape):
    def build(room, post, normal):
        p = post["id"]
        if shape.startswith("system"):
            m = _dot(room, p, "secret system", INFO, system=True)
            if shape == "system-raw":
                m["raw_messages"] = []
            else:
                m["account_user_id"] = "u-dot"
            if path == "dots":
                m["content"]["text"] = normal.replace('"ok"', '"secret system"')
            _dot(room, p, normal)
        elif shape == "filtered-error":
            _dot(room, p, normal)
            m = _dot(room, p, "error", D, system=True)
            m["content"]["type"] = "message_error"
        elif shape == "same-stamp-link":
            # A daily child listed before its parent report, at the same creation time.
            a = _dot(room, p, normal)
            b = _dot(room, a["id"], "refused", D)
            b["reply_root_message_id"] = p
            b["created_at"] = a["created_at"]
            room.messages[-2:] = [b, a]
        else:
            _dot(room, p, normal)
            a = _dot(room, "other" if shape != "independent" else p, "info", INFO)
            b = dict(a, reply_to_message_id=p, message_metadata={"server_notice": D})
            room.messages.append(b)
            if shape == "linked-first":
                room.messages[-2:] = [b, a]
            if shape == "independent":
                _dot(room, p, "third", D)

    status, code, detail = _drive(tmp_path, path, build)
    if shape.startswith("system") or shape == "filtered-error":
        assert (status, code) == ("completed", None)
        assert "secret system" not in str(detail)
    elif shape in ("same-stamp-link", "independent"):
        assert (status, code) == ("failed", D)
    else:
        assert (status, code) == ("failed", 500 if path == "messages" else U)


@pytest.mark.parametrize("first", [INFO, D, None])
def test_coordinator_never_certifies_a_contradicted_code(tmp_path, first):
    def build(room, post, normal):
        m = _dot(room, post["id"], normal, first)
        room.messages.append(dict(m, message_metadata={"server_notice": INFO if first == D else D}))

    assert _drive(tmp_path, "dots", build)[:2] == ("failed", U)


# --- Minor: ID-less pushes are keyed by code and references ------------------------------------------------


def test_idless_pushes_keep_their_references(tmp_path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)

    def respond(post):
        for refs in [{}, {}, {"reply_to": post["id"]}, {"reply_to_message_id": None}]:
            sock.q.put(ws.PushEvent("topic", ws.EV_MESSAGE_ADD, ROOM, refs, server_notice=INFO))
        room.add("u-dot", "reply")
        sock.live("mine", "completed", False)

    room.on_post = respond
    r = _manager(room, sock).delegate("ping", mode="room", timeout=4)
    # Two empty pushes and a null reference are one retransmitted notice; the linked push is another.
    assert (r["status"], r["server_notices"]) == ("completed", [INFO, INFO])
