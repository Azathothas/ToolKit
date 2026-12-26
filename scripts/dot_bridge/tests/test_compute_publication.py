"""compute's own publication: recovery advice, the timer and the bake use compute's configuration and journal."""

import json
import re
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from test_w3_c import Compute, FakeBackend

from dot_bridge import cloud_worker_env as cwe
from dot_bridge import env_access as env
from dot_bridge.errors import BridgeError
from dot_bridge.install_mcp import launcher_command

NAME = cwe.COMPUTE_CONFIG_NAME
NAMED = f'--compute-configuration "{NAME}"'


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")


@pytest.fixture
def manager(tmp_path):
    return env.Environments(tmp_path, FakeBackend(), Compute())


def approval_row(name):
    return {"approval": {"operation": "op"}, "config_name": name, "last_phase": "deleted", "mode": "snapshot"}


# --- Major 1: no recovery or retry message for a compute publication suggests the shared update -------------


def test_interrupted_compute_approval_advice_names_compute():
    report = env.cleanup_report(approval_row(NAME), "env-" + "a" * 32)
    assert NAMED in report["recovery"] and report["next_call"] == f"dot_bridge configuration update {NAMED}"
    shared = env.cleanup_report(approval_row(cwe.CONFIG_NAME), "env-" + "a" * 32)
    assert shared["next_call"] == "dot_bridge configuration update"  # the released shared path is unchanged


def update_suggestions():
    """Every literal update suggestion the publication code can emit."""
    text = (Path(cwe.__file__)).read_text(encoding="utf-8") + Path(env.__file__).read_text(encoding="utf-8")
    found = set(re.findall(r'"([^"\n]*configuration update[^"\n]*)"', text))
    assert len(found) >= 10
    return sorted(found)


@pytest.mark.parametrize("message", update_suggestions())
def test_every_update_suggestion_is_named_for_a_compute_publication(message):
    named = cwe.name_update_calls(message, NAME)
    for call in re.findall(r"configuration update[^.`]*", named):
        assert call.startswith(f"configuration update {NAMED}"), named
    assert cwe.name_update_calls(message, cwe.CONFIG_NAME) == message


def test_compute_publication_errors_and_reports_name_compute(tmp_path, monkeypatch):
    failure = cwe.CloudEnvConfigError(
        "Snapshot bookkeeping is incomplete. Run dot_bridge configuration update.",
        details={
            "cleanup": {"next_call": "dot_bridge configuration update", "recovery": "Retry configuration update."}
        },
    )
    monkeypatch.setattr(cwe, "_create_compute", Mock(side_effect=failure))
    with pytest.raises(BridgeError) as caught:
        cwe.cloudenv_command(Mock(), tmp_path, "update", config_name=NAME)
    from dot_bridge.owned_compute import _display_command

    def command(verb):
        return _display_command(
            [launcher_command(), "--codex-home", str(tmp_path), "configuration", verb, "--compute-configuration", NAME]
        )["action"]

    assert command("update") in str(caught.value)
    assert command("update") in caught.value.details["cleanup"]["recovery"]
    assert caught.value.details["cleanup"]["next_call"] == command("update")
    # The message names the update command, and the general advice points there.
    assert caught.value.recovery.startswith("Run the command in the message")
    assert command("verify") in caught.value.recovery
    argv = [launcher_command(), "--codex-home", "x", "configuration", "update", "--if-release", "d"]
    monkeypatch.setattr(
        cwe, "_create_compute", Mock(return_value={"next_call": "dot_bridge configuration update", "next_argv": argv})
    )
    out, _ = cwe.cloudenv_command(Mock(), tmp_path, "update", config_name=NAME)
    assert out["next_call"] == command("update")
    assert out["next_argv"][3:7] == ["configuration", "update", "--compute-configuration", NAME]


def test_stopping_an_unreconciled_compute_snapshot_names_compute():
    # _stop raises cleanup_report(row)["recovery"] for an approval still in flight.
    assert NAMED in env.cleanup_report(approval_row(NAME))["recovery"]


# --- Major 1: the timer rechecks compute's own journal, never the shared one for it ----------------------------


def journal(home, name=NAME):
    path = cwe._snapshot_pending(home, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"name": name, "config": "asenvcfg_compute", "generation": "g1", "account": "acct", "fingerprint": "f"}
    path.write_text(json.dumps(record))
    return path, record


