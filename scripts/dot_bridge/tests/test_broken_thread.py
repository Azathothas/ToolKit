# SPDX-License-Identifier: 0BSD
"""A thread at the service on which each turn fails does not end its conversation."""

import json

import pytest
from provider_harness import Harness, sse_events
from test_worker_plane import done, notif, tool_req

from dot_bridge import asb, provider_bridge as bridge
from dot_bridge.profiles import resolve_profile
from dot_bridge.errors import GRPC_NAMES

TOOLS = [{"type": "function", "name": "look", "parameters": {"type": "object", "properties": {}}}]
# Dot workers with a turn ID get their new thread from the receipt. All others need the count.
PLACES = [("dot", "thread"), ("other", "turn"), ("other", "thread")]


class Service:
    """Each turn on a broken thread ends with `error`. The others answer, after one tool call if `tool` is set."""

    def __init__(self, h):
        self.asb, self.broken, self.used, self.tool = h.asb, set(), [], False
        self.tool_history = ()
        self.error = {"message": "synthetic"}
        h.asb.add_user_message, h.asb.on_tool = self.add, self.answer

    def answer(self, thread, turn, *_):
        row = self.asb.listed_turns[thread][0]
        if thread in self.broken:
            row.update(status="TURN_STATUS_FAILED", error=self.error)
            return [notif("error", threadId=thread, turnId=turn, error=self.error, willRetry=False)]
        row.update(status="TURN_STATUS_COMPLETED", items=[{"agentMessage": {"text": "fine"}}])
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="fine"), done(thread, turn)]

    def add(self, thread, text, *, client_user_message_id=None, **_):
        turn = f"turn-{len(self.used) + 1}"
        self.used.append((thread, str(text)))
        self.asb.added.append(dict(thread=thread, turn=turn, text=text))
        row = dict(id=turn, clientUserMessageId=client_user_message_id, status="TURN_STATUS_IN_PROGRESS")
        self.asb.listed_turns.setdefault(thread, []).insert(0, row)
        wants_tool, self.tool = self.tool, False
        if self.tool_history and thread != self.threads()[0]:
            wants_tool = any(fragment not in text for fragment in self.tool_history)
        call = [tool_req(thread, turn, "call-1", "look", {})]
        for event in call if wants_tool else self.answer(thread, turn):
            self.asb.feed(thread).put(event)
        return {"turn": {"id": turn}, "admissionOutcome": asb.ADMISSION_STARTED}

    def threads(self):
        return [thread for thread, _ in self.used]


class Client:
    def __init__(self, h, identity):
        self.h, self.identity, self.items, self.turn = h, identity, [], 0

    def say(self, text="go on"):
        self.turn += 1
        self.items.append({"role": "user", "content": f"{text} {self.turn}"})
        return self

    def post(self, **body):
        headers = {"thread-id": "conversation", "session-id": "conversation"}
        if self.identity == "turn":
            headers["x-codex-turn-id"] = f"turn-id-{self.turn}"
        body = {"model": "gpt-6.3-astra", "input": self.items, "tools": TOOLS, "stream": True} | body
        reply = self.h.post("/v1/responses", body, headers)
        if reply.status_code != 200:
            return json.loads(reply.text)["error"]["code"]
        last = sse_events(reply.text)[-1]
        if last["type"] != "response.completed":
            return last["response"]["error"]["code"]
        self.items += last["response"]["output"]
        self.last = last["response"]
        return "ok"


@pytest.fixture
def place(request, tmp_path):
    route, identity = request.param
    other = dict(force_plane="subagent", allow_codex_credits=True) if route == "other" else {}
    h = Harness(tmp_path, fallback_plane="none", **other)
    h.service = Service(h)
    client = Client(h, identity).say()
    assert client.post() == "ok"
    h.service.broken.add(h.service.threads()[0])
    yield h, client
    h.stop()


everywhere = pytest.mark.parametrize("place", PLACES, indirect=True, ids="-".join)


