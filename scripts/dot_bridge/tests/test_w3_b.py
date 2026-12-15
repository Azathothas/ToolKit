# SPDX-License-Identifier: 0BSD
"""Offline wire fixtures. No accounts, network, generation service or local image paths."""

from __future__ import annotations

import base64
import io
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from PIL import Image
from test_worker_plane import FakeAsb, FakeBackend, done, notif, tool_req

from dot_bridge import asb, contract
from dot_bridge.artifacts import ArtifactStore
from dot_bridge.asb import AsbClient, AsbTurnDriver
from dot_bridge.errors import BridgeError, ValidationError
from dot_bridge.media import MediaError, MediaPart, binary_part, text_part
from dot_bridge.result_recovery import recover_result
from dot_bridge.worker_plane import WorkerPool, map_tools


@pytest.fixture(scope="module")
def picture():
    stream = io.BytesIO()
    Image.new("RGB", (8, 8), "purple").save(stream, "PNG")
    return binary_part(stream.getvalue(), detail="original")


@pytest.fixture
def files():
    store = ArtifactStore()
    try:
        yield store.scope("client", "member")
    finally:
        store.close()


def generation(picture, ident="ig_1", **fields):
    result = base64.b64encode(picture.data).decode()
    return {
        "imageGeneration": {
            "id": ident,
            "status": "completed",
            "result": result,
            "savedPath": "never-open-me",
            "revisedPrompt": "private",
            **fields,
        }
    }


def completed(item, turn="turn-1", thread="t"):
    return notif("itemCompleted", threadId=thread, turnId=turn, item=item)


class Wire(FakeAsb):
    """Exercise both real serializers on the two drivers."""

    add_user_message = AsbClient.add_user_message
    respond_server_request = AsbClient.respond_server_request
    run_turn = AsbClient.run_turn
    _safe_interrupt = AsbClient._safe_interrupt

    def unary(self, method, request, **kwargs):
        if method == asb.RPC_METHODS["ADD_USER_MESSAGE"]:
            self.values = request["input"]["values"]
            return super().add_user_message(request["threadId"], self.values)
        assert method == asb.RPC_METHODS["RESPOND_SERVER_REQUEST"]
        reply = request["result"]["dynamicToolCallResponse"]
        self.responses.append(reply)
        self.feed(request["threadId"]).put(done(request["threadId"], "turn-1"))
        return {}


@pytest.mark.parametrize("legacy", [True, False])
def test_ordered_turn_and_tool_reply(legacy, picture, files):
    rpc = Wire()
    parts = [text_part("before"), picture, text_part("after"), picture]
    rpc.script = lambda t, n, _: [tool_req(t, n, "r", "fixture", {})] * 2
    if legacy:
        result = rpc.run_turn(parts, thread_id="t", files=files, tool_handler=lambda *_: parts, timeout=5)
        assert result.status == "completed" and len(result.tool_calls) == 1
    else:
        driver = AsbTurnDriver(rpc, "t", files=files)
        driver.start(tuple(parts), model="m", effort=None)
        assert [e.type for e in driver.events(timeout=3)] == ["tool_call"]
        with pytest.raises(MediaError):
            driver.submit_tool_output("r", [{"file_id": "upstream"}])
        driver.submit_tool_output("r", parts, success=False)
        assert driver.wait(3) == "completed"
    image = {"image": {"image": {"url": picture.data_url(), "detail": "IMAGE_DETAIL_ORIGINAL"}}}
    assert rpc.values == [{"text": {"text": "before"}}, image, {"text": {"text": "after"}}, image]
    tool_image = {"inputImage": {"imageUrl": picture.data_url()}}
    assert rpc.responses == [
        {
            "success": legacy,
            "contentItems": {
                "values": [{"inputText": {"text": "before"}}, tool_image, {"inputText": {"text": "after"}}, tool_image]
            },
        }
    ]


def test_legacy_json_and_typed_tool_content(picture):
    assert asb._tool_output({"answer": 3}) == [{"inputText": {"text": '{"answer": 3}'}}]
    assert asb._tool_output([picture.to_input()]) == [{"inputImage": {"imageUrl": picture.data_url()}}]
    assert asb.input_values([picture])[0]["image"]["image"]["url"] == picture.data_url()
    assert asb.input_values([], tool=True) == [{"inputText": {"text": ""}}]


