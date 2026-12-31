# SPDX-License-Identifier: 0BSD
"""Offline Round 17 worker custody and delivery regressions."""

import json
import threading
from types import SimpleNamespace

import pytest
from test_agent_tools import long_waits
from test_fix_f import adopt, server, tool, wait_ready

from dot_bridge.agent_spec import worker_tool
from dot_bridge.errors import BridgeError

pytest_plugins = ["test_fix_f"]


def remote(d, principal, action, session="session", **args):
    return d.handle_message(
        {"id": 9, "method": "tools/call", "params": {"name": worker_tool(action), "arguments": args}},
        profile_override=d.profile_ctx,
        http_client=("client", "1"),
        scope=json.dumps([principal, session]),
    )["result"]["structuredContent"]


def test_a01_scoped_custody(tmp_path, dots):
    d = server(tmp_path, dots, result_root=tmp_path)
    try:
        tool(d, "spawn", name="local", prompt="private")
        wait_ready(d, ["local"])
        remote(d, "alice", "spawn", name="a", prompt="private", request_key="key")
        assert remote(d, "alice", "wait", names=["a"], timeout=2)["ready"]
        d.team.lease.release()
        assert not remote(d, "bob", "list")["agents"]
        hidden = remote(d, "bob", "wait", names=["a"], timeout=0)
        assert hidden["code"] == "unknown_id" and "ready" not in hidden
        for name in ("local", "a"):
            for action, args in (
                ("result", {}),
                ("result", {"save_to": "leak.txt"}),
                ("send", {"message": "follow"}),
                ("adopt", {}),
                ("close", {"discard_unread": True}),
                ("spawn", {"prompt": "private", "request_key": "key"}),
            ):
                assert remote(d, "bob", action, name=name, **args).get("code")
        assert not (tmp_path / "leak.txt").exists()
        assert remote(d, "alice", "result", name="a")["text"]
    finally:
        d.close()


@pytest.mark.parametrize("adopt", [True, False])
def test_lost_http_session_can_close_finished_worker(tmp_path, dots, adopt):
    d = server(tmp_path, dots)
    try:
        spawn = remote(d, "principal", "spawn", name="job", prompt="work")
        assert "code" not in spawn, spawn
        # The owning HTTP team commits the turn asynchronously. Keep its session open for the handoff.
        [owner] = d._http_teams.values()
        with owner.lock.acquire(timeout=30):
            job = owner.jobs.get(("job", 1))
        if job:
            worker = job[1]
            worker.join(30)
            assert not worker.is_alive(), "worker did not finish"
        [ready] = remote(d, "principal", "wait", names=["job"], timeout=2)["ready"]
        assert ready["name"] == "job" and ready["status"] == "completed"
        assert owner.lease.is_locked
        assert remote(d, "principal", "result", session="next", name="job")["text"]
        if adopt:
            page = remote(d, "principal", "adopt", session="next", name="job")
            assert page.get("status") == "completed", page
        page = remote(d, "principal", "close", session="next", name="job")
        assert page.get("status") == "closed", page
    finally:
        d.close()


def test_new_http_session_cannot_claim_a_running_worker(tmp_path, dots):
    started, finish = threading.Event(), threading.Event()
    answer = dots.asb.script

    def hold(*args):
        started.set()
        assert finish.wait(10)
        return answer(*args)

    dots.asb.script = hold
    d = server(tmp_path, dots)
    try:
        remote(d, "principal", "spawn", name="job", prompt="work")
        assert started.wait(5)
        for action in ("adopt", "close"):
            page = remote(d, "principal", action, session="next", name="job")
            assert page.get("code") == "not_owner", page
    finally:
        finish.set()
        d.close()


def test_a01_legacy_requires_proof(tmp_path, dots):
    d = server(tmp_path, dots)
    try:
        tool(d, "spawn", name="old", prompt="private")
        wait_ready(d, ["old"])
        path = d.team._path("old")
        row = json.loads(path.read_text())
        row["owner"] = "a" * 32
        for field in ("owner_transport", "owner_principal"):
            row.pop(field, None)
        path.write_text(json.dumps(row))
        assert tool(d, "adopt", name="old")["isError"]
        assert tool(d, "result", name="old")["isError"]
    finally:
        d.close()


