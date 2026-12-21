# SPDX-License-Identifier: 0BSD
"""Regression tests for persisted refusals and public room outcomes."""

import json
import threading
import time
from unittest.mock import Mock

import pytest
from provider_harness import CATALOG, Harness
from test_h18b_room_outcome import INFO, _dot, _drive
from test_h18c_room_outcome import D, _invoke
from test_room_transport import FAST, ROOM, FakeRoom, ScriptedWs, _manager

from dot_bridge import delegate, sessions
from dot_bridge.errors import BridgeError


@pytest.mark.parametrize("path", ["delegate", "project", "messages", "responses", "project-http"])
@pytest.mark.parametrize("fault", ["old-shard", "dispatch-intent", "lost-after-eviction", "bad-view"])
def test_persisted_refusal_retries(tmp_path, path, fault):
    room = FakeRoom(tmp_path)
    sockets = [ScriptedWs() for _ in range(3)]
    managers = [_manager(room, sock) for sock in sockets]
    folder = tmp_path / ".dot_bridge"
    view = folder / "room-replies.json"
    backup = view.with_suffix(".good.json")
    intents = []

    def respond(post):
        (shard,) = (folder / "room-replies").glob("*.json")
        intents.append(shard.read_bytes())
        _dot(room, post["id"], "answer")
        sockets[0].live("mine", "completed", False)

    room.on_post = respond

    def call(i):
        sock = sockets[i]
        sock.ready()
        sock.live("old", "completed", False)
        if path not in ("responses", "project-http"):
            try:
                return _invoke(tmp_path, path, room, sock, key="one", manager=managers[i])
            except BridgeError as exc:
                return exc.code
        gateway = Harness(tmp_path, force_plane="room")
        try:
            gateway.bundle.delegates = managers[i]
            body = {"model": CATALOG[0]["slug"], "input": "ping"}
            if path == "project-http":
                project = sessions.ProjectSessionManager(room, Mock(), ws_client=sock)
                project.model_resolver.resolve.return_value = ("model", "low", None)
                project.model_resolver.get_catalog.return_value = []
                project.room_timing = FAST
                gateway.bundle.sessions = project
                body["project_id"] = "project"
            return gateway.post("/v1/responses", body, headers={"Idempotency-Key": "one"}).status_code
        finally:
            gateway.stop()

    http = path not in ("delegate", "project")
    assert call(0) == (200 if http else None)
    (shard,) = (folder / "room-replies").glob("*.json")
    answer = shard.read_bytes()
    assert json.loads(intents[0])["row"]["dispatching"]
    _dot(room, room.messages[0]["id"], "daily", D)
    expected = 429 if http else D
    assert call(1) == expected
    room.messages.pop()
    rolling = json.loads(view.read_bytes())
    saved = json.loads(shard.read_bytes())["row"]
    assert saved["refused"] and rolling["rows"][shard.stem] == saved
    assert json.loads(backup.read_bytes()) == dict(data=rolling, digest=delegate._digest(rolling))
    if fault == "old-shard":
        shard.write_bytes(answer)
    elif fault == "bad-view":
        view.write_text("null")
    elif fault == "dispatch-intent":
        shard.write_bytes(intents[0])
    elif fault == "lost-after-eviction":
        fill = json.loads(answer)["row"]
        for i in range(1023):
            rolling["rows"][delegate._digest(i)] = dict(fill, post=delegate._digest(str(i)))
        view.write_text(json.dumps(rolling))
        backup.write_text(json.dumps(dict(data=rolling, digest=delegate._digest(rolling))))
        delegate._ReplyJournal(folder, ROOM, "filler", None).save("extra")
        assert shard.stem not in json.loads(view.read_bytes())["rows"]
        assert shard.stem not in json.loads(backup.read_bytes())["data"]["rows"]
        shard.unlink()
        expected = {"messages": 500, "responses": 502, "project-http": 502}.get(path, "room_send_uncertain")
    assert [call(0), call(2)] == [expected, expected]
    assert len(room.posts) == 1


@pytest.mark.parametrize("only", ["primary", "backup", "shard"])
def test_one_surviving_refusal_beats_two_old_answers(tmp_path, only):
    token = delegate.room_idempotency_token(ROOM, "one")
    room = FakeRoom(tmp_path)
    folder = tmp_path / ".dot_bridge"
    journal = delegate._ReplyJournal(folder, ROOM, token, None)
    journal.save("post", [{"id": "answer"}])
    paths = dict(primary=journal.path, backup=journal.path.with_suffix(".good.json"), shard=journal.shard)
    old = {name: path.read_bytes() for name, path in paths.items()}
    journal.save("post", [{"id": "answer"}], evidence={"refused": True})
    for name, path in paths.items():
        if name != only:
            path.write_bytes(old[name])
    assert delegate.saved_refusal(room, ROOM, "one") == delegate.REFUSED
    replay = delegate._ReplyJournal(folder, ROOM, token, None)
    replay.check("post")
    assert replay.refused


def test_bad_view_keeps_correction_refusal(tmp_path):
    from test_r17_p7 import BROKEN, SINGLE, protocol, run

    room = FakeRoom(tmp_path)
    replies = iter([BROKEN, SINGLE])
    room.on_post = lambda post: _dot(room, post["id"], next(replies))
    first = run(room, protocol())
    assert first.complete and len(room.posts) == 2
    _dot(room, first.message_id, "daily", D)
    assert run(room, protocol()).error_code == D
    room.messages.pop()
    (tmp_path / ".dot_bridge" / "room-replies.json").write_text("null")
    for _ in range(2):
        assert run(room, protocol()).error_code == D
    assert len(room.posts) == 2


@pytest.mark.parametrize("only", ["shard", "backup"])
def test_corrupt_primary_does_not_hide_last_refusal(tmp_path, only):
    folder = tmp_path / ".dot_bridge"
    journal = delegate._ReplyJournal(folder, ROOM, "token", None)
    journal.save("post", evidence={"refused": True})
    journal.path.write_text('{"version":1,"rows":null}')
    if only == "shard":
        journal.path.with_suffix(".good.json").write_text("null")
    else:
        journal.shard.unlink()
    assert delegate._ReplyJournal(folder, ROOM, "token", None).refused


def test_public_delegate_cancel_during_open_read(tmp_path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)
    stop = threading.Event()
    original = room.read_all_after

    def read(*args, **kwargs):
        result = original(*args, **kwargs)
        if result:
            stop.set()
            time.sleep(0.35)
        return result

    def respond(post):
        _dot(room, post["id"], "daily", D)
        sock.live("mine", "in_progress", True)

    room.read_all_after = read
    room.on_post = respond
    result = _manager(room, sock).delegate("ping", mode="room", timeout=4, cancel_event=stop)
    assert result["status"] == "cancelled"
    assert not result.get("text")


@pytest.mark.parametrize("reference", ["parent", "root"])
def test_distinct_anonymous_notice_references(tmp_path, reference):
    def build(room, post, answer):
        reply = _dot(room, post["id"], answer)
        a, b = [_dot(room, post["id"], "same", INFO, system=True) for _ in range(2)]
        a["content"]["text"] = b["content"]["text"] = "same"
        a["id"] = b["id"] = None
        b["created_at"] = a["created_at"]
        if reference == "parent":
            b["reply_to_message_id"] = reply["id"]
        else:
            b["root_message_id"] = post["id"]

    status, code, result = _drive(tmp_path, "delegate", build)
    assert (status, code, result.get("server_notices")) == ("completed", None, [INFO, INFO])
