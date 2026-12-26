# SPDX-License-Identifier: 0BSD
"""G7. Keep config selection, publication and lease evidence independent."""

import json
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from filelock import FileLock
from test_cloud_worker_env import FakeAsb, ready_config
from test_qa_blind_fixes import make_bundle
from test_w3_c import Compute, FakeBackend

from dot_bridge import capability_cache, compute_repeat, mcp_stdio, wire
from dot_bridge import cloud_worker_env as cloud
from dot_bridge import env_access as env
from dot_bridge.container_lock import ContainerLock, compute_root
from dot_bridge.errors import AsbRpcError, AuthError, BridgeError
from dot_bridge.profiles import resolve_profile
from dot_bridge.worker_plane import WorkerPool

SCOPED = "11111111-2222-3333-4444-555555555555~asenvcfg_" + "a" * 32
OTHER = "2" + SCOPED[1:]


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    monkeypatch.delenv(cloud.ENV_OVERRIDE, raising=False)
    monkeypatch.delenv(cloud.OFFLINE_ENV_OVERRIDE, raising=False)
    cloud.clear_resolution_cache()


def gate(home, generation=None):
    lock = ContainerLock(home)
    name = "review"
    session = "a" * 32
    lock.dir.mkdir(exist_ok=True)
    held = lock.acquire(client="stdio", session=session, worker=name, generation=generation)
    assert (
        lock.release(session=session, worker=name, stopped=False, generation=generation, slot_id=held.get("slot_id"))
        == "stopping"
    )
    record = lock.holder()
    record["since"] -= 21 * 3600
    lock._write(lock.path, record)
    return lock


@pytest.mark.parametrize("proof", ["inventory", "closed"])
def test_profile_stop_requires_proof(tmp_path, monkeypatch, proof):
    backend = FakeBackend()
    slot = gate(tmp_path, "f" * 32 if proof == "closed" else None)
    leases = env.Environments(tmp_path, backend, Compute())
    backend.list_computers = Mock(return_value={"items": [], "has_more": True})
    assert leases.gc()["pending"] == ["managed_fork"]
    assert slot.holder()
    if proof == "inventory":
        backend.list_computers.return_value = {"items": []}
    else:
        agents = slot.dir / "agents"
        agents.mkdir(exist_ok=True)
        (agents / "test.closed").write_text(
            json.dumps(
                dict(
                    name="review",
                    generation_id="f" * 32,
                    slot_owner=slot.holder()["session"],
                    slot_id=slot.holder()["slot_id"],
                    container="stopped",
                    closed_at=time.time(),
                    remote_archive="confirmed",
                )
            )
        )
    monkeypatch.setattr("dot_bridge.auth.AuthManager", Mock())
    monkeypatch.setattr("dot_bridge.backend.DotsBackendClient", lambda *a, **kw: nullcontext(backend))
    monkeypatch.setattr("dot_bridge.asb.AsbClient", lambda *a, **kw: nullcontext(leases.asb))
    args = SimpleNamespace(local_only=True, allow_direct_refresh=False, base_url=None, asb_url=None)
    assert env.doctor_cleanup(tmp_path, args)["pending"] and slot.holder()
    args.local_only = False
    assert env.doctor_cleanup(tmp_path, args)["managed_slot"]["state"] == "released"
    assert not slot.holder() and not leases.gc()["pending"]


def test_changed_profile_gate_and_locked_owner(tmp_path):
    slot = gate(tmp_path)
    backend = FakeBackend()
    manager = env.Environments(tmp_path, backend, Compute())
    with FileLock(str(slot.dir / "agents" / ("a" * 32 + ".owner"))):
        assert manager.gc()["pending"]

    def swap(**kw):
        slot._write(slot.path, {**slot.holder(), "worker": "later"})
        return {"items": []}

    backend.list_computers = swap
    assert manager.gc()["pending"] and slot.holder()["worker"] == "later"


def test_scoped_selection_fork_and_redaction(tmp_path):
    asb = FakeAsb([ready_config(id=SCOPED)])
    assert cloud.resolve(asb, tmp_path).config_id == SCOPED
    assert cloud.ConfigService(asb).draft_candidates() == [SCOPED]
    selected, code = cloud.cloudenv_command(asb, tmp_path, "select", value=SCOPED)
    assert not code and SCOPED not in json.dumps(selected)
    pool = SimpleNamespace(home=tmp_path, _managed_resolution=lambda: cloud.resolve(asb, tmp_path, use_cache=False))
    args, view = WorkerPool.resolve_environment_config(pool)
    assert args[0]["managed"]["environment_config_id"] == SCOPED
    assert not view["fallback"] and SCOPED not in json.dumps(view)
    assert (
        wire.parse_wire({"version": 1, "cloud": {"managed_environment_config_id": SCOPED}})[0][cloud.WIRE_KEY] == SCOPED
    )
    assert wire._check_name(SCOPED)
    asb.reads = [ready_config(id=OTHER)]
    with pytest.raises(cloud.CloudEnvConfigError, match="ID mismatch") as err:
        cloud.resolve(asb, tmp_path, use_cache=False)
    assert SCOPED not in str(err.value)
    assert ContainerLock.compute(tmp_path, SCOPED).path != ContainerLock.compute(tmp_path, OTHER).path


@pytest.mark.parametrize("ident", [SCOPED[:-1], SCOPED + "a", SCOPED.replace("-", "_"), "bad~asenvcfg_x"])
def test_malformed_not_ready(tmp_path, ident):
    cfg = ready_config(id=ident)
    assert not cloud.verify(cfg, cloud.build_spec())["ok"]
    assert not cloud.config_readiness(FakeAsb([cfg]), tmp_path)["managed"]
    assert "format" in cloud.resolve(FakeAsb([cfg]), tmp_path).detail


def test_scoped_offline(tmp_path):
    cfg = ready_config(id=SCOPED, network_policy={"disabled": {}}, name=cloud.OFFLINE_CONFIG_NAME)
    asb = FakeAsb([cfg])
    res = cloud.resolve_offline(asb, tmp_path, environ={cloud.OFFLINE_ENV_OVERRIDE: SCOPED}, use_cache=False)
    assert res.config_id == SCOPED and asb.names() == ["ReadConfig"]


def test_pending_direct_fork_and_draft(tmp_path):
    asb = FakeAsb([ready_config()])
    pool = SimpleNamespace(home=tmp_path, _managed_resolution=lambda: cloud.resolve(asb, tmp_path))
    assert not WorkerPool.resolve_environment_config(pool)[1]["fallback"]
    marker = cloud._snapshot_pending(tmp_path)
    marker.parent.mkdir(exist_ok=True)
    marker.touch()
    with pytest.raises(cloud.CloudEnvConfigError):
        WorkerPool.resolve_environment_config(pool)
    with pytest.raises(cloud.CloudEnvConfigError):
        cloud.ConfigService(asb).draft_candidates(tmp_path)


