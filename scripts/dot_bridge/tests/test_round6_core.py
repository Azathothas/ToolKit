# SPDX-License-Identifier: 0BSD
"""Round six. Local registries and scripted transports only."""

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from filelock import FileLock
from test_cloud_env import MANAGED, EnvAsb, run_turn
from test_cloud_worker_env import FakeAsb as ConfigAsb
from test_cloud_worker_env import FakeBuildAsb, ready_config
from test_fix_f import codex_bundle, server, tool, wait_ready
from test_round2_core import PAIR, acquire, rpc
from test_worker_plane import FakeAsb, FakeBackend, done, make_pool, notif
from test_zero_setup import managed as managed

from dot_bridge import agent_spec, agents, asb, mcp_stdio, worker_plane, workspace_turn
from dot_bridge import cloud_worker_env as cloud
from dot_bridge.cli import _build_parser
from dot_bridge.errors import BridgeError
from dot_bridge.input_files import InputFile
from dot_bridge.profiles import resolve_profile


@pytest.mark.parametrize("ids", [["pc", "ctr"], ["pc"], ["dot"], ["unlisted"]])
def test_only_verified_container_receives_upload_and_setup(tmp_path, monkeypatch, ids):
    backend = FakeBackend()
    backend.list_computers = Mock(return_value={"items": [{"environment_id": i} for i in ("pc", "dot")]})
    if ids == ["unlisted"]:
        backend.list_computers.side_effect = OSError()
    transport = EnvAsb()
    pool = make_pool(tmp_path, backend, transport)
    hook = Mock(return_value={"state": "done"})
    monkeypatch.setattr(cloud, "post_provision", hook)
    try:
        session = acquire(pool)
        session.environment = MANAGED
        session.environment_config = {"name": cloud.CONFIG_NAME, "source": "default:named"}
        transport.meta[session.thread_id]["environments"] = {"values": [{"environmentId": i} for i in ids]}

        def upload():
            return session.upload_files([InputFile("sub/test", b"x")], timeout_s=1)

        if "ctr" in ids:
            assert upload()["delivery"] == "managed_upload"
            assert pool.post_provision("k")["state"] == "done"
            hook.assert_called_once_with(transport, "ctr")
            assert list(transport.files) == ["ctr"]
            assert transport.files["ctr"]["/workspace/sub/test"] == b"x"
        else:
            with pytest.raises(BridgeError):
                upload()
            with pytest.raises(BridgeError):
                pool.post_provision("k")
            assert not transport.files and not transport.execs
            hook.assert_not_called()
    finally:
        pool.close()


@pytest.mark.parametrize("tools", ["full", "legacy"])
@pytest.mark.parametrize("action", ["dot_project_run", "dot_project_fanout"])
def test_http_projects_read_inside_allowed_root(tmp_path, monkeypatch, tools, action):
    profile = resolve_profile(codex_home=tmp_path)
    bundle = codex_bundle()
    d = mcp_stdio.McpDispatcher(
        profile,
        tool_set=tools,
        client_factory=lambda _: bundle,
        allow_codex_credits=True,
        enable_destructive_tools=False,
    )
    monkeypatch.setenv("DOT_BRIDGE_WORKSPACE_ROOT", str(tmp_path))
    for name in ("inside", "outside"):
        (tmp_path / name).mkdir()
    method = bundle.sessions.run if action.endswith("run") else bundle.sessions.fanout
    method.return_value = {"ok": True}

    def invoke(mode, pid):
        job = {"project_id": pid, "prompt": "read", "ephemeral": True}
        args = job if action.endswith("run") else {"tasks": [{**job, "project_id": "inside"}, job]}
        return rpc(d, profile, "peer", action, workspace=mode, plane="subagent", **args)

    try:
        for root, modes in [(None, ["off"]), (tmp_path / "inside", ["off", "read"])]:
            d.allowed_file_root = root
            spec = next(t for t in d._handle_tools_list(profile)["tools"] if t["name"] == action)
            assert spec["inputSchema"]["properties"]["workspace"]["enum"] == modes
            assert invoke("write", "inside")["code"] == "validation_error"
            assert invoke("read", "outside")["code"] == "validation_error"
        method.assert_not_called()
        assert invoke("read", "inside")["ok"]
        method.assert_called_once()
    finally:
        d.close()


