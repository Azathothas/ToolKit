# SPDX-License-Identifier: 0BSD
import threading
import time
from unittest.mock import Mock

import pytest
from provider_harness import Harness, fixture, sse_events
from test_provider_bridge import codex_turn_script, completed, follow_up
from test_resilience import BODY, HEADERS, PATH
from test_worker_plane import done, notif, tool_req

from dot_bridge.errors import AsbRpcError


@pytest.fixture
def gateway(tmp_path):
    h = Harness(tmp_path, fallback_plane="none")
    try:
        yield h
    finally:
        h.stop()


def retried(h, body, headers):
    """Post as a client does: a 503 about an unknown delivery names the seconds to wait for the same request."""
    for _ in range(10):
        response = h.post(PATH, body, headers)
        if response.status_code != 503:
            break
        error = response.json()["error"]
        delay = error.get("reconcile_after")
        if error["code"] != "upstream_unavailable" or type(delay) is not int or delay <= 0:
            break
        time.sleep(delay)
    return response


@pytest.mark.parametrize("late", [None, "r7", "r9", "r14"])
def test_twenty_tools_lost_ack_and_restart(gateway, late, monkeypatch):
    """`late`: this call reaches the reader a second after the result before it, as on a busy computer."""
    h = gateway
    cap = fixture("codex_turn_request.json")
    headers, body = cap["headers"], cap["body"]
    codex_turn_script(h.asb)

    def next_tool(t, u, rid, out, ok):
        n = int(rid[1:])
        if n == 20:
            return [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="finished"), done(t, u)]
        call = tool_req(t, u, f"r{n + 1}", "exec", {"input": "text(1)"}, ns="local__functions")
        if f"r{n + 1}" != late:
            return [call]
        threading.Timer(1, h.asb.feed(t).put, [call]).start()
        return []

    h.asb.on_tool = next_tool
    respond = h.asb.respond_server_request

    def deliver(t, rid, **kwargs):
        result = respond(t, rid, **kwargs)
        if rid == "r6":
            raise AsbRpcError("lost acknowledgement", status_code=504)
        return result

    h.asb.respond_server_request = deliver
    result = completed(h.post(PATH, body, headers))
    for n in range(1, 21):
        body = follow_up(body, result["output"][-1], str(n))
        if n == 6:
            assert h.post(PATH, body, headers).status_code in (503, 504)
        if n == 14:
            h.restart()
            attach = h.asb.attach

            if late is None:
                post = h.post

                def verify(*args):
                    # No time to verify. A replay that already shows the open call is enough to go on. Without it
                    # the client is asked to repeat, and nothing was delivered.
                    monkeypatch.setattr(h, "post", post)
                    with monkeypatch.context() as timing:
                        timing.setattr("dot_bridge.provider_bridge.PAUSE_WAIT_S", 0)
                        response = post(*args)
                    assert (response.status_code, len(h.asb.responses)) in ((200, 14), (503, 13))
                    return response

                monkeypatch.setattr(h, "post", verify)

            def replay(t, attach=attach, **kwargs):
                yield tool_req(t, "turn-1", "r14", "exec", {"input": "text(1)"}, ns="local__functions")
                yield from attach(t, **kwargs)

            h.asb.attach = replay
        response = retried(h, body, headers)
        assert response.status_code == 200, response.text[:200]
        result = completed(response)
    assert result["output_text"] == "finished"
    # Each result once, and never a made up failure for a call whose confirmation was lost.
    assert h.asb.responses == [(f"r{n}", True, str(n)) for n in range(1, 21)]
    assert len(h.asb.added) == 1
    assert not h.asb.interrupts


@pytest.mark.parametrize("method", ["resume", "attach"])
def test_pre_dispatch(gateway, method):
    h = gateway
    original = getattr(h.asb, method)
    setattr(h.asb, method, Mock(side_effect=AsbRpcError("reset", status_code=504)))
    assert h.post(PATH, BODY, HEADERS).status_code >= 400
    setattr(h.asb, method, original)
    assert h.post(PATH, BODY, HEADERS).status_code == 200
    assert len(h.asb.added) == 1


