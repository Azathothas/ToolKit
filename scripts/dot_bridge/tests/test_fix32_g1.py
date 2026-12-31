# SPDX-License-Identifier: 0BSD
"""Network loss during provider tool delivery, with the real HTTP and worker paths."""

import json
import math
import socket
import ssl
import threading
import time
from unittest.mock import Mock

import httpx
import pytest
from provider_harness import ANSWER_S, TOKEN, sse_events
from test_fix22_g4 import RESPONSES, rows
from test_fix22_g4 import h as h
from test_provider_bridge import codex_turn_script, completed, fixture, follow_up
from test_worker_plane import done, notif

from dot_bridge import http_server, replay
from dot_bridge.errors import AsbRpcError, BridgeError
from dot_bridge.profiles import Member, PoolConfig


def setup_pool(h, monkeypatch):
    h.stop()
    member = Member(h.dispatcher.profile_ctx, http_server.hash_token("harness-account"))
    cfg = PoolConfig(
        "fixture", "rev", (member,), frozenset([h.config["principals"][0].principal_id]), False, h.tmp / "pool"
    )
    monkeypatch.setattr(http_server, "load_dot_pool", lambda *_: cfg)
    h.config["dot_pool"] = "fixture"
    h.start()


def interrupt(h, monkeypatch, *, stream=True, delivered=True, pooled=False):
    if pooled:
        setup_pool(h, monkeypatch)
    cap = fixture("codex_turn_request.json")
    asb = h.asb
    codex_turn_script(asb, final="recovered")
    headers = cap["headers"]
    first = completed(h.post(RESPONSES, cap["body"], headers))
    follow = dict(follow_up(cap["body"], first["output"][-1], "one"), stream=stream)
    if pooled:
        follow["input"][-2:-2] = first["output"][:-1]
    thread, turn = asb.added[0]["thread"], asb.added[0]["turn"]
    asb.listed_turns[thread] = [dict(id=turn, status="IN_PROGRESS")]

    def lost(*args, **kwargs):
        raise AsbRpcError("lost") from TimeoutError()

    with monkeypatch.context() as m:
        m.setattr(asb, "on_tool" if delivered else "respond_server_request", lost)
        if pooled:
            m.setattr(asb, "list_turns", Mock(side_effect=ConnectionRefusedError()))
        response = h.post(RESPONSES, follow, headers)
        assert response.status_code == 503 and response.json()["error"]["code"] == "upstream_unavailable", response.text
    return follow, headers, thread, turn


def finish(h, thread, turn):
    h.asb.listed_turns[thread] = [dict(id=turn, status="completed", items=[{"agentMessage": {"text": "recovered"}}])]


def pending(h):
    return next(
        r for path in replay._pending_paths(h.home) if (r := replay.Receipt(path)).data["state"] == "submitting"
    )


def test_seven_minutes_of_retries(h, monkeypatch):
    body, headers, thread, turn = interrupt(h, monkeypatch, stream=False)
    clock = Mock(wraps=time)
    start = time.time()
    clock.time.return_value = start
    monkeypatch.setattr(replay, "time", clock)
    original = pending(h).reference()
    with (
        monkeypatch.context() as m,
        httpx.Client(
            base_url=h.base,
            headers={"Authorization": f"Bearer {TOKEN}", **headers},
            trust_env=False,
            # Wait for each complete reply. Only the replay clock measures the outage.
            timeout=httpx.Timeout(5, read=None),
        ) as client,
    ):
        m.setattr(h.asb, "list_turns", Mock(side_effect=httpx.ConnectError("offline")))
        # Bound a hung server once for the batch, independently of individual reads.
        watchdog = threading.Timer(60, h.server.shutdown)
        watchdog.start()
        try:
            for offset in range(0, 420, 10):
                for delay in (0, 2):
                    clock.time.return_value = start + offset + delay
                    response = client.post(RESPONSES, json=body)
                    assert response.status_code == 503 and int(response.headers["retry-after"]) > 0
                    assert response.json()["error"]["code"] == "upstream_unavailable"
        finally:
            watchdog.cancel()
        receipt = pending(h)
        assert receipt.reference() == original and not receipt.due() and not receipt.data.get("checks")
    clock.time.return_value = start + 420
    finish(h, thread, turn)
    assert h.post(RESPONSES, body, headers).json()["output_text"] == "recovered"
    assert h.asb.responses == [("r1", True, "one")] and len(h.asb.added) == 1


