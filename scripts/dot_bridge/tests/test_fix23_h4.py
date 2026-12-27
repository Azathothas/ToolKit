# SPDX-License-Identifier: 0BSD
"""Offline H4 checks for cloud publication and environment ownership."""

import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
import test_fix22_g7 as g7
from test_cloud_worker_env import FakeAsb, ready_config
from test_w3_c import Compute, FakeBackend

from dot_bridge import cli, cloud_env, install_mcp, tailnet_worker
from dot_bridge import cloud_worker_env as cloud
from dot_bridge import env_access as env
from dot_bridge.errors import BridgeError


@pytest.fixture
def manager(tmp_path, monkeypatch):
    g7.isolate.__wrapped__(monkeypatch, tmp_path)
    m = g7.snapshot.__wrapped__(tmp_path, monkeypatch)
    m.asb.delete_after_archive = True
    monkeypatch.setattr(
        cloud,
        "bootstrap",
        Mock(return_value=dict(exit_code=0, setup=dict(steps_ok=cloud.REQUIRED_STEPS.split(), steps_failed=[]))),
    )
    return m


def update(m, **kw):
    return cloud.cloudenv_command(m.asb, m.home, "update", **kw)


def test_snapshot_source(manager):
    update(manager)
    assert cloud.bootstrap.call_args.kwargs["install_script"] == cloud.build_spec().install_script


@pytest.mark.parametrize("rc,state", [(1, "started"), (0, "running"), (0, "unknown"), (0, "started")])
def test_stale_completion(monkeypatch, rc, state):
    service = Mock()
    facts = dict(setup=dict(steps_failed=[], steps_ok=cloud.REQUIRED_STEPS.split()))
    service.execute.side_effect = [
        dict(exit_code=rc, stdout=f"STATE={state}"),
        dict(exit_code=0, stdout="RC=0\nFACTS\n" + json.dumps(facts)),
    ]
    monkeypatch.setattr(cloud_env, "EnvService", lambda _: service)
    with pytest.raises(BridgeError):
        cloud.bootstrap(None, "env", install_script="script")


def test_full_steps():
    with pytest.raises(BridgeError):
        cloud._require_setup(dict(exit_code=0, setup=dict(as_root=True, steps_failed=[])))


@pytest.mark.parametrize("key", ["thread_id", "environment_id"])
def test_onboarding_conflict(manager, key):
    original = manager.asb.unary

    def rpc(method, *a, **kw):
        reply = original(method, *a, **kw)
        if method.endswith("ReadOnboardingDraft"):
            reply["config"][key] = "different"
        return reply

    manager.asb.unary = rpc
    with pytest.raises(BridgeError):
        update(manager)
    assert manager.gc()["pending"]
    assert not manager.asb.archived
    assert "DiscardOnboardingDraft" not in manager.asb.names()
    assert not manager.asb.keys


@pytest.mark.parametrize(
    "probe,reply",
    [("15", {}), ("2", {"data_base64": "YQ=="}), ("20 /tmp/dot_bridge-read.0123456789", {"data_base64": "YQ=="})],
)
def test_incomplete_read(tmp_path, probe, reply):
    asb = Mock()
    asb.unary.side_effect = [dict(exit_code=0, stdout=probe), reply, dict(exit_code=0)]
    a = env.EnvAccess(tmp_path, asb, env.Target("worker", "env"))
    with pytest.raises(BridgeError):
        a.read("/workspace/file", output_bytes_cap=6)
    assert not a.audit.tail()[0]["ok"]


def test_missing_payload():
    with pytest.raises(BridgeError):
        cloud_env.EnvService(Mock(unary=Mock(return_value={}))).read_file("env", "/file")


def test_truncated_plain(tmp_path, monkeypatch, capsys):
    obj = Mock()
    obj.read.return_value = dict(truncated=True, encoding="utf-8", text="prefix")
    monkeypatch.setattr(env, "open_target", lambda *a, **kw: obj)
    args = cli._build_parser().parse_args(["env", "read", "--worker", "worker", "/workspace/test"])
    assert cli._run_env(args, NS(codex_home=tmp_path), None, None) == 2
    assert "--out" in capsys.readouterr().err


