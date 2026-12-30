# SPDX-License-Identifier: 0BSD
"""Core MCP regression tests with disposable profiles and scripted clients."""

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_agent_tools import long_waits
from test_cloud_worker_env import FakeAsb as ConfigAsb
from test_cloud_worker_env import ready_config
from test_dots_workers import _UnavailablePool
from test_fix_f import codex_bundle, server, tool, wait_ready
from test_qa_blind_fixes import make_bundle
from test_worker_plane import FakeAsb, FakeBackend, make_pool

from dot_bridge import agent_spec, mcp_stdio
from dot_bridge import cloud_worker_env as cloud
from dot_bridge.agent_spec import worker_tool
from dot_bridge.asb import environment_activity
from dot_bridge.cli import _build_parser
from dot_bridge.errors import AuthError, BridgeError
from dot_bridge.input_files import read_inputs
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import resolve_profile
from dot_bridge.provider_bridge import progress_line
from dot_bridge.result_files import check_relative
from dot_bridge.worker_plane import WorkerUnavailable


@pytest.fixture(autouse=True)
def no_spares(monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")


def rpc(dispatcher, profile, scope, action, **args):
    msg = {"id": 1, "method": "tools/call", "params": {"name": action, "arguments": args}}
    result = dispatcher.handle_message(msg, profile_override=profile, scope=scope)
    return result["result"]["structuredContent"]


def test_pinned_teams_and_scoped_control(tmp_path):
    (tmp_path / "base").mkdir()
    (tmp_path / "pinned").mkdir()
    base = resolve_profile(codex_home=tmp_path / "base")
    pinned = resolve_profile(codex_home=tmp_path / "pinned")
    bundles = {}

    def clients(ctx):
        bundles[ctx.codex_home] = codex_bundle()
        return bundles[ctx.codex_home]

    d = McpDispatcher(base, tool_set="workers", client_factory=clients, allow_codex_credits=True)
    try:
        rpc(d, pinned, "alpha", "worker_spawn", name="job", prompt="hi", backend="codex")
        assert set(bundles) == {pinned.codex_home}
        assert rpc(d, base, "alpha", "worker_list")["agents"] == []
        for scope in ("beta", "other-principal"):
            assert not rpc(d, pinned, scope, "worker_wait", timeout=0)["ready"]
            assert rpc(d, pinned, scope, "worker_send", name="job", message="stop")["code"] == "not_owner"
            assert rpc(d, pinned, scope, "worker_close", name="job")["code"] == "not_owner"
        assert rpc(d, pinned, "alpha", "worker_wait")["ready"][0]["name"] == "job"
        hidden = rpc(d, pinned, "beta", "worker_wait", names=["job"], timeout=0)
        assert hidden["code"] == "unknown_id" and "ready" not in hidden
        assert rpc(d, pinned, "beta", "worker_result", name="job")["code"] == "not_owner"
        assert rpc(d, pinned, "alpha", "worker_close", name="job")["status"] == "closed"
    finally:
        d.close()
    assert not list(pinned.codex_home.rglob("*.owner"))


@pytest.mark.parametrize("action,args", [("env_exec", {"argv": ["pwd"]}), ("env_write", {"path": "a", "text": "ok"})])
def test_env_gate(tmp_path, monkeypatch, action, args):
    access = Mock()
    access.return_value.exec.return_value = access.return_value.write.return_value = {"ok": True}
    monkeypatch.setattr(mcp_stdio, "_env_access", access)
    ctx = resolve_profile(codex_home=tmp_path)
    for enabled in (False, True):
        d = McpDispatcher(ctx, tool_set="full", enable_destructive_tools=enabled)
        result = rpc(d, ctx, "client", action, **args)
        if enabled:
            assert result["ok"] and access.call_count == 1
        else:
            assert result["error_code"] == result["code"] == "destructive_tool_disabled"
            access.assert_not_called()
        d.close()


@pytest.mark.parametrize("started", [True, False])
@pytest.mark.parametrize(
    "cmd", ["tool --password " + "synthetic" * 30, "curl -u user:synthetic", "cmdkey /pass:synthetic"]
)
def test_progress_command_redacted(cmd, started):
    record = environment_activity({"commandExecution": {"command": cmd}}, started=started)
    assert "synthetic" not in progress_line(record)
    assert "synthetic" not in record["command"]


@pytest.mark.parametrize("transport", ["stdio", "rooted", "remote"])
def test_file_hints_and_anchored_roots(tmp_path, monkeypatch, transport):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "work"
    root.mkdir()
    (root / "in").write_text("data")
    (tmp_path / "home").mkdir()
    ctx = resolve_profile(codex_home=tmp_path / "home")
    remote = transport == "remote"
    parser = _build_parser()
    if transport == "stdio":
        configured = parser.parse_args(["mcp", "--result-root", "work"]).result_root
    else:
        configured = parser.parse_args(["serve"] if remote else ["serve", "--mcp-result-root", "work"]).mcp_result_root
    bundle = codex_bundle()
    d = McpDispatcher(
        ctx,
        tool_set="workers",
        result_root=Path(configured) if configured else None,
        client_factory=lambda _: bundle,
        allow_codex_credits=True,
    )
    override = None if transport == "stdio" else ctx
    listing = d.handle_message({"id": 1, "method": "tools/list"}, profile_override=override)["result"]["tools"]
    result = next(t for t in listing if t["name"] == "worker_result")
    hints = result["annotations"]
    assert hints["readOnlyHint"] is False and hints["destructiveHint"] is True
    # The list has no room for a hint. The refusal of an absolute path says what is allowed.
    with pytest.raises(BridgeError, match="[Rr]elative"):
        check_relative("/outside")
    if not remote:
        assert read_inputs((Path("work"),), ["in"])[0].data == b"data"
        monkeypatch.chdir(root)
        assert read_inputs((d.team.result_root,), ["in"])[0].data == b"data"
        run = Mock(wraps=bundle.asb.run_turn)
        bundle.asb.run_turn = run
        scope = "" if override is None else "session"
        rpc(d, override, scope, "worker_spawn", backend="codex", name="work", prompt="read", files=["in"])
        assert rpc(d, override, scope, "worker_wait", timeout=2)["ready"]
        assert "data" in run.call_args.args[0]
        rpc(d, override, scope, "worker_result", name="work", save_to="out")
        assert (root / "out").is_file()
    d.close()


def test_credit_instructions_and_skill():
    suggestion = agent_spec.CODEX_OPT_IN_HOW
    assert "re-run " not in suggestion
    cmd = suggestion.split("`")[1].split()
    assert cmd[0] == "dot_bridge" and _build_parser().parse_args(cmd[1:]).allow_codex_credits
    assert not _build_parser().parse_args(["mcp"]).allow_codex_credits
    for description in (
        agent_spec.spawn_description(),
        mcp_stdio.PLANE_PROP["description"],
        mcp_stdio.WORKSPACE_PROP["description"],
    ):
        assert "--allow-codex-credits" not in description
    skill = agent_spec.SKILL_PATH.read_text(encoding="utf-8")
    assert (
        "worker_result" not in next(s for s in skill.splitlines() if s.startswith("Allow ")).split("as read tools")[0]
    )


@pytest.mark.parametrize("backend", ["codex", "dots"])
@pytest.mark.parametrize("names", [["a", "a"], ["batch", "a"], ["batch"]])
def test_name_collisions_before_clients(tmp_path, backend, names):
    factory = Mock(return_value=codex_bundle())
    d = McpDispatcher(
        resolve_profile(codex_home=tmp_path), tool_set="workers", allow_codex_credits=True, client_factory=factory
    )
    try:
        result = tool(d, "spawn", name="batch", backend=backend, assignments=[dict(name=n, prompt="go") for n in names])
        assert result["isError"]
        factory.assert_not_called()
    finally:
        d.close()


@pytest.mark.parametrize("remaining, delay", [(22, 22), (22.5, 23)])
def test_slot_cooldown(tmp_path, monkeypatch, remaining, delay):
    d = server(tmp_path, codex_bundle())
    monkeypatch.setattr("dot_bridge.container_lock.ContainerLock.cooldown_left", lambda self: remaining)
    assert d.team._managed_slot(None) == {"free": False, "state": "cooldown", "retry_after_s": delay}
    d.close()


def test_offline_rechecks_policy_and_version(tmp_path):
    cfg = ready_config(name=cloud.OFFLINE_CONFIG_NAME, network_policy={"disabled": {}})
    asb = ConfigAsb([cfg])
    cloud.resolve_offline(asb, tmp_path, environ={})
    cfg["network_policy"] = {"unrestricted": {}}
    with pytest.raises(BridgeError) as exc:
        cloud.resolve_offline(asb, tmp_path, environ={})
    assert exc.value.code == "network_isolation_unsupported"


@pytest.mark.parametrize("override", [{"is_owner": False}, {"status": "building"}, {"version_id": "v2"}])
def test_config_override_requires_owned_current_version(tmp_path, override):
    cfg = ready_config(network_policy={"disabled": {}}, **override)
    asb = ConfigAsb([cfg])
    with pytest.raises(BridgeError) as exc:
        cloud.resolve_offline(asb, tmp_path, environ={cloud.OFFLINE_ENV_OVERRIDE: cfg["id"]})
    assert exc.value.code == "network_isolation_unsupported"
    with pytest.raises(cloud.CloudEnvConfigError, match="Required worker configuration"):
        cloud.resolve(asb, tmp_path, environ={cloud.ENV_OVERRIDE: cfg["id"]})


def test_resume_failed_update(tmp_path, monkeypatch):
    cfg = ready_config(install_script="old")
    asb = ConfigAsb([cfg])

    def approve(self, config_id, spec, **kwargs):
        cfg.update(ready_config(spec))
        return cfg

    monkeypatch.setattr(cloud.ConfigService, "update", approve)
    bake = Mock(side_effect=[cloud.CloudEnvConfigError("failed"), {"ok": True}])
    monkeypatch.setattr(cloud, "build_snapshot", bake)
    with pytest.raises(cloud.CloudEnvConfigError):
        cloud.cloudenv_command(asb, tmp_path, "update")
    assert cloud.cloudenv_command(asb, tmp_path, "update")[0]["updated"]
    assert not cloud.cloudenv_command(asb, tmp_path, "update")[0]["updated"]
    assert bake.call_count == 2


def acquire(pool, **kwargs):
    return pool.acquire(
        "k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None, **kwargs
    )


@pytest.mark.parametrize("allow_full", [False, True])
def test_inherited_bound(tmp_path, allow_full):
    asb = FakeAsb()
    asb.turns.update({f"fork-{n}": 2 for n in range(1, 6)})
    options = {"strategies": ("fork_full",)} if allow_full else {}
    pool = make_pool(tmp_path, FakeBackend(), asb, **options)
    try:
        # Even a compatibility fork must not inherit a previous assignment.
        with pytest.raises(WorkerUnavailable):
            acquire(pool)
        assert asb.archived and len(asb.archived) == len(asb.forks)
    finally:
        pool.close()


@pytest.mark.parametrize("hook", ["_inherited_turns", "_thread_effort", "_bind", "_thread_sandbox"])
def test_fork_setup_failure_retries_archive(tmp_path, monkeypatch, hook):
    from dot_bridge.cloud_env import EnvironmentSpec

    asb = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), asb)
    monkeypatch.setattr(pool, hook, Mock(side_effect=AuthError("expired")))
    pool.env_config_resolver = lambda *args: cloud.Resolution(cloud.BASE_CONFIG_ID, "/workspace", "base")
    archive = Mock(side_effect=[OSError(), {}])
    asb.archive_thread = archive
    try:
        with pytest.raises(AuthError):
            acquire(pool, environment=EnvironmentSpec(mode="managed", allow_writes=True))
        archive.assert_called_once_with("fork-1")
        assert pool.gc(older_than_s=0)["retry_deferred"] == 1
        next_attempt = pool.clock() + 60
        monkeypatch.setattr(pool, "clock", lambda: next_attempt)
        assert pool.gc(older_than_s=0)["archived"] == 1
        assert archive.call_count == 2
    finally:
        pool.close()