@pytest.mark.parametrize("status", ["COMPLETED", "FAILED", "IN_PROGRESS"])
def test_reconcile_start(gateway, status):
    h = gateway
    send = h.asb.add_user_message

    def lost(t, text, **kwargs):
        res = send(t, text, **kwargs)
        h.asb.listed_turns[t] = [
            dict(
                id=res["turn"]["id"],
                status="TURN_STATUS_" + status,
                clientUserMessageId=kwargs["client_user_message_id"],
            )
        ]
        raise AsbRpcError("lost", status_code=504)

    h.asb.add_user_message = lost
    assert h.post(PATH, BODY, HEADERS).status_code == 504
    h.asb.add_user_message = send
    h.restart()
    if status == "IN_PROGRESS":
        t = h.asb.added[0]["thread"]
        h.asb.feed(t).put(notif("itemAgentMessageDelta", threadId=t, turnId="turn-1", delta="restored"))
        h.asb.feed(t).put(done(t, "turn-1"))
    r = h.post(PATH, BODY, HEADERS)
    assert r.status_code == 200, r.text[:200]
    if status == "FAILED":
        assert sse_events(r.text)[-1]["type"] == "response.failed"
    else:
        assert completed(r)["output_text"] == {"COMPLETED": "from items", "IN_PROGRESS": "restored"}[status]
    assert len(h.asb.added) == 1


def test_unknown_reports_retry_to_client(gateway):
    h = gateway
    h.asb.add_user_message = Mock(side_effect=AsbRpcError("lost", status_code=504))
    h.post(PATH, BODY, HEADERS)
    r = h.post(PATH, BODY, HEADERS)
    assert r.status_code == 503 and int(r.headers["Retry-After"]) > 0
    assert "resolve" not in r.text and h.asb.add_user_message.call_count == 1


@pytest.mark.parametrize("headers", [{"thread-id": "same"}, {}])
def test_unkeyed_restart(gateway, headers):
    h = gateway
    cap = fixture("codex_turn_request.json")
    codex_turn_script(h.asb)
    call = completed(h.post(PATH, cap["body"], headers))["output"][-1]
    h.restart()
    attach = h.asb.attach

    def replay(t, **kwargs):
        yield from h.asb.script(t, h.asb.added[0]["turn"], "")
        yield from attach(t, **kwargs)

    h.asb.attach = replay
    result = h.post(PATH, follow_up(cap["body"], call, "ok"), headers)
    assert completed(result)["output_text"] == "Done: CAPTURE-OK"
    assert len(h.asb.added) == 1 and not h.asb.interrupts


@pytest.mark.parametrize("headers", [HEADERS, {"idempotency-key": "same"}])
def test_death_at_publication(gateway, monkeypatch, headers):
    from dot_bridge.replay import Receipt

    h = gateway
    publish = Receipt.publish
    snapshot = {}

    def inspect(self, *args, **kwargs):
        publish(self, *args, **kwargs)
        for path in (h.home / ".dot_bridge" / "bindings").glob("*.json"):
            snapshot[path] = path.read_bytes()

    monkeypatch.setattr(Receipt, "publish", inspect)
    body = dict(BODY, stream=False)
    result = h.post(PATH, body, headers).json()
    h.stop()
    for path, data in snapshot.items():
        path.write_bytes(data)
    h.start()
    assert h.post(PATH, body, headers).json() == result
    continuation = dict(body, input="next", previous_response_id=result["id"])
    assert h.post(PATH, continuation, headers).status_code == 200
    assert len(h.asb.added) == 2


def test_identity_precedence(gateway):
    h = gateway
    headers = {**HEADERS, "idempotency-key": "abc"}
    first = h.post(PATH, BODY, dict(headers, **{"x-request-id": "first"}))
    second = h.post(PATH, BODY, dict(headers, **{"x-request-id": "second", "turn-id": "different"}))
    assert second.content == first.content and len(h.asb.added) == 1