@pytest.mark.parametrize("code", [None, 5])
def test_exec_exit(tmp_path, monkeypatch, capsys, code):
    asb = Mock()
    asb.unary.return_value = dict(exit_code=code, stdout="output")
    obj = env.EnvAccess(tmp_path, asb, env.Target("worker", "env"))
    monkeypatch.setattr(env, "open_target", lambda *a, **kw: obj)
    monkeypatch.setattr("dot_bridge.agents.require_inputs_ready", lambda _: None)
    args = cli._build_parser().parse_args(["env", "exec", "--worker", "demo", "--json", "--", "echo", "OK"])
    assert cli._run_env(args, NS(codex_home=tmp_path), None, None) == (code or 1)
    assert json.loads(capsys.readouterr().out)["status"] in ("failed", "unknown")
    row = obj.audit.tail()[0]
    assert row["rpc_ok"] and not row["ok"]


def test_pc_inventory(tmp_path):
    backend = Mock()
    row = dict(kind="user", environment_id="pc", status="connected")
    backend.list_computers.return_value = dict(items=[row], has_more=True)
    with pytest.raises(BridgeError):
        cloud_env.computer_environment(backend, "user")
    assert not env.executor_preflight(tmp_path, backend, Mock(), target="pc")["ready"]
    row["environmentId"] = row.pop("environment_id")
    backend.list_computers.return_value = dict(items=[row])
    assert cloud_env.computer_environment(backend, "user") == "pc"


def test_orphan_slot(manager):
    worker = "env-" + "c" * 32
    slot = env.ContainerLock.compute(env.compute_root(manager.home, manager.asb), g7.SCOPED)
    slot.acquire(client="env", session=worker, worker=worker)
    r = manager.gc()
    assert r["pending"] and "profile" in r["recovery"]
    assert slot.owns(worker)


def test_intent_precedes_slot(manager, monkeypatch):
    orig = env.ContainerLock.acquire

    def claim(slot, **kwargs):
        assert kwargs["worker"] in manager.records()
        return orig(slot, **kwargs)

    monkeypatch.setattr(env.ContainerLock, "acquire", claim)
    update(manager)


@pytest.mark.parametrize("transferable", [True, False])
def test_owner_recovery(tmp_path, transferable):
    asb = Compute()
    first = env.Environments(tmp_path, FakeBackend(), asb)
    other = env.Environments(tmp_path, FakeBackend(), asb)
    worker = first.start(draft=True, owner="first", transferable=transferable)["worker"]
    with pytest.raises(BridgeError, match="owner lock is held.*env_stop in the original session"):
        other.stop(worker, recover=True)
    if transferable:
        with pytest.raises(BridgeError, match="owner lock is held.*env_stop in the original session"):
            other.adopt(worker, "second")
    first.release_owner()
    asb.stopped.add("draft-live")
    assert other.stop(worker, recover=True)["lifecycle"]["state"] == "released"
    assert not asb.discards


def test_transition_busy(tmp_path):
    m = env.Environments(tmp_path, FakeBackend(), Compute())
    worker = m.start(draft=True, transferable=True)["worker"]
    with m._operation(worker), pytest.raises(BridgeError, match="transition"):
        m.adopt(worker, "second")


def test_lost_begin_gc(manager):
    manager.asb.lost = "begin"
    with pytest.raises((BridgeError, OSError)):
        update(manager)
    manager.asb.phase = "deleted"
    manager.asb.lost = None
    assert manager.gc()["pending"] and not manager.asb.archived
    assert update(manager)[0]["published"]
    assert len(set(manager.asb.keys)) == 1


def test_manual_draft(manager):
    manager.asb.configs[0].update(start_skill="old", draft=dict(revision=7, base_version_id="manual"))
    with pytest.raises(BridgeError, match="existing"):
        update(manager, wait=False)
    assert "UpdateConfigDraft" not in manager.asb.names()


def test_offline_policy(tmp_path):
    cfg = ready_config(name=cloud.OFFLINE_CONFIG_NAME, network_policy={"disabled": False})
    with pytest.raises(BridgeError):
        cloud.resolve_offline(FakeAsb([cfg]), tmp_path, use_cache=False)


def test_malformed_values():
    assert not cloud.verify(
        ready_config(secrets={"extra": []}, runtime_requirements={"values": "bad"}), cloud.build_spec()
    )["ok"]