def test_gc_does_not_archive_adopted_thread(tmp_path, monkeypatch):
    asb = FakeAsb()
    first = make_pool(tmp_path, FakeBackend(), asb)
    original = acquire(first)
    first.close(keep_adoptable=True)
    gc = make_pool(tmp_path, FakeBackend(), asb)
    second = make_pool(tmp_path, FakeBackend(), asb)
    snapshot = threading.Event()
    resume = threading.Event()
    alive = gc._owner_alive

    def pause(owner):
        snapshot.set()
        assert resume.wait(4)
        return alive(owner)

    monkeypatch.setattr(gc, "_owner_alive", pause)
    thread = threading.Thread(target=gc.gc, kwargs={"older_than_s": 0})
    thread.start()
    try:
        assert snapshot.wait(2)
        assert acquire(second).thread_id == original.thread_id
        resume.set()
        thread.join(3)
        assert not thread.is_alive()
        assert not asb.archived
        assert gc._row(original.key_hash)["owner"] == second.owner
    finally:
        resume.set()
        thread.join()
        second.close()
        gc.close()


@pytest.mark.parametrize("late", [False, True])
def test_first_turn_upload_failure(tmp_path, monkeypatch, late):
    from test_cloud_env import EnvAsb

    from dot_bridge.worker_plane import WorkerSession

    asb = EnvAsb()
    d = server(tmp_path, make_bundle(asb), result_root=tmp_path)
    (tmp_path / "file").write_text("input")
    drained = threading.Event()

    def upload(self, files, *, cancel_event, **kwargs):
        if late:
            cancel_event.wait(2)
        drained.set()
        raise BridgeError("upload", code="input_upload_failed")

    monkeypatch.setattr(WorkerSession, "upload_files", upload)
    try:
        tool(d, "spawn", name="upload", environment="managed", prompt="go", timeout_s=1, files=["file"])
        page = wait_ready(d, ["upload"])[0]
        assert page["error_code"] == "input_upload_failed" and page["status"] == "failed"
        assert drained.is_set()
    finally:
        d.close()


