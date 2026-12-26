# SPDX-License-Identifier: 0BSD
"""QA9 sequences through the offline MCP dispatcher."""

import json
import threading
import time
from concurrent.futures import CancelledError

import pytest
from test_fix20_g2b import call
from test_fix22_g3 import clients as clients
from test_fix22_g3 import exit_at, snapshot, spawn
from test_fix_f import finish_batch, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_w3_c import managed as managed

from dot_bridge.errors import BridgeError
from dot_bridge.worker_plane import WorkerPool, worker_startup


def reject(*args):
    raise BridgeError("Inherited turn count unverified.", code="worker_unavailable")


@pytest.mark.parametrize("cloud", [True, False])
def test_rejected_start(clients, managed, monkeypatch, cloud):
    d = clients()
    args = dict(name="job", prompt="prepare", request_key="initial", outputs=["first"])
    if cloud:
        args.update(environment="managed", allow_writes=True, files=[dict(path="first", content="first")])
    with monkeypatch.context() as patch:
        patch.setattr(WorkerPool, "_inherited_turns", reject)
        call(d, "spawn", **args)
        page = wait_ready(d, ["job"])[0]
    first = call(d, "list", name="job")["agents"][0]
    managed.asb.script = respond("=== FILE: first ===\nfirst\n=== END FILE ===")
    assert page["error_code"] == "worker_unavailable" and "Inherited turn" in page["error"]
    assert not page.get("outputs_incomplete")
    pin = dict(name="job", turn=1)
    if cloud:
        refused = tool(d, "result", **pin, export_artifacts=True, inline_artifacts=False)["structuredContent"]
        assert refused["error_code"] == "worker_unavailable" and not refused.get("written")
    step = first.get("next_call") or first["next_call_template"]
    if step["tool"] == "worker_spawn":
        call(d, "spawn", **(args | step["arguments"]))
        assert wait_ready(d, ["job"])[0]["status"] == "completed"
    else:
        assert step["tool"] == "worker_close" and "history" in first["suggested_action"]
    assert call(d, "result", **pin)["error"] == page["error"]


@pytest.mark.parametrize("adopted", [False, True])
def test_rejected_close(clients, monkeypatch, adopted):
    d = clients()
    monkeypatch.setattr(WorkerPool, "_inherited_turns", reject)
    args = dict(
        name="job",
        environment="managed",
        allow_writes=True,
        prompt="prepare",
        files=[dict(path="first", content="first")],
        outputs=["first"],
        request_key="initial",
    )
    call(d, "spawn", **args)
    first = wait_ready(d, ["job"])[0]
    call(d, "spawn", **(args | (first.get("next_call") or first["next_call_template"])["arguments"]))
    second = wait_ready(d, ["job"])[0]
    assert second["error"] == first["error"] and second["error_code"] == "worker_unavailable"
    assert second["next_call"]["tool"] == "worker_close"
    if adopted:
        # QA9 close archived the fork and lost its local slot-release receipt.
        stale = snapshot(d)
        stale.update(
            status="cleanup_pending",
            phase="retry container stop",
            released={"remote_archive": "confirmed", "container": None},
        )
        exit_at(d, stale)
        d = clients()
        call(d, "adopt", name="job", expected_generation_id=stale["id"])
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 90)
    view = call(d, "list", name="job", compact=True)["agents"][0]
    closed = call(d, "close", name="job", expected_generation_id=view["generation_id"])
    assert closed["name_free"] and closed["container"] == "not_provisioned"
    assert view["age_s"] >= 90 and view["error_code"] == "worker_unavailable"
    assert call(d, "capabilities", slot_only=True)["managed_slot"]["free"]
    replacement = call(d, "spawn", name="job", prompt="work", request_key="new")
    assert replacement["generation_id"] != closed["generation_id"]
    wait_ready(d, ["job"])


