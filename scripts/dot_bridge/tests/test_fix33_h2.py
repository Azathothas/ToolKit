# SPDX-License-Identifier: 0BSD
"""Offline regressions for round 10."""

import hashlib
from unittest.mock import Mock

from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import call
from test_fix22_g3 import clients as clients
from test_fix22_g3 import snapshot, spawn
from test_fix32_f4 import reject
from test_fix32_f5 import ALT, ERROR, MODEL
from test_fix_f import finish_batch, resolve_next_call, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_w3_c import managed as managed
from test_worker_plane import notif

from dot_bridge import agents, mcp_stdio
from dot_bridge.worker_plane import WorkerPool


def test_transfer_receipt(clients, managed):
    owner, collector, observer = clients(), clients(), clients()
    spawn(owner)
    wait_ready(owner, ["job"])
    row = snapshot(owner)
    plan = row["captures"]["1"]["job"]
    owner.team.artifacts._blob(row["id"], 1, plan["items"].pop("second")).write_bytes(b"broken")
    plan.update(active=True, collector=collector.team.session, current_file="second")
    collector.team.lease.acquire(timeout=0)
    with owner.team.lock:
        owner.team._save(row)
        owner.team.lease.release()
    for action in ("result", "adopt"):
        receipt = call(observer, action, name="job")
        if action == "result":
            assert receipt["capture"]["failures"]["second"]["cause"] == "in_progress"
        assert receipt["transfer_state"] == "in_progress"
        assert receipt["collector"] and 0 < receipt["retry_after_s"] <= 5
        assert receipt["files_to_rescue"][0]["paths"] == ["second"]
        assert receipt["files_to_rescue"][0]["files_done"] == 1
        assert receipt["retryable"]
        if action == "adopt":
            assert receipt["status"] == "recovering" and receipt["next_call"]["tool"] == "worker_wait"
            assert receipt["transfer_call"]["tool"] == "worker_result"
        else:
            assert receipt["next_call"]["tool"] == "worker_result"
    page = dict(status="outputs_incomplete", missing_outputs=["second"], text="DONE")
    text = mcp_stdio._answer_content("worker_result", page)[0]["text"]
    assert text.startswith("outputs_incomplete") and text.index("second") < text.index("DONE")


def test_repeated_member_rejections(dispatcher, monkeypatch):
    d, bundle = dispatcher
    bundle.asb.script = respond("done")
    tasks = [dict(name=h, prompt="original " + h) for h in ("left", "right")]
    args = dict(name="job", assignments=tasks, queue_timeout_s=1, request_key="original")
    with monkeypatch.context() as patch:
        patch.setattr(WorkerPool, "_inherited_turns", reject)
        call(d, "spawn", **args)
        finish_batch(d, "job")
        retry = call(d, "list", name="job")["agents"][0]["next_call"]
        call(d, "spawn", **(args | retry["arguments"]))
        finish_batch(d, "job", 2)
    for receipt in (
        call(d, "result", name="job"),
        call(d, "list", name="job", compact=True)["agents"][0],
        call(d, "wait", names=["job"], timeout=0),
    ):
        assert {i["name"] for i in receipt["unsent_members"]} == {"left", "right"}
        assert receipt["next_call"]["tool"] == "worker_spawn"
    for turn, target in enumerate(tasks, 3):
        current = call(d, "result", name="job")
        item = next(i for i in current["unsent_members"] if i["name"] == target["name"])
        assert item["proof"] == dict(submission="rejected", remote_turn_created=False, turn=2)
        retry = resolve_next_call(current, item)["arguments"]
        assert retry["assignments"] == [target] and retry["queue_timeout_s"] > 1
        call(d, "spawn", **retry)
        finish_batch(d, "job", turn)
        assert call(d, "result", name=target["name"], turn=turn)["text"] == "done"
        envelope = call(d, "wait", names=["job"], timeout=0)
        assert envelope["batch_counts"] == dict(completed=turn - 2, failed=4 - turn, cancelled=0)
        if turn == 3:
            assert [m["name"] for m in envelope["unsent_members"]] == ["right"]
            assert envelope["next_call"]["tool"] == "worker_spawn"
    final = call(d, "result", name="job")
    assert not final.get("unsent_members")
    assert final["batch_counts"] == dict(completed=2, failed=0, cancelled=0)


