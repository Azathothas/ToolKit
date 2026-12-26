# SPDX-License-Identifier: 0BSD
"""Offline terminal transitions, acquisition and measurement contracts."""

import json
import threading
import time
from concurrent.futures import CancelledError
from types import SimpleNamespace

import pytest
from filelock import FileLock
from test_fix20_g2a import _failure
from test_fix20_g2b import PAIR, call
from test_fix21_k1 import SEND, SPAWN, interrupted, orphan, snapshot, terminal
from test_fix21_k3 import until
from test_fix_f import tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_worker_plane import FakeAsb, FakeBackend, done, make_pool, notif

from dot_bridge import doc_spec, dots_workers, mcp_stdio, worker_plane
from dot_bridge.activity import Changes, LiveActivity
from dot_bridge.errors import BridgeError


def follow(d, result, **kwargs):
    step = result["next_call"]
    return call(d, step["tool"].partition("_")[2], **(step["arguments"] | kwargs))


def test_refusal_text(dispatcher):
    d, _ = dispatcher
    refused = tool(d, "spawn", **SPAWN, effort="ultra")
    text = refused["content"][0]["text"]
    assert refused["isError"] and "unsupported_effort" in text and "error_stage=" in text
    assert "correlation_id=" in text
    call(d, "spawn", **SPAWN)
    wait_ready(d, ["team"])
    conflict = tool(d, "spawn", **dict(SPAWN, prompt="changed"))["content"][0]["text"]
    assert "request_key_conflict" in conflict and "request_key_reusable=false" in conflict
    text = mcp_stdio._refusal_text(
        dict(
            error="Too many calls.",
            error_code="slow",
            status_code=429,
            retry_after_s=2,
            retry_after_ms=2000,
            retryable=False,
            detail="private",
        )
    )
    assert text.count("slow") == 1 and "HTTP 429" in text and "retryable=false" in text
    assert "retry_after_s=2" in text and "retry_after_ms=2000" in text and "private" not in text


def test_interrupt_keeps_draft_and_queue_advice(dispatcher, tmp_path):
    d, b = dispatcher
    b.asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="draft \u03a9")
    ]
    call(d, "spawn", **SPAWN)
    until(lambda: snapshot(d)["phase"] == "working")
    call(d, "send", **SEND)
    busy = tool(d, "send", name="team", message="another", request_key="private-key")
    text = busy["content"][0]["text"]
    b.asb.script = respond("replacement")
    call(d, "send", name="team", message="instead", interrupt=True)
    wait_ready(d, ["team"], n=3)
    assert "busy" in text and "request_key_reusable=true" in text and "private-key" not in text
    result = call(d, "result", name="team", turn=1, verbose=True)
    assert result["outcome"] == "cancelled_by_request" and result["partial"]
    assert result["text"] == "draft \u03a9" and result["usage"]["usage_unknown"]
    assert result["next_call"] is None and result["terminal_state"] == "cancelled_by_request"
    assert tool(d, "result", name="team", turn=1, save_to="draft")["isError"]
    call(d, "result", name="team", turn=1, save_to="draft", allow_partial=True)
    assert (tmp_path / "draft").read_text(encoding="utf-8") == "draft \u03a9"
    assert call(d, "send", **SEND)["next_call"] is None
    assert call(d, "result", name="team", turn=3)["text"] == "replacement"
    assert not call(d, "adopt", name="team")["recovery_summary"]["dropped"]


def test_usage_watermark_survives_gap(tmp_path):
    asb = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), asb)

    def script(thread, turn, text):
        events = []
        if text != "gap":
            usage = {"total": {"inputTokens": int(text)}}
            if text != "250":
                usage["last"] = {"inputTokens": 101}
            events.append(notif("threadTokenUsageUpdated", threadId=thread, turnId=turn, tokenUsage=usage))
        return events + [
            done(thread, turn, "TURN_STATUS_COMPLETED" if text in ("101", "351") else "TURN_STATUS_INTERRUPTED")
        ]

    asb.script = script
    try:
        session = pool.acquire(
            "one", model="m", effort=None, context_window=None, tools=[], developer_instructions=None
        )
        for prompt, expected in [("101", 101), ("gap", None), ("101", None), ("250", None), ("351", 101)]:
            handle = session.start_turn(prompt, model="m", effort=None)
            handle.wait(5)
            assert session.confirmed.get("usage", {}).get("input_tokens") == expected
    finally:
        pool.close()