@pytest.mark.parametrize("ack", [True, False])
def test_cursor(dispatcher, ack):
    d, b = dispatcher
    b.asb.script = respond("x" * 26621)
    call(d, "spawn", name="job", prompt="journal")
    page = wait_ready(d, ["job"])[0]
    # A delayed or lost ack leaves a hole ahead of the contiguous prefix.
    gap = page["next_offset"]
    page = call(d, "result", name="job", turn=1, offset=2 * gap, ack=ack)
    assert page["next_call"]["arguments"]["offset"] == page["next_offset"]
    assert page["ack_gap"]["offset"] == gap
    while not page["eof"]:
        prior = page["next_offset"]
        page = call(d, "result", **page["next_call"]["arguments"])
        assert page["eof"] or page["next_offset"] > prior
    assert page["next_call"]["gap_fill"]
    page = call(d, "result", **page["next_call"]["arguments"])
    for _ in range(16):
        if not page.get("next_call"):
            break
        assert page["next_call"].get("gap_fill") or not page["eof"]
        page = call(d, "result", **page["next_call"]["arguments"])
    assert not page.get("next_call")


def test_batch_retry(dispatcher, monkeypatch):
    d, b = dispatcher
    args = dict(
        name="job",
        assignments=[dict(name=h, prompt=h) for h in ("hash", "reader", "cli", "tests")],
        request_key="proof",
    )
    with monkeypatch.context() as patch:
        patch.setattr(WorkerPool, "_inherited_turns", reject)
        call(d, "spawn", **args)
        finish_batch(d, "job")
    view = call(d, "list", name="job")["agents"][0]
    retry = args | view["next_call"]["arguments"]
    entered, resume = threading.Event(), threading.Event()

    def held(*args):
        entered.set()
        assert resume.wait(10)
        return respond("done")(*args)

    b.asb.script = held
    try:
        started = call(d, "spawn", **retry)
        assert entered.wait(5)
        progress = call(d, "wait", names=["job"], timeout=0, expected_generation_id=started["generation_id"])
        assert progress["next_call"]["tool"] == "worker_wait"
        for receipt in progress["ready"]:
            assert all(
                (item.get("next_call") or {}).get("tool") != "worker_spawn" for item in receipt.get("assignments", [])
            )
        assert call(d, "spawn", **retry)["turn"] == started["turn"]
    finally:
        resume.set()
    finish_batch(d, "job", 2)
    page = call(d, "result", name="job", turn=2)
    assert {p["name"] for p in page["assignments"] if p["status"] == "completed"} == {
        a["name"] for a in args["assignments"]
    }


def test_cancel_causes(dispatcher, monkeypatch):
    d, _ = dispatcher
    entered = threading.Event()

    def hold(*a, **kw):
        entered.set()
        assert worker_startup.get().stop.wait(8)
        raise CancelledError

    monkeypatch.setattr(WorkerPool, "acquire", hold)
    call(d, "spawn", name="job", prompt="journal")
    assert entered.wait(5)
    call(d, "send", name="job", message="queued", request_key="queued")
    call(d, "close", name="job")
    pages = wait_ready(d, ["job"], 2)
    for page in pages:
        reread = call(d, "result", name="job", turn=page["turn"])
        assert reread["error"] == page["error"] and reread["error_code"] == "cancelled"
        assert "cancel" in reread["error"].lower()
    assert len({p["error"] for p in pages}) == 2


def test_claim_text(clients):
    d, peer = clients(), clients()
    call(d, "spawn", name="job", prompt="reply")
    page = wait_ready(d, ["job"])[0]
    for client, winner in [(d, True), (peer, False)]:
        reply = tool(
            client,
            "result",
            name="job",
            turn=1,
            ack=True,
            expected_generation_id=page["generation_id"],
            expected_completion_id=page["completion_id"],
        )
        assert reply["structuredContent"]["claimed"] is winner
        text = reply["content"][0]["text"]
        assert (
            f"claimed={winner}" in text
            and page["generation_id"] in text
            and "turn=1" in text
            and "status=completed" in text
        )


