# SPDX-License-Identifier: 0BSD
"""R17 gateway regressions. All admissions use a scripted local transport."""

import json
from contextlib import closing
from http.client import HTTPConnection

import httpx
import pytest
from provider_harness import TOKEN, Harness, sse_events
from test_worker_plane import done, notif

MODEL = "gpt-6.3-astra"
VERSION = {"anthropic-version": "2023-06-01"}
COUNT = "/v1/messages/count_tokens"


@pytest.fixture
def gateway(tmp_path):
    h = Harness(tmp_path)
    h.bundle.backend.auth.read.return_value.account_id = "one"
    h.asb.script = lambda t, u, _: [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="reply"), done(t, u)]
    try:
        yield h
    finally:
        h.stop()


def messages():
    return dict(model=MODEL, max_tokens=64, messages=[dict(role="user", content="hello")])


def test_g1_count_never_admits(gateway):
    h = gateway
    statuses = []
    for target in [COUNT + "?beta=true", COUNT + "#fragment", COUNT + "?#", "/" + COUNT]:
        with closing(HTTPConnection("127.0.0.1", h.server.server_port, timeout=8)) as c:
            c.request("POST", target, json.dumps(messages()), {**VERSION, "Authorization": "Bearer " + TOKEN})
            response = c.getresponse()
            statuses.append(response.status)
            data = response.read()
            if target.endswith("true"):
                assert json.loads(data)["estimated"]
    assert not h.asb.added
    assert statuses == [200, 400, 400, 400]


def test_g1_origin_form_required(gateway):
    h = gateway
    h.config.update(principals=(), allow_unauthenticated_loopback=True)
    h.restart()
    with closing(HTTPConnection("127.0.0.1", h.server.server_port, timeout=8)) as c:
        c.request("POST", h.base + "/v1/messages", json.dumps(messages()), VERSION)
        response = c.getresponse()
        response.read()
        assert not h.asb.added
        assert response.status == 400
    assert httpx.post(h.base + COUNT, json=messages(), headers=VERSION).status_code == 401


@pytest.mark.parametrize("nested", [True, False])
@pytest.mark.parametrize("fallback", [True, False])
def test_g2_document_never_enters_room(gateway, nested, fallback, monkeypatch):
    from dot_bridge.http_server import WorkerUnavailable

    h = gateway
    h.config.update(force_plane="worker" if fallback else "room", fallback_plane="room" if fallback else "none")
    h.restart()

    def unavailable(*args, **kwargs):
        raise WorkerUnavailable("unavailable", [])

    monkeypatch.setattr(h.server.bridge, "open", unavailable)
    r = httpx.post(
        h.base + "/v1/files",
        headers={"Authorization": "Bearer " + TOKEN},
        files={"file": ("note.txt", b"private document", "text/plain")},
        data={"purpose": "user_data"},
    )
    assert r.status_code == 200, r.text
    doc = dict(type="document", source=dict(type="file", file_id=r.json()["id"]))
    body = messages()
    if nested:
        body["messages"] += [
            dict(role="assistant", content=[dict(type="tool_use", id="toolu_x", name="read", input={})]),
            dict(role="user", content=[dict(type="tool_result", tool_use_id="toolu_x", content=[doc])]),
        ]
    else:
        body["messages"][0]["content"] = [doc]
    result = h.post("/v1/messages", body, VERSION)
    h.bundle.delegates.delegate.assert_not_called()
    assert result.status_code == (529 if fallback else 400), result.text


def test_g3_completed_receipt_requires_current_account(gateway):
    h = gateway
    body = dict(model=MODEL, input="question")
    headers = {"Idempotency-Key": "retry"}
    first = h.post("/v1/responses", body, headers)
    assert first.status_code == 200, first.text
    assert h.post("/v1/responses", body, headers).json() == first.json()
    h.bundle.backend.auth.read.return_value.account_id = ""
    refused = h.post("/v1/responses", body, headers)
    assert refused.status_code == 403
    assert "reply" not in refused.text
    h.bundle.backend.auth.read.return_value.account_id = "two"
    h.restart()
    second = h.post("/v1/responses", body, headers)
    assert second.status_code == 200 and second.json()["id"] != first.json()["id"]
    assert len(h.asb.added) == 2
    assert len({row["thread"] for row in h.asb.added}) == 2