def test_compute_journals_accept_only_matching_compute_records(tmp_path):
    path, record = journal(tmp_path)
    (tmp_path / ".dot_bridge" / "cloud-snapshot.0000000000000000.pending").write_text(json.dumps(record))
    stray = cwe._snapshot_pending(tmp_path, "dot-bridge compute 2")
    stray.write_text(json.dumps({**record, "name": cwe.CONFIG_NAME}))
    assert list(cwe.compute_journals(tmp_path)) == [(NAME, path, record)]


def test_timer_rechecks_an_interrupted_compute_publication(manager, monkeypatch):
    _, record = journal(manager.home)
    calls = []
    monkeypatch.setattr(manager, "_recheck", lambda scope, key, expected, **kw: calls.append((scope, key, expected)))
    for task in env.ManagedRecovery(manager, Event()).tick():
        task.join(4)
    assert ("snapshot", NAME, record) in calls
    assert not any(scope == "snapshot" and key == "" for scope, key, _ in calls)
    assert not cwe._snapshot_pending(manager.home).exists()


def test_recheck_resumes_from_the_scoped_journal(manager, monkeypatch):
    path, record = journal(manager.home)
    seen = {}
    monkeypatch.setattr("dot_bridge.container_lock.compute_root", lambda home, asb: home / "acct")
    monkeypatch.setattr(
        cwe,
        "_resume_snapshot",
        lambda service, pending, config, budget, observe: (
            seen.update(pending=pending, config=config, observe=observe) or {"ok": True}
        ),
    )
    assert manager._recheck("snapshot", NAME, record) is True
    assert seen == {"pending": path, "config": "asenvcfg_compute", "observe": True}
    refs = {env._recovery_ref(s, k, r) for s, k, r in manager._recovery_targets() if s == "snapshot"}
    assert env._recovery_ref("snapshot", NAME, record) in refs  # named verify's advertised ref resolves


# --- Item 5: regressions for the live fixes 620bfae (scoped journal in the bake) and cb05a9a (retry) ---------


def test_compute_bake_uses_its_scoped_journal_end_to_end(tmp_path, monkeypatch):
    from test_fix22_g7 import snapshot as shared_snapshot

    manager = shared_snapshot.__wrapped__(tmp_path, monkeypatch) if hasattr(shared_snapshot, "__wrapped__") else None
    if manager is None:
        pytest.skip("snapshot harness unavailable")
    asb = manager.asb
    shared = cwe._snapshot_pending(manager.home)
    before = shared.read_bytes()
    asb.configs[0].update(name=NAME)  # content current, snapshot not yet published for compute: a bake
    out, code = cwe.cloudenv_command(asb, manager.home, "update", config_name=NAME)
    assert not code and out.get("published"), out
    assert shared.read_bytes() == before  # the shared journal is never read or written for compute
    assert not cwe._snapshot_pending(manager.home, NAME).exists()  # compute's journal completed and cleared


def test_live_proof_retries_a_transient_service_error(monkeypatch):
    from types import SimpleNamespace

    from dot_bridge import compute_admission as admission
    from dot_bridge import compute_lifecycle, compute_portal, compute_session
    from dot_bridge.errors import AsbRpcError

    monkeypatch.setattr("dot_bridge.asb.backoff", lambda attempt, retry_after=None: 0.01)
    flaky = Mock(side_effect=[AsbRpcError("busy", rpc_code="UNAVAILABLE", status_code=503), None])
    monkeypatch.setattr(admission, "proof", flaky)
    monkeypatch.setattr("dot_bridge.cloud_worker_env.guest_manifest", Mock())
    monkeypatch.setattr(compute_portal, "host_key_pin", Mock(return_value="pin"))
    monkeypatch.setattr(compute_session, "identity", lambda *a, **k: {"boot_id": "b"})
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", Mock(return_value=123.0))
    manager = SimpleNamespace(service=Mock(), asb=Mock())
    row = {"environment_id": "e", "compute": {"publication": {"manifest": "1" * 64}, "portal_host_key": "pin"}}
    assert admission.live_proof(manager, "env-" + "a" * 32, row) == ({"boot_id": "b"}, 123.0)
    assert flaky.call_count == 2  # one transient failure, retried, then success