@pytest.mark.parametrize("fresh", [False, True])
def test_only_one_pool_can_create_or_replace(tmp_path, monkeypatch, fresh):
    transport = FakeAsb()
    first = make_pool(tmp_path, FakeBackend(), transport)
    second = make_pool(tmp_path, FakeBackend(), transport)
    if fresh:
        original = acquire(first)
        first.release("k", archive=False)
    entered, proceed = threading.Event(), threading.Event()
    target, method = (transport, "archive_thread") if fresh else (first, "_create")
    real = getattr(target, method)

    def pause(*args, **kwargs):
        entered.set()
        assert proceed.wait(5)
        return real(*args, **kwargs)

    try:
        with monkeypatch.context() as patch, ThreadPoolExecutor(1) as executor:
            patch.setattr(target, method, pause)
            result = executor.submit(acquire, first, fresh=fresh)
            try:
                assert entered.wait(4)
                if fresh:
                    assert first._row(original.key_hash)["status"] == "archiving"
                with pytest.raises(BridgeError) as exc:
                    acquire(second)
                assert exc.value.code == "busy"
            finally:
                proceed.set()
            winner = result.result()
            assert first._row(winner.key_hash)["thread_id"] == winner.thread_id
            assert len(transport.forks) == 1 + int(fresh)
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("spare", [True, False])
def test_backup_fault_keeps_committed_session(tmp_path, monkeypatch, caplog, spare):
    transport = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), transport, spares=int(spare))
    if spare:
        pool._refill(None, "m")
        pool.spares_target = 0
    real = worker_plane._atomic_write_json

    def fail_backup(path, payload):
        if path == pool.registry.backup:
            raise OSError()
        real(path, payload)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(worker_plane, "_atomic_write_json", fail_backup)
            session = acquire(pool)
        assert not transport.archived and "backup refresh failed" in caplog.text
        assert pool._row(session.key_hash)["thread_id"] == session.thread_id
        assert len(pool.list_registry()) == 1
        pool.reconcile()
        assert pool.registry.backup.read_bytes() == pool.registry.path.read_bytes()
    finally:
        pool.close()


def test_snake_case_admission_excludes_late_replay():
    transport = FakeAsb()

    def add(*args, **kwargs):
        for tid in ("old", "new"):
            transport.feed("t").put(notif("itemAgentMessageDelta", thread_id="t", turn_id=tid, delta=tid))
            transport.feed("t").put(done("t", tid))
        return {"turn_id": "new"}

    transport.add_user_message = add
    driver = asb.AsbTurnDriver(transport, "t")
    driver.start("read", model="m", effort=None)
    list(driver.events(timeout=3))
    assert driver.turn_id == "new" and driver.text == "new"
    with pytest.raises(BridgeError):
        asb._extract_event_scope({"turn_id": "old"}, {"turnId": "new"})
    with pytest.raises(BridgeError):
        asb._scope_id("turn", {"turn": {"id": "new"}, "turn_id": "old"})


def test_untrusted_drift_never_reaches_diagnostics(tmp_path, caplog):
    transport = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), transport)
    marker = "synthetic" + "Marker"
    value = "Bearer " + marker
    transport.add_user_message = Mock(return_value={"admissionOutcome": value})
    driver = asb.AsbTurnDriver(transport, "t", drift_home=tmp_path)
    try:
        with pytest.raises(BridgeError) as exc:
            driver.start("test", model="m", effort=None)
        asb.note_drift("turnStatus", [value], home=tmp_path)
        asb.note_drift("notification", [value], home=tmp_path)
        pool.flush_drift()
        saved = (pool.root / "drift.json").read_text()
        assert json.loads(saved)["counts"]["notification:unknown"] == 1
        assert marker not in str(
            (driver.signals, exc.value, exc.value.details, saved, asb.drift_counters(), caplog.text)
        )
    finally:
        pool.close()


