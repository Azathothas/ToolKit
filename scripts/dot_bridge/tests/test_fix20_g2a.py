# SPDX-License-Identifier: 0BSD
"""G2a. Exercise recovery through the offline MCP dispatcher."""

import pytest
from test_agent_tools import long_waits
from test_fix_f import finish_batch, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge import dots_workers
from dot_bridge.errors import BridgeError


def _start(dispatcher, **options):
    d, bundle = dispatcher
    bundle.asb.script = respond("done")
    assert not tool(d, "spawn", name="team", prompt="task", **options)["isError"]
    wait_ready(d, ["team"], all=True)
    return d


PAIR = [dict(name=name, prompt="go") for name in ("left", "right")]


def test_pinned_history(dispatcher):
    d = _start(dispatcher, assignments=PAIR)
    tool(d, "send", name="left", message="unrelated")
    wait_ready(d, ["left"])
    page = tool(d, "result", name="team", turn=1, all=True)["structuredContent"]
    assert page["later_turns"] == [2]
    assert page["next_call"] is None and not page.get("member_actions")
    assert {m["name"] for m in page["assignments"]} == {"left", "right"}
    for item in page["assignments"]:
        assert item["next_call"] is None
        args = dict(name=item["name"], turn=1, expected_generation_id=page["generation_id"])
        part = tool(d, "result", **args)["structuredContent"]
        assert part["turn"] == 1 and part["text"] == "done" and not part.get("next_call")
        assert part.get("later_turns", []) == ([2] if item["name"] == "left" else [])


def _failure(dispatcher, code, submission, text=""):
    d = _start(dispatcher)
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        turn = row["turns"][0]
        diag = dict(
            submission=submission,
            remote_turn_created={"admitted": True, "rejected": False}.get(submission),
            retryable=submission == "rejected",
            retry_safe=submission == "rejected",
            error_stage="start",
            next_call=dict(tool="worker_result", arguments=dict(name="team", turn=1, verbose=True)),
        )
        turn.update(status="failed", error_code=code, text=text, diagnostics=diag, error="Retry once; run doctor.")
        turn["settings"]["confirmed"]["team"].update(status="failed", error_code=code, diagnostics=diag)
        d.team._save(row)
    return d


@pytest.mark.parametrize(
    ("code", "submission"),
    [
        ("turn_timeout", "admitted"),
        ("asb_rpc_error", "unknown"),
        ("asb_rpc_error", "rejected"),
        ("worker_failed", "admitted"),
    ],
)
def test_guidance_terminates(dispatcher, code, submission):
    d = _failure(dispatcher, code, submission)
    call = dict(tool="worker_result", arguments=dict(name="team", turn=1))
    seen = []
    for _ in range(5):
        assert call not in seen
        seen.append(call)
        page = tool(d, call["tool"].partition("_")[2], **call["arguments"])["structuredContent"]
        if len(seen) == 1:
            assert "Retry once" not in page["error"]
            if submission != "rejected":
                assert not page["retry_safe"]
                if submission == "unknown":
                    assert page["next_call"] == dots_workers.read_call(
                        dict(id=page["generation_id"]), "team", 1, verbose=True, ack=True
                    )
                else:
                    assert page["next_call"] is None
        call = page["next_call"]
        if call is None:
            return
        if call.get("template"):
            assert submission == "rejected"
            call = dict(tool=call["tool"], arguments=dict(call["arguments"], message="task"))
    pytest.fail("guidance did not terminate")