def test_one_driven_iteration_of_the_compute_timer(tmp_path, monkeypatch):
    from contextlib import nullcontext

    from test_compute_draft import HANDLE, lease
    from test_compute_routes import admitted_row

    from dot_bridge import compute_draft, compute_maintenance

    machine = lease.__wrapped__(tmp_path, monkeypatch)
    row = admitted_row(machine)
    rows = [{HANDLE: row}, {}]
    manager = machine.m
    monkeypatch.setattr(manager, "records", lambda errors=None: rows.pop(0) if rows else {})
    monkeypatch.setattr(compute_draft, "proof", Mock(side_effect=BridgeError("ownership refused")))
    monkeypatch.setattr(compute_maintenance, "AuthManager", lambda home: None)
    monkeypatch.setattr("dot_bridge.backend.DotsBackendClient", lambda auth: nullcontext())
    monkeypatch.setattr("dot_bridge.asb.AsbClient", lambda auth: nullcontext())
    monkeypatch.setattr(compute_maintenance, "Environments", lambda *a: manager)
    monkeypatch.setattr(compute_maintenance.time, "sleep", lambda s: None)
    compute_maintenance.run(manager.home)
    assert manager.record(HANDLE)["compute"]["admission_revision"] == 1


def test_final_journal_unlink_can_resume_without_another_approval(tmp_path, monkeypatch):
    from test_fix22_g7 import snapshot

    manager = snapshot.__wrapped__(tmp_path, monkeypatch)
    manager.asb.configs[0].update(name=NAME)
    shared = cwe._snapshot_pending(manager.home)
    before = shared.read_bytes()
    scoped = cwe._snapshot_pending(manager.home, NAME)
    unlink = Path.unlink

    def interrupted(path, *args, **kwargs):
        if path == scoped:
            raise PermissionError("interrupted final unlink")
        return unlink(path, *args, **kwargs)

    def run(verb):
        return cwe.cloudenv_command(manager.asb, manager.home, verb, config_name=NAME)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "unlink", interrupted)
        for verb in ("update", "verify", "update"):
            report, code = run(verb)
            assert code == 1 and report["publication_pending"]
            assert "update" in report["next_argv"]
    assert run("update")[1] == 0
    assert run("verify")[1] == 0
    assert len(manager.asb.keys) == 1 and shared.read_bytes() == before and not scoped.exists()


def test_numbered_compute_conflict_scopes_verify_advice(tmp_path, monkeypatch):
    from dot_bridge.owned_compute import _display_command

    name = NAME + " 2"
    exc = cwe.CloudEnvConfigError("Pending snapshot changed. Check dot_bridge configuration verify.")
    monkeypatch.setattr(cwe, "_create_compute", Mock(side_effect=exc))
    with pytest.raises(cwe.CloudEnvConfigError) as caught:
        cwe.cloudenv_command(Mock(), tmp_path, "update", config_name=name)
    command = _display_command(
        [launcher_command(), "--codex-home", str(tmp_path), "configuration", "verify", "--compute-configuration", name]
    )
    assert command["action"] in str(caught.value) and command["action"] in caught.value.recovery


def test_published_predecessor_keeps_fast_path(tmp_path, monkeypatch):
    from test_fix22_g7 import snapshot

    manager = snapshot.__wrapped__(tmp_path, monkeypatch)
    manager.asb.configs[0].update(name=NAME)

    def run(verb):
        return cwe.cloudenv_command(manager.asb, manager.home, verb, config_name=NAME)

    assert run("update")[1] == 0
    pending = cwe._snapshot_pending(manager.home, NAME)
    predecessor = json.dumps({"config": "asenvcfg_previous", "name": NAME})
    pending.write_text(predecessor)
    assert run("verify")[1] == run("update")[1] == 0
    assert pending.read_text() == predecessor and len(manager.asb.keys) == 1


def test_bound_journal_stays_pending_during_relocation(tmp_path, monkeypatch):
    scoped, record = journal(tmp_path)
    legacy = cwe._snapshot_pending(tmp_path)
    scoped.rename(legacy)
    read_record = cwe._pending_record

    def read(path):
        if path == legacy and legacy.exists():
            legacy.rename(scoped)
        return read_record(path)

    monkeypatch.setattr(cwe, "_pending_record", read)
    path, pending, blocked = cwe.publication_journal(tmp_path, NAME, record["config"])
    assert blocked and path == scoped and pending == record


def test_already_named_cleanup_includes_profile(tmp_path):
    from dot_bridge.owned_compute import _display_command

    name = NAME + " 2"
    report = env.cleanup_report(approval_row(name))
    formatted = cwe.name_update_calls(report, name, tmp_path)
    argv = [
        launcher_command(),
        "--codex-home",
        str(tmp_path),
        "configuration",
        "update",
        "--compute-configuration",
        name,
    ]
    assert formatted["next_call"] == _display_command(argv)["action"]
    assert formatted["next_call"] in formatted["recovery"]
    assert env.cleanup_report(approval_row(name), home=tmp_path) == formatted
