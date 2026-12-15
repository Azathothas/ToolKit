# SPDX-License-Identifier: 0BSD
# tests/test_super_mcp.py
# python -m pytest -q tests/test_super_mcp.py
# Not executed or diff-verified because the requested response is tool-free.

import io
import json
import sys
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dot_bridge import mcp_stdio as mcp

NAME = "dot_supervise"
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
RUN = {
    "action": "run",
    "job_id": "job-1",
    "objective": "Check the project",
    "project_ids": ["worker-1"],
}


def request(args):
    return {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": NAME, "arguments": args},
    }


def listed(reply):
    return {t["name"]: t for t in reply["result"]["tools"]}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.delenv("DOT_BRIDGE_WORKSPACE_ROOT", raising=False)
    r = SimpleNamespace(home=tmp_path / "profile", root=tmp_path / "workspace")
    r.home.mkdir()
    r.root.mkdir()
    r.ctx = SimpleNamespace(
        active=SimpleNamespace(name="work", codex_home=r.home),
        codex_home=r.home,
        allow_cross_profile=False,
    )
    r.state = {
        "v": 1,
        "job_id": "job-1",
        "root": str(r.root),
        "objective": RUN["objective"],
        "project_ids": ["worker-1"],
        "phase": "plan",
        "round": 0,
        "pending": [],
        "results": [],
        "usage": {},
        "report": "",
    }
    r.sessions = object()
    r.clients = Mock(return_value=SimpleNamespace(sessions=r.sessions))
    r.save = Mock()
    r.checkpoint = Mock(return_value=nullcontext((r.state, r.save)))
    r.execute = Mock()
    monkeypatch.setattr(mcp.McpDispatcher, "_get_clients", r.clients)
    monkeypatch.setitem(
        sys.modules,
        "dot_bridge.supervise_store",
        SimpleNamespace(checkpoint=r.checkpoint),
    )
    monkeypatch.setitem(
        sys.modules,
        "dot_bridge.supervise",
        SimpleNamespace(execute=r.execute),
    )
    r.d = mcp.McpDispatcher(
        r.ctx,
        tool_set="full",
        allowed_file_root=r.root,
        stdio_supervise=True,
    )
    return r


@pytest.mark.parametrize("mode", ["env", "explicit", "unset", "relative"])
def test_stdio_registration_and_execution(rig, monkeypatch, mode):
    r = rig
    root = r.root if mode == "explicit" else None
    d = mcp.McpDispatcher(r.ctx, tool_set="full", allowed_file_root=root)
    assert NAME not in d._tools
    original_tools = d._tools
    if mode == "env":
        monkeypatch.setenv("DOT_BRIDGE_WORKSPACE_ROOT", str(r.root / ".." / r.root.name))
    elif mode == "explicit":
        monkeypatch.setenv("DOT_BRIDGE_WORKSPACE_ROOT", str(r.home))
    elif mode == "relative":
        monkeypatch.setenv("DOT_BRIDGE_WORKSPACE_ROOT", ".")

    stdin = io.StringIO("".join(json.dumps(msg) + "\n" for msg in (LIST, request(RUN))))
    stdout = io.StringIO()
    assert mcp.run_stdio_server(d, stdin=stdin, stdout=stdout) == 0
    replies = {msg["id"]: msg for msg in map(json.loads, stdout.getvalue().splitlines()) if "id" in msg}
    assert d.stdio_supervise is False
    assert d.allowed_file_root == root
    assert d._tools is original_tools

    tools = listed(replies[1])
    if mode in ("unset", "relative"):
        assert NAME not in tools
        assert replies[2]["error"]["code"] == -32602
        r.checkpoint.assert_not_called()
        r.clients.assert_not_called()
        return

    spec = tools[NAME]
    schema = spec["inputSchema"]
    assert schema["required"] == ["action", "job_id"]
    assert schema["additionalProperties"] is False
    props = schema["properties"]
    assert set(props) == set(RUN)
    assert props["action"]["enum"] == ["run", "resume", "status"]
    ids = props["project_ids"]
    assert (ids["minItems"], ids["maxItems"], ids["uniqueItems"]) == (1, 4, True)
    assert spec["annotations"] == tools["dot_project_run"]["annotations"]
    assert replies[2]["result"]["structuredContent"]["job_id"] == "job-1"
    expected_root = r.home if mode == "explicit" else r.root
    r.checkpoint.assert_called_once_with(r.home, expected_root.resolve(), RUN)
    r.clients.assert_called_once_with(r.ctx, None)
    r.execute.assert_called_once()
    assert r.execute.call_args.args[:3] == (r.sessions, r.state, r.save)
    assert isinstance(r.execute.call_args.args[3], Event)


