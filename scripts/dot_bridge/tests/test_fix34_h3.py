# SPDX-License-Identifier: 0BSD
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import call
from test_fix22_g3 import clients as clients
from test_fix22_g3 import exit_at, snapshot, spawn
from test_fix26_l4 import manager as manager
from test_fix32_f5 import MODEL
from test_fix_f import finish_batch, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_w3_a import pdf_text
from test_w3_c import managed as managed

from dot_bridge import agent_spec, agents
from dot_bridge.errors import ModelUnavailableError


def refuse_admission(asb, *, always=False):
    original = asb.add_user_message
    attempts = []

    def submit(thread, text, **kw):
        attempts.append(kw.get("model"))
        if always or len(attempts) == 1:
            raise ModelUnavailableError("model refused", rpc_code=3, method="AddUserMessage")
        return original(thread, text, **kw)

    asb.add_user_message = submit
    return attempts


@pytest.mark.parametrize("named", [False, True])
def test_first_refusal(dispatcher, tmp_path, named):
    d, bundle = dispatcher
    write_auth_json(tmp_path / "home")
    bundle.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    attempts = refuse_admission(bundle.asb)
    bundle.asb.script = respond("ok")
    call(d, "spawn", name="one", prompt="work", **({"model": MODEL} if named else {}))
    finish_batch(d, "one")
    result = call(d, "result", name="one", turn=1)
    assert len(attempts) == (1 if named else 2)
    assert call(d, "capabilities")["defaults"]["model_status"] == "refused"
    if not named:
        assert result["status"] == "completed"
        receipts = [
            result,
            call(d, "result", name="one", save_to="answer"),
            call(d, "list", name="one", compact=True)["agents"][0],
            call(d, "wait", names=["one"], timeout=0, include_text=False)["ready"][0],
            call(d, "wait", names=["one"], timeout=0)["agents"][0],
        ]
        for receipt in receipts:
            assert receipt["settings"]["default_substituted_from"] == MODEL


@pytest.mark.parametrize("tag,number", [("", 1), (" (base64)", 2)])
def test_copy_receipt(dispatcher, tmp_path, tag, number):
    d, bundle = dispatcher
    data = pdf_text() + b"%\xff"
    (tmp_path / "in.pdf").write_bytes(data)
    bundle.asb.script = respond(f"=== FILE: copy.pdf{tag} ===\n@input in.pdf\n=== END FILE ===")
    call(d, "spawn", name="one", prompt="copy", files=["in.pdf"])
    finish_batch(d, "one")
    if number == 2:
        call(d, "send", name="one", message="again")
        finish_batch(d, "one", 2)
    receipt = call(d, "result", name="one", turn=number, extract_files=True)
    assert (tmp_path / "copy.pdf").read_bytes() == data
    assert receipt["written"][0]["source_turn"] == 1


@pytest.mark.parametrize(
    "block,cause", [("=== FILE: o ===\n@input missing", "attachment"), ("=== FILE: o (base64) ===\n???", "base64")]
)
def test_copy_advice(dispatcher, block, cause):
    d, bundle = dispatcher
    bundle.asb.script = respond(block + "\n=== END FILE ===")
    call(d, "spawn", name="one", prompt="copy", outputs=["o"])
    finish_batch(d, "one")
    result = call(d, "result", name="one")
    assert cause in result["suggested_action"].lower()
    read = result["next_call"]
    if read["tool"] == "agent_result":
        result = call(d, "result", **read["arguments"])
    repair = result["next_call"]
    assert repair["tool"] == "agent_send"
    message = repair["arguments"]["message"].lower()
    assert "return the complete set of declared file blocks" in message and cause in message


def test_unconfirmed_cancel():
    from dot_bridge.worker_plane import settings_mismatch

    requested = {"context_window": 872000}
    assert not settings_mismatch(requested, dict(status="cancelled", context_window=258400))
    assert (
        agents._compact_one(
            dict(status="cancelled", model_accepted=False, context_window=258400, context_window_mismatch=True)
        )
        == "Settings unconfirmed because the turn was cancelled."
    )


def test_economy(dispatcher):
    d, bundle = dispatcher
    bundle.asb.script = respond("ok")
    names = ["one", "two", "three"]
    for name in names:
        call(d, "spawn", name=name, prompt="work")
        finish_batch(d, name)
    listing = call(d, "list", compact=True, mine=True)
    ready = call(d, "wait", names=names, timeout=0)
    assert len(listing["agents"]) == len(ready["ready"]) == 3
    sizes = [len(json.dumps(v, separators=(",", ":")).encode()) for v in (ready, listing)]
    print("ECONOMY", *sizes)
    assert all("confirmed" not in r.get("settings", {}) for r in ready["ready"])
    assert sizes[0] < 5200 and sizes[1] < 2200