@pytest.mark.parametrize("stream", [False, True])
def test_messages_receipt(gateway, stream):
    h = gateway
    body = {
        "model": BODY["model"],
        "max_tokens": 100,
        "messages": [{"role": "user", "content": "one"}],
        "stream": stream,
    }
    hdr = {"anthropic-version": "2023-06-01", "x-claude-code-session-id": "abc"}
    keyed = {**hdr, "idempotency-key": "stable"}
    first = h.post("/v1/messages", body, keyed)
    assert first.status_code == 200
    h.restart()
    retry = h.post("/v1/messages", body, dict(keyed, **{"x-request-id": "trace2"}))
    assert retry.content == first.content and len(h.asb.added) == 1
    for change in (dict(max_tokens=50), dict(stop_sequences=["end"]), dict(thinking={"type": "adaptive"}), {}, {}):
        assert h.post("/v1/messages", body | change, keyed if change else hdr).status_code == 200
    assert len(h.asb.added) == 6


def test_remote_both_clients_require_tls(tmp_path, monkeypatch):
    import ast
    import tomllib

    from dot_bridge import remote_mcp

    monkeypatch.setattr(remote_mcp, "_port_free", lambda _: True)
    plan = remote_mcp.plan(tmp_path, "host", 18444, prepare=False)
    setup = plan["remote_setup"]
    source = setup.split("<<'BRIDGE_SETUP' &&\n")[1].split("\nBRIDGE_SETUP")[0]
    config = tomllib.loads(ast.literal_eval(ast.parse(source).body[-1].value.args[3]))
    for table, key in (
        ("mcp_servers", "url"),
        ("model_providers", "base_url"),
        ("model_providers", "model_catalog_url"),
    ):
        assert config[table]["dot_bridge"][key].startswith("https://127.0.0.1:")
    assert "CODEX_CA_CERTIFICATE" in setup and "SSL_CERT_FILE" in setup
    assert "ca.pem" in plan["transfer"] and "relay" in plan["tunnel"]


