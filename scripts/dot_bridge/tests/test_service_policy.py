# SPDX-License-Identifier: 0BSD
import pytest

from test_round3_core import dispatcher as dispatcher

from dot_bridge import asb
from dot_bridge.errors import BridgeError


@pytest.mark.parametrize(
    "error",
    [
        {"code": "cyber_policy"},
        {"codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_CYBER_POLICY"}},
        {"code": "UNKNOWN", "codex_error_info": "cyberpolicy"},
        {"code": "content_policy_violation"},
    ],
)
def test_service_refusal_stops_rpc_retries(error):
    calls = []

    def service():
        calls.append(1)
        raise asb._unwrap_asb_error("AddUserMessage", 503, {"error": {**error, "message": "service reason"}})

    with pytest.raises(BridgeError) as caught:
        asb.retry_rpc(service)
    assert len(calls) == 1
    assert caught.value.code == "cyber_policy"
    assert "service reason" in str(caught.value)


@pytest.mark.parametrize("keyed", [False, True])
def test_refused_history_is_never_rebuilt(tmp_path, keyed):
    from provider_harness import Harness
    from test_worker_plane import notif

    h = Harness(tmp_path)
    h.asb.script = lambda t, u, _: [
        notif("error", threadId=t, turnId=u, willRetry=False, error={"code": "cyber_policy"})
    ]
    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.dot_limits import snapshot

    h.bundle.ledger = AnalyticsLedger(h.home)
    headers = {"thread-id": "same", **({"idempotency-key": "same"} if keyed else {})}
    try:
        for attempt in range(4):
            if attempt == 2:
                h.restart()
            h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "question"}, headers)
        assert len(h.asb.added) == 1
        assert snapshot(h.home)["policy_refusals"]["count"] == 1
    finally:
        h.stop()


@pytest.mark.parametrize("route", ["responses", "messages", "chat/completions"])
@pytest.mark.parametrize("late", [False, True])
def test_wire_refusal(tmp_path, route, late):
    import json
    from provider_harness import Harness
    from test_worker_plane import notif

    h = Harness(tmp_path, confirm_wait_seconds=0, fallback_plane="room")

    def script(t, u, _):
        before = [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="started")] if late else []
        return [
            *before,
            notif(
                "error",
                threadId=t,
                turnId=u,
                error={"code": "cyber_policy", "message": "service reason"},
                willRetry=False,
            ),
        ]

    h.asb.script = script
    try:
        body = (
            {"input": "question"}
            if route == "responses"
            else {"messages": [{"role": "user", "content": "question"}], "max_tokens": 64}
        )
        r = h.post("/v1/" + route, dict(body, model="gpt-6.2-sol", stream=True), {"anthropic-version": "2023-06-01"})
        assert len(h.asb.added) == 1
        h.bundle.delegates.delegate.assert_not_called()
        if late:
            assert r.status_code == 200
            final = json.loads([s[6:] for s in r.text.splitlines() if s.startswith("data: ")][-1])
            error = final.get("response", final)["error"]
            assert error["code"] == "invalid_prompt" and error["reason"] == "cyber_policy"
        else:
            assert r.status_code == 400 and r.headers["x-should-retry"] == "false"
            error = r.json()["error"]
            assert error["code"] == "cyber_policy"
        assert error["retryable"] is False and "service reason" in error["message"]
    finally:
        h.stop()