PAIR = [dict(name=n, prompt=n) for n in ("a", "b")]


def test_room_assignment_timeout_and_parts(tmp_path, monkeypatch):
    bundle = make_bundle(FakeAsb())
    bundle.backend = Mock()
    bundle.backend.resolve_dot.return_value = ({"id": "dot"}, "room")
    bundle.backend.send_message.return_value = {"message_id": "m"}
    requests = []

    def report(*args, **kwargs):
        req = json.loads(bundle.backend.send_message.call_args.args[0].splitlines()[-1])
        names = [a["name"] for a in req["assignments"]]
        requests.append((names, kwargs["wait_seconds"]))
        return [
            {
                "is_from_dot": True,
                "text": json.dumps(
                    {
                        "run": req["run"],
                        "workers": [dict(name=n, status="completed", answer="answer " + n) for n in names],
                    }
                ),
            }
        ]

    monkeypatch.setattr("dot_bridge.dots_workers.wait_for_dot_reply", report)
    d = server(tmp_path, bundle)
    d.team.pool_factory = lambda _: _UnavailablePool()
    try:
        tool(d, "spawn", name="batch", assignments=PAIR)
        wait_ready(d, ["batch"], all=True)
        tool(d, "send", name="a", message="again", timeout_s=1)
        wait_ready(d, ["batch"], all=True)
        assert requests[-1][0] == ["a"] and 0 < requests[-1][1] <= 1
        result = tool(d, "result", name="a")["structuredContent"]
        assert result["turn"] == 2 and "answer a" in result["text"] and not result["guarantees"]["model"]
        assert tool(d, "result", name="b")["structuredContent"]["turn"] == 1
    finally:
        d.close()