@pytest.mark.parametrize("strict", [True, False])
def test_fresh_policy(clients, managed, monkeypatch, strict):
    d = clients()
    original = managed.asb._exec

    def stamped(fs, argv, req):
        res = original(fs, argv, req)
        if argv[0] == "/usr/bin/python3":
            res["stdout"] = res["stdout"].replace(" ", ":1000000000 ", 1)
        return res

    monkeypatch.setattr(managed.asb, "_exec", stamped)
    spawn(d, ("first",))
    wait_ready(d, ["job"])
    call(d, "result", name="job", turn=1, dest="initial", export_artifacts=True, inline_artifacts=False)
    call(d, "send", name="job", message="unchanged", outputs=["first"], require_fresh=strict)
    page = wait_ready(d, ["job"])[0]
    view = call(d, "list", name="job", compact=True)["agents"][0]
    assert page["stale_outputs"] == view["stale_outputs"] == ["first"]
    assert view["require_fresh"] is strict
    summary = call(d, "adopt", name="job", expected_generation_id=page["generation_id"])["recovery_summary"]
    assert any(x["turn"] == 2 and x["stale_outputs"] == ["first"] for x in summary["freshness_warnings"])
    if strict:
        assert not page["next_call"] and "fresh" in page["suggested_action"]
        assert tool(d, "result", name="job", turn=2, dest="loose", export_artifacts=True)["isError"]
    else:
        assert page["allowed_unchanged"] == ["first"]
        assert call(d, "result", **page["next_call"]["arguments"])["written"]


def test_pinned_capture(clients, managed, monkeypatch):
    d = clients()
    spawn(d, ("first",))
    wait_ready(d, ["job"])
    entered, resume = threading.Event(), threading.Event()
    original = managed.asb._exec

    def hold(fs, argv, req):
        if argv[0] == "/usr/bin/python3":
            entered.set()
            assert resume.wait(12)
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", hold)
    call(d, "send", name="job", message="again", outputs=["first"])
    try:
        assert entered.wait(8)
        for opts in ({}, dict(export_artifacts=True, dest="earlier", inline_artifacts=False)):
            page = call(d, "result", name="job", turn=1, **opts)
            assert page["turn"] == 1 and page["status"] == "completed"
            if opts:
                assert page["written"]
    finally:
        resume.set()


def test_closed_new_key(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("done")
    call(d, "spawn", name="job", prompt="work", request_key="original")
    wait_ready(d, ["job"])
    call(d, "close", name="job")
    reply = tool(d, "send", name="job", message="hello", request_key="after")
    assert "seven days" not in json.dumps(reply)
    assert "seven days" in json.dumps(tool(d, "spawn", name="job", prompt="work", request_key="original"))


def test_spawn_policy_and_adopting_pin(clients, managed, monkeypatch):
    d, adopter, peer = clients(), clients(), clients()
    managed.asb.script = respond("=== FILE: out ===\nx\n=== END FILE ===")
    args = dict(name="job", outputs=["out"])
    call(d, "spawn", **args, prompt="produce", require_fresh=True)
    wait_ready(d, ["job"])
    call(d, "send", **args, message="repeat")
    second = wait_ready(d, ["job"])[0]
    assert second["require_fresh"] and second["unchanged_since_turn"] == {"out": 1}
    denied = tool(d, "result", name="job", turn=2, extract_files=True, require_fresh=False)
    assert denied["isError"] and denied["structuredContent"]["written"] == []
    exit_at(d, snapshot(d))
    resume = threading.Event()
    recover = adopter.team._recover_snapshot

    def held(row):
        assert resume.wait(10)
        return recover(row)

    monkeypatch.setattr(adopter.team, "_recover_snapshot", held)
    try:
        pin = dict(name="job", expected_generation_id=second["generation_id"])
        call(adopter, "adopt", **pin)
        reply = call(peer, "result", **pin, turn=1, ack=True, extract_files=True, dest="pending")
        assert reply["turn"] == 1 and reply["error_code"] == "history_temporarily_unavailable"
        assert reply["written"] == [] and not reply.get("acknowledged")
    finally:
        resume.set()