def test_batch_with_refused_assignment_keeps_service_reason(dispatcher, tmp_path, monkeypatch):
    import test_default_model as models
    from test_fix_f import tool, finish_batch

    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.dot_limits import snapshot

    d, bundle = dispatcher
    bundle.ledger = AnalyticsLedger(tmp_path / "home")
    monkeypatch.setattr(models, "ERROR", {"code": "cyber_policy", "message": "service reason"})
    sent = models.account(d, bundle, tmp_path / "home", models.MODEL)
    assignments = [
        dict(name="one", prompt="first", model=models.MODEL),
        dict(name="two", prompt="second", model=models.SAME_CLASS),
    ]
    tool(d, "spawn", name="team", assignments=assignments)
    finish_batch(d, "team")
    for name in ("team", "one"):
        page = tool(d, "result", name=name, turn=1)["structuredContent"]
        assert page["outcome"] == "refused" and page["retry_safe"] is False
        assert "service reason" in page["error"] and not page.get("next_call")
    assert snapshot(tmp_path / "home")["policy_refusals"]["count"] == 1
    assert sorted(sent()) == sorted([models.MODEL, models.SAME_CLASS])


@pytest.mark.parametrize("action", ["spawn", "send"])
def test_agent_policy_ends_without_alternative(dispatcher, tmp_path, monkeypatch, action):
    import test_default_model as models
    from test_fix_f import tool, finish_batch

    d, bundle = dispatcher
    monkeypatch.setattr(models, "ERROR", {"code": "cyber_policy", "message": "service reason"})
    if action == "send":
        tool(d, "spawn", name="job", prompt="setup")
        finish_batch(d, "job")
    submitted = models.account(d, bundle, tmp_path / "home", models.MODEL)
    before = len(submitted())
    tool(d, action, name="job", **({"prompt": "question"} if action == "spawn" else {"message": "question"}))
    turn = 1 if action == "spawn" else 2
    finish_batch(d, "job", turn)
    page = tool(d, "result", name="job", turn=turn)["structuredContent"]
    assert len(submitted()) == before + 1
    assert page["error_code"] == "cyber_policy" and page["outcome"] == "refused", page
    assert page["retry_safe"] is False and not page.get("next_call")
    assert "service reason" in page["error"], page["error"]
    row = d.team._load(d.team._path("job"))
    accepted = bundle.asb.added[-1]
    evidence = {"job": {"thread_id": accepted["thread"], "turn_id": accepted["turn"]}}
    recovered = d.team._recover_turn(row, turn, {"submission_evidence": evidence}, ["job"])
    assert recovered["error_code"] == "cyber_policy" and "service reason" in recovered["error"]
    assert len(submitted()) == before + 1


@pytest.mark.parametrize("route", ["responses", "messages", "chat/completions"])
@pytest.mark.parametrize("late", [False, True])
def test_room_refusal(tmp_path, route, late, monkeypatch):
    import json
    import threading

    import httpx
    from dot_bridge.delegate import public_error
    from dot_bridge.errors import PolicyRefusal
    from test_room_transport import _backend
    from provider_harness import Harness

    h = Harness(tmp_path, force_plane="room", sse_keepalive_seconds=0.05 if late else 5)
    opened = threading.Event()
    start = h.server.RequestHandlerClass._start_sse

    def open_stream(handler, headers):
        start(handler, headers)
        opened.set()

    monkeypatch.setattr(h.server.RequestHandlerClass, "_start_sse", open_stream)
    requests = []

    def service(request):
        requests.append(request.method)
        if late:
            assert opened.wait(3)
        return httpx.Response(503, json={"error": {"code": "cyberpolicy", "message": "service reason"}})

    backend = _backend(tmp_path, service, room_prepare=False)

    def delegate(prompt, **kwargs):
        with pytest.raises(PolicyRefusal) as caught:
            backend.send_message(prompt)
        code, message = public_error(caught.value)
        return dict(status="failed", error_code=code, error=message)

    try:
        h.bundle.delegates.delegate.side_effect = delegate
        body = (
            {"input": "question"}
            if route == "responses"
            else {"messages": [{"role": "user", "content": "question"}], "max_tokens": 64}
        )
        r = h.post("/v1/" + route, dict(body, model="dot:primary", stream=True), {"anthropic-version": "2023-06-01"})
        h.bundle.delegates.delegate.assert_called_once()
        assert requests == ["POST"]
        if late:
            assert r.status_code == 200
            event = json.loads([line[6:] for line in r.text.splitlines() if line.startswith("data: ")][-1])
            error = event.get("response", event)["error"]
            assert error["code"] == "invalid_prompt" and error["reason"] == "cyber_policy"
        else:
            assert r.status_code == 400
            error = r.json()["error"]
            assert error["code"] == "cyber_policy"
        assert error["retryable"] is False and "service reason" in error["message"]
        assert error["message"].count(PolicyRefusal.message) == 1
    finally:
        h.stop()