@pytest.mark.parametrize("backend", ["codex", "dots"])
def test_early_parts_and_parallel_sends(tmp_path, backend):
    bundle = codex_bundle() if backend == "codex" else make_bundle(FakeAsb())
    gate = threading.Event()
    started = threading.Event()
    again = threading.Event()
    first = threading.Event()

    def block(text):
        if text == "b":
            started.set()
            gate.wait(5)
        if text == "again a":
            first.set()
            gate.wait(5)
        if text == "again b":
            again.set()

    if backend == "codex":
        original = bundle.asb.run_turn

        def run(prompt, **kw):
            block(prompt)
            return original(prompt, **kw)

        bundle.asb.run_turn = run
    else:
        original = bundle.asb.script

        def script(thread, turn, text):
            block(text)
            return original(thread, turn, text)

        bundle.asb.script = script
    d = server(tmp_path, bundle)
    try:
        tool(d, "spawn", name="batch", backend=backend, assignments=PAIR)
        assert started.wait(2)
        ready = wait_ready(d, ["a"])
        assert ready and ready[0]["name"] == "a"
        assert tool(d, "result", name="a")["structuredContent"]["status"] == "completed"
        queued = tool(d, "send", name="b", message="again b")["structuredContent"]
        assert queued["status"] == "queued" and queued["name"] == "b" and queued["batch"] == "batch"
        gate.set()
        wait_ready(d, ["batch"], 2, all=True)
        assert again.is_set()
        again.clear()
        gate.clear()
        tool(d, "send", name="a", message="again a")
        assert first.wait(2)
        tool(d, "send", name="b", message="again b")
        assert again.wait(2)
        assert wait_ready(d, ["b"])[0]["turn"] == 4
        gate.set()
        # The member wait consumed turn 4 across all selectors.
        assert [r["turn"] for r in wait_ready(d, ["batch"], all=True)] == [3]
        assert not tool(d, "wait", timeout=0)["structuredContent"]["ready"]
        assert tool(d, "result", name="a")["structuredContent"]["turn"] == 3
        assert tool(d, "result", name="batch", turn=4)["structuredContent"]["turn"] == 4
    finally:
        gate.set()
        d.close()


