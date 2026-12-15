# SPDX-License-Identifier: 0BSD
"""R17 P5 offline regressions for ASB account boundaries and result history."""

import io
import json
import time
from types import SimpleNamespace

import httpx
import pytest
import test_w3_b
from conftest import make_test_jwt, write_auth_json
from PIL import Image
from test_w3_b import Wire, completed, generation
from test_worker_plane import done, notif

from dot_bridge import asb, auth
from dot_bridge.errors import AuthError
from dot_bridge.media import binary_part
from dot_bridge.result_recovery import recover_result

files = test_w3_b.files
picture = test_w3_b.picture


@pytest.mark.parametrize("method", ["FORK", "ADD_USER_MESSAGE", "ATTACH"])
@pytest.mark.parametrize("change", ["before", "401", "access_token", "id_token"])
def test_t1_selection_pins_fresh_transports(tmp_path, method, change):
    path = write_auth_json(tmp_path, account_id="selected")
    manager = auth.AuthManager(tmp_path)
    assert manager.read(refresh_if_expired=False).account_id == "selected"
    sent = []

    def handler(request):
        sent.append(request)
        if change == "401" and len(sent) == 1:
            write_auth_json(tmp_path, account_id="other")
            return httpx.Response(401)
        return httpx.Response(200, json={})

    if change == "before":
        write_auth_json(tmp_path, account_id="other")
    elif change != "401":
        data = json.loads(path.read_text())
        data["tokens"][change] = make_test_jwt(account_id="other")
        path.write_text(json.dumps(data))
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        rpc = asb.AsbClient(manager, http_client=client)
        with pytest.raises(AuthError):
            if method == "ATTACH":
                list(rpc.attach("t"))
            else:
                rpc.unary(asb.RPC_METHODS[method], {"history": "private"})
    assert len(sent) == int(change == "401")


def test_t1_refreshing_read_cannot_override_selection(tmp_path):
    write_auth_json(tmp_path, account_id="selected")
    selected = auth.load_auth_file(tmp_path)
    write_auth_json(tmp_path, account_id="other")
    other = auth.load_auth_file(tmp_path)
    provider = SimpleNamespace(read=lambda *, refresh_if_expired: other if refresh_if_expired else selected)
    with asb.AsbClient(provider) as rpc, pytest.raises(AuthError):
        rpc._headers()


@pytest.mark.parametrize("expiry", [-1, 10])
def test_t1_rotation_cannot_switch_account(tmp_path, monkeypatch, expiry):
    write_auth_json(tmp_path, account_id="selected", exp=int(time.time()) + expiry)
    manager = auth.AuthManager(tmp_path, codex_bin="fixture")

    def rotate(*args, **kwargs):
        write_auth_json(tmp_path, account_id="other")
        return {1: {"result": {}}, 2: {"result": {"account": {"type": "chatgpt"}}}}

    monkeypatch.setattr(auth, "run_app_server_rpc", rotate)
    manager.read(refresh_if_expired=False)
    with pytest.raises(AuthError):
        manager.read()


def test_t1_same_account_can_rotate(tmp_path):
    write_auth_json(tmp_path, account_id="selected")
    manager = auth.AuthManager(tmp_path)
    before = manager.read(refresh_if_expired=False)
    write_auth_json(tmp_path, account_id="selected", exp=int(time.time()) + 7200)
    assert manager.read().access_token != before.access_token


@pytest.mark.parametrize("source", ["turn", "items", "offline"])
@pytest.mark.parametrize("conflict", ["failure", "status", "bytes", "malformed", "scope"])
def test_t3_contradiction_precedes_publication(files, picture, source, conflict):
    stream = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(stream, "PNG")
    other = binary_part(stream.getvalue())
    bad = {
        "failure": generation(picture, failure={}),
        "status": generation(picture, status="failed"),
        "bytes": generation(other),
        "malformed": generation(picture, result="bad!"),
        "scope": generation(picture, threadId="elsewhere"),
    }[conflict]
    items = [generation(picture), bad]
    if source == "offline":
        frames = [*(completed(item) for item in items), done("t", "turn-1")]
        result = recover_result(map(json.dumps, frames), files=files)
        assert result == {"status": "failed", "text": "", "code": "image_generation_failed"}
    else:
        rpc = Wire()
        turn = {"id": "turn-1", "status": "completed"}
        rpc.listed_turns["t"] = [turn]
        if source == "turn":
            turn["items"] = items
        else:
            rpc.list_items = lambda *a, **kw: {"items": items}
        driver = asb.AsbTurnDriver(rpc, "t", files=files)
        driver.recover_existing("turn-1")
        assert driver.error_code == "image_generation_failed"
        assert [e.type for e in driver.events(timeout=1)] == ["failed"]
    assert not files._store._entries


