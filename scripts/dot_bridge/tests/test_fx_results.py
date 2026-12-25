# SPDX-License-Identifier: 0BSD
"""Results, waits and refusals of workers must be true and name the next step."""

import pytest
from test_fix20_g2b import call
from test_fix_f import tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_worker_plane import done

from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.errors import BridgeError
from dot_bridge.worker_plane import WorkerPool

FENCE = chr(96) * 3


def run(dispatcher, body, **spawn):
    d, bundle = dispatcher
    bundle.asb.script = respond(body)
    call(d, "spawn", name="job", prompt="work", **spawn)
    return d, wait_ready(d, ["job"])[0]


# --- quoted file markers (#177) ---


@pytest.mark.parametrize(
    "body",
    [
        "The tool prints\n=== FILE: ...\n=== END ===\nlines.",
        "hello\n== END = x\nbye",
        f"Example:\n{FENCE}text\n=== FILE: a.txt ===\nfoo\n{FENCE}",
        "A truncated example:\n=== FILE: a.txt ===\nfoo",
        "It ends with\n=== END FILE ===",
    ],
)
def test_quoted_markers_are_text(dispatcher, tmp_path, body):
    d, ready = run(dispatcher, body)
    pages = [ready, call(d, "result", name="job"), call(d, "result", name="job", save_to="answer")]
    for page in pages:
        assert page["status"] == "completed" and not page.get("error") and "files_incomplete" not in page
        assert "count as text" in page["marker_warning"]
    assert pages[1]["text"] == body and (tmp_path / "answer").read_text(encoding="utf-8") == body
    assert call(d, "list", name="job")["agents"][0]["status"] == "completed"
    for partial in (False, True):
        refused = tool(d, "result", name="job", extract_files=True, allow_partial=partial)
        assert refused["isError"] and refused["structuredContent"]["error_code"] == "result_file_refused"


@pytest.mark.parametrize(
    "quote",
    [
        "The tool prints\n=== FILE: ...\n=== END ===\nlines.\n",
        "Quoted\n=== FILE: other.txt ===\nno end\n",
        "Quoted\n=== END = x\n",
        "Quoted\n=== END FILE: other.txt ===\n",
        '=== FILE: "other.txt ===\n',
        "=== FILE: photo.png ===\nnot a picture\n=== END FILE ===\n",
    ],
)
def test_only_declared_paths_count(dispatcher, tmp_path, quote):
    body = quote + "=== FILE: out.txt ===\nbody\n=== END FILE ===\ntail"
    d, ready = run(dispatcher, body, outputs=["out.txt"])
    assert ready["status"] == "completed" and ready["manifest_checked"] and "files_incomplete" not in ready
    assert call(d, "result", name="job")["text"] == body
    saved = call(d, "result", name="job", extract_files=True, expected_files=["out.txt"])
    assert [item["path"] for item in saved["written"]] == ["out.txt"]
    assert (tmp_path / "out.txt").read_bytes() == b"body\n"


def test_damaged_declared_file_names_the_repair(dispatcher):
    d, ready = run(dispatcher, "=== FILE: ...\n=== FILE: out.txt ===\nbody", outputs=["out.txt"])
    page = call(d, "result", name="job", ack=True)
    for view in (ready, page):
        assert view["status"] == "outputs_incomplete" and view["files_incomplete"] == ["out.txt"]
        assert "out.txt" in view["error"]
    assert page["next_call"]["tool"] == "agent_send" and page["next_call"]["arguments"]["outputs"] == ["out.txt"]


