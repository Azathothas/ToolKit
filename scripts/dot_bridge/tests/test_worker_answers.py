# SPDX-License-Identifier: 0BSD
import time

import pytest
from conftest import write_auth_json
from test_fix_f import finish_batch, tool
from test_round3_core import dispatcher as dispatcher

from dot_bridge import dot_limits


def test_a_worker_without_arguments_may_say_null(dispatcher):
    """Clients send null for a tool that needs no arguments, and it has always counted as none."""
    d, _ = dispatcher
    request = dict(id=1, method="tools/call", params={"name": "worker_list"})
    for params in ({}, {"arguments": None}, {"arguments": {}}):
        assert "result" in d.handle_message({**request, "params": {**request["params"], **params}})
    request["params"]["arguments"] = []
    assert d.handle_message(request)["error"]["code"] == -32602


@pytest.mark.parametrize("action", ["spawn", "send"])
def test_known_limit_refuses_before_acceptance(dispatcher, tmp_path, action):
    d, bundle = dispatcher
    home = d.team.root.parent.parent
    write_auth_json(home)
    if action == "send":
        tool(d, "spawn", name="job", prompt="first")
        finish_batch(d, "job")
    count = len(bundle.asb.added)
    dot_limits._record(home, dot_limits.WORKER, dot_limits.scope(home), time.time(), source="worker")
    args = {"prompt": "work"} if action == "spawn" else {"message": "work"}
    result = tool(d, action, name="job", **args)
    assert result["isError"], result["structuredContent"]
    error = result["structuredContent"]
    assert error["code"] == dot_limits.WORKER and error["retry_in_s"] > 0
    assert len(bundle.asb.added) == count
    accepted = tool(d, action, name="job", force=True, **args)
    assert not accepted["isError"]
    finish_batch(d, "job", 1 if action == "spawn" else 2)


def test_named_model_refusal_expires_and_names_accepted_alternative(dispatcher):
    from test_default_model import ALT, MODEL, account
    from dot_bridge import model_health

    d, bundle = dispatcher
    home = d.team.root.parent.parent
    models = account(d, bundle, home, MODEL)
    tool(d, "spawn", name="one", prompt="work", model=ALT)
    finish_batch(d, "one")
    tool(d, "spawn", name="two", prompt="work", model=MODEL)
    finish_batch(d, "two")
    error = tool(d, "spawn", name="three", prompt="work", model=MODEL)
    assert error["isError"] and error["structuredContent"]["code"] == "model_unavailable"
    assert ALT in error["structuredContent"]["error"]
    assert models() == [ALT, MODEL]
    with pytest.MonkeyPatch.context() as patch:
        from unittest.mock import Mock

        patch.setattr(model_health, "time", Mock(time=lambda: time.time() + 61))
        accepted = tool(d, "spawn", name="three", prompt="work", model=MODEL)
        assert not accepted["isError"]
        finish_batch(d, "three")
        assert models() == [ALT, MODEL, MODEL]


def test_empty_failed_export_and_real_draft(dispatcher):
    from test_fix20_g2a import _failure

    d = _failure(dispatcher, "asb_rpc_error", "unknown")
    result = tool(d, "result", name="team", save_to="answer")["structuredContent"]
    assert result["available"] is False and result["written"] == []
    assert result["outcome"] == "worker_failure"
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        row["turns"][0]["text"] = "draft"
        d.team._save(row)
    saved = tool(d, "result", name="team", save_to="answer", allow_partial=True)["structuredContent"]
    assert saved["outcome"] == "usable_draft" and saved["written"]


def test_batch_account_limit_uses_member_explanation():
    from dot_bridge import agents
    from dot_bridge.dots_workers import result_diagnostics

    diag = dict(
        error_code=dot_limits.WORKER,
        retry_after=dot_limits._stamp(time.time() + 3600),
        error_detail="<redacted> limit <redacted>",
    )
    member = dict(error_code=dot_limits.WORKER, diagnostics=diag)
    settings = dict(confirmed={"one": member, "two": member})
    turn = agents._batch_failure({"id": "gen"}, 1, {"one": "", "two": ""}, settings)
    turn.update(diagnostics=diag, settings=settings)
    assert agents._turn_error(turn, {}) == agents._member_error_text(member)
    assert "error_detail" not in result_diagnostics(turn, verbose=True)


def test_saved_refusal_has_one_retry_time():
    from datetime import datetime

    observed = datetime.fromisoformat("2026-12-31T14:00:00+00:00").timestamp()
    data = dot_limits._retry_fields("Try again at Jan 1st, 2027 5:58 AM", observed, observed)
    page = dot_limits.refresh_age(data)
    assert page["retry_after"] in page["retry_hint"]
    assert page["reset_at"] == "2027-01-01T05:58:00+00:00"
    assert page["reset_basis"] == "worker clock without zone, read in UTC"


@pytest.mark.parametrize("http", [False, True])
def test_inventory_requires_login_on_all_auth_errors(tmp_path, monkeypatch, http):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from test_mcp_compute import call, server
    from dot_bridge import compute_calls, mcp_compute

    d = server(tmp_path)
    try:
        manager = SimpleNamespace(home=tmp_path, backend=Mock(), asb=Mock(), records=lambda **_: {})
        monkeypatch.setattr(mcp_compute, "environments", lambda *args: manager)
        report = dict(
            status="partial", resources=[], errors={"account_slot": "auth_error", "configurations": "auth_error"}
        )
        monkeypatch.setattr(compute_calls, "inventory", lambda *a, **kw: (report, 1))
        page, failed = call(d, "compute_list", http=http, scope="inventory" if http else "")
        assert failed and page["error_code"] == "auth_error"
        assert page["next_call"]["command"]
    finally:
        d.close()


def test_forced_limit_does_not_suggest_another_force(dispatcher):
    from test_fix29_m4b import typed

    d, bundle = dispatcher
    write_auth_json(d.team.root.parent.parent)
    bundle.asb.add_error = typed()
    tool(d, "spawn", name="job", prompt="work", force=True)
    finish_batch(d, "job")
    page = tool(d, "result", name="job")["structuredContent"]
    assert page["error_code"] == dot_limits.WORKER and page["retry_after"]
    assert "Force one try" not in page["error"]


def test_fork_capacity_excludes_workers_past_fork(dispatcher, monkeypatch):
    d, _ = dispatcher
    states = {"a": "run", "b": "verify", "c": "start", "d": "fork", "e": "acquire", "f": "queue"}
    row = dict(
        id="batch",
        backend="dots",
        owner=d.team.session,
        status="running",
        helpers=list(states),
        inflight={"1": list(states)},
        helper_progress={h: {"stage": s} for h, s in states.items()},
    )
    monkeypatch.setattr(d.team, "_fork_limit", lambda: 2)
    assert d.team._fork_capacity([row], {"batch": list(states)}) == {"limit": 2, "running_now": 2, "queued": 1}


def test_unknown_tool_points_to_discovery(dispatcher):
    d, _ = dispatcher
    error = d.handle_message(dict(id=1, method="tools/call", params={"name": "unknown_example"}))["error"]
    assert error["code"] == -32602 and "tools/list" in error["message"]