def test_transport_isolation_and_invocation_gates(rig, monkeypatch):
    r = rig
    monkeypatch.setenv("DOT_BRIDGE_WORKSPACE_ROOT", str(r.root))
    http = mcp.McpDispatcher(r.ctx, tool_set="full", allowed_file_root=r.root)
    unrooted = mcp.McpDispatcher(r.ctx, tool_set="full", stdio_supervise=True)
    for d, override in ((http, None), (unrooted, None), (r.d, r.ctx)):
        assert NAME not in listed(d.handle_message(LIST, profile_override=override))
        reply = d.handle_message(request(RUN), profile_override=override)
        assert reply["error"]["code"] == -32602

    assert NAME in r.d._tools
    r.d.stdio_supervise = False
    assert NAME not in listed(r.d.handle_message(LIST))
    assert r.d.handle_message(request(RUN))["error"]["code"] == -32602
    r.d.stdio_supervise = True
    r.d._supervise_root = None
    assert r.d.handle_message(request(RUN))["error"]["code"] == -32602
    r.checkpoint.assert_not_called()
    r.clients.assert_not_called()
    r.execute.assert_not_called()


@pytest.mark.parametrize(
    "args",
    [
        {**RUN, "profile": "other"},
        {**RUN, "profile": None},
        {**RUN, "extra": True},
        {**RUN, "action": "resume"},
        {**RUN, "action": "status"},
        {"action": "run", "job_id": "job-1"},
        {"action": "unknown", "job_id": "job-1"},
    ],
)
def test_reject_before_profile_resolution(rig, args):
    reply = rig.d.handle_message(request(args))
    assert reply["error"]["code"] == -32602
    rig.clients.assert_not_called()
    rig.checkpoint.assert_not_called()
    rig.execute.assert_not_called()


@pytest.mark.parametrize(
    "action,phase",
    [
        ("status", "work"),
        ("status", "done"),
        ("resume", "done"),
    ],
)
def test_read_without_sessions_and_compact_response(rig, action, phase):
    r = rig
    args = {"action": action, "job_id": "job-1"}
    result = {
        "id": 1,
        "project_id": "worker-1",
        "round": 1,
        "ok": True,
        "summary": "Finished",
        "tests": "Passed",
    }
    r.state.update(
        phase=phase,
        round=1,
        pending=[{"id": 2, "project_id": "worker-1", "prompt": "private"}] if phase == "work" else [],
        results=[{**result, "prompt": "private", "raw": "backend payload"}],
        usage={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12, "missing": 0},
        report="Complete" if phase == "done" else "",
    )
    reply = r.d.handle_message(request(args))
    assert reply["result"]["structuredContent"] == {
        "job_id": "job-1",
        "phase": phase,
        "round": 1,
        "pending": len(r.state["pending"]),
        "results": [result],
        "usage": r.state["usage"],
        "report": r.state["report"],
    }
    r.checkpoint.assert_called_once_with(r.home, r.root.resolve(), args)
    r.clients.assert_not_called()
    r.execute.assert_not_called()
    r.save.assert_not_called()


def test_unfinished_resume_uses_inflight_cancellation_and_mutated_state(rig):
    r = rig
    args = {"action": "resume", "job_id": "job-1"}
    r.state.update(phase="review", round=1)

    def finish(sessions, state, save, cancel_event):
        assert sessions is r.sessions
        assert state is r.state
        assert save is r.save
        assert cancel_event is r.d._inflight["2"]
        state.update(phase="done", report="Reviewed")
        save()

    r.execute.side_effect = finish
    reply = r.d.handle_message(request(args))
    output = reply["result"]["structuredContent"]
    assert (output["phase"], output["report"]) == ("done", "Reviewed")
    r.checkpoint.assert_called_once_with(r.home, r.root.resolve(), args)
    r.clients.assert_called_once_with(r.ctx, None)
    r.execute.assert_called_once()
    r.save.assert_called_once_with()
    assert "2" not in r.d._inflight


@pytest.mark.parametrize(
    "source,exc,expected",
    [
        ("checkpoint", ValueError("private checkpoint path"), "invalid"),
        ("checkpoint", BlockingIOError("private checkpoint path"), "busy"),
        ("execute", ValueError("private backend payload"), "invalid"),
    ],
)
def test_validation_and_busy_translation(rig, source, exc, expected):
    r = rig
    getattr(r, source).side_effect = exc
    ctx = mcp.CallContext("2", None, Event(), Mock(), r.ctx)
    with pytest.raises(mcp.ValidationError) as caught:
        r.d._tools[NAME].handler(RUN, ctx)
    message = str(caught.value).lower()
    assert expected in message
    assert "private" not in message
    if source == "checkpoint":
        r.clients.assert_not_called()
        r.execute.assert_not_called()
