# SPDX-License-Identifier: 0BSD
"""Room text protocol, correction and explicit attachment boundaries."""

import hashlib
import json
from concurrent.futures import CancelledError
from threading import Event
from unittest.mock import MagicMock, Mock

import httpx
import pytest
from test_room_transport import DOT, ROOM, FakeRoom

from dot_bridge import delegate, media, room_protocol, sessions
from dot_bridge.analytics import estimate_tokens
from dot_bridge.artifacts import ArtifactStore
from dot_bridge.backend import DotsBackendClient, RoomSendUncertainError
from dot_bridge.errors import BackendError, BridgeError, ValidationError
from dot_bridge.responses import ChatEncoder, ResponseHistory, Turn, output_events
from dot_bridge.ws import RoomTurnResult

NONCE = "927adbf812340123"
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["n"],
    "properties": {
        "n": {"type": "integer", "minimum": 1, "maximum": 50},
        "tags": {"type": "array", "items": {"$ref": "#/$defs/tag"}, "minItems": 1},
    },
    "$defs": {"tag": {"anyOf": [{"enum": ["r", "s"]}, {"type": "null"}]}},
}
TOOLS = [
    {"type": "function", "name": "lookup", "parameters": SCHEMA},
    {"type": "namespace", "name": "local", "tools": [{"name": "read", "type": "custom"}]},
]
CALL = {"tool": "lookup", "arguments": {"n": 2}}
OTHER = {"tool": "local.read", "arguments": "sample"}
SINGLE = json.dumps({"request": NONCE, **CALL})
BROKEN = SINGLE[:-1] + ",}"


def prepare(**options):
    body = {"input": "read", "tools": TOOLS, **options}
    return Turn.prepare(body, ResponseHistory(), ("caller",), {}, nonce=NONCE)


def batch(*calls):
    return json.dumps({"request": NONCE, "calls": calls})


def refused(turn, text):
    with pytest.raises(BridgeError) as exc:
        turn.outputs(text, "msg")
    assert exc.value.code == "invalid_tool_call"


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("", ""),
        ("json\n", ""),
        ("JSON: ", ""),
        ("Tool call:\n", ""),
        ("`", "`"),
        ("````json\n", "\n````"),
        ("~~~JSON\n", "\n~~~"),
        ("json\n```", "\n```"),
    ],
)
def test_whole_reply_wrappers(left, right):
    turn = prepare()
    assert json.loads(turn.prompt.splitlines()[-1])["request"] == NONCE
    assert "final answer" in json.loads(turn.prompt.splitlines()[-1])["reminder"]
    item = turn.output(left + SINGLE + right, "msg")
    assert json.loads(item["arguments"]) == CALL["arguments"]


def test_ordered_calls_have_distinct_wire_ids():
    turn = prepare()
    text = batch(CALL, OTHER, CALL)
    calls = turn.outputs(text, "msg")
    assert len({c["call_id"] for c in calls}) == len({c["id"] for c in calls}) == 3
    assert [c["name"] for c in calls] == ["lookup", "read", "lookup"]
    assert calls[1]["namespace"] == "local" and calls[1]["input"] == "sample"
    chat = ChatEncoder("chatcmpl-example", "test")
    for index, item in enumerate(calls):
        events = list(output_events(item, index))
        assert all(data["output_index"] == index for _, data in events)
        chat.tool_call(item)
    assert [c["id"] for c in chat.result({})["choices"][0]["message"]["tool_calls"]] == [c["call_id"] for c in calls]
    with pytest.raises(BridgeError):
        turn.output(text, "msg")
    assert len(turn.outputs(batch(*([CALL] * 8)), "msg")) == 8


