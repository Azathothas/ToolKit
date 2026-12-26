# SPDX-License-Identifier: 0BSD
"""Result exports and member labels say the actual cause and the right next call."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from test_fix_f import tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_worker_plane import done, notif

from dot_bridge.errors import BridgeError

GOOD = "=== FILE: ok.txt ===\nfirst\n=== END FILE ===\n"


def call(d, action, name="pair", **kwargs):
    return tool(d, action, name=name, **kwargs)["structuredContent"]


def _failing(draft=""):
    def script(thread, turn, text):
        delta = [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=draft)] if draft else []
        return [*delta, done(thread, turn, "TURN_STATUS_FAILED")]

    return script


def test_a_batch_without_any_answer_text_never_saves_a_label_only_draft(dispatcher, tmp_path):
    d, bundle = dispatcher
    bundle.asb.script = _failing()
    call(d, "spawn", assignments=[dict(name=n, prompt=n) for n in ("a1", "a2")])
    wait_ready(d, ["pair"], all=True)
    out = tool(d, "result", name="pair", save_to="draft", allow_partial=True)
    # The request was valid: the reply is the state of the ended turn, so a poller stops.
    assert out["isError"] is False
    refused = out["structuredContent"]
    assert refused["status"] == "failed" and refused["written"] == [] and refused["retryable"] is False
    assert "no answer text" in refused["error"], refused
    assert {m["name"] for m in refused["failed_members"]} == {"a1", "a2"}
    assert not (tmp_path / "draft").exists()
    extracted = call(d, "result", extract_files=True, allow_partial=True)
    assert "No files found" not in extracted["error"]
    assert "no answer text" in extracted["error"], extracted


def test_a_partial_draft_names_the_flag_that_saves_it(dispatcher, tmp_path):
    d, bundle = dispatcher
    bundle.asb.script = respond("half an answer")
    call(d, "spawn", prompt="go")
    wait_ready(d, ["pair"])
    with d.team.lock:
        # A turn that stopped with a draft for a reason other than a timeout or a lost stream.
        row = d.team._load(d.team._path("pair"))
        row["turns"][-1].update(status="failed", error_code="worker_failed")
        d.team._save(row)
    page = call(d, "result")
    assert page["status"] != "completed" and page["text"] == "half an answer", page
    refused = call(d, "result", save_to="draft")
    assert "allow_partial=true" in refused["error"] and "Use save_to" not in refused["error"], refused
    extract = call(d, "result", extract_files=True)
    assert "save_to=path and allow_partial=true" in extract["error"], extract
    saved = call(d, "result", save_to="draft", allow_partial=True)
    assert saved["written"] and (tmp_path / "draft").read_text() == "half an answer"


def test_export_and_dest_errors_name_the_real_mechanism(dispatcher):
    d, bundle = dispatcher
    bundle.asb.script = respond(GOOD)
    call(d, "spawn", prompt="go")
    wait_ready(d, ["pair"])
    # A direct worker's FILE block is not a managed checkpoint.
    export = call(d, "result", export_artifacts=True)
    assert "outputs=[paths]" in export["error"] and "extract_files=true" in export["error"], export
    assert "No files found" not in export["error"]
    dest = call(d, "result", dest="out")
    assert "export_artifacts" in dest["error"] and "save_to" in dest["error"], dest


def test_file_marker_and_expected_files_errors_are_specific(dispatcher):
    d, bundle = dispatcher
    bundle.asb.script = respond(GOOD + "x\n=== FILE broken.txt ===\n")
    call(d, "spawn", prompt="go")
    wait_ready(d, ["pair"])
    bad = call(d, "result", extract_files=True)
    assert bad["error_code"] == "result_file_refused"
    assert "'pair'" in bad["error"] and "line 5" in bad["error"] and "=== FILE broken.txt ===" in bad["error"], bad

    bundle.asb.script = respond(GOOD)
    call(d, "spawn", name="clean", prompt="go")
    wait_ready(d, ["clean"])
    mismatch = call(d, "result", name="clean", extract_files=True, expected_files=["ok.txt", "b.txt"])
    assert "missing: ['b.txt']" in mismatch["error"] and "extra: []" in mismatch["error"], mismatch


def test_a_first_pending_turn_recommends_agent_wait(dispatcher):
    d, bundle = dispatcher
    release = threading.Event()

    def slow(thread, turn, text):
        release.wait(10)
        return respond("late")(thread, turn, text)

    bundle.asb.script = slow
    try:
        call(d, "spawn", prompt="go")
        pending = call(d, "result", save_to="early")
        assert pending["status"] == "running" and pending["written"] == []
        assert pending["next_call"]["tool"] == "worker_wait"
    finally:
        release.set()
    wait_ready(d, ["pair"])


def test_a_wrong_input_root_is_an_input_refusal(dispatcher):
    d, _ = dispatcher
    refused = call(d, "spawn", prompt="go", files=["in.txt"], root_index=3)
    assert refused["error_code"] == "input_file_refused", refused


def test_a_batch_aborted_sibling_keeps_its_code_and_names_the_blocker():
    from dot_bridge import agents, dots_workers

    released = []

    class Pool:
        def acquire(self, key, **kwargs):
            if key.endswith(":bad"):
                raise BridgeError("no fork", code="worker_unavailable")
            return SimpleNamespace(binding=lambda: {"generation": 1}, route="dot_worker")

        def release(self, key, **kwargs):
            released.append(key)
            return {"remote_archive": "confirmed"}

    row = {
        "id": "g1",
        "name": "team",
        "helpers": ["good", "bad"],
        "turn": 1,
        "model": "gpt-6.3-astra",
        "effort": "xhigh",
        "timeout": 60,
        # A managed batch shares one container slot, so one failed start still stops it as a whole.
        "environment": {"mode": "managed"},
    }
    with pytest.raises(BridgeError):
        dots_workers.run_dot_workers(Pool(), row, "go", None, threading.Event(), lambda *a, **k: None)
    good = row["_diagnostics"]["good"]
    assert good["error_code"] == "batch_aborted" and good["blocked_by"] == "bad"
    assert row["_diagnostics"]["bad"]["error_code"] == "worker_unavailable"
    assert released == ["agent:g1:good"]
    text = agents._member_error_text({"error_code": "batch_aborted", "diagnostics": good})
    assert "'bad'" in text and "No Dot worker could be forked" not in text