class Snapshot(FakeAsb):
    def __init__(self, home):
        super().__init__([ready_config(id=SCOPED, version_revision=1)])
        self.auth = SimpleNamespace(codex_home=home, read=lambda **kw: SimpleNamespace(account_id="fixture"))
        self.phase = "running"
        self.count = 0
        self.lost = None
        self.keys = []
        self.wrong = False
        self.archived = []
        self.complete = True
        self.delete_after_archive = False

    def archive_thread(self, thread_id):
        self.archived.append(thread_id)
        self.calls.append(("ArchiveThread", {}))
        if self.delete_after_archive:
            self.phase = "deleted"

    def read_thread(self, thread_id):
        env_id = thread_id.replace("thread", "env")
        thread = {"id": thread_id, "environments": [{"environment_id": env_id}]}
        return {"thread": thread, "archived": thread_id in self.archived}

    def unary(self, method, request=None, **kw):
        name = method.split("/")[-1]
        cfg = self.configs[0]
        if name in ("ReadConfig", "ListConfigs"):
            return super().unary(method, request, **kw)
        self.calls.append((name, request))
        if name == "ExecuteCommand":
            return {"exit_code": 0, "stdout": "a" * 64}
        if name == "UpdateConfigDraft":
            cfg["draft"] = {"revision": 1}
            return {"config": dict(cfg)}
        if name == "ApproveConfigDraft":
            cfg.pop("draft", None)
            revision = cfg["version_revision"] + 1
            version = f"updated{revision}"
            cfg.update(
                ready_config(id=SCOPED, version_revision=revision, version_id=version, latest_ready_version_id=version)
            )
            return {"config": cfg}
        if name == "CreateOnboardingDraft":
            self.count += 1
            reply = {"environment_id": f"env{self.count}", "draft_id": f"d{self.count}"}
            if request["start_thread"]:
                reply.update(thread_id=f"thread{self.count}")
            return reply
        if name == "CompleteOnboardingDraftApproval":
            if not self.complete:
                raise AsbRpcError("denied", status_code=403)
            return {"config": cfg}
        if name == "ReadOnboardingDraft":
            return {
                "config": dict(cfg, draft=dict(id=request["draft_id"], revision=1, base_version_id=cfg["version_id"]))
            }
        if name == "ReadEnvironmentStatuses":
            return {
                "data": {
                    "values": [
                        {"status": "ENVIRONMENT_REGISTRY_STATUS_CONNECTED", "observations": {"phase": self.phase}}
                    ]
                }
            }
        if name == "BeginOnboardingDraftApproval":
            self.keys.append(request["idempotency_key"])
            if self.lost == "begin":
                raise TimeoutError
            return {"operation": {"id": "op"}}
        if name == "ReadEnvironmentOperation":
            if self.lost == "poll":
                raise TimeoutError
            version = f"published{self.count}"
            if cfg["version_id"] != version:
                cfg.update(
                    version_id=version, latest_ready_version_id=version, version_revision=cfg["version_revision"] + 1
                )
            return {"id": "op", "environment_id": "foreign" if self.wrong else f"env{self.count}", "state": "SUCCEEDED"}
        if name == "DiscardOnboardingDraft":
            raise AsbRpcError("refused", rpc_code="FAILED_PRECONDITION")
        raise AssertionError(name)


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    asb = Snapshot(tmp_path)
    monkeypatch.setattr(env, "ONBOARDING_DELETE_WAIT_S", 0, raising=False)
    monkeypatch.setattr(cloud, "CLEANUP_LOOKS_S", ())
    backend = FakeBackend()
    monkeypatch.setattr("dot_bridge.backend.DotsBackendClient", lambda *a, **kw: nullcontext(backend))
    monkeypatch.setattr(
        cloud,
        "bootstrap",
        lambda *a, **kw: dict(
            exit_code=0, setup=dict(steps_ok=cloud.REQUIRED_STEPS.split(), steps_failed=[], as_root=True)
        ),
    )
    marker = cloud._snapshot_pending(tmp_path)
    marker.parent.mkdir(exist_ok=True)
    marker.touch()
    return env.Environments(tmp_path, backend, asb)


@pytest.mark.parametrize("changed", [False, True])
def test_publish_then_pending_then_deleted(snapshot, changed):
    manager = snapshot
    asb = manager.asb
    if changed:
        asb.configs[0]["start_skill"] = "old"
    out, code = cloud.cloudenv_command(asb, manager.home, "update")
    assert not code and out["published"] and out["status"] == "published_cleanup_pending"
    assert out["cleanup"]["phase"] == "running" and not cloud._snapshot_pending(manager.home).exists()
    assert "UpdateConfigDraft" not in asb.names()[asb.names().index("CreateOnboardingDraft") :]
    (worker,) = manager.records()
    assert manager.pending_status(worker)["phase"] == "running"
    with pytest.raises(BridgeError):
        manager.target(worker)
    for _ in range(2):
        assert manager.gc()["pending"] == [worker]
    assert "DiscardOnboardingDraft" not in asb.names()
    assert not cloud.cloudenv_command(asb, manager.home, "update")[0]["updated"]
    assert len(asb.keys) == 1
    asb.phase = "deleted"
    assert manager.gc()["released"] == [worker]
    assert not manager.gc()["released"]


def lookups_fail(asb, monkeypatch, times):
    """The machine of a build ends, and this many of the lookups after the publication fail. Returns the lookups."""
    looks, answer = [], asb.unary

    def unary(method, request=None, **kw):
        if method.endswith("ReadEnvironmentStatuses") and "ReadEnvironmentOperation" in asb.names():
            asb.phase = "deleted"
            looks.append(request)
            if len(looks) <= times:
                raise TimeoutError
        return answer(method, request, **kw)

    monkeypatch.setattr(asb, "unary", unary)
    return looks


@pytest.mark.parametrize("verb", ["create", "update"])
def test_one_failed_lookup_leaves_no_cleanup_behind(snapshot, monkeypatch, verb):
    """Seen live: the next `compute up` was refused, because one lookup had failed after a good build."""
    monkeypatch.setattr(cloud, "CLEANUP_LOOKS_S", (0, 0, 0))
    lookups_fail(snapshot.asb, monkeypatch, 1)
    out, code = cloud.cloudenv_command(snapshot.asb, snapshot.home, verb)
    assert code == 0 and out["status"] == "published" and out["cleanup"] == {"state": "released", "phase": "deleted"}
    assert not {"next_call", "suggested_action"} & {*out, *out["build"]} and not snapshot.records()


