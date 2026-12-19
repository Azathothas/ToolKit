# SPDX-License-Identifier: 0BSD
"""One verdict for a room turn (room_outcome), through the real consumers.

Each case reaches the delegation manager, a project session, HTTP Messages and the dots coordinator
with the real backend reader on a mock transport. The fixtures are synthetic room shapes; they assert
local reconciliation only. Regressions from the REV-H18 review: a linked refusal after another thread,
contradictory copies of one message, typed system notices, the recovered coordinator's cursor, a
WebSocket frame with a report before a refusal, a zero-reply keyed refusal, distinct pushes with one
code and the project analytics code.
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
from test_room_transport import FAST, ROOM, FakeRoom, ScriptedWs, _backend, _manager

from dot_bridge import dot_limits, dots_workers, sessions, ws
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.errors import BridgeError

D = dot_limits.DAILY
INFO = "orbit_subagent_throughput_limit"
# Literal, so the module also runs against releases without room_outcome.
U = "room_outcome_uncertain"
UNCERTAIN_MESSAGE = "The room returned contradictory notices for this turn. Read the room before retrying."
PATHS = ["delegate", "project", "messages", "dots"]


def _dot(room, parent, text, code=None, *, system=False):
    msg = room.add("u-dot", text)
    if parent:
        msg["reply_to_message_id"] = parent
    if code:
        msg["message_metadata"]["server_notice"] = code
    if system:
        msg.pop("account_user_id")
        msg["role"] = "system"
        msg["content"] = {"type": "notice", "text": "System notice text."}
    return msg


def _report(post):
    task = json.loads(post["content"]["text"].splitlines()[-1])
    return json.dumps({"run": task["run"], "workers": [{"name": "a", "answer": "ok", "status": "completed"}]})


def _drive(tmp_path, path, build, *, ledger=None):
    """Run one turn whose Dot messages `build(room, post, normal)` adds. Returns (status, code, detail)."""
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)
    raw_read = room.read_all_after

    def get(req):
        cursor = req.url.params.get("after") or room.messages[0]["id"]
        return httpx.Response(200, json={"items": raw_read(ROOM, cursor)})

    client = _backend(tmp_path, get)
    room.read_all_after = client.read_all_after

    def respond(post):
        build(room, post, _report(post) if path == "dots" else "reply")
        sock.live("mine", "completed", False)

    room.on_post = respond
    try:
        if path == "dots":
            row = dict(helpers=["a"], turn=1, id="alpha", model="model", effort="low", timeout=3)
            try:
                answer = dots_workers.run_dots(
                    SimpleNamespace(backend=room, ws=sock),
                    tmp_path,
                    row,
                    "work",
                    [],
                    threading.Event(),
                    lambda *_: None,
                )
            except BridgeError as exc:
                return "failed", exc.code, None
            return "completed", None, answer[0]
        if path == "messages":
            h = Harness(tmp_path, force_plane="room")
            h.bundle.delegates = _manager(room, sock)
            try:
                body = {"model": CATALOG[0]["slug"], "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
                r = h.post("/v1/messages", body, headers={"anthropic-version": "2023-06-01"})
            finally:
                h.stop()
            data = r.json()
            if r.status_code == 200:
                return "completed", None, data["content"][0]["text"]
            if r.status_code == 429 and data["error"]["type"] == "rate_limit_error":
                assert data["error"]["source"] == "server_notice"
                return "failed", D, data
            return "failed", data["error"].get("code") or r.status_code, data
        if path == "delegate":
            res = _manager(room, sock).delegate("ping", mode="room", dot="Intern", timeout=4)
        else:
            p = sessions.ProjectSessionManager(room, Mock(), ws_client=sock, ledger=ledger)
            p.model_resolver.resolve.return_value = ("model", "low", None)
            p.room_timing = FAST
            res = p.run("project", "ping", plane="room", dot="Intern", timeout=4)
        if res["status"] != "completed":
            assert res["complete"] is False and "System notice" not in str(res) and "07:17" not in str(res)
        return res["status"], res.get("error_code"), res
    finally:
        client.close()


def _refused(outcome):
    assert outcome[:2] == ("failed", D), outcome


# --- Blocker: a linked refusal after a message in another thread (ws.py:727) -------------------------------


@pytest.mark.parametrize("path", PATHS)
def test_linked_refusal_after_unrelated_thread_refuses(tmp_path, path):
    def build(room, post, normal):
        _dot(room, post["id"], normal)
        _dot(room, "other-post", "for someone else")
        _dot(room, post["id"], "Try again at 07:17.", D)

    _refused(_drive(tmp_path, path, build))


@pytest.mark.parametrize("path", PATHS)
def test_unlinked_text_after_unrelated_thread_stays_outside_the_turn(tmp_path, path):
    """The boundary still bounds ambiguous text: an unreferenced message after another thread is not ours."""

    def build(room, post, normal):
        _dot(room, post["id"], normal)
        _dot(room, "other-post", "for someone else")
        _dot(room, None, "Try again at 07:17.", D)

    status, code, detail = _drive(tmp_path, path, build)
    assert (status, code) == ("completed", None)


# --- Blocker: contradictory copies of one message ID (backend.py:1041) --------------------------------------


@pytest.mark.parametrize("path", ["delegate", "project", "messages"])
@pytest.mark.parametrize("first", [D, INFO])
@pytest.mark.parametrize("updated", [None, "2026-01-01T00:01:00Z"])
def test_contradictory_copies_never_certify_success(tmp_path, path, first, updated):
    def build(room, post, normal):
        a = _dot(room, post["id"], normal, first)
        b = dict(a, message_metadata={**a["message_metadata"], "server_notice": INFO if first == D else D})
        if updated:
            a["updated_at"] = b["updated_at"] = updated
        room.messages.append(b)

    status, code, detail = _drive(tmp_path, path, build)
    if path == "messages":
        # The generic room-failure path: never 200, never a refusal that was not verified.
        assert (status, code) == ("failed", 500)
        assert detail["error"] == {"type": "api_error", "message": UNCERTAIN_MESSAGE}
    else:
        assert code == U and detail["error"] == UNCERTAIN_MESSAGE
        assert D not in (detail.get("server_notice"), *detail.get("server_notices", []))


@pytest.mark.parametrize("path", ["delegate", "project", "messages"])
def test_newer_edit_and_deletion_keep_their_precedence(tmp_path, path):
    def build(room, post, normal):
        a = _dot(room, post["id"], normal, INFO)
        a["updated_at"] = "2026-01-01T00:01:00Z"
        newer = dict(a, updated_at="2026-01-01T00:02:00Z", message_metadata={"server_notice": D})
        room.messages.append(newer)

    _refused(_drive(tmp_path, path, build))


def test_deleted_copy_supersedes_a_contradiction(tmp_path):
    def build(room, post, normal):
        _dot(room, post["id"], normal)
        a = _dot(room, post["id"], "draft", INFO)
        room.messages.append(dict(a, message_metadata={"server_notice": "other"}))
        room.messages.append(dict(a, deleted_at="2026-01-01T00:09:00Z"))

    status, code, res = _drive(tmp_path, "delegate", build)
    assert (status, code, res["text"]) == ("completed", None, "reply")


# --- Blocker: typed system notices excluded before matching (ws.py:717, :1166) -----------------------------


@pytest.mark.parametrize("path", PATHS)
def test_linked_typed_system_notice_refuses(tmp_path, path):
    def build(room, post, normal):
        _dot(room, post["id"], normal)
        _dot(room, post["id"], "", D, system=True)

    _refused(_drive(tmp_path, path, build))


@pytest.mark.parametrize("path", ["delegate", "project", "messages"])
def test_informational_system_notice_keeps_the_answer_and_hides_system_text(tmp_path, path):
    def build(room, post, normal):
        _dot(room, post["id"], normal)
        _dot(room, post["id"], "", INFO, system=True)

    status, code, detail = _drive(tmp_path, path, build)
    assert (status, code) == ("completed", None)
    assert "System notice" not in str(detail)
    if path != "messages":
        assert detail["text"] == "reply" and detail["server_notices"] == [INFO]


# --- Blocker: the recovered coordinator's cursor is not the post identity (dots_workers.py:523) -----------


def _coordinator(room, sock, root):
    row = dict(
        helpers=["a"],
        turn=1,
        id="alpha",
        model="model",
        effort="low",
        timeout=3,
        dot_receipt=dict(run="accepted", room=ROOM, after=root, input_tokens=1),
    )
    return dots_workers.run_dots(
        SimpleNamespace(backend=room, ws=sock), None, row, "work", [], threading.Event(), lambda *_: None
    )


VALID = json.dumps({"run": "accepted", "workers": [{"name": "a", "answer": "ok", "status": "completed"}]})


def test_recovered_coordinator_keeps_the_post_identity_after_its_cursor_moves(tmp_path):
    room = FakeRoom(tmp_path)
    root = room.add("u-me", "previously sent")["id"]
    info = _dot(room, root, "waiting", INFO)["id"]
    original = room.read_all_after

    def read(room_id, cursor, **kw):
        if cursor == info and len(room.messages) == 2:
            _dot(room, root, "refused", D)
            _dot(room, None, VALID)
        return original(room_id, cursor, **kw)

    room.read_all_after = read
    with pytest.raises(BridgeError) as err:
        _coordinator(room, Mock(), root)
    assert err.value.code == D


def test_recovered_coordinator_accepts_a_report_after_information(tmp_path):
    room = FakeRoom(tmp_path)
    root = room.add("u-me", "previously sent")["id"]
    info = _dot(room, root, "waiting", INFO)["id"]
    original = room.read_all_after

    def read(room_id, cursor, **kw):
        if cursor == info and len(room.messages) == 2:
            _dot(room, None, VALID)
        return original(room_id, cursor, **kw)

    room.read_all_after = read
    answer, *_ = _coordinator(room, Mock(), root)
    assert answer == "a\nok"


# --- Blocker: a WebSocket frame with a report before a later refusal (ws.py:872) ---------------------------


def _frame(root, codes):
    return json.dumps(
        [
            dict(
                topic="calpico-messaging",
                payload=dict(
                    type="calpico-message-add",
                    room_id=ROOM,
                    message=dict(id=mid, reply_to=root, message_metadata={"server_notice": code}),
                ),
            )
            for mid, code in codes
        ]
    )


@pytest.mark.parametrize("codes", [[("info", INFO), ("limit", D)], [("limit", D), ("info", INFO)]])
def test_coordinator_classifies_the_whole_frame_before_a_report(tmp_path, codes):
    room = FakeRoom(tmp_path)
    root = room.add("u-me", "previously sent")["id"]
    sock = Mock()

    def events(**_):
        _dot(room, root, VALID)
        yield from ws.parse_ws_frames(_frame(root, codes))

    sock.stream_events.side_effect = events
    with pytest.raises(BridgeError) as err:
        _coordinator(room, sock, root)
    assert err.value.code == D


def test_coordinator_frame_with_information_only_delivers_the_report(tmp_path):
    room = FakeRoom(tmp_path)
    root = room.add("u-me", "previously sent")["id"]
    sock = Mock()

    def events(**_):
        _dot(room, root, VALID)
        yield from ws.parse_ws_frames(_frame(root, [("info", INFO), ("info2", INFO)]))

    sock.stream_events.side_effect = events
    answer, *_ = _coordinator(room, sock, root)
    assert answer == "a\nok"


def test_parsed_frames_mark_only_their_last_event():
    events = ws.parse_ws_frames(_frame("root", [("a", INFO), ("b", D), ("c", None)]))
    assert [ev.batch_end for ev in events] == [False, False, True]
    assert ws.parse_ws_frames(_frame("root", [("a", INFO)]))[0].batch_end is True


def test_watcher_publishes_a_frame_at_once(tmp_path):
    watcher = ws.RoomLiveWatcher(FakeRoom(tmp_path), ROOM, ws_client=Mock())
    original = watcher.handle

    def slow(ev):
        original(ev)
        time.sleep(0.05)

    watcher.handle = slow
    frame = ws.parse_ws_frames(_frame("root", [("a", INFO), ("b", D), ("c", INFO)]))
    worker = threading.Thread(target=watcher._apply, args=(list(frame),))
    worker.start()
    seen = set()
    while worker.is_alive():
        seen.add(len(watcher.snapshot().push_notices))
    worker.join()
    seen.add(len(watcher.snapshot().push_notices))
    # A reader sees the state before the frame or after all of it, never a message without its neighbours.
    assert seen <= {0, 3} and 3 in seen


# --- Major: a zero-reply refusal lost on recovery (delegate.py:515) ----------------------------------------


@pytest.mark.parametrize("project", [False, True])
def test_zero_reply_keyed_refusal_survives_a_fresh_manager(tmp_path, project):
    room, sock = FakeRoom(tmp_path), ScriptedWs()

    def respond(post):
        sock.q.put(ws.PushEvent("topic", ws.EV_MESSAGE_ADD, ROOM, {"reply_to": post["id"]}, server_notice=D))
        sock.live("mine", "completed", False)

    room.on_post = respond
    results = []
    for i in range(2):
        sock.ready()
        sock.live("old" if i == 0 else "mine", "completed", False)
        if project:
            p = sessions.ProjectSessionManager(room, Mock(), ws_client=sock)
            p.model_resolver.resolve.return_value = ("model", "low", None)
            p.room_timing = FAST
            r = p.run("project", "ping", plane="room", dot="Intern", timeout=3, idempotency_key="replay")
        else:
            mgr = _manager(room, sock)
            r = mgr.delegate("ping", mode="room", timeout=3, idempotency_key="replay")
        results.append((r["status"], r.get("error_code"), r.get("server_notices")))
    assert results == [("failed", D, [D])] * 2
    assert room.posts == ["[Project: project]\nping"] if project else room.posts == ["ping"]


def test_keyed_receipt_saves_hashes_and_the_refusal(tmp_path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)

    def respond(post):
        _dot(room, post["id"], "Try again at 07:17.", D)
        sock.live("mine", "completed", False)

    room.on_post = respond
    _manager(room, sock).delegate("ping", mode="room", timeout=3, idempotency_key="saved")
    (shard,) = (tmp_path / ".dot_bridge").rglob("room-replies/*.json")
    row = json.loads(shard.read_text(encoding="utf8"))["row"]
    assert row["refused"] is True and [code for _key, code in row["notices"]] == [D]
    assert "m00" not in shard.read_text(encoding="utf8")


# --- Major: distinct pushes with one code (ws.py:745) ------------------------------------------------------


def test_distinct_pushes_with_one_code_survive_and_retransmissions_collapse(tmp_path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)

    def respond(post):
        for mid in ["push-1", "push-1", "push-2"]:
            payload = {"message": {"id": mid, "reply_to": post["id"]}}
            sock.q.put(ws.PushEvent("topic", ws.EV_MESSAGE_ADD, ROOM, payload, server_notice=INFO))
        room.add("u-dot", "reply")
        sock.live("mine", "completed", False)

    room.on_post = respond
    res = _manager(room, sock).delegate("ping", mode="room", timeout=4)
    assert (res["status"], res["text"], res["server_notices"]) == ("completed", "reply", [INFO, INFO])


def test_a_push_and_its_rest_copy_are_one_notice(tmp_path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)

    def respond(post):
        msg = _dot(room, post["id"], "reply", INFO)
        payload = {"message": {"id": msg["id"], "reply_to": post["id"]}}
        sock.q.put(ws.PushEvent("topic", ws.EV_MESSAGE_ADD, ROOM, payload, server_notice=INFO))
        sock.live("mine", "completed", False)

    room.on_post = respond
    res = _manager(room, sock).delegate("ping", mode="room", timeout=4)
    assert (res["status"], res["server_notices"]) == ("completed", [INFO])


# --- Minor: the project analytics code (sessions.py:467) ---------------------------------------------------


def test_project_history_records_the_turn_error_code(tmp_path):
    ledger = AnalyticsLedger(tmp_path)

    def build(room, post, normal):
        _dot(room, post["id"], "busy", INFO)
        _dot(room, post["id"], "Try again at 07:17.", D)

    _refused(_drive(tmp_path, "project", build, ledger=ledger))
    rows = [row for row in ledger.read_records() if row.get("status") == "failed"]
    assert (rows[-1]["error_code"], rows[-1]["server_notice"]) == (D, D)


# --- Controls: behaviour unchanged from 0.1.16 -------------------------------------------------------------


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("shape", ["normal", "informational", "retransmitted"])
def test_ordinary_turns_complete_as_before(tmp_path, path, shape):
    def build(room, post, normal):
        msg = _dot(room, post["id"], normal, INFO if shape != "normal" else None)
        if shape == "retransmitted":
            room.messages.append(dict(msg))

    status, code, detail = _drive(tmp_path, path, build)
    assert (status, code) == ("completed", None)
    if path in ("delegate", "project"):
        assert detail["text"] == "reply"
        assert detail.get("server_notices", []) == ([] if shape == "normal" else [INFO])
    elif path == "messages":
        assert detail == "reply"
    else:
        assert detail == "a\nok"