@pytest.mark.parametrize("local", [False, True])
def test_admission_evidence(dispatcher, local):
    d = _start(dispatcher, assignments=PAIR)
    bundle = dispatcher[1]
    bundle.asb.add_error = BridgeError("refusal", code="upstream_unavailable", details={"local": local})
    send = dict(name="left", message="again", request_key="again", timeout_s=15)
    tool(d, "send", **send)
    wait_ready(d, ["left"])
    args = dict(name="left", turn=2, verbose=True)
    page = tool(d, "result", **args)["structuredContent"]
    refused = tool(d, "result", save_to="no", **args)["structuredContent"]
    if local:
        assert page["request_key_reusable"]
        assert page["next_call"]["arguments"]["request_key"] == send["request_key"]
        assert page["next_call"]["arguments"]["timeout_s"] == 15
        assert "same request_key" in refused["error"]
    else:
        assert page["submission"] == "unknown"
        replay = tool(d, "send", **send)["structuredContent"]
        for response in (page, replay, refused):
            assert "again" not in response["error"] and "Do not resend" in response["suggested_action"]
            assert response["next_call"] == dots_workers.read_call(
                dict(id=page["generation_id"]), "left", 2, verbose=True, ack=True
            )
            assert not response["retry_safe"]
        final = tool(d, "result", **page["next_call"]["arguments"])["structuredContent"]
        assert final["next_call"] is None and not final["retry_safe"]


@pytest.mark.parametrize("code", ["turn_timeout", "stream_lost"])
def test_save_draft(dispatcher, tmp_path, code):
    d = _failure(dispatcher, code, "admitted", "draft")
    dest = tmp_path / "answer"
    dest.write_text("original")
    args = dict(name="team", save_to="answer", overwrite=True)
    refusal = tool(d, "result", **args)
    assert refusal["isError"] and dest.read_text() == "original"
    assert "allow_partial=true" in refusal["structuredContent"]["error"]
    extract = tool(d, "result", **args, allow_partial=True, extract_files=True)
    assert extract["isError"] and "extract_files" in extract["structuredContent"]["error"]
    saved = tool(d, "result", **args, allow_partial=True)
    assert not saved["isError"] and dest.read_text() == "draft"
    assert saved["structuredContent"]["outcome"] == "usable_draft"


def test_valid_offset(dispatcher):
    d = _start(dispatcher)
    for offset in (4, 5):
        page = tool(d, "result", name="team", offset=offset, save_to="answer")["structuredContent"]
        assert "offset 0 to 3" in page["error"]


def test_outcomes(dispatcher):
    d = _failure(dispatcher, "asb_rpc_error", "unknown")
    result = tool(d, "result", name="team")
    assert result["structuredContent"]["outcome"] == "worker_failure"
    assert not result["isError"]
    refusal = tool(d, "result", name="missing")
    assert refusal["isError"] and refusal["structuredContent"]["outcome"] == "rpc_failure"


def test_bad_assignment(tmp_path):
    with pytest.raises(BridgeError) as caught:
        dots_workers.validate_dots(
            dict(assignments=[PAIR[0], dict(PAIR[1], model="typo")]),
            tmp_path,
            lambda: [dict(slug=dots_workers.DEFAULT_MODEL)],
        )
    assert all(x in str(caught.value) for x in ("assignments[1]", "right", "model", "worker_spawn"))


def test_member_close_and_retired_key(dispatcher):
    d = _start(dispatcher, assignments=PAIR, request_key="one")
    closed_member = tool(d, "close", name="left")["structuredContent"]
    assert closed_member["name_free"] and closed_member["status"] == "closed"
    assert tool(d, "result", name="right")["structuredContent"]["text"] == "done"
    tool(d, "close", name="team")
    member = tool(d, "send", name="left", message="hello")["structuredContent"]
    assert member["code"] == "closed_generation" and "request_key" not in member["error"]
    closed = tool(d, "send", name="team", message="hello", request_key="one")["structuredContent"]
    assert closed["code"] == "closed_generation"
    retired = tool(d, "spawn", name="team", prompt="work", request_key="one")["structuredContent"]
    assert retired["key_expires_at"] == closed["key_expires_at"]
    for page in (closed, retired):
        assert "seven days" in page["error"] and page["key_expires_at"].endswith("Z")


