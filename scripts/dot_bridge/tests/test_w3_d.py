# SPDX-License-Identifier: 0BSD
"""Conversation-level media tests, with scripted Dot transport only."""

import base64
import copy
import io
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image
from provider_harness import Harness
from test_worker_plane import FakeAsb, FakeBackend, done, make_pool, tool_req

from dot_bridge import media
from dot_bridge import provider_bridge as bridge
from dot_bridge.artifacts import ArtifactStore
from dot_bridge.asb import TurnEvent
from dot_bridge.errors import AsbRpcError, BridgeError, ValidationError
from dot_bridge.profiles import resolve_profile
from dot_bridge.replay import Receipt
from dot_bridge.responses import ChatEncoder, ResponseHistory, ResponsesEncoder, Turn

MODEL = "gpt-6.3-astra"


def png(color="blue"):
    buf = io.BytesIO()
    Image.new("RGB", (8, 9), color).save(buf, "PNG")
    return buf.getvalue()


def picture(color="blue", detail="high"):
    data = base64.b64encode(png(color)).decode()
    return {"type": "input_image", "image_url": "data:image/png;base64," + data, "detail": detail}


def msg(*content, role="user"):
    return {"role": role, "content": list(content)}


def result(call, *content, **kwargs):
    return {"type": "function_call_output", "output": list(content), "call_id": call, **kwargs}


def parse(items, files=None, wire="responses", **kw):
    return bridge.parse_request(
        {"input": items, "model": MODEL, **kw},
        {"thread-id": "thread"},
        wire=wire,
        defaults=bridge.RequestDefaults(),
        files=files,
    )


def flat(parts):
    return "".join(p.text if p.kind == "text" else "<image>" for p in parts)


def chat(image):
    source = {"url": image["image_url"], "detail": image["detail"]}
    return bridge.chat_to_responses({"messages": [msg("before", {"type": "image_url", "image_url": source}, "after")]})[
        "input"
    ]


def test_chat_prefix_digest_detail_and_boundaries():
    items = chat(picture())
    req = parse(items, wire="chat")
    assert req.has_media
    first = bridge.item_hash(req.items[0])
    assert first == bridge.item_hash(msg("before", picture(), "after"))
    assert first == bridge.item_hash(copy.deepcopy(req).items[0])
    assert first != bridge.item_hash(chat(picture("red"))[0])
    assert first != bridge.item_hash(chat(picture(detail="low"))[0])
    assert first != bridge.item_hash(msg("before", "after", picture()))
    assert first != bridge.item_hash(msg("before", picture(), "after", role="assistant"))
    assert "base64" not in json.dumps(bridge.normalize_item(items[0]))
    parts = bridge.render_turn(req.items)
    assert flat(parts) == "before<image>after"
    assert parts[1].data == png() and parts[1].detail == "high"
    assert bridge.render_item(items[0])[1] == parts


def test_scoped_input_canonical_and_expiry():
    store = ArtifactStore()
    try:
        files = store.scope("user", "member")
        file = files.put(png())
        items = [msg({"type": "input_file", "file_id": file.id})]
        req = parse(items, files)
        assert bridge.item_hash(req.items[0]) == bridge.item_hash(msg(picture(detail="auto")))
        assert file.id not in json.dumps(req.items)
        with pytest.raises(ValidationError):
            parse(items, store.scope("user", "other"))
        files.delete(file.id)
        with pytest.raises(ValidationError):
            parse(items, files)
    finally:
        store.close()


@pytest.mark.parametrize(
    "raw",
    [
        {"type": "localImage", "path": "not-readable"},
        {"type": "input_image", "image_url": "file:///x"},
        {"type": "resource", "resource": {"blob": "abc"}},
        {"type": "input_image", "image_url": "data:image/png;base64,bad", "text": "mask"},
        {"type": "unknown", "blob": "secret"},
        {"type": "input_file", "file_id": "unresolved"},
    ],
)
def test_unknown_sources_and_room_never_fall_through_to_json(raw):
    for entry in [raw, msg(raw), result("c", raw)]:
        with pytest.raises(ValidationError):
            parse([entry])
        with pytest.raises(ValidationError):
            Turn.prepare({"input": [entry]}, ResponseHistory(), ("p",), {})


def test_no_room_attachment_leak_and_parallel_hook():
    history = ResponseHistory()
    for entry in (msg(picture()), result("x", picture()), {"type": "image_generation_call", "result": "ABC"}):
        with pytest.raises(ValidationError):
            Turn.prepare({"input": [entry]}, history, ("p",), {})
        with pytest.raises(ValidationError):
            history.save(("p",), "r", [entry])
    body = {"input": "test", "tools": [{"type": "function", "name": "f", "parameters": {"type": "object"}}]}
    turn = Turn.prepare(body, history, ("p",), {})
    assert "reminder" in json.loads(turn.prompt.splitlines()[-1])
    reply = json.dumps({"request": turn.request, "calls": [{"tool": "f", "arguments": {}}] * 2})
    calls = turn.outputs(reply, "m")
    assert len({i["call_id"] for i in calls}) == 2
    with pytest.raises(BridgeError):
        turn.output(reply, "m")
    with pytest.raises(BridgeError):
        Turn.prepare(dict(body, parallel_tool_calls=False), history, ("p",), {}, nonce=turn.request).outputs(reply, "m")
    with pytest.raises(ValidationError):
        Turn.prepare(dict(body, parallel_tool_calls=1), history, ("p",), {})