@pytest.mark.parametrize("gateway", [False, True])
def test_a_lookup_that_fails_for_good_names_the_command(snapshot, monkeypatch, gateway):
    monkeypatch.setattr(cloud, "CLEANUP_LOOKS_S", (0, 0, 0))
    looks = lookups_fail(snapshot.asb, monkeypatch, 99)
    with FileLock(str(snapshot.home / ".dot_bridge/gateway.owner")) if gateway else nullcontext():
        out, code = cloud.cloudenv_command(snapshot.asb, snapshot.home, "update")
    (helper,) = snapshot.records()
    assert code == 0 and out["status"] == "published_cleanup_pending" and len(looks) == 4
    assert out["next_call"] == f"dot_bridge env gc --recheck {helper}"
    assert f"run {out['next_call']}." in out["suggested_action"]
    assert ("gateway" in out["suggested_action"]) is gateway


def test_a_look_that_cannot_begin_leaves_the_build_published(snapshot, monkeypatch):
    lookups_fail(snapshot.asb, monkeypatch, 1)
    monkeypatch.setattr(cloud, "CLEANUP_LOOKS_S", (0,))
    monkeypatch.setattr(cloud, "finished_helpers", Mock(side_effect=AuthError("The login file is busy.")))
    out, code = cloud.cloudenv_command(snapshot.asb, snapshot.home, "update")
    assert code == 0 and out["published"] and out["status"] == "published_cleanup_pending"


def test_the_looks_end_within_their_bound(snapshot, monkeypatch):
    assert sum((3, 6, 12, 24)) < cloud.CLEANUP_BUDGET_S == 60
    looks = lookups_fail(snapshot.asb, monkeypatch, 99)
    monkeypatch.setattr(cloud, "CLEANUP_LOOKS_S", (0, 61, 0))
    cloud.cloudenv_command(snapshot.asb, snapshot.home, "update")
    assert len(looks) == 2


@pytest.fixture
def leftover(snapshot, monkeypatch):
    """A finished build whose machine still holds the configuration, and a start of compute on it."""
    looks = lookups_fail(snapshot.asb, monkeypatch, 1)
    cloud.cloudenv_command(snapshot.asb, snapshot.home, "update")
    (helper,) = snapshot.records()
    assert len(looks) == 1
    root, worker = compute_root(snapshot.home, snapshot.asb), "env-" + "e" * 32
    publication = {"config": SCOPED, "name": "dot-bridge compute"}
    row = dict(mode="draft", worker=worker, account=root.name, state="starting", create_intent=False)
    row.update(created=time.time(), compute={"publication": publication})
    monkeypatch.setattr("dot_bridge.compute_admission.authority_check", lambda *a: nullcontext())
    monkeypatch.setattr(snapshot, "_create", lambda *a: "started")
    return SimpleNamespace(
        m=snapshot, helper=helper, looks=looks, start=lambda: snapshot._launch(None, worker, row, root, None)
    )


def test_a_start_ends_the_helper_of_a_finished_build_itself(leftover):
    slot, started = leftover.start()
    assert started == "started" and slot.holder()["worker"] == "env-" + "e" * 32
    assert leftover.helper not in leftover.m.records()


def test_a_start_looks_a_few_times_and_then_names_the_command(leftover, monkeypatch):
    monkeypatch.setattr(cloud, "CLEANUP_LOOKS_S", (0.01, 0.01))
    looks, said = lookups_fail(leftover.m.asb, monkeypatch, 99), []
    with pytest.raises(BridgeError) as refused, compute_repeat.minutes(said.append):
        leftover.start()
    assert refused.value.code == "compute_slot_held" and len(looks) == 3
    assert f"Free it with dot_bridge env gc --recheck {leftover.helper}" in str(refused.value)
    assert said == ["The build's helper machine has not ended yet; looking again for up to a minute"]


def test_a_start_waits_for_a_helper_that_the_service_still_shows(leftover, monkeypatch):
    """No lookup fails. The service only needs some seconds more to end the machine."""
    monkeypatch.setattr(cloud, "CLEANUP_LOOKS_S", (0.01, 0.01))
    asb, answer, shown = leftover.m.asb, leftover.m.asb.unary, []

    def unary(method, *args, **kw):
        reply = answer(method, *args, **kw)
        if method.endswith("ReadEnvironmentStatuses"):
            shown.append(method)
            if len(shown) < 3:
                reply["data"]["values"][0]["observations"]["phase"] = "running"
        return reply

    monkeypatch.setattr(asb, "unary", unary)
    assert leftover.start()[1] == "started" and leftover.helper not in leftover.m.records()


@pytest.mark.parametrize(
    "change",
    [
        {"snapshot": False},
        {"published": False},
        {"state": "running"},
        {"environment_config_id": OTHER},
        {"account": "another"},
        {"compute": {"schema": 7}},
        {"identity_conflict": True},
    ],
    ids=lambda change: next(iter(change)),
)
def test_no_other_lease_is_looked_at(leftover, change):
    manager = leftover.m
    assert cloud.finished_helpers(manager, SCOPED) == [leftover.helper]
    rows = json.loads(manager.path.read_text())
    rows[leftover.helper].update(change)
    manager.path.write_text(json.dumps(rows))
    cloud.look_again(manager, SCOPED, (0,))
    assert len(leftover.looks) == 1 and leftover.helper in json.loads(manager.path.read_text())


def test_next_update_retains_old_receipt(snapshot):
    asb = snapshot.asb
    for _ in range(2):
        asb.configs[0]["start_skill"] = "old"
        assert cloud.cloudenv_command(asb, snapshot.home, "update")[0]["published"]
    assert len(snapshot.gc()["pending"]) == 2
    asb.phase = "deleted"
    assert len(snapshot.gc()["released"]) == 2 and not snapshot.records()


@pytest.mark.parametrize("lost", ["begin", "poll"])
def test_restart_reuses_receipt(snapshot, lost):
    asb = snapshot.asb
    asb.lost = lost
    with pytest.raises((TimeoutError, BridgeError)):
        cloud.cloudenv_command(asb, snapshot.home, "update")
    assert cloud._snapshot_pending(snapshot.home).exists()
    assert not any("Discard" in name for name in asb.names())
    asb.lost = None
    out, _ = cloud.cloudenv_command(asb, snapshot.home, "update")
    assert out["build"]["recovered"] and asb.count == 1 and len(set(asb.keys)) == 1
    assert len(asb.keys) == (2 if lost == "begin" else 1)


