# SPDX-License-Identifier: 0BSD
"""Failure injection at worker acquisition, admission, execution and recovery boundaries."""

import json
import threading
import time
from unittest.mock import Mock

import pytest
from test_acquisition_diagnostics import workers as workers
from test_cloud_review import client as client
from test_fix_f import tool, wait_ready
from test_worker_plane import notif
from test_zero_setup import managed as managed

from dot_bridge.analytics import diagnosis
from dot_bridge.container_lock import ContainerLock
from dot_bridge.errors import AsbRpcError, CloudEnvBusyError
from dot_bridge.log_review import review


def result(d, name, turn=None):
    args = {"turn": turn} if turn else {}
    return tool(d, "result", name=name, **args)["structuredContent"]


def test_no_replay_after_managed_command(client, managed, monkeypatch):
    monkeypatch.setattr(ContainerLock, "note_refused", lambda self: 0.01)

    def execute(thread, turn, text):
        return [
            notif(
                "itemCompleted",
                threadId=thread,
                turnId=turn,
                item={"commandExecution": {"command": "build", "exitCode": 0, "status": "completed"}},
            ),
            notif(
                "turnCompleted",
                threadId=thread,
                turn={"id": turn, "status": "TURN_STATUS_FAILED", "error": {"message": "caas_session_limit_reached"}},
            ),
        ]

    managed.asb.script = execute
    tool(client, "spawn", name="work", prompt="run", environment="managed")
    page = wait_ready(client, ["work"])[0]
    assert page["remote_turn_created"] and not page["retry_safe"]
    assert len(managed.asb.added) == 1 and page["attempts"] == 1