def test_recovery_measurements_and_drop(dispatcher, monkeypatch):
    d, b = dispatcher
    _, _, req = interrupted(dispatcher, monkeypatch, queued=True)
    row = snapshot(d)
    row["submissions"]["1"]["team"]["confirmed"] = {"effort": "low", "effort_evidence": "configuration_update"}
    orphan(d, row)
    b.asb.listed_turns[req["thread"]] = [terminal(req["turn"])]
    owner = call(d, "list", name="team")["agents"][0]
    assert owner["status"] == "orphaned"
    adopted = follow(d, owner)
    assert adopted["status"] == "partial_failure" and adopted["next_call"]["arguments"]["turn"] == 1
    assert call(d, "list", compact=True)["agents"][0]["next_call"] == adopted["next_call"]
    assert call(d, "result", name="team")["status"] == "partial_failure"
    recovered = follow(d, adopted)
    assert recovered["text"] == "PEAR" and recovered["acknowledged"] and recovered["request_key_reusable"]
    assert call(d, "list", compact=True)["agents"][0]["next_call"] == recovered["next_call"]
    ready = wait_ready(d, ["team"])
    result = call(d, "result", name="team", turn=1, verbose=True)
    assert result["usage_unknown"] and result["usage"]["usage_unknown"] and result["measurement_note"]
    assert result["settings"]["confirmed"]["team"]["effort"] == "low"
    dropped = next(item for item in ready if item["turn"] == 2)
    assert dropped["terminal_state"] == "dropped" and dropped["retry_safe"] and dropped["retryable"]
    assert "usage" in result["missing_evidence"]["team"] and "effort" not in result["missing_evidence"]["team"]
    assert dropped["request_key_reusable"]
    changed = tool(d, "send", **dict(SEND, message="changed"))
    assert changed["structuredContent"]["code"] == "request_key_conflict"
    assert changed["structuredContent"]["suggested_action"].startswith("Call worker_send ")
    follow(d, dropped, message=SEND["message"], request_key=SEND["request_key"])
    assert wait_ready(d, ["team"])[0]["status"] == "completed"
    next_turn = call(d, "result", name="team", turn=3, verbose=True)
    settings = next_turn["settings"]["confirmed"]["team"]
    assert settings["effort"] == "low" and settings["effort_evidence"] == "unchanged_since_confirmed"
    assert call(d, "send", **SEND)["replayed"]
    old = call(d, "result", name="team", turn=2)
    assert old["superseded_by"] == 3 and not old["retry_safe"]
    assert old["next_call"] == dict(
        tool="worker_result", arguments=dict(name="team", turn=3, expected_generation_id=row["id"])
    )
    assert call(d, "result", name="team", turn=old["superseded_by"])["status"] == "completed"
    orphan(d, snapshot(d))
    summary = call(d, "adopt", name="team")["recovery_summary"]
    assert not summary["dropped"] and summary["superseded"][0]["replaced_by"] == 3
    old = next(page for page in wait_ready(d, ["team"], n=3) if page["turn"] == 2)
    assert not old["retry_safe"] and old["next_call"] is None and old["superseded_by"] == 3


def test_superseded_retry(dispatcher, monkeypatch):
    d, _ = dispatcher
    initial, _, _ = interrupted(dispatcher, monkeypatch)
    orphan(d, initial)
    call(d, "adopt", name="team")
    retry = call(d, "result", name="team", turn=1)
    assert retry["request_key_reusable"]
    follow(d, retry, prompt=SPAWN["prompt"], request_key=SPAWN["request_key"])
    wait_ready(d, ["team"], all=True)
    old = call(d, "result", name="team", turn=1, verbose=True)
    assert old["superseded_by"] == 2 and old["next_call"] is None
    assert call(d, "result", name="team", turn=old["superseded_by"])["status"] == "completed"
    assert not old["retryable"] and not old["retry_safe"] and not old["request_key_reusable"]