@pytest.mark.parametrize("backend", ["codex", "dots"])
def test_mixed_and_later_failed_helper(tmp_path, backend, monkeypatch):
    bundle = codex_bundle() if backend == "codex" else make_bundle(FakeAsb())

    def fail(text):
        if text in ("b", "again"):
            raise BridgeError("sensitive detail", code="dot_worker_limit")

    if backend == "codex":
        orig = bundle.asb.run_turn

        def run(prompt, **kw):
            fail(prompt)
            return orig(prompt, **kw)

        bundle.asb.run_turn = run
    else:
        from dot_bridge.worker_plane import WorkerSession

        orig = WorkerSession.start_turn

        def run(self, text, **kw):
            fail(text)
            return orig(self, text, **kw)

        monkeypatch.setattr(WorkerSession, "start_turn", run)
    d = server(tmp_path, bundle)
    try:
        tool(d, "spawn", name="batch", backend=backend, assignments=PAIR)
        wait_ready(d, ["batch"], all=True)
        bad = tool(d, "result", name="b")["structuredContent"]
        assert bad["status"] == "failed" and bad["error_code"] == "dot_worker_limit"
        assert bad["error"] and "sensitive detail" not in str(bad)
        tool(d, "send", name="a", message="again")
        with long_waits(d):
            page = tool(d, "wait", names=["a"], timeout=30)["structuredContent"]["ready"][0]
        assert page["turn"] == 2 and page["error_code"] == "dot_worker_limit"
        assert tool(d, "result", name="a")["structuredContent"]["turn"] == 2
    finally:
        d.close()


@pytest.mark.parametrize("mixed", [True, False])
def test_codex_timeout_partial(tmp_path, mixed):
    bundle = codex_bundle()
    orig = bundle.asb.run_turn

    def run(prompt, **kw):
        if prompt == "a":
            return SimpleNamespace(status="timeout", usage={}, text="partial")
        return orig(prompt, **kw)

    bundle.asb.run_turn = run
    d = server(tmp_path, bundle)
    try:
        args = {"name": "batch", "assignments": PAIR} if mixed else {"name": "a", "prompt": "a"}
        tool(d, "spawn", backend="codex", **args)
        wait_ready(d, [args["name"]], all=True)
        page = tool(d, "result", name="a", verbose=True)["structuredContent"]
        assert page["error_code"] == "turn_timeout" and page["text"] == "partial"
        assert page["settings"]["confirmed"]["a"]["status"] == "failed"
    finally:
        d.close()