def test_parallel_truncation_recovery_and_media_roles():
    calls = [{"type": "function_call", "name": "read", "arguments": "{}", "call_id": k} for k in "ab"]
    results = [result("a", "left", picture(), "right"), result("b", "tail", is_error=True)]
    parts = bridge.render_transcript(["obsolete", *calls, *results, "now"], reason="history", max_chars=50)
    text = flat(parts)
    assert "obsolete" not in text and text.count("(call a)") == text.count("(call b)") == 2
    assert "left<image>right" in text and "[tool error (call b)]" in text
    assert [(p.role, p.call_id) for p in parts if p.kind == "image"] == [("tool", "a")]
    recovery = bridge.render_recovery(results, [msg("new", picture())], {"a": calls[0]})
    assert "left<image>right" in flat(recovery) and flat(recovery).endswith("new<image>")
    assert "base64" not in flat(recovery)
    assert len(bridge.render_turn([result("a", "x" * 90000)])) > 90000


def test_pause_keeps_tool_and_added_media_together():
    class Live:
        def submit_tool_output(self, rid, body, *, success):
            received.append((rid, body, success))

    received = []
    binding = bridge.Binding("k", "header", "s", calls={"a": "1", "b": "2"})
    outputs = parse([result("b", "B"), result("a", "x", picture(), "y", is_error=True)]).items
    bridge.WorkerBridge._continue(binding, Live(), [*outputs, msg("more", picture("green"))])
    assert received[0] == ("2", "B", True)
    rid, parts, ok = received[1]
    assert rid == "1" and not ok and not binding.calls
    assert flat(parts).startswith("x<image>y") and flat(parts).endswith("more<image>")
    assert [p.call_id for p in parts if p.kind == "image"] == ["a", None]


def test_note_replaces_only_the_images_that_are_too_large_together():
    """Each image alone is small enough. The other result and what the client added arrive in full."""
    noise = io.BytesIO()
    Image.frombytes("RGB", (500, 500), os.urandom(750_000)).save(noise, "PNG")
    large = picture() | {"image_url": "data:image/png;base64," + base64.b64encode(noise.getvalue()).decode()}
    offered, received = [], []

    def submit(rid, body, *, success):
        offered.append(rid)
        if not isinstance(body, str) and sum(p.size for p in body) > 1_000_000:
            raise AsbRpcError("refused", rpc_code="OUT_OF_RANGE", status_code=400)
        received.append((rid, flat(body), success))

    binding = bridge.Binding("k", "header", "s", calls={"a": "1", "b": "2"})
    delta = parse([result("a", "x", large, large), msg("more", picture("green")), result("b", "y", picture())]).items
    bridge.WorkerBridge._continue(binding, SimpleNamespace(submit_tool_output=submit), delta)
    assert offered == ["1", "1", "2"] and not binding.calls
    (rid, note, ok), other = received
    assert (rid, ok) == ("1", False) and other == ("2", "y<image>", True)
    assert note.startswith("This tool result is too large: 2.0") and note.endswith("more<image>")


def test_restored_responses_prefix_and_media_edit(tmp_path):
    h = Harness(tmp_path)
    h.asb.script = lambda t, u, _: [done(t, u)]
    headers = {"thread-id": "image-test"}

    def post(items):
        r = h.post("/v1/responses", {"model": MODEL, "input": items}, headers)
        assert r.status_code == 200
        return h.asb.added[-1]["text"]

    try:
        original = msg("question", picture())
        assert flat(post([original])) == "question<image>"
        h.restart()
        assert post([original, "more"]) == "more"
        edited = post([msg("question", picture("red")), "more", "latest"])
        assert 'reason="new_generation"' in flat(edited)
        assert [p.data for p in edited if p.kind == "image"] == [png("red")]
        assert len(h.asb.forks) == 2
        records = list((h.home / ".dot_bridge" / "bindings").glob("*.json"))
        assert len(records) == 1
        content = records[0].read_text()
        assert "base64" not in content and json.loads(content)["hash_version"] == 2
    finally:
        h.stop()


def test_conversation_goes_on_past_the_picture_limit(tmp_path, monkeypatch):
    """Each message has one picture, and a message can carry three. Only a new worker gets fewer than all."""
    monkeypatch.setattr(media, "MAX_PARTS", 3)
    h = Harness(tmp_path)
    h.asb.script = lambda t, u, _: [done(t, u)]
    colors, history = ["red", "blue", "green", "white", "black", "gray"], []

    def say(name, **headers):
        history.append(msg(f"look at {name}", picture(name)))
        return h.post("/v1/responses", {"model": MODEL, "input": history}, {"thread-id": "pictures"} | headers)

    try:
        for name in colors[:5]:
            assert say(name).status_code == 200
            assert flat(h.asb.added[-1]["text"]) == f"look at {name}<image>"
        assert len(h.asb.forks) == 1
        history[0] = msg("an edited start", picture("red"))
        assert say(colors[5]).status_code == 200 and len(h.asb.forks) == 2
        parts = h.asb.added[-1]["text"]
        assert [p.data for p in parts if p.kind == "image"] == [png(name) for name in colors[3:]]
        text = flat(parts)
        assert text.count("[An older attachment was here.") == 3 and text.count("<image>") == 3
        assert "an edited start[An older" in text and all(f"look at {name}" in text for name in colors[1:])
    finally:
        h.stop()


