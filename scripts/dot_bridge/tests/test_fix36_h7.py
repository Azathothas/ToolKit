# SPDX-License-Identifier: 0BSD
"""H7 regressions at the MCP boundary with a local worker service."""

import json
import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import call
from test_fix21_k1 import orphan, snapshot
from test_fix22_g3 import clients as clients
from test_fix22_g3 import spawn as managed_spawn
from test_fix32_f5 import ALT, MODEL
from test_fix_f import finish_batch, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_w3_c import managed as managed

from dot_bridge import dot_limits, model_health
from dot_bridge.agent_spec import worker_tool
from dot_bridge.agents import _compact_one
from dot_bridge.mcp_stdio import _reports_failure


@contextmanager
def before_admission(d, monkeypatch):
    gate = threading.Event()
    run = d.team._run_dots

    def hold(*args, **kwargs):
        assert gate.wait(12)
        return run(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(d.team, "_run_dots", hold)
        try:
            yield
        finally:
            gate.set()


EARLY_SPAWN = dict(
    name="p13c-early", prompt="Return exactly FIRST.", request_key="early1", model="gpt-6.2-astra", effort="low"
)
EARLY_SEND = dict(name="p13c-early", message="Return exactly SECOND.", request_key="early2")


def crash_before_admission(root):
    from test_fix_f import server
    from test_qa_blind_fixes import make_bundle
    from test_worker_plane import FakeAsb

    owner = server(root, make_bundle(FakeAsb()), allow_codex=False, result_root=root)
    with pytest.MonkeyPatch.context() as patch, before_admission(owner, patch):
        pin = call(owner, "spawn", **EARLY_SPAWN)["generation_id"]
        assert call(owner, "send", **EARLY_SEND)["status"] == "queued"
        print(pin, flush=True)
        os._exit(37)  # Simulate a hard owner exit with its acceptance journal on disk.


def test_replay_spawn_then_queued_send(tmp_path, monkeypatch):
    from test_qa_blind_fixes import make_bundle
    from test_worker_plane import FakeAsb

    from dot_bridge.mcp_stdio import McpDispatcher
    from dot_bridge.profiles import resolve_profile

    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    child = subprocess.run([sys.executable, __file__, str(tmp_path)], capture_output=True, text=True, timeout=25)
    assert child.returncode == 37, child.stderr
    pin = child.stdout.strip().splitlines()[-1]
    b = make_bundle(FakeAsb())
    d = McpDispatcher(
        resolve_profile(codex_home=tmp_path / "home"),
        client_factory=lambda ctx: b,
        tool_set="workers",
        result_root=tmp_path,
    )
    d.handle_message({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "t", "version": "1"}}})
    b.asb.script = lambda thread, turn, text: respond("SECOND" if "SECOND" in text else "FIRST")(thread, turn, text)
    try:
        call(d, "adopt", name="p13c-early")
        page = call(d, "wait", names=["p13c-early"], timeout=10, verbose=True)
        for op, original, turn in [("spawn", EARLY_SPAWN, 3), ("send", EARLY_SEND, 4)]:
            step = page["next_call"]
            assert step == dict(tool=worker_tool(op), arguments=dict(original, expected_generation_id=pin)), page
            assert call(d, op, **step["arguments"])["turn"] == turn
            assert call(d, op, **step["arguments"])["replayed"]
            finish_batch(d, "p13c-early", turn)
            page = call(d, "wait", names=["p13c-early"], timeout=10, verbose=True)
            assert page["ready"][-1]["text"] == ("FIRST" if op == "spawn" else "SECOND")
        assert len(b.asb.added) == 2
        assert not page["next_call"] or page["next_call"]["tool"] == "worker_close"
    finally:
        d.close()


def refused(dispatcher, tmp_path):
    d, b = dispatcher
    home = tmp_path / "home"
    write_auth_json(home)
    b.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    for model, accepted in [(MODEL, False), (ALT, True)]:
        model_health.observe(home, dot_limits.scope(home), model, accepted=accepted)
    return d, b, home