def test_wrong_operation_environment_never_publishes(snapshot):
    snapshot.asb.wrong = True
    with pytest.raises(BridgeError, match="operation mismatch"):
        cloud.cloudenv_command(snapshot.asb, snapshot.home, "update")
    assert cloud._snapshot_pending(snapshot.home).exists() and snapshot.gc()["pending"]
    assert "support" in snapshot.gc()["recovery"]
    report, code = cloud.cloudenv_command(snapshot.asb, snapshot.home, "verify")
    assert code and report["next_call"] is None and "support" in report["suggested_action"]


def test_legacy_closed_stays_pending(tmp_path, monkeypatch):
    manager = env.Environments(tmp_path, FakeBackend(), Compute())
    worker = manager.start(draft=True)["worker"]
    row = manager.records()[worker]
    row.update(state="cleanup_pending", closed=True)
    manager._store(worker, row)
    monkeypatch.setattr(manager, "_wait", Mock(side_effect=AssertionError))
    assert manager.gc()["cleanup"][worker]["phase"] == "running"
    assert manager.pending_status(worker)["status"] == "cleanup_pending"
    manager.asb.stopped.add("draft-live")
    assert manager.gc()["released"] == [worker]


def test_non_editable_refusal_once(tmp_path, monkeypatch):
    manager = env.Environments(tmp_path, FakeBackend(), Compute())
    worker = manager.start(draft=True)["worker"]
    original = manager.asb.unary
    refused = []

    def call(method, *args, **kw):
        if method.endswith("DiscardOnboardingDraft"):
            refused.append(True)
            raise AsbRpcError("refused", rpc_code=9)
        return original(method, *args, **kw)

    monkeypatch.setattr(manager.asb, "unary", call)
    with pytest.raises(BridgeError):
        manager.stop(worker)
    assert manager.gc()["cleanup"][worker]["reason"] == "non_editable" and len(refused) == 1
    manager.asb.stopped.add("draft-live")
    assert manager.gc()["released"] == [worker]


def test_parallel_inventory_before_execution(tmp_path):
    barrier = threading.Barrier(2, timeout=2)
    backend = FakeBackend()
    asb = Compute()

    def inventory(**kw):
        barrier.wait()
        return {"items": []}

    def read(tid):
        barrier.wait()
        return {"thread": {"id": tid, "environments": [{"environment_id": "guest"}]}}

    backend.list_computers = inventory
    asb.read_thread = read
    assert env.managed_environment_id(asb, backend, "bound") == "guest"
    backend.list_computers = lambda **kw: {"items": []}
    asb.read_thread = lambda tid: {
        "thread": {"environments": {"values": [{"environment_id": "guest"}], "has_more": True}}
    }
    with pytest.raises(BridgeError):
        env.managed_environment_id(asb, backend, "bound")


def test_report_attach_times(tmp_path):
    backend = FakeBackend()
    asb = Compute()
    manager = env.Environments(tmp_path, backend, asb)
    handle = manager.start()["worker"]
    result = env.open_target(tmp_path, backend, asb, worker=handle).status()
    assert all(result[key] >= 0 for key in ("inventory_ms", "attach_ms", "rpc_ms"))
    manager.stop(handle)


def test_session_guidance_and_shutdown(tmp_path):
    asb = Compute()
    bundle = make_bundle(asb)
    profile = resolve_profile(codex_home=tmp_path)

    def dispatcher():
        result = mcp_stdio.McpDispatcher(profile, tool_set="full", client_factory=lambda _: bundle)
        result.enable_destructive_tools = True
        return result

    a, b = dispatcher(), dispatcher()

    def call(d, name, **args):
        params = {"name": name, "arguments": args}
        return d.handle_message({"id": 1, "method": "tools/call", "params": params})["result"]["structuredContent"]

    try:
        worker = call(a, "env_start", draft=True)["worker"]
        denied = call(b, "env_status", worker=worker)
        assert denied["code"] == "unknown_id" and "CLI" in denied["error"]
        assert worker in env.Environments(tmp_path, bundle.backend, asb).records()
        a.close()
        assert worker not in env.Environments(tmp_path, bundle.backend, asb).records()
    finally:
        a.close()
        b.close()


def test_release_receipt_does_not_mean_closed(tmp_path):
    team = Mock(lock=threading.Lock())
    team._load.return_value = dict(
        name="review", helpers=["review"], id="a" * 32, status="completed", released={"slot": "released"}
    )
    dispatcher = Mock()
    dispatcher._agent_team.return_value = team
    with pytest.raises(BridgeError, match="released.*worker_spawn"):
        mcp_stdio._env_access(dispatcher, {"worker": "review"}, Mock())
    dispatcher._get_clients.assert_not_called()


def test_history_across_clients_without_authorizing_fork(tmp_path, monkeypatch):
    pool = Mock()
    pool.discover_sources.return_value = []
    first = make_bundle(FakeAsb())
    second = make_bundle(FakeAsb())
    monkeypatch.setattr(cloud, "config_readiness", lambda *a: {"offline": True, "managed": False})
    capability_cache.capability_snapshot(first, pool, tmp_path, refresh=True)
    monkeypatch.setattr(cloud, "config_readiness", lambda *a: {"offline": None, "managed": None})
    result = capability_cache.capability_snapshot(second, pool, tmp_path, refresh=True)
    assert result["cloud_configs"]["offline"] is None
    history = result["cloud_config_last_known"]["offline"]
    assert history["state"] == "ready" and history["age_s"] >= 0
    with pytest.raises(BridgeError):
        cloud.resolve_offline(second.asb, tmp_path, use_cache=False)


def test_local_adoption_requires_consent_or_owner_exit(tmp_path):
    asb = Compute()
    backend = FakeBackend()

    def manager():
        return env.Environments(tmp_path, backend, asb)

    cli = manager()
    worker = cli.start(draft=True)["worker"]
    session = manager()
    with pytest.raises(BridgeError):
        session.adopt(worker, "new")
    cli.stop(worker)
    asb.stopped.clear()
    worker = cli.start(draft=True, transferable=True)["worker"]
    assert session.adopt(worker, "first")["adopted"]
    other = manager()
    with pytest.raises(BridgeError):
        other.adopt(worker, "second")
    session.release_owner()  # an OS exit releases the owner lock, leaving the durable lease
    assert other.adopt(worker, "second")["adopted"]
    with pytest.raises(BridgeError):
        session.target(worker, owner="first")
    with pytest.raises(BridgeError):
        session.stop(worker, owner="first")
    other.stop(worker, owner="second")
    other.release_owner()