def test_a_messages_conversation_goes_on_past_the_picture_limit(tmp_path, monkeypatch):
    """Claude Code repeats its whole history. One counter ran over all of it, and each request decoded all of it twice."""
    from dot_bridge import documents

    monkeypatch.setattr(media, "MAX_PARTS", 3)
    h = Harness(tmp_path)
    h.asb.script = lambda t, u, _: [done(t, u)]
    runs, run, history = [], documents.subprocess.run, []

    def counted(argv, *args, **kwargs):
        if "documents.py" in str(argv):
            runs.append(argv)
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(documents.subprocess, "run", counted)
    monkeypatch.setattr(documents, "_KNOWN_IMAGES", type(documents._KNOWN_IMAGES)())
    headers = {"anthropic-version": "2023-06-01", "X-Claude-Code-Session-Id": "11111111-1111-4111-8111-111111111111"}

    def shot(name):
        data = base64.b64encode(png(name)).decode()
        return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}

    def say(*blocks):
        history.append({"role": "user", "content": list(blocks)})
        reply = h.post("/v1/messages", {"model": MODEL, "max_tokens": 64, "messages": history}, headers)
        assert reply.status_code == 200, reply.text[:300]
        history.append({"role": "assistant", "content": [{"type": "text", "text": "seen"}]})
        return h.asb.added[-1]["text"]

    try:
        colors = ["red", "blue", "green", "white", "black", "gray"]
        for count, name in enumerate(colors, 1):
            say({"type": "text", "text": f"look at {name}"}, shot(name))
            assert len(runs) == count  # Only the new picture, and only once.
        # A tool result with a picture in the middle of the history counts for its own message, too.
        history[1]["content"] = [{"type": "tool_use", "id": "t1", "name": "shot", "input": {}}]
        history[2]["content"] = [{"type": "tool_result", "tool_use_id": "t1", "content": [shot("blue"), shot("red")]}]
        say({"type": "text", "text": "and now"}, shot("violet"))
        assert len(runs) == len(colors) + 1
        too_many = {"role": "user", "content": [shot(name) for name in colors[:4]]}
        body = {"model": MODEL, "max_tokens": 64, "messages": [*history, too_many]}
        refused = h.post("/v1/messages", body, headers)
        assert refused.status_code == 413 and "4 (limit 3)" in refused.text and len(runs) == len(colors) + 1
    finally:
        h.stop()


def test_a_document_in_the_history_is_rendered_once(tmp_path, monkeypatch):
    from dot_bridge import documents

    store = ArtifactStore()
    first, second = store.scope("principal", "one"), store.scope("principal", "two")
    rendered = json.dumps({"rows": [["text/plain", base64.b64encode(b"page").decode(), 0, 0]]}).encode()
    runs = []

    def run(argv, **kwargs):
        runs.append(argv)
        return SimpleNamespace(returncode=0, stdout=rendered)

    monkeypatch.setattr(documents.subprocess, "run", run)
    monkeypatch.setattr(documents, "_KNOWN_PAGES", type(documents._KNOWN_PAGES)())
    try:
        with monkeypatch.context() as patch:
            token = documents.image_cache_scope.set(first._owner)
            for _ in range(2):
                assert documents.inspect_media(b"%PDF-1", "application/pdf", convert=True)["rows"]
            assert len(runs) == 1
            documents.image_cache_scope.set(second._owner)
            documents.inspect_media(b"%PDF-1", "application/pdf", convert=True)
            assert len(runs) == 2 and len(documents._KNOWN_PAGES) == 2
            patch.setattr(documents, "MAX_KNOWN_PAGE_BYTES", len(rendered))
            documents.inspect_media(b"%PDF-2", "application/pdf", convert=True)
            assert len(documents._KNOWN_PAGES) == 1  # The oldest ones go first.
            documents.image_cache_scope.reset(token)
            documents.inspect_media(b"%PDF-2", "application/pdf", convert=True)
            assert len(runs) == 4  # Without a proven owner nothing is remembered.
    finally:
        store.close()


def test_too_many_pictures_in_one_message_take_no_decoder(monkeypatch):
    monkeypatch.setattr(media, "MAX_PARTS", 3)
    monkeypatch.setattr("dot_bridge.documents.inspect_media", lambda *_, **__: pytest.fail("decoded"))
    with pytest.raises(media.MediaError, match="4 .limit 3."):
        parse([msg(*[picture()] * 4)])


