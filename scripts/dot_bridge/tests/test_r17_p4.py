# SPDX-License-Identifier: 0BSD
"""Offline regressions for managed compute and standalone leases."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_w3_c import Compute, FakeBackend

from dot_bridge import env_access as env
from dot_bridge.cloud_worker_env import ConfigService
from dot_bridge.container_lock import ContainerLock
from dot_bridge.errors import AsbRpcError, BridgeError, CloudEnvBusyError


@pytest.fixture
def leases(tmp_path):
    return env.Environments(tmp_path, FakeBackend(), Compute())


def test_m1_failed_unlock_preserves_owner(leases, monkeypatch):
    worker = leases.start()["worker"]
    with monkeypatch.context() as patch:
        patch.setattr(ContainerLock, "release", lambda *a, **kw: "not_held")
        with pytest.raises(BridgeError) as failure:
            leases.stop(worker)
        assert failure.value.code == "cleanup_pending"
        assert leases.records()[worker]["state"] == "cleanup_pending"
    assert leases.gc()["released"] == [worker]
    assert len(leases.asb.archived) == 1


@pytest.mark.parametrize("missing", ["NOT_FOUND", "PERMISSION_DENIED"])
def test_m2_lost_discard(leases, monkeypatch, missing):
    worker = leases.start(draft=True)["worker"]
    real = ConfigService._call
    seen = []

    def call(service, name, request, **kw):
        if name == "READ_ONBOARDING" and seen:
            raise AsbRpcError("missing", rpc_code=missing)
        if name == "DISCARD_ONBOARDING":
            seen.append(leases.records()[worker].get("discard_revision"))
            real(service, name, request, **kw)
            raise TimeoutError
        return real(service, name, request, **kw)

    monkeypatch.setattr(ConfigService, "_call", call)
    with pytest.raises(BridgeError):
        leases.stop(worker)
    assert seen == [17]
    assert leases.gc()["released" if missing == "NOT_FOUND" else "pending"] == [worker]
    assert len(leases.asb.discards) == 1


@pytest.mark.parametrize("reply", [{"environmentId": "partial"}, {}])
def test_m3_incomplete_draft(leases, monkeypatch, reply):
    real = leases.asb.unary

    def unary(method, *args, **kwargs):
        if method.endswith("CreateOnboardingDraft"):
            return reply
        return real(method, *args, **kwargs)

    monkeypatch.setattr(leases.asb, "unary", unary)
    with pytest.raises(BridgeError):
        leases.start(draft=True)
    (worker,) = leases.gc()["pending"]
    row = leases.records()[worker]
    assert row["environment_config_id"] and row["state"] == "cleanup_pending"
    assert row.get("environment_id") == reply.get("environmentId")
    with pytest.raises(CloudEnvBusyError):
        leases.start(draft=True)


@pytest.fixture
def account(tmp_path, monkeypatch):
    from pathlib import Path

    from test_cloud_worker_env import ready_config

    from dot_bridge import cloud_worker_env
    from dot_bridge.cloud_worker_env import POOL_PREFIX

    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    # This profile made its numbered configurations (test_draft_slot_refusal has the others of an account).
    monkeypatch.setattr(cloud_worker_env, "own_pool", lambda home, account: None)
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    upstream = Compute()
    upstream.auth = SimpleNamespace(read=lambda **kw: SimpleNamespace(account_id="account-example"))
    fork = upstream.fork_thread

    def fresh_fork(*args, **kw):
        receipt = fork(*args, **kw)
        tid = receipt["thread"]["id"]
        upstream.container_of[tid] = "env-" + tid
        return receipt

    upstream.fork_thread = fresh_fork
    upstream.configs = [ready_config(), ready_config(id="asenvcfg_two", name=POOL_PREFIX + " 2")]
    upstream.attempts = []
    real = upstream.unary

    def unary(method, request=None, **kwargs):
        if method.endswith("ListConfigs"):
            return {"data": {"values": upstream.configs}}
        if method.endswith("CreateOnboardingDraft"):
            cfg = request["environment_config_id"]
            upstream.attempts.append(cfg)
            return {"draftId": cfg, "environmentId": "env-" + cfg}
        if method.endswith("DiscardOnboardingDraft"):
            upstream.stopped.add("env-" + request["draft_id"])
        res = real(method, request, **kwargs)
        if method.endswith("ReadEnvironmentStatuses"):
            obs = res["data"]["values"][0]["observations"]
            if obs["phase"] == "stopped":
                obs["phase"] = "deleted"
        return res

    upstream.unary = unary
    return [env.Environments(tmp_path / name, FakeBackend(), upstream) for name in ("a", "b")]


def test_m5_cross_home_fork_and_managed(account):
    from test_cloud_env import MANAGED

    from dot_bridge.worker_plane import WorkerPool

    a, b = account
    worker = a.start()["worker"]
    with pytest.raises(CloudEnvBusyError):
        b.start()
    pool = WorkerPool(b.home, b.backend, b.asb, spares=0, fork_seed="off")

    def acquire():
        return pool.acquire(
            "managed",
            model="m",
            effort=None,
            context_window=None,
            tools=[],
            developer_instructions=None,
            environment=MANAGED,
        )

    try:
        with pytest.raises(CloudEnvBusyError):
            acquire()
        a.stop(worker)
        acquire()
        with pytest.raises(CloudEnvBusyError):
            a.start()
        pool.release("managed", verify_container_s=1)
        a.stop(a.start()["worker"])
    finally:
        pool.close()


def test_m5_m7_drafts_protected_and_independent(account):
    a, b = account
    fork = a.start()["worker"]
    first = a.start(draft=True)["worker"]
    other = b.start(draft=True)["worker"]
    assert len(set(a.asb.attempts)) == 2
    with pytest.raises(CloudEnvBusyError):
        b.start(draft=True)
    assert set(a.gc()["active"]) == {fork, first}
    assert env.doctor_cleanup(b.home, None)["active"] == [other]
    assert not a.asb.discards
    for client, handle in [(a, first), (a, fork), (b, other)]:
        client.stop(handle)


def test_m6_late_capacity(account, monkeypatch):
    a, b = account
    status = a.service.status

    def failed(target):
        if target not in a.asb.stopped:
            return dict(phase="failed", status="offline", failure="caas_session_limit_reached")
        return status(target)

    monkeypatch.setattr(a.service, "status", failed)
    monkeypatch.setattr(env.time, "sleep", Mock(side_effect=AssertionError("unexpected poll")))
    with pytest.raises(CloudEnvBusyError) as error:
        a.start()
    assert 0 < error.value.retry_after <= 600
    with pytest.raises(CloudEnvBusyError):
        b.start()
    assert len(a.asb.forks) == 1
    monkeypatch.setattr(a.service, "status", status)
    a.start(draft=True)


def test_m6_conflict_refreshes_before_another_config(account, monkeypatch):
    a, _ = account
    real = a.asb.unary
    calls = []

    def unary(method, request=None, **kw):
        calls.append(method.split("/")[-1])
        if method.endswith("CreateOnboardingDraft") and request["environment_config_id"] == "asenvcfg_mine":
            raise AsbRpcError("contention", rpc_code="ABORTED", status_code=409)
        return real(method, request, **kw)

    monkeypatch.setattr(a.asb, "unary", unary)
    worker = a.start(draft=True)["worker"]
    assert calls[:4] == ["ListConfigs", "CreateOnboardingDraft", "ListConfigs", "CreateOnboardingDraft"]
    assert a.asb.attempts == ["asenvcfg_two"]
    a.stop(worker)


def test_m6_verified_close_has_no_floor(tmp_path):
    lock = ContainerLock(tmp_path)
    lock.acquire(client="env", session="worker", worker="worker")
    assert lock.release(session="worker", worker="worker", stopped=True) == "released"
    assert lock.cooldown_left() == 0


def test_m7_explicit_pool_only(tmp_path):
    from test_cloud_worker_env import FakeAsb

    from dot_bridge.cloud_worker_env import cloudenv_command

    service = FakeAsb()
    report, code = cloudenv_command(service, tmp_path, "pool", value=2, wait=False)
    assert code == 0 and report["created"] == 2 and "until you delete them" in report["warning"]
    assert len({cfg["name"] for cfg in service.configs}) == 2


def test_m6_stopped_not_deleted():
    from dot_bridge.cloud_env import wait_stopped

    service = Mock()
    service.status.return_value = {"phase": "stopped", "status": "offline"}
    assert wait_stopped(service, "target", timeout_s=0) != "stopped"


def test_m5_ambiguous_managed_fork(account):
    from test_cloud_env import MANAGED

    from dot_bridge.worker_plane import WorkerPool

    a, b = account
    pool = WorkerPool(a.home, a.backend, a.asb, spares=0, fork_seed="off")
    try:
        a.asb.fork_thread = Mock(side_effect=TimeoutError())
        with pytest.raises(BridgeError):
            pool.acquire(
                "k",
                model="m",
                effort=None,
                context_window=None,
                tools=[],
                developer_instructions=None,
                environment=MANAGED,
            )
        assert b.slot.holder()
        with pytest.raises(CloudEnvBusyError):
            b.start()
    finally:
        pool.close()


def test_m8_standalone_proxy(leases, monkeypatch):
    execute = Mock(return_value={"exit_code": 0})
    monkeypatch.setattr(leases.service, "execute", execute)
    worker = leases.start(proxy=True)["worker"]
    assert ".dot-bridge-proxy.sh" in execute.call_args.args[1][2]
    leases.stop(worker)


def test_m8_shell_install(tmp_path):
    import subprocess
    import sys

    from dot_bridge.tailnet_worker import PROXY_INSTALL, PROXY_SHELL

    script = PROXY_INSTALL.split("<<'PY'\n")[1].split("\nPY\n")[0]
    bashrc = tmp_path / ".bashrc"
    bashrc.write_text("return\n")
    for _ in range(2):
        subprocess.run(
            [sys.executable, "-I", "-B", "-c", script.replace("Path.home()", "Path(" + repr(str(tmp_path)) + ")")],
            check=True,
        )
    for path in bashrc, tmp_path / ".profile":
        data = path.read_text()
        assert ".dot-bridge-proxy.sh" in data.splitlines()[0]
        assert data.count(".dot-bridge-proxy.sh") == 1
    assert bashrc.read_text().endswith("return\n")
    assert (tmp_path / ".dot-bridge-proxy.sh").read_text() == PROXY_SHELL
    assert "eval" not in PROXY_SHELL
    for name in (
        "UV_SYSTEM_CERTS=1",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "PIP_CERT",
        "CODEX_PROXY_CERT",
        "HTTP_PROXY",
        "HTTPS_PROXY",
    ):
        assert name in PROXY_SHELL


def test_m9_required_named_config(tmp_path):
    from test_cloud_worker_env import FakeAsb, ready_config

    from dot_bridge.cloud_worker_env import ENV_OVERRIDE, CloudEnvConfigError, resolve

    for cfg in [ready_config(is_owner=False), ready_config(status="building")]:
        with pytest.raises(CloudEnvConfigError):
            resolve(FakeAsb([cfg]), tmp_path, environ={ENV_OVERRIDE: cfg["name"]}, use_cache=False)


def test_m11_offline_pc_preflight(leases):
    leases.backend.list_computers = lambda **kwargs: {
        "items": [{"kind": "user", "status": "offline", "environment_id": "hidden"}]
    }
    result = env.env_command(
        SimpleNamespace(env_verb="preflight", target="pc", worker=None), leases.home, leases.backend, leases.asb
    )
    assert result == {"target": "pc", "ready": False, "error_code": "cloud_env_offline"}
    assert not leases.asb.execs and not leases.asb.forks and not leases.asb.unary_calls


def test_m4_literal_output(tmp_path, monkeypatch):
    from test_w3_c import Capture, answer_script, make_bundle, server, tool, wait_ready

    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    upstream = Capture()
    answer_script(upstream)
    client = server(tmp_path, make_bundle(upstream))
    try:
        tool(
            client,
            "spawn",
            name="example",
            prompt="Explain WRITE_ACCESS_LOST",
            environment="managed",
            allow_writes=True,
        )
        result = wait_ready(client, ["example"], verbose=True)[0]
        assert result["status"] == "completed"
        assert not result["settings"]["confirmed"]["example"].get("write_access_lost")
    finally:
        client.close()


def test_m4_denied_write():
    from dot_bridge.cloud_env import EnvService

    service = EnvService(Mock(unary=Mock(side_effect=AsbRpcError("denied", rpc_code="PERMISSION_DENIED"))))
    with pytest.raises(BridgeError) as failure:
        service.write_file("env", "/workspace/file", b"")
    assert failure.value.details["write_access_lost"] is True


@pytest.mark.parametrize("scp", [True, False])
def test_m10_ssh_spaces_percent(tmp_path, scp):
    from dot_bridge.tailnet_worker import TailnetWorkers

    workers = SimpleNamespace(
        home=tmp_path / "home 50%",
        config=SimpleNamespace(ssh="C:/Program Files/Git/usr/bin/ssh.exe"),
        _row=lambda key: {"tailnet": {"status": "joined", "node_sha": "a" * 64}},
        pc=SimpleNamespace(peer=lambda k: {"TailscaleIPs": ["100.64.0.1"]}),
    )
    with pytest.raises(BridgeError, match="native"):
        TailnetWorkers.ssh_argv(workers, "key", [":/example"], scp=scp)
    workers.config.ssh = "C:/Windows/System32/OpenSSH/ssh.exe"
    argv = TailnetWorkers.ssh_argv(workers, "key", [":/example"], scp=scp)
    assert (
        'UserKnownHostsFile="'
        + workers.home.as_posix().replace("%", "%%")
        + "/.dot_bridge/tailnet/known_hosts_"
        + "a" * 64
        + '"'
        in argv
    )
    assert "StrictHostKeyChecking=accept-new" in argv


def test_m6_managed_async_capacity(account, monkeypatch):
    from test_cloud_env import MANAGED

    from dot_bridge.cloud_env import EnvService
    from dot_bridge.worker_plane import WorkerPool

    a, b = account
    pool = WorkerPool(a.home, a.backend, a.asb, spares=0, fork_seed="off")
    try:
        session = pool.acquire(
            "k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None, environment=MANAGED
        )
        with monkeypatch.context() as patch:
            patch.setattr(
                EnvService,
                "status",
                lambda *a, **kw: {"status": "disconnected", "phase": "failed", "failure": "caas_session_limit_reached"},
            )
            assert session.container_status()["retry_after_s"] > 0
        pool.release("k", verify_container_s=1)
        assert b.slot.cooldown_left() > 0
    finally:
        pool.close()


def test_m6_ambiguous_create_does_not_rotate(account, monkeypatch):
    a, b = account
    real = a.asb.unary
    attempted = []

    def unary(method, request=None, **kw):
        if method.endswith("CreateOnboardingDraft"):
            attempted.append(request)
            raise TimeoutError
        return real(method, request, **kw)

    monkeypatch.setattr(a.asb, "unary", unary)
    with pytest.raises(TimeoutError) as exc:
        a.start(draft=True)
    assert exc.value.details["cleanup"]["state"] == "cleanup_pending" and len(attempted) == 1
    assert len(a.gc()["pending"]) == 1
    monkeypatch.setattr(a.asb, "unary", real)
    b.start(draft=True)
    assert b.asb.attempts == ["asenvcfg_two"]


def test_m11_busy_redacted(account):
    a, b = account
    handle = a.start()["worker"]
    result = env.executor_preflight(b.home, b.backend, b.asb)
    assert result == dict(ready=False, target="managed", error_code="cloud_env_busy", retry_after_s=120)
    assert len(a.asb.forks) == 1
    a.stop(handle)


def test_m1_cross_owner(account):
    a, _ = account
    handle = a.start(owner="session1")["worker"]
    with pytest.raises(BridgeError):
        a.stop(handle, owner="session2")
    assert not a.asb.archived
    a.stop(handle, owner="session1")


def test_m2_refuse_different_draft(leases, monkeypatch):
    worker = leases.start(draft=True)["worker"]
    real = leases.asb.unary

    def unary(method, request=None, **kw):
        if method.endswith("ReadOnboardingDraft"):
            return {"config": {"id": "other", "draft": {"revision": 17}}}
        return real(method, request, **kw)

    monkeypatch.setattr(leases.asb, "unary", unary)
    with pytest.raises(BridgeError):
        leases.stop(worker)
    assert not leases.asb.discards


def test_m3_reconcile_environment_only(leases, monkeypatch):
    from test_cloud_worker_env import ready_config

    real = leases.asb.unary
    match = False

    def unary(method, request=None, **kw):
        if method.endswith("CreateOnboardingDraft"):
            return {"environmentId": "draft-live"}
        if method.endswith("ReadConfig"):
            return {"config": ready_config(draft={"id": "owned", "environment_id": "draft-live" if match else "other"})}
        return real(method, request, **kw)

    monkeypatch.setattr(leases.asb, "unary", unary)
    with pytest.raises(BridgeError):
        leases.start(draft=True)
    (worker,) = leases.gc()["pending"]
    assert not leases.asb.discards
    match = True
    assert leases.gc()["released"] == [worker]
    assert leases.asb.discards == ["owned"]


def test_m5_account_change_before_worker_cleanup(account):
    from test_cloud_env import MANAGED

    from dot_bridge.worker_plane import WorkerPool

    a, _ = account
    pool = WorkerPool(a.home, a.backend, a.asb, spares=0, fork_seed="off")
    try:
        pool.acquire(
            "k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None, environment=MANAGED
        )
        original = a.asb.auth
        a.asb.auth = SimpleNamespace(read=lambda **kw: SimpleNamespace(account_id="changed"))
        with pytest.raises(BridgeError):
            pool.release("k", verify_container_s=1)
        assert not a.asb.archived
        a.asb.auth = original
        assert pool.release("k", verify_container_s=1)["container"] == "stopped"
    finally:
        pool.close()


def test_m5_draft_blocks_snapshot(account):
    from dot_bridge.cloud_worker_env import build_snapshot

    a, _ = account
    handle = a.start(draft=True)["worker"]
    a.asb.auth.codex_home = a.home
    with pytest.raises(CloudEnvBusyError):
        build_snapshot(a.asb, "asenvcfg_mine", timeout_s=0.1)
    a.stop(handle)


def test_m11_cold_preflight_no_allocation(tmp_path):
    assert env.executor_preflight(tmp_path, FakeBackend(), Compute()) == {"target": "managed", "ready": True}
    assert not list(tmp_path.iterdir())


def test_m4_typed_staging_failure(tmp_path, monkeypatch):
    from test_w3_c import Capture, answer_script, make_bundle, server, tool, wait_ready

    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    upstream = Capture()
    answer_script(upstream)
    real = upstream.unary

    def unary(method, *args, **kw):
        if method.endswith("WriteFile"):
            raise AsbRpcError("denied", rpc_code=7)
        return real(method, *args, **kw)

    upstream.unary = unary
    client = server(tmp_path, make_bundle(upstream))
    try:
        tool(
            client,
            "spawn",
            name="example",
            prompt="read input",
            environment="managed",
            allow_writes=True,
            files=[{"path": "in", "content": "hello"}],
        )
        result = wait_ready(client, ["example"], verbose=True)[0]
        assert result["error_code"] == "input_upload_failed"
        assert result["settings"]["confirmed"]["example"]["write_access_lost"]
    finally:
        client.close()


def test_m9_replacement_tool_facts(monkeypatch):
    from dot_bridge import cloud_worker_env as cloud
    from dot_bridge.cloud_env import EnvService

    monkeypatch.setattr(cloud, "bootstrap", lambda *a, **kw: {"state": "ran", "exit_code": 0})

    def execute(self, env_id, command, **kw):
        assert all(name in command[2] for name in ("pip", "pytest", "cmake", "node", "uv"))
        return {"stdout": "TOOL=pip\nTOOL=unknown\nTOOL=node\nSESSION_START=done\n", "exit_code": 0}

    monkeypatch.setattr(EnvService, "execute", execute)
    out = cloud.post_provision(Compute(), "id")
    assert out["tools"] == {"pip": True, "pytest": False, "cmake": False, "node": True, "uv": False}


def test_m9_draft_rejects_stale_pool_config(account):
    from dot_bridge.cloud_worker_env import CloudEnvConfigError

    a, _ = account
    a.asb.configs[0]["start_skill"] = "stale"
    a.asb.configs[1]["is_owner"] = False
    with pytest.raises(CloudEnvConfigError):
        a.start(draft=True)
    assert not a.asb.attempts


def test_m1_journal_failure_after_unlock(leases, monkeypatch):
    worker = leases.start()["worker"]
    save = leases._save

    def fail(rows):
        if not rows:
            raise OSError("lost final write")
        save(rows)

    with monkeypatch.context() as patch:
        patch.setattr(leases, "_save", fail)
        with pytest.raises(BridgeError) as error:
            leases.stop(worker)
        assert error.value.code == "cleanup_pending"
    assert leases.gc()["released"] == [worker]
    assert len(leases.asb.archived) == 1


def test_m5_simultaneous_homes_only_one_fork(account):
    import concurrent.futures
    import threading

    gate = threading.Barrier(2)

    def start(client):
        gate.wait(5)
        try:
            return client.start()["worker"]
        except CloudEnvBusyError:
            return None

    with concurrent.futures.ThreadPoolExecutor(2) as executor:
        handles = list(executor.map(start, account))
    assert len(account[0].asb.forks) == 1 and handles.count(None) == 1
    for client, handle in zip(account, handles, strict=True):
        if handle:
            client.stop(handle)


def test_m8_guest_shell_keeps_values_literal(tmp_path):
    import shlex
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    import certifi

    from dot_bridge.tailnet_worker import PROXY_SHELL

    if not shutil.which("sh"):
        pytest.skip("no POSIX shell")
    proxy = "http://proxy/$(echo unsafe)"
    bundle = Path(certifi.where()).as_posix()
    data = tmp_path / "pid1"
    data.write_bytes(
        ("HTTP_PROXY=" + proxy + "\0HTTPS_PROXY=http://proxy\0IGNORE=never\0CODEX_PROXY_CERT=" + bundle + "\0").encode()
    )
    script = PROXY_SHELL.replace("/proc/1/environ", data.as_posix()).replace(
        "/usr/bin/python3", shlex.quote(Path(sys.executable).as_posix())
    )
    script = script.replace("import ssl", "import ssl, sys\nsys.stdout.reconfigure(newline='\\n')")
    checks = (
        '\ntest "$HTTP_PROXY" = '
        + shlex.quote(proxy)
        + ' && test "$PIP_CERT" = '
        + shlex.quote(bundle)
        + ' && test "$UV_SYSTEM_CERTS" = 1 && test -z "$IGNORE"'
    )
    run = subprocess.run(["sh", "-c", script + checks], capture_output=True)
    assert run.returncode == 0 and not run.stdout and not run.stderr
    data.write_bytes(b"HTTP_PROXY=x\0HTTPS_PROXY=x\0CODEX_PROXY_CERT=/missing\0")
    run = subprocess.run(["sh", "-c", script], capture_output=True)
    assert run.returncode != 0 and not run.stdout and not run.stderr


def test_m1_gc_retires_orphan_without_turn(account):
    from test_cloud_env import MANAGED

    from dot_bridge.worker_plane import WorkerPool

    a, _ = account
    # This client provisions only on the first real turn.
    from test_cloud_env import EnvAsb

    a.asb.fork_thread = EnvAsb.fork_thread.__get__(a.asb)
    first = WorkerPool(a.home, a.backend, a.asb, spares=0, fork_seed="off")
    first.acquire(
        "k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None, environment=MANAGED
    )
    first.release("k", archive=False)
    first.close(keep_adoptable=True)
    assert a.slot.holder()
    second = WorkerPool(a.home, a.backend, a.asb, spares=0, fork_seed="off")
    try:
        second.gc(older_than_s=0)
        second.gc(older_than_s=0)
        assert not a.slot.holder()
    finally:
        second.close()


def test_m7_recognizes_measured_pool_names(account):
    from test_cloud_worker_env import ready_config

    a, _ = account
    a.asb.configs[1]["name"] = "dot-bridge vm-pool 2"
    a.asb.configs.append(ready_config(id="asenvcfg_three", name="dot-bridge vm-pool 3"))
    handles = [a.start(draft=True)["worker"] for _ in range(3)]
    assert len(set(a.asb.attempts)) == 3
    assert a.gc()["active"] == sorted(handles)
    for worker in handles:
        a.stop(worker)


def test_m7_skip_already_occupied_upstream(account):
    a, _ = account
    a.asb.configs[0]["draft"] = {"id": "other", "revision": 12}
    handle = a.start(draft=True)["worker"]
    assert a.asb.attempts == ["asenvcfg_two"]
    a.stop(handle)


def test_m1_repeat_close_no_false_release(account, monkeypatch):
    from test_cloud_env import MANAGED

    from dot_bridge.worker_plane import WorkerPool

    a, _ = account
    pool = WorkerPool(a.home, a.backend, a.asb, spares=0, fork_seed="off")
    try:
        pool.acquire(
            "k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None, environment=MANAGED
        )
        with monkeypatch.context() as patch:
            patch.setattr(ContainerLock, "release", lambda *args, **kw: "not_held")
            assert pool.release("k", verify_container_s=1)["container"] == "unverified"
            assert pool.release("k").get("container") == "unverified"
        assert pool.release("k", verify_container_s=1)["container"] == "stopped"
        assert len(a.asb.archived) == 1
    finally:
        pool.close()


def test_m6_immediate_capacity_rejection(account):
    a, b = account
    a.asb.fork_thread = Mock(side_effect=CloudEnvBusyError("busy", status_code=429, retry_after=25))
    with pytest.raises(CloudEnvBusyError):
        a.start()
    assert not a.records() and not b.slot.holder()
    assert 0 < b.slot.cooldown_left() <= 25
    with pytest.raises(CloudEnvBusyError):
        b.start()
    assert a.asb.fork_thread.call_count == 1


def test_m9_standalone_reports_fallback(leases, monkeypatch):
    from dot_bridge.cloud_worker_env import ENV_OVERRIDE

    monkeypatch.delenv(ENV_OVERRIDE, raising=False)
    monkeypatch.setattr(ConfigService, "find_named", lambda *args: [])
    info = leases.start()
    assert info["configuration"]["source"] == "fallback:base"
    assert "no owned config" in info["configuration"]["detail"]
    leases.stop(info["worker"])


def test_m7_active_draft_blocks_update(account, monkeypatch):
    from dot_bridge.cloud_worker_env import cloudenv_command

    a, b = account
    handle = a.start(draft=True)["worker"]
    monkeypatch.setattr(ConfigService, "read", lambda *args: dict(a.asb.configs[0], start_skill="old"))
    update = Mock(return_value=a.asb.configs[0])
    monkeypatch.setattr(ConfigService, "update", update)
    with pytest.raises(CloudEnvBusyError):
        cloudenv_command(b.asb, b.home, "update", wait=False)
    update.assert_not_called()
    a.stop(handle)