@pytest.mark.parametrize("before", [False, True])
def test_codex_cancel_before_submit_is_local(before):
    transport = FakeAsb()
    cancel = threading.Event()
    normal = transport.attach

    def attach(*args, **kwargs):
        cancel.set()
        yield from normal(*args, **kwargs)

    transport.attach = attach
    transport.resume = Mock()
    transport._safe_interrupt = Mock()
    if before:
        cancel.set()
    result = asb.AsbClient.run_turn(transport, "test", thread_id="existing", ephemeral=False, cancel_event=cancel)
    assert result.status == "cancelled" and not transport.added
    transport._safe_interrupt.assert_not_called()
    assert transport.resume.call_count == int(not before)


def test_preflight_can_retry_and_window_evidence_survives(tmp_path):
    transport = EnvAsb()
    backend = FakeBackend()
    backend.list_computers = Mock(
        side_effect=[{"items": []}, {"items": [{"environment_id": "pc", "kind": "user", "status": "connected"}]}]
    )
    project = tmp_path / "project"
    project.mkdir()
    pool = make_pool(tmp_path, backend, transport)
    try:
        session = pool.acquire(
            "k",
            model="m",
            effort=None,
            context_window=872000,
            tools=[],
            developer_instructions=None,
            environment=worker_plane.EnvironmentSpec("pc_readonly", pc_cwd=str(project)),
        )
        with pytest.raises(BridgeError):
            session.start_turn("test", model="m", effort=None)
        assert not session.busy and not transport.added
        for window in (258400, None, 828400):
            transport.script = lambda thread, turn, text, window=window: (
                (
                    [
                        notif(
                            "threadTokenUsageUpdated",
                            threadId=thread,
                            turnId=turn,
                            tokenUsage={"last": {}, "modelContextWindow": str(window)},
                        )
                    ]
                    if window
                    else []
                )
                + [done(thread, turn)]
            )
            run_turn(session)
            assert bool(session.confirmed.get("context_window_mismatch")) == (window != 828400)
            assert session.confirmed["context_window_evidence"] == ("turn" if window else "previous_turn")
        assert session.confirmed["effective_window_percent"] == 95
    finally:
        pool.close()
    assert not transport.interrupts


@pytest.mark.parametrize(
    "change",
    [
        {"install_script": "different"},
        {"share_settings": "public"},
        {"provider": "other"},
        {"secrets": {"values": [{}]}},
        {"runtime_requirements": {"values": [{}]}},
    ],
)
def test_empty_marker_requires_full_snapshot(tmp_path, monkeypatch, change):
    cfg = ready_config(**change)
    service = ConfigAsb([cfg])
    pending = cloud._snapshot_pending(tmp_path)
    pending.parent.mkdir()
    pending.touch()
    build = Mock()
    monkeypatch.setattr(cloud, "build_snapshot", build)
    with pytest.raises(cloud.CloudEnvConfigError):
        cloud.ensure_config(service, tmp_path)
    assert pending.exists() and "ReadConfig" in service.names()
    build.assert_not_called()
    with pytest.raises(cloud.CloudEnvConfigError):
        cloud.resolve(service, tmp_path)


@pytest.mark.parametrize("allocated", [False, True])
def test_interrupted_create_binds_intent(tmp_path, monkeypatch, allocated):
    service = ConfigAsb()
    pending = cloud._snapshot_pending(tmp_path)
    fingerprint = cloud.build_spec().fingerprint

    def create(self, spec):
        assert json.loads(pending.read_text()) == {"fingerprint": fingerprint}
        cfg = ready_config(status="building")
        service.configs.append(cfg)
        if not allocated:
            raise OSError()
        return cfg

    monkeypatch.setattr(cloud.ConfigService, "create", create)
    monkeypatch.setattr(cloud.ConfigService, "wait_ready", Mock(side_effect=OSError()))
    with pytest.raises(cloud.CloudEnvConfigError):
        cloud.ensure_config(service, tmp_path)
    record = json.loads(pending.read_text())
    assert record.get("config") == ("asenvcfg_mine" if allocated else None)
    build = Mock(return_value={"published": True})
    monkeypatch.setattr(cloud, "build_snapshot", build)
    if allocated:
        service.configs[:] = [ready_config(id="asenvcfg_replacement")]
        with pytest.raises(cloud.CloudEnvConfigError):
            cloud.ensure_config(service, tmp_path)
        build.assert_not_called()
    service.configs[:] = [ready_config()]
    cloud.ensure_config(service, tmp_path)
    assert not pending.exists()
    build.assert_called_once()