def test_superseded_broadcast_reads_whole_replacement(dispatcher):
    d, b = dispatcher
    call(d, "spawn", **SPAWN, assignments=PAIR)
    until(lambda: not d.team.jobs)
    wait_ready(d, ["team"], all=True)
    b.asb.add_error = BridgeError("refused", code="upstream_unavailable", details={"local": True})
    call(d, "send", **SEND)
    until(lambda: not d.team.jobs)
    wait_ready(d, ["team"], all=True)
    refusal = call(d, "result", name="team", turn=2, all=True)
    b.asb.add_error = None
    follow(d, refusal, message=SEND["message"], request_key=SEND["request_key"])
    until(lambda: not d.team.jobs)
    wait_ready(d, ["team"], all=True)
    old = call(d, "result", name="team", turn=2, all=True)
    assert old["terminal_state"] == "superseded" and old["superseded_by"] == 3
    assert old["error"] == "Every assignment failed (upstream_unavailable)."
    assert "superseded by turn 3" in old["suggested_action"] and not old["retry_safe"]
    assert old["next_call"] is None
    current = call(d, "result", name="team", turn=old["superseded_by"], all=True)
    assert current["turn"] == 3 and current["status"] == "completed"
    assert len(current["assignments"]) == 2


@pytest.mark.parametrize("draft", ["", "partial"])
def test_terminal_timeout(dispatcher, tmp_path, draft):
    d = _failure(dispatcher, "turn_timeout", "admitted", draft)
    page = call(d, "result", name="team", turn=1, verbose=True)
    if draft:
        assert page["terminal_state"] == "timeout_draft"
        saved = follow(d, page, save_to="partial")
        assert saved["text_omitted"] and (tmp_path / "partial").read_text() == draft
        assert saved["acknowledged"] and saved["next_call"] is None
        read = call(d, "result", name="team", turn=1)
        assert read["text"] == draft and read["next_call"] is None
    else:
        assert page["terminal_state"] == "timeout_empty" and page["next_call"] is None
        assert "worker_wait" not in page["error"]
        with d.team.lock:
            row = snapshot(d)
            row.pop("deliveries", None)
            row.pop("owner_delivered", None)
            d.team.seen.clear()
            d.team._save(row)
        pending = call(d, "result", name="team", turn=1)
        assert pending["terminal_state"] == "undelivered"
        assert pending["next_call"]["arguments"]["ack"]
        acknowledged = follow(d, pending)
        assert acknowledged["acknowledged"] and acknowledged["next_call"] is None
        assert not call(d, "wait", names=["team"], timeout=0)["ready"]
        assert call(d, "result", name="team", turn=1)["next_call"] is None


def test_observed_fork_order(dispatcher):
    d, b = dispatcher
    pool = d.team._worker_pool(b)
    pool.fork_concurrency = 1
    limits = call(d, "capabilities")["limits"]
    assert limits["fork_concurrency"] == 1 and "process" in limits["fork_scope"]

    def waiting():
        return [a for a in call(d, "list", compact=True)["agents"] if a.get("queue_reason") == "fork"]

    with FileLock(str(pool.root / "fork-slot-0.lock")):
        for index in range(3):
            call(d, "spawn", name=f"w{index}", prompt="start")
            until(lambda index=index: len(waiting()) == index + 1)
        for item in waiting():
            assert item["queue_position"] == 1 + int(item["name"][1])
            assert item["queue_scope"] == "session_observed" and item["queue_estimate_s"] is None
            assert item["status"] == item["phase"] == "queued"
    wait_ready(d, ["w0", "w1", "w2"], n=3)
    assert d.team._worker_state(dict(backend="dots", workers={"w0": {}}), "w0").get("stage") != "queue"


def test_queue_retry_member(dispatcher, monkeypatch):
    d, b = dispatcher
    pool = d.team._worker_pool(b)
    acquire = pool.acquire

    def blocked(key, **kwargs):
        if kwargs["effort"] == "high":
            worker_plane.worker_startup.get().phase("queue")
            raise BridgeError("Queue expired.", code="queue_timeout")
        return acquire(key, **kwargs)

    monkeypatch.setattr(pool, "acquire", blocked)
    args = dict(
        name="team",
        assignments=[dict(name="left", prompt="work", effort="low"), dict(name="right", prompt="retry", effort="high")],
        request_key="initial",
    )
    call(d, "spawn", **args)
    wait_ready(d, ["team"], all=True)
    page = call(d, "result", name="right", turn=1, verbose=True)
    assert page["retryable"] and page["retry_safe"] and not page["request_key_reusable"]
    assert "request_key" in page["next_call"]["arguments"]
    diag = page["settings"]["confirmed"]["right"]["diagnostics"]
    assert all(diag[f] == page[f] for f in ("retryable", "retry_safe", "request_key_reusable"))
    replay = call(d, "spawn", **args)
    assert replay["replayed"] and not replay["retry_safe"]
    assert replay["error"] == "Some assignments failed."
    assert replay["suggested_action"] == page["suggested_action"]
    assert replay["next_call"] == page["next_call"] and page["next_call"]["arguments"]["name"] == "team"
    assert page["next_call"]["tool"] == "worker_spawn" and "assignments" in page["next_call"]["arguments"]
    monkeypatch.setattr(pool, "acquire", acquire)
    follow(d, page, assignments=args["assignments"])
    assert wait_ready(d, ["right"])[0]["status"] == "completed"
    historical = call(d, "result", name="right", turn=1, verbose=True)
    assert not historical["retry_safe"] and historical["superseded_by"] == 2
    assert historical["next_call"] is None
    assert call(d, "result", name="right", turn=2)["status"] == "completed"
    assert not historical["settings"]["confirmed"]["right"]["diagnostics"]["retryable"]
    assert len(b.asb.added) == 2


