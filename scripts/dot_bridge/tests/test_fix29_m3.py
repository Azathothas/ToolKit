# SPDX-License-Identifier: 0BSD
"""Offline regressions for start reconciliation, managed time and repeat reads."""

import time
from datetime import datetime

import pytest
from test_cloud_review import FILES, block_rpc, spawn, wait
from test_cloud_review import client as client
from test_fix20_g2b import call, start
from test_fix_f import server, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_worker_plane import done
from test_zero_setup import managed as managed

from dot_bridge.asb import ADMISSION_OUTCOMES, worker_startup
from dot_bridge.errors import AsbRpcError, BridgeError


@pytest.mark.parametrize("history", ["refused", "policy", "running", "completed", "offline", "foreign", "empty"])
def test_lost_start(dispatcher, history):
    d, bundle = dispatcher
    rpc = bundle.asb
    add = rpc.add_user_message
    sent, reads = [], []
    original, original_items = rpc.list_turns, rpc.list_items

    def lost(thread, text, **kwargs):
        sent.append((thread, kwargs["client_user_message_id"]))
        if history == "offline":
            raise OSError("connection closed")
        raise AsbRpcError("transport error")

    def turns(thread, **kwargs):
        if not sent or thread != sent[0][0]:
            return original(thread, **kwargs)
        if kwargs.get("sort_direction") == "desc":  # Exclude later pinned recovery probes.
            reads.append(thread)
        if history == "offline":
            raise OSError
        if history == "empty":
            return {"turns": []}
        if history in ("refused", "policy"):
            refused = next(k for k, v in ADMISSION_OUTCOMES.items() if v == "refused")
            row = dict(admissionOutcome=refused, clientUserMessageId=sent[0][1])
            if history == "policy":
                row["error"] = {"code": "cyberpolicy", "message": "service reason"}
            return {"turns": [row]}
        return {"turns": [dict(id="actual", status="completed" if history == "completed" else "in_progress")]}

    def items(thread, *, turn_id, **kwargs):
        assert thread == sent[0][0] and turn_id == "actual"
        mid = sent[0][1] if history in ("running", "completed") else "other"
        values = [{"userMessage": {"clientId": mid}}]
        if history == "completed":
            values.append({"agentMessage": dict(id="final", phase="final_answer", text="Recovered")})
        return {"items": values}

    rpc.add_user_message, rpc.list_turns, rpc.list_items = lost, turns, items
    args = dict(name="job", prompt="work", request_key="same", files=FILES, timeout_s=5)
    call(d, "spawn", **args)
    if history == "running":
        for _ in range(200):
            if reads or not d.team.jobs:
                break
            time.sleep(0.01)
        assert reads
        assert call(d, "list", compact=True)["agents"][0]["next_call"]["tool"] == "worker_wait"
        rpc.feed(sent[0][0]).put(done(sent[0][0], "actual"))
    page = wait_ready(d, ["job"], include_text=False)[0]
    assert len(sent) == 1 and reads == [sent[0][0]]
    if history in ("running", "completed"):
        assert page["status"] == "completed"
        if history == "completed":
            assert call(d, "result", name="job")["text"] == "Recovered"
    elif history == "policy":
        assert page["error_code"] == "cyber_policy" and not page["retry_safe"]
        assert "service reason" in page["error"]
        call(d, "spawn", **args)
        assert call(d, "result", name="job")["error_code"] == "cyber_policy"
        assert len(sent) == 1
    elif history == "refused":
        assert page["error_code"] == "not_submitted" and page["request_key_reusable"]
        assert page["terminal_state"] == "not_submitted"
        assert call(d, "result", name="job")["terminal_state"] == "not_submitted"
        assert page["retry_safe"] and page["retryable"]
        step = page["next_call_template"]
        assert step["tool"] == "worker_spawn" and step["required"] == ["files"]
        assert set(args) <= step["arguments"].keys() | set(step["required"])
        rpc.add_user_message = add
        rpc.list_items = lambda *a, **kw: {"items": []}

        rpc.list_turns, rpc.list_items = original, original_items
        call(d, "spawn", **(args | step["arguments"]))
        assert wait_ready(d, ["job"])[0]["status"] == "completed"
        assert len(rpc.added) == 1
    else:
        step = page["next_call"]
        assert step["tool"] == "worker_result" and step["arguments"]["verbose"]
        assert step["arguments"]["expected_generation_id"] == page["generation_id"]
        assert "may or may not have started" in page["suggested_action"]
        final = call(d, "result", **step["arguments"])
        assert final["next_call"] is None and not final["retry_safe"]
        assert "Inspect this turn" not in final["error"] and "worker_list" not in final["error"]
        assert "may or may not have started" in final["suggested_action"]
        assert not call(d, "list", compact=True)["agents"][0].get("next_call")
        assert reads == [sent[0][0]]