def test_manual_build_repairs_pending_update(tmp_path, monkeypatch):
    cfg = ready_config(install_script="old")
    service = ConfigAsb([cfg])

    def update(self, config_id, spec, *, expected_upgrade, before_write):
        assert expected_upgrade is None
        before_write()
        cfg.update(ready_config())
        return cfg

    monkeypatch.setattr(cloud.ConfigService, "update", update)
    build = Mock(side_effect=[cloud.CloudEnvConfigError("failed"), {"published": True}])
    monkeypatch.setattr(cloud, "build_snapshot", build)
    with pytest.raises(cloud.CloudEnvConfigError):
        cloud.cloudenv_command(service, tmp_path, "update")
    report, code = cloud.cloudenv_command(service, tmp_path, "verify")
    assert report["publication_pending"] and code == 1
    assert cloud.cloudenv_command(service, tmp_path, "build")[1] == 0
    assert cloud.cloudenv_command(service, tmp_path, "verify")[1] == 0
    assert not cloud.ensure_config(service, tmp_path)[1]["changed"]
    assert build.call_count == 2


@pytest.mark.parametrize("failure", [False, True])
def test_snapshot_waits_for_requested_environment(failure):
    transport = FakeBuildAsb()
    normal = transport.unary
    polls = []

    def unary(method, *args, **kwargs):
        if method.endswith("ReadEnvironmentStatuses"):
            polls.append(1)
            row = {
                "environmentId": "env1",
                "status": "ENVIRONMENT_REGISTRY_STATUS_CONNECTED",
                "observations": {"phase": "running"},
            }
            other = {**row, "environmentId": "other"}
            if len(polls) == 1:
                if failure:
                    row["observations"] = {"phase": "running", "failure": {"code": "startup"}}
                else:
                    row["status"] = "ENVIRONMENT_REGISTRY_STATUS_DISCONNECTED"
            return {"data": {"values": [other, row]}}
        if method.endswith("WriteFile"):
            assert len(polls) == 2
        return normal(method, *args, **kwargs)

    transport.unary = unary
    if failure:
        with pytest.raises(cloud.CloudEnvConfigError):
            cloud.build_snapshot(transport, "asenvcfg_mine", sleep=lambda _: None)
        assert "WriteFile" not in transport.names
    else:
        assert cloud.build_snapshot(transport, "asenvcfg_mine", sleep=lambda _: None)["published"]


@pytest.mark.parametrize(
    "phase,expected",
    [("queued", "queued"), ("preparing cloud environment", "preparing"), ("acquiring Dot workers", "connecting")],
)
def test_managed_status_before_registry_exists(tmp_path, phase, expected):
    d = server(tmp_path, codex_bundle())
    ctx = SimpleNamespace(profile_ctx=d.profile_ctx, http_client=None)
    transport, principal = d.team._custody()
    handlers = {s.name: s.handler for s in mcp_stdio._env_tool_specs(d, {}, {})}
    try:
        d.team._save(
            {
                "name": "test",
                "v": 1,
                "id": "test",
                "owner": d.team.session,
                "owner_transport": transport,
                "owner_principal": principal,
                "helpers": ["test"],
                "created_at": "now",
                "turn": 1,
                "turns": [],
                "environment": {"mode": "managed"},
                "status": "queued" if phase == "queued" else "running",
                "phase": phase,
                "retry_after_s": 13,
            }
        )
        state = handlers["env_status"]({"worker": "test"}, ctx)
        assert state["status"] == expected and state["retry_after_s"] == 13
        with pytest.raises(BridgeError) as exc:
            handlers["env_exec"]({"worker": "test", "argv": ["pwd"]}, ctx)
        assert exc.value.code == "environment_not_ready"
        with pytest.raises(BridgeError) as exc:
            handlers["env_status"]({"worker": "typo"}, ctx)
        assert exc.value.code == "unknown_id"
    finally:
        d.team._path("test").unlink(missing_ok=True)
        d.close()


