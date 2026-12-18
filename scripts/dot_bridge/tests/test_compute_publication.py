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

NAME = cwe.COMPUTE_CONFIG_NAME
NAMED = f'--config-name "{NAME}"'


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
    assert NAMED in report["recovery"] and report["next_call"] == f"dot_bridge cloudenv update {NAMED}"
    shared = env.cleanup_report(approval_row(cwe.CONFIG_NAME), "env-" + "a" * 32)
    assert shared["next_call"] == "dot_bridge cloudenv update"  # the released shared path is unchanged


def update_suggestions():
    """Every literal update suggestion the publication code can emit."""
    text = (Path(cwe.__file__)).read_text(encoding="utf-8") + Path(env.__file__).read_text(encoding="utf-8")
    found = set(re.findall(r'"([^"\n]*cloudenv update[^"\n]*)"', text))
    assert len(found) >= 10
    return sorted(found)


@pytest.mark.parametrize("message", update_suggestions())
def test_every_update_suggestion_is_named_for_a_compute_publication(message):
    named = cwe.name_update_calls(message, NAME)
    for call in re.findall(r"cloudenv update[^.`]*", named):
        assert call.startswith(f"cloudenv update {NAMED}"), named
    assert cwe.name_update_calls(message, cwe.CONFIG_NAME) == message


def test_compute_publication_errors_and_reports_name_compute(tmp_path, monkeypatch):
    failure = cwe.CloudEnvConfigError(
        "Snapshot bookkeeping is incomplete. Run dot_bridge cloudenv update.",
        details={"cleanup": {"next_call": "dot_bridge cloudenv update", "recovery": "Retry cloudenv update."}},
    )
    monkeypatch.setattr(cwe, "_create_compute", Mock(side_effect=failure))
    with pytest.raises(BridgeError) as caught:
        cwe.cloudenv_command(Mock(), tmp_path, "update", config_name=NAME)
    blob = json.dumps([str(caught.value), caught.value.details])
    assert blob.count("cloudenv update") == blob.count(f"cloudenv update {NAMED}".replace('"', '\\"')) == 3
    argv = ["dot_bridge", "--codex-home", "x", "cloudenv", "update", "--if-release", "d"]
    monkeypatch.setattr(
        cwe, "_create_compute", Mock(return_value={"next_call": "dot_bridge cloudenv update", "next_argv": argv})
    )
    out, _ = cwe.cloudenv_command(Mock(), tmp_path, "update", config_name=NAME)
    assert out["next_call"] == f"dot_bridge cloudenv update {NAMED}"
    assert out["next_argv"][3:7] == ["cloudenv", "update", "--config-name", NAME]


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