def test_restart_and_mixed_tool_reply_over_real_driver(tmp_path):
    h = Harness(tmp_path)
    h.asb.script = lambda t, u, _: [tool_req(t, u, "rid", "picture", {})]
    got = []

    def receive(tid, rid, *, content_items, success):
        got.append((rid, content_items, success))
        h.asb.feed(tid).put(done(tid, h.asb.added[0]["turn"]))
        return {}

    h.asb.respond_server_request = receive
    body = {
        "model": MODEL,
        "input": ["start"],
        "tools": [{"type": "function", "name": "picture", "parameters": {"type": "object"}}],
    }
    headers = {"thread-id": "tooltest", "Idempotency-Key": "initial"}
    try:
        r = h.post("/v1/responses", body, headers)
        call = r.json()["output"][-1]
        h.restart()
        attach = h.asb.attach

        def replay(tid, **kw):
            yield from h.asb.script(tid, h.asb.added[0]["turn"], "")
            yield from attach(tid, **kw)

        h.asb.attach = replay
        body["input"] += [call, result(call["call_id"], "before", picture(), "after", is_error=True)]
        headers["Idempotency-Key"] = "next"
        r = h.post("/v1/responses", body, headers)
        assert r.status_code == 200 and len(h.asb.added) == 1
        assert got == [
            (
                "rid",
                [
                    {"inputText": {"text": "before"}},
                    {"inputImage": {"imageUrl": picture()["image_url"]}},
                    {"inputText": {"text": "after"}},
                ],
                False,
            )
        ]
    finally:
        h.stop()


def test_images_stream_once_and_close_open_text():
    store = ArtifactStore()
    try:
        files = store.scope("p", "a")
        file = files.put(png(), purpose="generated")
        item = {"id": "ig_test", "status": "completed", "artifact": file.metadata()}
        enc = ResponsesEncoder("resp_test", "m", files=files)
        events = enc.text("m", "before") + enc.image_generation(item)
        assert enc.image_generation(item) == []
        events += enc.text("n", "after")
        end, body = enc.completed({})
        events += end
        assert body["output_text"] == "beforeafter"
        assert [payload["item"] for kind, payload in events if kind == "response.output_item.done"] == body["output"]
        assert [payload["output_index"] for kind, payload in events if kind == "response.output_item.done"] == [0, 1, 2]
        image = body["output"][1]
        assert image["type"] == "image_generation_call" and base64.b64decode(image["result"]) == png()
        assert flat(bridge.render_turn(parse([image]).items)) == "[assistant]\n<image>"
        with pytest.raises(BridgeError):
            ChatEncoder("chat", "m").image_generation(item)
        chat = ChatEncoder("chat", "m", artifacts=True)
        chunks = chat.image_generation(item)
        assert chat.image_generation(item) == []
        refs = chat.result({})["choices"][0]["message"]["artifacts"]
        assert refs == chunks[0]["choices"][0]["delta"]["artifacts"] == [{"file_id": file.id}]
        assert "base64" not in json.dumps(chunks)
        with pytest.raises(ValidationError):
            ResponsesEncoder("resp", "m", files=store.scope("p", "b")).image_generation(item)
    finally:
        store.close()


def test_preheader_image_blocks_false_capacity_retry():
    image = TurnEvent(type="image_generation", data={"id": "ig_1"})
    queue = [image, image, TurnEvent(type="failed", code="dot_worker_limit")]

    def events(timeout):
        while queue:
            yield queue.pop(0)

    session = SimpleNamespace()
    handle = SimpleNamespace(session=session, events=events, status="failed", error_code="dot_worker_limit")
    ex = bridge.Exchange(
        None,
        None,
        bridge.Binding("k", "header", "s"),
        parse(["input"]),
        handle,
        mode="new_turn",
        binding_kind="header",
        hashes=[],
        requested_effort=None,
    )
    ex.prime(0)
    assert ex.early_failure() is None
    assert [o.kind for o in ex.stream(1)] == ["image_generation", "end"]


def test_spare_winner_retains_receipt_and_physical_key(tmp_path):
    asb = FakeAsb()
    from test_worker_plane import overloaded

    asb.script = lambda t, u, _: [overloaded(t, u) if len(asb.added) == 1 else done(t, u)]
    pool = make_pool(tmp_path, FakeBackend(), asb, source_originators=("orbit_cca", "orbit_cca_web"))
    owner = bridge.WorkerBridge(lambda *_: pool, janitor=False)
    profile = resolve_profile(codex_home=tmp_path)
    req = parse([msg("inspect", picture())])
    req.receipt = Receipt(tmp_path / "receipt.json")

    def start(req, **kwargs):
        return owner.open(profile, None, req, principal_id="p", plane="worker", **kwargs)

    try:
        with pytest.raises(BridgeError):
            start(req, resume_only=True)
        primary = start(req)
        assert primary.fresh
        pool.spares_target = 1
        pool._refill(req.context_window, req.model)
        pool.spares_target = 0
        key = "gw1:hedge:" + "f" * 32
        spare = primary.open_spare(key, deadline=time.monotonic() + 12, cancel=threading.Event())
        assert spare and spare.session.key == key
        assert asb.added[0]["text"] == asb.added[1]["text"]
        assert req.receipt.data["turn_id"] == primary.handle.turn_id
        primary.adopt_spare(spare)
        assert req.receipt.data["turn_id"] == spare.handle.turn_id
        assert list(spare.stream(1))[-1].status == "completed"
        spare.close()
        assert not primary.binding.lock.locked()
        pool.release(primary.session.key, binding=primary.session.binding())
        restored = bridge.BindingStore(tmp_path / ".dot_bridge" / "bindings").get(primary.binding.key)
        assert restored.worker_key == key
        following = start(parse([*req.items, "more"]))
        try:
            assert following.session.key == key and asb.added[-1]["text"] == "more"
            list(following.stream(1))
        finally:
            following.close()
    finally:
        pool.close()
        owner.close()