def test_partial_claim(clients, managed):
    d, claimant = clients(), clients()
    managed.asb.script = respond("yes")
    call(d, "spawn", name="job", assignments=[dict(name=h, prompt=h) for h in ("a", "b")])
    finish_batch(d, "job")
    member = call(d, "result", name="b", turn=1)
    winner = call(claimant, "result", name="b", turn=1, ack=True, expected_completion_id=member["completion_id"])
    reply = tool(d, "result", name="job", all=True, turn=1, ack=True)
    blocked = reply["structuredContent"]
    assert blocked["claimed"] is False and blocked["blocking_member"] == "b"
    assert blocked["claimed_by"] == winner["claimed_by"] and "claimed=False" in reply["content"][0]["text"]
    member = call(d, "result", name="a", turn=1)
    assert call(d, "result", name="a", turn=1, ack=True, expected_completion_id=member["completion_id"])["claimed"]


def test_preview_paging_and_queued_time(dispatcher):
    d, bundle = dispatcher
    bundle.asb.script = respond("abcdefghijkl")
    call(d, "spawn", name="job", prompt="read")
    preview = wait_ready(d, ["job"], include_text=False)[0]
    assert preview["delivery"] == "preview"
    page = call(d, "result", name="job", turn=1, ack=True)
    assert page["delivery"] == "first" and page["queued_ms"] >= 0
    page = call(d, "result", name="job", turn=1, ack=True, limit=3)
    body = page["text"]
    while not page["eof"]:
        assert page["next_call"]["arguments"]["limit"] == 3
        page = call(d, "result", **page["next_call"]["arguments"])
        body += page["text"]
    assert body == "abcdefghijkl"


def test_export_receipts(clients, managed, tmp_path):
    d = clients()
    spawn(d)
    wait_ready(d, ["job"])
    args = dict(name="job", turn=1, dest="saved", export_artifacts=True)
    earlier = call(d, "result", **args)["written"]
    for options in ({}, dict(dest="alternate", allow_partial=True, unpublished_only=True)):
        repeat = call(d, "result", **(args | options))
        assert repeat["written"] == [] and repeat["already_published"] == earlier
        for entry in earlier:
            assert hashlib.sha256((tmp_path / entry["path"]).read_bytes()).hexdigest() == entry["sha256"]
    (tmp_path / earlier[0]["path"]).write_bytes(b"changed")
    assert tool(d, "result", **args, unpublished_only=True)["isError"]


def test_managed_refusal_and_omission(clients, managed, tmp_path):
    d = clients()
    write_auth_json(tmp_path / "home")
    managed.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    managed.asb.script = respond("ok")
    call(d, "spawn", name="accepted", prompt="work", model=ALT)
    finish_batch(d, "accepted")
    managed.asb.script = lambda t, n, _: [notif("error", threadId=t, turnId=n, willRetry=False, error=ERROR)]
    call(
        d,
        "spawn",
        name="refused",
        prompt="work",
        environment="managed",
        model=MODEL,
        allow_writes=True,
        outputs=["missing"],
        files=[dict(path="input", content="read")],
    )
    waited = wait_ready(d, ["refused"])[0]
    for view in (waited, call(d, "list", name="refused")["agents"][0], call(d, "result", name="refused", turn=1)):
        assert view["error_code"] == "model_unavailable" and ALT in view["error"]
    assert tool(d, "result", name="refused", turn=1)["content"][0]["text"].startswith("model_unavailable")
    managed.asb.script = respond("ok")
    receipt = call(d, "spawn", name="replacement", prompt="work", environment="managed")
    assert receipt["settings"]["default_substituted_to"] == ALT