@everywhere
@pytest.mark.parametrize("code", [None, "INTERNAL"])
def test_repeats_of_a_request_leave_a_broken_thread(place, code, caplog):
    """Without this, the same request fails again on the same thread for as long as somebody repeats it."""
    h, client = place
    h.service.error = {"message": "synthetic"} | ({"code": code} if code else {})
    assert code is None or code in GRPC_NAMES
    client.say()
    assert [client.post() for _ in range(3)] == ["asb_rpc_error", "asb_rpc_error", "ok"]
    old, new = h.service.threads()[0], h.service.threads()[-1]
    assert h.service.threads() == [old, old, old, new] and new != old
    assert "go on 1" in h.service.used[-1][1] and "go on 2" in h.service.used[-1][1]
    assert sum(r.getMessage().startswith("thread_restarted") for r in caplog.records) == 1
    # The conversation stays on its new thread.
    assert client.say().post() == "ok" and h.service.threads()[-1] == new


@everywhere
def test_new_messages_leave_a_broken_thread(place):
    h, client = place
    assert [client.say().post() for _ in range(4)] == ["asb_rpc_error", "asb_rpc_error", "ok", "ok"]
    assert len(set(h.service.threads())) == 2


@pytest.mark.parametrize("place", [("dot", "turn")], indirect=True, ids="-".join)
def test_new_messages_with_a_turn_id_leave_a_broken_thread(place):
    """Each message gets one try. The receipt of the earlier one does not help it."""
    h, client = place
    assert [client.say().post() for _ in range(4)] == ["asb_rpc_error", "asb_rpc_error", "ok", "ok"]
    assert len(set(h.service.threads())) == 2


@everywhere
def test_a_request_gets_one_new_thread_only(place):
    """The new thread fails as well: then the thread is not the reason. A later message may try again."""
    h, client = place
    h.service.broken = type("All", (), {"__contains__": lambda *_: True})()
    client.say()
    assert {client.post() for _ in range(6)} == {"asb_rpc_error"} and len(set(h.service.threads())) == 2
    h.service.broken = set(h.service.threads())
    assert client.say().post() == "ok" and len(set(h.service.threads())) == 3


@everywhere
def test_a_tool_step_is_not_repeated_on_the_new_thread(place):
    """The turn fails after the client ran the tool. The new thread gets the call with its result."""
    h, client = place
    first = h.service.threads()[0]
    h.service.broken.clear()
    h.service.tool = True
    assert client.say().post() == "ok"
    (call,) = [i for i in client.items if i.get("type") == "function_call"]
    client.items.append(dict(type="function_call_output", call_id=call["call_id"], output="seen once"))
    h.service.tool_history = (
        f"[tool call look (call {call['call_id']})]",
        f"[tool result (call {call['call_id']})]\nseen once",
    )
    h.service.broken.add(first)
    assert [client.post() for _ in range(3)] == ["asb_rpc_error", "asb_rpc_error", "ok"]
    text = h.service.used[-1][1]
    assert h.service.threads()[-1] != first and "seen once" in text and call["call_id"] in text
    assert len([i for i in client.items if i.get("type") == "function_call"]) == 1


@everywhere
def test_single_failures_keep_the_thread(place):
    h, client = place
    first = h.service.threads()[0]
    for _ in range(3):
        h.service.broken = {first}
        client.say()
        assert client.post() == "asb_rpc_error"
        h.service.broken = set()
        assert client.post() == "ok"
    assert set(h.service.threads()) == {first}


@everywhere
@pytest.mark.parametrize("reason", ["final", "no history"])
def test_failures_that_a_new_thread_cannot_help_keep_the_thread(place, reason):
    """The service refuses the content, or the request does not carry the history that a new thread needs."""
    h, client = place
    extra = {}
    if reason == "final":
        h.service.error = {"message": "synthetic", "codexErrorInfo": "contextWindowExceeded"}
        client.say()
    else:
        h.service.broken.clear()
        client.items = [{"role": "user", "content": "short"}]
        assert client.post(store=True) == "ok"
        h.service.broken = set(h.service.threads())
        extra, client.items = dict(previous_response_id=client.last["id"]), [{"role": "user", "content": "more"}]
    before = len(set(h.service.threads()))
    submissions = len(h.service.used)
    errors = [client.post(**extra) for _ in range(4)]
    if reason == "final":
        assert errors == ["asb_rpc_error"] * 4
        assert len(h.service.used) == submissions + 4
    else:
        assert errors == ["asb_rpc_error", "validation_error", "validation_error", "validation_error"]
        assert len(h.service.used) == submissions + 1
    assert len(set(h.service.threads())) == before