@pytest.mark.parametrize("delivered,pooled", [(True, False), (False, False), (False, True)])
def test_hold_recovers_same_turn_once(h, monkeypatch, delivered, pooled):
    monkeypatch.setattr(replay, "OUTAGE_RETRY_S", 0.08, raising=False)
    monkeypatch.setattr(replay, "OUTAGE_HEARTBEAT_S", 0.04, raising=False)
    body, headers, thread, turn = interrupt(h, monkeypatch, delivered=delivered, pooled=pooled)
    asb = h.asb
    read = asb.list_turns
    attempts = []

    def reconnect(*args, **kwargs):
        attempts.append(time.monotonic())
        if len(attempts) <= 3:
            raise AsbRpcError("offline") from socket.gaierror()
        return read(*args, **kwargs)

    monkeypatch.setattr(asb, "list_turns", reconnect)
    if delivered:

        def attached(t, **kwargs):
            assert t == thread
            kwargs["on_connected"]()
            yield notif("itemAgentMessageDelta", threadId=t, turnId=turn, delta="recovered")
            yield done(t, turn)

        asb.attach = attached
    else:
        attach = asb.attach

        def resume(t, **kwargs):
            yield asb.script(t, turn, "")[-1]
            yield from attach(t, **kwargs)

        asb.attach = resume
        asb.list_items = Mock(return_value={"items": [{"agentMessage": {"text": "recovered"}}]})
    response = h.post(RESPONSES, body, headers)
    assert response.status_code == 200 and len(attempts) >= 4
    assert "event: error" not in response.text
    assert completed(response)["output_text"] == "recovered"
    assert h.post(RESPONSES, body, headers).content == response.content
    assert asb.responses == [("r1", True, "one")] and len(asb.added) == 1


def test_outage_cap_survives_reload_without_isolation(h, monkeypatch):
    body, headers, _, _ = interrupt(h, monkeypatch, stream=False)
    monkeypatch.setattr(h.asb, "list_turns", Mock(side_effect=ssl.SSLError()))
    assert h.post(RESPONSES, body, headers).status_code == 503
    clock = Mock(wraps=time)
    clock.time.return_value = time.time() + 901
    clock.monotonic.side_effect = lambda: time.monotonic() + 901
    monkeypatch.setattr(replay, "time", clock)
    response = h.post(RESPONSES, body, headers)
    assert response.status_code == 409 and response.json()["error"]["code"] == "conversation_conflict"
    assert pending(h).reference() in h.log(3)[-1]["operator_action"]
    assert len(h.asb.added) == 1 and len(h.asb.responses) == 1


@pytest.mark.parametrize("rate", [1, 0.9], ids=["equal", "lagging"])
def test_hold_expires_as_one_typed_stream(h, monkeypatch, rate):
    body, headers, _, _ = interrupt(h, monkeypatch)
    elapsed = 0
    # At an uptime crossing a power of two, (mono + 900) - mono can round below 900.
    wall, mono = time.time(), math.ceil(time.monotonic())
    clock = Mock(wraps=time)
    clock.time.side_effect = lambda: wall + elapsed * rate
    clock.monotonic.side_effect = lambda: mono + elapsed
    monkeypatch.setattr(replay, "time", clock)
    monkeypatch.setattr(http_server, "time", clock)
    monkeypatch.setattr(replay, "OUTAGE_HEARTBEAT_S", 0.05)
    monkeypatch.setattr(h.asb, "list_turns", Mock(side_effect=ConnectionRefusedError()))
    with httpx.stream(
        "POST", h.base + RESPONSES, json=body, headers={"Authorization": f"Bearer {TOKEN}", **headers}, timeout=ANSWER_S
    ) as response:
        assert response.status_code == 200
        frames = []
        watchdog = time.monotonic() + ANSWER_S
        for line in response.iter_lines():
            assert time.monotonic() < watchdog, "held stream never ended"
            for frame in sse_events(line):
                frames.append(frame)
                if len(frames) == 2:
                    assert frame["type"] == "response.in_progress"
                    # The client has seen a heartbeat. Expire the real outage budget on both gateway clocks.
                    elapsed = replay.MAX_OUTAGE_S
    first, *beats, end = frames
    assert first["type"] == "response.created"
    assert beats and all(e["type"] == "response.in_progress" for e in beats)
    assert end["type"] == "error" and end["error"]["code"] == "conversation_conflict"
    assert not end["error"]["retryable"] and pending(h).reference() in end["error"]["message"]
    assert h.post(RESPONSES, body, headers).status_code == 409
    assert len(h.asb.responses) == len(h.asb.added) == 1