def test_nested_page(manager):
    manager.asb.unary = lambda *a, **kw: dict(data=dict(values=[manager.asb.configs[0]], has_more=True))
    assert cloud.config_readiness(manager.asb, manager.home)["offline"] is None


def test_preflight_stale(manager):
    cloud._snapshot_pending(manager.home).unlink()
    manager.asb.configs[0]["start_skill"] = "old"
    result = env.executor_preflight(manager.home, manager.backend, manager.asb)
    assert not result["ready"] and result["next_call"] == "dot_bridge configuration update"


@pytest.mark.parametrize("failure", ["approval_conflict", "approval_failed"])
def test_publication_exit(manager, failure):
    cloud._snapshot_pending(manager.home).write_text(json.dumps({failure: True}))
    result = env.executor_preflight(manager.home, manager.backend, manager.asb)
    assert result["next_call"] is None and "support" in result["suggested_action"]


def test_stale_setup(manager, monkeypatch):
    home = manager.home
    cloud._snapshot_pending(home).unlink()
    manager.asb.configs[0]["start_skill"] = "old"
    manager.asb.configs.append(ready_config(name=cloud.OFFLINE_CONFIG_NAME, network_policy={"disabled": {}}))
    monkeypatch.setattr("dot_bridge.asb.AsbClient", lambda *a: nullcontext(manager.asb))
    monkeypatch.setattr("dot_bridge.auth.load_auth_file", lambda *a: NS(account_id="fixture"))
    monkeypatch.setattr("dot_bridge.auth.AuthManager", Mock())
    with pytest.raises(BridgeError):
        install_mcp._account_setup(home, None, True, background=True, catalog_pending=False)
    assert not json.loads((home / ".dot_bridge/setup-cloud.json").read_text())["ready"]


def test_account_mismatch(manager):
    manager.asb.delete_after_archive = False
    update(manager)
    worker, row = next(iter(manager.records().items()))
    manager._store(worker, {**row, "account": "other"})
    result = manager.gc()["cleanup"][worker]
    assert result["next_call"] is None and "original account" in result["recovery"]


@pytest.mark.parametrize("timeout", ["nan", "inf", "0", "-1"])
def test_deadline(timeout):
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args(["configuration", "build", "--timeout", timeout])


def test_build_no_wait(manager):
    with pytest.raises(BridgeError, match="no-wait"):
        cloud.cloudenv_command(manager.asb, manager.home, "build", wait=False)
    assert not manager.asb.count


def test_resume_no_wait(manager):
    manager.asb.lost = "poll"
    with pytest.raises((BridgeError, OSError)):
        update(manager)
    manager.asb.lost = None
    with pytest.raises(BridgeError, match="no-wait"):
        update(manager, wait=False)


def test_override(tmp_path):
    with pytest.raises(BridgeError) as failure:
        cloud.resolve_offline(FakeAsb([]), tmp_path, environ={cloud.OFFLINE_ENV_OVERRIDE: "broken"}, use_cache=False)
    assert cloud.OFFLINE_ENV_OVERRIDE in str(failure.value) and "offline create" not in str(failure.value)


def test_reap_unknown(tmp_path):
    api = Mock()
    api.tagged_devices.return_value = [dict(nodeId="foreign", hostname="other")]
    workers = tailnet_worker.TailnetWorkers(
        tmp_path,
        Compute(),
        NS(tag="test", tailscale_cli=None, credentials=lambda: (None, None)),
        api_factory=lambda _: api,
    )
    result = workers.reap(dry_run=True)
    assert not result["deleted"] and result["unknown"] and result["status"] == "partial"


WORKER = Path(__file__).parents[1] / "cloud_worker"


def test_no_global_prune():
    assert "docker system prune" not in (WORKER / "skills/cloud-worker-ops/SKILL.md").read_text()


def test_guides():
    for name in ("install.sh", "userland.sh"):
        assert "grep -q 'dot-bridge cloud worker'" not in (WORKER / name).read_text()
    assert "instructions_path" in (WORKER / "start-skill.md").read_text()


def test_capture_guide():
    from dot_bridge import reference

    assert "736 KiB" in reference.COMPUTE