@pytest.fixture
def worker(tmp_path):
    from test_worker_plane import FakeAsb, FakeBackend, make_pool
    from types import SimpleNamespace

    transport = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), transport, source_originators=("orbit_cca", "orbit_cca_web"))
    owner = bridge.WorkerBridge(lambda *_: pool, janitor=False)
    service = Service(SimpleNamespace(asb=transport))
    profile = resolve_profile(codex_home=tmp_path)

    def start(items=("first",), **kw):
        req = bridge.parse_request(
            {"input": list(items), "model": "test", **kw},
            {"thread-id": "test"},
            wire="responses",
            defaults=bridge.RequestDefaults(),
        )
        return owner.open(profile, None, req, principal_id="p", plane="worker")

    try:
        yield start, service, owner
    finally:
        owner.close()


def test_retry_binding_save_counts_one_failed_turn(worker, monkeypatch):
    start, service, _ = worker
    service.broken = type("All", (), {"__contains__": lambda *_: True})()
    ex = start()
    ex.handle.wait(2)
    assert ex.handle.status == "failed"
    store = ex.state.store
    save = store.save

    def fail_once(*args, **kw):
        monkeypatch.setattr(store, "save", save)
        raise OSError("save failed")

    monkeypatch.setattr(store, "save", fail_once)
    with pytest.raises(OSError):
        ex.commit()
    ex.close()
    assert ex.binding.failed == 1


def test_pool_replacement_starts_its_own_failure_count(worker):
    start, service, _ = worker
    service.broken = type("All", (), {"__contains__": lambda *_: True})()
    ex = start()
    ex.handle.wait(2)
    ex.close()
    ex.state.pool.release(ex.binding.key)
    replacement = start(("first", "next"))
    replacement.handle.wait(2)
    replacement.close()
    assert replacement.session.thread_id != ex.session.thread_id
    assert replacement.binding.failed == 1


def test_switch_from_managed_history_after_failures(worker):
    start, _, _ = worker
    ex = start()
    ex.handle.wait(2)
    ex.close()
    ex.binding.environment = "managed"
    ex.binding.failed = 2
    next_turn = start(("first", "next"))
    next_turn.handle.wait(2)
    next_turn.close()
    assert next_turn.handle.status == "completed"


def test_unconfirmed_pause_does_not_trigger_thread_replacement(worker):
    start, _, _ = worker
    ex = start()
    ex.handle.wait(2)
    ex.close()
    ex.binding.failed = 2
    ex.binding.paused = {"turn_id": ex.handle.turn_id, "calls": {"call": "request"}}
    following = start(("first", "next"))
    following.handle.wait(2)
    following.close()
    assert following.session.thread_id == ex.session.thread_id


def test_restart_requires_all_completed_tool_results(worker):
    start, _, _ = worker
    first = start()
    first.handle.wait(2)
    first.close()
    binding = first.binding
    binding.calls = {"a": "r1", "b": "r2"}
    call = {"type": "function_call", "name": "look", "arguments": "{}", "call_id": "a"}
    output = {"type": "function_call_output", "output": "ok", "call_id": "a"}
    _, proofs = bridge.WorkerBridge._pause_results(binding, [call, output], [])
    assert proofs["b"] == ""
    binding.remember_answers(proofs)
    binding.calls.clear()
    binding.failed = 2
    following = start(("first", call, output))
    following.handle.wait(2)
    following.close()
    assert following.session.thread_id == first.session.thread_id


def test_binding_reload_preserves_failure_and_restart_budget(worker):
    start, service, _ = worker
    service.broken = type("All", (), {"__contains__": lambda *_: True})()
    first = start()
    first.binding.restarted = list(first.binding.prefix)
    first.handle.wait(2)
    first.close()
    restored = bridge.Binding.from_record(first.binding.key, first.binding.to_record())
    assert restored.failed == 1
    assert restored.restarted == first.binding.prefix
    assert restored.last_counted_turn == first.binding.last_counted_turn


