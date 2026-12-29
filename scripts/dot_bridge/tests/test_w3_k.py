# SPDX-License-Identifier: 0BSD
"""Exercise production dispatch over loopback with scripted workers."""

import base64
import json
from dataclasses import replace
from unittest.mock import MagicMock

import httpx
import pytest
from provider_harness import TOKEN, Harness, sse_events
from test_w3_d import MODEL, png
from test_worker_plane import done, notif

from dot_bridge import cli, http_server
from dot_bridge.errors import UsageLimitExceededError
from dot_bridge.profiles import Member, PoolConfig

KEY = {"x-api-key": TOKEN, "anthropic-version": "2023-06-01"}


@pytest.fixture
def server(tmp_path):
    h = Harness(tmp_path)
    h.bundle.backend.auth.read.return_value.account_id = "one"

    def script(t, u, _):
        return [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="Hello world"), done(t, u)]

    h.asb.script = script
    try:
        yield h
    finally:
        h.stop()


def test_image_input_and_auth(server):
    h = server
    data = png()
    with httpx.Client(base_url=h.base, trust_env=False, timeout=20) as client:
        upload = client.post(
            "/v1/files", files={"file": ("x.png", data, "image/png")}, data={"purpose": "vision"}, headers=KEY
        )
        assert upload.status_code == 200
        fid = upload.json()["id"]
        path = "/v1/files/" + fid
        assert client.get(path).status_code == 401
        assert h.get(path).json()["bytes"] == len(data)
        response = client.get(path + "/content", headers=KEY)
        assert response.content == data and response.headers["content-disposition"] == "attachment"
        h.bundle.backend.auth.read.return_value.account_id = "other"
        assert h.get(path).status_code == 404
        h.bundle.backend.auth.read.return_value.account_id = "one"
        source = dict(type="file", file_id=fid)
        body = dict(
            model=MODEL, max_tokens=128, messages=[dict(role="user", content=[dict(type="image", source=source)])]
        )
        route = "/v1/messages"
        for headers in [{}, dict(KEY, Authorization="Bearer different"), dict(KEY, Origin="https://example.org")]:
            error = client.post(route, headers=headers, json=body)
            assert error.status_code in (401, 403) and error.json()["type"] == "error"
        # Claude Code supplies the same helper value in both headers.
        count = client.post(route + "/count_tokens", headers=dict(KEY, Authorization="Bearer " + TOKEN), json=body)
        assert count.json()["estimated"] and not h.asb.added
        r = client.post(route + "?beta=true", headers=KEY, json=body)
        assert r.status_code == 200 and r.json()["content"][0]["text"] == "Hello world"
        result = h.post(route, dict(body, stream=True, max_tokens=4), {"anthropic-version": "2023-06-01"})
        events = sse_events(result.text)
        assert events[0]["type"] == "message_start" and events[-1]["type"] == "message_stop"
        assert events[-2]["delta"]["stop_reason"] == "max_tokens"
        assert client.delete(path, headers=KEY).json()["deleted"]
        assert h.get(path).status_code == 404
        assert client.post(route, headers=KEY, json=body).status_code == 404


@pytest.mark.parametrize("stream", [False, True])
def test_generated_images_not_in_receipts(server, stream):
    h = server
    encoded = base64.b64encode(png()).decode()

    def image(t, u, _):
        item = dict(imageGeneration=dict(id="ig_k", status="completed", result=encoded))
        return [notif("itemCompleted", threadId=t, turnId=u, item=item), done(t, u)]

    h.asb.script = image
    r = h.post("/v1/responses", dict(model=MODEL, input="picture", stream=stream), {"Idempotency-Key": "picture"})
    assert r.status_code == 200 and encoded in r.text
    for p in (h.home / ".dot_bridge").rglob("*.json"):
        assert encoded not in p.read_text()
    body = dict(model=MODEL, messages=[dict(role="user", content="draw")], stream=stream)
    r = h.post("/v1/chat/completions", body, {"x-dot-bridge-artifacts": "references"})
    assert encoded not in r.text
    if stream:
        ref = next(
            e["choices"][0]["delta"]["artifacts"][0]
            for e in sse_events(r.text)
            if e.get("choices") and "artifacts" in e["choices"][0]["delta"]
        )
    else:
        ref = r.json()["choices"][0]["message"]["artifacts"][0]
    assert h.get("/v1/files/" + ref["file_id"] + "/content").content == png()