def test_g4_close_fences_paused_admission(gateway, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    h = gateway
    bridge = h.server.bridge
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()
    original = bridge.open

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(12)
        try:
            return original(*args, **kwargs)
        finally:
            exited.set()

    monkeypatch.setattr(bridge, "open", paused)
    with ThreadPoolExecutor() as executor:
        result = executor.submit(h.post, "/v1/responses", dict(model=MODEL, input="question"))
        try:
            assert entered.wait(6)
            h.stop()
        finally:
            release.set()
        try:
            assert result.result(timeout=6).status_code >= 400
        except httpx.TransportError:
            pass
    assert exited.wait(5)
    assert not h.asb.added and not h.pools


def title_request():
    return dict(
        model="gpt-6-luna",
        instructions="Generate a short title for this conversation.",
        input=[dict(role="user", content="Private heading example")],
    )


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("description", [False, True])
def test_g5_structured_local_title(gateway, stream, description):
    h = gateway
    body = title_request()
    props = {"title": dict(type="string", maxLength=12)}
    if description:
        props["description"] = dict(type="string", maxLength=18)
    schema = dict(type="object", properties=props, required=list(props), additionalProperties=False)
    body.update(
        stream=stream,
        turn_trigger="thread_title",
        text={"format": dict(type="json_schema", name="thread_title", strict=True, schema=schema)},
    )
    body["input"][0]["content"] = [dict(type="input_text", text="First message in the thread")]
    body["input"].append(dict(role="user", content="Later message"))
    r = h.post("/v1/responses", body)
    assert r.status_code == 200 and r.headers["x-dot-bridge-route"] == "local", r.text
    result = sse_events(r.text)[-1]["response"] if stream else r.json()
    title = json.loads(result["output"][0]["content"][0]["text"])
    assert title.keys() == props.keys()
    assert title["title"].startswith("First") and len(title["title"]) <= 12
    if description:
        assert 0 < len(title["description"]) <= 18
    assert not h.asb.added


def test_g6_title_outcomes(gateway):
    h = gateway
    assert h.post("/v1/responses", title_request()).status_code == 200
    row = h.log(1)[0]
    assert row["title_generation"] == "not_attempted"
    assert row["title_fallback"] == "completed"
    assert row["title_rename"] == "unknown"
    assert "Private heading" not in json.dumps(row)
    h.post("/v1/responses", dict(input="ordinary", model=MODEL))
    assert "title_generation" not in h.log(2)[1]


@pytest.mark.parametrize(("failure", "outcome"), [(None, "completed"), ("turn_timeout", "timeout")])
def test_g6_remote_title_outcomes(gateway, monkeypatch, failure, outcome):
    from dot_bridge.errors import BridgeError

    if failure:

        def timeout(*args, **kwargs):
            raise BridgeError("timeout", code=failure)

        monkeypatch.setattr(gateway.server.bridge, "open", timeout)
    gateway.post("/v1/responses", dict(model=MODEL, input="title request", turn_trigger="thread_title"))
    row = gateway.log(1)[0]
    assert row["title_generation"] == outcome
    assert row["title_fallback"] == "not_attempted" and row["title_rename"] == "unknown"


def test_g3_changed_account_cannot_continue_prior_response(gateway):
    h = gateway
    headers = {"thread-id": "persistent"}
    first = h.post("/v1/responses", dict(model=MODEL, input="first"), headers)
    assert first.status_code == 200
    h.bundle.backend.auth.read.return_value.account_id = "two"
    h.restart()
    result = h.post(
        "/v1/responses", dict(model=MODEL, input="second", previous_response_id=first.json()["id"]), headers
    )
    assert result.status_code == 400 and "reply" not in result.text
    assert len(h.asb.added) == 1


def test_g3_account_checked_after_waiting_for_claim(gateway, monkeypatch):
    from contextlib import contextmanager

    from dot_bridge import replay

    h = gateway
    headers = {"Idempotency-Key": "repeat"}
    body = dict(model=MODEL, input="sample")
    assert h.post("/v1/responses", body, headers).status_code == 200
    claim = replay.claim

    @contextmanager
    def changed(*args, **kwargs):
        with claim(*args, **kwargs) as receipt:
            h.bundle.backend.auth.read.return_value.account_id = "two"
            yield receipt

    monkeypatch.setattr(replay, "claim", changed)
    result = h.post("/v1/responses", body, headers)
    assert result.status_code == 403 and "reply" not in result.text
    assert len(h.asb.added) == 1


@pytest.mark.parametrize("stream", [False, True])
def test_chat_replay_binds_wire_and_account(gateway, stream):
    h = gateway
    body = messages() | dict(stream=stream)
    headers = {"idempotency-key": "same", "User-Agent": "codex_cli_rs/1.0"}
    result = h.post("/v1/chat/completions", body, headers)
    assert result.status_code == 200
    h.restart()
    retry = h.post("/v1/chat/completions", body, headers | {"x-request-id": "other"})
    assert retry.headers["x-dot-bridge-replayed"] == "true" and retry.content == result.content
    assert len(h.asb.added) == 1
    from dot_bridge.http_server import hash_token

    records = h.bundle.ledger.record_turn.call_args_list
    assert records[-1].kwargs["reason"] == "primary"
    assert records and all(
        r.kwargs["account"] == hash_token("one")
        and r.kwargs["client"] == "codex"
        and r.kwargs["surface"] == "chat"
        and r.kwargs["client_home"] == h.home
        for r in records
    )


@pytest.mark.parametrize("tool", [False, True])
def test_g5_unmarked_or_tool_requests_use_workers(gateway, tool):
    body = title_request() | dict(model=MODEL)
    if tool:
        body.update(turn_trigger="thread_title", tools=[dict(type="function", name="lookup")])
    body["text"] = {
        "format": dict(
            type="json_schema",
            name="thread_title",
            schema={"type": "object", "properties": {"title": {"type": "string"}}},
        )
    }
    r = gateway.post("/v1/responses", body)
    assert r.status_code == 200 and len(gateway.asb.added) == 1
    assert "title_fallback" not in gateway.log(1)[0]


def test_direct_project_retry_key(gateway):
    h = gateway
    h.bundle.sessions.run.return_value = dict(status="completed", text="done")

    def key(project, headers):
        result = h.post(f"/v1/projects/{project}/turns", dict(prompt="do work"), headers)
        assert result.status_code == 200, result.text
        return h.bundle.sessions.run.call_args.kwargs.get("idempotency_key")

    headers = {"idempotency-key": "original"}
    first = key("demo", headers)
    assert first and key("demo", headers | {"x-request-id": "new"}) == first
    assert key("other", headers) != first
    assert key("demo", {}) is None


def test_g4_close_cancels_delayed_pool_probe(gateway, monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from test_w3_f import prior_canary_failure

    from dot_bridge import http_server
    from dot_bridge.profiles import Member, PoolConfig
    from dot_bridge.upstream import current_deadline

    h = gateway
    h.stop()
    member = Member(h.dispatcher.profile_ctx, http_server.hash_token("one"))
    cfg = PoolConfig(
        "probe", "rev", (member,), frozenset([h.config["principals"][0].principal_id]), True, h.tmp / "pool"
    )
    monkeypatch.setattr(http_server, "load_dot_pool", lambda *_: cfg)
    prior_canary_failure(cfg)  # Only a member that failed is tested. An idle one takes the request itself.
    h.config["dot_pool"] = "probe"
    h.start()
    pool = h.server.state.dot_pool
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()
    deadline = time.monotonic() + 15
    probe = pool._probe

    def delayed(*args):
        try:
            return probe(*args)
        finally:
            exited.set()

    def read(**kwargs):
        assert current_deadline() == deadline
        entered.set()
        assert release.wait(10)
        return h.bundle.backend.auth.read.return_value

    monkeypatch.setattr(pool, "_probe", delayed)
    h.bundle.backend.auth.read.side_effect = read
    with ThreadPoolExecutor() as executor:
        task = executor.submit(pool._check, member, deadline)
        try:
            assert entered.wait(4)
            h.stop()
            with pytest.raises(http_server.pool.PoolError):
                task.result(timeout=3)
        finally:
            release.set()
    assert exited.wait(4)
    assert not h.asb.added and not h.pools