@pytest.mark.parametrize(
    "bad",
    [
        [MediaPart("audio", "user", None, None, "audio/wav", b"audio")],
        [{"image": {"image2": {"fileId": "remote"}}}],
        [{"type": "localImage", "path": "x"}],
        [],
        [text_part(" ")],
        " ",
    ],
)
def test_unsupported_before_any_rpc(bad):
    rpc = Wire()
    with pytest.raises(ValidationError):
        rpc.run_turn(bad)
    with pytest.raises(ValidationError):
        AsbTurnDriver(rpc, "t").start(bad, model="m", effort=None)
    assert not rpc.forks and not rpc.attach_count


def test_native_generation_closed_client_function_open(picture):
    rpc = Wire()
    with pytest.raises(ValidationError):
        rpc.run_turn([picture], dynamic_tools=[{"type": "image_generation"}])
    assert not rpc.forks
    with pytest.raises(ValidationError):
        map_tools([{"type": "image_generation"}])
    _, meta, skipped = map_tools(
        [{"type": "function", "name": "image_gen__imagegen", "parameters": {"type": "object"}}]
    )
    assert not skipped and ("local__image_gen__imagegen", None) in meta
    with pytest.raises(MediaError):
        asb.input_values([picture] * 33)


def verify(images, picture, files):
    assert len(images) == 1
    data = images[0]
    artifact = files.get(data["artifact"]["id"], purpose="generated")
    assert artifact.data == picture.data and artifact.mime == "image/png"
    assert data == {"status": "completed", "id": "ig_1", "artifact": artifact.metadata()}
    with pytest.raises(MediaError):
        files.resolve(artifact.id)
    with pytest.raises(MediaError):
        files._store.scope("client", "other").get(artifact.id)
    assert len(files._store._entries) == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_reconnect_duplicate_raw_and_snapshot(legacy, picture, files, monkeypatch):
    rpc = Wire()
    monkeypatch.setattr(asb, "backoff", lambda *a, **kw: 0)
    image = generation(picture)
    raw = notif(
        "rawResponseItemCompleted",
        threadId="t",
        turnId="turn-1",
        item={"imageGenerationCall": image["imageGeneration"]},
    )
    terminal = notif(
        "turnCompleted", threadId="t", turn={"id": "turn-1", "status": "completed", "items": {"values": [image]}}
    )
    rpc.script = lambda *_: [
        completed(generation(picture, "wrong"), thread="other"),
        completed(generation(picture, "old"), turn="old"),
        raw,
        None,
        raw,
        completed(image),
        terminal,
    ]
    if legacy:
        result = rpc.run_turn([picture], thread_id="t", files=files, timeout=8)
        assert result.reattached and result.status == "completed" and result.text == ""
        verify(result.to_dict()["images"], picture, files)
    else:
        driver = AsbTurnDriver(rpc, "t", files=files)
        driver.start([picture], model="m", effort=None)
        events = list(driver.events(timeout=8))
        assert [e.type for e in events] == ["image_generation", "completed"]
        assert not events[-1].text
        verify([events[0].data], picture, files)
    assert rpc.attach_count == 2 and len(rpc.added) == 1


@pytest.mark.parametrize("partial", [False, True])
def test_recover_existing_from_turn_or_items(partial, picture, files):
    rpc = Wire()
    image = generation(picture)
    stub = generation(picture, result="") if partial else image
    turn = {"id": "n", "status": "completed", "items": [stub, {"agentMessage": {"text": "answer"}}]}
    rpc.listed_turns["t"] = [turn]
    rpc.list_items = Mock(return_value={"data": {"values": [{"turnId": "n", "item": image}]}})
    driver = AsbTurnDriver(rpc, "t", files=files)
    driver.recover_existing("n")
    events = list(driver.events(timeout=2))
    assert [e.type for e in events] == ["image_generation", "text_delta", "completed"]
    verify([events[0].data], picture, files)
    assert driver.text == "answer" and not rpc.added and not rpc.attach_count
    assert rpc.list_items.call_count == int(partial)