@pytest.mark.parametrize("suffix", ["", " This is only an example."])
def test_a02_prose_inert_with_media(tmp_path, suffix):
    from unittest.mock import Mock

    from dot_bridge.agents import _WorkspaceClient
    from dot_bridge.workspace import workspace_tools
    from dot_bridge.workspace_turn import run_workspace_turn

    text = '{"tool":"workspace_read","args":{"path":"a"}}' + suffix
    client = Mock()
    client.run_turn.side_effect = [
        SimpleNamespace(thread_id="t", status="completed", usage={}, text=text),
        AssertionError("duplicate turn"),
    ]
    handler = Mock(return_value={"text": "private"})
    specs, _ = workspace_tools(tmp_path, False)
    image = object()
    result = run_workspace_turn(
        _WorkspaceClient(client, SimpleNamespace(parts=[image])),
        "task",
        dynamic_tools=specs,
        tool_handler=handler,
        retain_thread=True,
    )
    assert result.text == text and client.run_turn.call_args.args[0][-1] is image
    handler.assert_not_called()


def test_a02_dynamic_permissions(tmp_path):
    from dot_bridge.workspace import workspace_tools
    from dot_bridge.workspace_turn import run_workspace_turn

    specs, handler = workspace_tools(tmp_path, False)

    def run_turn(prompt, *, tool_handler, **kw):
        assert kw["dynamic_tools"] == specs
        with pytest.raises(ValueError):
            tool_handler("workspace_write", {"path": "bad", "text": "no"})
        with pytest.raises(ValueError):
            tool_handler("workspace_read", {"path": "a", "extra": "no"})
        assert tool_handler("workspace_list", {}) == {"entries": []}
        return SimpleNamespace(thread_id="t", status="completed", text="done", usage={})

    run_workspace_turn(SimpleNamespace(run_turn=run_turn), "task", dynamic_tools=specs, tool_handler=handler)


@pytest.mark.parametrize("during", [False, True])
def test_a03_link_alias(tmp_path, monkeypatch, during):
    import os

    from dot_bridge.input_files import InputFileError, read_inputs

    root = tmp_path / "root"
    root.mkdir()
    file = root / "a"
    outside = tmp_path / "outside"
    if during:
        file.write_text("private")
        original = os.fstat
        count = 0

        def changed(fd):
            nonlocal count
            st = original(fd)
            if os.path.samestat(st, file.stat()):
                count += 1
                if count == 2:
                    return SimpleNamespace(st_mode=st.st_mode, st_dev=st.st_dev, st_ino=st.st_ino, st_nlink=2)
            return st

        monkeypatch.setattr(os, "fstat", changed)
    else:
        outside.write_text("private")
        file.hardlink_to(outside)
    with pytest.raises(InputFileError):
        read_inputs(root, ["a"])


@pytest.mark.parametrize("terminal", [None, "completed", "failed"])
def test_a04_a05_followup_exit(tmp_path, monkeypatch, terminal):
    import sys

    from test_f13 import record

    from dot_bridge import fleet

    folder, row = record(tmp_path)
    row.update(thread="existing", terminal="completed", admission="accepted", prompt="next")
    fleet._atomic_write_json(folder / "state.json", row)
    calls = []

    def command(row):
        calls.append(1)
        events = [] if terminal is None else [dict(type="turn." + terminal), dict(type="error")]
        if len(calls) > 1:
            events = [dict(type="turn.completed")]
        return [
            sys.executable,
            "-I",
            "-c",
            "import sys;print("
            + repr("\n".join(map(json.dumps, events)))
            + ");sys.exit("
            + str(int(len(calls) == 1))
            + ")",
        ]

    monkeypatch.setattr(fleet, "command", command)
    fleet.supervise(folder)
    result = fleet.load(folder)
    assert len(calls) == 1
    if terminal == "completed":
        assert result["terminal"] == "completed" and result["status"] == "report_failed"
    else:
        assert result["status"] == (terminal or "check_delivery")
    if terminal:
        assert result["teardown_error"] == "nonzero exit"
    else:
        assert result["admission"] == "uncertain" and result["prompt"] == "next"