def test_description():
    fields = next(fields for name, _, fields, *_ in agents.specs(lambda *args: args, None) if name == "agent_result")
    assert "offset or limit only that page" in fields["save_to"]["description"]


def test_queued_default(dispatcher, tmp_path, monkeypatch):
    from dot_bridge import dot_limits, dots_workers, model_health

    d, b = dispatcher
    home = tmp_path / "home"
    write_auth_json(home)
    b.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    b.asb.script = respond("ok")
    entered, release = threading.Event(), threading.Event()
    original = dots_workers.helper_settings

    def pause(row, name):
        if row.get("_kind") == "spawn" and name == "queued":
            entered.set()
            assert release.wait(5)
        return original(row, name)

    monkeypatch.setattr(dots_workers, "helper_settings", pause)
    call(d, "spawn", name="queued", prompt="work")
    try:
        assert entered.wait(5)
        model_health.observe(home, dot_limits.scope(home), MODEL, accepted=False)
    finally:
        release.set()
    finish_batch(d, "queued")
    result = call(d, "result", name="queued", turn=1)
    assert result["status"] == "completed" and MODEL not in result["confirmed"]
    assert result["settings"]["default_substituted_from"] == MODEL


def test_orphan_manifest(clients, managed):
    from dot_bridge import mcp_stdio

    owner, peer = clients(), clients()
    spawn(owner)
    wait_ready(owner, ["job"])
    row = snapshot(owner)
    plan = row["captures"]["1"]["job"]
    plan["items"].pop("second")
    plan.update(active=False, files_terminal="completed")
    row.update(turns=[], status="running", inflight={"1": ["job"]}, phase="capture")
    row.pop("partial_batch", None)
    exit_at(owner, row)
    result = call(peer, "result", name="job", turn=1)
    assert result["never_captured"] == ["second"]
    preview = mcp_stdio._answer_content("agent_result", dict(result, text="ANSWER"))[0]["text"]
    assert preview.index("second") < preview.index("ANSWER")


def test_adopter_controls(clients, managed, monkeypatch):
    owner, peer = clients(), clients()
    managed.asb.script = respond("ok")
    call(owner, "spawn", name="job", prompt="work")
    wait_ready(owner, ["job"])
    row = snapshot(owner)
    exit_at(owner, row)
    # Pause after the adopter reserves the generation but before the ownership commit.
    gate = threading.Event()
    original = peer.team._recover_snapshot

    def hold(original_row):
        gate.wait(10)
        return original(original_row)

    monkeypatch.setattr(peer.team, "_recover_snapshot", hold)
    try:
        adopted = call(peer, "adopt", name="job")
        assert adopted["permitted_actions"] == ["observe"]
        for interrupt in (False, True):
            reply = tool(peer, "send", name="job", message="next", interrupt=interrupt)["structuredContent"]
            assert reply["status"] == "recovering"
            assert reply["error_code"] == "recovering" and reply["retryable"] and reply["retry_after_s"] > 0
            assert reply["next_call"]["arguments"]["expected_generation_id"] == row["id"]
        wait = reply["next_call"]
        assert wait["tool"] == "agent_wait"
        observe = peer.team._observe

        def finish_recovery_at_wait(*args, **kwargs):
            gate.set()
            return observe(*args, **kwargs)

        monkeypatch.setattr(peer.team, "_observe", finish_recovery_at_wait)
        observed = call(peer, "wait", **wait["arguments"])
        assert any(item["status"] == "completed" for item in observed["ready"])
        call(peer, "send", name="job", message="continue", expected_generation_id=row["id"])
        finish_batch(peer, "job", 2)
        assert call(peer, "result", name="job", turn=2)["status"] == "completed"
    finally:
        gate.set()
        thread = peer.team._rescues.get(peer.team._path("job"))
        if thread:
            thread.join(10)