@pytest.mark.parametrize("keyed", [False, True])
def test_tool_delivery_policy_never_becomes_turn_lost(tmp_path, keyed):
    from provider_harness import Harness
    from test_broken_thread import Service, Client

    h = Harness(tmp_path)
    try:
        service = Service(h)
        service.tool = True
        client = Client(h, "turn" if keyed else "thread").say()
        assert client.post() == "ok"
        call = next(i for i in client.items if i.get("type") == "function_call")
        client.items.append(dict(type="function_call_output", call_id=call["call_id"], output="ok"))
        sent = []

        def refuse(*args, **kw):
            sent.append(1)
            raise asb._unwrap_asb_error("RespondServerRequest", 400, {"code": "cyber_policy"})

        h.asb.respond_server_request = refuse
        for _ in range(3):
            assert client.post() == "cyber_policy"
        assert sent == [1] and len(service.used) == 1
    finally:
        h.stop()


def test_distinct_threads_receive_the_service_decision(tmp_path):
    from provider_harness import Harness
    from test_worker_plane import notif

    h = Harness(tmp_path)
    h.asb.script = lambda t, u, _: [
        notif("error", threadId=t, turnId=u, willRetry=False, error={"code": "cyberpolicy"})
    ]
    try:
        for name in ("first", "second"):
            r = h.post("/v1/responses", {"model": "gpt-6.2-sol", "input": name}, {"thread-id": name})
            message = r.json()["error"]["message"]
            assert r.status_code == 400
            assert (
                message
                == "The service declined this request under its rules. You can ask for help with a different task."
            )
        assert len(h.asb.added) == len({r["thread"] for r in h.asb.added}) == 2
    finally:
        h.stop()


def test_new_thread_replays_the_service_decision(tmp_path):
    from provider_harness import Harness
    from test_worker_plane import notif

    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.dot_limits import snapshot

    h = Harness(tmp_path)
    h.bundle.ledger = AnalyticsLedger(h.home)
    h.asb.script = lambda t, u, _: [
        notif("error", threadId=t, turnId=u, willRetry=False, error={"code": "cyberpolicy"})
    ]
    try:
        for name in ("first", "second"):
            if name == "second":
                h.restart()
            headers = {"thread-id": name}
            if name == "second":
                headers["x-stainless-retry-count"] = "1"
            model = "gpt-6.2-sol" if name == "first" else "gpt-6.3-astra"
            r = h.post("/v1/responses", {"model": model, "input": "same history"}, headers)
            message = r.json()["error"]["message"]
            assert r.status_code == 400
            assert (
                message
                == "The service declined this request under its rules. You can ask for help with a different task."
            )
        assert len(h.asb.added) == 1
        assert snapshot(h.home)["policy_refusals"]["count"] == 1
    finally:
        h.stop()


def test_only_service_error_codes_can_refuse():
    cause = asb._unwrap_asb_error("Attach", None, {"message": "cyber_policy", "code": "UNKNOWN"})
    assert cause.code != "cyber_policy"