def test_a04_launch_failure_retries_brief(tmp_path, monkeypatch):
    import sys

    from test_f13 import record

    from dot_bridge import fleet

    folder, row = record(tmp_path)
    row.update(thread="existing")
    fleet._atomic_write_json(folder / "state.json", row)
    calls = []

    def command(row):
        calls.append(1)
        if len(calls) == 1:
            return [str(tmp_path / "missing.exe")]
        return [
            sys.executable,
            "-I",
            "-c",
            """import sys
assert sys.stdin.buffer.read().startswith(b"go")
from pathlib import Path
Path(sys.argv[1]).write_text("fresh")
print('{"type":"turn.completed"}')""",
            row["pending_report"],
        ]

    monkeypatch.setattr(fleet, "command", command)
    fleet.supervise(folder)
    assert fleet.load(folder)["status"] == "completed"


@pytest.mark.parametrize("history", [None, "", "full", "Question?"])
def test_a06_verified_orphan_history(tmp_path, dots, history):
    d = server(tmp_path, dots)
    try:
        tool(d, "spawn", name="lost", prompt="private")
        wait_ready(d, ["lost"])
        row = d.team._load(d.team._path("lost"))
        row.update(
            owner="a" * 32,
            status="running",
            turns=[],
            inflight={"1": ["lost"]},
            thread_id="thread",
            remote_turn="remote",
            question_targets=["lost"] if history == "Question?" else [],
        )
        d.team._save(row)

        def recover(thread, turn, **kw):
            if not kw.get("verify_history") or not kw.get("propagate_error"):
                return ("completed", "", None, None)
            assert kw["images"] and (thread, turn) == ("thread", "remote")
            if history is None:
                raise BridgeError("missing", code="stream_lost")
            return ("completed", history, None, None)

        dots.asb._try_recover_completed_turn = recover
        adopted = tool(d, "adopt", name="lost")["structuredContent"]
        page = tool(d, "result", name="lost")["structuredContent"]
        if history is None:
            assert adopted["status"] == "failed" and page["error_code"] == "stream_lost"
        else:
            assert page["text"] == history
            if history == "Question?":
                assert page["status"] == "needs_input" and page["question"] == history
            else:
                assert page["status"] == "completed"
    finally:
        d.close()


def test_a07_steer_replay_after_completion(tmp_path, dots):
    from test_f13 import response

    dots.asb.script = lambda *_: []
    d = server(tmp_path, dots)
    try:
        tool(d, "spawn", name="live", prompt="go")
        for _ in range(20):
            if any(
                e["message"] == "running"
                for e in tool(d, "wait", activity=True, timeout=0.25)["structuredContent"]["activity"]
            ):
                break
        calls = []

        def lost(*args, **kwargs):
            calls.append(1)
            raise ConnectionError

        dots.asb.add_user_message = lost
        args = dict(name="live", message="hint", steer=True, request_key="once")
        assert tool(d, "send", **args)["structuredContent"]["status"] == "check_delivery"
        first = dots.asb.added[0]
        for item in response(first["thread"], first["turn"], "ok"):
            dots.asb.feed(first["thread"]).put(item)
        wait_ready(d, ["live"])
        assert tool(d, "send", **args)["structuredContent"]["status"] == "check_delivery"
        row = d.team._load(d.team._path("live"))
        row["released"] = {"remote_archive": "confirmed", "container": "stopped", "slot": "released"}
        d.team._save(row)
        assert tool(d, "send", **args)["structuredContent"]["status"] == "check_delivery"
        assert len(calls) == 1
    finally:
        d.close()