def test_stale_pending_after_live_ack_loss(gateway):
    h = gateway
    cap = fixture("codex_turn_request.json")
    codex_turn_script(h.asb)
    headers, body = cap["headers"], cap["body"]
    call = completed(h.post(PATH, body, headers))["output"][-1]
    body = follow_up(body, call, "first")
    stale = h.asb.respond_server_request
    h.asb.respond_server_request = Mock(side_effect=AsbRpcError("lost", status_code=504))
    assert h.post(PATH, body, headers).status_code == 503
    h.asb.respond_server_request = stale
    t = h.asb.added[0]["thread"]
    h.asb.listed_turns[t] = [dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")]
    attach = h.asb.attach

    def replay(t, **kwargs):
        yield tool_req(t, "turn-1", "r2", "exec", {"input": "text(2)"}, ns="local__functions")
        yield from attach(t, **kwargs)

    h.asb.attach = replay
    restored = h.post(PATH, body, headers)
    assert restored.status_code == 200
    next_call = completed(restored)["output"][-1]
    assert next_call["call_id"] != call["call_id"]
    assert completed(h.post(PATH, follow_up(body, next_call, "second"), headers))["output_text"] == "Done: CAPTURE-OK"
    assert h.asb.responses == [("r2", True, "second")] and not h.asb.interrupts


@pytest.mark.parametrize("bootstrap", [True, False])
def test_mcp_reinstall(tmp_path, bootstrap):
    import tomllib

    import tomli_w

    from dot_bridge import install_mcp

    entry = install_mcp.build_mcp_server_entry(tmp_path, tool_timeout_sec=47, startup_timeout_sec=19)
    entry.update(env={"CUSTOM": "ok"}, cwd=str(tmp_path / "mine"))
    entry["env_vars"].append("MINE")
    config = tmp_path / "config.toml"
    config.write_text(tomli_w.dumps({"mcp_servers": {"dot_bridge": entry}}))
    for overrides in ({}, {"tool_timeout_sec": 300}):
        install_mcp.update_codex_config(tmp_path, bootstrap=bootstrap, **overrides)
        new = tomllib.loads(config.read_text())["mcp_servers"]["dot_bridge"]
        assert new == entry | overrides


def test_compressed_and_oversized():
    import httpx

    from dot_bridge import upstream
    from dot_bridge.errors import BackendError

    class Bomb(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("read compressed bytes before refusing")

    r = httpx.Response(403, headers={"Content-Encoding": "gzip"}, stream=Bomb())
    with pytest.raises(BackendError):
        upstream.classify_403(r)
    assert r.is_closed
    with pytest.raises(BackendError):
        list(upstream.ndjson_lines(httpx.Response(200, stream=httpx.ByteStream(b"a" * (16 * 1024 * 1024 + 1)))))


def test_retry_owner():
    from dot_bridge import upstream
    from dot_bridge.errors import BridgeError

    class Api:
        auth = None

        @upstream.guarded("asb")
        def fail(self):
            raise AsbRpcError("busy", status_code=503)

    api = Api()
    for operation in range(3):
        with pytest.raises(AsbRpcError), upstream.retry_operation():
            for _ in range(2):
                with pytest.raises(AsbRpcError):
                    api.fail()
            api.fail()
        assert api._circuit_asb.failures == operation + 1
    with pytest.raises(BridgeError) as err:
        api.fail()
    assert err.value.code == "upstream_unavailable"


def test_circuit_stale_success(monkeypatch):
    from dot_bridge import upstream
    from dot_bridge.errors import BridgeError

    circuit = upstream.Circuit()
    now = [1.0]
    monkeypatch.setattr(upstream.time, "monotonic", lambda: now[0])
    with circuit.call(None, "asb"):
        for _ in range(3):
            with pytest.raises(TimeoutError), circuit.call(None, "asb"):
                raise TimeoutError
    with pytest.raises(BridgeError), circuit.call(None, "asb"):
        pytest.fail("late success reset outage")
    now[0] += 11
    with circuit.call(None, "asb"):
        assert upstream.current_deadline() == now[0] + 10
        with pytest.raises(BridgeError), circuit.call(None, "asb"):
            pytest.fail("second half-open probe")
    assert upstream.current_deadline() is None
    with circuit.call(None, "asb"):
        pass


def test_unverifiable_tool_result_never_starts_new_work(gateway):
    h = gateway
    headers = {"thread-id": "same"}
    body = dict(BODY, input=["first"])
    completed(h.post(PATH, body, headers))
    body["input"].append({"type": "function_call_output", "call_id": "unknown", "output": "answer"})
    assert h.post(PATH, body, headers).status_code == 409
    assert len(h.asb.added) == 1 and not h.asb.interrupts


def test_operator_reference_is_versioned(gateway):
    from dot_bridge.replay import resolve, status

    h = gateway
    send = h.asb.add_user_message
    h.asb.add_user_message = Mock(side_effect=AsbRpcError("lost", status_code=504))
    h.post(PATH, BODY, HEADERS)
    response = h.post(PATH, BODY, HEADERS)
    ref = status(h.home, h.asb)["pending"][0]["ref"]
    assert ref not in response.text
    with pytest.raises(ValueError):
        resolve(h.home, ref, confirm_not_admitted=True)
    assert resolve(h.home, ref, h.asb)["status"] == "recovery_requested"
    h.asb.add_user_message = send
    assert h.post(PATH, BODY, HEADERS).status_code == 200
    with pytest.raises(ValueError):
        resolve(h.home, ref)
    assert h.post(PATH, BODY, HEADERS).status_code == 200 and len(h.asb.added) == 1


def test_tls_rejects_replacement_peer(tmp_path):
    import ssl

    from dot_bridge.remote_mcp import _prepare_tls

    expected, other = tmp_path / "first", tmp_path / "second"
    _prepare_tls(expected)
    _prepare_tls(other)
    client = ssl.create_default_context(cafile=expected / "ca.pem")
    for root in (expected, other):
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(root / "server.pem", root / "server.key")
        a, b, c, d = [ssl.MemoryBIO() for _ in range(4)]
        peer = server.wrap_bio(a, b, server_side=True)
        session = client.wrap_bio(c, d, server_hostname="127.0.0.1")
        with pytest.raises(ssl.SSLWantReadError):
            session.do_handshake()
        a.write(d.read())
        with pytest.raises(ssl.SSLWantReadError):
            peer.do_handshake()
        c.write(b.read())
        if root == expected:
            session.do_handshake()
        else:
            with pytest.raises(ssl.SSLCertVerificationError):
                session.do_handshake()


def test_refused_outcome_clears_intent(gateway):
    h = gateway
    send = h.asb.add_user_message
    h.asb.add_user_message = Mock(
        return_value={"admissionOutcome": "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_DENIED"}
    )
    assert h.post(PATH, BODY, HEADERS).status_code >= 400
    h.asb.add_user_message = send
    assert h.post(PATH, BODY, HEADERS).status_code == 200
    assert len(h.asb.added) == 1


def test_parallel_partial_delivery_after_restart(gateway):
    h = gateway
    cap = fixture("codex_turn_request.json")
    codex_turn_script(h.asb)
    headers, body = cap["headers"], cap["body"]

    def request(t, u, rid):
        return tool_req(t, u, rid, "exec", {"input": "text(1)"}, ns="local__functions")

    h.asb.script = lambda t, u, _: [request(t, u, "one"), request(t, u, "two")]
    calls = completed(h.post(PATH, body, headers))["output"]
    for call in calls:
        body = follow_up(body, call, call["call_id"])
    send = h.asb.respond_server_request
    final = h.asb.on_tool
    h.asb.on_tool = lambda *args: []

    def partial(t, rid, **kwargs):
        if rid == "two":
            raise AsbRpcError("lost", status_code=504)
        return send(t, rid, **kwargs)

    h.asb.respond_server_request = partial
    assert h.post(PATH, body, headers).status_code == 503
    h.restart()
    h.asb.respond_server_request = send
    h.asb.on_tool = final
    attach = h.asb.attach

    def replay(t, **kwargs):
        yield request(t, "turn-1", "two")
        yield from attach(t, **kwargs)

    h.asb.attach = replay
    response = h.post(PATH, body, headers)
    assert response.status_code == 200
    assert completed(response)["output_text"] == "Done: CAPTURE-OK"
    assert [r[0] for r in h.asb.responses] == ["one", "two"] and len(h.asb.added) == 1


@pytest.mark.parametrize("stream", [False, True])
def test_messages_lost_start_ack(gateway, stream):
    h = gateway
    body = dict(model=BODY["model"], messages=[{"role": "user", "content": "hello"}], stream=stream, max_tokens=100)
    headers = {"anthropic-version": "2023-06-01", "x-claude-code-session-id": "same", "Idempotency-Key": "one"}
    send = h.asb.add_user_message

    def lost(t, text, **kwargs):
        turn = send(t, text, **kwargs)["turn"]["id"]
        h.asb.listed_turns[t] = [
            dict(id=turn, status="TURN_STATUS_COMPLETED", clientUserMessageId=kwargs["client_user_message_id"])
        ]
        raise AsbRpcError("lost", status_code=504)

    h.asb.add_user_message = lost
    assert h.post("/v1/messages", body, headers).status_code >= 400
    h.restart()
    h.asb.add_user_message = send
    recovered = h.post("/v1/messages", body, headers)
    assert recovered.status_code == 200 and "from items" in recovered.text
    assert h.post("/v1/messages", body, headers).content == recovered.content
    assert len(h.asb.added) == 1


def test_foreign_frontier_is_not_admission(gateway, monkeypatch):
    from dot_bridge.errors import BridgeError
    from dot_bridge.worker_plane import WorkerSession

    recover = Mock(side_effect=BridgeError("wrong scope", code="conversation_conflict"))
    monkeypatch.setattr(WorkerSession, "recover_existing", recover)
    h = gateway
    send = h.asb.add_user_message

    def lost(t, text, **kwargs):
        turn = send(t, text, **kwargs)["turn"]["id"]
        h.asb.listed_turns[t] = [dict(id=turn, thread_id="foreign", status="TURN_STATUS_COMPLETED")]
        raise AsbRpcError("lost", status_code=504)

    h.asb.add_user_message = lost
    assert h.post(PATH, BODY, HEADERS).status_code == 504
    retry = h.post(PATH, BODY, HEADERS)
    assert retry.status_code == 503 and retry.headers.get("Retry-After")
    assert "resolve" not in retry.text and len(h.asb.added) == 1
    recover.assert_not_called()