def test_tool_and_user_images_interleaved():
    seen = []
    live = SimpleNamespace(submit_tool_output=lambda rid, data, success: seen.append((rid, flat(data))))
    binding = bridge.Binding("k", "header", "scope", calls={"a": "1", "b": "2"})
    delta = parse(
        [msg("one", picture()), result("a", "two", picture()), msg("three", picture()), result("b", "four", picture())]
    ).items
    bridge.WorkerBridge._continue(binding, live, delta)
    assert [rid for rid, _ in seen] == ["1", "2"]
    for text in ["".join(s for _, s in seen), flat(bridge.render_recovery(delta, [], {}))]:
        ordered = [text.index(n + "<image>") for n in ("one", "two", "three", "four")]
        assert ordered == sorted(ordered)


def test_mixed_instructions_and_assistant_are_not_lost():
    req = parse([msg("first", picture(), "last", role="developer"), msg("reply", picture(), role="assistant"), "new"])
    assert req.instructions == "first\nlast"
    assert "base64" not in bridge.developer_instructions(req)
    text = flat(bridge.render_transcript(req.items, reason="history"))
    assert "[developer]\nfirst<image>last" in text
    assert "[assistant]\nreply<image>" in text


def test_hash_migration_requires_complete_replay(tmp_path):
    h = Harness(tmp_path)
    headers = {"thread-id": "legacy"}
    path = "/v1/responses"
    body = {"input": ["original"], "model": MODEL}
    try:
        first = h.post(path, body, headers).json()["id"]
        h.stop()
        record = next((h.home / ".dot_bridge" / "bindings").glob("*.json"))
        stored = json.loads(record.read_text())
        stored.pop("hash_version")
        record.write_text(json.dumps(stored))
        h.start()
        assert h.post(path, dict(body, input=["new"], previous_response_id=first), headers).status_code == 400
        assert h.post(path, dict(body, input=["original", "new"]), headers).status_code == 200
        assert "new_generation" in h.asb.added[-1]["text"]
        assert json.loads(record.read_text())["hash_version"] == 2
    finally:
        h.stop()


@pytest.mark.parametrize("status,proven", [(429, True), (None, False), (503, False)])
def test_pool_only_rotates_on_proven_rejection(tmp_path, status, proven):
    from dot_bridge.errors import UsageLimitExceededError
    from dot_bridge.pool import AdmissionError
    from dot_bridge.worker_plane import DotWorkerLimitError

    asb = FakeAsb()
    asb.add_error = UsageLimitExceededError("quota", status_code=status, retry_after=4)
    pool = make_pool(tmp_path, FakeBackend(), asb, source_originators=("orbit_cca", "orbit_cca_web"))
    owner = bridge.WorkerBridge(lambda *_: pool, janitor=False)
    req = parse(["one"])
    req.receipt = Receipt(tmp_path / "receipt.json")
    try:
        with pytest.raises(AdmissionError if proven else DotWorkerLimitError) as caught:
            owner.open(
                resolve_profile(codex_home=tmp_path), None, req, principal_id="p", plane="worker", pool_admission=True
            )
        assert caught.value.retry_after == 4
        if proven:
            assert caught.value.submission == "rejected" and not caught.value.output_seen and not req.receipt.data
        else:
            assert req.receipt.data["state"] == "submitting"
    finally:
        pool.close()
        owner.close()


def test_generation_through_exchange_and_chat_replay(tmp_path):
    from test_worker_plane import notif

    asb = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), asb, source_originators=("orbit_cca", "orbit_cca_web"))
    owner = bridge.WorkerBridge(lambda *_: pool, janitor=False)
    store = ArtifactStore()
    files = store.scope("p", "account")
    profile = resolve_profile(codex_home=tmp_path)

    def script(t, u, text):
        image = {"id": "ig_1", "status": "completed", "result": base64.b64encode(png()).decode()}
        ev = notif("itemCompleted", threadId=t, turnId=u, item={"imageGeneration": image})
        return [ev, ev, done(t, u)]

    asb.script = script
    try:
        req = parse(["start"], files)
        ex = owner.open(profile, None, req, principal_id="p", plane="worker")
        try:
            ex.prime(1)
            outs = [o for o in ex.stream(2) if o.kind != "keepalive"]
            assert [o.kind for o in outs] == ["image_generation", "end"]
            assert "result" not in outs[0].item
            wire = ResponsesEncoder(ex.response_id, MODEL, files=files)
            wire.image_generation(outs[0].item)
            image = wire.completed({})[1]["output"][0]
            chat = ChatEncoder("chat", MODEL, artifacts=True)
            chat.image_generation(outs[0].item)
            assistant = chat.result({})["choices"][0]["message"]
        finally:
            ex.close()
        assert bridge.WorkerBridge._is_echo(ex.binding, parse([image]).items[0])
        body = bridge.chat_to_responses({"model": MODEL, "messages": [msg("start"), assistant, msg("now")]})
        follow = bridge.parse_request(
            body,
            {"thread-id": "thread", "x-dot-bridge-artifacts": "references"},
            wire="chat",
            defaults=bridge.RequestDefaults(),
            files=files,
        )
        assert follow.artifacts and follow.has_media
        asb.script = lambda t, u, _: [done(t, u)]
        second = owner.open(profile, None, follow, principal_id="p", plane="worker")
        try:
            assert asb.added[-1]["text"] == "now"
            list(second.stream(1))
        finally:
            second.close()
    finally:
        pool.close()
        owner.close()
        store.close()


