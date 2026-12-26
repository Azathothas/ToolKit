# SPDX-License-Identifier: 0BSD
import json
import os
import time

import pytest
from test_fix20_g2b import call
from test_fix22_g3 import clients as clients
from test_fix22_g3 import snapshot, spawn
from test_fix32_f4 import reject
from test_fix_f import finish_batch, resolve_next_call, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_w3_c import managed as managed

from dot_bridge import agents, retained_inputs
from dot_bridge.worker_plane import WorkerPool


def rejected_batch(dispatcher, monkeypatch, *, files=False):
    d, bundle = dispatcher
    bundle.asb.script = respond("ok")
    tasks = [dict(name=h, prompt=h) for h in ("left", "right")]
    args = dict(name="job", assignments=tasks, request_key="initial")
    if files:
        args["files"] = [dict(path="shared", content="SHARED-PAYLOAD")]
        tasks[1]["files"] = [dict(path="private", content="PRIVATE-PAYLOAD")]
    with monkeypatch.context() as patch:
        patch.setattr(WorkerPool, "_inherited_turns", reject)
        call(d, "spawn", **args)
        finish_batch(d, "job")
        page = call(d, "list", name="job")["agents"][0]
        step = page.get("next_call") or page["next_call_template"]
        call(d, "spawn", **(args | step["arguments"]))
        finish_batch(d, "job", 2)
    return d, args


def unsubmitted(d, name):
    view = call(d, "result", name="job")
    member = next(m for m in view["unsent_members"] if m["name"] == name)
    return resolve_next_call(view, member) or member["next_call_template"]


def test_transfer_terminal_projection_and_poll(clients, managed, monkeypatch):
    owner, peer = clients(), clients()
    spawn(owner)
    wait_ready(owner, ["job"])
    row = snapshot(owner)
    plan = row["captures"]["1"]["job"]
    plan.update(active=True, collector=owner.team.session, recollecting=True)
    owner.team._save(row)
    # Return the completed manifest snapshot while the live collector still owns
    # the transfer. This exercises the plain terminal-page path through MCP.
    with monkeypatch.context() as patch:
        patch.setattr(peer.team, "_capture_state", lambda *a, **kw: dict(available=True, files_status="complete"))
        first = call(peer, "result", name="job", turn=1)
    assert first["status"] == "running" and first["available"] is False
    plan.update(active=False)
    owner.team._save(row)
    done = call(peer, "result", **first["next_call"]["arguments"])
    assert done["available"] and done["status"] == "completed" and not done.get("transfer_state")


@pytest.mark.parametrize("state", ["partial_failure", "outputs_incomplete"])
@pytest.mark.parametrize("legacy", [False, True])
def test_counted_failure_has_inspection(dispatcher, monkeypatch, state, legacy):
    d, _ = dispatcher
    row = dict(
        name="job",
        id="gen",
        helpers=["left", "right"],
        turn=2,
        turns=[],
        status="failed",
        retry_inputs={"assignments": []},
        original_calls={"2": dict(tool="spawn", retry=True, retry_of=1, retry_members=["right"])},
    )
    if legacy:
        row.pop("retry_inputs")
    monkeypatch.setattr(
        type(d.team),
        "_roster_status",
        classmethod(lambda cls, _: dict(left=dict(status="completed", turn=1), right=dict(status=state, turn=2))),
    )
    decision = d.team._guidance(row)
    assert decision["batch_counts"]["failed"] == 1 and decision["next_call"]["arguments"]["name"] == "right"


def test_completed_member_has_own_advice(dispatcher, monkeypatch):
    d, _ = rejected_batch(dispatcher, monkeypatch)
    call(d, "spawn", **unsubmitted(d, "left")["arguments"])
    finish_batch(d, "job", 3)
    own = call(d, "result", name="left", turn=3, ack=True)
    assert not own.get("unsent_members") and (own.get("next_call") or {}).get("tool") != "worker_spawn"
    batch = call(d, "result", name="job")
    left = next(p for p in batch["assignments"] if p["name"] == "left")
    assert not left.get("unsent_members") and batch["unsent_members"][0]["name"] == "right"