def test_managed_busy_before_admission_retains_attempts(client, managed, monkeypatch):
    monkeypatch.setattr(ContainerLock, "note_refused", lambda self: 0.01)
    original = managed.asb.add_user_message
    calls = 0

    def start(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise CloudEnvBusyError("session limit reached", status_code=429, retry_after=0.01)
        return original(*args, **kwargs)

    managed.asb.add_user_message = start
    tool(client, "spawn", name="work", prompt="run", environment="managed")
    page = wait_ready(client, ["work"])[0]
    assert page["status"] == "completed" and calls == 3
    assert page["attempts"] == 3 and len(page["prior_attempts"]) == 2
    assert all(r["remote_archive"] == "confirmed" for r in page["prior_attempts"])


def test_external_environment_deadline_is_ambiguous(workers):
    d, asb, _ = workers
    fork = asb.fork_thread

    def lost(*args, **kwargs):
        response = fork(*args, **kwargs)
        if len(asb.forks) == 1:
            raise AsbRpcError("deadline exceeded waiting on external environment", status_code=200, rpc_code=4)
        return response

    asb.fork_thread = lost
    tool(d, "spawn", name="work", prompt="test")
    page = wait_ready(d, ["work"])[0]
    assert len(asb.forks) == 1 and not asb.added
    assert page["remote_thread_created"] is None and not page["retry_safe"]


def pool_of(d):
    return d.team._worker_pool(d.team.clients())


@pytest.mark.parametrize("method", ["AddUserMessage", None])
def test_seed_lost_admission_failed_archive_stops_room(workers, method):
    d, asb, _ = workers
    pool = pool_of(d)
    pool.fork_seed = "auto"
    pool.backend.threads = []
    pool.backend.send_message = Mock(return_value={})
    asb.run_turn = Mock(side_effect=AsbRpcError("reply lost", method=method, status_code=504))
    asb.archive_thread = Mock(side_effect=AsbRpcError("archive lost", status_code=504))
    tool(d, "spawn", name="work", prompt="test")
    page = wait_ready(d, ["work"])[0]
    assert pool.backend.send_message.call_count == 0 and asb.run_turn.call_count == 1
    assert page["remote_archive"] == "failed" and not page["retry_safe"]
    assert page["remote_thread_created"] and page["remote_turn_created"] is None
    row = d.team._load(d.team._path("work"))
    assert row["workers"]["work"]["thread_hash"]


@pytest.mark.parametrize("message", ["out of credits", "unsupported app-server method"])
def test_prewarm_wording_alone_is_not_rejection(workers, message):
    from dot_bridge.asb import _unwrap_asb_error

    d, asb, _ = workers
    pool_of(d).strategies = ("prewarm_orbit", "fork")
    asb.prewarm = Mock(side_effect=_unwrap_asb_error("Prewarm", 200, {"message": message}))
    tool(d, "spawn", name="work", prompt="test")
    page = wait_ready(d, ["work"])[0]
    assert not asb.forks and not asb.added
    assert page["remote_archive"] == page["submission"] == "unknown"


def test_prewarm_lost_reply_stops_strategy_chain(workers):
    d, asb, _ = workers
    pool = pool_of(d)
    pool.strategies = ("prewarm_orbit", "fork")
    asb.prewarm = Mock(side_effect=AsbRpcError("lost prewarm", status_code=504))
    tool(d, "spawn", name="work", prompt="test")
    page = wait_ready(d, ["work"])[0]
    assert not asb.forks and not asb.added
    assert page["remote_archive"] == "unknown" and not page["retry_safe"]


def test_slow_empty_discovery_cannot_submit_to_coordinator(workers, monkeypatch):
    monkeypatch.setattr("dot_bridge.agent_spec.SPAWN_TIMEOUT_DEFAULT_S", 1)
    d, _, _ = workers
    pool = pool_of(d)
    pool.fork_seed = "off"

    def delayed(**kwargs):
        time.sleep(1.18)
        return {"items": []}

    pool.backend.list_threads = delayed
    pool.backend.resolve_dot = Mock(return_value=({"id": "dot"}, "room"))
    pool.backend.send_message = Mock(return_value={})
    tool(d, "spawn", name="work", prompt="test", timeout_s=15)
    page = wait_ready(d, ["work"])[0]
    assert pool.backend.send_message.call_count == 0
    assert page["error_code"] == "turn_timeout" and page["remote_turn_created"] is False


@pytest.mark.parametrize(
    "detail", ["box.lan", "thread [smallValue]", "token is shortValue", "https%3A%2F%2Fbox%2Fl%3Fq%3DhiddenValue"]
)
def test_diagnostic_boundaries(workers, detail, caplog, monkeypatch):
    _, _, ledger = workers
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    data = diagnosis(AsbRpcError("replica lag " + detail, status_code=503), "verify", "worker_unavailable")
    ledger.record_turn(
        profile="test", plane="dot_worker", status="failed", error_code="worker_unavailable", diagnostics=data
    )
    for value in (ledger.read_records(), ledger.summarize(), review(ledger.codex_home, None)["failures"], caplog.text):
        text = json.dumps(value)
        assert "replica lag" in text and all(
            word not in text for word in ("box.lan", "smallValue", "shortValue", "hiddenValue")
        )


def test_redacted_assignment_collision_preserves_own_outcome(workers):
    d, asb, _ = workers
    pool = pool_of(d)
    first_ready = threading.Event()
    acquire = pool.acquire

    def ordered(key, **kwargs):
        if key.endswith("thread-second"):
            assert first_ready.wait(5)
        session = acquire(key, **kwargs)
        first_ready.set()
        return session

    pool.acquire = ordered
    fork = asb.fork_thread

    def lost(*args, **kwargs):
        if first_ready.is_set():
            raise AsbRpcError("lost reply", status_code=504)
        return fork(*args, **kwargs)

    asb.fork_thread = lost
    tool(d, "spawn", name="pair", assignments=[{"name": "thread-" + n, "prompt": "work"} for n in ("first", "second")])
    wait_ready(d, ["pair"], all=True)
    first = result(d, "thread-first")
    second = result(d, "thread-second")
    # One member's lost fork reply fails that member only; its sibling runs.
    assert first["status"] == "completed"
    assert second["remote_archive"] == "unknown" and not second["retry_safe"]


def interrupt_forks(d, asb, count, *, lose_last=False):
    entered = [threading.Event() for _ in range(count)]
    release = [threading.Event() for _ in range(count)]
    fork = asb.fork_thread

    def blocked(*args, **kwargs):
        index = len(asb.forks)
        if index < count:
            entered[index].set()
            assert release[index].wait(8)
        elif lose_last:
            raise AsbRpcError("replacement lost", status_code=504)
        return fork(*args, **kwargs)

    asb.fork_thread = blocked
    tool(d, "spawn", name="pivot", prompt="first")
    try:
        for i in range(count):
            assert entered[i].wait(6)
            assert not tool(d, "send", name="pivot", message="instead", interrupt=True)["isError"]
            release[i].set()
        for _ in range(10):
            inbox = tool(d, "wait", names=["pivot"], all=True, timeout=2)["structuredContent"]
            if any(r["turn"] == count + 1 for r in inbox["ready"]):
                return result(d, "pivot", count + 1)
        raise AssertionError("No terminal result for the replacement turn")
    finally:
        for event in release:
            event.set()


def test_replacement_uncertainty_survives_send_and_close(workers):
    d, asb, _ = workers
    page = interrupt_forks(d, asb, 1, lose_last=True)
    assert page["remote_archive"] == "unknown"
    send = tool(d, "send", name="pivot", message="more")["structuredContent"]
    close = tool(d, "close", name="pivot")["structuredContent"]
    assert send["acquisition"].get("remote_archive") == "unknown"
    # Poll cleanup only after the reconciliation interval, on the same generation.
    assert close["remote_archive"] == "pending" and close["retry_after_s"] > 0
    assert close["next_call"] == dict(
        tool="agent_close", arguments=dict(name="pivot", expected_generation_id=close["generation_id"])
    )


def test_close_cannot_mask_unknown_sibling(workers):
    d, asb, _ = workers
    fork = asb.fork_thread

    def lost(*args, **kwargs):
        if asb.forks:
            raise AsbRpcError("lost reply", status_code=504)
        return fork(*args, **kwargs)

    asb.fork_thread = lost
    archive = asb.archive_thread
    asb.archive_thread = Mock(side_effect=[AsbRpcError("archive failed"), {}])
    tool(d, "spawn", name="pair", assignments=[{"name": n, "prompt": "work"} for n in ("one", "two")])
    wait_ready(d, ["pair"], all=True)
    asb.archive_thread = archive
    assert tool(d, "close", name="pair")["structuredContent"]["remote_archive"] == "pending"


@pytest.mark.parametrize(("retry_after", "expected"), [(None, 3), ("30", 1)])
def test_source_read_has_one_retry_owner(workers, retry_after, expected):
    import httpx

    from dot_bridge.asb import AsbClient, WorkerStartup

    d, asb, _ = workers
    pool = pool_of(d)
    pool.backend.threads = [pool.backend.threads[1]]
    real = AsbClient.__new__(AsbClient)
    real.auth = None
    real.asb_url = "https://asb.invalid/rpc"
    real.timeout = 10
    real._headers = lambda accept=None: ({}, "")
    headers = {"Retry-After": retry_after} if retry_after else {}
    handler = Mock(side_effect=lambda req: httpx.Response(503, json={"message": "unavailable"}, headers=headers))
    budget = WorkerStartup(time.monotonic() + 10, threading.Event(), lambda *_: None)
    with httpx.Client(transport=httpx.MockTransport(handler)) as http, budget.activate():
        real._client = http
        asb.read_thread = real.read_thread
        pool.discover_sources(refresh=True)
    assert handler.call_count == expected == budget.attempts


def test_cancel_after_source_lock_queue(workers):
    from concurrent.futures import CancelledError, ThreadPoolExecutor

    from test_round2_core import acquire

    from dot_bridge.asb import WorkerStartup

    d, asb, _ = workers
    pool = pool_of(d)
    source = pool.discover_sources()[0]
    stop, queued = threading.Event(), threading.Event()

    def start():
        def report(stage, n):
            if stage == "queue":
                queued.set()

        with WorkerStartup(time.monotonic() + 5, stop, report).activate():
            return acquire(pool)

    with ThreadPoolExecutor(1) as executor:
        with pool._source_gate(source.thread_id):
            future = executor.submit(start)
            assert queued.wait(3)
            time.sleep(0.08)
            stop.set()
        with pytest.raises(CancelledError):
            future.result()
    assert not asb.forks


def test_twice_interrupted_replacement_settles_every_fork(workers):
    d, asb, _ = workers
    last = interrupt_forks(d, asb, 2)
    assert len(asb.archived) == 2
    assert last["status"] == "completed" and len(asb.added) == 1 and len(asb.forks) == 3


def test_run_clock_includes_events_before_registry_returns(workers):
    from test_worker_plane import done

    d, asb, ledger = workers
    pool = pool_of(d)
    record = pool._record

    def delayed(*args, **kwargs):
        if kwargs.get("status") == "active":
            time.sleep(0.23)
        return record(*args, **kwargs)

    pool._record = delayed

    def emit(thread, turn, text):
        threading.Timer(0.1, asb.feed(thread).put, args=[done(thread, turn)]).start()
        return []

    asb.script = emit
    tool(d, "spawn", name="clock", prompt="work")
    wait_ready(d, ["clock"])
    entry = ledger.read_records()[-1]
    assert entry["run_ms"] >= entry["first_event_ms"] > 0


@pytest.mark.parametrize("failure", ["attach", "recovery"])
def test_stream_failure_retains_upstream(workers, failure):
    d, asb, ledger = workers
    attach = asb.attach

    def stream(tid, **kwargs):
        if asb.added:
            raise AsbRpcError("replica unavailable", status_code=503, method="Attach")
        yield from attach(tid, **kwargs)

    asb.attach = stream
    asb.script = lambda *args: [AsbRpcError("replica unavailable", status_code=503, method="Attach")]
    if failure == "recovery":
        asb._try_recover_completed_turn = Mock(
            return_value=("failed", "", None, {"message": "replica unavailable", "code": 14})
        )
    tool(d, "spawn", name="stream", prompt="work")
    wait_ready(d, ["stream"])
    entry = ledger.read_records()[-1]
    assert entry["upstream"] == ("asb HTTP 503" if failure == "attach" else "asb RPC 14")
    assert "replica unavailable" in entry["error_detail"]


def test_legacy_codes_stay_readable():
    from dot_bridge.analytics import failure_summary

    codes = {"turn_timeout", "thread_not_found"}
    causes = failure_summary([{"status": "failed", "error_code": code} for code in codes])["top_causes"]
    assert {item["error_code"] for item in causes} == codes


def test_disk_full_fragment_does_not_swallow_next_entry(workers, monkeypatch):
    import os

    _, _, ledger = workers

    def record(status):
        ledger.record_turn(profile="test", plane="dot_worker", status=status)

    record("before")
    write = os.write

    def partial(fd, data):
        if bytes(data).startswith(b"{"):
            return write(fd, data[:100])
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", partial)
        with pytest.raises(OSError):
            record("incomplete")
    record("after")
    assert [row["status"] for row in ledger.read_records()] == ["before", "after"]
    assert all(isinstance(json.loads(line), dict) for line in ledger.ledger_path.read_text().splitlines())


def test_repair_preserves_a_complete_legacy_object_without_newline(workers):
    _, _, ledger = workers
    ledger.state_dir.mkdir(parents=True, exist_ok=True)
    ledger.ledger_path.write_bytes(b'{"status":"before"}')
    ledger.record_turn(profile="test", plane="dot_worker", status="after")
    assert [r["status"] for r in ledger.read_records()] == ["before", "after"]


def test_failed_confirmation_keeps_list_turns_error(workers):
    d, asb, ledger = workers
    original = asb.list_turns

    def recover(*args, **kwargs):
        if asb.added:
            raise AsbRpcError("replica unavailable", status_code=503, method="ListTurns")
        return original(*args, **kwargs)

    asb.list_turns = recover
    asb.script = lambda thread, turn, text: [notif("turnCompleted", threadId=thread, turn={"id": turn})]
    tool(d, "spawn", name="recover", prompt="work")
    page = wait_ready(d, ["recover"])[0]
    assert page["error_code"] == "unknown_turn_status"
    assert ledger.read_records()[-1]["upstream"] == "asb HTTP 503"
