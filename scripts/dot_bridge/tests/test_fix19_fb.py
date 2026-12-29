# SPDX-License-Identifier: 0BSD
"""Offline regression tests for batch delivery, receipts and file returns."""

import hashlib
import threading
from types import SimpleNamespace

import pytest
from test_agent_tools import call, client
from test_export_labels import _failing
from test_fix_f import finish_batch, resolve_next_call, tool, wait_ready
from test_followup_polish import _team
from test_followup_polish import bundle as bundle
from test_fork_batch_isolation import _wait
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_zero_setup import managed as managed

from dot_bridge import agents, worker_plane
from dot_bridge import dots_workers as dw
from dot_bridge.errors import BridgeError
from dot_bridge.mcp_stdio import _reports_failure


@pytest.mark.parametrize(
    "release,lookup,expected", [("failed", "ambiguous", "failed"), ("not_needed", "not_needed", "not_needed")]
)
def test_archive_evidence(release, lookup, expected):
    row = {"turns": [{"diagnostics": {"remote_archive": "unknown", "uncertain_forks": ["a"]}}]}
    assert dw._archive_history(row, "w", release, {"a": lookup}) == expected


def test_trimmed_close():
    states = {"a": "ambiguous", "b": "pending"}
    pool = SimpleNamespace(reconcile_forks=lambda refs: {k: states[k] for k in refs})
    row = {"released": {"uncertain_forks": ["a", "b"]}}
    row["released"] = dw.release_dot_workers(pool, row)
    assert row["released"]["remote_archive"] == "pending"
    states["b"] = "not_needed"
    assert dw.release_dot_workers(pool, row)["remote_archive"] == "ambiguous"
    assert dw.release_dot_workers(pool, {"released": {"uncertain_forks": ["b"]}})["remote_archive"] == "not_needed"


def test_callback_failure(tmp_path, bundle, monkeypatch):
    a = client(tmp_path, "host", bundle)
    real = agents.run_dot_workers

    def run(pool, row, prompt, assignments, stop, progress, **kw):
        def report(*args, **fields):
            if fields.get("helper_phase", (None, None))[1] == "completed":
                raise OSError("progress unavailable")
            progress(*args, **fields)

        return real(pool, row, prompt, assignments, stop, report, **kw)

    monkeypatch.setattr(agents, "run_dot_workers", run)
    _team(a)
    page = _wait(a)["structuredContent"]["ready"][0]
    assert page["status"] == "completed" and len(page["assignments"]) == 2
    assert page.get("retry_safe") is not True
    a.close()


def test_no_receipt_is_not_rejection():
    data = dw.turn_diagnostics(
        dict(name="w", backend="dots", _kind="spawn"), "failed", "worker_failed", None, None, False
    )
    assert not data.get("retry_safe") and data["remote_turn_created"] is None


def test_member_failure_replay(tmp_path, bundle, monkeypatch):
    a = client(tmp_path, "host", bundle)

    def refuse(self, key, **kw):
        raise BridgeError("refused", code="worker_unavailable" if kw["effort"] == "low" else "validation_error")

    monkeypatch.setattr(worker_plane.WorkerPool, "acquire", refuse)
    tasks = [dict(name=n, prompt=n, effort=e) for n, e in [("fast", "low"), ("tests", "medium")]]
    args = dict(name="team", backend="dots", assignments=tasks, request_key="once", prompt="common")
    assert not call(a, "spawn", **args)["isError"]
    notice = _wait(a, ("fast",))
    assert not notice["isError"] and notice["structuredContent"]["outcome"] == "worker_failure"
    assert not call(a, "wait", names=["fast"], timeout=0)["structuredContent"]["ready"]
    member = call(a, "result", name="fast")
    assert not member["isError"] and member["structuredContent"]["outcome"] == "worker_failure"
    page = member["structuredContent"]
    assert page["next_call"]["tool"] == "worker_spawn"
    batch = call(a, "result", name="team")["structuredContent"]
    assert batch["next_call"] == dw.read_call(dict(id=page["generation_id"]), "tests", 1, ack=True)
    call(a, "result", **batch["next_call"]["arguments"])
    inspected = call(a, "result", name="team")["structuredContent"]
    assert inspected["next_call"]["tool"] == "worker_spawn" and inspected["retry_safe"]
    assert set(args) <= inspected["next_call"]["arguments"].keys()
    batch = call(a, "result", name="team")["structuredContent"]
    assert batch["error_code"] == "batch_failed" and batch["error"].count("Every assignment failed") == 1
    assert not batch["partial"]
    assert {m["error_code"] for m in batch["failed_members"]} == {"worker_unavailable", "validation_error"}
    replay = call(a, "spawn", **args)
    assert not replay["isError"]

    def actions(envelope):
        return [
            {
                **{k: v for k, v in action.items() if k != "next_call_ref"},
                "next_call": resolve_next_call(envelope, action),
            }
            for action in envelope["member_actions"]
        ]

    assert actions(replay["structuredContent"]) == actions(batch)
    assert [a["name"] for a in replay["structuredContent"]["assignments"]] == ["fast", "tests"]
    a.close()