def test_slow_receipt_read_preserves_remaining_hold(h, monkeypatch):
    body, headers, _, _ = interrupt(h, monkeypatch)
    wall, mono = time.time(), math.ceil(time.monotonic())
    elapsed = 0
    clock = Mock(wraps=time)
    clock.time.side_effect = lambda: wall + elapsed
    clock.monotonic.side_effect = lambda: mono + elapsed
    monkeypatch.setattr(replay, "time", clock)
    monkeypatch.setattr(http_server, "time", clock)
    monkeypatch.setattr(replay, "OUTAGE_RETRY_S", 0)
    handler = h.server.RequestHandlerClass
    hold = handler._hold_reconciliation

    def delayed(self, req, reopen):
        age = req.receipt.outage_seconds

        def read():
            nonlocal elapsed
            elapsed = 600
            req.receipt.outage_seconds = age
            return age()

        req.receipt.outage_seconds = read
        return hold(self, req, reopen)

    advances = []

    def offline(*args, **kwargs):
        nonlocal elapsed
        advances.append(elapsed)
        if elapsed:
            elapsed = replay.MAX_OUTAGE_S
        raise ConnectionRefusedError()

    monkeypatch.setattr(handler, "_hold_reconciliation", delayed)
    monkeypatch.setattr(h.asb, "list_turns", offline)
    response = h.post(RESPONSES, body, headers)
    assert advances == [0, 600]
    end = sse_events(response.text)[-1]
    assert response.status_code == 200 and end["type"] == "error"
    assert end["error"]["code"] == "conversation_conflict" and pending(h).reference() in end["error"]["message"]
    assert len(h.asb.responses) == len(h.asb.added) == 1


def test_budget_resumes_on_ambiguous_answer(tmp_path, monkeypatch):
    clock = Mock(wraps=time)
    monkeypatch.setattr(replay, "time", clock)
    clock.time.return_value = 1000
    clock.monotonic.side_effect = lambda: 5000 + clock.time.return_value
    receipt = replay.Receipt(tmp_path / "saved.json")
    receipt.save(state="submitting", phase="dispatching", created_at=990, checks=1)
    receipt.unavailable(1000)
    clock.time.return_value += 420
    receipt = replay.Receipt(receipt.path)
    assert not receipt.due()
    receipt.answered()
    assert receipt.uncertain_age() == 10 and receipt.data["checks"] == 1
    assert receipt.unresolved().code == "upstream_unavailable"
    assert receipt.due() and receipt.unresolved().code == "conversation_conflict"


def test_hold_heartbeat_and_disconnect(h, monkeypatch):
    body, headers, _, _ = interrupt(h, monkeypatch)
    # Keep the retry deadline in the future while the client consumes the heartbeats.
    clock = Mock(wraps=time)
    clock.monotonic.return_value = time.monotonic()
    monkeypatch.setattr(http_server, "time", clock)
    monkeypatch.setattr(replay, "OUTAGE_HEARTBEAT_S", 0.05)
    read = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(h.asb, "list_turns", read)
    with httpx.stream(
        "POST", h.base + RESPONSES, json=body, headers={"Authorization": f"Bearer {TOKEN}", **headers}
    ) as r:
        assert r.status_code == 200
        frames = (json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: "))
        assert [next(frames)["type"] for _ in range(3)] == [
            "response.created",
            "response.in_progress",
            "response.in_progress",
        ]
    assert h.log(3)[-1]["status"] == 499
    assert read.call_count == 1 and len(h.asb.responses) == 1


@pytest.mark.parametrize("started", [False, True])
def test_stalled_join_is_bounded(monkeypatch, started):
    live = replay.LiveStream()
    live.readers = 1
    if started:
        live.start({})
    handler = Mock()
    clock = Mock(wraps=time)
    clock.monotonic.side_effect = range(1000)
    monkeypatch.setattr(replay, "time", clock)
    monkeypatch.setattr(live.changed, "wait", Mock())
    handler._disconnected.side_effect = [False] * 100 + [True]
    if started:
        assert live.follow(handler)
        assert handler._write_sse.call_args.kwargs["event"] == "error"
        assert "producer" in handler._write_sse.call_args.args[0]
    else:
        with pytest.raises(BridgeError, match="producer") as err:
            live.follow(handler)
        assert err.value.code == "upstream_unavailable" and err.value.retry_after > 0
    assert not live.readers


@pytest.mark.parametrize("error", [ConnectionAbortedError, ConnectionResetError, BrokenPipeError])
def test_models_write_disconnect(h, monkeypatch, error):
    handler = h.server.RequestHandlerClass
    trace = Mock()
    monkeypatch.setattr(h.server, "handle_error", trace)
    monkeypatch.setattr(handler, "end_headers", Mock(side_effect=error()))
    with pytest.raises(httpx.TransportError):
        h.get("/v1/codex/models")
    trace.assert_not_called()
    [entry] = rows(h)
    assert entry["status"] == 499 and entry["path"] == "/v1/codex/models"


def new_question(body):
    return dict(body, input=[*body["input"], {"role": "user", "content": "next question"}])


def answer_new(asb):
    asb.script = lambda t, u, text: [
        notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="new answer"),
        done(t, u),
    ]