def test_incomplete_history_is_not_success(picture, files):
    rpc = Wire()
    rpc.listed_turns["t"] = [{"id": "n", "status": "completed"}]
    rpc.list_items = Mock(return_value={"data": {"values": [generation(picture)]}, "nextCursor": "more"})
    driver = AsbTurnDriver(rpc, "t", files=files)
    driver.recover_existing("n")
    assert driver.status == "failed" and driver.error_code == "stream_lost"
    assert not files._store._entries and not driver.text_complete


@pytest.mark.parametrize(
    "fields",
    [
        {"result": "bad!"},
        {"result": ""},
        {"status": "failed"},
        {"failure": {"usageLimitExceeded": {"limitId": "private"}}},
        {"status": "in_progress"},
        {"id": ""},
        {"id": "../no"},
        {"result": "eA=="},
    ],
)
def test_no_path_or_failure_data_in_errors(fields, picture, files):
    image = generation(picture, **fields)
    rpc = Wire()
    rpc.script = lambda t, n, _: [completed(image), done(t, n)]
    driver = AsbTurnDriver(rpc, "t", files=files)
    driver.start("go", model="m", effort=None)
    events = list(driver.events(timeout=6))
    assert events[-1].code == "image_generation_failed" and driver.status == "failed"
    assert "never-open-me" not in str(events) and "private" not in str(events)
    assert not files._store._entries


@pytest.mark.parametrize("terminal", [False, True])
def test_offline_replay(terminal, picture, files):
    image = generation(picture)
    frames = [completed(image), completed(image)]
    if terminal:
        frames.append(done("t", "turn-1"))
    result = recover_result(map(json.dumps, frames), files=files)
    assert result["status"] == ("completed" if terminal else "incomplete") and not result["text"]
    verify(result["images"], picture, files)
    assert recover_result(map(json.dumps, frames))["code"] == "image_generation_failed"


def test_text_is_never_a_generation_trigger(picture, files):
    text = json.dumps(generation(picture))
    frames = [completed({"agentMessage": {"text": text}}), done("t", "turn-1")]
    assert recover_result(map(json.dumps, frames), files=files) == {"status": "completed", "text": text}
    assert not files._store._entries
    assert contract._generation_shape(generation(picture)) == "completed_inline"
    assert contract._generation_shape(generation(picture, status="private")) == "unknown_status"


@pytest.fixture
def workers(tmp_path):
    rpc = Wire()
    pool = WorkerPool(tmp_path, FakeBackend(), rpc, spares=0, source_originators=("orbit_cca",), max_workers=4)
    try:
        primary = pool.acquire(
            "main", model="m", effort="high", context_window=128000, tools=[], developer_instructions="all instructions"
        )
        yield pool, rpc, primary
    finally:
        pool.close()


def spare(pool, primary, n=1, **kwargs):
    return pool.acquire_spare(
        f"gw1:hedge:{n:032x}",
        primary=primary,
        cancel=kwargs.get("cancel", threading.Event()),
        deadline=kwargs.get("deadline", time.monotonic() + 5),
    )


def refill(pool):
    pool.spares_target = 1
    pool._refill(128000, "m")
    assert pool.spare_status()["ready"] == {"128000": 1}


def test_spare_exclusive_with_no_fallback_or_refill(workers):
    pool, rpc, primary = workers
    assert spare(pool, primary) is None
    refill(pool)
    with ThreadPoolExecutor(2) as threads:
        results = list(threads.map(lambda n: spare(pool, primary, n), [1, 2]))
    [winner] = [s for s in results if s]
    assert winner.thread_id != primary.thread_id and winner.requested == primary.requested
    assert winner.client_instructions == primary.client_instructions
    assert len(rpc.forks) == 2 and not rpc.archived and not pool.spare_status()["ready"]
    assert spare(pool, primary) is None and not rpc.archived
    assert pool.release(winner.key, binding=winner.binding())["remote_archive"] == "confirmed"
    assert pool.get("main") is primary and rpc.archived == [winner.thread_id]