def test_incomplete_always_names_a_step(dispatcher):
    body = "=== FILE: saved.txt ===\nsaved\n=== END FILE ===\n=== FILE: lost.txt ===\npartial"
    d, ready = run(dispatcher, body)
    assert ready["status"] == "outputs_incomplete" and ready["next_call"]
    call(d, "result", name="job", ack=True)
    for page in (call(d, "result", name="job"), call(d, "list", name="job")["agents"][0]):
        assert page["next_call"]["tool"] == "agent_send", page
        assert "lost.txt" in page["next_call"]["arguments"]["message"]
    # The repair itself fails: the answer can only be accepted as it is, and the advice ends there.
    call(d, "send", **page["next_call"]["arguments"])
    wait_ready(d, ["job"])
    page = call(d, "result", name="job", ack=True)
    assert page["turn"] == 2 and page["status"] == "outputs_incomplete"
    assert page["next_call"]["tool"] == "agent_result" and page["next_call"]["arguments"]["allow_partial"]
    page = call(d, "result", **page["next_call"]["arguments"])
    assert page["next_call"]["tool"] == "agent_close"
    assert call(d, "close", **page["next_call"]["arguments"])["name_free"]


# --- a turn that ended without an answer is a state, not an argument error ---


def ended(dispatcher, monkeypatch, code):
    d, bundle = dispatcher
    if code == "remote_failure":
        bundle.asb.script = lambda thread, turn, text: [done(thread, turn, "TURN_STATUS_FAILED")]
    elif code == "interrupted":
        bundle.asb.script = lambda thread, turn, text: [done(thread, turn, "TURN_STATUS_INTERRUPTED")]
    else:

        def refuse(*args, **kwargs):
            raise BridgeError("Refused.", code=code)

        monkeypatch.setattr(WorkerPool, "acquire", refuse)
    call(d, "spawn", name="job", prompt="work", outputs=["out.txt"])
    wait_ready(d, ["job"])
    return d


@pytest.mark.parametrize("code", ["dot_worker_limit", "worker_lost", "stream_lost", "remote_failure", "interrupted"])
@pytest.mark.parametrize(
    "options",
    [dict(save_to="answer"), dict(extract_files=True), dict(export_artifacts=True), dict(turn=1, snapshot=True)],
)
def test_failed_turn_answers_a_poller_with_its_state(dispatcher, monkeypatch, tmp_path, code, options):
    d = ended(dispatcher, monkeypatch, code)
    plain = call(d, "result", name="job")
    first = call(d, "result", name="job", **options)
    assert first["status"] == plain["status"] == "failed" and first["error_code"] == plain["error_code"]
    assert plain["error"] in first["error"] and first["turn"] == 1
    assert first["retryable"] is False and first.get("next_call") == plain.get("next_call")
    assert first["suggested_action"] == plain["suggested_action"] and "Delivery complete" not in first["error"]
    if "snapshot" not in options:
        assert first["written"] == []
    if "save_to" in options:
        assert "no answer text" in first["error"]
    assert call(d, "result", name="job", **options) == first
    assert not (tmp_path / "answer").exists()
    # Nothing was refused, so the ledger must not count another failure.
    rows = AnalyticsLedger(d.team.root.parent.parent).read_records()
    assert not [row for row in rows if row.get("request_kind") == "result"]


def test_unaccepted_draft_names_the_call_that_saves_it(dispatcher, tmp_path):
    d, _ = run(dispatcher, "half")
    with d.team.lock:
        row = d.team._load(d.team._path("job"))
        row["turns"][-1].update(status="failed", error_code="worker_failed")
        d.team._save(row)
    refused = tool(d, "result", name="job", save_to="draft")
    page = refused["structuredContent"]
    assert refused["isError"] and page["error_code"] == "worker_failed" and page["status"] == "failed"
    assert page["turn"] == 1 and page["retryable"] is False and page["written"] == []
    assert call(d, "result", **page["next_call"]["arguments"])["written"]
    assert (tmp_path / "draft").read_text() == "half"


def test_wrong_turn_is_still_an_argument_error(dispatcher):
    d, _ = run(dispatcher, "done")
    page = tool(d, "result", name="job", turn=7)["structuredContent"]
    assert page["error_code"] == "validation_error" and page["available_turns"] == [1]
    assert "latest turn is 1" in page["error"]