def test_managed_route_release_and_status(dispatcher):
    d, _ = dispatcher
    call(d, "spawn", **SPAWN)
    wait_ready(d, ["team"])
    row = snapshot(d)
    row["assignment_status"] = {"team": {"status": "completed", "fallback": False}}
    row["turns"][0]["settings"]["confirmed"]["team"]["environment_config"] = {"fallback": True}
    row["release_warning"] = {"release_after_s": time.time() + 4}
    view = d.team._view(row)
    assert view["assignment_status"]["team"]["fallback"]
    assert 0 < view["release_warning"]["release_after_s"] <= 4
    row["release_warning"]["release_after_s"] = time.time() - 1
    row.update(status="running", phase="working", queue_order=1)
    row["assignment_status"]["team"].update(stage="queue", status="running")
    view = d.team._view(row, queue=[])
    assert view["release_warning"]["release_after_s"] == 0
    assert view["status"] == view["phase"] == "queued"


def test_owner_lock_hint(dispatcher):
    d, _ = dispatcher
    call(d, "spawn", **SPAWN)
    wait_ready(d, ["team"])
    failure = d.team._not_owner(snapshot(d))
    # A repeat cannot help while the owner lives, so no delay is named.
    assert "retry_after_ms" not in failure.details and not failure.details["retryable"] and "orphaned" in str(failure)
    assert failure.details["next_call"] is None and "owning session" in str(failure)


def test_attempt_timings(tmp_path):
    asb = FakeAsb()
    asb.script = respond("ok")
    pool = make_pool(tmp_path, FakeBackend(), asb)
    try:
        with worker_plane.worker_timings() as spans:
            session = pool.acquire(
                "one", model="m", effort=None, context_window=None, tools=[], developer_instructions=None
            )
            handle = session.start_turn("go", model="m", effort=None)
        handle.wait(5)
        assert handle.first_output_ms is not None
        assert spans["queue_ms"] == spans["fork_queue_ms"]
        assert spans["acquire_ms"] >= spans["fork_ms"] and spans["verify_ms"] >= 0
        assert spans["first_output_ms"] >= handle.first_output_ms and spans["attach_ms"] >= 0
        with worker_plane.worker_timings() as warm:
            session.start_turn("again", model="m", effort=None).wait(5)
        assert "fork_ms" not in warm and "acquire_ms" not in warm
    finally:
        pool.close()


def test_ack_resolves_wait(dispatcher):
    d = _failure(dispatcher, "turn_timeout", "admitted")
    with d.team.lock:
        row = snapshot(d)
        row.pop("deliveries", None)
        row.pop("owner_delivered", None)
        d.team.seen.clear()
        d.team._save(row)
    page = call(d, "result", name="team")
    assert page["next_call"] == dict(
        tool="worker_result",
        arguments=dict(name="team", turn=1, ack=True, expected_generation_id=page["generation_id"]),
    )
    ack = follow(d, page)
    assert ack["acknowledged"] and ack["next_call"] is None and "worker_wait" not in ack["error"]
    assert not call(d, "wait", names=["team"], timeout=0)["ready"]