def test_adoption_rejects_account_change_and_http(tmp_path):
    backend = FakeBackend()
    asb = Compute()
    manager = env.Environments(tmp_path, backend, asb)
    handle = manager.start(draft=True, transferable=True)["worker"]
    asb.auth = SimpleNamespace(read=lambda **kw: SimpleNamespace(account_id="different"))
    with pytest.raises(BridgeError):
        manager.adopt(handle, "new")
    del asb.auth
    dispatcher = Mock()
    ctx = SimpleNamespace(http_client=object(), profile_ctx=SimpleNamespace(codex_home=tmp_path))
    start = next(s for s in mcp_stdio._env_tool_specs(dispatcher, {}, {}) if s.name == "env_start")
    with pytest.raises(BridgeError, match="local stdio"):
        start.handler({"adopt_worker": handle}, ctx)
    manager.stop(handle)


def test_cancelled_poll_keeps_operation_and_resumes(snapshot, monkeypatch):
    from concurrent.futures import CancelledError

    manager = snapshot
    with monkeypatch.context() as patch:
        patch.setattr(cloud.ConfigService, "wait_operation", Mock(side_effect=CancelledError))
        with pytest.raises(CancelledError):
            cloud.cloudenv_command(manager.asb, manager.home, "update")
    assert "DiscardOnboardingDraft" not in manager.asb.names()
    result, _ = cloud.cloudenv_command(manager.asb, manager.home, "update")
    assert result["build"]["recovered"] and len(manager.asb.keys) == 1


def test_legacy_rebuild_preserves_old_reservation(snapshot, monkeypatch):
    manager = snapshot
    asb = manager.asb
    marker = cloud._snapshot_pending(manager.home)
    marker.unlink()
    monkeypatch.setattr(env.EnvService, "info", lambda *a, **kw: {})
    worker = manager.start(draft=True)["worker"]
    marker.touch()
    row = manager.records()[worker]
    row.update(state="cleanup_pending", closed=True)
    manager._store(worker, row)
    original = asb.unary

    def call(method, request=None, **kwargs):
        result = original(method, request, **kwargs)
        if method.endswith("ReadOnboardingDraft") and request["draft_id"] == row["draft_id"]:
            result["config"]["draft"]["base_version_id"] = "old"
        return result

    monkeypatch.setattr(asb, "unary", call)
    out, _ = cloud.cloudenv_command(asb, manager.home, "update")
    assert out["published"] and asb.count == 2
    assert not manager.records()[worker].get("published")
    assert len(manager.gc()["pending"]) == 2


def test_stale_cleanup_status_and_verify(snapshot, monkeypatch):
    asb = snapshot.asb
    cloud.cloudenv_command(asb, snapshot.home, "update")
    monkeypatch.setattr(snapshot.service, "status", Mock(side_effect=TimeoutError))
    gc = snapshot.gc()
    (worker,) = gc["pending"]
    assert gc["cleanup"][worker]["observation"] == "stale"
    report, _ = cloud.cloudenv_command(asb, snapshot.home, "verify")
    assert report["status"] == "published_cleanup_pending" and not report["publication_pending"]


def test_adoption_failed_delivery_preserves_previous_owner(tmp_path):
    manager = env.Environments(tmp_path, FakeBackend(), Compute())
    handle = manager.start(draft=True, transferable=True)["worker"]
    manager.adopt(handle, "new")
    manager.undo_adoption(handle, "new")
    assert manager.stop(handle)["phase"] == "deleted"


def test_status_does_not_grant_pending_exec(tmp_path, monkeypatch):
    from dot_bridge import cli

    manager = env.Environments(tmp_path, FakeBackend(), Compute())
    handle = manager.start(draft=True)["worker"]
    row = manager.records()[handle]
    row.update(state="cleanup_pending", closed=True)
    manager._store(handle, row)
    args = SimpleNamespace(env_verb="status", worker=handle, target=None, as_json=True)
    emit = Mock()
    monkeypatch.setattr(cli, "_emit", emit)
    code = cli._run_env(args, SimpleNamespace(codex_home=tmp_path), manager.backend, manager.asb)
    assert code == 1 and emit.call_args.args[0]["phase"] == "running"
    with pytest.raises(BridgeError):
        env.open_target(tmp_path, manager.backend, manager.asb, worker=handle)


def test_timing_and_slot_recheck(tmp_path):
    manager = env.Environments(tmp_path, FakeBackend(), Compute())
    handle = manager.start(draft=True)["worker"]
    access = env.open_target(tmp_path, manager.backend, manager.asb, worker=handle)
    out = access.write("/workspace/timing", b"x")
    assert out["staging_ms"] >= 0 and out["rpc_ms"] >= 0
    original = manager.backend.list_computers

    def swap(**kw):
        manager._store(handle, {**manager.records()[handle], "state": "cleanup_pending"})
        return original(**kw)

    manager.backend.list_computers = swap
    with pytest.raises(BridgeError, match="Lease changed"):
        manager.target(handle)