def test_reader_error_without_terminal_service_evidence(worker):
    start, service, _ = worker
    ex = start()
    ex.handle.wait(2)
    ex.close()
    handle = ex.handle
    row = service.asb.listed_turns[ex.session.thread_id][0]
    row["status"] = "TURN_STATUS_IN_PROGRESS"
    handle._driver._status = "failed"
    handle._driver.error_code = "asb_rpc_error"
    handle._driver.upstream_error = asb.AsbRpcError("reader lost", method=asb.RPC_METHODS["ATTACH"])
    assert not bridge._ended_with_error(handle)


@pytest.mark.parametrize("place", [("dot", "turn")], indirect=True)
def test_active_receipt_on_replacement_cannot_buy_another_thread(place):
    h, client = place
    h.service.broken = type("All", (), {"__contains__": lambda *_: True})()
    assert [client.say().post() for _ in range(3)] == ["asb_rpc_error"] * 3
    assert len(set(h.service.threads())) == 2
    assert client.post() == "asb_rpc_error"
    assert len(set(h.service.threads())) == 2


def test_failed_replacement_acquisition_does_not_log_a_restart(worker, monkeypatch, caplog):
    start, _, _ = worker
    ex = start()
    ex.handle.wait(2)
    ex.close()
    ex.binding.failed = 2

    def unavailable(*_, **__):
        raise bridge.BridgeError("capacity", code="busy")

    monkeypatch.setattr(ex.state.pool, "acquire", unavailable)
    with pytest.raises(bridge.BridgeError, match="capacity"):
        start(("first", "next"))
    assert not any(record.getMessage().startswith("thread_restarted") for record in caplog.records)


def test_stale_receipt_preserves_newer_tool_pause(worker, tmp_path):
    start, service, owner = worker
    earlier = start(tools=TOOLS)
    earlier.handle.wait(2)
    earlier.close()

    service.tool = True
    current = start(tools=TOOLS, instructions="New instructions")
    list(current.stream(1))
    current.close()
    binding = current.binding
    assert current.session is earlier.session and binding.paused["turn_id"] == current.handle.turn_id
    calls = dict(binding.calls)
    assert calls
    receipt = earlier.req.receipt = bridge.replay.Receipt(tmp_path / "stale.json")
    receipt.save(
        state="submitting",
        phase="admitted",
        key=binding.key,
        **current.session.binding(),
        turn_id=earlier.handle.turn_id,
        previous_prefix=binding.prefix,
        prefix=binding.prefix,
        response_id=earlier.response_id,
    )
    with pytest.raises(bridge.BridgeError):
        owner.open(resolve_profile(codex_home=tmp_path), None, earlier.req, principal_id="p", plane="worker")
    assert binding.calls == calls and binding.paused["turn_id"] == current.handle.turn_id


def test_restart_checks_legacy_tool_result_against_saved_prefix():
    call = {"type": "function_call", "call_id": "c", "name": "look", "arguments": "{}"}
    result = {"type": "function_call_output", "call_id": "c", "output": "completed"}
    original = bridge.Binding("key", "header", "scope", prefix=[bridge.item_hash(call), bridge.item_hash(result)])
    record = original.to_record()
    del record["answer_proofs"]
    record["emitted_calls"] = {"c": {"name": "look"}}
    restored = bridge.Binding.from_record("key", record)
    assert restored.can_replay_answers([call, result])
    assert not restored.can_replay_answers([call, result | {"output": "changed"}])
    assert not restored.can_replay_answers([result])


@pytest.mark.parametrize("operation", ["interrupt_turn", "list_turns"])
def test_refusal_stops_thread_recovery(operation):
    from unittest.mock import Mock

    from dot_bridge.errors import PolicyRefusal
    from dot_bridge.provider_bridge import WorkerBridge
    from dot_bridge.upstream import request_deadline

    state = Mock()
    rpc = getattr(state.pool.asb, operation)
    rpc.side_effect = PolicyRefusal("service reason")
    binding = Mock(paused={}, worker_key="worker")
    binding.live_handle.return_value = None
    with pytest.raises(PolicyRefusal, match="service reason"):
        if operation == "interrupt_turn":
            WorkerBridge._drop_turn(None, state, binding, over=False, thread="thread")
        else:
            WorkerBridge._thread_gone(state.pool.asb, "thread", request_deadline)
    rpc.assert_called_once()
    state.store.save.assert_not_called()