def test_marker_pressure_and_expiry(tmp_path, monkeypatch):
    import os
    import time
    from types import SimpleNamespace
    from dot_bridge import hedge

    def history(text):
        req = SimpleNamespace(
            items=[text], instructions="", tools=[], tool_note=None, conv_id=None, previous_response_id=None
        )
        return hedge.RefusalHistory(tmp_path, "caller", req, {})

    first = history("first")
    first.remember()
    monkeypatch.setattr("dot_bridge.refusal_markers.MARKER_LIMIT", 4)
    for i in range(10):
        history(str(i)).remember()
    markers = list(first.root.iterdir())
    assert sum(len(p.name) == 64 for p in markers) <= 4
    assert first.known()
    with pytest.raises(BridgeError):
        history("first").check_request()
    old = time.time() - 8 * 86400
    for path in markers:
        os.utime(path, (old, old))
    history("fresh").remember()
    assert not first.known()
    first.check_request()
    assert len(list(first.root.iterdir())) == 1


def test_adopter_replays_refused_key_after_owner_exit(dispatcher, tmp_path, monkeypatch):
    import copy
    import test_default_model as models
    from test_fix22_g3 import exit_at
    from test_fix_f import tool, finish_batch, server
    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.dot_limits import snapshot

    d, bundle = dispatcher
    home = tmp_path / "home"
    bundle.ledger = AnalyticsLedger(home)
    monkeypatch.setattr(models, "ERROR", {"code": "cyber_policy", "message": "service reason"})
    sent = models.account(d, bundle, home, models.MODEL)
    save = d.team._save
    admitted = []

    def checkpoint(row):
        save(row)
        if not admitted and row.get("submissions", {}).get("1", {}).get("job", {}).get("turn_id"):
            admitted.append(copy.deepcopy(row))

    monkeypatch.setattr(d.team, "_save", checkpoint)
    args = dict(name="job", prompt="question", request_key="original")
    tool(d, "spawn", **args)
    finish_batch(d, "job")
    assert len(sent()) == 1
    exit_at(d, admitted[0])
    adopter = server(tmp_path, bundle, allow_codex=False, result_root=tmp_path)
    try:
        assert not tool(adopter, "adopt", name="job")["isError"]
        tool(adopter, "spawn", **args)
        page = tool(adopter, "result", name="job", turn=1)["structuredContent"]
        assert page["error_code"] == "cyber_policy" and page["retry_safe"] is False
        assert len(sent()) == 1
        assert snapshot(home)["policy_refusals"]["count"] == 1
    finally:
        adopter.close()


@pytest.mark.parametrize("fault", [ConnectionError("lost connection"), asb.AsbRpcError("busy", status_code=503)])
def test_transient_rpc_is_still_retried(fault, monkeypatch):
    from unittest.mock import Mock

    service = Mock(side_effect=[fault, "accepted"])
    monkeypatch.setattr(asb, "backoff", lambda *_: 0)
    assert asb.retry_rpc(service) == "accepted"
    assert service.call_count == 2


def test_restart_prunes_old_markers_without_another_refusal(tmp_path):
    import os
    import time
    from provider_harness import Harness

    h = Harness(tmp_path)
    try:
        root = h.home / ".dot_bridge" / "hedge-refusals"
        root.mkdir(parents=True, exist_ok=True)
        old, recent = root / ("1" * 64), root / ("2" * 64)
        old.touch()
        recent.touch()
        stamp = time.time() - 8 * 86400
        os.utime(old, (stamp, stamp))
        h.restart()
        assert not old.exists() and recent.exists()
    finally:
        h.stop()


def test_legacy_refusal_marker_stops_a_new_thread(tmp_path):
    import json
    from dot_bridge import hedge
    from dot_bridge.provider_bridge import item_hash

    from types import SimpleNamespace

    request = SimpleNamespace(
        items=["same history"], instructions="", tools=[], tool_note=None, conv_id="new", previous_response_id=None
    )
    history = hedge.RefusalHistory(tmp_path, "caller", request, {})
    legacy = hedge._digest("hedge-refusal", json.dumps(["caller", "request", [item_hash("same history")]]))
    history.root.mkdir(parents=True)
    (history.root / legacy).touch()
    with pytest.raises(BridgeError, match="prior decision"):
        history.check_request()