def test_t3_progress_stub_and_repeats_charge_one_image(files, picture):
    progress = generation(picture, status="generating", result="")
    stub = generation(picture, result="")
    items = [progress, stub, *([generation(picture)] * 40), stub]
    frames = [*(completed(item) for item in items), done("t", "turn-1")]
    result = recover_result(map(json.dumps, frames), files=files)
    assert result["status"] == "completed"
    assert len(result["images"]) == len(files._store._entries) == 1


def message(ident, text):
    return {"agentMessage": {"id": ident, "text": text}}


def recovered_events(driver):
    return [(event.type, event.text) for event in driver.events(timeout=12)]


@pytest.mark.parametrize("source", ["turn", "items", "terminal", "prefix", "anonymous", "partial", "stub"])
def test_t2_ordered_replay(files, picture, source):
    rpc = Wire()
    first = message("a", "before")
    last = message("b", "after")
    if source == "anonymous":
        for item in (first, last):
            del item["agentMessage"]["id"]
    image = generation(picture)
    items = [first, image, last]
    if source != "anonymous":
        items.extend([first, image])
    turn = {"id": "turn-1", "status": "completed"}
    rpc.listed_turns["t"] = [turn]
    if source != "items":
        turn["items"] = items
    if source == "stub":
        turn["items"] = [first, generation(picture, result=""), last]
    rpc.list_items = lambda *a, **kw: {"data": {"values": [{"item": it, "turnId": "turn-1"} for it in items]}}
    driver = asb.AsbTurnDriver(rpc, "t", files=files)
    if source == "terminal":
        rpc.script = lambda *_: [notif("turnCompleted", threadId="t", turn=turn)]
        driver.start("go", model="m", effort=None)
    elif source in ("prefix", "partial"):
        rpc.script = lambda *_: [
            completed(first)
            if source == "prefix"
            else notif("itemAgentMessageDelta", threadId="t", turnId="turn-1", itemId="a", delta="be"),
            None,
        ]
        driver.start("go", model="m", effort=None)
    else:
        driver.recover_existing("turn-1")
    events = recovered_events(driver)
    prefix = ["be", "fore"] if source == "partial" else ["before"]
    assert events == [
        *(("text_delta", value) for value in prefix),
        ("image_generation", ""),
        ("text_delta", "after"),
        ("completed", "beforeafter"),
    ]
    assert driver.text == "beforeafter"


@pytest.mark.parametrize("snapshot", [False, True])
def test_t2_offline_keeps_distinct_messages(files, picture, snapshot):
    first = message("a", "same")
    items = [first, generation(picture), message("b", "same"), first]
    turn = {"id": "turn-1", "status": "completed", "items": items}
    frames = (
        [notif("turnCompleted", threadId="t", turn=turn)]
        if snapshot
        else [*(completed(item) for item in items), done("t", "turn-1")]
    )
    result = recover_result(map(json.dumps, frames), files=files)
    assert result["text"] == "samesame"
    assert len(result["images"]) == 1


@pytest.mark.parametrize("history", ["empty", "image", "mixed", "unavailable", "truncated", "foreign"])
def test_t2_orphan_requires_verified_history(files, picture, history):
    from dot_bridge.result_recovery import GeneratedImages

    rpc = Wire()
    rpc.listed_turns["t"] = [{"id": "u", "status": "completed", "items": []}]
    images = GeneratedImages(files)

    def list_items(tid, *, turn_id, limit):
        assert (tid, turn_id) == ("t", "u")
        if history == "unavailable":
            raise OSError
        if history == "truncated":
            return {"items": [], "nextCursor": "more"}
        if history == "foreign":
            return {"items": [{"agentMessage": {"text": "wrong", "turnId": "v"}}]}
        if history == "mixed":
            return {"items": [message("a", "A"), generation(picture), message("b", "B")]}
        return {"items": [generation(picture)] if history == "image" else []}

    rpc.list_items = list_items

    def recover():
        return rpc._try_recover_completed_turn("t", "u", images=images, verify_history=True, propagate_error=True)

    if history in ("unavailable", "truncated", "foreign"):
        with pytest.raises(asb.BridgeError) as error:
            recover()
        assert error.value.code == "stream_lost"
        assert not files._store._entries
    else:
        assert recover()[:2] == ("completed", "AB" if history == "mixed" else "")
        assert len(images.images) == int(history != "empty")


@pytest.mark.parametrize("boundary", ["resume", "attach", "add_user_message"])
def test_r6_mutation_boundary(boundary):
    rpc = Wire()

    def disconnect(*args, **kwargs):
        raise OSError("offline")

    setattr(rpc, boundary, disconnect)
    driver = asb.AsbTurnDriver(rpc, "t")
    with pytest.raises(OSError) as error:
        driver.start("question", model="m", effort=None, resume=True)
    assert getattr(error.value, "before_dispatch", False) is (boundary != "add_user_message")