def test_a08_ambiguous_close_survives_restart(tmp_path, dots, monkeypatch):
    from dot_bridge import agents

    d = server(tmp_path, dots)
    try:
        tool(d, "spawn", name="lost", prompt="private")
        wait_ready(d, ["lost"])
        monkeypatch.setattr(agents, "release_dot_workers", lambda *a, **k: {"remote_archive": "unknown"})
        receipt = tool(d, "close", name="lost")["structuredContent"]
        assert receipt["status"] == "cleanup_pending"
        assert "private" not in d.team._path("lost").read_text()
    finally:
        d.close()
    d = server(tmp_path, dots)
    try:
        assert tool(d, "list", compact=True)["structuredContent"]["agents"][0]["status"] == "cleanup_pending"
        monkeypatch.setattr(agents, "release_dot_workers", lambda *a, **k: {"remote_archive": "not_needed"})
        assert tool(d, "close", name="lost")["structuredContent"]["status"] == "cleanup_pending"
    finally:
        d.close()


@pytest.mark.parametrize(
    "archive,container,release",
    [("unknown", None, "released"), ("confirmed", "still_running", "stopping"), ("confirmed", "stopped", "not_held")],
)
def test_a08_managed_handoff_needs_proof(tmp_path, dots, monkeypatch, archive, container, release):
    from dot_bridge import agents

    d = server(tmp_path, dots)
    try:
        monkeypatch.setattr(
            agents, "release_dot_workers", lambda *a, **k: {"remote_archive": archive, "container": container}
        )
        monkeypatch.setattr(d.team, "_container_lock", lambda: SimpleNamespace(release=lambda **k: release))
        with pytest.raises(BridgeError, match="(?i)unconfirmed"):
            d.team._release_managed(None, {"name": "worker"})
    finally:
        d.close()