@pytest.mark.parametrize("status", [None, "failed", "running"])
def test_close_requires_terminal_replacement(status):
    row = dict(
        name="job",
        helpers=["job"],
        dropped_turns=[1],
        turns=[dict(turn=1)],
        original_calls={"2": dict(retry_of=1, member="job")},
    )
    if status:
        row["turns"].append(dict(turn=2, status=status))
    assert agents.AgentTeam._closed_followups(row) == dict(follow_up="dropped", dropped_turns=[1])


def test_member_refusal_scope(clients, managed):
    d = clients()
    spawn(d)
    wait_ready(d, ["job"])
    row = snapshot(d)
    plan = row["captures"]["1"]["job"]
    plan["items"].clear()
    plan["paths"] = ["missing"]
    turn = row["turns"][0]
    turn.update(error_code="model_unavailable", status="failed")
    row["helpers"] = ["job", "other"]
    turn["settings"]["confirmed"].update(other=dict(status="failed", error_code="model_unavailable"))
    turn["settings"]["confirmed"]["job"].update(
        status="failed", error_code="input_upload_failed", error="Upload failed."
    )
    result = d.team._capture_state(row, 1, "job")
    assert result["answer_error_code"] == "input_upload_failed" and result["error_code"] != "model_unavailable"


@pytest.mark.parametrize("saving", [False, True])
@pytest.mark.parametrize("ack", [None, False, True])
def test_inspection_continuation(dispatcher, tmp_path, saving, ack):
    d, b = dispatcher
    b.asb.script = respond("abcdef")
    call(d, "spawn", name="job", prompt="read")
    finish_batch(d, "job")
    args = dict(name="job", turn=1, limit=2)
    if ack is not None:
        args["ack"] = ack
    page = call(d, "result", **args, **({"save_to": "first.txt"} if saving else {}))
    step = page["next_call"]["arguments"]
    assert bool(step.get("ack")) == bool(ack) and step["offset"] == 2 and step["limit"] == 2 and "save_to" not in step
    assert call(d, "result", **step)["text"] == "cd"
    if saving:
        assert (tmp_path / "first.txt").read_bytes() == b"ab"


@pytest.mark.parametrize("superseded", [False, True])
def test_pinned_failure_separates_retry(dispatcher, monkeypatch, superseded):
    d, _ = rejected_batch(dispatcher, monkeypatch)
    if not superseded:
        row = snapshot(d)
        row["original_calls"]["2"].pop("retry_of")
        old = row["turns"][0]
        old["submission_evidence"]["right"] = {"state": "admitted"}
        old["settings"]["confirmed"]["right"].update(
            status="failed", error_code="turn_timeout", diagnostics={"submission": "admitted"}
        )
        d.team._save(row)
    historical = call(d, "result", name="right", turn=1, ack=True)
    assert ("worker_unavailable" if superseded else "turn_timeout") in historical["suggested_action"]
    assert historical["background_call"]["tool"] == "worker_spawn" and not historical.get("retry_safe")
    assert (historical.get("next_call") or {}).get("tool") != "worker_spawn"