@pytest.mark.parametrize("change", ["online", "shared", "unchanged"])
def test_reap_recheck(tmp_path, change):
    tw = tailnet_worker
    old = "2025-01-01T00:00:00Z"
    dev = dict(nodeId="node", hostname="host", tags=["test"], created=old, lastSeen=old, connectedToControl=False)
    api = Mock()
    api.tagged_devices.side_effect = [[dev], [dict(dev, connectedToControl=change == "online")]]
    api.delete_device.return_value = 204
    api.device_status.return_value = 404
    asb = Compute()
    workers = tw.TailnetWorkers(
        tmp_path, asb, NS(tag="test", tailscale_cli=None, credentials=lambda: (None, None)), api_factory=lambda _: api
    )
    row = dict(
        status="archived", tailnet=dict(status="joined", tag="test", node_sha=tw.sha("node"), host_sha=tw.sha("host"))
    )
    workers.registry.load = Mock(return_value={"worker": row})
    if change == "shared":
        env.ContainerLock.compute(env.compute_root(tmp_path, asb)).acquire(
            client="env", session="other", worker="other"
        )
    result = workers.reap()
    assert result["deleted"] == int(change == "unchanged")
    assert api.delete_device.call_count == int(change == "unchanged")


def test_guide_collision(tmp_path, monkeypatch, capsys):
    import sys

    script = (WORKER / "userland.sh").read_text().split("agents_md() {")[1].split("<<'PY'\n")[1].split("\nPY\n")[0]
    workspace = tmp_path / "work"
    workspace.mkdir()
    guides = [workspace / "AGENTS.md", workspace / "AGENTS.dot-bridge.md"]
    for guide in guides:
        guide.write_text("About the dot-bridge cloud worker")
    monkeypatch.setattr(sys, "argv", ["-", str(WORKER / "AGENTS.md"), str(tmp_path)])
    exec(script.replace('pathlib.Path("/workspace")', f"pathlib.Path({str(workspace)!r})"), {})
    assert all(guide.read_text() == "About the dot-bridge cloud worker" for guide in guides)
    assert Path(capsys.readouterr().out.strip()).read_bytes() == (WORKER / "AGENTS.md").read_bytes()


def test_setup_cache(manager, monkeypatch):
    import hashlib

    home = manager.home
    cloud._snapshot_pending(home).unlink()
    monkeypatch.setattr("dot_bridge.auth.load_auth_file", lambda *a: NS(account_id="fixture"))
    stamp = home / ".dot_bridge/setup-cloud.json"

    def preview():
        return install_mcp._account_setup(home, None, True, background=False, catalog_pending=False, preview=True)

    cached = dict(account=hashlib.sha256(b"fixture").hexdigest(), ready=True, fingerprint="old")
    stamp.write_text(json.dumps(cached))
    assert preview()
    cached["fingerprint"] = cloud.build_spec().fingerprint
    stamp.write_text(json.dumps(cached))
    assert not preview()
    manager.asb.delete_after_archive = False
    cloud._snapshot_pending(home).touch()
    update(manager)
    assert preview()


def test_deadline_caps_bootstrap(manager):
    update(manager, timeout_s=30)
    assert 0 < cloud.bootstrap.call_args.kwargs["timeout_s"] <= 30


def test_recover_running_fork(tmp_path, monkeypatch):
    monkeypatch.setenv(cloud.ENV_OVERRIDE, "base")
    asb = Compute()
    manager = env.Environments(tmp_path, FakeBackend(), asb)
    worker = manager.start(owner="http")["worker"]
    manager.release_owner()
    tid = manager.records()[worker]["thread_id"]
    asb.container_of[tid] = "different"
    with pytest.raises(BridgeError):
        manager.stop(worker, recover=True)
    assert manager.slot.owns(worker)
    asb.container_of[tid] = "env-live"
    assert manager.stop(worker, recover=True)["lifecycle"]["state"] == "released"


def test_onboarding_attachment_conflict(manager):
    manager.asb.read_thread = lambda tid: dict(
        thread=dict(id=tid, environments=[{"environment_id": "other"}]), archived=False
    )
    with pytest.raises(BridgeError):
        update(manager)
    assert not manager.asb.archived and not manager.asb.keys