def test_unknown_wait_and_replay(dispatcher):
    d = _start(dispatcher)
    dispatcher[1].asb.add_error = BridgeError("timeout", code="asb_rpc_error")
    args = dict(name="team", message="another", request_key="second")
    tool(d, "send", **args)
    with long_waits(d):
        wait = tool(d, "wait", names=["team"], timeout=30, include_text=False)
    assert not wait["isError"] and wait["structuredContent"]["outcome"] == "worker_failure"
    page = wait["structuredContent"]["ready"][0]
    assert page["outcome"] == "worker_failure" and page["next_call"] == dots_workers.read_call(
        dict(id=page["generation_id"]), "team", 2, verbose=True, ack=True
    )
    replay = tool(d, "send", **args)["structuredContent"]
    assert replay["replayed"] and replay["outcome"] == "worker_failure"
    assert replay["next_call"] == page["next_call"]


def test_wait_does_not_repeat_itself(dispatcher):
    from test_worker_plane import notif

    d, b = dispatcher
    b.asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="draft")
    ]
    tool(d, "spawn", name="slow", prompt="task", timeout_s=1)
    # The turn timeout precedes publication. A wait that expires before publication correctly returns no draft.
    finish_batch(d, "slow")
    with long_waits(d):
        wait = tool(d, "wait", names=["slow"], timeout=30, include_text=False)
    page = wait["structuredContent"]["ready"][0]
    assert page["outcome"] == wait["structuredContent"]["outcome"] == "usable_draft"
    assert (page.get("next_call") or {}).get("tool") != "worker_wait"


def test_partial_flag_blocks_completed_draft(dispatcher, tmp_path):
    d = _start(dispatcher)
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        row["turns"][0]["settings"]["confirmed"]["team"]["text_complete"] = False
        d.team._save(row)
    denied = tool(d, "result", name="team", save_to="answer")
    assert denied["isError"] and not (tmp_path / "answer").exists()
    assert "allow_partial=true" in denied["structuredContent"]["error"]


def test_duplicate_assignment(dispatcher):
    d, _ = dispatcher
    error = tool(d, "spawn", name="team", assignments=[PAIR[0], PAIR[0]])["structuredContent"]["error"]
    assert all(x in error for x in ("assignments[0].name", "assignments[1].name", "left", "worker_spawn"))


def test_stale_retry_flags_do_not_override_unknown(dispatcher):
    row = dict(
        id="g",
        name="team",
        helpers=["a", "b"],
        workers={"a": {}},
        turns=[dict(turn=3, status="completed", parts={"a": "new"})],
    )
    info = dict(
        status="failed",
        error_code="asb_rpc_error",
        diagnostics=dict(submission="unknown", remote_turn_created=None, retry_safe=True, retryable=True),
    )
    turn = dict(turn=2, status="failed", assignment="a", settings=dict(confirmed={"a": info}))
    row["turns"].insert(0, turn)
    data = dispatcher[0].team._turn_advice(row, turn, verbose=True)
    assert not data["retry_safe"] and data["later_turns"] == [3]
    assert data["next_call"] == dots_workers.read_call(row, "a", 3, ack=True)
    row["turns"].pop()
    assert dispatcher[0].team._turn_advice(row, turn)["next_call"] == dots_workers.read_call(
        row, "a", 2, verbose=True, ack=True
    )


def test_no_sibling_evidence_for_legacy_row(dispatcher):
    row = dict(id="g", name="team", helpers=["a", "b"], workers={"a": {}})
    turn = dict(
        turn=1,
        status="failed",
        assignment="a",
        error_code="asb_rpc_error",
        diagnostics=dict(
            submission="rejected",
            remote_turn_created=False,
            retry_safe=True,
            retryable=True,
            helper_diagnostics=[{}, {}],
        ),
    )
    row["turns"] = [turn]
    data = dispatcher[0].team._turn_advice(row, turn, verbose=True)
    assert not data["retry_safe"] and data["next_call"] == dots_workers.read_call(row, "a", 1, verbose=True, ack=True)