@pytest.mark.parametrize(
    "text",
    [
        SINGLE.replace(NONCE, "stale"),
        SINGLE.replace('"request":', '"request":"stale","request":'),
        SINGLE.replace('"n": 2', '"n":2,"n":2'),
        SINGLE + SINGLE,
        "[" + SINGLE + "]",
        "example: " + SINGLE,
        "```json\n" + SINGLE + "\n````",
        SINGLE + " and more",
        SINGLE[:-1] + ',"unknown":true}',
        batch(CALL, dict(OTHER, tool="unadvertised")),
        batch(CALL, {"tool": "lookup"}),
        batch(CALL, dict(OTHER, arguments={})),
        batch(CALL, dict(CALL, request=NONCE)),
        batch(CALL, dict(CALL, depends_on=0)),
        batch(CALL, None),
        batch(),
        batch(*([CALL] * 9)),
        batch(CALL, dict(CALL, arguments=[])),
        batch(CALL, CALL)[:-3],
        json.dumps({"request": NONCE, "calls": CALL}),
        json.dumps({"calls": [CALL]}),
        SINGLE.replace("2}", "NaN}"),
        SINGLE.replace("2}", "1e999}"),
        batch(dict(OTHER, arguments="a" * room_protocol.MAX_CALL_BYTES)),
        SINGLE.replace("2}", "[" * 60 + "1" + "]" * 60 + "}"),
        batch(dict(OTHER, arguments="\ud800")),
    ],
)
def test_never_emit_a_partial_batch_or_retry_semantic_errors(text, monkeypatch):
    turn = prepare()
    monkeypatch.setattr(room_protocol, "_item", lambda *_: pytest.fail("issued early"))
    refused(turn, text)
    assert room_protocol.correction_candidate(text, turn) is None


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"n": False},
        {"n": 0},
        {"n": 51},
        {"n": 1.2},
        {"n": 2, "extra": 1},
        {"n": 1, "tags": []},
        {"n": 2, "tags": ["r", "bad"]},
    ],
)
def test_schema_checked_for_every_call(args):
    refused(prepare(), batch(CALL, dict(CALL, arguments=args)))


def test_nested_schema_and_choice():
    args = {"n": 1, "tags": ["s", None]}
    assert prepare().output(batch(dict(CALL, arguments=args)), "m")["name"] == "lookup"
    turn = prepare(tool_choice={"type": "function", "name": "lookup"})
    refused(turn, batch(CALL, OTHER))
    refused(turn, "plain text")
    refused(prepare(parallel_tool_calls=False), batch(CALL, CALL))
    refused(prepare(tool_choice="required"), "plain text")
    with pytest.raises(ValidationError):
        prepare(parallel_tool_calls=1)
    assert prepare(tool_choice="none").output(SINGLE, "msg")["type"] == "message"
    assert prepare().output('{"request":"report"}', "msg")["type"] == "message"
    for schema in [
        {"$ref": "#/unavailable"},
        {"$ref": "#/$defs/a", "$defs": {"a": {"$ref": "#/$defs/a"}}},
        {"oneOf": [{}, {}]},
        {"additionalProperties": {"const": True}},
        {"unknownAssertion": True},
    ]:
        refused(prepare(tools=[dict(TOOLS[0], parameters=schema)]), SINGLE)


def run(room, turn, **kw):
    return delegate.run_room_turn(
        room,
        dot_obj=DOT,
        room_id=ROOM,
        text=turn.prompt,
        timeout=10,
        use_live=False,
        idempotency_key="shared",
        protocol=turn,
        **kw,
    )


def replies(monkeypatch, *texts):
    queue = iter(texts)

    def receive(backend, *, message_id, **kwargs):
        return RoomTurnResult(
            "completed", True, message_id, turn_hash="h" + message_id, messages=[{"text": next(queue)}]
        )

    wait = Mock(side_effect=receive)
    monkeypatch.setattr(delegate, "wait_for_room_turn", wait)
    return wait