def test_pinned_supersession(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("ok")
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    for number in [2, 3]:
        call(d, "send", name="job", message="next")
        finish_batch(d, "job", number)
    row = snapshot(d)
    row["turns"][1].update(status="cancelled", follow_up="dropped", error_code="not_submitted", text="")
    row["dropped_turns"] = [2]
    row["original_calls"]["3"].update(retry_of=2, member="job")
    d.team._save(row)
    result = tool(d, "result", name="job", turn=2)["structuredContent"]
    assert result["next_call"] == dict(
        tool="agent_result", arguments=dict(name="job", turn=3, expected_generation_id=row["id"])
    )
    assert "turn 3" in result["suggested_action"] and "retry" not in result["suggested_action"].lower()
    assert result["follow_up"] == "superseded" and result["superseded_by"] == 3 and "dropped_turns" not in result


def test_stopped_gc(manager, monkeypatch):
    from dot_bridge import env_access, profiles
    from dot_bridge.errors import ValidationError

    worker = manager.start(draft=True)["worker"]
    row = manager.records()[worker]
    slot = manager._reservation(row)
    alias = slot.dir.name[:14]
    row.update(
        state="cleanup_pending",
        closed=True,
        last_phase="stopped",
        cleanup_since=1000000000,
        observed_at="2001-09-09T01:46:40+00:00",
    )
    manager._store(worker, row)
    live_status = manager.service.status
    status = Mock(return_value={"phase": "stopped"})
    monkeypatch.setattr(manager.service, "status", status)
    monkeypatch.setattr(env_access, "compute_root", lambda *_: slot.dir.parent)
    other = env_access.Environments(manager.home / "other", manager.backend, manager.asb)
    monkeypatch.setattr(
        profiles, "discover_profiles", lambda: [SimpleNamespace(codex_home=manager.home, name="original")]
    )
    foreign = other.gc(recheck=alias)
    assert foreign["cleanup"][alias]["owner_profile"] == "original" and slot.owns(worker)
    assert manager.gc(forget=worker, dry_run=True)["status"] == "would_forget" and slot.owns(worker)
    result = manager.gc(recheck=alias)
    report = result["unverified_stopped"][worker]
    assert report["age_s"] >= 86400 and not slot.owns(worker)
    assert manager.gc()["unverified_stopped"][worker]["age_s"] >= report["age_s"]
    monkeypatch.setattr(manager.service, "status", live_status)
    successor = manager.start(draft=True)["worker"]
    assert successor != worker and slot.owns(successor)
    monkeypatch.setattr(manager.service, "status", status)
    status.return_value = {"phase": "running"}
    with pytest.raises(ValidationError):
        manager.gc(forget=worker)
    assert worker in manager.records()
    status.return_value = {"phase": "stopped"}
    assert manager.gc(forget=worker)["status"] == "forgotten"
    assert worker not in manager.records()
    assert slot.owns(successor)


def test_second_refusal_is_terminal(dispatcher, tmp_path):
    d, b = dispatcher
    write_auth_json(tmp_path / "home")
    b.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    attempts = refuse_admission(b.asb, always=True)
    call(d, "spawn", name="one", prompt="work")
    finish_batch(d, "one")
    result = tool(d, "result", name="one", turn=1)["structuredContent"]
    assert len(attempts) == 2 and result["error_code"] == "model_unavailable"
    assert result["settings"]["reason"] == "model_unavailable"


def test_adopter_cannot_copy_previous_owners_attachment(clients, managed, tmp_path):
    owner, peer = clients(), clients()
    managed.asb.script = respond("=== FILE: copy.txt ===\n@input private.txt\n=== END FILE ===")
    call(owner, "spawn", name="job", prompt="copy", files=[dict(path="private.txt", content="private")])
    wait_ready(owner, ["job"])
    exit_at(owner, snapshot(owner))
    call(peer, "adopt", name="job")
    receipt = tool(peer, "result", name="job", turn=1, extract_files=True)
    assert receipt["isError"] and not (tmp_path / "copy.txt").exists()


def test_newer_acceptance_during_retry(dispatcher, tmp_path, monkeypatch):
    from dot_bridge import model_health

    d, bundle = dispatcher
    write_auth_json(tmp_path / "home")
    bundle.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    observe = model_health.observe

    def concurrent_success(home, key, model, *, accepted):
        observe(home, key, model, accepted=accepted)
        if not accepted:
            observe(home, key, model, accepted=True)

    monkeypatch.setattr(model_health, "observe", concurrent_success)

    refuse_admission(bundle.asb)
    bundle.asb.script = respond("ok")
    call(d, "spawn", name="first", prompt="work")
    finish_batch(d, "first")
    assert call(d, "result", name="first")["settings"]["default_substituted_from"] == MODEL
    assert call(d, "capabilities")["defaults"]["model_status"] == "verified"
    call(d, "spawn", name="later", prompt="work")
    finish_batch(d, "later")
    assert bundle.asb.added[-1]["model"] == MODEL