def test_partial_write_success(dispatcher, tmp_path):
    d, b = dispatcher
    b.asb.script = lambda thread, turn, text: (
        _failing() if "FAIL" in text else respond("=== FILE: x ===\ny\n=== END FILE ===")
    )(thread, turn, text)
    tool(d, "spawn", name="team", assignments=[dict(name="a", prompt="task"), dict(name="b", prompt="FAIL")])
    finish_batch(d, "team")
    batch = wait_ready(d, ["team"], all=True)[0]
    assert batch["status"] == "partial_failure" and batch["failed_members"][0]["name"] == "b"
    for opts in [dict(save_to="out"), dict(extract_files=True)]:
        reply = tool(d, "result", name="team", allow_partial=True, **opts)
        assert not reply["isError"]
        page = reply["structuredContent"]
        assert page["partial"] and page["failed_members"][0]["name"] == "b"


def test_partial_flags():
    page = {"status": "failed"}
    assert not _reports_failure("worker_result", page)
    assert page["outcome"] == "worker_failure"
    assert not _reports_failure("worker_send", dict(page, replayed=True))
    assert not _reports_failure("worker_wait", dict(ready=[page], pending=[{}]))
    assert not _reports_failure("worker_wait", dict(ready=[page, {"status": "completed"}]))