@pytest.mark.parametrize("remote", [True, False])
@pytest.mark.parametrize("kind", ["eof", "closed", "fence", "duplicate"])
def test_batch_file_boundaries(tmp_path, remote, kind):
    bundle = codex_bundle()
    a = "=== FILE: a.py ===\na=1\n=== END FILE ==="
    b = {
        "eof": "=== FILE: b.py ===\nb=2",
        "closed": "=== FILE: b.py ===\nb=2\n=== END FILE ===",
        "fence": "~~~python path=b.py\nb=2\n~~~",
        "duplicate": "=== FILE: A.py ===\nb=2\n=== END FILE ===",
    }[kind]
    bundle.asb.run_turn = lambda prompt, **kw: SimpleNamespace(
        status="completed", usage={}, text=a if prompt == "a" else b
    )
    d = server(tmp_path, bundle, result_root=None if remote else tmp_path)

    def call(action, **kwargs):
        return rpc(d, d.profile_ctx, "client", worker_tool(action), **kwargs)

    try:
        call("spawn", name="batch", backend="codex", assignments=PAIR)
        assert call("wait", names=["batch"], timeout=2, all=True)["ready"]
        result = call("result", name="batch", extract_files=True)
        if kind in ("duplicate", "eof"):
            assert result["code"] == "result_file_refused" and "files" not in result
            assert not (tmp_path / "a.py").exists() and not (tmp_path / "b.py").exists()
        elif remote:
            assert [x["content"] for x in result["files"]] == ["a=1\n", "b=2\n"]
        else:
            assert (tmp_path / "a.py").read_bytes() == b"a=1\n"
            assert (tmp_path / "b.py").read_bytes() == b"b=2\n"
    finally:
        d.close()


def test_queued_managed_turn_keeps_its_container(tmp_path, monkeypatch):
    from test_cloud_env import EnvAsb

    asb = EnvAsb()
    orig = asb.script
    started = [threading.Event(), threading.Event()]
    gates = [threading.Event(), threading.Event()]

    def block(thread, turn, text):
        i = int(text)
        started[i].set()
        gates[i].wait(4)
        return orig(thread, turn, text)

    asb.script = block
    d = server(tmp_path, make_bundle(asb))
    release = threading.Event()
    original = d.team._release_managed

    def observe(*args):
        release.set()
        return original(*args)

    monkeypatch.setattr(d.team, "_release_managed", observe)
    try:
        tool(d, "spawn", name="single", environment="managed", prompt="0")
        assert started[0].wait(2)
        assert tool(d, "send", name="single", message="1")["structuredContent"]["status"] == "queued"
        gates[0].set()
        assert started[1].wait(2)
        assert not release.wait(0.8)
    finally:
        for gate in gates:
            gate.set()
        d.close()


@pytest.mark.parametrize("kind", ["responses", "chat"])
def test_command_progress_provider_payload(tmp_path, kind):
    from test_cloud_env import harness
    from test_worker_plane import done, notif

    h = harness(tmp_path, worker_environment="managed")
    command = "tool --password " + "synthetic" * 32

    def script(thread, turn, text):
        return [
            notif(event, threadId=thread, turnId=turn, item={"commandExecution": {"command": command}})
            for event in ("itemStarted", "itemCompleted")
        ] + [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="finished"), done(thread, turn)]

    h.asb.script = script
    try:
        if kind == "responses":
            r = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "start", "stream": True})
        else:
            r = h.post(
                "/v1/chat/completions", {"model": "gpt-6.3-astra", "messages": [{"role": "user", "content": "start"}]}
            )
        assert r.status_code == 200 and "Running in the container" in r.text and "Ran " in r.text
        assert "synthetic" not in r.text
    finally:
        h.stop()


def test_offline_admission_rereads_named_config_before_each_fork(tmp_path, monkeypatch):
    from dot_bridge.cloud_env import EnvironmentSpec
    from dot_bridge.errors import AsbRpcError

    monkeypatch.delenv(cloud.OFFLINE_ENV_OVERRIDE, raising=False)
    cfg = ready_config(name=cloud.OFFLINE_CONFIG_NAME, network_policy={"disabled": {}})
    service = ConfigAsb([cfg])
    service.reads = [cfg, {**cfg, "network_policy": {"unrestricted": {}}}]
    asb = FakeAsb()
    asb.unary = service.unary
    asb.fork_thread = Mock(side_effect=AsbRpcError("unavailable"))
    pool = make_pool(tmp_path, FakeBackend(), asb)
    try:
        with pytest.raises(BridgeError) as exc:
            acquire(pool, environment=EnvironmentSpec(mode="managed", offline=True, network=False))
        assert exc.value.code == "network_isolation_unsupported"
        assert asb.fork_thread.call_count == 1 and service.names().count("ReadConfig") == 2
    finally:
        pool.close()