def test_pool_rotation_and_member_receipt(server, monkeypatch, tmp_path):
    h = server
    h.stop()
    base = h.dispatcher.profile_ctx
    members = []
    bundles = {}
    for name in ["one", "two"]:
        home = tmp_path / name
        home.mkdir()
        member = Member(replace(base, name=name, codex_home=home), http_server.hash_token(name))
        members.append(member)
        bundle = MagicMock()
        bundle.backend.get_wham_models = h.bundle.backend.get_wham_models
        bundle.backend.auth.read.return_value.account_id = name
        bundles[name] = bundle
    h.dispatcher._get_clients.side_effect = lambda ctx: bundles[ctx.name]
    principal = h.config["principals"][0]
    cfg = PoolConfig("demo", "r1", tuple(members), frozenset([principal.principal_id]), False, tmp_path / "pool")
    monkeypatch.setattr(http_server, "load_dot_pool", lambda *_: cfg)
    # A rotated token can authenticate at the listener before the owner updates the pool grant.
    h.config["principals"] += http_server.parse_token_specs(["replacement"])
    h.config["dot_pool"] = "demo"
    h.config["sse_keepalive_seconds"] = 10  # On a busy PC the 0.2 s of the harness put a line into one stream only.
    h.start()
    body = dict(model=MODEL, input="hello")
    path = "/v1/responses"
    assert h.post(path, dict(body, profile="one")).status_code == 403
    assert not h.asb.added
    missing_grant = h.post(path, body, {"Authorization": "Bearer replacement"})
    assert missing_grant.status_code == 403
    assert "ask the gateway operator" in missing_grant.json()["error"]["message"].lower()
    assert not h.asb.added
    first = h.asb.add_user_message
    calls = []

    def admit(*a, **kw):
        calls.append(True)
        if len(calls) == 1:
            raise UsageLimitExceededError("refused", status_code=429, retry_after=3)
        return first(*a, **kw)

    monkeypatch.setattr(h.asb, "add_user_message", admit)
    headers = {"thread-id": "thread", "Idempotency-Key": "request"}
    reply = h.post(path, body, headers)
    assert reply.status_code == 200, reply.text
    assert reply.headers["x-dot-bridge-profile-failover"] == "1"
    assert h.post(path, body, headers).json() == reply.json()
    assert len(calls) == 2
    assert (
        h.post(
            path, dict(model=MODEL, input="again", previous_response_id=reply.json()["id"]), {"thread-id": "thread"}
        ).status_code
        == 200
    )
    assert len(calls) == 3
    for wire in ("/v1/messages", "/v1/chat/completions"):
        for stream in (False, True):
            count = len(calls)
            prompt = f"repeat {count}"
            args = dict(model=MODEL, messages=[{"role": "user", "content": prompt}], max_tokens=64, stream=stream)
            headers = {
                "thread-id": prompt.replace(" ", "-"),
                "Idempotency-Key": str(count),
                "anthropic-version": "2023-06-01",
            }
            r = h.post(wire, args, headers)
            assert r.status_code == 200, r.text
            retry = h.post(wire, args, headers)
            assert retry.headers["x-dot-bridge-replayed"] == "true" and retry.text == r.text
            assert len(calls) == count + 1


def test_room_batch(server):
    def delegate(*args, protocol, room_uploads, **kwargs):
        assert room_uploads is None
        calls = [dict(tool="lookup", arguments=dict(n=n)) for n in [1, 2]]
        return dict(status="completed", dot="Dot", text=json.dumps(dict(request=protocol.request, calls=calls)))

    server.bundle.delegates.delegate.side_effect = delegate
    from test_w3_h import TOOLS

    reply = server.post(
        "/v1/responses", dict(model="dot:test", input="go", tools=TOOLS[:1]), {"x-dot-bridge-plane": "room"}
    )
    assert len(reply.json()["output"]) == 2


def test_early_modes(monkeypatch):
    from dot_bridge import acceptance, echo

    monkeypatch.setattr(cli, "resolve_profile", lambda **kw: pytest.fail("profile access"))
    monkeypatch.setattr(acceptance, "run_wire_test", lambda: {"ok": True})
    monkeypatch.setattr(echo, "serve_echo", lambda args: 0)
    assert cli.main(["doctor", "--wire-test"]) == 0
    assert cli.main(["serve", "--force-plane", "echo"]) == 0
    assert cli.main(["serve", "--echo-fixture", "text"]) != 0
    assert cli.main(["doctor", "--wire-test", "--live"]) != 0


def test_hedge_missing_handoff_and_bad_delay_fail_closed(server, monkeypatch):
    from dot_bridge.errors import ValidationError
    from dot_bridge.provider_bridge import Exchange

    monkeypatch.setattr(Exchange, "adopt_spare", None)
    with pytest.raises(ValidationError, match="handoff"):
        http_server.create_http_server(
            server.dispatcher, http_server.HttpGatewayConfig(**server.config, hedge_first_output=1)
        )
    for delay in ("0", "nan", "inf", "-1"):
        assert cli.main(["serve", "--hedge-first-output", delay]) != 0


def test_startup_retries_only_local_hedge_cleanup(server, monkeypatch):
    h = server
    h.stop()
    (h.home / ".dot_bridge" / "hedge-cleanup").mkdir(parents=True)
    calls = []
    monkeypatch.setattr(
        http_server.hedge, "retry_cleanup", lambda ledger, worker_pool, account: calls.append((worker_pool, account))
    )
    h.start()
    assert calls == [(h.pools[-1], http_server.hash_token("one"))]
    h.stop()