@pytest.mark.parametrize("ending", ["delete", "timeout", "cancel", "disconnect", "other"])
def test_a09_scoped_expiry(tmp_path, dots, monkeypatch, ending):
    from dot_bridge import env_access, http_server, mcp_stdio
    from dot_bridge.agents import wait_delivery
    from dot_bridge.profiles import resolve_profile

    d = mcp_stdio.McpDispatcher(
        resolve_profile(codex_home=tmp_path),
        tool_set="full",
        client_factory=lambda _: dots,
        enable_destructive_tools=True,
    )
    state = http_server._ServerState(d, None, None, None, None)
    stopped = []
    worker = "env-" + "f" * 32
    scope = json.dumps(["alice", "s"])

    def stop(self, handle, *, owner=None, session_close=False):
        assert session_close
        assert not d._team_lock.locked() and not state.mcp_lock.locked()
        stopped.append((handle, owner))
        return {"status": "released"}

    def start(self, *, cancel, owner=None, **kw):
        if ending == "cancel":
            cancel.set()
        if ending == "delete":
            assert state.end_session(scope)
            state.expire_sessions()
        return {"worker": worker}

    monkeypatch.setattr(env_access.Environments, "start", start)
    monkeypatch.setattr(env_access.Environments, "stop", stop)

    def invoke(name, s, **args):
        return d.handle_message(
            {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
            scope=s,
            profile_override=d.profile_ctx,
        )["result"]

    try:
        state.reserve_session(scope, ("client", "1"), False)
        with wait_delivery() as deliver:
            invoke("env_start", scope)
            if ending != "disconnect":
                deliver()
        state.release_session(scope)
        if ending == "timeout":
            state.mcp_idle[scope] -= 999999
        if ending == "other":
            assert invoke("env_stop", json.dumps(["alice", "other"]), worker=worker)["isError"]
            assert invoke("env_stop", scope, worker="env-" + "e" * 32)["isError"]
            assert not stopped
            state.end_session(scope)
        state.expire_sessions()
        assert stopped == [(worker, scope)]
    finally:
        d.close()


def test_a10_corrupt_sibling(tmp_path, dots):
    d = server(tmp_path, dots)
    try:
        d.team.recovery_identity = "f" * 64
        tool(d, "spawn", name="good", prompt="hello")
        bad = d.team._path("bad")
        bad.write_text("{")
        original = json.loads(d.team._path("good").read_text())
        for name, changes in [
            ("nested", {"turns": [None]}),
            ("nested2", {"environment": ["bad"]}),
            ("badqueue", {"queue_order": "first", "status": "running"}),
            (
                "invalid",
                {
                    "turns": [
                        dict(
                            turn=1, text="", status="completed", settings={"confirmed": {"good": {"context": "broken"}}}
                        )
                    ]
                },
            ),
            ("wrong", {"name": "!"}),
            ("broken", {"helpers": 42}),
            ("damaged", {"settings": {"confirmed": [1]}}),
        ]:
            d.team._path(name).write_text(json.dumps({**original, "name": name, **changes}))
        roster = tool(d, "list")["structuredContent"]
        assert roster["registry_incomplete"] and [r["name"] for r in roster["agents"]] == ["good"]
        with long_waits(d):
            result = tool(d, "wait", names=["good"], timeout=30)["structuredContent"]
        assert result["registry_incomplete"] and result["ready"]
        assert not tool(d, "result", name="good")["isError"]
        assert not tool(d, "send", name="good", message="more")["isError"]
        wait_ready(d, ["good"])
        for action, args in (("spawn", {"prompt": "new"}), ("adopt", {})):
            assert tool(d, action, name="bad", **args)["structuredContent"]["code"] == "invalid_registry"
        assert tool(d, "spawn", name="new", assignments=[{"name": "bad", "prompt": "new"}])["isError"]
        assert bad.read_text() == "{"
    finally:
        d.close()


@pytest.mark.parametrize("opt", [False, True])
def test_a11_question_is_negotiated(tmp_path, dots, opt, monkeypatch):
    from test_f13 import response

    literal = "[[NEEDS_INPUT]] Color?"
    gate = threading.Event()

    def script(t, n, p):
        if p == "slow":
            gate.wait()
        return response(t, n, literal if p == "ask" else "finished")

    dots.asb.script = script
    d = server(tmp_path, dots, result_root=tmp_path)
    try:
        published_at = None
        publish = d.team._publish_part

        def observe(*args, **kwargs):
            nonlocal published_at
            publish(*args, **kwargs)
            published_at = d.team._changes.sequence

        monkeypatch.setattr(d.team, "_publish_part", observe)
        args = {"expect_input": True} if opt else {}
        assert not tool(
            d,
            "spawn",
            name="pair",
            assignments=[dict(name="ask", prompt="ask", **args), dict(name="slow", prompt="slow")],
        )["isError"]
        if opt:
            page = wait_ready(d, ["pair"], all=True)[0]
            assert page["status"] == "needs_input" and page["question"] == "Color?"
        else:
            # Release the sibling only after wait-all chose to keep waiting.
            wait = d.team._changes.wait

            def release(observed, timeout):
                if published_at is not None and observed >= published_at:
                    gate.set()
                wait(observed, timeout)

            monkeypatch.setattr(d.team._changes, "wait", release)
            page = wait_ready(d, ["pair"], all=True)[0]
            assert literal in page["text"] and page["status"] == "completed"
        if opt:
            gate.set()
            page = wait_ready(d, ["pair"], all=True)[0]
        assert "finished" in page["text"]
        assert not tool(d, "result", name="ask", save_to="answer.txt")["isError"]
        assert (tmp_path / "answer.txt").read_text() == literal
    finally:
        gate.set()
        d.close()


def test_a11_only_first_reply_is_a_question(tmp_path, dots):
    from test_f13 import response

    dots.asb.script = lambda t, n, p: response(t, n, "Color?" if p == "ask" else "[[NEEDS_INPUT]] literal")
    d = server(tmp_path, dots)
    try:
        tool(d, "spawn", name="one", prompt="ask", expect_input=True)
        first = wait_ready(d, ["one"])[0]
        assert first["question"] == "Color?" and first["status"] == "needs_input"
        tool(d, "send", name="one", message="blue")
        second = wait_ready(d, ["one"])[0]
        assert second["status"] == "completed" and second["text"] == "[[NEEDS_INPUT]] literal"
    finally:
        d.close()


def test_a04_resume_launch_failure_keeps_original_admission(tmp_path, monkeypatch):
    import sys

    from test_f13 import record

    from dot_bridge import fleet

    folder, row = record(tmp_path)
    row.update(thread="existing")
    fleet._atomic_write_json(folder / "state.json", row)

    def command(data):
        if data["attempt"] == 1:
            return [sys.executable, "-I", "-c", 'print(\'{"type":"turn.started"}\')']
        return [str(tmp_path / "missing.exe")]

    monkeypatch.setattr(fleet, "command", command)
    fleet.supervise(folder)
    result = fleet.load(folder)
    assert result["admission"] == "accepted" and result["prompt"] == "go"
    assert result["status"] == "launch failed"


def test_a05_terminal_precedes_watchdog(tmp_path, monkeypatch):
    import sys

    from test_f13 import record

    from dot_bridge import fleet

    folder, _ = record(tmp_path)
    monkeypatch.setattr(fleet, "stall", lambda row, now: "no events" if row.get("terminal") else None)
    monkeypatch.setattr(
        fleet, "command", lambda row: [sys.executable, "-I", "-c", 'print(\'{"type":"turn.completed"}\')']
    )
    fleet.supervise(folder)
    result = fleet.load(folder)
    assert result["status"] == "report_failed" and result["terminal"] == "completed"
    assert result["attempt"] == 1 and result["teardown_error"] == "stalled"


def test_a06_image_only_list_items(tmp_path, dots):
    import io

    from PIL import Image
    from test_w3_b import generation

    d = server(tmp_path, dots, result_root=tmp_path)
    try:
        tool(d, "spawn", name="lost", prompt="private")
        wait_ready(d, ["lost"])
        row = d.team._load(d.team._path("lost"))
        row.update(owner="a" * 32, status="running", turns=[], inflight={"1": ["lost"]}, thread_id="t", remote_turn="u")
        d.team._save(row)
        stream = io.BytesIO()
        Image.new("RGB", (8, 8), "purple").save(stream, "PNG")
        dots.asb.listed_turns["t"] = [dict(id="u", status="completed", items=[])]
        dots.asb.list_items = lambda *args, **kw: {"items": [generation(SimpleNamespace(data=stream.getvalue()))]}
        assert adopt(d, "lost")["status"] == "completed"
        result = tool(d, "result", name="lost")
        assert result["structuredContent"]["text"] == ""
        assert result["structuredContent"]["artifacts"][0]["bytes"] == len(stream.getvalue())
        assert not any(item["type"] == "image" for item in result["content"])
        exported = tool(d, "result", name="lost", export_artifacts=True, inline_artifacts=True)
        assert not exported["isError"]
        assert any(item["type"] == "image" for item in exported["content"])
    finally:
        d.close()


def test_a01_stdio_principals_are_distinct(tmp_path, dots, monkeypatch):
    import os

    identity = "getlogin" if os.name == "nt" else "geteuid"
    monkeypatch.setattr(os, identity, lambda: "first" if os.name == "nt" else 1)
    first = server(tmp_path, dots)
    try:
        tool(first, "spawn", name="job", prompt="private")
        wait_ready(first, ["job"])
    finally:
        first.close()
    monkeypatch.setattr(os, identity, lambda: "second" if os.name == "nt" else 2)
    second = server(tmp_path, dots)
    try:
        assert tool(second, "list")["structuredContent"]["agents"] == []
        assert tool(second, "close", name="job")["isError"]
    finally:
        second.close()


def test_a08_failed_unlock_keeps_pending(tmp_path, dots, monkeypatch):
    from dot_bridge import agents

    d = server(tmp_path, dots)

    def fail(**kwargs):
        raise OSError("unavailable")

    try:
        monkeypatch.setattr(
            agents, "release_dot_workers", lambda *a, **k: {"remote_archive": "confirmed", "container": "stopped"}
        )
        monkeypatch.setattr(d.team, "_container_lock", lambda: SimpleNamespace(release=fail))
        with pytest.raises(BridgeError) as caught:
            d.team._release_managed(None, {"name": "worker"})
        assert caught.value.code == "cleanup_pending"
    finally:
        d.close()


def test_a01_environment_aliases_resolve_only_owned_workers(tmp_path, dots, monkeypatch):
    from dot_bridge import env_access, mcp_stdio
    from dot_bridge.dots_workers import worker_key
    from dot_bridge.worker_plane import key_hash

    d = server(tmp_path, dots)
    monkeypatch.setattr(env_access, "open_target", lambda *a, worker, **kw: worker)

    def ctx(principal):
        return SimpleNamespace(
            profile_ctx=d.profile_ctx, http_client=("client", "1"), scope=json.dumps([principal, "session"])
        )

    try:
        remote(d, "alice", "spawn", name="job", prompt="private")
        remote(d, "alice", "wait", names=["job"], timeout=2)
        team = d._agent_team(ctx("alice"))
        row = team._load(team._path("job"))
        key = worker_key(row, "job")
        for alias in ("job", key, key_hash(key)[:12]):
            with pytest.raises(BridgeError):
                mcp_stdio._env_access(d, {"worker": alias}, ctx("bob"))
            assert mcp_stdio._env_access(d, {"worker": alias}, ctx("alice")) == key
        other = d._agent_team(ctx("bob"))
        assert not any("turns" in ticket or "preview" in ticket for ticket in other._rows(scheduling=True))
    finally:
        d.close()


@pytest.mark.parametrize("rid", ["valid", ""])
def test_a02_dynamic_request_id(tmp_path, rid):
    from unittest.mock import Mock

    from test_w3_b import Wire
    from test_worker_plane import tool_req

    from dot_bridge.workspace import workspace_tools
    from dot_bridge.workspace_turn import run_workspace_turn

    rpc = Wire()
    rpc.script = lambda t, n, p: [tool_req(t, n, rid, "workspace_list", {})] * 2
    specs, handler = workspace_tools(tmp_path, False)
    handler = Mock(wraps=handler)

    def run():
        return run_workspace_turn(
            rpc, "inspect", thread_id="t", retain_thread=True, dynamic_tools=specs, tool_handler=handler, timeout=3
        )

    if rid:
        assert run().status == "completed"
        handler.assert_called_once_with("workspace_list", {})
    else:
        with pytest.raises(BridgeError) as caught:
            run()
        assert caught.value.code == "unknown_tool_call"
        handler.assert_not_called()


def test_a09_failed_expiry_is_recoverable(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from test_w3_c import Compute, make_bundle

    from dot_bridge import env_access, http_server, mcp_stdio
    from dot_bridge.profiles import resolve_profile

    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    upstream = Compute()
    bundle = make_bundle(upstream)
    d = mcp_stdio.McpDispatcher(resolve_profile(codex_home=tmp_path), tool_set="full", client_factory=lambda _: bundle)
    state = http_server._ServerState(d, None, None, None, None)
    scope = json.dumps(["alice", "session"])
    try:
        state.reserve_session(scope, ("client", "1"), False)
        started = d.handle_message(
            {"id": 1, "method": "tools/call", "params": {"name": "env_start", "arguments": {}}},
            scope=scope,
            profile_override=d.profile_ctx,
        )
        worker = started["result"]["structuredContent"]["worker"]
        manager = d._standalone[worker].manager
        state.release_session(scope)
        assert state.end_session(scope)
        with monkeypatch.context() as patch:
            patch.setattr(manager, "_wait", Mock(side_effect=BridgeError("unavailable")))
            state.expire_sessions()
        assert worker not in d._standalone
        assert manager.records()[worker]["state"] == "cleanup_pending"
        assert env_access.Environments(tmp_path, bundle.backend, upstream).gc()["released"] == [worker]
        assert len(upstream.archived) == 1
    finally:
        d.close()
