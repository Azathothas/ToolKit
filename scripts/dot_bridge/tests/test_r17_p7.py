# SPDX-License-Identifier: 0BSD
"""R17 P7. All room, login and transport fixtures are offline."""

import gzip
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from conftest import make_test_jwt
from test_room_transport import DOT, ROOM, FakeRoom

from dot_bridge import delegate, room_protocol, sessions, ws
from dot_bridge.auth import AuthCredentials, extract_claims
from dot_bridge.backend import DotsBackendClient, RoomSendUncertainError
from dot_bridge.errors import BridgeError
from dot_bridge.responses import ResponseHistory, Turn


def credentials(home, account, claim=None):
    jwt = make_test_jwt(account_id=claim or account)
    return AuthCredentials(jwt, account, None, extract_claims(jwt), home)


@pytest.mark.parametrize("mode", ["before_send", "refresh", "claims", "cache", "websocket"])
def test_t1_backend_keeps_selected_account(tmp_path, mode):
    auth = SimpleNamespace(codex_home=tmp_path, read=Mock(), refresh=Mock())
    auth.read.return_value = credentials(tmp_path, "first")
    other = credentials(tmp_path, "first" if mode == "claims" else "second", "second")
    sent = []

    def handle(request):
        sent.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json={"items": [DOT]})
        return httpx.Response(401 if mode == "refresh" and len(sent) == 2 else 200, json={})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        backend = DotsBackendClient(auth, http_client=client)
        assert backend.list_dots() == [DOT]
        if mode == "refresh":

            def switch(**kw):
                auth.read.return_value = other
                return other

            auth.refresh.side_effect = switch
        else:
            auth.read.return_value = other
        with pytest.raises(BridgeError):
            if mode == "cache":
                backend.list_dots()
            elif mode == "websocket":
                backend.get_ws_url = lambda: "ws://localhost/"
                connector = Mock(side_effect=AssertionError("connected under changed login"))
                next(ws.DotsWsClient(backend, ws_connector=connector).stream_events())
            else:
                backend.request_json("POST", "/test", json_body={"input": "fixture"})
        assert sent == (["GET", "POST"] if mode == "refresh" else ["GET"])


def protocol(nonce="keyed-turn", **schema):
    tool = {
        "type": "function",
        "name": "lookup",
        "parameters": {"type": "object", "properties": {"n": {"type": "number", **schema}}},
    }
    return Turn.prepare({"input": "fixture", "tools": [tool]}, ResponseHistory(), ("caller",), {}, nonce=nonce)


CALL = {"tool": "lookup", "arguments": {"n": 1}}
SINGLE = json.dumps({"request": "keyed-turn", **CALL})
BROKEN = SINGLE[:-1] + ",}"
QUIET = ws.TurnTiming(quiet_seconds=0)


def run(room, turn, key="fixture-key"):
    return delegate.run_room_turn(
        room,
        dot_obj=DOT,
        room_id=ROOM,
        text=turn.prompt,
        protocol=turn,
        timing=QUIET,
        use_live=False,
        idempotency_key=key,
        timeout=2,
    )


@pytest.mark.parametrize("corrected", [False, True])
def test_d1_cold_replay_after_later_post(tmp_path, corrected):
    room = FakeRoom(tmp_path)
    texts = iter([BROKEN, SINGLE] if corrected else ["original answer"])
    room.on_post = lambda _: room.add("u-dot", next(texts))
    first = run(room, protocol())
    room.add("u-me", "unrelated post")
    room.add("u-dot", "other private reply")
    again = run(room, protocol())
    assert again.reconciled and again.messages == first.messages
    assert again.text == first.text and again.request_id == first.request_id
    assert len(room.posts) == 1 + corrected
    receipts = sorted((tmp_path / ".dot_bridge" / "room-replies").glob("*.json"))
    assert len(receipts) == 1 + corrected
    state = "".join(path.read_text() for path in receipts)
    for value in [ROOM, first.message_id, first.text, first.request_id, "fixture-key", "keyed-turn"]:
        assert value not in state