@pytest.mark.parametrize("wire", ["chat", "responses"])
def test_image_edit_and_previous_response_delta(tmp_path, wire):
    h = Harness(tmp_path)
    h.asb.script = lambda t, u, _: [done(t, u)]
    try:
        headers = {"thread-id": "edit"}

        def post(color, detail):
            image = picture(color, detail)
            if wire == "chat":
                path = "/v1/chat/completions"
                body = {
                    "messages": [
                        msg(
                            "inspect", {"type": "image_url", "image_url": {"url": image["image_url"], "detail": detail}}
                        )
                    ]
                }
            else:
                path = "/v1/responses"
                body = {"input": [msg("inspect", image)]}
            r = h.post(path, dict(body, model=MODEL), headers)
            assert r.status_code == 200
            return r.json()["id"]

        post("blue", "low")
        post("blue", "high")
        latest = post("green", "high")
        assert len(h.asb.forks) == 3
        assert "new_generation" in flat(h.asb.added[-1]["text"])
        if wire == "responses":
            r = h.post(
                "/v1/responses",
                dict(model=MODEL, previous_response_id=latest, input=[msg("next", picture("red"))]),
                headers,
            )
            assert r.status_code == 200
            assert len(h.asb.forks) == 3 and flat(h.asb.added[-1]["text"]) == "next<image>"
    finally:
        h.stop()


def test_chat_media_across_roles_and_negotiation():
    source = {"type": "image_url", "image_url": {"url": picture()["image_url"], "detail": "high"}}
    body = bridge.chat_to_responses(
        {
            "model": MODEL,
            "messages": [
                msg("first", source, role="assistant"),
                dict(msg("output", source, role="tool"), tool_call_id="call", is_error=True),
            ],
            "room_attachments": {"file_ids": ["test"]},
            "project_id": "p",
        }
    )
    assert body["project_id"] == "p" and body["room_attachments"]["file_ids"] == ["test"]
    req = parse(body["input"], wire="chat")
    assert not req.artifacts
    text = flat(bridge.render_turn(req.items))
    assert text == "[assistant]\nfirst<image>\n\n[tool error (call call)]\noutput<image>"
    with pytest.raises(ValidationError):
        bridge.parse_request(body, {"x-dot-bridge-artifacts": "inline"}, wire="chat", defaults=bridge.RequestDefaults())


def test_budget_of_each_message_and_of_what_goes_out_together(monkeypatch):
    monkeypatch.setattr(media, "MAX_PARTS", 1)
    with pytest.raises(media.MediaError) as error:
        parse([msg("one"), result("x", picture(), picture())])
    assert error.value.status_code == 413
    parts = bridge.render_turn(parse([msg(picture("red")), result("x", picture("blue"))]).items, prune_history=True)
    assert [p.data for p in parts if p.kind == "image"] == [png("blue")] and "[An older attachment" in flat(parts)


def test_no_implicit_generation_or_raw_room_blobs():
    with pytest.raises(ValidationError):
        parse(["draw"], tools=[{"type": "image_generation"}])
    for block in [{"type": "opaque", "data": "unsafe"}, {"type": "unknown", "payload": [picture()["image_url"]]}]:
        with pytest.raises(ValidationError):
            bridge.render_turn([block])
        with pytest.raises(ValidationError):
            Turn.prepare({"input": [block]}, ResponseHistory(), ("room",), {})


def test_recovered_receipt_rejects_changed_media(tmp_path):
    asb = FakeAsb()
    asb.script = lambda t, u, _: [done(t, u)]
    pool = make_pool(tmp_path, FakeBackend(), asb, source_originators=("orbit_cca", "orbit_cca_web"))
    owner = bridge.WorkerBridge(lambda *_: pool, janitor=False)
    profile = resolve_profile(codex_home=tmp_path)
    req = parse([msg(picture())])
    req.receipt = Receipt(tmp_path / "receipt.json")
    try:
        ex = owner.open(profile, None, req, principal_id="p", plane="worker")
        try:
            list(ex.stream(2))
        finally:
            ex.close()
        changed = parse([msg(picture("red"))])
        changed.receipt = req.receipt
        with pytest.raises(BridgeError) as caught:
            owner.open(profile, None, changed, principal_id="p", plane="worker", resume_only=True)
        assert caught.value.code == "conversation_conflict"
        assert len(asb.added) == 1
    finally:
        pool.close()
        owner.close()