def test_active_summary_after_member_only_failure(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("done")
    call(d, "spawn", name="job", assignments=[dict(name=h, prompt=h) for h in ("left", "right")])
    finish_batch(d, "job")
    row = snapshot(d)
    row["turns"][0].update(status="partial_failure")
    row["turns"][0].pop("error_code", None)
    row["turns"][0]["settings"]["confirmed"]["right"].update(status="failed", error_code="turn_timeout")
    row.update(turn=2, status="running", phase="working", inflight={"2": ["right"]})
    d.team._save(row)
    cur = call(d, "result", name="job")
    assert cur["turn"] == 2 and cur["status"] == "running" and not cur.get("error_code")


@pytest.mark.parametrize("expire", [False, True])
def test_retry_attachment_custody(dispatcher, monkeypatch, expire):
    d, args = rejected_batch(dispatcher, monkeypatch, files=True)
    if expire:
        past = time.time() - retained_inputs.TTL_SECONDS - 1
        with d.team.lock:
            for blob in retained_inputs.input_blobs(d.team.root):
                os.utime(blob, (past, past))
            retained_inputs.sweep(d.team.root)
        assert not list(retained_inputs.input_blobs(d.team.root))
    step = unsubmitted(d, "right")
    serialized = d.team._path("job").read_text() + json.dumps(step)
    assert all(body not in serialized for body in ("SHARED-PAYLOAD", "PRIVATE-PAYLOAD"))
    assert set(step["attachments"]) == {"files", "assignments[].files"}
    assert set(step.get("required", [])) == (set(step["attachments"]) if expire else set())
    retry = step["arguments"]
    if expire:
        denied = tool(d, "spawn", **retry)
        assert denied["isError"] and snapshot(d)["turn"] == 2
        retry.update(
            files=args["files"], assignments=[dict(retry["assignments"][0], files=args["assignments"][1]["files"])]
        )
        wrong = dict(retry, files=[dict(path="shared", content="changed")])
        assert tool(d, "spawn", **wrong)["isError"] and snapshot(d)["turn"] == 2
    call(d, "spawn", **retry)
    finish_batch(d, "job", 3)
    assert set(snapshot(d)["input_text"]["3"]["right"]) == {"shared", "private"}
    assert call(d, "spawn", **retry)["replayed"]


def released(dispatcher, monkeypatch):
    from dot_bridge.errors import BridgeError
    from dot_bridge.worker_plane import worker_startup

    d, bundle = dispatcher
    bundle.asb.script = respond("left completed")
    pool = d.team._worker_pool(bundle)
    acquire = pool.acquire

    def reject_right(key, **kw):
        if kw["effort"] == "high":
            worker_startup.get().phase("queue")
            raise BridgeError("Queue expired.", code="queue_timeout")
        return acquire(key, **kw)

    args = dict(
        name="job",
        request_key="initial",
        assignments=[dict(name="left", prompt="ok", effort="low"), dict(name="right", prompt="again", effort="high")],
    )
    with monkeypatch.context() as patch:
        patch.setattr(pool, "acquire", reject_right)
        call(d, "spawn", **args)
        wait_ready(d, ["job"], all=True)
        step = call(d, "result", name="right", turn=1)["next_call"]
        call(d, "spawn", **(args | step["arguments"]))
        finish_batch(d, "job", 2)
    row = snapshot(d)
    assert row["turns"][0]["settings"]["confirmed"]["left"]["status"] == "completed"
    assert row["turns"][1]["helpers"] == ["right"]
    row.pop("retry_inputs", None)
    d.team._save(row)
    return d, args


def test_released_counts(dispatcher, monkeypatch):
    d, _ = released(dispatcher, monkeypatch)
    page = call(d, "wait", names=["job"], timeout=0)
    assert page["batch_counts"] == dict(completed=1, failed=1, cancelled=0)
    assert [m["name"] for m in page["unsent_members"]] == ["right"]


def test_released_single_target(dispatcher, monkeypatch):
    d, args = released(dispatcher, monkeypatch)
    step = unsubmitted(d, "right")["arguments"]
    assert tool(d, "spawn", **(args | step))["isError"] and snapshot(d)["turn"] == 2
    call(d, "spawn", **(args | step | dict(assignments=[args["assignments"][1]])))
    finish_batch(d, "job", 3)
    assert snapshot(d)["turns"][-1]["helpers"] == ["right"]


@pytest.mark.parametrize("batch", [False, True])
def test_compact_preview_wire(dispatcher, monkeypatch, batch):
    d, b = dispatcher
    b.asb.script = respond("yes")
    call(
        d,
        "spawn",
        name="job",
        **(dict(assignments=[dict(name=h, prompt=h) for h in ("a", "b")]) if batch else dict(prompt="x")),
    )
    finish_batch(d, "job")
    original = d.team._collect

    def strip_preview(pages, *args, **kwargs):
        for _, _, _, page in pages:
            page.pop("first_line", None)
        return original(pages, *args, **kwargs)

    monkeypatch.setattr(d.team, "_collect", strip_preview)
    ready = wait_ready(d, ["job"], include_text=False, all=True)[0]
    assert ready["delivery"] == "preview"
    assert call(d, "result", name="a" if batch else "job", turn=1, ack=True)["delivery"] == "first"


def test_compact_queue_time(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("yes")
    call(d, "spawn", name="job", prompt="run")
    ready = wait_ready(d, ["job"], include_text=False)[0]
    assert ready["queued_ms"] == call(d, "result", name="job", turn=1)["queued_ms"]


def test_legacy_export_provenance(clients, managed, tmp_path):
    d = clients()
    spawn(d)
    wait_ready(d, ["job"])
    args = dict(name="job", turn=1, export_artifacts=True, inline_artifacts=False)
    old = call(d, "result", **args, dest="old")["written"]
    row = snapshot(d)
    row.pop("publication_paths")
    d.team._save(row)
    other = tmp_path / "other"
    other.mkdir()
    for rec in old:
        path = tmp_path / rec["path"]
        (other / path.name).write_bytes(path.read_bytes())
    page = call(d, "result", **args, dest="other", unpublished_only=True)
    assert not page["written"] and not page.get("already_published")
    assert page["verified_existing"] and page["original_destination"] == "unknown"


def test_pre_release_inline_payload_is_scrubbed(dispatcher, monkeypatch):
    d, args = rejected_batch(dispatcher, monkeypatch, files=True)
    row = snapshot(d)
    row["retry_inputs"].update(files=args["files"], assignments=args["assignments"])
    d.team._save(row)
    with d.team.lock:
        retained_inputs.sweep(d.team.root)
    step = unsubmitted(d, "right")
    assert "PAYLOAD" not in json.dumps(step)
    assert "PAYLOAD" not in d.team._path("job").read_text()
    assert call(d, "spawn", **step["arguments"])["turn"] == 3
    finish_batch(d, "job", 3)


def test_close_checks_selected_member():
    row = dict(
        name="batch",
        helpers=["left", "right"],
        dropped_turns=[1],
        original_calls={"2": dict(retry_of=1, member="right")},
        turns=[
            dict(turn=1, retry_target="right"),
            dict(
                turn=2,
                status="partial_failure",
                settings=dict(confirmed=dict(left=dict(status="completed"), right=dict(status="failed"))),
            ),
        ],
    )
    assert agents.AgentTeam._closed_followups(row)["dropped_turns"] == [1]
    row["turns"][1]["settings"]["confirmed"]["right"] = dict(status="completed")
    assert agents.AgentTeam._closed_followups(row)["superseded"] == [dict(turn=1, replaced_by=2)]


def test_legacy_retry_checks_surviving_member_hashes(dispatcher, monkeypatch):
    d, args = rejected_batch(dispatcher, monkeypatch, files=True)
    row = snapshot(d)
    row.pop("retry_inputs")
    d.team._save(row)
    step = unsubmitted(d, "right")["arguments"]
    retry = args | step | dict(assignments=[args["assignments"][1]])
    wrong = dict(retry, assignments=[dict(retry["assignments"][0], files=[dict(path="private", content="different")])])
    assert tool(d, "spawn", **wrong)["isError"]
    assert snapshot(d)["turn"] == 2
    call(d, "spawn", **retry)
    finish_batch(d, "job", 3)