def test_selection_stays_pinned(dispatcher, tmp_path, monkeypatch):
    d, b, home = refused(dispatcher, tmp_path)
    b.asb.script = respond("done")
    with before_admission(d, monkeypatch):
        initial = call(d, "spawn", name="team", prompt="FIRST")
        queued = call(d, "send", name="team", message="SECOND", request_key="second")
        model_health.observe(home, dot_limits.scope(home), MODEL, accepted=True)
    finish_batch(d, "team")
    finish_batch(d, "team", 2)
    assert [r["model"] for r in b.asb.added] == [ALT, ALT]
    assert queued["settings"]["reason"] == "model_unavailable"
    assert queued["effective_model"] == initial["effective_model"] == ALT
    for number in (1, 2):
        page = call(d, "result", name="team", turn=number, verbose=True)
        assert page["requested"].startswith(ALT)
        assert page["settings"]["selected_model"] == ALT
        assert page["settings"]["resolved_window"] == queued["resolved_context_window"]


@pytest.mark.parametrize("args", [dict(effort="turbo"), dict(context_window=1000)])
def test_validation_uses_selected_model(dispatcher, tmp_path, args):
    d, _, _ = refused(dispatcher, tmp_path)
    page = tool(d, "spawn", name="team", prompt="hi", **args)["structuredContent"]
    assert ALT in page["error"].split(". ")[0]


def test_effective_wait_outcome():
    page = dict(
        batch_counts=dict(completed=2, failed=0, cancelled=0),
        ready=[
            dict(status="failed", historical=True, superseded_by=2),
            dict(status="completed"),
        ],
    )
    _reports_failure("worker_wait", page)
    assert page["counts"] == page["batch_counts"]
    assert page["outcome"] == page["status"] == "completed"
    assert page["ready"][0]["outcome"] == "worker_failure"


def test_historical_read_during_recovery(clients, managed):
    d = clients()
    managed_spawn(d)
    wait_ready(d, ["job"])
    with d.team.lock:
        row = d.team._load(d.team._path("job"))
        row["captures"]["2"] = {"job": dict(paths=["first", "second"])}
        row["recovering"] = {
            "2": dict(
                turn=2, helpers=["job"], status="running", submission_evidence=row["turns"][0]["submission_evidence"]
            )
        }
        row.update(turn=2, status="running", phase="recovering", inflight={"2": ["job"]})
        d.team._save(row)
    live = call(d, "result", name="job", turn=2, snapshot=True)
    assert live["snapshot"] and live["generation_state"] == "recovering"
    assert live["recovery_wait"]["arguments"]["expected_generation_id"] == row["id"]
    for options in ({}, dict(export_artifacts=True, dest="copy", inline_artifacts=False)):
        reply = call(d, "result", name="job", turn=1, **options)
        assert reply["status"] == "completed"
        assert reply["generation_state"] == "recovering"
        assert reply["recovery_wait"]["arguments"]["expected_generation_id"] == row["id"]