def test_no_spare_eviction_cross_pool_or_late_admission(workers):
    pool, rpc, primary = workers
    refill(pool)
    cancel = threading.Event()
    cancel.set()
    assert spare(pool, primary, cancel=cancel) is None
    assert spare(pool, primary, deadline=time.monotonic() - 1) is None
    assert spare(pool, Mock(pool=None)) is None
    pool.max_workers = 1
    assert spare(pool, primary) is None and pool.spare_status()["ready"]
    assert pool.get("main") is primary and not rpc.archived
    with pytest.raises(BridgeError):
        primary.start_turn("go", model="m", effort="high", deadline=time.monotonic() - 1)
    assert not rpc.added


def test_handle_returns_images_without_registry_bytes(workers, picture, files):
    pool, rpc, primary = workers
    rpc.script = lambda t, n, _: [completed(generation(picture), thread=t, turn=n), done(t, n)]
    handle = primary.start_turn([picture], files=files, model="m", effort="high")
    assert [e.type for e in handle.events(timeout=8)] == ["image_generation", "completed"]
    verify(handle.images, picture, files)
    stored = json.dumps(pool.registry.load())
    assert "never-open-me" not in stored and "base64" not in stored
    assert handle.images[0]["artifact"]["id"] not in stored


@pytest.mark.parametrize("source", ["turn", "items", "terminal"])
def test_image_only_recovery_on_legacy_driver(picture, files, source):
    rpc = Wire()
    image = generation(picture)
    items = {"values": [image]}
    turn = {"id": "turn-1", "status": "completed"}
    if source != "items":
        turn["items"] = items
    rpc.listed_turns["t"] = [turn]
    rpc.list_items = Mock(return_value={"data": items})
    rpc.script = lambda *_: [notif("turnCompleted", threadId="t", turn=turn) if source == "terminal" else None]
    result = rpc.run_turn("go", thread_id="t", ephemeral=False, files=files, timeout=8)
    assert result.status == "completed" and result.text == ""
    verify(result.images, picture, files)
    assert rpc.list_items.call_count == int(source == "items")
    assert len(rpc.added) == 1


def test_failure_only_in_terminal_items(picture, files):
    turn = {"id": "n", "status": "failed", "items": [generation(picture, status="failed", result="", failure={})]}
    rpc = Wire()
    rpc.listed_turns["t"] = [turn]
    driver = AsbTurnDriver(rpc, "t", files=files)
    driver.recover_existing("n")
    assert driver.error_code == "image_generation_failed"
    assert not files._store._entries


def test_wrapped_history_cannot_publish_another_turn(picture, files):
    rpc = Wire()
    rpc.listed_turns["t"] = [{"id": "n", "status": "completed"}]
    rpc.list_items = Mock(return_value={"items": [{"turnId": "old", "item": generation(picture)}]})
    driver = AsbTurnDriver(rpc, "t", files=files)
    driver.recover_existing("n")
    assert driver.status == "failed" and not files._store._entries


def test_distinct_ids_with_identical_pixels_survive(picture, files):
    first = generation(picture)["imageGeneration"]
    items = [{"type": "image_generation_call", **first}, generation(picture), generation(picture, "ig_2")]
    frames = [notif("turnCompleted", threadId="t", turn={"id": "n", "status": "completed", "items": items})]
    result = recover_result(map(json.dumps, frames), files=files)
    assert [i["id"] for i in result["images"]] == ["ig_1", "ig_2"]
    assert len(files._store._entries) == 2


@pytest.mark.parametrize(
    "body",
    [
        {"inputImage": {"imageUrl": "file:///disabled"}},
        {"inputImage": {"fileId": "remote"}},
        {"inputText": {"text": "ok"}, "inputAudio": {"audioUrl": "x"}},
        {"inputAudio": {"audioUrl": "x"}},
    ],
)
def test_low_level_tool_reply_gate(body):
    with pytest.raises(MediaError):
        Wire().respond_server_request("t", "r", content_items=[body])


def test_echoed_media_redacted(picture):
    value = asb._unwrap_asb_error("AddUserMessage", 400, {"message": "Refused " + picture.data_url()})
    assert "base64" not in str(value) and "iVBOR" not in str(value)