def test_staging_clock(client, managed, monkeypatch):
    entered, release = block_rpc(monkeypatch, managed.asb, "WriteFile")
    try:
        spawn(client, files=FILES, timeout_s=1)
        assert entered.wait(5)
        time.sleep(1.15)
        assert not managed.asb.interrupts
    finally:
        release.set()
    for _ in range(100):
        row = call(client, "list", compact=True)["agents"][0]
        if row.get("turn_deadline") or row["status"] == "failed":
            break
        time.sleep(0.01)
    pending = call(client, "wait", names=["ci"], timeout=0)["agents"][0]
    for view in (row, pending):
        assert view["staging_ms"] >= 1100
        assert 0 < view["time_left_s"] <= 1
        assert datetime.fromisoformat(view["turn_deadline"]).utcoffset().total_seconds() == 0
    page = wait(client)
    assert page["error_code"] == "turn_timeout" and page["text"] == "partial"
    for view in (page, call(client, "result", name="ci", verbose=True), call(client, "list")["agents"][0]):
        assert view["turn_deadline"] == row["turn_deadline"]
        assert view["staging_ms"] == row["staging_ms"] and "time_left_s" not in view


def test_delivery(dispatcher, tmp_path):
    d = start(dispatcher)
    preview = wait_ready(d, ["team"], include_text=False)[0]
    assert preview["delivery"] == "preview"
    first = call(d, "result", name="team", ack=True)
    assert first["delivery"] == "first" and first["completion_id"] == preview["completion_id"]
    page = call(d, "result", name="team", extract_files=True, dest="output")
    assert page["delivery"] == "reread"
    assert page["completion_id"] == first["completion_id"]
    peer = server(tmp_path, dispatcher[1])
    try:
        other = call(peer, "result", name="team")
        assert other["delivery"] == "redelivered"
        assert other["first_delivered_by"] == page["first_delivered_by"]
        assert page["legacy_delivery"] == "redelivered"
    finally:
        peer.close()


def test_refused_send(dispatcher):
    d = start(dispatcher)
    wait_ready(d, ["team"])
    rpc = dispatcher[1].asb
    rpc.add_error = BridgeError("refused", code="upstream_unavailable", details={"local": True})
    args = dict(name="team", message="more", request_key="same")
    call(d, "send", **args)
    page = wait_ready(d, ["team"])[0]
    assert page["retry_safe"] and page["request_key_reusable"]
    assert page["next_call"]["tool"] == "worker_send"
    rpc.add_error = None
    call(d, "send", **(args | page["next_call"]["arguments"]))
    assert wait_ready(d, ["team"])[0]["status"] == "completed"


def test_queue_refusal_retries_only_unsent_member(dispatcher, monkeypatch):
    d, bundle = dispatcher
    pool = d.team._worker_pool(bundle)
    acquire = pool.acquire

    def blocked(key, **kwargs):
        if kwargs["effort"] == "high":
            worker_startup.get().phase("queue")
            raise BridgeError("Queue expired.", code="queue_timeout")
        return acquire(key, **kwargs)

    args = dict(
        name="team",
        request_key="initial",
        assignments=[dict(name="left", prompt="one", effort="low"), dict(name="right", prompt="two", effort="high")],
    )
    with monkeypatch.context() as patch:
        patch.setattr(pool, "acquire", blocked)
        call(d, "spawn", **args)
        wait_ready(d, ["team"], all=True)
    page = call(d, "result", name="right", turn=1, verbose=True)
    diag = page["settings"]["confirmed"]["right"]["diagnostics"]
    assert page["retry_safe"] and page["retryable"] and not page["request_key_reusable"]
    assert all(page[k] == diag[k] for k in ("retry_safe", "retryable", "request_key_reusable"))
    step = page["next_call"]
    assert call(d, "spawn", **args)["next_call"] == step
    assert step["tool"] == "worker_spawn" and step["arguments"]["request_key"] != args["request_key"]
    call(d, "spawn", **(args | step["arguments"]))
    assert wait_ready(d, ["right"])[0]["status"] == "completed"
    assert len(bundle.asb.added) == 2


def test_compact_managed_receipt(client, managed):
    spawn(client, files=FILES, timeout_s=10)
    page = wait(client, include_text=False)
    assert page["status"] == "completed" and page["staging_ms"] >= 0
    assert datetime.fromisoformat(page["turn_deadline"]).utcoffset().total_seconds() == 0
    assert "time_left_s" not in page
    call(client, "send", name="ci", message="more", timeout_s=15)
    second = wait(client, include_text=False)
    assert second["staging_ms"] == 0 and second["turn_deadline"] > page["turn_deadline"]