def test_first_output_race_uses_real_handoff_and_isolated_fork(tmp_path, monkeypatch):
    from test_worker_plane import notif, overloaded

    from dot_bridge import hedge
    from dot_bridge.analytics import AnalyticsLedger

    ledger = AnalyticsLedger(tmp_path)
    ledger.record_turn(profile="local", account="member", plane="worker", status="completed", first_output_ms=3000)
    asb = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), asb, source_originators=("orbit_cca", "orbit_cca_web"))
    owner = bridge.WorkerBridge(lambda *_: pool, janitor=False)
    profile = resolve_profile(codex_home=tmp_path)
    req = parse([msg("inspect", picture())])
    req.receipt = Receipt(tmp_path / "receipt.json")

    def script(t, u, _):
        if len(asb.added) == 1:
            return []
        return [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="ok", itemId="m"), done(t, u)]

    asb.script = script
    try:
        primary = owner.open(profile, None, req, principal_id="p", plane="worker")
        pool.spares_target = 1
        pool._refill(req.context_window, req.model)
        pool.spares_target = 0
        acquire = pool.acquire_spare

        def reserve(*args, **kwargs):
            spare = acquire(*args, **kwargs)
            first = asb.added[0]
            asb.feed(first["thread"]).put(overloaded(first["thread"], first["turn"]))
            return spare

        monkeypatch.setattr(pool, "acquire_spare", reserve)
        started = time.monotonic()
        race = hedge.prepare(
            primary,
            ledger=ledger,
            profile=profile.name,
            account="member",
            seconds=0.05,
            started=started,
            deadline=started + 10,
        )
        try:
            race.prime(0)
            assert race.early_failure() is None
            assert hedge.race_headers(race)
            assert [e.kind for e in race.stream(1) if e.kind != "keepalive"] == ["text", "end"]
        finally:
            race.close()
        assert len(asb.added) == 2
        assert asb.added[0]["text"] == asb.added[1]["text"]
        assert not primary.binding.lock.locked()
        assert primary.session.thread_id in asb.archived
        assert race.session.key == primary.binding.worker_key
        assert req.receipt.data["turn_id"] == asb.added[1]["turn"]
        pool.release(race.session.key, binding=race.session.binding())
    finally:
        pool.close()
        owner.close()


def test_validate_joined_tool_batch_before_first_submission(monkeypatch):
    monkeypatch.setattr(media, "MAX_PARTS", 1)
    binding = bridge.Binding("k", "header", "scope", calls={"a": "1", "b": "2"})
    sent = []
    live = SimpleNamespace(submit_tool_output=lambda *args, **kw: sent.append(args))
    delta = parse([result("a", "ok"), result("b", picture()), msg(picture())]).items
    with pytest.raises(media.MediaError) as error:
        bridge.WorkerBridge._continue(binding, live, delta)
    assert error.value.status_code == 413 and sent == []


def test_live_delta_keeps_all_new_images_or_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "MAX_PARTS", 1)
    h = Harness(tmp_path)
    h.asb.script = lambda t, u, _: [done(t, u)]
    try:
        items = ["first"]

        def post():
            return h.post("/v1/responses", {"model": MODEL, "input": items}, {"thread-id": "delta"})

        assert post().status_code == 200
        items.extend([msg(picture()), msg(picture("red"))])
        assert post().status_code == 413
        assert len(h.asb.added) == 1
    finally:
        h.stop()


def test_verified_image_cache_is_scoped(tmp_path, monkeypatch):
    from dot_bridge import documents

    store = ArtifactStore()
    first = store.scope("principal", "one")
    second = store.scope("principal", "two")
    image = msg(picture("violet"))
    try:
        parse([image], files=first)
        monkeypatch.setattr(documents, "_TIMEOUT", 0.01)
        monkeypatch.setattr(documents, "_SLOTS", threading.BoundedSemaphore(2))
        with documents._SLOTS, documents._SLOTS:
            parse([image], files=first)
            with pytest.raises(media.MediaError) as error:
                parse([image], files=second)
            assert error.value.code == "media_busy"
    finally:
        store.close()


def test_small_decoder_results_have_an_entry_limit(monkeypatch):
    from dot_bridge import documents

    monkeypatch.setattr(documents, "_KNOWN_PAGES", type(documents._KNOWN_PAGES)())
    monkeypatch.setattr(documents, "MAX_KNOWN_PAGES", 2, raising=False)
    monkeypatch.setattr(
        documents.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=b'{"seconds":1}')
    )
    for data in (b"first", b"second", b"third"):
        documents.inspect_media(data, "audio/wav", convert=True, cache_scope="scope")
    assert len(documents._KNOWN_PAGES) == 2


def test_simultaneous_replays_decode_a_shared_picture_once(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from dot_bridge import documents

    calls = []
    start = threading.Barrier(2)

    def decode(*args, **kwargs):
        calls.append(1)
        time.sleep(0.1)
        return SimpleNamespace(returncode=0, stdout=b'{"pixels": 9}')

    def inspect(_):
        start.wait(timeout=5)
        return documents.inspect_media(b"picture", "image/png", convert=True, cache_scope="scope")

    monkeypatch.setattr(documents, "_KNOWN_IMAGES", type(documents._KNOWN_IMAGES)())
    monkeypatch.setattr(documents.subprocess, "run", decode)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(inspect, range(2))) == [{"pixels": 9}] * 2
    assert len(calls) == 1


def test_cold_picture_batches_preserve_order_and_cache_good_siblings(monkeypatch):
    from dot_bridge import documents

    calls = []
    run = documents.subprocess.run

    def counted(argv, **kwargs):
        calls.append(argv[-2])
        return run(argv, **kwargs)

    monkeypatch.setattr(documents.subprocess, "run", counted)
    files = ArtifactStore().scope("user", "member")
    pictures = [picture((n, 90, 80)) for n in range(40)]
    bad = {**pictures[0], "image_url": "data:image/png;base64," + base64.b64encode(png()[:24]).decode()}
    items = [msg(p) for p in pictures]
    with pytest.raises(media.MediaError, match=r"Picture 3\b"):
        parse([*items[:2], result("t", bad), *items[2:]], files)
    assert len(calls) == 1
    req = parse(items, files)
    assert [item.parts[0].data_url() for item in req.items] == [p["image_url"] for p in pictures]
    assert all(item.parts[0].pixels == 72 for item in req.items)
    assert len(calls) == 1
    parse(items)
    assert len(calls) == 2