@pytest.mark.parametrize(
    ("status", "code", "expected"), [(429, 8, "rejected"), (503, 8, "unknown"), (429, 14, "unknown")]
)
def test_typed_dot_admission_evidence(workers, status, code, expected):
    from dot_bridge.errors import UsageLimitExceededError

    _, rpc, session = workers
    failure = UsageLimitExceededError("limit", status_code=status, rpc_code=code)
    rpc.add_user_message = Mock(side_effect=failure)
    with pytest.raises(BridgeError) as caught:
        session.start_turn("go", model="m", effort=None)
    assert caught.value.code == "dot_worker_limit"
    assert asb.submission_evidence(caught.value) == expected
    assert rpc.add_user_message.call_count == 1


def test_stale_spare_does_not_create_or_retry(workers):
    pool, rpc, primary = workers
    refill(pool)
    stale = pool._spares[128000][0][0].thread_id
    rpc.archived.append(stale)
    assert spare(pool, primary) is None
    assert len(rpc.forks) == 2 and pool._reserved == 0 and pool.get("main") is primary
    assert not pool.spare_status()["ready"]


def test_spare_cancellation_during_lease(workers):
    pool, rpc, primary = workers
    refill(pool)
    cancel = threading.Event()
    rpc.update_config = Mock(side_effect=lambda *a, **kw: cancel.set())
    assert spare(pool, primary, cancel=cancel) is None
    assert len(rpc.archived) == 1 and primary.thread_id not in rpc.archived
    assert len(rpc.forks) == 2 and not rpc.added


def test_codex_prewarm_protocol_fixture(picture, files):
    rpc = Wire()
    rpc.script = lambda t, n, _: [completed(generation(picture), thread=t, turn=n), done(t, n)]
    result = rpc.run_turn([picture], files=files, model="fixture", timeout=8)
    assert rpc.forks[0]["prewarm"]["model"] == "fixture"
    assert rpc.values[0]["image"]["image"]["url"] == picture.data_url()
    verify(result.images, picture, files)


def test_same_turn_recovery_reuses_live_handle_and_respects_deletion(workers, picture, files):
    _, rpc, session = workers
    turn = {"id": "n", "status": "completed", "items": [generation(picture)]}
    rpc.listed_turns[session.thread_id] = [turn]
    handle = session.recover_existing("n", files=files)
    verify(handle.images, picture, files)
    assert session.recover_existing("n", files=files).images == handle.images
    with pytest.raises(BridgeError):
        session.recover_existing("n", files=files._store.scope("client", "elsewhere"))
    files.delete(handle.images[0]["artifact"]["id"])
    assert session.recover_existing("n", files=files).error_code == "image_generation_failed"
    assert not files._store._entries and not rpc.added


def test_terminal_stub_recovers_scoped_inline_copy(files, picture):
    rpc = Wire()
    rpc.script = lambda t, n, _: [completed(generation(picture, result="")), done(t, n)]
    rpc.list_items = Mock(return_value={"items": [{"turnId": "turn-1", "item": generation(picture)}]})
    driver = AsbTurnDriver(rpc, "t", files=files)
    driver.start("go", model="m", effort=None)
    events = list(driver.events(timeout=8))
    assert [e.type for e in events] == ["image_generation", "completed"]
    verify([events[0].data], picture, files)
    rpc.list_items.assert_called_once_with("t", turn_id="turn-1", limit=200)


def test_contract_probe_is_passive_and_records_only_categories(picture):
    from test_contract import _clients

    clients = _clients(backend={"threads": {"items": [{"thread_id": "t"}]}})
    clients.asb.list_turns = Mock(
        return_value={
            "turns": [
                {
                    "id": "n",
                    "status": "completed",
                    "items": [
                        generation(picture),
                        generation(picture, result=""),
                        generation(picture, status="private"),
                    ],
                }
            ]
        }
    )
    result = contract._collect_values(clients)
    assert result["image_generation"] == ["completed_inline", "missing_inline", "unknown_status"]
    assert "private" not in json.dumps(result)
    clients.asb.list_turns.assert_called_once()