@pytest.mark.parametrize(
    "when,text,partial",
    [
        ("timeout", "part", "part"),
        ("deadline", '{"final":"safe"}', "safe"),
        ("timeout", '{"tool":"workspace_read","args":{"path":"a"}}', ""),
    ],
)
def test_workspace_timeout_receipt(tmp_path, monkeypatch, when, text, partial):
    bundle = codex_bundle()
    d = server(tmp_path, bundle)
    clock = [0]
    monkeypatch.setattr(workspace_turn, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def run(*args, **kwargs):
        if when == "deadline":
            clock[0] = 10000
        return SimpleNamespace(
            thread_id="t", status="timeout" if when == "timeout" else "completed", text=text, usage={}
        )

    bundle.asb.run_turn = run
    try:
        response = tool(
            d, "spawn", name="test", prompt="read", backend="codex", workspace="read", workspace_root=str(tmp_path)
        )
        assert not response["isError"]
        wait_ready(d, ["test"])
        page = tool(d, "result", name="test", verbose=True)["structuredContent"]
        assert page["error_code"] == "turn_timeout" and "workspace_read" not in page["text"]
        if partial:
            assert page["text"] == partial
        assert page["settings"]["confirmed"]["test"]["model_accepted"] is False
    finally:
        d.close()


@pytest.mark.parametrize("bad", ["a", "b"])
def test_each_assignment_has_own_setup(tmp_path, managed, monkeypatch, bad):
    d = server(tmp_path, managed)

    checking, proceed = threading.Event(), threading.Event()

    def setup(bundle, row):
        if row["helpers"] == ["b"]:
            checking.set()
            assert proceed.wait(8)
        return {"state": "failed" if row["helpers"] == [bad] else "done"}

    monkeypatch.setattr(d.team, "_post_provision", setup)
    try:
        tool(d, "spawn", name="pair", environment="managed", assignments=PAIR)
        assert checking.wait(6)
        partial = tool(d, "result", name="a")["structuredContent"]
        assert ("setup_warning" in partial) == (bad == "a")
        proceed.set()
        page = wait_ready(d, ["pair"], all=True)[0]
        assert page["setup_warning"]
        for helper in ("a", "b"):
            own = tool(d, "result", name=helper)["structuredContent"]
            assert own["environment_setup"]["state"] == ("failed" if helper == bad else "done")
            assert ("setup_warning" in own) == (helper == bad)
    finally:
        proceed.set()
        d.close()


def test_repeat_close_verifies_stop(tmp_path, managed, monkeypatch):
    d = server(tmp_path, managed)
    poll = Mock(side_effect=["still_running", "stopped"])
    monkeypatch.setattr(worker_plane, "wait_stopped", poll)
    try:
        tool(d, "spawn", name="test", environment="managed", prompt="run")
        wait_ready(d, ["test"])

        def close():
            return tool(d, "close", name="test")["structuredContent"]

        assert close()["status"] == "cleanup_pending"
        result = close()
        assert result["remote_archive"] == "confirmed" and result["container"] == "stopped"
        assert poll.call_args_list[0].args[1] == poll.call_args_list[1].args[1]
        assert len(managed.asb.archived) == 1
        assert close() == result
        assert poll.call_count == 2
    finally:
        d.close()


@pytest.mark.parametrize("stage", ["before", "after", "resume", "lost"])
def test_dead_owner_managed_history(tmp_path, managed, monkeypatch, stage):
    first, second = server(tmp_path, managed), server(tmp_path, managed)
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    try:
        tool(first, "spawn", name="test", environment="managed", prompt="run")
        wait_ready(first, ["test"])
        team = first.team
        pool = team._pool
        with team.lock:
            row = team._load(team._path("test"))
            row["yielding"] = stage in ("before", "after")
            team._save(row)
        key = agents.worker_key(row, "test")
        if stage == "after":
            pool.release(key, verify_container_s=1)
        else:
            pool.release(key, archive=False)
        team.lease.release()
        pool._lease.release()
        if stage == "lost":
            pool.registry.update(worker_plane.key_hash(key), lambda r: {**r, "generation": 2})
        view = tool(second, "adopt", name="test")["structuredContent"]
        if stage in ("before", "after"):
            assert view.get("status") == ("cleanup_pending" if stage == "before" else "completed"), view
            assert tool(second, "close", name="test")["structuredContent"]["status"] == "closed"
            assert len(managed.asb.archived) == 1
        else:
            wait_ready(second, ["test"])
            next_pool = second.team._worker_pool(managed)
            monkeypatch.setattr(next_pool, "managed_slot_busy", REAL_SLOT_CHECK.__get__(next_pool))
            tool(second, "send", name="test", message="follow")
            answer = tool(second, "wait", names=["test"], timeout=2)["structuredContent"]["ready"][0]
            assert answer["turn"] == 2 and answer["error_code"] == ("worker_lost" if stage == "lost" else None)
            assert len(managed.asb.forks) == 1
    finally:
        second.close()
        first.close()


@pytest.mark.parametrize("action", ["adopt", "close"])
@pytest.mark.parametrize("met", [1, 2], ids=["first look", "second look"])
def test_another_look_at_the_lock_of_a_dead_owner_is_no_owner(tmp_path, monkeypatch, action, met):
    """A background check looks at the same lock at the moment of the takeover. Only a living owner keeps it."""
    first, second = server(tmp_path, codex_bundle()), server(tmp_path, codex_bundle())
    try:
        tool(first, "spawn", name="test", backend="codex", prompt="run")
        wait_ready(first, ["test"])
        assert tool(second, action, name="test")["structuredContent"]["code"] == "not_owner"
        owner, look, looks = first.team.session, second.team._absent, []
        first.team.lease.release()

        def meets_another(row, *wait):
            if row["owner"] == owner:
                looks.append(row)
                if len(looks) == met:
                    other = FileLock(str(second.team.root / (owner + ".owner")), thread_local=False)
                    other.acquire(timeout=5)
                    threading.Timer(0.2, other.release).start()
            return look(row, *wait)

        monkeypatch.setattr(second.team, "_absent", meets_another)
        view = tool(second, action, name="test")["structuredContent"]
        assert looks and view.get("status") == dict(adopt="completed", close="closed")[action], view
    finally:
        second.close()
        first.close()


REAL_SLOT_CHECK = worker_plane.WorkerPool.managed_slot_busy


def test_client_stamp_and_roster(tmp_path, monkeypatch):
    d = server(tmp_path, codex_bundle())
    try:
        tool(d, "spawn", name="test", backend="codex", prompt="run")
        wait_ready(d, ["test"])
        compact = tool(d, "list", compact=True)["structuredContent"]
        assert "preview" not in compact["agents"][0] and compact["agents"][0]["unread"] is False
        installed = tmp_path / "SKILL.md"
        installed.write_text(
            agent_spec.SKILL_PATH.read_text(encoding="utf8").replace(agents.spec_hash(), "abcdef012345"),
            encoding="utf8",
        )
        assert agent_spec.skill_stamp([installed]) != agents.spec_hash() and "advisory" not in compact
        monkeypatch.setattr(agent_spec, "SKILL_PATH", installed)
        message = d.team.version_info()["advisory"]
        assert "checkout" in message
        parser = _build_parser()
        for cmd in re.findall(r"dot_bridge (install-skill [a-z -]+)", message):
            assert parser.parse_args(cmd.split()).force
        assert parser.parse_args(["remote-mcp", "HOST", "--prepare"]).prepare
    finally:
        d.close()