@pytest.mark.parametrize("damage", ["changed", "deleted", "no-proof", "first-missing", "wrong-parent"])
def test_d1_ambiguous_history_cannot_be_returned_or_reposted(tmp_path, damage):
    room = FakeRoom(tmp_path)
    texts = iter([BROKEN, SINGLE] if damage == "wrong-parent" else ["original answer"])
    room.on_post = lambda _: room.add("u-dot", next(texts))
    run(room, protocol())
    posted = list(room.posts)
    room.on_post = lambda _: room.add("u-dot", "repeated")
    if damage == "changed":
        room.messages[-1]["content"]["text"] = "replacement"
    elif damage == "deleted":
        room.messages.pop()
    elif damage == "no-proof":
        next((tmp_path / ".dot_bridge" / "room-replies").glob("*.json")).write_text("{}")
    elif damage == "first-missing":
        room.messages.pop(0)
    else:
        room.messages[2]["id"] = "different-post"
    room.add("u-me", "unrelated")
    room.add("u-dot", "other private reply")
    with pytest.raises(RoomSendUncertainError):
        run(room, protocol())
    assert room.posts == posted


def test_d1_never_collect_past_another_users_message(tmp_path):
    room = FakeRoom(tmp_path)
    start = room.add("u-me", "one")
    room.add("u-dot", "one response")
    room.add("u-me", "two")
    room.add("u-dot", "two response")
    rows, _ = ws.collect_dot_replies(
        room, room_id=ROOM, after=start["id"], author_map=room.get_room_authors(), dot_name="Intern"
    )
    assert [m["content"]["text"] for m in rows] == ["one response"]


def test_d2_projects_forward_key_through_correction(tmp_path, monkeypatch):
    room = FakeRoom(tmp_path)
    replies = iter([BROKEN, SINGLE, SINGLE, SINGLE, SINGLE])
    room.on_post = lambda _: room.add("u-dot", next(replies))
    monkeypatch.setattr(delegate, "RoomLiveWatcher", Mock(return_value=Mock(start=Mock(return_value=None))))
    resolver = Mock()
    resolver.resolve.return_value = ("example", "high", None)
    resolver.get_catalog.return_value = []

    def execute(project, key):
        manager = sessions.ProjectSessionManager(room, Mock(), model_resolver=resolver)
        manager.room_timing = QUIET
        turn = protocol()
        return manager.run(project, turn.prompt, protocol=turn, idempotency_key=key)

    first = execute("one", "scoped")
    replay = execute("one", "scoped")
    assert replay["message_id"] == first["message_id"]
    assert replay["session"]["turn_count"] == first["session"]["turn_count"] == 1
    assert len(room.posts) == 2 and first["text"] == SINGLE
    assert execute("two", "scoped")["message_id"] != first["message_id"]
    assert execute("one", None)["message_id"] != execute("one", None)["message_id"]
    assert len(room.posts) == 5
    assert len({m["request_id"] for m in room.messages if m["request_id"]}) == 5


@pytest.mark.parametrize("custom", [False, True])
def test_d3_retry_stable_distinct_call_ids(custom):
    def issue(nonce, value):
        turn = protocol(nonce)
        call = {"tool": "lookup", "arguments": {"n": value}}
        if custom:
            turn.tools["lookup"] = {"type": "custom", "name": "lookup"}
            call["arguments"] = str(value)
        items = turn.outputs(json.dumps({"request": nonce, "calls": [call, call]}), "msg")
        return [i["id"] for i in items], [i["call_id"] for i in items]

    first = issue("first", 1)
    assert first == issue("first", 1)
    for field in (0, 1):
        assert len(set(first[field])) == 2
        assert set(first[field]).isdisjoint(issue("second", 1)[field])
        assert set(first[field]).isdisjoint(issue("first", 2)[field])