@pytest.mark.parametrize(
    "broken",
    [
        BROKEN,
        SINGLE[:-1],
        SINGLE.replace(', "arguments"', ' "arguments"'),
        SINGLE.replace('"arguments":', '"arguments"'),
    ],
)
def test_correction_is_correlated_under_one_lock_and_deadline(tmp_path, monkeypatch, broken):
    turn = prepare()
    room = FakeRoom(tmp_path)
    wait = replies(monkeypatch, broken, SINGLE)
    cost = delegate.CorrectionCost()
    lock = Mock(wraps=delegate.room_turn_lock)
    monkeypatch.setattr(delegate, "room_turn_lock", lock)
    result = run(room, turn, correction_cost=cost)
    assert result.text == SINGLE and len(room.posts) == 2
    lock.assert_called_once()
    one, two = wait.call_args_list
    assert one.kwargs["deadline"] == two.kwargs["deadline"]
    assert two.kwargs["ignore_turn_hashes"] == {"h" + one.kwargs["message_id"]}
    assert one.kwargs["message_id"] != two.kwargs["message_id"]
    correction = json.loads(room.posts[1].splitlines()[-1])
    assert correction["request"] == turn.request
    assert correction["correction_id"] == room.messages[1]["request_id"] != room.messages[0]["request_id"]
    assert "arguments" not in correction and broken not in room.posts[1]
    assert cost.usage(turn.prompt, result.text)["total_tokens"] == sum(
        map(estimate_tokens, [*room.posts, broken, SINGLE])
    )
    replies(monkeypatch, broken, SINGLE)
    assert run(room, turn).reconciled and len(room.posts) == 2


@pytest.mark.parametrize(
    "second", [BROKEN, SINGLE.replace(NONCE, "stale"), "plain", batch(CALL, OTHER), SINGLE.replace('"n": 2', '"n": 3')]
)
def test_no_second_correction_or_changed_call(tmp_path, monkeypatch, second):
    room = FakeRoom(tmp_path)
    replies(monkeypatch, BROKEN, second)
    with pytest.raises(BridgeError) as exc:
        run(room, prepare())
    assert exc.value.code == "invalid_tool_call" and len(room.posts) == 2


@pytest.mark.parametrize(
    "text",
    [
        SINGLE,
        "refused",
        "tool call failed",
        BROKEN.replace(NONCE, "stale"),
        BROKEN.replace("lookup", "absent"),
        BROKEN.replace('"n": 2', '"n": true'),
    ],
)
def test_no_prose_or_semantic_retries(tmp_path, monkeypatch, text):
    room = FakeRoom(tmp_path)
    replies(monkeypatch, text)
    assert run(room, prepare()).text == text and len(room.posts) == 1


def test_cancel_or_expiry_blocks_second_post(tmp_path, monkeypatch):
    room = FakeRoom(tmp_path)
    stop = Event()

    def receive(*_, **kw):
        stop.set()
        return RoomTurnResult("completed", True, "m", messages=[{"text": BROKEN}])

    monkeypatch.setattr(delegate, "wait_for_room_turn", receive)
    with pytest.raises(CancelledError):
        run(room, prepare(), cancel_event=stop)
    assert len(room.posts) == 1
    clock = Mock(return_value=0)
    monkeypatch.setattr(delegate, "time", Mock(monotonic=clock))

    def expire(*_, **kw):
        clock.return_value = kw["deadline"]
        return RoomTurnResult("completed", True, "m", messages=[{"text": BROKEN}])

    monkeypatch.setattr(delegate, "wait_for_room_turn", expire)
    with pytest.raises(delegate.RoomBusyError):
        run(room, prepare())
    assert len(room.posts) == 1


@pytest.fixture
def store():
    store = ArtifactStore()
    try:
        yield store
    finally:
        store.close()


def select(files, ids, *, project=None, plane="room", fallback=False):
    spec = {"room_id": ROOM, "project_id": project, "file_ids": ids}
    return room_protocol.prepare_uploads(
        {"room_attachments": spec}, files=files, project_id=project, plane=plane, fallback=fallback
    )