def test_export_ack_and_ranges(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("abcdefghi")
    pin = call(d, "spawn", name="team", prompt="hi")["generation_id"]
    finish_batch(d, "team")
    page = call(d, "result", name="team", turn=1, save_to="text")
    assert "Acknowledge" in page["suggested_action"]
    assert page["next_call"]["arguments"] == dict(name="team", turn=1, ack=True, expected_generation_id=pin)
    page = call(d, "result", name="team", turn=1, offset=3, limit=2, ack=True)
    assert page["outstanding_ranges"] == [
        dict(action="read", offset=5, end=9),
        dict(action="acknowledge", offset=0, end=3),
    ]


def test_ack_after_artifact_export(clients, managed):
    d = clients()
    pin = managed_spawn(d)["generation_id"]
    wait_ready(d, ["job"], include_text=False)
    receipt = call(d, "result", name="job", turn=1, export_artifacts=True, dest="copy", inline_artifacts=False)
    assert receipt["written"]
    assert "Acknowledge" in receipt["suggested_action"]
    ack = receipt["next_call"]
    assert ack == dict(tool="worker_result", arguments=dict(name="job", turn=1, expected_generation_id=pin, ack=True))
    assert call(d, "result", **ack["arguments"])["acknowledged"]


def test_compact_wire(dispatcher, monkeypatch):
    d, b = dispatcher
    b.asb.script = respond("done")
    sizes = {}
    names = ["team", "rt", "essay", "img"]
    with before_admission(d, monkeypatch):
        call(d, "spawn", name="team", assignments=[dict(name=h, prompt=h) for h in ("core", "cli", "tests")])
        for name in names[1:]:
            call(d, "spawn", name=name, prompt="go")
        reply = tool(d, "list", mine=True, compact=True)
        sizes["list"] = len(json.dumps(reply, ensure_ascii=False, indent=1))
    for name in names:
        finish_batch(d, name)
    reply = tool(d, "wait", all=True, include_text=False)
    sizes["wait"] = len(json.dumps(reply, ensure_ascii=False, indent=1))
    print("H7 compact chars", sizes)
    # The times in a reply have more or fewer digits. The same reply was between 5998 and 6003 characters long.
    assert max(sizes.values()) < 1510 * len(names)


def test_fork_capacity(dispatcher, monkeypatch):
    d, b = dispatcher
    b.asb.script = respond("done")
    monkeypatch.setattr(d.team, "_fork_limit", lambda: 2)
    with before_admission(d, monkeypatch):
        page = call(d, "spawn", name="team", assignments=[dict(name=h, prompt=h) for h in ("one", "two", "three")])
        waiting = call(d, "wait", names=["team"], timeout=0)
        for receipt in (page, waiting):
            assert receipt["fork_capacity"] == dict(limit=2, running_now=2, queued=1)
        later = call(d, "spawn", name="later", prompt="go")
        assert later["fork_capacity"] == dict(limit=2, running_now=0, queued=1)
        targeted = call(d, "wait", names=["three"], timeout=0)
        assert targeted["fork_capacity"] == dict(limit=2, running_now=0, queued=1)


def test_cancelled_confirmation():
    assert "cancelled" in _compact_one(dict(status="cancelled", effort="low", settings_mismatch={"model": True}))


def test_batch_turn_labels(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("done")
    call(d, "spawn", name="team", assignments=[dict(name=h, prompt=h) for h in ("one", "two")])
    finish_batch(d, "team")
    call(d, "send", name="one", message="again")
    call(d, "send", name="two", message="again")
    finish_batch(d, "team", 3)
    result = call(d, "result", name="two", member_turn=2)
    assert result["batch_turn"] == result["turn"] == 3 and result["member_turn"] == 2


def test_split_five(dispatcher):
    d, _ = dispatcher
    msg = tool(d, "spawn", assignments=[dict(name=f"w{i}", prompt="go") for i in range(5)])
    assert "split" in msg["structuredContent"]["error"].lower()


def test_recover_multiple_queued_member_sends(dispatcher, monkeypatch):
    d, b = dispatcher
    b.asb.script = respond("done")
    members = ("right", "left")
    spawn = dict(name="team", request_key="start", assignments=[dict(name=h, prompt=h) for h in members])
    sends = [dict(name=h, message=f"follow {h}", request_key=f"send-{h}") for h in members]
    with before_admission(d, monkeypatch):
        pin = call(d, "spawn", **spawn)["generation_id"]
        for args in sends:
            assert call(d, "send", **args)["status"] == "queued"
        saved = snapshot(d)
    for n in range(1, 4):
        finish_batch(d, "team", n)
    orphan(d, saved)
    call(d, "adopt", name="team")
    page = call(d, "wait", names=["team"], timeout=1, verbose=True)
    for n, (op, original) in enumerate([("spawn", spawn), *(("send", args) for args in sends)], start=4):
        step = page["next_call"]
        assert step == dict(tool=worker_tool(op), arguments=dict(original, expected_generation_id=pin))
        if op == "send":
            other = next(h for h in members if h != original["name"])
            assert call(d, "result", name=other, turn=4)["next_call"] == step
        assert call(d, op, **step["arguments"])["turn"] == n
        finish_batch(d, "team", n)
        page = call(d, "wait", names=["team"], timeout=1, verbose=True)
    assert not page.get("pending_operations")
    assert page["counts"] == dict(completed=2, failed=0, cancelled=0)
    assert page["outcome"] == "completed"


if __name__ == "__main__":
    crash_before_admission(Path(sys.argv[1]))