def test_queue_expiry_identical_retry(dispatcher):
    d, b = dispatcher
    b.asb.script = lambda *_: []
    call(d, "spawn", **SPAWN)
    until(lambda: snapshot(d)["phase"] == "working")
    args = dict(SEND, queue_timeout_s=1)
    call(d, "send", **args)
    with d.team.lock:
        d.team._timeout_pending(snapshot(d), None)
    pending = call(d, "result", name="team", turn=2, verbose=True)
    assert pending["next_call"]["tool"] == "worker_wait"
    b.asb.script = respond("ok")
    req = b.asb.added[0]
    b.asb.feed(req["thread"]).put(done(req["thread"], req["turn"]))
    wait_ready(d, ["team"], n=2)
    page = call(d, "result", name="team", turn=2, verbose=True)
    assert page["request_key_reusable"] and page["retry_safe"]
    assert page["next_call"]["arguments"]["queue_timeout_s"] == 1
    roster = call(d, "list", compact=True)["agents"][0]
    assert roster["status"] == "partial_failure"
    assert roster["next_call"] == page["next_call"]
    follow(d, page, message=SEND["message"], request_key=SEND["request_key"])
    assert wait_ready(d, ["team"])[0]["status"] == "completed"
    assert call(d, "send", **args)["replayed"] and len(b.asb.added) == 2
    assert call(d, "list", compact=True)["agents"][0]["status"] == "completed"


def test_missing_worker_after_delivery(dispatcher):
    d = _failure(dispatcher, "turn_timeout", "admitted")
    with d.team.lock:
        row = snapshot(d)
        row.update(status="failed", workers={})
        d.team._save(row)
    refused = tool(d, "send", **SEND)["structuredContent"]
    assert refused["code"] == "worker_lost"
    assert refused["next_call"] is None and not refused.get("retry_safe")
    assert "next_call" not in refused["acquisition"]
    assert call(d, "result", name="team", turn=1)["next_call"] is None


def test_scoped_roster(dispatcher):
    d, _ = dispatcher
    pin = call(d, "spawn", **SPAWN)["generation_id"]
    call(d, "spawn", name="peer", prompt="go")
    wait_ready(d, ["team", "peer"], n=2)
    assert [r["name"] for r in call(d, "list", name="team")["agents"]] == ["team"]
    assert not call(d, "list", name="peer", generation_id=pin)["agents"]
    orphan(d, snapshot(d))
    current = call(d, "list", current=True, generation_id=pin)["agents"]
    assert len(current) == 1 and current[0]["status"] == "orphaned" and "task_preview" not in current[0]
    for mode, listing in doc_spec.listings():
        if "/workers" in mode:
            assert len(json.dumps({"tools": listing}).encode()) < 8192


def test_rejected_send_preserves_options(dispatcher):
    d, b = dispatcher
    pin = call(d, "spawn", **SPAWN)["generation_id"]
    until(lambda: not d.team.jobs)
    wait_ready(d, ["team"])
    b.asb.add_error = BridgeError("refused", code="upstream_unavailable", details={"local": True})
    send = dict(SEND, queue_timeout_s=37, timeout_s=16, expected_generation_id=pin)
    call(d, "send", **send)
    until(lambda: not d.team.jobs)
    wait_ready(d, ["team"])
    rejected = call(d, "result", name="team", turn=2)
    assert rejected["request_key_reusable"]
    assert rejected["next_call"]["arguments"]["queue_timeout_s"] == 37
    b.asb.add_error = None
    follow(d, rejected, message=SEND["message"], request_key=SEND["request_key"])
    assert wait_ready(d, ["team"])[0]["status"] == "completed"
    assert call(d, "send", **send)["replayed"]


def test_activity_evidence():
    stream = LiveActivity(Changes())
    checkpoint = {"step": 7, "digest": "a" * 64}
    event = SimpleNamespace(
        kind="environmentActivity",
        type="signal",
        data=dict(kind="command", command="command", output_preview=json.dumps(checkpoint)),
    )
    dots_workers._publish_activity(stream.add, "one", event)
    command, result = stream.read(0, None)
    assert command["message"] == "command finished" and result["checkpoint"] == checkpoint
    assert "[redacted]" in result["message"]
    stream.add("one", "result", json.dumps({"password": "b" * 64, "step": 5}))
    assert "b" * 64 not in str(stream.read(0, None))