def test_close_and_terminal_reasons():
    row = dict(
        name="job",
        dropped_turns=[2, 4],
        helpers=["job"],
        turns=[dict(turn=2), dict(turn=3, status="completed"), dict(turn=4)],
        original_calls={"3": dict(retry_of=2, member="job")},
    )
    team = agents.AgentTeam
    receipt = team._closed_followups(row)
    assert receipt == dict(follow_up="dropped", dropped_turns=[4], superseded=[dict(turn=2, replaced_by=3)])
    row["dropped_turns"] = [2]
    assert team._closed_followups(row)["follow_up"] == "superseded"
    for status in ("failed", "cancelled", "interrupted"):
        page = dict(turn=1, status=status)
        team._apply_rescue(page, dict(next_call=None, suggested_action="Delivery complete."))
        assert status in page["suggested_action"]


def test_retry_roster_is_current(clients, managed, monkeypatch):
    d = clients()
    args = dict(
        name="job", prompt="prepare", request_key="key", environment="managed", allow_writes=True, outputs=["missing"]
    )
    with monkeypatch.context() as patch:
        patch.setattr(WorkerPool, "_inherited_turns", reject)
        call(d, "spawn", **args)
        rejected = wait_ready(d, ["job"])[0]
    row = snapshot(d)
    row.update(turn=2, status="queued", phase="queued", error=None, error_code=None)
    row["inflight"] = {"2": ["job"]}
    row["captures"]["2"] = {"job": dict(paths=["missing"])}
    d.team._save(row)
    current = call(d, "result", name="job")
    assert current["turn"] == 2 and current["status"] == "queued" and not current.get("error_code")
    view = d.team._view(row)
    assert rejected["error_code"] and not view.get("error") and not view.get("error_code")
    assert view["files_status"] == "not_attempted_yet" and not view["never_captured"]


def test_output_range_and_recovered_settings(dispatcher):
    d, _ = dispatcher
    refused = tool(d, "spawn", name="job", prompt="work", outputs=[])
    text = refused["content"][0]["text"]
    assert "1 to 32" in text and "omit outputs" in text
    assert "unconfirmed/xhigh" in agents._compact_one(dict(recovered=True, effort="xhigh"))
    turn = dict(turn=1, status="cancelled", error_code="cancelled", text="draft")
    assert "cancelled, cancelled" not in agents._unaccepted_draft(turn, dict(extract_files=True))


def test_replacement_survives_close_replay(clients, managed):
    owner, reader = clients(), clients()
    managed.asb.script = respond("ok")
    call(owner, "spawn", name="job", prompt="run")
    wait_ready(owner, ["job"])
    for message in ("queued", "replacement"):
        call(owner, "send", name="job", message=message)
        wait_ready(owner, ["job"])
    row = snapshot(owner)
    old = next(t for t in row["turns"] if t["turn"] == 2)
    old.update(status="cancelled", follow_up="dropped", error_code="not_submitted", text="")
    row["dropped_turns"] = [2]
    row["original_calls"]["3"].update(retry_of=2, member="job")
    owner.team._save(row)
    for client in (owner, reader):
        receipt = call(client, "close", name="job", expected_generation_id=row["id"])
        assert receipt["status"] == "closed" and receipt["follow_up"] == "superseded"
        assert receipt["superseded"] == [dict(turn=2, replaced_by=3)]
        assert not receipt.get("dropped_turns")


def test_pinned_page_with_background_work(dispatcher):
    from threading import Event

    d, bundle = dispatcher
    bundle.asb.script = respond("abcdefghij")
    call(d, "spawn", name="job", prompt="read")
    wait_ready(d, ["job"])
    first = call(d, "result", name="job", limit=3, ack=True)
    assert first["next_call"]["arguments"]["limit"] == 3
    entered, release = Event(), Event()

    def held(*args):
        entered.set()
        assert release.wait(10)
        return respond("later")(*args)

    bundle.asb.script = held
    try:
        call(d, "send", name="job", message="continue")
        assert entered.wait(5)
        page = call(d, "result", name="job", turn=1, limit=3, ack=True)
        assert not page["eof"] and page["next_call"]["arguments"]["offset"] == 3
        assert page["background_call"]["tool"] == "worker_wait"
        assert call(d, "result", **page["next_call"]["arguments"])["text"] == "def"
    finally:
        release.set()