@pytest.mark.parametrize(
    ("raw", "schema"),
    [
        ("9007199254740993.0", {"maximum": 9007199254740992}),
        ("9007199254740991.9", {"minimum": 9007199254740992}),
        ("1e-5000", {"maximum": 0}),
        ("1e23", {"maximum": 10**23 - 1}),
        ("0.10000000000000001", {"enum": [0.1]}),
    ],
)
def test_d4_no_loss_before_schema_or_correction(raw, schema):
    turn = protocol(**schema)
    text = SINGLE.replace('"n": 1', '"n": ' + raw)
    with pytest.raises(BridgeError):
        turn.outputs(text, "msg")
    assert room_protocol.correction_candidate(text[:-1] + ",}", turn) is None


def test_d4_reject_rounded_correction():
    turn = protocol()
    malformed = BROKEN.replace('"n": 1', '"n": 9007199254740993.0')
    assert room_protocol.correction_candidate(malformed, turn) is None
    with pytest.raises(BridgeError):
        turn.outputs(malformed[:-2] + "}", "msg")


@pytest.mark.parametrize("mime", ["application/json", "image/png"])
def test_d5_refuse_compression_before_read(tmp_path, mime):
    class Stream(httpx.SyncByteStream):
        read = False

        def __iter__(self):
            self.read = True
            yield gzip.compress(b" " * (2 << 20))

    stream = Stream()
    requested = []

    def handle(req):
        requested.append(req.headers["accept-encoding"])
        return httpx.Response(200, headers={"content-type": mime, "content-encoding": "gzip"}, stream=stream)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        backend = DotsBackendClient(FakeRoom(tmp_path).auth, http_client=client)
        backend.resolve_dot = Mock(return_value=(DOT, ROOM))
        dest = tmp_path / "output"
        with pytest.raises(BridgeError):
            backend.download_file("fixture", dest, max_bytes=65536)
        assert not stream.read
        assert requested == ["identity"]
        assert not dest.exists() and not list(tmp_path.glob("*.tmp"))


def test_d4_different_decimal_and_integer_are_not_equal():
    candidate = room_protocol.correction_candidate(BROKEN.replace('"n": 1', '"n": 1e23'), protocol())
    assert candidate
    with pytest.raises(BridgeError):
        room_protocol.verify_correction(SINGLE.replace('"n": 1', '"n": 99999999999999991611392'), candidate, protocol())
    room_protocol.verify_correction(SINGLE.replace('"n": 1', f'"n": {10**23}'), candidate, protocol())


@pytest.mark.parametrize("value", ["0.1", "2.5e-4", "9007199254740993", "1e23", "-1.0"])
def test_d4_valid_decimal_wire_value_is_preserved(value):
    from decimal import Decimal

    call = protocol().output(SINGLE.replace('"n": 1', '"n": ' + value), "msg")
    assert json.loads(call["arguments"], parse_float=Decimal)["n"] == Decimal(value)


def test_t1_initial_refresh_cannot_replace_selected_identity(tmp_path):
    selected, changed = credentials(tmp_path, "selected"), credentials(tmp_path, "other")
    auth = SimpleNamespace(
        codex_home=tmp_path, read=lambda *, refresh_if_expired: changed if refresh_if_expired else selected
    )
    with DotsBackendClient(auth) as backend, pytest.raises(BridgeError):
        backend._headers()


@pytest.mark.parametrize("mime, limit, size", [("application/json", 1024 * 1024, 65537), ("image/png", 4, 5)])
def test_d5_identity_limits_are_independent(tmp_path, mime, limit, size, monkeypatch):
    def handle(request):
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, headers={"content-type": mime}, stream=httpx.ByteStream(b"a" * size))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        backend = DotsBackendClient(FakeRoom(tmp_path).auth, http_client=client)
        backend.resolve_dot = Mock(return_value=(DOT, ROOM))
        monkeypatch.setattr(backend, "_download_asset", Mock(side_effect=AssertionError("metadata passed limit")))
        dest = tmp_path / "original"
        dest.write_bytes(b"keep")
        with pytest.raises(BridgeError):
            backend.download_file("fixture", dest, max_bytes=limit)
        assert dest.read_bytes() == b"keep" and not list(tmp_path.glob("*.tmp"))