@pytest.mark.parametrize(
    "case", ["completed", "running", "retired", "offline", "ambiguous", "new_only", "timeout", "expired"]
)
def test_new_pooled_turn_reconciles_original_member(h, monkeypatch, case):
    body, headers, thread, turn = interrupt(h, monkeypatch, pooled=True)
    prior = pending(h)
    answer_new(h.asb)
    follow = new_question(body)
    if case == "new_only":
        follow["input"] = follow["input"][-1:]
    if case == "expired":
        prior.save(**(prior.data | dict(created_at=time.time() - 25 * 3600)))
        assert replay.status(h.home, None)["retired"] == 1
    read = h.asb.list_turns
    if case == "running":

        def check(*args, **kwargs):
            result = read(*args, **kwargs)
            finish(h, thread, turn)
            return result

        monkeypatch.setattr(h.asb, "list_turns", check)
    elif case in ("offline", "ambiguous", "timeout"):
        with monkeypatch.context() as m:
            if case == "offline":
                m.setattr(h.asb, "list_turns", Mock(side_effect=ConnectionRefusedError()))
            elif case == "timeout":
                m.setattr(replay, "PRIOR_WAIT_S", 0.1, raising=False)
            else:
                h.asb.listed_turns[thread] = [dict(id="foreign", status="completed")]
            refused = h.post(RESPONSES, follow, headers)
            assert refused.status_code == 503 and int(refused.headers["retry-after"]) > 0
            assert prior.reference() in refused.text and "seconds" in refused.text
            assert len(h.asb.added) == 1 and len(h.asb.responses) == 1
        finish(h, thread, turn)
    else:
        finish(h, thread, turn)
    if case == "retired":
        prior.save(**(prior.data | dict(created_at=time.time() - 17 * 3600)))
        assert replay.status(h.home, h.asb)["retired"] == 1
        h.restart()
    response = h.post(RESPONSES, follow, headers)
    assert response.status_code == 200, response.text[:300]
    assert completed(response)["output_text"] == "new answer"
    assert len(h.asb.added) == 2 and len(h.asb.responses) == 1
    if case != "new_only":
        assert h.asb.added[-1]["thread"] == thread
    assert "next question" in h.asb.added[-1]["text"] and "CAPTURE-OK" not in h.asb.added[-1]["text"]
    # The replaced request gets its own answer back instead of a dead end. An expired one reads it only now.
    assert replay.Receipt(prior.path).data["state"] == ("retired" if case == "expired" else "complete")
    assert completed(h.post(RESPONSES, body, headers))["output_text"] == "recovered"
    assert len(h.asb.added) == 2 and len(h.asb.responses) == 1


@pytest.mark.parametrize("status", ["completed", "interrupted", "failed", "IN_PROGRESS", "unknown"])
def test_status_retires_only_proven_terminal_with_fence(h, monkeypatch, status):
    _, _, thread, turn = interrupt(h, monkeypatch)
    # The response body can arrive while the writer still cleans up its receipt lock.
    with h.server._drain:
        assert h.server._drain.wait_for(lambda: not h.server._connections, timeout=10)
    r = pending(h)
    r.save(**(r.data | dict(created_at=time.time() - 19 * 3600)))
    h.asb.listed_turns[thread] = [dict(id=turn, status=status)]
    with replay.claim(h.home, r.path.stem):
        assert replay.status(h.home, h.asb)["pending"]
    page = replay.status(h.home, h.asb)
    if status in ("IN_PROGRESS", "unknown"):
        assert page["pending"][0]["age_s"] >= 19 * 3600
        assert page["retired"] == 0
    else:
        assert page["retired"] == 1 and page["pending"] == []
        assert replay.status(h.home, h.asb)["retired"] == 0
        assert "prefix" not in replay.Receipt(r.path).data
        if status == "completed":
            # A finished turn leaves its answer for a repeat, so there is nothing to run again.
            with replay.claim(h.home, r.path.stem) as answer:
                assert answer.data["state"] == "complete" and answer.data["events"]
            return
        with pytest.raises(BridgeError), replay.claim(h.home, r.path.stem):
            pytest.fail("retired request may not run")