def test_explicit_scope_and_recheck_before_post(tmp_path, store):
    files = store.scope("client", "member")
    first = files.put(b"fixture", "text/plain")
    second = files.put(b"other", "text/plain")
    ids = [first.id, second.id]
    for source in [None, store.scope("other", "member"), store.scope("client", "another")]:
        with pytest.raises(ValidationError):
            select(source, ids)
    for options in [dict(plane="subagent"), dict(plane="worker"), dict(fallback=True)]:
        with pytest.raises(ValidationError):
            select(files, ids, **options)
    with pytest.raises(ValidationError):
        select(files, [files.put(b"gen", "text/plain", purpose="generated").id])
    with pytest.raises(ValidationError):
        select(files, ids * 17)
    assert room_protocol.prepare_uploads({}, files=None, plane="room", project_id=None, fallback=True) is None
    uploads = select(files, ids)
    assert first.id not in repr(uploads)
    assert uploads.bind_key("key") != select(files, ids[::-1]).bind_key("key")
    with pytest.raises(ValidationError):
        uploads.resolve("other", None)
    with pytest.raises(ValidationError):
        uploads.resolve(ROOM, "other")
    files.delete(second.id)
    room = FakeRoom(tmp_path)
    room.upload_room_attachment = Mock()
    with pytest.raises(ValidationError):
        run(room, prepare(), room_uploads=uploads)
    room.upload_room_attachment.assert_not_called()
    assert not room.posts


def test_project_correction_does_not_reupload_or_replay_media(store, tmp_path, monkeypatch):
    files = store.scope("client", "member")
    artifact = files.put(b"fixture", "text/plain")
    uploads = select(files, [artifact.id], project="one")
    room = FakeRoom(tmp_path)
    attachment = {"type": "file", "file_id": "remote"}
    room.upload_room_attachment = Mock(return_value=attachment)
    room.send_message = Mock(wraps=room.send_message)
    replies(monkeypatch, BROKEN, SINGLE)
    monkeypatch.setattr(delegate, "RoomLiveWatcher", Mock(return_value=Mock(start=Mock(return_value=None))))
    resolver = Mock()
    resolver.resolve.return_value = ("example", "high", None)
    resolver.get_catalog.return_value = []
    manager = sessions.ProjectSessionManager(room, Mock(), model_resolver=resolver)
    turn = prepare()
    for project, plane in [("one", "subagent"), ("two", "room")]:
        with pytest.raises(ValidationError):
            manager.run(project, turn.prompt, plane=plane, room_uploads=uploads, protocol=turn, fallback_plane="room")
    delta = Mock()
    result = manager.run("one", turn.prompt, room_uploads=uploads, protocol=turn, on_delta=delta)
    delta.assert_not_called()
    assert result["text"] == SINGLE and len(room.posts) == 2
    assert all(
        text.startswith("[Project: one]") and artifact.id not in text and "fixture" not in text for text in room.posts
    )
    room.upload_room_attachment.assert_called_once_with(DOT["id"], ROOM, artifact)
    first, second = room.send_message.call_args_list
    assert first.kwargs["attachments"] == [attachment]
    assert "attachments" not in second.kwargs
    assert first.kwargs["expected_room_id"] == second.kwargs["expected_room_id"] == ROOM
    assert artifact.id not in json.dumps(result["session"])


def test_reconciled_send_reuses_file_ids(store, tmp_path, monkeypatch):
    files = store.scope("client", "member")
    uploads = select(files, [files.put(b"fixture", "text/plain").id])
    room = FakeRoom(tmp_path)
    room.upload_room_attachment = Mock(return_value={"type": "file", "file_id": "remote"})
    room.fail_after_store = RoomSendUncertainError("lost")
    replies(monkeypatch, SINGLE, SINGLE)
    for _ in range(2):
        assert run(room, prepare(), room_uploads=uploads).reconciled
    assert len(room.posts) == room.upload_room_attachment.call_count == 1