def test_approval_receipt_conflict(manager):
    manager.asb.configs[0]["start_skill"] = "old"
    original = manager.asb.unary

    def rpc(method, *a, **kw):
        result = original(method, *a, **kw)
        if method.endswith("UpdateConfigDraft"):
            result["config"]["draft"]["start_skill"] = "unrelated"
        return result

    manager.asb.unary = rpc
    with pytest.raises(BridgeError):
        update(manager, wait=False)
    assert "ApproveConfigDraft" not in manager.asb.names()


def test_running_orphan_draft(tmp_path):
    asb = Compute()
    manager = env.Environments(tmp_path, FakeBackend(), asb)
    worker = manager.start(draft=True, owner="http")["worker"]
    manager.release_owner()
    row = manager.records()[worker]
    with pytest.raises(BridgeError):
        manager.stop(worker, recover=True)
    assert not asb.discards
    original = asb.unary

    def rpc(method, *args, **kw):
        reply = original(method, *args, **kw)
        if method.endswith("ReadOnboardingDraft"):
            reply["config"].update(
                id=row["environment_config_id"],
                environment_id=row["environment_id"],
                share_settings=cloud.SHARE_PRIVATE,
                is_owner=True,
            )
            reply["config"]["draft"]["id"] = row["draft_id"]
        return reply

    asb.unary = rpc
    assert manager.stop(worker, recover=True)["lifecycle"]["state"] == "released"
    assert asb.discards == [row["draft_id"]]


def test_deleted_partial(tmp_path):
    asb = Compute()
    manager = env.Environments(tmp_path, FakeBackend(), asb)
    worker = manager.start(draft=True, owner="http")["worker"]
    manager.release_owner()
    asb.unary = lambda *a, **kw: dict(data=dict(has_more=True, values=[dict(observations=dict(phase="deleted"))]))
    with pytest.raises(BridgeError):
        manager.stop(worker, recover=True)
    assert worker in manager.records()


def test_legacy_missing_receipt(manager):
    marker = cloud._snapshot_pending(manager.home)
    marker.write_text(json.dumps(dict(generation="old", worker="env-" + "b" * 32)))
    for result in (
        env.executor_preflight(manager.home, manager.backend, manager.asb),
        cloud.cloudenv_command(manager.asb, manager.home, "verify")[0],
    ):
        assert result["next_call"] is None and "support" in result["suggested_action"]


def test_unrelated_pending(manager, monkeypatch):
    monkeypatch.setenv(cloud.ENV_OVERRIDE, "absent")
    result = env.executor_preflight(manager.home, manager.backend, manager.asb)
    assert not result["ready"] and result["next_call"] is None
    assert cloud.ENV_OVERRIDE in result["suggested_action"]


def test_setup_cleanup_pending(manager, monkeypatch):
    home = manager.home
    manager.asb.delete_after_archive = False
    update(manager)
    manager.asb.configs.append(ready_config(name=cloud.OFFLINE_CONFIG_NAME, network_policy={"disabled": {}}))
    monkeypatch.setattr("dot_bridge.asb.AsbClient", lambda *a: nullcontext(manager.asb))
    with pytest.raises(BridgeError, match="cleanup"):
        install_mcp._prepare_cloud(home, None)


def test_zero_file(tmp_path):
    asb = Mock()
    asb.unary.side_effect = [dict(exit_code=0, stdout="0"), dict(data_base64="")]
    result = env.EnvAccess(tmp_path, asb, env.Target("worker", "env")).read("/file")
    assert not result["truncated"] and result["text"] == ""


def test_no_partial_history(manager):
    cfg = manager.asb.configs[0]
    manager.asb.unary = lambda *a, **kw: dict(data=dict(values=[cfg], hasMore=False), next_cursor="more")
    assert cloud.config_readiness(manager.asb, manager.home)["managed"] is None


def test_timeout_covers_poll(monkeypatch):
    elapsed = [0]
    service = Mock()
    service.execute.side_effect = [dict(exit_code=0, stdout="STATE=started"), dict(exit_code=0, stdout="RC=")]
    monkeypatch.setattr(cloud_env, "EnvService", lambda _: service)
    with pytest.raises(BridgeError, match="Timed out"):
        cloud.bootstrap(
            None,
            "env",
            install_script="script",
            timeout_s=2,
            clock=lambda: elapsed[0],
            sleep=lambda s: elapsed.__setitem__(0, elapsed[0] + s),
        )
    assert elapsed[0] == 2
