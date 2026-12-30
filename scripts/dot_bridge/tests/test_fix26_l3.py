# SPDX-License-Identifier: 0BSD
"""Offline delivery and discovery checks for 0.1.7."""

import json
import time

import pytest
from test_agent_tools import long_waits
from test_fix20_g2b import BODY, PAIR, call, start
from test_fix22_g3 import clients as clients
from test_fix22_g3 import exit_at, snapshot, spawn
from test_fix_f import finish_batch, tool, wait_ready
from test_qa_blind_fixes import write_catalog
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_w3_c import image_file, picture
from test_w3_c import managed as managed

from dot_bridge import agent_spec, capability_cache, mcp_stdio
from dot_bridge.result_files import extract_files


def test_four_finished(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("x" * 200)
    for name in ("op-cli", "op-tests", "op-rt", "op-vision"):
        call(d, "spawn", name=name, prompt="work")
    deadline = time.monotonic() + 5
    while d.team.jobs and time.monotonic() < deadline:
        time.sleep(0.01)
    result = tool(d, "wait", mine=True, all=True, include_text=False, timeout=2)
    out = result["structuredContent"]
    assert len(out["ready"]) == 4
    # Measure both copies with the server's JSON encoding, including the pinned calls.
    wire = mcp_stdio._wire_json(out)
    short_wire = result["content"][0]["text"]
    assert len(short_wire.encode()) <= len(wire.encode())
    for short, page in zip(json.loads(short_wire)["ready"], out["ready"], strict=True):
        assert short["name"] == page["name"] and short["status"] == page["status"]
        assert short["next_call"] == page["next_call"]
        detail = short["detail_call"]
        assert detail == dict(
            tool="worker_result",
            arguments=dict(
                name=page["name"], turn=page["turn"], expected_generation_id=page["generation_id"], verbose=True
            ),
        )
        assert call(d, "result", **detail["arguments"])["completion_id"] == page["completion_id"]
    # Each ready item now explicitly identifies its file delivery modes.
    assert all(page["delivery_modes"] == [] for page in out["ready"])
    timing_bytes = sum(len(f',"{key}":{page[key]}') for page in out["ready"] for key in ("queued_ms", "duration_ms"))
    capacity = ',"fork_capacity":{"limit":2,"running_now":0,"queued":0}'
    assert capacity in wire
    assert len(wire.encode()) - timing_bytes - len(capacity) <= 1800 + 4 * (
        len(',"delivery_modes":[]') + len("preview") - len("first")
    )
    for page in out["ready"]:
        assert page["next_call"]["arguments"]["expected_generation_id"] == page["generation_id"]
        assert {"name", "turn", "confirmed", "status", "total_bytes", "delivery"} <= page.keys()
        assert {"generation_id", "completion_id"} <= page.keys()
        timing = sum(len(f', "{key}": {page[key]}') for key in ("queued_ms", "duration_ms"))
        assert len(json.dumps(page)) - timing <= 450 + len(', "delivery_modes": []') + len("preview") - len("first")


def test_capabilities(dispatcher, tmp_path):
    d, _ = dispatcher
    rows = [
        dict(
            slug=f"gpt-6.{i}-astra",
            default_reasoning_level="low",
            supported_reasoning_levels=["low", "medium", "high", "xhigh", "max"],
            context_window=272000,
            max_context_window=872000,
        )
        for i in range(9)
    ]
    write_catalog(tmp_path / "home", rows)
    cap = call(d, "capabilities")
    listing = d.handle_message({"id": 2, "method": "tools/list"})["result"]
    print("cap", len(json.dumps(cap)), "tools", len(json.dumps(listing).encode()))
    assert len(json.dumps(listing).encode()) <= 8192
    assert len(cap["models"]) == 9 and "high" in cap["models"][0]["efforts"]
    extra_models = [m for m in cap["models"] if m["model"] != agent_spec.DEFAULT_MODEL]
    # Preserve the existing discovery budget, plus the requested receipt paths and default-selection metadata.
    assert len(json.dumps(cap["settings_paths"])) < 500 + len(', "verbose_requested": "ready[].settings.requested"')
    assert "freshness" not in cap
    assert len(json.dumps(cap)) - sum(len(json.dumps(m)) + 2 for m in extra_models) <= 3303 + 650
    assert extract_files(cap["file_example"])
    assert "batch" in agent_spec.SEND_DESCRIPTION and "turn" in agent_spec.SEND_DESCRIPTION
    formats = call(d, "capabilities", refresh=True)["return_formats"]
    assert "turn=2" in formats["follow_up"] and "turn=3" in formats["follow_up"]
    assert "@input" in formats["image_copy"]


def test_effort_exceptions(dispatcher, tmp_path):
    d, _ = dispatcher
    rows = [dict(slug=f"gpt-6.{i}-astra", supported_reasoning_levels=["low", "high"]) for i in range(12)]
    rows[1]["supported_reasoning_levels"] = ["low"]
    write_catalog(tmp_path / "home", rows)
    efforts = call(d, "capabilities", refresh=True)["model_efforts"]
    assert efforts[rows[1]["slug"]] == ["low"]
    assert efforts["*"] == ["low", "high"]


def test_slot(dispatcher, monkeypatch):
    d, _ = dispatcher
    monkeypatch.setattr(capability_cache, "capability_snapshot", lambda *a, **kw: pytest.fail("full refresh"))
    assert call(d, "capabilities", slot_only=True)["managed_slot"]["free"]


def test_hints():
    assert "--draft" not in agent_spec.DRAFT_HINT
    assert "extract_files" not in agent_spec.spawn_description()


def test_empty_files(dispatcher):
    d, b = dispatcher
    b.asb.script = respond(BODY)
    call(d, "spawn", name="job", prompt="work", files=[])
    wait_ready(d, ["job"])
    call(d, "send", name="job", message="more", files=[])
    wait_ready(d, ["job"])


def test_peer_list(clients):
    d, peer = clients(), clients()
    call(d, "spawn", name="job", prompt="private task")
    wait_ready(d, ["job"])
    assert "private task" in json.dumps(call(d, "list"))
    for compact in (True, False):
        view = call(peer, "list", compact=compact)["agents"][0]
        assert set(view) == {"owner_host", "name", "status", "age_s"}
    assert "Call worker_list" not in call(peer, "list", name="job")["agents"][0]["recovery"]
    exit_at(d, snapshot(d))
    orphan = call(peer, "list")["agents"][0]
    assert set(orphan) == {"owner_host", "name", "status", "age_s"}
    assert call(peer, "list", name="job", compact=True)["agents"][0]["next_call"]["tool"] == "worker_adopt"


def test_unchecked(dispatcher):
    d = start(dispatcher)
    wait_ready(d, ["team"])
    assert call(d, "result", name="team", extract_files=True)["manifest_checked"] is False


def test_inline_noop(dispatcher):
    d = start(dispatcher)
    wait_ready(d, ["team"])
    assert call(d, "result", name="team", extract_files=True, inline_artifacts=False)["written"]


def test_missing(dispatcher, tmp_path):
    d, b = dispatcher
    b.asb.script = respond(BODY)
    args = dict(name="job", prompt="work", outputs=["hello.txt", "other"], request_key="original")
    call(d, "spawn", **args)
    with long_waits(d):
        completed = tool(d, "wait", timeout=30)["structuredContent"]["ready"][0]
    for page in (
        completed,
        tool(d, "result", name="job")["structuredContent"],
        call(d, "list")["agents"][0],
        call(d, "spawn", **args),
    ):
        assert page["status"] == "outputs_incomplete"
        assert page["missing_outputs"] == ["other"]
        follow = page["next_call"]
        assert follow["tool"] == "worker_send" and follow["arguments"]["name"] == "job"
    assert tool(d, "result", name="job", extract_files=True)["isError"]
    assert not (tmp_path / "hello.txt").exists()
    b.asb.script = respond(BODY + "\n" + BODY.replace("hello.txt", "other"))
    call(d, "send", **follow["arguments"])
    assert wait_ready(d, ["job"])[0]["status"] == "completed"


def test_text_history(dispatcher):
    d = start(dispatcher)
    wait_ready(d, ["team"])
    call(d, "send", name="team", message="again", outputs=["hello.txt"])
    page = wait_ready(d, ["team"])[0]
    assert page["unchanged_since_turn"] == {"hello.txt": 1}
    assert tool(d, "result", name="team", extract_files=True, require_fresh=True)["isError"]
    dispatcher[1].asb.script = respond(BODY.replace("\nhello\n", "\nchanged\n"))
    call(d, "send", name="team", message="new", outputs=["hello.txt"])
    assert "unchanged_since_turn" not in wait_ready(d, ["team"])[0]
    assert call(d, "result", name="team", extract_files=True, require_fresh=True)["written"]


@pytest.mark.parametrize("stamp", [1, 4102444800, None])
def test_managed_history(clients, managed, monkeypatch, stamp):
    d = clients()
    original = managed.asb._exec

    def stamped(fs, argv, req):
        res = original(fs, argv, req)
        if argv[0] == "/usr/bin/python3":
            ns = time.time_ns() if stamp is None else stamp * 10**9
            res["stdout"] = res["stdout"].replace(" ", f":{ns} ", 1)
        return res

    monkeypatch.setattr(managed.asb, "_exec", stamped)
    spawn(d, ("first",))
    wait_ready(d, ["job"])
    call(d, "send", name="job", message="again", outputs=["first"])
    page = wait_ready(d, ["job"])[0]
    assert page["status"] == "completed"
    assert page.get("unchanged_since_turn") == ({"first": 1} if stamp is not None else None)
    export = tool(d, "result", name="job", export_artifacts=True, require_fresh=True, inline_artifacts=False)
    assert export["isError"] == (stamp is not None)


def test_omissions(dispatcher, tmp_path):
    d, b = dispatcher
    b.asb.script = lambda t, n, p: respond(
        BODY if "L" in p else BODY.replace("hello.txt", "right") + "\n" + BODY.replace("hello.txt", "old")
    )(t, n, p)
    call(d, "spawn", name="team", assignments=PAIR)
    wait_ready(d, ["team"], all=True)
    b.asb.script = respond(BODY.replace("hello.txt", "right"))
    call(d, "send", name="right", message="again")
    wait_ready(d, ["right"])
    result = call(d, "result", name="team", all=True, extract_files=True, dest="new")
    (note,) = result["omitted_from_earlier_turns"]
    assert note["paths"] == ["old"]
    (written,) = call(d, "result", **note["next_call"]["arguments"])["written"]
    assert written["path"].endswith("/old")
    dest = tmp_path / note["next_call"]["arguments"]["dest"]
    assert [p.name for p in dest.rglob("*") if p.is_file()] == ["old"]


def test_image_copy(dispatcher, tmp_path):
    d, b = dispatcher
    data = picture()
    b.asb.script = respond("seen")
    call(d, "spawn", name="vision", prompt="look", files=[dict(image_file(data), path="probe.png")])
    wait_ready(d, ["vision"])
    b.asb.script = respond("=== FILE: copy.png (base64) ===\n@input probe.png\n=== END FILE ===")
    call(d, "send", name="vision", message="return it", files=[dict(image_file(data), path="probe.png")])
    wait_ready(d, ["vision"])
    other = picture(compress_level=0)
    assert other != data
    call(d, "send", name="vision", message="replace", files=[dict(image_file(other), path="probe.png")])
    wait_ready(d, ["vision"])
    call(d, "result", name="vision", turn=2, extract_files=True)
    assert (tmp_path / "copy.png").read_bytes() == data
    call(d, "result", name="vision", turn=3, extract_files=True, dest="later")
    assert (tmp_path / "later/copy.png").read_bytes() == other


def test_compact_missing(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("skipped")
    call(d, "spawn", name="job", prompt="work", outputs=["missing"])
    with long_waits(d):
        page = tool(d, "wait", include_text=False, timeout=30)["structuredContent"]["ready"][0]
    timing = sum(len(f', "{key}": {page[key]}') for key in ("queued_ms", "duration_ms") if key in page)
    # H7c carries the failure decision in both representations. Bound its exact
    # contents and keep the original budget for the rest of the receipt.
    decision = dict(
        error="Declared FILE blocks missing.",
        suggested_action="Read 'job' turn 1 with worker_result.",
        retryable=False,
        retry_safe=False,
        outputs_incomplete=True,
    )
    assert {key: page[key] for key in decision} == decision
    assert len(json.dumps({k: v for k, v in page.items() if k not in decision})) - timing <= 500
    assert page["missing_outputs"] == ["missing"] and page["status"] == "outputs_incomplete"
    assert page["next_call"]["tool"] == "worker_result" and page["next_call"]["arguments"]["ack"]
    read = tool(d, "result", **page["next_call"]["arguments"])["structuredContent"]
    assert read["text"] == "skipped" and read["next_call"]["tool"] == "worker_send"
    assert "confirmed" in page and "total_bytes" in page


def test_member_scope(dispatcher):
    d, b = dispatcher
    b.asb.script = respond(BODY)
    call(d, "spawn", name="team", assignments=PAIR)
    wait_ready(d, ["team"], all=True)
    b.asb.script = respond(BODY.replace("\nhello\n", "\nnew\n"))
    call(
        d,
        "send",
        name="left",
        message="new",
        outputs=["hello.txt"],
        files=[dict(image_file(picture()), path="probe.png")],
    )
    assert "unchanged_since_turn" not in wait_ready(d, ["left"])[0]
    call(d, "send", name="right", message="new", outputs=["hello.txt"])
    assert "unchanged_since_turn" not in wait_ready(d, ["right"])[0]
    b.asb.script = respond("=== FILE: copy.png (base64) ===\n@input probe.png\n=== END FILE ===")
    call(d, "send", name="right", message="copy")
    wait_ready(d, ["right"])
    assert tool(d, "result", name="right", extract_files=True)["isError"]


def test_history_rejects_subset(dispatcher):
    d = start(dispatcher)
    wait_ready(d, ["team"])
    call(d, "send", name="team", message="more", outputs=["other"])
    tool(d, "wait", timeout=2)
    result = call(d, "result", name="team", last_successful=True)
    assert result["turn"] == 1 and result["manifest_checked"] is False


def test_unknown_timestamp(clients):
    d = clients()
    spawn(d, ("first",))
    wait_ready(d, ["job"])
    page = call(d, "result", name="job")
    assert page["freshness_unknown"] == ["first"] and "unchanged_since_turn" not in page
    assert tool(d, "result", name="job", export_artifacts=True, require_fresh=True)["isError"]


def test_fresh_checks_all_blocks(dispatcher, tmp_path):
    d, b = dispatcher
    other = BODY.replace("hello.txt", "other")
    d = start(dispatcher, body=BODY + "\n" + other)
    wait_ready(d, ["team"])
    b.asb.script = respond(BODY.replace("\nhello\n", "\nchanged\n") + "\n" + other)
    call(d, "send", name="team", message="update", outputs=["hello.txt"])
    wait_ready(d, ["team"])
    args = dict(name="team", extract_files=True, require_fresh=True, expected_files=["hello.txt", "other"])
    assert tool(d, "result", **args)["isError"]
    assert not (tmp_path / "hello.txt").exists()


def test_managed_block_must_match_capture(clients, managed, monkeypatch, tmp_path):
    d = clients()
    original = managed.asb._exec

    def stamp(fs, argv, req):
        result = original(fs, argv, req)
        if argv[0] == "/usr/bin/python3":
            result["stdout"] = result["stdout"].replace(" ", f":{time.time_ns()} ", 1)
        return result

    monkeypatch.setattr(managed.asb, "_exec", stamp)
    managed.asb.script = respond(BODY)
    spawn(d, ("hello.txt",))
    wait_ready(d, ["job"])
    assert call(d, "result", name="job", export_artifacts=True, dest="real", require_fresh=True)["written"]
    assert tool(d, "result", name="job", extract_files=True, dest="stale", require_fresh=True)["isError"]
    assert not (tmp_path / "stale").exists()


def test_adopt_complete_text(clients, managed):
    d, peer = clients(), clients()
    managed.asb.script = respond(BODY)
    call(d, "spawn", name="job", prompt="work", outputs=["hello.txt"])
    wait_ready(d, ["job"])
    exit_at(d, snapshot(d))
    summary = call(peer, "adopt", name="job")["recovery_summary"]
    assert not summary["files_to_rescue"]
    assert summary["safe_completions"] == [dict(name="job", turn=1)]


def test_repair_once(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("missing")
    call(d, "spawn", name="job", prompt="work", outputs=["hello.txt"])
    original = wait_ready(d, ["job"])[0]
    args = original["next_call"]["arguments"]
    assert args["request_key"]
    b.asb.script = respond(BODY)
    call(d, "send", **args)
    wait_ready(d, ["job"], include_text=False)
    assert call(d, "send", **args)["replayed"]
    nxt = call(d, "result", name="job", turn=1)["next_call"]
    assert nxt["tool"] == "worker_result" and nxt["arguments"]["turn"] == 2
    assert call(d, "result", **nxt["arguments"])["text"] == BODY
    assert len(b.asb.added) == 2


def test_unsubmitted_image(dispatcher, monkeypatch, tmp_path):
    from dot_bridge.errors import BridgeError

    d, b = dispatcher
    data = picture()
    b.asb.script = respond("seen")
    call(d, "spawn", name="job", prompt="look", files=[dict(image_file(data), path="probe.png")])
    wait_ready(d, ["job"])

    def refused(*a, **kw):
        raise BridgeError("not sent", code="worker_unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(d.team, "_run_dots", refused)
        call(
            d,
            "send",
            name="job",
            message="second",
            files=[dict(image_file(picture(compress_level=0)), path="probe.png")],
        )
        wait_ready(d, ["job"])
    b.asb.script = respond("=== FILE: copy.png (base64) ===\n@input probe.png\n=== END FILE ===")
    call(d, "send", name="job", message="copy")
    wait_ready(d, ["job"])
    assert tool(d, "result", name="job", extract_files=True)["isError"]
    assert not (tmp_path / "copy.png").exists()


def test_mixed_question_and_missing(dispatcher, tmp_path):
    d, b = dispatcher
    b.asb.script = lambda t, n, p: respond(
        BODY if "left" in p or p.endswith("\nL") else "What to write?\n" + BODY.replace("hello.txt", "c")
    )(t, n, p)
    call(d, "spawn", name="team", assignments=[PAIR[0], dict(PAIR[1], expect_input=True)], outputs=["hello.txt", "y"])
    finish_batch(d, "team")
    page = wait_ready(d, ["team"], all=True, include_text=False)[0]
    left, right = page["assignments"]
    assert left["missing_outputs"] == ["y"] and left["status"] == "outputs_incomplete"
    assert right["status"] == "needs_input" and right["question"]
    assert right["next_call_template"]["arguments"]["expected_generation_id"] == page["generation_id"]
    assert tool(d, "result", name="team", all=True, extract_files=True)["isError"]
    assert not (tmp_path / "hello.txt").exists()


def test_compact_claim(dispatcher):
    d = start(dispatcher, batch=True)
    finish_batch(d, "team")
    page = wait_ready(d, ["team"], all=True, include_text=False)[0]
    for row in [page, *page["assignments"]]:
        assert row["generation_id"] == page["generation_id"]
        assert row["completion_id"] and row["fallback"] is False
    assert call(d, "result", name="team", expected_completion_id=page["completion_id"], ack=True)["claimed"]


def test_compact_pinned_reuse(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("missing")
    call(d, "spawn", name="job", prompt="work", outputs=[f"long-missing-path-{i}" for i in range(15)])
    page = wait_ready(d, ["job"], include_text=False)[0]
    args = page["next_call"]["arguments"]
    assert page["next_call"]["tool"] == "worker_result" and args["expected_generation_id"] == page["generation_id"]
    assert call(d, "close", name="job")["status"] == "unread_results"
    assert call(d, "close", name="job", discard_unread=True)["status"] == "closed"
    call(d, "spawn", name="job", prompt="new")
    wait_ready(d, ["job"])
    assert tool(d, "result", **args)["structuredContent"]["code"] == "generation_mismatch"
    pin = dict(expected_generation_id=page["generation_id"])
    for op, opts in (("adopt", dict(name="job")), ("list", dict(name="job")), ("wait", dict(names=["job"], timeout=0))):
        assert tool(d, op, **opts, **pin)["structuredContent"]["code"] == "generation_mismatch"


def test_compact_flags_and_question():
    from dot_bridge.advice import guidance

    base = dict(
        name="job",
        turn=1,
        generation_id="g",
        completion_id="c",
        fallback=True,
        partial=True,
        status="needs_input",
        settings_mismatch={"context_window": {"requested": 100, "confirmed": 50}},
    )
    for length in (427, 500, 501):
        decision = guidance(dict(name="job", id="g", items=[dict(name="job", question="?" * length)]))
        row = agent_spec.wait_receipt(dict(base, **decision))
        assert row["partial"] and row["fallback"] and "context_window" in row["settings_mismatch"]
        assert row["next_call_template"]["arguments"]["expected_generation_id"] == "g"
        assert row["question"] == "?" * length and row["next_call_template"]["tool"] == "worker_send"
        batch = agent_spec.wait_receipt(
            dict(base, name="batch", assignments=[dict(base, **decision)], settings_mismatch={}, **decision)
        )
        assert batch["next_call_template"] == row["next_call_template"] and batch["question"] == row["question"]
        assert not agent_spec.wait_receipt(dict(base, question="Answered", question_current=False)).get("next_call")


def test_compact_multiple_managed():
    for letter in ("a", "b"):
        name = letter * 64
        page = dict(
            name=name,
            turn=1,
            status="outputs_incomplete",
            outputs_incomplete=True,
            generation_id=letter * 32,
            completion_id=letter * 32 + ":1:" + name,
            capture={"active": False},
            missing_outputs=["p" * 150],
            next_call=dict(
                tool="worker_result",
                arguments=dict(
                    name=name,
                    turn=1,
                    export_artifacts=True,
                    expected_generation_id=letter * 32,
                    allow_partial=True,
                    dest="rescued-" + name,
                ),
            ),
        )
        row = agent_spec.wait_receipt(page)
        args = row["next_call"]["arguments"]
        assert args == dict(
            name=name,
            turn=1,
            expected_generation_id=page["generation_id"],
            export_artifacts=True,
            allow_partial=True,
            dest="rescued-" + name,
        )
        assert row["completion_id"] == page["completion_id"] and row["missing_outputs"] == page["missing_outputs"]


def test_large_inline_on_request(dispatcher):
    d = start(dispatcher)
    wait_ready(d, ["team"])
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        info = row["turns"][0]["settings"]["confirmed"]["team"]
        info["artifacts"] = d.team.artifacts.collect(row, "team", [], [("large.bin", b"a" * 1000001)])
        d.team._save(row)
    args = dict(name="team", export_artifacts=True)
    assert len(tool(d, "result", **args)["content"]) == 1
    assert len(tool(d, "result", **args, overwrite=True, inline_artifacts=True)["content"]) == 2


def test_manifest_filename_never_retries(clients, tmp_path):
    d = clients()
    spawn(d, ["exists.txt"])
    wait_ready(d, ["job"])
    result = tool(
        d, "result", name="job", turn=1, export_artifacts=True, allow_partial=True, expected_files=["summary.txt"]
    )
    refusal = result["structuredContent"]
    assert result["isError"] and "summary.txt" in refusal["error"]
    assert not refusal.get("next_call") and not (tmp_path / "exists.txt").exists()


def test_export_collision_keeps_root_and_selection(clients, tmp_path):
    d = clients()
    first, second = tmp_path / "root0", tmp_path / "root1"
    first.mkdir()
    second.mkdir()
    d.team.client_roots = (first, second)
    (second / "x").write_bytes(b"original")
    spawn(d, ["pkg/y", "pkg/x"])
    wait_ready(d, ["job"])
    args = dict(name="job", turn=1, root_index=1, export_artifacts=True, allow_partial=True, strip_prefix="pkg")
    refusal = tool(d, "result", **args)["structuredContent"]
    assert not refusal.get("next_call") and not refusal.get("written")
    assert all(word in refusal["error"] for word in ("'x'", "dest", "overwrite=true"))
    assert not list(first.iterdir()) and list(second.iterdir()) == [second / "x"]
    assert (second / "x").read_bytes() == b"original"
    assert len(call(d, "result", **args, dest="new")["written"]) == 2
    assert (second / "new/x").read_bytes() == b"pkg/x"


@pytest.mark.parametrize("other", ["hello.txt", "HELLO.txt", "hello.txt/child"])
def test_declared_path_conflict(clients, managed, tmp_path, other):
    owner, peer = clients(), clients()
    managed.asb.script = respond(BODY + "\n" + BODY.replace("hello.txt", other).replace("\nhello\n", "\nsecond\n"))
    call(owner, "spawn", name="job", prompt="work", outputs=["hello.txt"])
    for page in (wait_ready(owner, ["job"])[0], tool(owner, "result", name="job")["structuredContent"]):
        assert page["status"] == "outputs_incomplete" and page["manifest_checked"] is False
        assert "conflict" in page["error"]
    assert tool(owner, "result", name="job", extract_files=True, allow_partial=True)["isError"]
    assert not (tmp_path / "hello.txt").exists()
    exit_at(owner, snapshot(owner))
    summary = tool(peer, "adopt", name="job")["structuredContent"]["recovery_summary"]
    assert not summary["safe_completions"]


@pytest.mark.parametrize("keyed", [False, True])
def test_submission_argument_names(dispatcher, keyed):
    d, b = dispatcher
    b.asb.script = respond(BODY)
    tasks = [dict(PAIR[0], files=[dict(path="only", content="private")]), PAIR[1]]
    args = dict(name="job", assignments=tasks, files=[dict(path="shared", content="source")], outputs=["hello.txt"])
    if keyed:
        args["request_key"] = "initial"
    call(d, "spawn", **args)
    finish_batch(d, "job")
    saved = snapshot(d)["original_calls"]["1"]
    if not keyed:
        assert len(bytes.fromhex(saved.pop("replay_key"))) == 16
    assert saved == dict(
        tool="spawn",
        required=sorted(args),
        members={t["name"]: sorted(t) for t in tasks},
        model_inputs={"left": {"effort": "high"}, "right": {}},
    )
    send = dict(name="right", message="more", files=[], outputs=["hello.txt"], root_index=0)
    call(d, "send", **send)
    finish_batch(d, "job", 2)
    follow = snapshot(d)["original_calls"]["2"]
    assert len(bytes.fromhex(follow.pop("replay_key"))) == 16
    assert follow == dict(tool="send", required=sorted(send))


def test_arguments_before_dispatch_and_in_queue(dispatcher, monkeypatch):
    from threading import Event

    d, b = dispatcher
    b.asb.script = respond(BODY)
    entered, release = Event(), Event()
    run = d.team._run_dots

    def pause(*args):
        entered.set()
        assert release.wait(10)
        return run(*args)

    monkeypatch.setattr(d.team, "_run_dots", pause)
    first = dict(name="job", prompt="work", outputs=["hello.txt"], files=[dict(path="source", content="private")])
    second = dict(name="job", message="follow", files=[], root_index=0, queue_timeout_s=60)
    try:
        call(d, "spawn", **first)
        assert entered.wait(5)
        call(d, "send", **second)
        pending = snapshot(d)
        assert pending["submissions"]["1"]["job"]["state"] == "prepared"
        for number, args in [("1", first), ("2", second)]:
            assert pending["original_calls"][number].pop("arguments") == {k: v for k, v in args.items() if k != "files"}
        first_key, second_key = (pending["original_calls"][n]["replay_key"] for n in ("1", "2"))
        assert first_key != second_key and all(len(bytes.fromhex(k)) == 16 for k in (first_key, second_key))
        assert pending["original_calls"] == {
            "1": dict(tool="spawn", required=sorted(first), model_inputs={"job": {}}, replay_key=first_key),
            "2": dict(tool="send", required=sorted(second), replay_key=second_key),
        }
    finally:
        release.set()
    wait_ready(d, ["job"], n=2)
    assert snapshot(d)["original_calls"] == pending["original_calls"]


@pytest.mark.parametrize("include_text", [False, True])
def test_wait_after_answer(clients, managed, include_text):
    owner, peer = clients(), clients()
    managed.asb.script = respond("Which fruit?")
    call(owner, "spawn", name="job", prompt="choose", expect_input=True)
    assert wait_ready(owner, ["job"])[0]["status"] == "needs_input"
    exit_at(owner, snapshot(owner))
    call(peer, "adopt", name="job")
    managed.asb.script = respond("Pear confirmed")
    call(peer, "send", name="job", message="Pear")
    finish_batch(peer, "job", 2)
    with long_waits(peer):
        result = tool(peer, "wait", names=["job"], timeout=30, include_text=include_text)
    envelope = result["structuredContent"]
    assert envelope.get("status") == "completed" and not envelope["counts"].get("needs_input")
    assert envelope["ready"][0]["question_current"] is False
    assert envelope["ready"][-1]["status"] == "completed"
    assert "Which fruit?" in call(peer, "result", name="job", turn=1)["text"]


def test_wait_only_counts_current_batch_questions(clients, managed):
    owner, peer = clients(), clients()
    tasks = [dict(name=h, prompt=h + "?") for h in ("left", "right")]
    call(owner, "spawn", name="job", assignments=tasks, expect_input=True)
    finish_batch(owner, "job")
    wait_ready(owner, ["job"], all=True)
    call(owner, "send", name="left", message="yes")
    finish_batch(owner, "job", 2)
    exit_at(owner, snapshot(owner))
    call(peer, "adopt", name="job")
    with long_waits(peer):
        envelope = call(peer, "wait", names=["job"], timeout=30, include_text=False)
    assert envelope["status"] == "needs_input" and envelope["counts"]["needs_input"] == 1
    left, right = envelope["ready"][0]["assignments"]
    assert left["question_current"] is False and right["status"] == "needs_input"