def test_cold_catalog_refusal_stops_generation_and_replay(tmp_path):
    from provider_harness import Harness
    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.dot_limits import snapshot
    from dot_bridge.errors import PolicyRefusal

    h = Harness(tmp_path)
    h.bundle.ledger = AnalyticsLedger(h.home)
    catalog = h.bundle.backend.get_wham_models
    catalog.side_effect = PolicyRefusal("catalog reason")
    try:
        body = dict(model="gpt-6.3-astra", input="question")
        for _ in range(2):
            response = h.post("/v1/responses", body)
            assert response.status_code == 400
            assert response.json()["error"]["code"] == "cyber_policy"
        catalog.assert_called_once()
        assert not h.asb.added
        assert snapshot(h.home)["policy_refusals"]["count"] == 1
    finally:
        h.stop()


def test_keyed_retry_waiting_for_catalog_refusal(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from provider_harness import Harness
    from dot_bridge import replay
    from dot_bridge.errors import PolicyRefusal

    h = Harness(tmp_path)
    fetching, retry_arrived = Event(), Event()
    claim = replay.claim_after_same_request

    def observe_claim(*args, **options):
        if fetching.is_set():
            retry_arrived.set()
        return claim(*args, **options)

    def refuse(**kwargs):
        fetching.set()
        assert retry_arrived.wait(5)
        raise PolicyRefusal("catalog reason")

    monkeypatch.setattr(replay, "claim_after_same_request", observe_claim)
    catalog = h.bundle.backend.get_wham_models
    catalog.side_effect = refuse
    args = ("/v1/responses", dict(model="gpt-6.3-astra", input="question"), {"idempotency-key": "original"})
    try:
        with ThreadPoolExecutor(2) as clients:
            original = clients.submit(h.post, *args)
            assert fetching.wait(5)
            retry = clients.submit(h.post, *args)
            for pending in (original, retry):
                response = pending.result(10)
                assert response.status_code == 400 and response.json()["error"]["code"] == "cyber_policy"
        catalog.assert_called_once()
        assert not h.asb.added
    finally:
        h.stop()


@pytest.mark.parametrize("picker_first", [False, True])
def test_concurrent_token_counts_share_one_refused_catalog_check(tmp_path, monkeypatch, picker_first):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from provider_harness import Harness
    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.dot_limits import snapshot
    from dot_bridge.errors import PolicyRefusal

    h = Harness(tmp_path)
    h.bundle.ledger = AnalyticsLedger(h.home)
    fetching, joined = Event(), Event()
    catalog = h.bundle.backend.get_wham_models

    def refuse(**kwargs):
        fetching.set()
        assert joined.wait(5)
        raise PolicyRefusal("catalog reason")

    def count(text):
        return h.post(
            "/v1/messages/count_tokens",
            dict(model="gpt-6.3-astra", messages=[dict(role="user", content=text)]),
            {"anthropic-version": "2023-06-01"},
        )

    catalog.side_effect = refuse
    try:
        with ThreadPoolExecutor(2) as clients:
            first = clients.submit(h.get, "/v1/codex/models") if picker_first else clients.submit(count, "first")
            assert fetching.wait(5)
            flight = next(iter(h.server.state.catalog._inflight.values()))
            wait = flight.wait

            def wait_for_catalog(timeout):
                joined.set()
                return wait(timeout)

            monkeypatch.setattr(flight, "wait", wait_for_catalog)
            second = clients.submit(count, "second")
            for pending in (first, second):
                reply = pending.result(10)
                assert reply.status_code == 400 and "catalog reason" in reply.json()["error"]["message"]
        h.restart()
        for text in ("second",) if picker_first else ("first", "second"):
            assert count(text).json()["error"]["code"] == "cyber_policy"
        catalog.assert_called_once()
        assert not h.asb.added
        assert snapshot(h.home)["policy_refusals"]["count"] == 1
    finally:
        h.stop()