def test_lost_owner_cannot_overwrite_later_turn(h, monkeypatch):
    import threading

    from test_resilience import BODY, HEADERS

    from dot_bridge import provider_bridge

    monkeypatch.setattr(provider_bridge, "BINDING_LOCK_TIMEOUT_S", 0.15)
    entered, release = threading.Event(), threading.Event()
    handler = h.server.RequestHandlerClass
    outputs = handler._outputs

    def stall(self, ex, **options):
        if not entered.is_set():
            entered.set()
            # Commit the streaming response before stalling its producer.
            yield http_server.Out("keepalive")
            release.wait(12)
        yield from outputs(self, ex, **options)

    monkeypatch.setattr(handler, "_outputs", stall)
    h.asb.script = lambda *args: []
    try:
        with httpx.stream(
            "POST", h.base + RESPONSES, json=BODY, headers={"Authorization": f"Bearer {TOKEN}", **HEADERS}
        ) as r:
            assert r.status_code == 200 and entered.wait(2)
            thread, turn = h.asb.added[0]["thread"], h.asb.added[0]["turn"]
            follow = dict(
                BODY, input=[{"role": "user", "content": "question"}, {"role": "user", "content": "next question"}]
            )
            assert h.post(RESPONSES, follow, HEADERS).status_code == 429
        answer_new(h.asb)
        with monkeypatch.context() as m:
            m.setattr(h.asb, "list_turns", Mock(side_effect=TimeoutError()))
            refused = h.post(RESPONSES, follow, HEADERS)
            assert refused.status_code == 503 and "replay resolve" in refused.text and "seconds" in refused.text
            assert len(h.asb.added) == 1
        finish(h, thread, turn)
        result = h.post(RESPONSES, follow, HEADERS)
        assert result.status_code == 200, result.text[:300]
        assert completed(result)["output_text"] == "new answer"
        assert len(h.asb.added) == 2 and not h.asb.interrupts
    finally:
        release.set()
    h.log(4)
    assert h.post(RESPONSES, follow, HEADERS).content == result.content
    assert len(h.asb.added) == 2


@pytest.mark.parametrize("operator", [False, True])
def test_pooled_new_turn_after_proven_refusal(h, monkeypatch, operator):
    from test_fix21_k1_replay import denial
    from test_resilience import BODY

    setup_pool(h, monkeypatch)
    submit = Mock(side_effect=AsbRpcError("lost", status_code=504))
    hdr = {"thread-id": "interrupted", "Idempotency-Key": "original"}
    with monkeypatch.context() as m:
        m.setattr(h.asb, "add_user_message", submit)
        assert h.post(RESPONSES, BODY, hdr).status_code == 503
    prior = pending(h)
    assert submit.call_count == 1
    h.asb.listed_turns[submit.call_args.args[0]] = [denial(prior.data["client_message_id"])]
    if operator:
        assert replay.resolve(h.home, prior.reference(), h.asb)["cleared"]
    answer_new(h.asb)
    result = h.post(RESPONSES, dict(BODY, input="new work"), dict(hdr, **{"Idempotency-Key": "new"}))
    assert result.status_code == 200, result.text[:200]
    assert len(h.asb.added) == 1 and "new work" in h.asb.added[0]["text"]
    assert "question" not in h.asb.added[0]["text"]
    assert replay.Receipt(prior.path).data["phase"] == "not_admitted"


def test_pool_settlement_survives_expired_binding(h, monkeypatch):
    body, headers, thread, turn = interrupt(h, monkeypatch, pooled=True)
    r = pending(h)
    finish(h, thread, turn)
    assert replay.status(h.home, h.asb)["retired"] == 1
    store = h.server.bridge.state(h.dispatcher.profile_ctx, h.bundle).store
    store.forget(store.get(r.data["key"]))
    answer_new(h.asb)
    result = h.post(RESPONSES, new_question(body), headers)
    assert result.status_code == 200, result.text[:240]
    assert completed(result)["output_text"] == "new answer"
    assert len(h.asb.added) == 2 and len(h.asb.responses) == 1


def test_changed_request_id_is_not_a_new_tool_turn(h, monkeypatch):
    body, headers, thread, turn = interrupt(h, monkeypatch, pooled=True)
    finish(h, thread, turn)
    changed = {**headers, "Idempotency-Key": "changed-key"}
    response = h.post(RESPONSES, body, changed)
    assert response.status_code != 200
    assert len(h.asb.added) == len(h.asb.responses) == 1
    assert pending(h).data["phase"] == "tool_delivery"
    assert completed(h.post(RESPONSES, body, headers))["output_text"] == "recovered"
    assert len(h.asb.added) == len(h.asb.responses) == 1