def test_verbose_evidence_has_no_stale_calls(dispatcher):
    d = _failure(dispatcher, "asb_rpc_error", "unknown")
    result = tool(d, "result", name="team", turn=1, verbose=True)["structuredContent"]
    evidence = result["settings"]["confirmed"]["team"]["diagnostics"]
    assert evidence["submission"] == "unknown"
    assert "next_call" not in evidence and "suggested_action" not in evidence


def test_older_broadcast_key_is_not_a_member_key(dispatcher):
    diag = dict(submission="rejected", remote_turn_created=False, retryable=True, retry_safe=True)
    own = dict(status="failed", error_code="asb_rpc_error", diagnostics=diag)
    turn = dict(turn=2, status="failed", assignment="a", request_key_reusable=True, settings={"confirmed": {"a": own}})
    row = dict(id="g", name="team", helpers=["a", "b"], workers={"a": {}}, turns=[turn])
    advice = dispatcher[0].team._turn_advice(row, turn)
    assert not advice.get("request_key_reusable") and "fresh request_key" in advice["suggested_action"]


def test_rejected_broadcast(dispatcher):
    d = _start(dispatcher, assignments=PAIR)
    dispatcher[1].asb.add_error = BridgeError("refused", code="upstream_unavailable", details={"local": True})
    args = dict(name="team", message="again", request_key="broadcast", timeout_s=9)
    tool(d, "send", **args)
    wait_ready(d, ["team"], all=True)
    page = tool(d, "result", name="team", turn=2, all=True)["structuredContent"]
    assert page["request_key_reusable"] and page["retry_safe"]
    assert page["next_call"]["arguments"] == dict(args, expected_generation_id=page["generation_id"])
    assert {item["name"] for item in page["member_actions"]} == {"left", "right"}
    assert all(
        item["next_call_ref"] == "#/next_call" and not item["next_call"] and item["request_key_reusable"]
        for item in page["member_actions"]
    )
    dispatcher[1].asb.add_error = None
    assert tool(d, "send", **args)["structuredContent"]["turn"] == 3
    wait_ready(d, ["team"], all=True)
    old = tool(d, "result", name="team", turn=2, all=True)["structuredContent"]
    assert old["later_turns"] == [3] and not old.get("request_key_reusable")
    assert old["next_call"] is None and not old["retry_safe"]
    assert tool(d, "result", name="team", turn=3, all=True)["structuredContent"]["status"] == "completed"


def test_codex_bad_assignment(tmp_path):
    from types import SimpleNamespace

    from dot_bridge.arguments import codex_settings

    resolver = SimpleNamespace(
        get_catalog=lambda: [{"id": "known"}],
        resolve=lambda model, **kw: (model or "known", "medium", None),
    )
    with pytest.raises(BridgeError) as caught:
        codex_settings(resolver, dict(assignments=[PAIR[0], dict(PAIR[1], model="typo")]), tmp_path)
    assert all(x in str(caught.value) for x in ("assignments[1]", "right", "model", "worker_spawn"))


def test_direct_validator_duplicate(tmp_path):
    with pytest.raises(BridgeError) as caught:
        dots_workers.validate_dots(dict(assignments=[PAIR[0], PAIR[0]]), tmp_path, lambda: [])
    assert all(x in str(caught.value) for x in ("assignments[0].name", "assignments[1].name", "left", "worker_spawn"))


def test_incomplete_stream_outcome(dispatcher, tmp_path):
    d = _start(dispatcher)
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        row["turns"][0]["settings"]["confirmed"]["team"]["text_complete"] = False
        d.team._save(row)
    result = tool(d, "result", name="team", allow_partial=True, save_to="answer")["structuredContent"]
    assert result["partial"] and result["outcome"] == "usable_draft"
    assert (tmp_path / "answer").read_text() == "done"
