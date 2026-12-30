# SPDX-License-Identifier: 0BSD
"""Worker environment modes (managed, pc_readonly, dot_workspace), cloud env typed errors, the
`@cloud` catalog alias, container lifecycle, and the direct agent-free environment interface."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from env_access_fake import env_access_exec
from provider_harness import CATALOG, Harness, sse_events
from test_agent_tools import call, client, long_waits
from test_worker_plane import FakeAsb, FakeBackend, done, make_pool, notif

from dot_bridge import asb as asb_mod
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.asb import _unwrap_asb_error
from dot_bridge.catalog import ModelCatalog
from dot_bridge.cli import _build_parser
from dot_bridge.cloud_env import (
    MANAGED_PREAMBLE,
    EnvironmentSpec,
    EnvironmentUnsupported,
    EnvService,
    parse_environment,
    validate_pc_root,
    wait_stopped,
)
from dot_bridge.dots_workers import validate_environment
from dot_bridge.env_access import AuditLog, EnvAccess, Target, history, resolve_target
from dot_bridge.errors import (
    BridgeError,
    CloudEnvBusyError,
    CloudEnvExpiredError,
    CloudEnvOfflineError,
    UsageLimitExceededError,
    ValidationError,
)
from dot_bridge.http_server import HttpGatewayConfig, create_http_server
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import resolve_profile
from dot_bridge.provider_bridge import WorkerBridge, binding_ttl
from dot_bridge.worker_plane import key_hash

MANAGED = EnvironmentSpec("managed", allow_writes=True)


class EnvAsb(FakeAsb):
    """FakeAsb plus managed containers: a container provisions on a managed fork's first turn, stops
    when the fork is archived, and serves EnvironmentService calls from an in-memory filesystem."""

    def __init__(self) -> None:
        super().__init__()
        self.container_of: dict[str, str] = {}
        self.managed: set[str] = set()
        self.stopped: set[str] = set()
        self.files: dict[str, dict[str, bytes]] = {}
        self.execs: list[list[str]] = []
        self.unary_calls: list[tuple[str, dict[str, Any]]] = []
        self.status_polls = 0
        self.tmp_seq = 0
        self.max_write = 1 << 30
        self.corrupt_cat = False
        self.corrupt_read = False

    def fork_thread(self, tid, *, environments=None, **kw):
        res = super().fork_thread(tid, environments=environments, **kw)
        if environments and "managed" in environments[0]:
            self.managed.add(res["thread"]["id"])
        return res

    def add_user_message(self, tid, text, **kw):
        if tid in self.managed and tid not in self.container_of:
            env = f"ccarenv_fake{len(self.container_of) + 1:08d}"
            self.container_of[tid] = env
            self.files[env] = {}
        return super().add_user_message(tid, text, **kw)

    def read_thread(self, tid):
        res = super().read_thread(tid)
        if tid in self.container_of:
            res["thread"]["environments"] = {"values": [{"environmentId": self.container_of[tid], "cwd": "/workspace"}]}
        return res

    def archive_thread(self, tid):
        if tid in self.container_of:
            self.stopped.add(self.container_of[tid])
        return super().archive_thread(tid)

    # EnvironmentService
    def unary(self, method, request=None, *, timeout=None):
        name = method.rsplit("/", 1)[-1]
        req = request or {}
        self.unary_calls.append((name, req))
        env = req.get("environment_id")
        if name == "ListConfigs":
            from test_cloud_worker_env import ready_config

            return {"data": {"values": [ready_config()]}}
        if name == "ReadEnvironmentStatuses":
            self.status_polls += 1
            env = req["environment_ids"]["values"][0]
            phase = "deleted" if env in self.stopped else "running"
            status = "ENVIRONMENT_REGISTRY_STATUS_" + ("OFFLINE" if env in self.stopped else "CONNECTED")
            return {"data": {"values": [{"environmentId": env, "status": status, "observations": {"phase": phase}}]}}
        if env in self.stopped:
            raise _unwrap_asb_error(method, 400, {"message": "environment registry connect: lease has expired"})
        fs = self.files.setdefault(env, {})
        if name == "ReadEnvironmentInfo":
            return {"shell": {"name": "bash", "path": "/bin/bash"}, "cwd": "file:///workspace"}
        if name == "WriteFile":
            data = base64.b64decode(req["data_base64"])
            if len(data) > self.max_write:
                raise _unwrap_asb_error(method, 400, {"message": "request too large"})
            fs[req["path"]] = data
            return {}
        if name == "ReadFile":
            if req["path"] not in fs:
                raise _unwrap_asb_error(method, 400, {"message": "no such file"})
            data = fs[req["path"]] + (b"?" if self.corrupt_read else b"")
            return {"dataBase64": base64.b64encode(data).decode()}
        if name == "ReadDirectory":
            prefix = req["path"].rstrip("/") + "/"
            names = {p[len(prefix) :].split("/")[0] for p in fs if p.startswith(prefix)}
            return {"entries": {"values": [{"fileName": n, "isFile": True} for n in sorted(names)]}}
        if name == "ExecuteCommand":
            assert "sandbox_policy" not in req and "permission_profile" not in req
            return self._exec(fs, list(req["command"]["values"]), req)
        raise AssertionError(name)

    def _exec(self, fs: dict[str, bytes], argv: list[str], req: dict[str, Any]) -> dict[str, Any]:
        self.execs.append(argv)
        handled = env_access_exec(self, fs, argv)
        if handled is not None:
            return handled
        ok = {"exit_code": 0, "stdout": "", "stderr": ""}
        sha = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731
        if argv[:2] == ["mkdir", "-p"]:
            return ok
        if argv == ["mktemp", "-d"]:
            self.tmp_seq += 1
            return {**ok, "stdout": f"/tmp/tmp.{self.tmp_seq}\n"}
        if argv[0] == "sha256sum":
            return {**ok, "stdout": f"{sha(fs[argv[-1]])}  {argv[-1]}\n"}
        if argv[:2] == ["mv", "-f"]:
            fs[argv[-1]] = fs.pop(argv[-2])
            return ok
        if argv[0] == "rm":
            for p in [p for p in fs if p == argv[-1] or p.startswith(argv[-1] + "/")]:
                del fs[p]
            return ok
        if argv[:2] == ["bash", "-c"]:
            script, a, b = argv[2], argv[4], argv[5] if len(argv) > 5 else None
            if "cat " in script:
                parts = sorted(p for p in fs if p.startswith(a + "/p."))
                fs[b] = b"".join(fs[p] for p in parts) + (b"!" if self.corrupt_cat else b"")
                for p in parts:
                    del fs[p]
                return ok
            if "stat -c" in script:
                if a not in fs:
                    return {"exit_code": 1, "stdout": "", "stderr": "stat: cannot stat"}
                return {**ok, "stdout": f"{len(fs[a])}\n{sha(fs[a])}  {a}\n"}
            if "split" in script:
                self.tmp_seq += 1
                d, size, data = f"/tmp/tmp.{self.tmp_seq}", int(a), fs[b]
                for n in range(0, max(1, (len(data) + size - 1) // size)):
                    fs[f"{d}/p.{n:06d}"] = data[n * size : (n + 1) * size]
                return {**ok, "stdout": d + "\n"}
        if argv[0] == "yes":
            return {**ok, "stdout": "y\n" * int(argv[1])}
        return {**ok, "stdout": "ran " + " ".join(argv) + "\n", "stderr": ""}


def computers_backend(*rows: dict[str, Any]) -> FakeBackend:
    backend = FakeBackend()
    backend.list_computers = lambda **kw: {"items": list(rows)}
    return backend


@pytest.fixture
def env_pool(tmp_path: Path):
    asb, backend = EnvAsb(), FakeBackend()
    pool = make_pool(tmp_path, backend, asb, source_originators=("orbit_cca", "orbit_cca_web"))
    yield pool, asb
    pool.close()


def run_turn(session, text="go", **kw):
    handle = session.start_turn(text, model="gpt-6.2-sol", effort="low", **kw)
    events = list(handle.events(timeout=5))
    return handle, events


# --- modes ---


def test_environment_spec_modes_policies_and_refusals():
    assert EnvironmentSpec().sandbox_policy() is None and EnvironmentSpec().fork_environments() == []
    ro = EnvironmentSpec("managed")
    assert ro.sandbox_policy() == {"read_only": {"network_access": False}}
    assert MANAGED.sandbox_policy() == {"workspace_write": {"network_access": False}}
    assert EnvironmentSpec("managed", allow_writes=True, network=True).sandbox_policy() == {
        "workspace_write": {"network_access": True}
    }
    assert ro.fork_environments() == [{"managed": {"environment_config_id": "asenvcfg_base", "cwd": "/workspace"}}]
    assert EnvironmentSpec("pc_readonly").sandbox_policy() == {"read_only": {"network_access": False}}
    assert EnvironmentSpec("pc_readonly").fork_environments() == []
    with pytest.raises(EnvironmentUnsupported, match="cannot attach") as exc:
        EnvironmentSpec("dot_workspace")
    assert exc.value.code == "environment_unsupported" and "--target dot-workspace" in str(exc.value)
    with pytest.raises(ValidationError):
        EnvironmentSpec("none", allow_writes=True)
    with pytest.raises(ValidationError):
        parse_environment("pc")
    assert parse_environment("none", allow_writes=True).allow_writes is False
    assert EnvironmentSpec.from_dict({"mode": "managed", "allow_writes": True}).allow_writes is True
    assert EnvironmentSpec.from_dict({"mode": "dot_workspace"}).mode == "none"


def test_cloud_env_errors_are_typed_before_the_quota_check():
    busy = _unwrap_asb_error("m", 429, {"message": "caas_session_limit_reached: one session"})
    assert isinstance(busy, CloudEnvBusyError) and not isinstance(busy, UsageLimitExceededError)
    assert busy.code == "cloud_env_busy" and busy.retry_after == 120.0
    assert _unwrap_asb_error("m", 429, {"message": "caas_session_limit_reached"}, retry_after=30).retry_after == 30
    assert isinstance(_unwrap_asb_error("m", 400, {"message": "the lease has expired"}), CloudEnvExpiredError)
    off = _unwrap_asb_error("m", 409, {"message": "Environment `ccarenv_b64_abcdefgh123` failed: environment_offline"})
    assert isinstance(off, CloudEnvOfflineError) and "ccarenv_b64" not in str(off)
    assert isinstance(_unwrap_asb_error("m", 429, {"message": "slow down"}), UsageLimitExceededError)


# --- managed workers on the pool ---


def test_managed_worker_forks_with_container_and_runs_its_own_tools(env_pool, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    pool, asb = env_pool
    tools = [{"type": "function", "name": "exec_command", "parameters": {"type": "object"}}]
    s = pool.acquire(
        "k1",
        model="gpt-6.2-sol",
        effort="low",
        context_window=872000,
        tools=tools,
        developer_instructions="client rules",
        environment=MANAGED,
    )
    fork = asb.forks[0]
    assert fork["environments"] == [{"managed": {"environment_config_id": "asenvcfg_base", "cwd": "/workspace"}}]
    update = asb.updates[0]
    # Client tools are not registered, and environments is never sent (it would detach the container).
    assert update["dynamic_tools"] == [] and update.get("environments") is None
    assert update["developer_instructions"].startswith(MANAGED_PREAMBLE)
    assert s.requested["client_tools"] == "not_registered" and s.requested["client_tools_offered"] == 1
    handle, _ = run_turn(s)
    added = asb.added[-1]
    assert added["sandbox_policy"] == {"workspace_write": {"network_access": False}}
    assert added["config"]["model_context_window"] == 872000
    assert (
        "/workspace is writable" in added["developer_instructions"]
        and "client rules" in added["developer_instructions"]
    )
    assert handle.status == "completed" and s.confirmed["environment"]["mode"] == "managed"
    row = pool.list_registry()[0]
    assert row["environment"] == "managed"
    raw = json.loads((pool.root / "registry.json").read_text(encoding="utf-8"))
    assert "ccarenv" not in json.dumps(raw)
    # Writes are per turn: the same container, now read-only.
    pool.acquire(
        "k1",
        model="gpt-6.2-sol",
        effort="low",
        context_window=872000,
        tools=[],
        developer_instructions=None,
        environment=EnvironmentSpec("managed"),
    )
    run_turn(s)
    assert asb.added[-1]["sandbox_policy"] == {"read_only": {"network_access": False}} and len(asb.forks) == 1
    assert pool.spare_status()["ready"] == {}


def test_environment_mode_change_reforks_and_none_turns_reassert_the_window(env_pool):
    pool, asb = env_pool
    s = pool.acquire("k", model="m", effort=None, context_window=872000, tools=[], developer_instructions=None)
    run_turn(s)
    assert asb.added[-1]["config"]["model_context_window"] == 872000 and "sandbox_policy" not in asb.added[-1]
    s2 = pool.acquire(
        "k", model="m", effort=None, context_window=872000, tools=[], developer_instructions=None, environment=MANAGED
    )
    assert s2.thread_id != s.thread_id and s2.generation == s.generation + 1 and s.thread_id in asb.archived


def test_context_window_mismatch_is_reported(env_pool):
    pool, asb = env_pool
    asb.script = lambda thread, turn, text: [
        notif(
            "threadTokenUsageUpdated",
            threadId=thread,
            turnId=turn,
            tokenUsage={"last": {}, "modelContextWindow": "475000"},
        ),
        done(thread, turn),
    ]
    s = pool.acquire("k", model="m", effort=None, context_window=872000, tools=[], developer_instructions=None)
    run_turn(s)
    assert s.confirmed["context_window"] == 475000 and s.confirmed["context_window_mismatch"] is True


def test_second_managed_worker_is_refused_busy_until_the_first_closes(env_pool):
    pool, asb = env_pool
    args = dict(model="m", effort=None, context_window=None, tools=[], developer_instructions=None, environment=MANAGED)
    pool.acquire("one", **args)
    with pytest.raises(CloudEnvBusyError) as exc:
        pool.acquire("two", **args)
    assert exc.value.retry_after == 120.0 and key_hash("one")[:12] in str(exc.value)
    assert len(asb.forks) == 1
    pool.acquire("one", **args)  # the holder itself is reused
    assert pool.release("one")["remote_archive"] == "confirmed"
    pool.acquire("two", **args)
    assert len(asb.forks) == 2


def test_release_verifies_the_container_stopped(env_pool, monkeypatch):
    pool, asb = env_pool
    s = pool.acquire(
        "k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None, environment=MANAGED
    )
    assert pool.release("k") == {"remote_archive": "confirmed", "container": "not_provisioned"}
    s = pool.acquire(
        "k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None, environment=MANAGED
    )
    run_turn(s)
    out = pool.release("k", verify_container_s=5)
    assert out == {"remote_archive": "confirmed", "container": "stopped"} and asb.status_polls >= 1
    assert pool.list_registry()[-1]["container"] == "stopped"
    s = pool.acquire(
        "k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None, environment=MANAGED
    )
    run_turn(s)
    assert pool.release("k")["container"] == "stopping"


def test_wait_stopped_reports_still_running_and_unverified():
    svc = Mock(spec=EnvService)
    svc.status.return_value = {"status": "connected", "phase": "running"}
    ticks = iter(range(100))
    assert wait_stopped(svc, "e", timeout_s=3, sleep=lambda s: None, clock=lambda: next(ticks)) == "still_running"
    svc.status.side_effect = CloudEnvExpiredError("lease has expired")
    assert wait_stopped(svc, "e", timeout_s=0) == "unverified"


def test_gc_archives_idle_managed_workers(env_pool):
    pool, asb = env_pool
    s = pool.acquire(
        "k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None, environment=MANAGED
    )
    run_turn(s)
    # A managed worker is archived even when the pool keeps others adoptable (it holds the container slot).
    assert pool.close(keep_adoptable=True) == {"archived": 1, "failed": 0, "detached": 0}
    assert asb.container_of[s.thread_id] in asb.stopped or s.thread_id in asb.archived
    assert pool.gc(older_than_s=0)["archived"] == 0
    assert asb.container_of[s.thread_id] in asb.stopped


def test_dot_workspace_and_prewarm_are_refused_for_environment_workers(env_pool):
    pool, _ = env_pool
    with pytest.raises(ValidationError):
        pool.acquire(
            "p",
            model="m",
            effort=None,
            context_window=None,
            tools=[],
            developer_instructions=None,
            origin="prewarm",
            environment=MANAGED,
        )


def test_pc_readonly_attaches_the_connected_pc_per_turn_limited_to_its_root(tmp_path):
    asb = EnvAsb()
    backend = computers_backend(
        {"kind": "user", "status": "connected", "environment_id": "pc-env"},
        {"kind": "openai_cloud", "status": "connected", "environment_id": "dot-env"},
    )
    project = tmp_path / "project"
    project.mkdir()
    root = str(project.resolve())
    pool = make_pool(tmp_path, backend, asb, source_originators=("orbit_cca",))
    try:
        s = pool.acquire(
            "k",
            model="m",
            effort=None,
            context_window=None,
            tools=[],
            developer_instructions=None,
            environment=EnvironmentSpec("pc_readonly", pc_cwd=root),
        )
        assert asb.forks[0]["environments"] == []
        run_turn(s)
        added = asb.added[-1]
        assert added["environments"] == [{"existing": {"environment_id": "pc-env", "cwd": root}}]
        # The selected root is the only readable root; never the whole user profile.
        assert added["sandbox_policy"] == {
            "read_only": {
                "network_access": False,
                "access": {"restricted": {"include_platform_defaults": True, "readable_roots": {"values": [root]}}},
            }
        }
        assert "read-only access to the user's PC" in added["developer_instructions"]
    finally:
        pool.close()


def test_pc_readonly_refuses_a_turn_without_a_root(tmp_path):
    asb = EnvAsb()
    backend = computers_backend({"kind": "user", "status": "connected", "environment_id": "pc-env"})
    pool = make_pool(tmp_path, backend, asb, source_originators=("orbit_cca",))
    try:
        s = pool.acquire(
            "k",
            model="m",
            effort=None,
            context_window=None,
            tools=[],
            developer_instructions=None,
            environment=EnvironmentSpec("pc_readonly"),
        )
        with pytest.raises(BridgeError) as err:
            s.start_turn("x", model="m", effort=None)
        assert err.value.code == "pc_root_required" and not asb.added
    finally:
        pool.close()


def test_pc_root_refuses_home_its_ancestors_and_secret_folders(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".ssh").mkdir()
    (home / "proj").mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    for bad in (str(home), str(tmp_path), str(home / ".codex"), str(home / ".ssh"), home.anchor, "relative"):
        with pytest.raises(BridgeError) as err:
            validate_pc_root(bad)
        assert err.value.code == "pc_root_refused", bad
    with pytest.raises(BridgeError):
        validate_pc_root(str(home / "missing"))
    assert validate_pc_root(str(home / "proj")) == str((home / "proj").resolve())
    # A CODEX_HOME inside the chosen folder is refused as well.
    monkeypatch.setenv("CODEX_HOME", str(home / "proj" / "codex"))
    (home / "proj" / "codex").mkdir()
    with pytest.raises(BridgeError):
        validate_pc_root(str(home / "proj"))


def test_gateway_requires_a_valid_pc_root_for_pc_readonly(tmp_path):
    with pytest.raises(BridgeError) as err:
        WorkerBridge(lambda pctx, bundle: None, environment="pc_readonly", janitor=False)
    assert err.value.code == "pc_root_required"
    project = tmp_path / "p"
    project.mkdir()
    bridge = WorkerBridge(lambda pctx, bundle: None, environment="pc_readonly", pc_root=str(project), janitor=False)
    assert bridge.pc_root == str(project.resolve())
    two = computers_backend(
        {"kind": "user", "status": "connected", "environment_id": "a"},
        {"kind": "user", "status": "connected", "environment_id": "b"},
    )
    from dot_bridge.cloud_env import computer_environment

    with pytest.raises(BridgeError) as exc:
        computer_environment(two, "user")
    assert exc.value.code == "pc_ambiguous"


# --- driver: environment activity and typed failures ---


def test_driver_reports_commands_and_file_changes_and_typed_busy_failure(env_pool):
    pool, asb = env_pool
    cmd = {
        "command": "python -m pytest -q",
        "exitCode": "0",
        "durationMs": "1500",
        "status": "COMMAND_EXECUTION_STATUS_COMPLETED",
    }
    asb.script = lambda thread, turn, text: [
        notif(
            "itemStarted", threadId=thread, turnId=turn, item={"commandExecution": {"command": "python -m pytest -q"}}
        ),
        notif("itemCompleted", threadId=thread, turnId=turn, item={"commandExecution": cmd}),
        notif(
            "itemCompleted",
            threadId=thread,
            turnId=turn,
            item={
                "fileChange": {
                    "changes": {"values": [{"path": "/workspace/a.py"}]},
                    "status": "PATCH_APPLY_STATUS_COMPLETED",
                }
            },
        ),
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="done"),
        done(thread, turn),
    ]
    s = pool.acquire(
        "k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None, environment=MANAGED
    )
    handle, events = run_turn(s)
    acts = [e.data for e in events if e.kind == "environmentActivity"]
    assert acts[0] == {"kind": "command", "started": True, "command": "python -m pytest -q"}
    assert acts[1]["exit_code"] == 0 and acts[1]["duration_ms"] == 1500 and acts[1]["status"] == "completed"
    assert acts[2]["paths"] == ["/workspace/a.py"] and handle.text == "done"
    assert s.confirmed["environment_activity"] == 2 and handle.first_output_ms is not None
    asb.script = lambda thread, turn, text: [
        notif(
            "turnCompleted",
            threadId=thread,
            turn={"id": turn, "status": "TURN_STATUS_FAILED", "error": {"message": "caas_session_limit_reached"}},
        )
    ]
    handle, _ = run_turn(s)
    assert handle.status == "failed" and handle.error_code == "cloud_env_busy"


# --- provider: selection paths ---


def harness(tmp_path, **cfg):
    h = Harness(tmp_path, **cfg)
    # The pool is built on the first request, so the scripted ASB can still be swapped.
    h.asb = EnvAsb()
    return h


def test_header_selects_managed_only_when_enabled_and_never_dot_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    h = harness(tmp_path, allow_environment_header=True, environment_allow_writes=True)
    try:
        r = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hi"}, {"x-dot-bridge-environment": "managed"})
        assert r.status_code == 200 and r.headers["x-dot-bridge-environment"] == "managed"
        assert h.asb.forks[-1]["environments"][0]["managed"]["environment_config_id"] == "asenvcfg_base"
        assert h.asb.added[-1]["sandbox_policy"] == {"workspace_write": {"network_access": False}}
        r = h.post(
            "/v1/responses", {"model": "gpt-6.3-astra", "input": "x"}, {"x-dot-bridge-environment": "pc_readonly"}
        )
        assert r.status_code == 400
        r = h.post(
            "/v1/responses", {"model": "gpt-6.3-astra", "input": "x"}, {"x-dot-bridge-environment": "dot_workspace"}
        )
        assert r.status_code == 400 and r.json()["error"]["code"] == "environment_unsupported"
        # Both early refusals may reach the log before the completed worker.
        [row] = [x for x in h.log(3) if x.get("status") == 200]
        assert row["environment"] == "managed" and "ccarenv" not in h.log_path.read_text(encoding="utf-8")
    finally:
        h.stop()


@pytest.mark.parametrize("default", ["none", "managed", "pc_readonly"])
def test_none_needs_no_permission_and_takes_the_default_away(tmp_path, default):
    """Registered machines send it with every request, whatever the gateway gives its workers by default."""
    (project := tmp_path / "project").mkdir()
    cfg = dict(worker_pc_root=str(project)) if default == "pc_readonly" else {}
    h = harness(tmp_path, worker_environment=default, expose_cloud_models=True, **cfg)
    try:
        none = {"x-dot-bridge-environment": "none"}
        r = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hi"}, none)
        assert r.status_code == 200 and r.headers["x-dot-bridge-environment"] == "none"
        assert not h.asb.forks[-1].get("environments")
        r = h.post("/v1/responses", {"model": "gpt-6.3-astra@cloud", "input": "hi"}, none)
        assert r.status_code == 400 and len(h.asb.forks) == 1
        if default != "managed":
            r = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hi"}, {next(iter(none)): "managed"})
            assert r.status_code == 400 and "--allow-environment-header" in r.text
    finally:
        h.stop()


def test_cloud_alias_is_advertised_and_runs_managed(tmp_path):
    h = harness(tmp_path, expose_cloud_models=True)
    try:
        models = h.get("/v1/codex/models").json()["models"]
        slugs = [m["slug"] for m in models]
        assert "gpt-6.3-astra-cloud" in slugs and "gpt-6.3-astra" in slugs
        cloud = next(m for m in models if m["slug"] == "gpt-6.2-sol-cloud")
        assert cloud["context_window"] == 872000 and "(cloud)" in cloud["display_name"]
        r = h.post("/v1/responses", {"model": "gpt-6.3-astra@cloud", "input": "hi", "stream": True})
        assert r.status_code == 200 and r.headers["x-dot-bridge-environment"] == "managed"
        assert h.asb.added[-1]["model"] == "gpt-6.3-astra"
        events = sse_events(r.text)
        summaries = "".join(e.get("delta", "") for e in events if e["type"] == "response.reasoning_summary_text.delta")
        assert "Starting the managed cloud container" in summaries
        done_text = [e for e in events if e["type"] == "response.completed"][0]["response"]["output_text"]
        assert "Starting" not in done_text
    finally:
        h.stop()
    h2 = harness(tmp_path / "off")
    try:
        assert all("-cloud" not in m["slug"] for m in h2.get("/v1/codex/models").json()["models"])
        r = h2.post("/v1/responses", {"model": "gpt-6.3-astra@cloud", "input": "hi"})
        assert r.status_code == 400 and r.json()["error"]["code"] == "model_not_found"
    finally:
        h2.stop()


def test_progress_streams_as_reasoning_or_chat_commentary_and_echo_is_recognised(tmp_path):
    h = harness(tmp_path, worker_environment="managed")
    h.asb.script = lambda thread, turn, text: [
        notif("itemStarted", threadId=thread, turnId=turn, item={"commandExecution": {"command": "ls"}}),
        notif(
            "itemCompleted", threadId=thread, turnId=turn, item={"commandExecution": {"command": "ls", "exitCode": "0"}}
        ),
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="listed"),
        done(thread, turn),
    ]
    try:
        messages = [{"role": "user", "content": "list"}]
        r = h.post("/v1/chat/completions", {"model": "gpt-6.3-astra", "messages": messages}, {"session-id": "c1"})
        text = r.json()["choices"][0]["message"]["content"]
        assert "Running in the container: `ls`" in text and "Ran `ls` (exit 0)" in text and text.endswith("listed")
        messages += [{"role": "assistant", "content": text}, {"role": "user", "content": "again"}]
        h.post("/v1/chat/completions", {"model": "gpt-6.3-astra", "messages": messages}, {"session-id": "c1"})
        # The echoed reply (progress included) is not delivered back to the worker.
        assert h.asb.added[-1]["text"] == "again" and len(h.asb.forks) == 1
    finally:
        h.stop()


def test_busy_container_before_any_output_is_a_429_with_retry_after(tmp_path):
    h = harness(tmp_path, worker_environment="managed")
    h.asb.script = lambda thread, turn, text: [
        notif(
            "turnCompleted",
            threadId=thread,
            turn={"id": turn, "status": "TURN_STATUS_FAILED", "error": {"message": "caas_session_limit_reached"}},
        )
    ]
    try:
        r = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hi", "stream": True})
        assert r.status_code == 429 and r.headers["Retry-After"] == "120"
        assert r.json()["error"]["code"] == "cloud_env_busy"
    finally:
        h.stop()


def test_gateway_refuses_dot_workspace_default_and_managed_bindings_expire_sooner(tmp_path):
    with pytest.raises(ValidationError):
        create_http_server(
            Mock(), HttpGatewayConfig(port=0, worker_environment="dot_workspace", allow_unauthenticated_loopback=True)
        )
    with pytest.raises(EnvironmentUnsupported):
        WorkerBridge(lambda *a: None, environment="dot_workspace")
    managed = SimpleNamespace(kind="header", environment="managed")
    plain = SimpleNamespace(kind="header", environment="none")
    assert binding_ttl(managed) == 1800.0 and binding_ttl(plain) == 86400.0


def test_catalog_cloud_aliases_keep_model_efforts():
    rows = ModelCatalog.advertise(CATALOG, plane="room", cloud_aliases=True)
    alias = next(r for r in rows if r["slug"] == "gpt-6.2-sol-cloud")
    assert alias["supported_reasoning_levels"] == CATALOG[1]["supported_reasoning_levels"]
    assert next(r for r in rows if r["slug"] == "gpt-6.2-sol")["context_window"] == 872000


# --- worker_spawn backend=dots environment=managed ---


def test_agent_spawn_validates_environment_fields():
    # Managed containers always have the platform's proxied egress: reported as on, never as off.
    assert validate_environment({"backend": "dots", "environment": "managed", "allow_writes": True}) == {
        "mode": "managed",
        "allow_writes": True,
        "network": True,
    }
    # network=false now means an offline container (the network-disabled config), never proxied egress.
    offline = validate_environment({"backend": "dots", "environment": "managed", "network": False})
    assert offline == {"mode": "managed", "allow_writes": False, "network": False, "offline": True}
    for bad in (
        {"backend": "codex", "environment": "managed"},
        {"backend": "dots", "allow_writes": True},
        {"backend": "dots", "environment": "managed", "assignments": [{}, {}]},
        {"backend": "dots", "environment": "pc_readonly"},
        {"backend": "dots", "environment": "dot_workspace"},
    ):
        with pytest.raises(ValidationError):
            validate_environment(bad)


def test_agent_spawn_managed_runs_in_container_and_close_reports_container(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setattr("dot_bridge.agents.CONTAINER_STOP_WAIT_S", 5.0)
    asb = EnvAsb()
    bundle = SimpleNamespace(
        asb=asb,
        backend=FakeBackend(),
        ledger=Mock(),
        quota=Mock(),
        sessions=Mock(),
        profile_name="default",
        ws=None,
        delegates=Mock(),
    )
    a = client(tmp_path, "host", bundle)
    spawn = call(a, "spawn", name="cloudy", prompt="build it", backend="dots", environment="managed", allow_writes=True)
    assert not spawn["isError"], spawn
    with long_waits(a):
        ready = call(a, "wait", timeout=30, verbose=True)["structuredContent"]["ready"][0]
    assert ready["settings"]["environment"] == {"mode": "managed", "allow_writes": True, "network": True}
    assert asb.added[0]["sandbox_policy"] == {"workspace_write": {"network_access": True}}
    assert (
        "proxy" in asb.added[0]["developer_instructions"]
        and "WRITE_ACCESS_LOST" in asb.added[0]["developer_instructions"]
    )
    # Cancel the queued worker before admission. Only the first worker can use this container.
    second = call(a, "spawn", name="other", prompt="x", backend="dots", environment="managed")
    assert not second["isError"] and second["structuredContent"]["queue_position"] == 1
    assert second["structuredContent"]["status"] == "queued"
    call(a, "close", name="other")
    with long_waits(a):
        assert call(a, "wait", names=["other"], timeout=30)["structuredContent"]["ready"][0]["status"] == "cancelled"
    call(a, "close", name="other")
    assert len(asb.added) == 1
    closed = call(a, "close", name="cloudy")["structuredContent"]
    assert closed["remote_archive"] == "confirmed" and closed["container"] == "stopped"
    a.close()


# --- direct environment access ---


def make_access(tmp_path, kind="worker", **kw) -> tuple[EnvAccess, EnvAsb]:
    asb = EnvAsb()
    asb.files["env-1"] = {}
    return EnvAccess(tmp_path, asb, Target(kind, "env-1", worker="abc"), **kw), asb


def test_exec_caps_output_and_records_a_zero_pii_audit_row(tmp_path):
    access, asb = make_access(tmp_path)
    res = access.exec(["yes", "50000"], output_bytes_cap=1024)
    assert res["stdout_truncated"] and len(res["stdout"].encode()) == 1024 and res["exit_code"] == 0
    assert asb.unary_calls[-1][1]["output_bytes_cap"] == 1024 and asb.unary_calls[-1][1]["cwd"] == "/workspace"
    res = access.exec(["echo", "secret-arg"], cwd="/tmp")
    assert not res["stdout_truncated"] and asb.unary_calls[-1][1]["cwd"] == "/tmp"
    text = (tmp_path / ".dot_bridge" / "env" / "audit.jsonl").read_text(encoding="utf-8")
    assert "secret-arg" not in text and "env-1" not in text
    rows = history(tmp_path)["entries"]
    assert [r["verb"] for r in rows] == ["exec", "exec"] and rows[0]["target_kind"] == "worker"
    assert rows[0]["v"] == 1 and rows[0]["exit_code"] == 0 and "argv_sha256" in rows[0]
    for bad in ([], ["ok", 3], None):
        with pytest.raises(ValidationError):
            access.exec(bad)
    with pytest.raises(ValidationError):
        access.exec(["x"], output_bytes_cap=0)
    with pytest.raises(ValidationError):
        access.exec(["x"], timeout_ms=10)


def test_read_write_are_binary_safe_and_verified(tmp_path):
    access, asb = make_access(tmp_path)
    blob = bytes(range(256))
    out = access.write("/workspace/bin.dat", blob)
    assert out["sha256"] == hashlib.sha256(blob).hexdigest() and out["parts"] == 1
    assert asb.files["env-1"]["/workspace/bin.dat"] == blob and not any(
        p.endswith("-partial") for p in asb.files["env-1"]
    )
    got = access.read("/workspace/bin.dat")
    assert got["encoding"] == "base64" and base64.b64decode(got["data_base64"]) == blob
    access.write("/workspace/t.txt", "h\u00e9llo".encode())
    assert access.read("/workspace/t.txt")["text"] == "h\u00e9llo"
    assert access.read("/workspace/t.txt", output_bytes_cap=2)["truncated"] is True
    assert access.ls("/workspace")["count"] == 2
    with pytest.raises(ValidationError):
        access.read("relative.txt")
    asb.corrupt_cat = True
    small, _ = make_access(tmp_path / "c", chunk_bytes=1024)
    small.service.asb.corrupt_cat = True
    with pytest.raises(BridgeError) as exc:
        small.write("/workspace/big", b"x" * 3000)
    assert exc.value.code == "env_integrity" and "/workspace/big" not in small.service.asb.files["env-1"]


def test_push_and_pull_are_chunked_and_integrity_checked(tmp_path):
    access, asb = make_access(tmp_path, chunk_bytes=1024)
    asb.max_write = 1024
    src = tmp_path / "src.bin"
    src.write_bytes(bytes(i % 251 for i in range(5000)))
    out = access.push(src, "/workspace/deep/file.bin")
    assert out["parts"] == 5 and asb.files["env-1"]["/workspace/deep/file.bin"] == src.read_bytes()
    assert not any(p.startswith("/tmp/") for p in asb.files["env-1"])
    dest = tmp_path / "out" / "file.bin"
    got = access.pull("/workspace/deep/file.bin", dest)
    assert got["parts"] == 5 and dest.read_bytes() == src.read_bytes()
    with pytest.raises(ValidationError):
        access.pull("/workspace/deep/file.bin", dest)
    assert access.pull("/workspace/deep/file.bin", dest, force=True)["bytes"] == 5000
    one = tmp_path / "one.txt"
    one.write_bytes(b"tiny")
    assert access.push(one, "/workspace/one.txt")["parts"] == 1
    verbs = [r["verb"] for r in AuditLog(tmp_path).tail()]
    assert verbs.count("push") == 2 and verbs.count("pull") == 2


def test_pull_refuses_corrupted_data_and_writes_nothing(tmp_path):
    for chunk in (1024, 1 << 20):
        access, asb = make_access(tmp_path / str(chunk), chunk_bytes=chunk)
        asb.files["env-1"]["/workspace/f"] = b"z" * 3000
        asb.corrupt_read = True
        dest = tmp_path / f"dest-{chunk}"
        with pytest.raises(BridgeError) as exc:
            access.pull("/workspace/f", dest)
        assert exc.value.code == "env_integrity" and not dest.exists()
        assert AuditLog(tmp_path / str(chunk)).tail()[-1]["ok"] is False


def test_pc_target_is_status_and_info_only(tmp_path):
    access, asb = make_access(tmp_path, kind="pc")
    assert access.status()["status"] == "connected" and access.info()["cwd"] == "/workspace"
    for fn in (lambda: access.exec(["hostname"]), lambda: access.write("/x", b""), lambda: access.read("/x")):
        with pytest.raises(ValidationError) as exc:
            fn()
        assert exc.value.code == "environment_unsupported"
    assert not asb.execs


def test_resolve_target_by_agent_name_prefix_and_refusals(tmp_path, env_pool):
    pool, asb = env_pool
    home = tmp_path
    s = pool.acquire(
        "agent:rowid:cloudy",
        model="m",
        effort=None,
        context_window=None,
        tools=[],
        developer_instructions=None,
        environment=MANAGED,
    )
    agents = home / ".dot_bridge" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / (hashlib.sha256(b"cloudy").hexdigest() + ".json")).write_text(
        json.dumps({"name": "cloudy", "id": "rowid", "helpers": ["cloudy"]}), encoding="utf-8"
    )
    with pytest.raises(BridgeError) as exc:
        resolve_target(home, None, asb, worker="cloudy")
    assert exc.value.code == "environment_not_ready"
    run_turn(s)
    pcs = computers_backend({"kind": "user", "status": "connected", "environment_id": "pc-env"})
    target = resolve_target(home, pcs, asb, worker="cloudy")
    assert target.kind == "worker" and target.env_id == asb.container_of[s.thread_id]
    assert resolve_target(home, pcs, asb, worker=s.key_hash[:10]).env_id == target.env_id
    plain = pool.acquire("plain", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    with pytest.raises(ValidationError):
        resolve_target(home, None, asb, worker=plain.key_hash[:12])
    pool.release("agent:rowid:cloudy")
    with pytest.raises(BridgeError) as exc:
        resolve_target(home, None, asb, worker="cloudy")
    assert exc.value.code == "cloud_env_expired"
    with pytest.raises(ValidationError):
        resolve_target(home, None, asb)
    backend = computers_backend({"kind": "openai_cloud", "environment_id": "dot-env"})
    assert resolve_target(home, backend, asb, target="dot-workspace").kind == "dot_workspace"


def test_audit_tail_skips_foreign_versions(tmp_path):
    log = AuditLog(tmp_path)
    log.record({"verb": "exec"})
    with log.path.open("a", encoding="utf-8") as fh:
        fh.write('{"v": 99, "verb": "x"}\nnot json\n')
    assert [r["verb"] for r in log.tail()] == ["exec"]


# --- surfaces ---


def test_cli_parses_env_verbs_and_serve_environment_flags():
    parser = _build_parser()
    a = parser.parse_args(["env", "exec", "--worker", "abc", "--", "ls", "-la"])
    assert a.env_verb == "exec" and a.argv == ["--", "ls", "-la"]
    a = parser.parse_args(["env", "pull", "--target", "dot-workspace", "/r", "l", "--force"])
    assert a.target == "dot-workspace" and a.force
    a = parser.parse_args(
        [
            "serve",
            "--worker-environment",
            "managed",
            "--allow-environment-header",
            "--expose-cloud-models",
            "--environment-allow-writes",
        ]
    )
    assert a.worker_environment == "managed" and a.expose_cloud_models and a.environment_allow_writes
    with pytest.raises(SystemExit):
        parser.parse_args(["serve", "--worker-environment", "dot_workspace"])
    with pytest.raises(SystemExit):
        parser.parse_args(["env", "exec", "--target", "laptop"])


def test_env_tools_are_in_the_full_set_only(tmp_path):
    bundle = Mock()
    full = McpDispatcher(resolve_profile(codex_home=tmp_path), client_factory=lambda ctx: bundle, tool_set="full")
    names = {t["name"] for t in full.handle_message({"id": 1, "method": "tools/list"})["result"]["tools"]}
    assert {"env_exec", "env_read", "env_write", "env_status"} <= names
    (tmp_path / "a").mkdir()
    agents = McpDispatcher(
        resolve_profile(codex_home=tmp_path / "a"), client_factory=lambda ctx: bundle, tool_set="workers"
    )
    names = {t["name"] for t in agents.handle_message({"id": 1, "method": "tools/list"})["result"]["tools"]}
    assert not names & {"env_exec", "env_read", "env_write", "env_status"}
    full.close()
    agents.close()


def test_ledger_records_environment_only_when_known(tmp_path):
    ledger = AnalyticsLedger(tmp_path)
    assert (
        ledger.record_turn(profile="p", plane="dot_worker", status="completed", environment="managed")["environment"]
        == "managed"
    )
    assert "environment" not in ledger.record_turn(profile="p", plane="dot_worker", status="completed")
    assert "environment" not in ledger.record_turn(profile="p", plane="x", status="c", environment="ccarenv_x")


def test_turn_driver_sends_sandbox_policy_only_when_given():
    sent = {}

    class Asb(FakeAsb):
        def add_user_message(self, tid, text, **kw):
            sent.update(kw)
            return super().add_user_message(tid, text, **kw)

    asb = Asb()
    asb.meta["t"] = {"originator": "orbit_cca"}
    driver = asb_mod.AsbTurnDriver(asb, "t")
    driver.start("x", model="m", effort=None, sandbox_policy={"read_only": {"network_access": False}})
    assert sent["sandbox_policy"] == {"read_only": {"network_access": False}}
    list(driver.events(timeout=5))
    time.sleep(0)


def test_list_items_envelopes_are_unwrapped_when_recovering_text():
    from dot_bridge.result_recovery import _extract_text_from_turn_items

    items = [
        {"item": {"agentMessage": {"text": "commentary", "phase": {"string": "MESSAGE_PHASE_STRING_COMMENTARY"}}}},
        {"item": {"commandExecution": {"command": "ls"}}},
        {
            "item": {
                "agentMessage": {"text": "final answer", "phase": {"string2": "MESSAGE_PHASE_STRING2_FINAL_ANSWER"}}
            }
        },
    ]
    assert _extract_text_from_turn_items({"items": items}) == "final answer"
    assert _extract_text_from_turn_items({"items": {"values": [{"agentMessage": {"text": "plain"}}]}}) == "plain"


def test_helper_requests_of_a_cloud_conversation_run_without_a_container():
    from dot_bridge.provider_bridge import RequestDefaults, parse_request

    bridge = WorkerBridge(lambda *a: None, environment="managed")
    meta = {"x-codex-turn-metadata": json.dumps({"request_kind": "compact"})}
    req = parse_request({"model": "m", "input": "x"}, meta, wire="responses", defaults=RequestDefaults())
    assert bridge.environment_for(req).mode == "none"
    req = parse_request({"model": "m@cloud", "input": "x"}, {}, wire="responses", defaults=RequestDefaults())
    assert req.model == "m" and req.cloud_alias and bridge.environment_for(req).mode == "managed"


def test_silent_managed_turn_reports_the_polled_container_phase(tmp_path, monkeypatch):
    monkeypatch.setattr("dot_bridge.provider_bridge.CONTAINER_POLL_S", 0.0)
    h = harness(tmp_path, worker_environment="managed")
    h.asb.script = lambda *_: []
    unary = h.asb.unary

    def polled(method, *args, **kwargs):
        result = unary(method, *args, **kwargs)
        if method.endswith("/ReadEnvironmentStatuses") and h.asb.status_polls == 2:
            [turn] = h.asb.added
            h.asb.feed(turn["thread"]).put(done(turn["thread"], turn["turn"]))
        return result

    h.asb.unary = polled
    try:
        r = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hi", "stream": True})
        summaries = "".join(
            e.get("delta", "") for e in sse_events(r.text) if e["type"] == "response.reasoning_summary_text.delta"
        )
        assert "Container running (connected)." in summaries
        assert summaries.count("Container running") == 1
    finally:
        h.stop()


# --- ExecuteCommand exit status and wire-driven managed environment ---


class _UnaryAsb:
    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response

    def unary(self, method, req, timeout=None):
        return self.response


def test_execute_without_exit_code_is_never_success():
    res = EnvService(_UnaryAsb({"stdout": "ok", "stderr": ""})).execute("e", ["true"])
    assert res["exit_code"] is None and res["exit_code_status"] == "exit_code_missing"
    res = EnvService(_UnaryAsb({"exitCode": "garbage", "stdout": ""})).execute("e", ["true"])
    assert res["exit_code"] is None
    assert EnvService(_UnaryAsb({"exit_code": 0, "stdout": ""})).execute("e", ["true"])["exit_code"] == 0
    assert EnvService(_UnaryAsb({"exitCode": "3"})).execute("e", ["false"])["exit_code"] == 3
    with pytest.raises(BridgeError) as err:
        EnvService(_UnaryAsb({"renamed": 1})).execute("e", ["true"])
    assert err.value.code == "env_bad_response"


def test_env_check_refuses_a_missing_exit_code():
    access = EnvAccess.__new__(EnvAccess)
    access.service = Mock()
    access.service.execute.return_value = {"exit_code": None, "stdout": "", "stderr": "", "exit_code_status": "x"}
    access.target = SimpleNamespace(env_id="e")
    with pytest.raises(BridgeError) as err:
        access._check(["true"], "probe")
    assert err.value.code == "exit_code_missing"


def test_managed_environment_config_and_cwd_come_from_wire(tmp_path, monkeypatch):
    from dot_bridge import wire

    path = tmp_path / "wire.json"
    path.write_text(
        json.dumps({"version": 1, "cloud": {"managed_environment_config_id": "asenvcfg_next", "managed_cwd": "/w2"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DOT_BRIDGE_WIRE_FILE", str(path))
    wire.reload()
    try:
        assert EnvironmentSpec("managed").fork_environments() == [
            {"managed": {"environment_config_id": "asenvcfg_next", "cwd": "/w2"}}
        ]
    finally:
        monkeypatch.delenv("DOT_BRIDGE_WIRE_FILE")
        wire.reload()
    assert EnvironmentSpec("managed").fork_environments() == [
        {"managed": {"environment_config_id": "asenvcfg_base", "cwd": "/workspace"}}
    ]
