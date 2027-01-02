# SPDX-License-Identifier: 0BSD
"""Reproduce startup failures with scripted upstreams and a real local analytics ledger."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from test_fix_f import server, tool, wait_ready
from test_qa_blind_fixes import make_bundle
from test_worker_plane import FakeAsb, FakeBackend
from websockets.exceptions import WebSocketException

from dot_bridge.analytics import AnalyticsLedger, failure_summary, safe_detail
from dot_bridge.asb import WorkerStartup, retry_rpc
from dot_bridge.errors import AsbRpcError
from dot_bridge.log_review import review
from dot_bridge.worker_plane import WorkerPool


@pytest.fixture
def workers(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setattr("dot_bridge.upstream.random.uniform", lambda *_: 0.001)
    bundle = make_bundle(FakeAsb())
    bundle.ledger = AnalyticsLedger(tmp_path / "home")
    d = server(tmp_path, bundle, allow_codex=False)
    try:
        yield d, bundle.asb, bundle.ledger
    finally:
        d.close()


def test_verification_reuses_fork_and_retries_before_admission(workers):
    d, asb, ledger = workers
    original = asb.list_turns
    failures = [AsbRpcError("read unavailable", rpc_code=14), WebSocketException("connection reset")]

    def read(tid, **kw):
        if tid.startswith("fork-") and failures:
            raise failures.pop()
        return original(tid, **kw)

    asb.list_turns = read
    asb.resume = Mock(side_effect=[AsbRpcError("busy", status_code=503), {}])
    tool(d, "spawn", name="helper", prompt="test")
    page = wait_ready(d, ["helper"])[0]
    assert page["status"] == "completed" and page["attempts"] == 3
    assert len(asb.forks) == len(asb.added) == 1 and asb.resume.call_count == 2
    (record,) = ledger.read_records()
    assert record["worker"] == "helper" and record["request_kind"] == "spawn"
    for field in ("queue_ms", "acquire_ms", "fork_ms", "first_event_ms", "run_ms"):
        assert record[field] == page[field] >= 0


def test_exhausted_verification_archives_and_joins_log(workers, caplog, monkeypatch):
    d, asb, ledger = workers
    original = asb.list_turns

    def read(tid, **kw):
        if tid.startswith("fork-"):
            raise AsbRpcError(
                "replica lag threadId=privateValue x@example.org Bearer canarySecret " + "busy " * 100,
                status_code=503,
                rpc_code="UNAVAILABLE",
                retry_after=0.002,
            )
        return original(tid, **kw)

    asb.list_turns = read
    tool(d, "spawn", name="atlas", prompt="privateQuestion")
    page = wait_ready(d, ["atlas"])[0]
    assert page["error_stage"] == "verify" and page["remote_thread_created"] is True
    assert page["remote_turn_created"] is False and page["remote_archive"] == "confirmed"
    assert page["retry_safe"] and page["attempts"] == 3 and page["close_ms"] >= 0
    assert len(asb.archived) == 1 and not asb.added
    (record,) = ledger.read_records()
    assert record["correlation_id"] == page["correlation_id"] and record["correlation_id"] in caplog.text
    assert record["upstream"] == "asb HTTP 503 RPC UNAVAILABLE" and record["retry_after_ms"] == 2
    assert "replica lag" in record["error_detail"] and len(record["error_detail"]) <= 300
    # The executable retry returns the caller's prompt. Diagnostics and logs still exclude it.
    retry = page["next_call"]
    assert retry["arguments"]["prompt"] == "privateQuestion"
    diagnostic_page = {key: value for key, value in page.items() if key != "next_call"}
    assert "privateQuestion" not in json.dumps(diagnostic_page) + json.dumps(record) + caplog.text
    for secret in ("privateValue", "example.org", "canarySecret"):
        assert secret not in json.dumps(record) + caplog.text + json.dumps(page)
    refused = tool(d, "send", name="atlas", message="again")
    assert refused["isError"] and refused["structuredContent"]["code"] == "worker_lost"
    assert refused["structuredContent"]["next_call"] == page["next_call"]
    assert tool(d, "close", name="atlas")["structuredContent"]["remote_archive"] == "confirmed"
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    summary = ledger.summarize()["failures"]
    assert summary == review(ledger.codex_home, None)["failures"]
    assert summary["by_stage"]["verify"] == 1 and summary["top_causes"][0]["suggested_action"]


@pytest.mark.parametrize("stage", ["fork", "start"])
def test_lost_mutation_reply_never_replayed(workers, stage):
    d, asb, ledger = workers
    rpc = Mock(side_effect=AsbRpcError("lost response", status_code=504))
    setattr(asb, "fork_thread" if stage == "fork" else "add_user_message", rpc)
    tool(d, "spawn", name="lost", prompt="work")
    page = wait_ready(d, ["lost"])[0]
    rpc.assert_called_once()
    assert page["error_stage"] == stage and not page["retry_safe"]
    step = page["next_call"]
    assert step == dict(
        tool="worker_result",
        arguments=dict(name="lost", turn=1, verbose=True, ack=True, expected_generation_id=page["generation_id"]),
    )
    checked = tool(d, "result", **step["arguments"])["structuredContent"]
    assert checked["next_call"] is None and not checked["retry_safe"]
    rpc.assert_called_once()
    assert page["remote_thread_created" if stage == "fork" else "remote_turn_created"] is None
    assert ledger.read_records()[0]["retryable"] is False
    close = tool(d, "close", name="lost")["structuredContent"]
    # A lost Fork reply is settled by lookup: the first close says pending, never confirmed.
    assert close["remote_archive"] == ("pending" if stage == "fork" else "confirmed")


def test_refusal_before_dispatch_and_legacy_summary(workers):
    d, _, ledger = workers
    msg = {
        "id": 3,
        "method": "tools/call",
        "params": {"name": "worker_send", "arguments": {"message": "privateQuestion"}},
    }
    refused = d.handle_message(msg)["result"]
    assert refused["isError"] and refused["structuredContent"]["code"] == "validation_error"
    (rec,) = ledger.read_records()
    assert rec["status"] == "refused" and rec["error_stage"] == "validation" and rec["request_kind"] == "send"
    assert "privateQuestion" not in str(rec)
    old = {"status": "failed", "error_code": "worker_unavailable"}
    summary = failure_summary([rec, old])
    assert summary["by_stage"] == {"validation": 1, "unknown": 1}
    assert summary["top_causes"][-1]["error_code"] == "worker_unavailable"


def test_retry_after_cannot_overrun_budget():
    rpc = Mock(side_effect=AsbRpcError("busy", retry_after=4, status_code=503))
    with (
        WorkerStartup(time.monotonic() + 0.5, threading.Event(), lambda *_: None).activate(),
        pytest.raises(AsbRpcError),
    ):
        retry_rpc(rpc)
    rpc.assert_called_once()


def test_profile_slots_bound_independent_pools(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_FORK_CONCURRENCY", "2")
    pools = [WorkerPool(tmp_path, FakeBackend(), FakeAsb(), spares=0) for _ in range(3)]
    active = peak = 0
    lock = threading.Lock()

    def enter(index):
        nonlocal active, peak
        with pools[index % 3]._fork_slot():
            with lock:
                active += 1
                peak = max(active, peak)
            time.sleep(0.08)
            with lock:
                active -= 1

    try:
        with ThreadPoolExecutor(8) as executor:
            list(executor.map(enter, range(8)))
        assert peak == 2
    finally:
        for pool in pools:
            pool.close()


def test_failed_cleanup_can_be_retried_by_worker_name(workers):
    d, asb, _ = workers
    read = asb.list_turns

    def unavailable(tid, **kwargs):
        if tid.startswith("fork-"):
            raise AsbRpcError("service busy", status_code=503)
        return read(tid, **kwargs)

    asb.list_turns = unavailable
    asb.archive_thread = Mock(side_effect=[AsbRpcError("archive busy"), {}])
    tool(d, "spawn", name="cleanup", prompt="test")
    page = wait_ready(d, ["cleanup"])[0]
    assert page["remote_archive"] == "failed" and not page["retry_safe"]
    close = tool(d, "close", name="cleanup")["structuredContent"]
    assert close["remote_archive"] == "confirmed" and asb.archive_thread.call_count == 2


def test_batch_reports_each_helper_during_startup(workers):
    d, asb, ledger = workers
    entered, release = threading.Event(), threading.Event()
    fork = asb.fork_thread

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return fork(*args, **kwargs)

    asb.fork_thread = blocked
    script = asb.script

    def delayed_helper(thread, turn, text):
        if text == "two":
            time.sleep(0.7)
        return script(thread, turn, text)

    asb.script = delayed_helper
    try:
        tool(d, "spawn", name="batch", assignments=[{"name": name, "prompt": name} for name in ("one", "two")])
        assert entered.wait(5)
        states = tool(d, "list", compact=True)["structuredContent"]["agents"][0]["assignment_status"]
        assert set(states) == {"one", "two"}
        assert any(state.get("phase") == "fork" for state in states.values())
    finally:
        release.set()
    for _ in range(10):
        inbox = tool(d, "wait", names=["batch"], all=True, timeout=2)["structuredContent"]
        if not inbox["pending"] and not any(r["status"] == "running" for r in inbox["agents"]):
            break
    page = tool(d, "result", name="batch", verbose=True)["structuredContent"]
    assert {h["worker"] for h in page["helper_diagnostics"]} == {"one", "two"}
    assert len(ledger.read_records()) == 1
    tool(d, "send", name="one", message="continue")
    sent = wait_ready(d, ["one"])[0]
    assert sent["request_kind"] == "send" and "fork_ms" not in sent


def test_seed_retries_reuse_idempotency_key(tmp_path, monkeypatch):
    from test_worker_plane import ROOT, SRC_A

    backend = FakeBackend([])
    monkeypatch.setattr("dot_bridge.upstream.random.uniform", lambda *_: 0.001)
    submissions = []

    def submit(text, *, idempotency_token):
        submissions.append(idempotency_token)
        if len(submissions) == 1:
            raise WebSocketException("disconnected")
        backend.threads.append({"thread_id": SRC_A, "parent_thread_id": ROOT})
        return {"message_id": "sent"}

    backend.send_message = submit
    pool = WorkerPool(tmp_path, backend, FakeAsb(), spares=0, fork_seed="room")
    try:
        assert pool._sources_or_fail("m")
        assert len(submissions) == 2 and len(set(submissions)) == 1
    finally:
        pool.close()


@pytest.mark.parametrize("label", ["thread id", "turn ID:", "request id =", "traceId=", "invalid token", "Bearer"])
def test_free_text_identifiers(label):
    detail = safe_detail(f"replica busy {label} privateValue")
    assert "replica busy" in detail and "privateValue" not in detail