def test_committed_marker_recovers_without_operation_lookup(snapshot, monkeypatch):
    path = cloud._snapshot_pending(snapshot.home)
    unlink = Path.unlink

    def interrupt(self, *a, **kw):
        if self == path:
            raise OSError
        return unlink(self, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", interrupt)
        with pytest.raises(cloud.CloudEnvConfigError, match="bookkeeping"):
            cloud.cloudenv_command(snapshot.asb, snapshot.home, "update")
    assert json.loads(path.read_text())["published_version"]
    snapshot.asb.lost = "poll"
    out, _ = cloud.cloudenv_command(snapshot.asb, snapshot.home, "update")
    assert out["published"] and not path.exists()
    assert snapshot.asb.names().count("ReadEnvironmentOperation") == 1


def test_profile_preflight_has_recovery(tmp_path):
    slot = gate(tmp_path)
    result = env.executor_preflight(tmp_path, FakeBackend(), Compute())
    assert not result["ready"] and result["next_call"] == "dot_bridge env gc" and slot.holder()


def test_pending_preflight_does_not_report_ready(tmp_path):
    marker = cloud._snapshot_pending(tmp_path)
    marker.parent.mkdir(exist_ok=True)
    marker.touch()
    result = env.executor_preflight(tmp_path, FakeBackend(), FakeAsb([ready_config()]))
    assert not result["ready"] and result["next_call"] == "dot_bridge configuration update"


def test_first_use_reports_cleanup(snapshot, monkeypatch):
    pool = WorkerPool.__new__(WorkerPool)
    pool.home, pool.asb = snapshot.home, snapshot.asb
    selection = cloud.Resolution(cloud.BASE_CONFIG_ID, "/workspace", "fallback:base", needs_setup=True)
    ready = cloud.Resolution(SCOPED, "/workspace", "default:named", name=cloud.CONFIG_NAME)
    monkeypatch.setattr(pool, "_managed_resolution", Mock(side_effect=[selection, ready]))
    report = pool.prepare_managed(offline=False)
    assert report["status"] == "published_cleanup_pending" and not report["fallback"]
    assert report["cleanup"]["phase"] == "running"


def test_noneditable_mcp_guidance(tmp_path, monkeypatch):
    asb = Compute()
    bundle = make_bundle(asb)
    dispatcher = mcp_stdio.McpDispatcher(
        resolve_profile(codex_home=tmp_path), tool_set="full", client_factory=lambda _: bundle
    )
    dispatcher.enable_destructive_tools = True

    def call(name, **args):
        params = {"name": name, "arguments": args}
        return dispatcher.handle_message({"id": 1, "method": "tools/call", "params": params})["result"][
            "structuredContent"
        ]

    try:
        handle = call("env_start", draft=True)["worker"]
        original = asb.unary

        def refuse(method, *args, **kwargs):
            if method.endswith("DiscardOnboardingDraft"):
                raise AsbRpcError("refused", rpc_code="FAILED_PRECONDITION")
            return original(method, *args, **kwargs)

        monkeypatch.setattr(asb, "unary", refuse)
        result = call("env_stop", worker=handle)
        assert result["status"] == "cleanup_pending" and "support" in result["suggested_action"]
        assert not result["retryable"] and not result["retry_safe"]
        assert call("env_status", worker=handle)["phase"] == "running"
        assert call("env_exec", worker=handle, argv=["true"])["code"] == "cloud_env_expired"
    finally:
        dispatcher.close()


def test_declined_successor_preserves_only_original(snapshot, monkeypatch):
    manager = snapshot
    asb = manager.asb
    cloud.cloudenv_command(asb, manager.home, "update")
    (first,) = manager.records()
    asb.configs[0]["start_skill"] = "old"
    original = asb.unary

    def conflict(method, *a, **kw):
        if method.endswith("CreateOnboardingDraft"):
            raise AsbRpcError("conflict", status_code=409, rpc_code="ABORTED")
        return original(method, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(asb, "unary", conflict)
        with pytest.raises(env.CloudEnvBusyError):
            cloud.cloudenv_command(asb, manager.home, "update")
    assert list(manager.records()) == [first]
    assert cloud.cloudenv_command(asb, manager.home, "update")[0]["published"]


def test_interrupted_removal_survives_second_release(snapshot, monkeypatch):
    manager = snapshot
    for _ in range(2):
        manager.asb.configs[0]["start_skill"] = "old"
        cloud.cloudenv_command(manager.asb, manager.home, "update")
    first, second = manager.records()
    manager.asb.phase = "deleted"
    store = manager._store

    def fail(worker, row):
        if worker == first and row is None:
            raise OSError
        store(worker, row)

    with monkeypatch.context() as patch:
        patch.setattr(manager, "_store", fail)
        assert manager.gc()["released"] == [second]
    assert manager.gc()["released"] == [first]
    assert not manager.records()


def test_doctor_backoff_and_explicit_refresh(snapshot, monkeypatch):
    manager = snapshot
    cloud.cloudenv_command(manager.asb, manager.home, "update")
    (worker,) = manager.records()
    polls = manager.asb.names().count("ReadEnvironmentStatuses")
    report = env.doctor_environments(manager.home, manager.backend, manager.asb)
    assert report["status"] == "cleanup_pending" and "env gc" in report["recovery"]
    assert manager.asb.names().count("ReadEnvironmentStatuses") == polls
    with monkeypatch.context() as patch:
        patch.setattr(manager.service, "status", Mock(side_effect=TimeoutError))
        assert manager.pending_status(worker)["observation"] == "stale"
    manager.asb.phase = "deleted"
    result = manager.pending_status(worker)
    assert result["observation"] == "current" and result["next_call"] == f"dot_bridge env gc --recheck {worker}"
    assert manager.gc()["released"] == [worker]


def test_dispatcher_cannot_reuse_handle_on_another_profile(tmp_path):
    worker = "env-" + "b" * 32
    dispatcher = mcp_stdio.McpDispatcher(resolve_profile(codex_home=tmp_path), tool_set="full")
    manager = env.Environments(tmp_path, FakeBackend(), Compute())
    ctx = SimpleNamespace(http_client=None, profile_ctx=SimpleNamespace(codex_home=tmp_path / "other"))
    dispatcher._standalone[worker] = mcp_stdio._EnvironmentLease(worker, manager, dispatcher._stdio_owner)
    try:
        with pytest.raises(BridgeError, match="Unknown environment"):
            dispatcher._owned_lease(ctx, worker)
    finally:
        dispatcher._standalone.clear()
        dispatcher.close()


def test_q7_default_client_reads_last_known_while_probe_pending(tmp_path, monkeypatch):
    from test_fix_f import server, tool
    from test_worker_plane import FakeAsb as Client

    first, second = make_bundle(Client()), make_bundle(Client())
    one, two = server(tmp_path, first), server(tmp_path, second)
    started, release = threading.Event(), threading.Event()

    def readiness(asb, home):
        if asb is second.asb:
            started.set()
            release.wait(5)
        return {"managed": False, "offline": asb is first.asb}

    monkeypatch.setattr(cloud, "config_readiness", readiness)
    try:
        tool(one, "capabilities")
        cache = first._capability_caches[tmp_path / "home"]
        with cache.lock:
            assert cache.lock.wait_for(lambda: not cache.running, 3)
        tool(one, "capabilities")
        reply = tool(two, "capabilities")["structuredContent"]
        assert started.wait(2) and reply["status"] == "pending"
        assert "cloud_configs" in reply["unknown"]
        assert "capability_cache" not in reply
        release.set()
        action = reply["next_call"]
        assert action["tool"] == "bridge_capabilities"
        result = tool(two, "capabilities", **action["arguments"])["structuredContent"]
        assert result["cloud_config_state"]["offline"] == "unavailable"
    finally:
        release.set()
        one.close()
        two.close()


def test_q7_incomplete_list_does_not_erase_history(tmp_path):
    cfg = ready_config(id=SCOPED, name=cloud.OFFLINE_CONFIG_NAME, network_policy={"disabled": {}})
    asb = FakeAsb([cfg])
    bundle = make_bundle(asb)
    pool = Mock()
    pool.discover_sources.return_value = []
    capability_cache.capability_snapshot(bundle, pool, tmp_path, refresh=True)
    asb.unary = lambda *a, **kw: {"data": {"values": []}, "has_more": True}
    result = capability_cache.capability_snapshot(bundle, pool, tmp_path, refresh=True)
    assert result["cloud_configs"]["offline"] is None
    assert result["cloud_config_last_known"]["offline"]["state"] == "ready"


def test_operation_receipt_survives_publication(snapshot):
    cloud.cloudenv_command(snapshot.asb, snapshot.home, "update")
    (row,) = snapshot.records().values()
    assert row["approval_operation"] == "op"


def test_threaded_snapshot_finishes_and_proves_deletion(snapshot):
    asb = snapshot.asb
    asb.delete_after_archive = True
    result, code = cloud.cloudenv_command(asb, snapshot.home, "update")
    assert not code and result["status"] == "published" and result["published"]
    assert result["cleanup"] == {"state": "released", "phase": "deleted"}
    assert dict(asb.calls)["CreateOnboardingDraft"]["start_thread"] is True
    assert dict(asb.calls)["CompleteOnboardingDraftApproval"] == dict(
        environment_config_id=SCOPED, draft_id="d1", thread_id="thread1", operation_id="op", continue_draft=False
    )
    assert (
        asb.names().index("ReadEnvironmentOperation")
        < asb.names().index("CompleteOnboardingDraftApproval")
        < asb.names().index("ArchiveThread")
    )
    assert asb.archived == ["thread1"] and not snapshot.records()
    assert not snapshot.gc()["pending"]
    assert not cloud.cloudenv_command(asb, snapshot.home, "update")[0]["updated"]


def test_refused_completion_keeps_phase_and_archives_thread(snapshot):
    asb = snapshot.asb
    asb.complete = False
    out, _ = cloud.cloudenv_command(asb, snapshot.home, "update")
    assert out["status"] == "published_cleanup_pending" and out["cleanup"]["completion_error"]
    (worker,) = snapshot.records()
    assert out["next_call"] == f"dot_bridge env gc --recheck {worker}" and out["cleanup"]["phase"] == "running"
    assert snapshot.gc()["pending"] and asb.archived == ["thread1"]
    assert asb.names().count("CompleteOnboardingDraftApproval") == 1
    asb.phase = "deleted"
    assert snapshot.gc()["released"]


def test_pending_thread_archive_recovery_does_not_reapprove(snapshot, monkeypatch):
    asb = snapshot.asb
    asb.delete_after_archive = True
    with monkeypatch.context() as patch:
        patch.setattr(asb, "archive_thread", Mock(side_effect=TimeoutError))
        out, _ = cloud.cloudenv_command(asb, snapshot.home, "update")
    assert out["status"] == "published_cleanup_pending" and "env gc" in out["suggested_action"]
    assert snapshot.gc()["released"]
    assert len(asb.keys) == 1 and asb.names().count("CompleteOnboardingDraftApproval") == 1


def test_failed_select_does_not_replace_working_selection(tmp_path):
    cloud.write_selection(tmp_path, "base")
    asb = FakeAsb([ready_config(id=SCOPED, is_owner=False)])
    with pytest.raises(BridgeError):
        cloud.cloudenv_command(asb, tmp_path, "select", value=SCOPED)
    assert cloud.read_selection(tmp_path) == "base"


def test_invalid_selection_recovery_resolves_default(tmp_path):
    path = cloud.write_selection(tmp_path, "base")
    path.write_text("{")
    asb = FakeAsb([ready_config()])
    with pytest.raises(BridgeError, match="select default"):
        cloud.resolve(asb, tmp_path)
    result, code = cloud.cloudenv_command(asb, tmp_path, "select", value="default")
    assert code == 0 and result["resolves_to"]["source"] == "default:named"


def test_stale_create_recommends_verified_update(tmp_path):
    asb = FakeAsb([ready_config(install_script="stale")])
    out, code = cloud.cloudenv_command(asb, tmp_path, "create")
    assert code and out["status"] == "unverified"
    assert out["next_call"] == "dot_bridge configuration verify"
    report, code = cloud.cloudenv_command(asb, tmp_path, "verify")
    assert code and report["next_call"] == "dot_bridge configuration update"


@pytest.mark.parametrize("binding", ["exact", "different", "missing"])
def test_legacy_gc_requires_original_bound_thread(snapshot, monkeypatch, binding):
    manager = snapshot
    asb = manager.asb
    cloud._snapshot_pending(manager.home).unlink()
    monkeypatch.setattr(env.EnvService, "info", lambda *a, **kw: {})
    worker = manager.start(draft=True)["worker"]
    row = manager.records()[worker]
    row.update(closed=True, state="cleanup_pending")
    manager._store(worker, row)
    monkeypatch.setattr(
        env.Environments, "_wait", Mock(side_effect=AssertionError("legacy GC must not enter the full stop wait"))
    )
    original = asb.unary

    def read(method, request=None, **kw):
        result = original(method, request, **kw)
        if method.endswith("ReadOnboardingDraft"):
            result["config"]["environment_id"] = row["environment_id"]
            if binding != "missing":
                result["config"]["thread_id"] = "original"
        return result

    monkeypatch.setattr(asb, "unary", read)

    def thread(tid):
        attached = "another" if binding == "different" else row["environment_id"]
        return {"archived": tid in asb.archived, "thread": {"id": tid, "environments": [{"environment_id": attached}]}}

    monkeypatch.setattr(asb, "read_thread", thread)
    asb.delete_after_archive = True
    result = env.doctor_environments(manager.home, manager.backend, asb)
    if binding == "exact":
        assert result["released"] == [worker] and asb.archived == ["original"]
        assert not manager.gc()["released"]
    else:
        assert result["pending"] == [worker] and not asb.archived
        assert "support" in result["recovery"]
    assert not asb.keys


def test_threaded_deletion_requires_terminal_proof(snapshot):
    asb = snapshot.asb
    result, _ = cloud.cloudenv_command(asb, snapshot.home, "update")
    (worker,) = snapshot.records()
    assert result["next_call"] == f"dot_bridge env gc --recheck {worker}"
    asb.phase = "snapshotted"
    gc = snapshot.gc()
    assert gc["pending"] and "support" in gc["recovery"]
    asb.phase = "deleted"
    assert snapshot.gc()["released"]
    assert len(asb.archived) == 1


@pytest.mark.parametrize("failure", ["APPROVAL_FAILED_BEFORE_SNAPSHOT", "APPROVAL_OUTCOME_UNKNOWN"])
def test_failed_operation_archives_thread_without_unsafe_retry(snapshot, monkeypatch, failure):
    asb = snapshot.asb
    asb.delete_after_archive = True
    original = asb.unary

    def fail(method, request=None, **kw):
        if method.endswith("ReadEnvironmentOperation"):
            return {
                "id": "op",
                "environment_id": "env1",
                "state": "FAILED",
                "failure": {"code": "MANAGED_ENVIRONMENT_OPERATION_FAILURE_CODE_" + failure},
            }
        return original(method, request, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(asb, "unary", fail)
        with pytest.raises(BridgeError):
            cloud.cloudenv_command(asb, snapshot.home, "update")
    assert asb.archived == ["thread1"] and not snapshot.records()
    assert "CompleteOnboardingDraftApproval" not in asb.names()
    report, code = cloud.cloudenv_command(asb, snapshot.home, "verify")
    assert code and report["publication_pending"]
    if failure == "APPROVAL_OUTCOME_UNKNOWN":
        assert report["next_call"] is None and "support" in report["suggested_action"]
        with pytest.raises(BridgeError, match="support"):
            cloud.cloudenv_command(asb, snapshot.home, "update")
        assert len(asb.keys) == 1
    else:
        assert report["next_call"] == "dot_bridge configuration update"
        asb.phase = "running"
        assert cloud.cloudenv_command(asb, snapshot.home, "update")[0]["published"]


def test_deleted_successor_still_discloses_old_lease(snapshot):
    asb = snapshot.asb
    cloud.cloudenv_command(asb, snapshot.home, "update")
    (first,) = snapshot.records()
    asb.configs[0]["start_skill"] = "old"
    asb.delete_after_archive = True
    out, _ = cloud.cloudenv_command(asb, snapshot.home, "update")
    assert out["status"] == "published_cleanup_pending" and out["cleanup"]["phase"] == "deleted"
    assert out["previous_cleanup"]["phase"] == "running" and first in snapshot.records()


def test_q7_newer_peer_supersedes_local_history(tmp_path, monkeypatch):
    pool = Mock()
    pool.discover_sources.return_value = []
    first = make_bundle(FakeAsb())
    second = make_bundle(FakeAsb())
    clock = iter(range(100, 120))
    monkeypatch.setattr(cloud, "time", SimpleNamespace(time=lambda: next(clock)))
    checks = iter([True, False, None])
    monkeypatch.setattr(cloud, "config_readiness", lambda *args: {"offline": next(checks), "managed": False})
    for bundle in (first, second, first):
        result = capability_cache.capability_snapshot(bundle, pool, tmp_path, refresh=True)
    assert result["cloud_configs"]["offline"] is None
    assert result["cloud_config_last_known"]["offline"]["state"] == "unavailable"


def test_saved_selection_recovery_does_not_repeat_verify(tmp_path):
    cloud.write_selection(tmp_path, "obsolete")
    asb = FakeAsb([ready_config()])
    with pytest.raises(cloud.CloudEnvConfigError, match="select default"):
        cloud.cloudenv_command(asb, tmp_path, "verify")
    cloud.cloudenv_command(asb, tmp_path, "select", value="default")
    assert cloud.cloudenv_command(asb, tmp_path, "verify")[0]["ok"]


@pytest.mark.parametrize("verb", ["verify", "update", "build"])
def test_missing_config_explains_creation(tmp_path, verb):
    with pytest.raises(cloud.CloudEnvConfigError, match="configuration create"):
        cloud.cloudenv_command(FakeAsb(), tmp_path, verb)


def test_missing_identity_refused_before_read(tmp_path):
    cfg = ready_config()
    del cfg["id"]
    asb = FakeAsb([cfg])
    with pytest.raises(cloud.CloudEnvConfigError, match="ID format"):
        cloud.cloudenv_command(asb, tmp_path, "update")
    assert asb.names() == ["ListConfigs"]


@pytest.mark.parametrize("draft", [False, True])
def test_busy_fork_suggests_draft_only_for_fork(tmp_path, monkeypatch, draft):
    from dot_bridge.errors import CloudEnvBusyError

    bundle = make_bundle(Compute())
    monkeypatch.setattr(env.Environments, "start", Mock(side_effect=CloudEnvBusyError("busy")))
    server = mcp_stdio.McpDispatcher(
        resolve_profile(codex_home=tmp_path), tool_set="full", client_factory=lambda _: bundle
    )
    server.enable_destructive_tools = True
    try:
        params = {"name": "env_start", "arguments": {"draft": draft}}
        reply = server.handle_message({"id": 1, "method": "tools/call", "params": params})["result"]
        assert reply["structuredContent"]["code"] == "cloud_env_busy"
        for text in (reply["structuredContent"]["error"], reply["content"][0]["text"]):
            assert all(step in text for step in ("compute up", "--lease", "machine add", 'environment="machine"'))
            assert ("may be free" in text) is not draft
            assert ("dot_bridge env start --draft" in text) is not draft
    finally:
        server.close()


@pytest.mark.parametrize("draft", [False, True])
def test_cli_busy_fork_suggests_draft_only_for_fork(tmp_path, monkeypatch, capsys, draft):
    from dot_bridge import cli
    from dot_bridge.errors import CloudEnvBusyError

    monkeypatch.setattr(env.Environments, "start", Mock(side_effect=CloudEnvBusyError("busy")))
    args = ["env", "start", "--codex-home", str(tmp_path), "--json"]
    if draft:
        args.append("--draft")
    assert cli.main(args) == 1
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["code"] == "cloud_env_busy"
    assert ("dot_bridge env start --draft" in refusal["error"]) is not draft
    assert ("may be free" in refusal["error"]) is not draft
    assert all(step in refusal["error"] for step in ("compute up", "--lease", "machine add", 'environment="machine"'))


def test_snapshot_version_drift_while_waiting_skips_bootstrap(snapshot, monkeypatch):
    asb = snapshot.asb
    raw = asb.unary

    def change_during_start(method, request=None, **kw):
        result = raw(method, request, **kw)
        if method.endswith("ReadEnvironmentStatuses"):
            asb.configs[0].update(version_id="replacement", latest_ready_version_id="replacement", version_revision=12)
        return result

    monkeypatch.setattr(asb, "unary", change_during_start)
    install = Mock()
    monkeypatch.setattr(cloud, "bootstrap", install)
    with pytest.raises(BridgeError, match="base changed"):
        cloud.cloudenv_command(asb, snapshot.home, "update")
    install.assert_not_called()
    assert "BeginOnboardingDraftApproval" not in asb.names()


def test_failed_helper_inventory_is_retried(monkeypatch):
    manager = Mock()
    looks = Mock(side_effect=[OSError("busy"), ["helper"]])
    monkeypatch.setattr(cloud, "finished_helpers", looks)
    cloud.look_again(manager, SCOPED, (0, 0))
    manager.gc.assert_called_once_with(recheck="helper")