def test_reject_inline_fallback_media():
    part = {"type": "input_image", "image_url": "data:image/png;base64,example"}
    for item in [{"role": "user", "content": [part]}, {"type": "function_call_output", "output": [part]}]:
        with pytest.raises(ValidationError):
            prepare(input=[item])


def test_reservation_and_room_pin(tmp_path, store):
    artifact = store.scope("client", "member").put(b"fixture", "text/plain")

    def handle(req):
        assert ROOM in req.url.path
        if req.url.path.endswith("/uploads"):
            body = json.loads(req.content)
            assert body["name"] == "attachment.txt" and body["upload_id"]
            assert body["content_sha256"] == hashlib.sha256(artifact.data).hexdigest()
            return httpx.Response(200, json={"upload_id": body["upload_id"]})
        assert req.url.path.endswith("/complete") and artifact.data in req.content
        return httpx.Response(200, json={"file_id": "f"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        backend = DotsBackendClient(FakeRoom(tmp_path).auth, http_client=client)
        backend.resolve_dot = Mock(return_value=(DOT, ROOM))
        assert backend.upload_room_attachment(DOT["id"], ROOM, artifact) == {"type": "file", "file_id": "f"}
        backend.resolve_dot.return_value = (DOT, "new")
        with pytest.raises(ValidationError):
            backend.upload_room_attachment(DOT["id"], ROOM, artifact)
        with pytest.raises(ValidationError):
            backend.send_message("hi", expected_room_id=ROOM)


@pytest.mark.parametrize("case", ["ok", "redirect", "foreign", "private", "oversize", "interrupted"])
def test_scoped_file_download_no_credentials_or_redirects(tmp_path, monkeypatch, case):
    host = "127.0.0.1" if case == "private" else "asset.oaiusercontent.com"
    metadata = {"file_id": "wrong" if case == "foreign" else "f", "download_url": f"https://{host}/asset?example"}
    conn = MagicMock()
    pinned = Mock(return_value=conn)
    monkeypatch.setattr(media, "_PinnedHTTPS", pinned)
    response = conn.getresponse.return_value.__enter__.return_value
    response.status = 302 if case == "redirect" else 200
    response.length = None
    response.getheader.side_effect = lambda _, default: default
    response.read1.side_effect = [b"abc", OSError("example") if case == "interrupted" else b""]
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=metadata))) as client:
        backend = DotsBackendClient(FakeRoom(tmp_path).auth, http_client=client)
        backend.resolve_dot = Mock(return_value=(DOT, ROOM))
        dest = tmp_path / "out"
        if case == "ok":
            backend.download_file("f", dest, max_bytes=3)
            assert dest.read_bytes() == b"abc"
            conn.request.assert_called_once_with("GET", "/asset?example", headers={"Accept-Encoding": "identity"})
        else:
            with pytest.raises((BackendError, ValidationError)) as exc:
                backend.download_file("f", dest, max_bytes=2 if case == "oversize" else 3)
            assert not dest.exists() and "example" not in str(exc.value)
        if case in ("foreign", "private"):
            pinned.assert_not_called()
        else:
            conn.finish.assert_called_once()


def test_keyed_retry_splits_only_at_known_correction_receipt(tmp_path):
    room = FakeRoom(tmp_path)
    replies = iter([BROKEN, SINGLE])
    room.on_post = lambda _: room.add("u-dot", next(replies))
    turn = prepare()
    timing = delegate.TurnTiming(quiet_seconds=0)
    first = run(room, turn, timing=timing)
    replay = run(room, turn, timing=timing)
    assert first.text == replay.text == SINGLE and first.request_id == replay.request_id
    assert replay.reconciled and len(room.posts) == 2
    room.messages[-1]["content"]["text"] = batch(CALL, OTHER)
    with pytest.raises(BridgeError):
        run(room, turn, timing=timing)
    assert len(room.posts) == 2