def test_r7_outer_retry_counts_one_operation(tmp_path, monkeypatch):
    write_auth_json(tmp_path)
    monkeypatch.setattr(asb, "backoff", lambda *a, **kw: 0)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(503))) as client:
        rpc = asb.AsbClient(auth.AuthManager(tmp_path), http_client=client)
        for _ in range(3):
            with pytest.raises(asb.AsbRpcError):
                asb.retry_rpc(lambda: rpc.list_turns("t"))
        with pytest.raises(asb.BridgeError) as error:
            rpc.list_turns("t")
        assert error.value.code == "upstream_unavailable"


@pytest.mark.parametrize("attach", [False, True])
def test_r9_reject_encoded_diagnostic_before_body(tmp_path, attach):
    write_auth_json(tmp_path)
    encodings = []

    def unread():
        pytest.fail("encoded diagnostic was consumed")
        yield b""

    def handler(request):
        encodings.append(request.headers["Accept-Encoding"])
        return httpx.Response(400, headers={"Content-Encoding": "gzip"}, content=unread())

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        rpc = asb.AsbClient(auth.AuthManager(tmp_path), http_client=client)
        with pytest.raises(asb.BackendError):
            if attach:
                list(rpc.attach("t"))
            else:
                rpc.list_turns("t")
    assert encodings == ["identity"]


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("with_ids", [False, True])
def test_t2_attach_completed_items_without_terminal_snapshot(files, picture, legacy, with_ids):
    rpc = Wire()
    first, second = message("a", "same"), message("b", "same")
    if not with_ids:
        for item in (first, second):
            del item["agentMessage"]["id"]
    rpc.script = lambda t, n, _: [completed(first), completed(generation(picture)), completed(second), done(t, n)]
    if legacy:
        chunks = []
        result = rpc.run_turn("go", thread_id="t", files=files, timeout=15, on_delta=chunks.append)
        assert result.text == "samesame" and chunks == ["same", "same"]
    else:
        driver = asb.AsbTurnDriver(rpc, "t", files=files)
        driver.start("go", model="m", effort=None)
        assert recovered_events(driver) == [
            ("text_delta", "same"),
            ("image_generation", ""),
            ("text_delta", "same"),
            ("completed", "samesame"),
        ]


@pytest.mark.parametrize(
    "bad",
    [
        {"turnId": "wrong", "items": []},
        {"data": {"values": [message("a", "first")], "nextCursor": "more"}},
        {"items": [{"item": None}]},
    ],
)
def test_t2_ambiguous_history_fails(bad, files):
    rpc = Wire()
    rpc.listed_turns["t"] = [{"id": "u", "status": "completed"}]
    rpc.list_items = lambda *a, **kw: bad
    driver = asb.AsbTurnDriver(rpc, "t", files=files)
    driver.recover_existing("u")
    assert driver.error_code == "stream_lost"


def test_t2_anonymous_history_keeps_distinct_items(files, picture):
    rpc = Wire()
    text = {"agentMessage": {"text": "same"}}
    rpc.listed_turns["t"] = [{"id": "u", "status": "completed", "items": [text, text, generation(picture), text]}]
    driver = asb.AsbTurnDriver(rpc, "t", files=files)
    driver.recover_existing("u")
    assert recovered_events(driver) == [
        ("text_delta", "same"),
        ("text_delta", "same"),
        ("image_generation", ""),
        ("text_delta", "same"),
        ("completed", "samesamesame"),
    ]


def test_detach_stale_local_tool_pause_leaves_remote_running():
    from test_worker_plane import tool_req

    rpc = Wire()
    rpc.script = lambda t, n, _: [tool_req(t, n, "r", "fixture", {})]
    driver = asb.AsbTurnDriver(rpc, "t")
    driver.start("go", model="m", effort=None)
    assert next(driver.events(timeout=5)).type == "tool_call"
    driver.detach()
    driver.detach()
    driver._pump.join(3)
    assert not driver._pump.is_alive()
    assert driver.error_code == "stream_lost"
    assert [event.type for event in driver.events(timeout=1)] == ["failed"]
    assert not rpc.interrupts and not rpc.responses and rpc.attach_count == 1