def test_token_count_shares_verified_picture_across_credential_headers(server, monkeypatch):
    from dot_bridge import documents
    from test_w3_e import image

    monkeypatch.setattr(documents, "_KNOWN_IMAGES", type(documents._KNOWN_IMAGES)())
    body = {"model": MODEL, "messages": [{"role": "user", "content": [image()]}]}
    with httpx.Client(base_url=server.base, trust_env=False) as client:
        for auth in (KEY, {"anthropic-version": KEY["anthropic-version"], "Authorization": "Bearer " + TOKEN}):
            reply = client.post("/v1/messages/count_tokens", json=body, headers=auth)
            assert reply.status_code == 200 and reply.json()["input_tokens"] >= 1600
    assert len(documents._KNOWN_IMAGES) == 1
    assert not server.asb.forks and not server.asb.added


@pytest.mark.parametrize("route", ["/v1/messages", "/v1/messages/count_tokens"])
def test_oversize_late_tool_result_is_refused_before_media_work(server, monkeypatch, route):
    from dot_bridge import media
    from test_w3_e import image

    monkeypatch.setattr(media, "MAX_PARTS", 2)
    calls = []
    monkeypatch.setattr("dot_bridge.documents.inspect_media", lambda *a, **kw: calls.append(1) or {"pixels": 9})
    doc = {"type": "document", "source": {"type": "content", "content": [image(), image()]}}
    messages = [
        {"role": "user", "content": [image()]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "read", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": [doc]}, image()]},
    ]
    r = server.post(route, {"model": MODEL, "messages": messages, "max_tokens": 1}, KEY)
    assert r.status_code == 413
    assert not calls and not server.asb.forks and not server.asb.added


def test_rendered_pdf_pages_keep_the_converted_limit(server, monkeypatch):
    import io
    from PIL import Image
    from dot_bridge import media

    monkeypatch.setattr(media, "MAX_PARTS", 1)
    page = Image.new("RGB", (8, 8), "white")
    buf = io.BytesIO()
    page.save(buf, "PDF", save_all=True, append_images=[page])
    doc = {
        "type": "document",
        "source": {
            "type": "base64",
            "media_type": "application/pdf",
            "data": base64.b64encode(buf.getvalue()).decode(),
        },
    }
    body = {"model": MODEL, "messages": [{"role": "user", "content": [doc]}], "max_tokens": 64}
    for route in ("/v1/messages/count_tokens", "/v1/messages"):
        r = server.post(route, body, KEY)
        assert r.status_code == 200, r.text
    assert sum(p.rendered_page for p in server.asb.added[-1]["text"]) == 2


@pytest.mark.parametrize("route", ["/v1/messages", "/v1/messages/count_tokens", "/v1/responses"])
def test_expanded_attachment_history_respects_body_budget(tmp_path, route):
    h = Harness(tmp_path, max_body_bytes=1024)
    try:
        with httpx.Client(base_url=h.base, trust_env=False) as client:
            upload = client.post(
                "/v1/files",
                files={"file": ("note.txt", b"x" * 600, "text/plain")},
                data={"purpose": "user_data"},
                headers=KEY,
            )
            assert upload.status_code == 200, upload.text
            fid = upload.json()["id"]
            if route == "/v1/responses":
                msg = {"role": "user", "content": [{"type": "input_file", "file_id": fid}]}
                body = {"model": MODEL, "input": [msg, msg]}
            else:
                msg = {"role": "user", "content": [{"type": "document", "source": {"type": "file", "file_id": fid}}]}
                body = {"model": MODEL, "max_tokens": 8, "messages": [msg, msg]}
            r = client.post(
                route,
                json=body,
                headers={"anthropic-version": KEY["anthropic-version"], "Authorization": "Bearer " + TOKEN},
            )
            assert r.status_code == 413 and "Expanded history bytes" in r.text
            assert not h.asb.added and not h.asb.forks
    finally:
        h.stop()


def test_bad_batched_tool_picture_never_starts_a_turn(server, monkeypatch):
    from dot_bridge import documents

    launches = []
    run = documents.subprocess.run

    def counted(argv, **kwargs):
        if "documents.py" in str(argv):
            launches.append(argv[-2])
        return run(argv, **kwargs)

    def image(data):
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(data).decode()},
        }

    monkeypatch.setattr(documents, "_KNOWN_IMAGES", type(documents._KNOWN_IMAGES)())
    monkeypatch.setattr(documents.subprocess, "run", counted)
    content = [image(b"broken"), image(png("green"))]
    messages = [
        {"role": "user", "content": [image(png("red"))]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "read", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": content}]},
    ]
    body = {"model": MODEL, "max_tokens": 10, "messages": messages}
    result = server.post("/v1/messages", body, KEY)
    assert result.status_code == 400 and "Picture 2" in result.json()["error"]["message"]
    assert launches == ["batch"] and not server.asb.forks and not server.asb.added
    content.pop(0)
    assert server.post("/v1/messages/count_tokens", body, KEY).json()["input_tokens"] >= 3200
    assert launches == ["batch"] and not server.asb.forks and not server.asb.added
    assert server.post("/v1/messages", body, KEY).status_code == 200
    assert launches == ["batch"] and len(server.asb.added) == 1