def test_gc_claim_excludes_concurrent_adoption(tmp_path):
    asb = FakeAsb()
    first = make_pool(tmp_path, FakeBackend(), asb)
    original = acquire(first)
    first.release("k", archive=False)
    second = make_pool(tmp_path, FakeBackend(), asb)
    started = threading.Event()
    resume = threading.Event()

    def archive(tid):
        started.set()
        assert resume.wait(4)

    asb.archive_thread = archive
    thread = threading.Thread(target=first.gc, kwargs={"older_than_s": 0})
    thread.start()
    try:
        assert started.wait(2)
        with pytest.raises(BridgeError) as exc:
            acquire(second)
        assert exc.value.code == "busy"
        resume.set()
        thread.join(2)
        assert first._row(original.key_hash)["status"] == "archived"
    finally:
        resume.set()
        thread.join()
        first.close()
        second.close()


def test_unknown_inherited_count_fails_closed(tmp_path, monkeypatch):
    pool = make_pool(tmp_path, FakeBackend(), FakeAsb())
    monkeypatch.setattr(pool, "_inherited_turns", lambda tid: None)
    try:
        with pytest.raises(WorkerUnavailable):
            acquire(pool)
        assert pool.asb.archived and len(pool.asb.archived) == len(pool.asb.forks)
    finally:
        pool.close()


def test_documented_capacity_and_destructive_tools():
    from dot_bridge import agents

    readme = (Path(agents.__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")
    # Generated from tools/list (docs.facts); the install-mcp table no longer repeats the number.
    assert f"defaults to `workers` and serves {len(agents.specs(lambda *args: args, None))} tools" in readme
    assert "Four agents may be active" not in readme
    gated = readme.split("require `--enable-destructive-tools`:", 1)[1].split("<!--", 1)[0]
    # Both paid commands require authorization when offered. Neither appears in the released tool list.
    assert {name for name in mcp_stdio.DESTRUCTIVE_GATED_TOOLS if name not in gated} == {
        "compute_replace",
        "compute_clone",
    }


def test_two_queued_assignments_can_resume_independently(tmp_path):
    bundle = codex_bundle()
    gates = {name: threading.Event() for name in ("a", "b")}
    entered = {name: threading.Event() for name in ("a", "b")}
    resumed = {name: threading.Event() for name in ("a", "b")}
    original = bundle.asb.run_turn

    def run(prompt, **kwargs):
        if prompt in gates:
            entered[prompt].set()
            gates[prompt].wait(5)
        else:
            resumed[prompt[-1]].set()
        return original(prompt, **kwargs)

    bundle.asb.run_turn = run
    d = server(tmp_path, bundle)
    try:
        tool(d, "spawn", name="batch", assignments=PAIR, backend="codex")
        for name in gates:
            assert entered[name].wait(1)
            queued = tool(d, "send", name=name, message="follow " + name)["structuredContent"]
            assert queued["status"] == "queued" and queued["name"] == name
        gates["a"].set()
        assert resumed["a"].wait(1) and not resumed["b"].is_set()
        pages = tool(d, "wait", names=["a"], timeout=1, all=True)["structuredContent"]["ready"]
        assert [p["turn"] for p in pages] == [1, 2]
        gates["b"].set()
        assert resumed["b"].wait(1)
    finally:
        for gate in gates.values():
            gate.set()
        d.close()


def test_malformed_offline_policy_refused(tmp_path):
    cfg = ready_config(name=cloud.OFFLINE_CONFIG_NAME, network_policy={"disabled": {}, "unrestricted": {}})
    with pytest.raises(BridgeError) as exc:
        cloud.resolve_offline(ConfigAsb([cfg]), tmp_path, environ={}, use_cache=False)
    assert exc.value.code == "network_isolation_unsupported"