@pytest.mark.parametrize("scope", ["turn", "wrapper", "message", "page", "items"])
def test_t2_scope_conflict_in_nested_history(scope, files):
    rpc = Wire()
    text = message("m", "private")
    wrapped = {"item": text}
    turn = {"id": "u", "status": "completed", "items": {"values": [wrapped]}}
    page = {"data": {"values": [turn]}}
    conflicting = {
        "turn": turn,
        "wrapper": wrapped,
        "message": text["agentMessage"],
        "page": page,
        "items": turn["items"],
    }[scope]
    conflicting["turnId"] = "other"
    rpc.list_turns = lambda *a, **kw: page
    driver = asb.AsbTurnDriver(rpc, "t", files=files)
    driver.recover_existing("u")
    assert driver.error_code == "stream_lost"
    assert [event.type for event in driver.events(timeout=1)] == ["failed"]


def test_t2_incomplete_turn_items_require_complete_page(files):
    rpc = Wire()
    turn = {"id": "u", "status": "completed", "items": {"values": [message("m", "a")], "nextCursor": "more"}}
    rpc.listed_turns["t"] = [turn]
    rpc.list_items = lambda *a, **kw: {"items": [message("m", "a"), message("m2", "b")]}
    driver = asb.AsbTurnDriver(rpc, "t", files=files)
    driver.recover_existing("u")
    assert recovered_events(driver) == [("text_delta", "a"), ("text_delta", "b"), ("completed", "ab")]


def test_t2_duplicate_delta_for_delivered_identity(files):
    rpc = Wire()
    rpc.script = lambda t, n, _: [
        completed(message("old", "same")),
        notif("itemAgentMessageDelta", threadId=t, turnId=n, itemId="old", delta="same"),
        completed(message("new", "same")),
        done(t, n),
    ]
    driver = asb.AsbTurnDriver(rpc, "t", files=files)
    driver.start("go", model="m", effort=None)
    events = list(driver.events(timeout=5))
    assert [event.data.get("item_id") for event in events[:-1]] == ["old", "new"]
    assert events[-1].text == "samesame"


def test_t3_identical_decoded_bytes_reuse_inspection(files, picture, monkeypatch):
    from unittest.mock import Mock

    from dot_bridge import result_recovery

    inspect = Mock(wraps=binary_part)
    monkeypatch.setattr(result_recovery, "binary_part", inspect)
    frames = [completed(generation(picture)), completed(generation(picture)), done("t", "turn-1")]
    assert recover_result(map(json.dumps, frames), files=files)["status"] == "completed"
    assert inspect.call_count == 1


def test_t2_truncated_turn_cannot_supply_unverified_prefix(files):
    rpc = Wire()
    turn = {"id": "u", "status": "completed", "items": {"values": [message("m", "partial")], "nextCursor": "more"}}
    rpc.listed_turns["t"] = [turn]
    rpc.list_items = lambda *a, **kw: {"items": []}
    driver = asb.AsbTurnDriver(rpc, "t", files=files)
    driver.recover_existing("u")
    assert driver.error_code == "stream_lost" and not driver.text


def test_t2_live_nested_text_scope(files):
    rpc = Wire()
    rpc.script = lambda t, n, _: [completed({"agentMessage": {"turnId": "other", "text": "private"}}), done(t, n)]
    driver = asb.AsbTurnDriver(rpc, "t", files=files)
    driver.start("go", model="m", effort=None)
    assert [event.type for event in driver.events(timeout=5)] == ["failed"]
    assert driver.error_code == "stream_lost"


@pytest.mark.parametrize("conflict", ["wrapper", "variant", "status"])
def test_t3_wrapped_failure_cannot_hide_behind_inline_result(files, picture, conflict):
    image = generation(picture)
    if conflict == "wrapper":
        extra = {"item": image, "failure": {}}
    elif conflict == "variant":
        extra = {**image, "imageGenerationCall": {**image["imageGeneration"], "status": "failed"}}
    else:
        extra = {**image, "status": "failed"}
    rpc = Wire()
    rpc.listed_turns["t"] = [{"id": "u", "status": "completed", "items": [image, extra]}]
    driver = asb.AsbTurnDriver(rpc, "t", files=files)
    driver.recover_existing("u")
    assert driver.error_code == "image_generation_failed"
    assert not files._store._entries


@pytest.mark.parametrize("attach", [False, True])
def test_r9_oversize_diagnostic_cannot_supply_typed_evidence(tmp_path, attach):
    write_auth_json(tmp_path)

    def chunks():
        yield b'{"code": 4, "message": "unconfirmed"}'.ljust(asb.upstream.MAX_DIAGNOSIS_BYTES + 1)
        pytest.fail("read past the diagnostic limit")

    def handler(request):
        return httpx.Response(400, content=chunks())

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        rpc = asb.AsbClient(auth.AuthManager(tmp_path), http_client=client)
        with pytest.raises(asb.AsbRpcError) as error:
            if attach:
                list(rpc.attach("t"))
            else:
                rpc.list_turns("t")
    assert error.value.rpc_code is None
    assert "unconfirmed" not in str(error.value)