@pytest.mark.parametrize("limit,expected", [("BATCH_IMAGES", 3), ("BATCH_BYTES", 2)])
def test_picture_batch_bounds(monkeypatch, limit, expected):
    from dot_bridge import documents

    calls = []
    run = documents.subprocess.run

    def counted(argv, **kwargs):
        calls.append(argv[-2])
        assert "-I" in argv and kwargs["timeout"] == documents._TIMEOUT
        return run(argv, **kwargs)

    monkeypatch.setattr(documents, limit, 2 if limit == "BATCH_IMAGES" else 3 * len(png()))
    monkeypatch.setattr(documents.subprocess, "run", counted)
    parse([msg(picture((n, 10, 20))) for n in range(5)])
    assert len(calls) == expected


def test_large_picture_gets_own_decoder(monkeypatch):
    from dot_bridge import documents

    calls = []
    run = documents.subprocess.run

    def counted(argv, **kwargs):
        calls.append(argv[-2])
        return run(argv, **kwargs)

    buf = io.BytesIO()
    Image.new("L", (1001, 1000)).save(buf, "PNG")
    raster = {"type": "image", "data": base64.b64encode(buf.getvalue()).decode()}
    large = {"type": "image", "data": base64.b64encode(png() + bytes(documents.SMALL_IMAGE_BYTES)).decode()}
    monkeypatch.setattr(documents.subprocess, "run", counted)
    req = parse([msg(picture(), raster, large)])
    assert [p.pixels for p in req.items[0].parts] == [72, 1001000, 72]
    assert calls == ["image/png", "batch", "image/png"]


@pytest.mark.parametrize("crash", [False, True])
def test_interrupted_batch_keeps_completed_and_unstarted_pictures(monkeypatch, crash):
    from dot_bridge import documents

    calls = []
    run = documents.subprocess.run

    def interrupted(argv, **kwargs):
        calls.append(argv[-2])
        if argv[-2] != "batch":
            return run(argv, **kwargs)
        prefix = b'start\n[0, {"pixels": 72}]\nstart\n'
        if crash:
            return SimpleNamespace(returncode=-9, stdout=prefix)
        raise documents.subprocess.TimeoutExpired(argv, kwargs["timeout"], output=prefix)

    monkeypatch.setattr(documents, "_KNOWN_IMAGES", type(documents._KNOWN_IMAGES)())
    monkeypatch.setattr(documents.subprocess, "run", interrupted)
    files = ArtifactStore().scope("user", "member")
    inputs = [msg(picture(color)) for color in ("red", "blue", "green")]
    with pytest.raises(media.MediaError, match="Picture 2") as caught:
        parse(inputs, files)
    assert caught.value.code == ("media_unavailable" if crash else "media_timeout")
    assert calls == ["batch", "image/png"]
    parse(inputs, files)
    assert calls == ["batch", "image/png", "image/png"]
    assert not documents._PENDING and documents.decoder_status()["active"] == 0


def test_repeated_batched_pictures_charge_original_message(monkeypatch):
    monkeypatch.setattr(media, "MAX_TOTAL_PIXELS", 100)
    with pytest.raises(media.MediaError, match="Source total pixels: 144"):
        parse([msg(picture(), picture())])
    assert len(parse([msg(picture()), msg(picture())]).items) == 2


def test_simultaneous_cold_histories_share_inflight_batch(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from dot_bridge import documents

    entered = threading.Event()
    waiting = threading.Barrier(8)
    claim = documents._claim

    def observe_claim(key):
        future, owner = claim(key)
        if not owner and not future.done() and key[-1] == blue_digest:
            waiting.wait(timeout=10)
        return future, owner

    import hashlib

    blue_digest = hashlib.sha256(png("blue")).digest()
    monkeypatch.setattr(documents, "_claim", observe_claim)
    release = threading.Event()
    run = documents.subprocess.run
    calls = []

    def held(argv, **kwargs):
        calls.append(argv[-2])
        entered.set()
        assert release.wait(15)
        return run(argv, **kwargs)

    monkeypatch.setattr(documents, "_KNOWN_IMAGES", type(documents._KNOWN_IMAGES)())
    monkeypatch.setattr(documents.subprocess, "run", held)
    files = ArtifactStore().scope("user", "member")
    items = [msg(picture("red")), msg(picture("blue"))]
    with ThreadPoolExecutor(8) as pool:
        first = pool.submit(parse, items, files)
        assert entered.wait(5)
        others = [pool.submit(parse, items[::-1], files) for _ in range(7)]
        try:
            waiting.wait(timeout=10)
        finally:
            release.set()
        for job in [first, *others]:
            assert [i.parts[0].data for i in job.result().items] == (
                [png("red"), png("blue")] if job is first else [png("blue"), png("red")]
            )
    assert calls == ["batch"]


def test_picture_source_error_names_message_and_attachment():
    with pytest.raises(media.MediaError, match=r"Message 2, attachment 2: Expected canonical base64"):
        parse([msg("look"), msg(picture(), {"type": "image", "data": "!"})])