def test_d2_http_project_nonce_and_key_survive_restart(tmp_path):
    from provider_harness import CATALOG, Harness

    gateway = Harness(tmp_path, force_plane="room")
    gateway.bundle.backend.auth.read.return_value.account_id = "fixture-account"
    requests = []

    def respond(project, prompt, **kw):
        nonce = json.loads(prompt.splitlines()[-1])["request"]
        requests.append((nonce, kw.get("idempotency_key")))
        return dict(plane="room", status="completed", text=json.dumps(dict(request=nonce, calls=[CALL, CALL])))

    gateway.bundle.sessions.run.side_effect = respond

    def issue(project):
        body = dict(
            model=CATALOG[0]["slug"], input="fixture", tools=[dict(type="function", name="lookup")], project_id=project
        )
        reply = gateway.post("/v1/responses", body, {"Idempotency-Key": "same", "Connection": "close"})
        assert reply.status_code == 200
        return [(item["id"], item["call_id"]) for item in reply.json()["output"]]

    try:
        first = issue("one")
        gateway.restart()
        second = issue("one")
        third = issue("two")
        assert all(key for _, key in requests)
        assert requests[0] == requests[1]
        assert all(x != y for x, y in zip(requests[0], requests[2], strict=True))
        assert first == second != third and len(set(first)) == 2
    finally:
        gateway.stop()


@pytest.mark.parametrize("case", ["missing-id", "duplicate", "deleted", "invalid-page"])
def test_d1_bad_request_receipt_cannot_authorize_a_new_send(tmp_path, case):
    backend = DotsBackendClient(FakeRoom(tmp_path).auth)
    try:
        row = dict(request_id="target", id="m")
        page = dict(items=[row])
        if case == "missing-id":
            del row["id"]
        if case == "duplicate":
            page["items"].append(dict(row, id="other"))
        if case == "deleted":
            row["deleted_at"] = "later"
        if case == "invalid-page":
            page["items"] = None
        backend.read_messages_raw = Mock(return_value=page)
        with pytest.raises(RoomSendUncertainError):
            backend.find_message_by_request_id(ROOM, "target")
    finally:
        backend.close()


def test_d1_replay_ignores_unrelated_live_telemetry(tmp_path, monkeypatch):
    room = FakeRoom(tmp_path)
    texts = iter([BROKEN, SINGLE])
    room.on_post = lambda _: room.add("u-dot", next(texts))
    first = run(room, protocol())
    room.add("u-dot", "unrelated")
    watcher = Mock()
    watcher.snapshot.return_value = ws.LiveSnapshot(notices=(("later", {}),), is_throttled=True)
    monkeypatch.setattr(delegate, "RoomLiveWatcher", Mock(return_value=Mock(start=Mock(return_value=watcher))))
    monkeypatch.setattr(delegate, "settle_room", Mock(return_value=(frozenset(), False, False)))
    turn = protocol()
    replay = delegate.run_room_turn(
        room,
        dot_obj=DOT,
        room_id=ROOM,
        text=turn.prompt,
        protocol=turn,
        timing=QUIET,
        idempotency_key="fixture-key",
        timeout=2,
    )
    assert replay.text == first.text == SINGLE
    assert not replay.server_notice and not replay.is_throttled
    assert len(room.posts) == 2


@pytest.mark.parametrize("case", ["no-id", "duplicate-id"])
def test_d1_require_real_reply_boundaries(tmp_path, case):
    room = FakeRoom(tmp_path)

    def respond(_):
        first = room.add("u-dot", "answer")
        if case == "no-id":
            del first["id"]
        else:
            room.add("u-dot", "second")["id"] = first["id"]

    room.on_post = respond
    # The fake's normal cursor lookup requires all rows to have IDs.
    room.read_all_after = lambda *args, **kw: room.messages[1:]
    with pytest.raises(RoomSendUncertainError):
        run(room, protocol())