def test_retired_and_ranges(dispatcher):
    d, _ = dispatcher
    with pytest.raises(BridgeError, match="40000 tokens") as error:
        dots_workers.validate_dots(
            {}, catalog=lambda: [dict(slug=dots_workers.DEFAULT_MODEL, max_context_window=40000)]
        )
    assert error.value.code == "context_window_too_small"
    for action, option, minimum in (("wait", "cursor", 0), ("result", "turn", 1), ("result", "root_index", 0)):
        args = {"name": "team"} if action == "result" else {}
        result = tool(d, action, **args, **{option: -1})["structuredContent"]
        assert option in result["error"] and f"at least {minimum}" in result["error"]
    wait = tool(d, "wait", timeout=-1)["structuredContent"]
    assert "timeout" in wait["error"] and "seconds" in wait["error"] and "worker_wait" in wait["error"]
    for field in ("queue_timeout_s", "timeout_s"):
        for value in (0, 1801):
            result = tool(d, "spawn", **SPAWN, **{field: value})["structuredContent"]
            assert result["code"] == "validation_error" and field in result["error"]
            assert "1 to 1800 seconds" in result["error"]
    for window, suffix in ((55999, "small"), (999999999, "large")):
        result = tool(d, "spawn", **SPAWN, context_window=window)["structuredContent"]
        assert result["code"] == "context_window_too_" + suffix, result["error"]
        assert "context_window" in result["error"] and "56000 to" in result["error"] and "tokens" in result["error"]
    call(d, "spawn", **SPAWN)
    wait_ready(d, ["team"])
    until(lambda: not d.team.jobs)
    call(d, "close", name="team")
    retired = tool(d, "spawn", **SPAWN)["structuredContent"]
    assert retired["code"] == "request_key_retired" and retired["key_expires_at"]
    assert retired["suggested_action"].startswith("Call worker_spawn ")


def test_member_interrupt_before_admission(dispatcher, monkeypatch):
    d, b = dispatcher
    spawn = dict(SPAWN, assignments=PAIR)
    call(d, "spawn", **spawn)
    until(lambda: not d.team.jobs)
    # A timed wait can return one completed sibling. Consume the entire first batch before interrupting.
    wait_ready(d, ["team"], all=True)
    entered, release = threading.Event(), threading.Event()
    start = worker_plane.WorkerSession.start_turn

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(8)
        if kwargs["cancel_event"].is_set():
            raise CancelledError
        return start(*args, **kwargs)

    monkeypatch.setattr(worker_plane.WorkerSession, "start_turn", blocked)
    send = dict(SEND, name="right")
    try:
        call(d, "send", **send)
        assert entered.wait(5)
        call(d, "send", name="right", message="replace", interrupt=True)
    finally:
        release.set()
    pages = wait_ready(d, ["right"], n=2)
    page = call(d, "result", name="right", turn=2, verbose=True)
    replay = call(d, "send", **send)
    for result in (page, replay, next(p for p in pages if p["turn"] == 2)):
        assert result.get("error_stage") != "start" and not result["retry_safe"]
        if result["next_call"] is not None:
            assert result["later_turns"] == [3]
            assert result["next_call"] == dict(
                tool="worker_wait", arguments=dict(names=["right"], expected_generation_id=result["generation_id"])
            )
        assert result["error_code"] == "cancelled" and result["outcome"] == "cancelled_by_request"
        assert result["terminal_state"] == "cancelled_by_request"
        assert "worker_failed" not in str(result) and "The worker failed" not in str(result)
    assert page["next_call"] is None and replay["next_call"] is None
    replacement = next(p for p in pages if p["turn"] == 3)
    assert replacement["status"] == "completed", replacement.get("error_code")
    assert len(b.asb.added) == 3


def test_recovery_readiness(dispatcher, monkeypatch):
    d, b = dispatcher
    _, _, req = interrupted(dispatcher, monkeypatch)
    row = snapshot(d)
    row.update(exec_ready=True, inputs_ready=True)
    row["assignment_status"] = {"team": dict(status="running", stage="run", phase="worker active")}
    row["queue_order"] = 1
    orphan(d, row)
    b.asb.listed_turns[req["thread"]] = [dict(id=req["turn"], status="TURN_STATUS_IN_PROGRESS")]
    recovering = call(d, "adopt", name="team")
    b.asb.listed_turns[req["thread"]] = [terminal(req["turn"])]
    assert not recovering["inputs_ready"] and not recovering["exec_ready"]
    wait_ready(d, ["team"])
    state = call(d, "list")["agents"][0]["assignment_status"]["team"]
    assert state["phase"] == "completed" and "stage" not in state


def test_compact_activity(dispatcher):
    d, _ = dispatcher
    call(d, "spawn", **SPAWN)
    wait_ready(d, ["team"])
    events = call(d, "wait", names=["team"], activity=True, timeout=0, include_text=False)["activity"]
    assert any("model completed" in event.get("message", "") for event in events)
    assert all("message" not in event for event in events if event["kind"] == "output")