def test_artifact_page(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("abcd")
    tool(d, "spawn", name="solo", prompt="work")
    wait_ready(d, ["solo"])
    with d.team.lock:
        row = d.team._load(d.team._path("solo"))
        items = d.team.artifacts.collect(row, "solo", [], [("out.bin", b"\x00" * 65000)])
        row["turns"][0]["settings"]["confirmed"]["solo"]["artifacts"] = items
        d.team._save(row)
    out = tool(d, "result", name="solo", limit=1)
    assert out["structuredContent"]["artifacts"] == items
    assert all(c["type"] == "text" for c in out["content"])


def test_pending_read_and_delivery(dispatcher):
    d, b = dispatcher
    done = threading.Event()

    def stall(*args):
        done.wait(5)
        return respond("two")(*args)

    b.asb.script = respond("one")
    tool(d, "spawn", name="solo", prompt="work")
    wait_ready(d, ["solo"])
    b.asb.script = stall
    try:
        tool(d, "send", name="solo", message="again")
        page = tool(d, "result", name="solo")["structuredContent"]
        assert page["newer_pending"] and page["pending_turns"] == [2]
        assert not tool(d, "result", name="solo", last_completed=True)["structuredContent"].get("newer_pending")
        running = tool(d, "result", name="solo", turn=2)["structuredContent"]
        assert running["status"] == "running" and running["next_call"]["tool"] == "worker_wait"
    finally:
        done.set()


@pytest.mark.parametrize("invalid", [False, True])
def test_combined_binary_export(dispatcher, tmp_path, invalid):
    d, b = dispatcher
    body = "=== FILE: a.bin (base64) ===\n" + ("??" if invalid else "AP8=") + "\n=== END FILE ==="
    b.asb.script = respond(body)
    tool(d, "spawn", name="solo", prompt="go")
    wait_ready(d, ["solo"])
    args = dict(name="solo", save_to="answer", extract_files=True, dest="files", expected_files=["a.bin"])
    out = tool(d, "result", **args)
    if invalid:
        assert "base64" in out["structuredContent"]["error"] and not (tmp_path / "answer").exists()
        return
    assert not out["isError"]
    assert (tmp_path / "answer").read_bytes() == body.encode()
    assert (tmp_path / "files/a.bin").read_bytes() == b"\x00\xff"
    assert any(
        x["sha256"] == hashlib.sha256(b"\x00\xff").hexdigest() and x["bytes"] == 2
        for x in out["structuredContent"]["written"]
    )


def test_empty_slice(dispatcher, tmp_path):
    d, b = dispatcher
    b.asb.script = respond("one")
    tool(d, "spawn", name="solo", prompt="go")
    wait_ready(d, ["solo"])
    assert tool(d, "result", name="solo", save_to="empty", offset=3)["isError"]
    assert not (tmp_path / "empty").exists()


def test_unnamed_admission(dispatcher):
    d, _ = dispatcher
    spawn = d.admit_tool(8, dict(name="worker_spawn", arguments={"assignments": [{"name": "docs"}]}), "")
    send = d.admit_tool(9, dict(name="worker_send", arguments={"name": "docs-batch"}), "")
    try:
        assert ("", "docs-batch") in spawn.workers
        assert ("", "docs") in send.workers
    finally:
        d.finish_tool(spawn)
        d.finish_tool(send)


def test_wait_validation(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("one")
    tool(d, "spawn", name="solo", prompt="work")
    bad = tool(d, "wait", names=["solo", "typo"], timeout=0)
    assert bad["structuredContent"]["code"] == "unknown_id"
    assert "Check worker_list" in bad["structuredContent"]["error"]
    bad = tool(d, "wait", timeout=d.team.max_wait + 1)
    assert bad["isError"] and "worker_wait" in bad["structuredContent"]["error"]
    assert wait_ready(d, ["solo"])[0]["text"] == "one"


def test_foreign_rows_and_closed(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    b = client(tmp_path, "host", bundle)
    _team(a)
    _wait(a)
    assert not call(b, "wait", timeout=0)["structuredContent"]["agents"]
    foreign = call(b, "list", name="team", compact=True)["structuredContent"]["agents"][0]
    assert not foreign["mine"] and "age_s" in foreign and foreign["owner_host"]
    row = a.team._load(a.team._path("team"))
    call(a, "close", name="team")
    a.team._bury(row, dict(remote_archive="ambiguous", fork_warning="review", fork_final=True))
    assert "archived" not in str(a.team._unknown("fast"))
    assert call(b, "close", name="team")["structuredContent"]["fork_warning"] == "review"
    assert call(b, "wait", names=["fast"], timeout=0)["structuredContent"]["closed"] == ["fast"]
    a.close()
    b.close()


def test_dropped_waits_for_cancel(dispatcher):
    d, _ = dispatcher
    row = dict(
        name="solo",
        id="local",
        helpers=["solo"],
        turns=[dict(status="cancelled", turn=2, follow_up="dropped")],
        inflight={"1": ["solo"]},
    )
    assert not list(d.team._unread(row))
    row["inflight"].clear()
    assert list(d.team._unread(row))


def test_actions(dispatcher):
    info = dict(
        status="failed",
        error_code="upstream_unavailable",
        diagnostics=dict(
            retry_safe=True,
            retryable=True,
            error_stage="start",
            retry_after_ms=7000,
            next_call=dict(tool="worker_send", arguments={"name": "batch"}),
        ),
    )
    t = dict(turn=2, status="failed", assignment="a", settings={"confirmed": {"a": info}})
    team = dispatcher[0].team
    row = dict(id="g", name="batch", helpers=["a", "b"], workers={"a": {}}, pending_turns={"3": ["b"]}, turns=[t])
    page = team._turn_advice(row, t)
    assert page["next_call"] is None
    assert page["next_call_template"]["arguments"]["name"] == "a" and "fresh" in page["suggested_action"]
    assert page["next_call_template"]["arguments"]["request_key"] and not page["request_key_reusable"]
    row["turns"].append(dict(turn=4, status="completed", parts={"a": "ok"}))
    # The failed turn still owes an empty status receipt before the newer answer.
    assert team._turn_advice(row, t)["next_call"] == dw.read_call(row, "a", 2, ack=True)
    agents.delivery_ledger.reserve(row, [agents.delivery_ledger.cursor(row, t, "a")], {}, "reader", claim=True)
    row["deliveries"]["g:2:a"].pop("pending")
    assert team._turn_advice(row, t)["next_call"] == dw.read_call(row, "a", 4, ack=True)
    row["inflight"] = {"5": ["a"]}
    assert team._turn_advice(row, t)["later_turns"] == [4, 5]
    assert team._turn_advice(row, t)["next_call"]["tool"] == "worker_wait"
    for state in [info, dict(status="needs_input")]:
        first = dict(
            turn=1,
            status=state["status"],
            parts={"a": "which?" if state != info else ""},
            settings={"confirmed": {"a": state}},
        )
        managed = dict(id="g", name="batch", helpers=["a", "b"], environment={"mode": "managed"}, turns=[first])
        action = team._guidance(managed, "a")
        assert action["next_call_template"]["tool"] == ("worker_spawn" if state == info else "worker_send")
        assert action["next_call_template"]["arguments"]["expected_generation_id"] == "g"


def test_managed_questions(dispatcher):
    d, _ = dispatcher
    reply = tool(
        d,
        "spawn",
        name="team",
        environment="managed",
        assignments=[dict(name="a", prompt="go", expect_input=True), dict(name="b", prompt="go")],
    )
    assert reply["isError"] and "separately" in reply["structuredContent"]["error"]


def test_queue_and_phase(dispatcher):
    d, _ = dispatcher
    import time

    row = dict(
        name="team",
        turn=1,
        helpers=["a", "b", "c"],
        status="running",
        queue_order=1,
        turn_started_s=time.time() - 55,
        assignment_status={"a": {"status": "running"}, "b": {"status": "queued"}, "c": {"status": "queued"}},
    )
    view = d.team._queue_view(row, [])
    assert view["assignment_status"]["c"]["queue_position"] == 2 and view["assignment_status"]["c"]["queued_s"] >= 55
    assert "2 queued" in view["phase"] and "1 running" in view["phase"]
    stages = {"a": "fork", "b": "verify", "c": "queue", "d": "run"}
    phase = dw.batch_phase(stages, stages)
    assert "done" not in phase and "1 queued" in phase and "2 acquiring" in phase


def test_failed_mismatch(tmp_path, bundle):
    from test_qa_blind_fixes import answer_script
    from test_worker_plane import done

    answer_script(bundle.asb, effort_update="medium")
    script = bundle.asb.script
    bundle.asb.script = lambda thread, turn, text: [
        *script(thread, turn, text)[:-1],
        done(thread, turn, "TURN_STATUS_FAILED"),
    ]
    a = client(tmp_path, "host", bundle)
    _team(a, [dict(name="only", prompt="p", effort="high")])
    page = _wait(a)["structuredContent"]["ready"][0]
    assert page["status"] == "failed" and "medium changed" in page["confirmed"]
    expected = {"only": {"effort": {"requested": "high", "confirmed": "medium"}}}
    assert page["settings_mismatch"] == expected
    for result in (call(a, "list", compact=True), call(a, "wait", timeout=0)):
        assert result["structuredContent"]["agents"][0]["settings_mismatch"] == expected
    assert call(a, "result", name="only")["structuredContent"]["settings_mismatch"] == expected["only"]
    a.close()


@pytest.mark.parametrize("name", ["model", "effort", "context_window"])
def test_field_names(dispatcher, name):
    d, _ = dispatcher
    settings = {"model": "m", "effort": "high", "context_window": 10}
    row = {"turns": [dict(turn=1, status="completed", settings={"requested": settings}, parts={name: "answer"})]}
    assert d.team._helper_turn(row, name)["settings"]["requested"] == settings


@pytest.mark.parametrize("value", ["ultra", "persistent"])
def test_worker_defaults(tmp_path, bundle, value):
    from test_qa_blind_fixes import write_catalog

    catalog = [
        dict(
            slug="gpt-6.2-astra",
            default_reasoning_level=value,
            supported_reasoning_levels=[{"effort": "low"}, {"effort": value}],
        )
    ]
    write_catalog(tmp_path, catalog)
    assert dw.catalog_default_effort(tmp_path, "gpt-6.2-astra") == "low"
    with pytest.raises(BridgeError, match="effort|Effort"):
        agents.AgentTeam(tmp_path, lambda: bundle, default_effort=value)
    a = client(tmp_path, "host", bundle)
    assert call(a, "capabilities")["structuredContent"]["models"][0]["catalog_effort_hint"] == "low"
    assert not call(a, "spawn", name="w", backend="dots", prompt="hi", workspace="off", service_tier="auto")["isError"]
    _wait(a, ("w",))
    a.close()


def test_cold_capabilities(dispatcher, monkeypatch):
    from dot_bridge import capability_cache

    d, _ = dispatcher
    monkeypatch.setattr(
        capability_cache,
        "capability_snapshot",
        lambda *a, **kw: dict(
            quota=None, cloud_configs={"managed": None}, cache={"refreshing": True, "age_s": None}, fork_sources=None
        ),
    )
    page = tool(d, "capabilities")["structuredContent"]
    assert page["pending"] and "refresh=true" in page["suggested_action"]
    page = tool(d, "capabilities", refresh=True)["structuredContent"]
    assert "base64" in page["return_formats"]["direct"] and "export_artifacts" in page["return_formats"]["managed"]


def test_mixed_windows(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    _team(
        a, [dict(name=n, prompt=n, context_window=w) for n, w in [("a", 180000), ("b", 200000)]], context_window=160000
    )
    _wait(a)
    assert "context_window" not in call(a, "list")["structuredContent"]["agents"][0]
    a.close()


def test_broadcast_refusal_only_retries_one(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    _team(a)
    _wait(a)
    real = bundle.asb.add_user_message

    def refuse(tid, text, **kw):
        if kw.get("effort") == "medium":
            exc = BridgeError("Circuit open.", code="upstream_unavailable", details={"local": True})
            exc.retry_after = 7
            raise exc
        return real(tid, text, **kw)

    bundle.asb.add_user_message = refuse
    call(a, "send", name="team", message="again")
    out = _wait(a)
    assert "retry_after_ms=7000" in out["content"][-1]["text"] and "fresh" in out["content"][-1]["text"]
    result = call(a, "result", name="tests")
    page = result["structuredContent"]
    assert not result["isError"] and page["submission"] == "rejected"
    assert page["remote_archive"] == "not_needed" and page["retry_safe"]
    retry = page["next_call"]
    assert retry["tool"] == "worker_send" and retry["arguments"]["name"] == "tests"
    assert retry["arguments"]["expected_generation_id"] == page["generation_id"]
    assert retry["arguments"]["request_key"] and not page["request_key_reusable"]
    bundle.asb.add_user_message = real
    assert not call(a, "send", **retry["arguments"])["isError"]
    _wait(a, ("tests",))
    earlier = call(a, "result", name="team", turn=2)["structuredContent"]
    assert earlier["next_call"] is None and not earlier.get("retry_safe")
    assert call(a, "result", name="tests", turn=3)["structuredContent"]["status"] == "completed"
    a.close()


def test_refuse_uncertain_member(dispatcher):
    info = dict(
        status="failed",
        error_code="upstream_unavailable",
        diagnostics={"error_stage": "fork", "remote_archive": "unknown", "submission": "unknown"},
    )
    row = dict(
        backend="dots",
        name="team",
        helpers=["a", "b"],
        status="partial_failure",
        workers={"b": {"active": True}},
        turns=[
            dict(turn=1, status="partial_failure", parts={"a": "", "b": "answer"}, settings={"confirmed": {"a": info}})
        ],
    )
    with pytest.raises(BridgeError, match="worker") as failure:
        dispatcher[0].team._check_history(dict(row, id="g"), "a")
    assert failure.value.code == "worker_lost"
    assert "worker_spawn" not in str(failure.value) and not failure.value.details["retry_safe"]
    assert failure.value.details["next_call"] == dw.read_call(dict(id="g"), "b", 1, ack=True)
    assert dispatcher[0].team._guidance(dict(row, id="g"), "a")["next_call"] == dw.read_call(
        dict(id="g"), "a", 1, verbose=True, ack=True
    )
    dw.refuse_missing_history(row, "b")


def test_live_reread_and_warning_filter(tmp_path, bundle):
    from test_followup_polish import _finish_stalled, _poll, _stalling
    from test_worker_plane import notif

    _stalling(bundle.asb)
    a = client(tmp_path, "host", bundle)
    _team(a, [dict(name="slow", prompt="STALL"), dict(name="fast", prompt="hi")])
    try:
        page = call(a, "result", name="team")["structuredContent"]
        assert page["status"] == "running" and page["retry_after_s"]
        _poll(a, lambda x: x["agents"] and "settings_warning" in x["agents"][0], names=("slow",))
        page = _wait_activity(a, "fast")
        for selector in ({"turn": page["turn"]}, {"expected_completion_id": page["completion_id"]}, {}):
            again = call(a, "result", name="fast", **selector)["structuredContent"]
            assert again["text"] == page["text"] != ""
        view = call(a, "wait", names=["fast"], timeout=0)["structuredContent"]["agents"][0]
        assert "settings_warning" not in view
        msg = next(item for item in bundle.asb.added if "STALL" in item["text"])
        bundle.asb.feed(msg["thread"]).put(
            notif(
                "threadTokenUsageUpdated",
                threadId=msg["thread"],
                turnId=msg["turn"],
                tokenUsage={"last": {"inputTokens": "10"}, "modelContextWindow": "828400"},
            )
        )
        _poll(a, lambda x: x["agents"] and "settings_warning" not in x["agents"][0], names=("slow",))
    finally:
        _finish_stalled(bundle.asb)
    _wait(a)
    assert call(a, "result", name="fast", turn=1)["structuredContent"]["text"] == page["text"]
    a.close()


def _wait_activity(a, name):
    cursor = 0
    for _ in range(15):
        out = call(a, "wait", activity=True, cursor=cursor, names=[name], timeout=1)["structuredContent"]
        if out["ready"]:
            return out["ready"][0]
        cursor = out["next_cursor"]
    pytest.fail("no activity result")


def test_combined_collision_and_remote_bytes(dispatcher, tmp_path):
    from dot_bridge.result_files import client_files, extract_files

    d, b = dispatcher
    body = "=== FILE: x (base64) ===\nAP8=\n=== END FILE ==="
    b.asb.script = respond(body)
    tool(d, "spawn", name="solo", prompt="go")
    wait_ready(d, ["solo"])
    reply = tool(d, "result", name="solo", save_to="out/x", extract_files=True, dest="out")
    assert reply["isError"] and not (tmp_path / "out").exists()
    item = client_files(extract_files(body))[0]
    assert item["encoding"] == "base64" and item["content"] == "AP8=" and item["bytes"] == 2


def test_cleanup_delay_and_aborted(dispatcher):
    d, _ = dispatcher
    row = {"name": "solo", "status": "cleanup_pending", "turns": []}
    page = d.team._page(row, dict(turn=1, status="failed", text="", error="failure", retry_after_s=11))
    assert "11 seconds" in page["retry_advice"]
    for archive in ("failed", "unknown", "not_needed"):
        msg = agents._member_error_text(
            {"error_code": "batch_aborted", "diagnostics": {"blocked_by": "sibling", "remote_archive": archive}}
        )
        assert "sibling" in msg and "archived" not in msg and "worker_send" not in msg


def test_inventory_and_wording():
    from dot_bridge import agent_spec, registry

    assert {
        "D/agents/{name-sha256}.closed",
        "D/agents/{custody-name-sha256}.closed",
        "D/workers/fork-ledger.json",
        "D/workers/fork-ledger.json.lock",
        "D/fitness-outbox/{prepare.json,*.ready,sender.lock}",
        "D/env/{handle}.renewal-warning",
        "D/pools/*/*.wait",
        "uv/dot-bridge/.bridge-first/",
        "uv/dot-bridge/.bridge-first-publication.lock",
    } <= registry.FILES.keys()
    assert "(base64)" in agent_spec.QUESTION_RULE
    assert "parent" in agent_spec.error_text("name_in_use")
    spawn = next(fields for name, _, fields, *_ in agents.specs(lambda *args: args, None) if name == "worker_spawn")
    assert "lost reply" in spawn["request_key"]["description"]
    with pytest.raises(BridgeError, match="Dot workers require a context window"):
        dw._one_setting("model", "high", agent_spec.DOTS_CONTEXT_WINDOW_MIN - 1, None)


def test_published_answer_outlives_empty_final_part(tmp_path, bundle, monkeypatch):
    a = client(tmp_path, "host", bundle)
    run = agents.run_dot_workers

    def lose_part(*args, **kw):
        text, settings, usage, refs, parts = run(*args, **kw)
        parts["fast"] = ""
        return text, settings, usage, refs, parts

    monkeypatch.setattr(agents, "run_dot_workers", lose_part)
    _team(a)
    _wait(a)
    assert call(a, "result", name="fast", turn=1)["structuredContent"]["text"].endswith("task fast")
    a.close()


def test_managed_serial_failure(tmp_path, managed, monkeypatch):
    from test_fix_f import server

    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    d = server(tmp_path, managed)
    real = worker_plane.WorkerPool.acquire

    def refuse(self, key, **kw):
        if key.endswith(":second"):
            raise BridgeError("No capacity.", code="worker_unavailable")
        return real(self, key, **kw)

    monkeypatch.setattr(worker_plane.WorkerPool, "acquire", refuse)
    try:
        tasks = [dict(name=name, prompt=name) for name in ("first", "second")]
        receipt = tool(d, "spawn", name="batch", environment="managed", assignments=tasks)
        assert not receipt["isError"]
        wait_ready(d, ["batch"], all=True)
        for _ in range(10):
            page = tool(d, "result", name="batch")["structuredContent"]
            if page.get("failed_members"):
                break
            tool(d, "wait", names=["batch"], timeout=1, all=True)
        assert page["status"] == "partial_failure"
        assert page["failed_members"][0]["name"] == "second"
        assert page["next_call"]["tool"] == "worker_spawn"
        assert tool(d, "result", name="first", turn=1)["structuredContent"]["text"]
    finally:
        d.close()


def test_pending_snapshot_guidance(tmp_path):
    from test_cloud_worker_env import FakeAsb, ready_config

    from dot_bridge import cloud_worker_env as cloud

    pending = cloud._snapshot_pending(tmp_path)
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text("{}", encoding="utf-8")
    report, _ = cloud.cloudenv_command(FakeAsb([ready_config()]), tmp_path, "verify")
    assert "this configuration" in report["action"] and "configuration update" in report["action"]


def test_wait_schema_and_retry_text(dispatcher):
    d, _ = dispatcher
    listing = d.handle_message({"id": 11, "method": "tools/list"})["result"]["tools"]
    timeout = next(t for t in listing if t["name"] == "worker_wait")["inputSchema"]["properties"]["timeout"]
    assert timeout["maximum"] == timeout["default"] == d.team.max_wait
    assert tool(d, "wait", timeout=d.team.max_wait + 1)["structuredContent"]["code"] == "validation_error"
