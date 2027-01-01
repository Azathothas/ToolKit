import hashlib
import io
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import compute_checkpoint as checkpoint
from dot_bridge import compute_checkpoint_guest as guest
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import env_access
from dot_bridge.install_mcp import launcher_command

OTHER = "env-" + "b" * 32


def spec(row, seconds):
    """A ReadEnvironmentSpec reply whose install script is the lease's published recipe."""
    from test_cloud_worker_env import ready_config

    sample = json.loads((Path(__file__).parent / "fixtures/compute-draft.json").read_text())
    script = ready_config(**sample["config"])["install_script"]
    assert hashlib.sha256(script.encode()).hexdigest() == row["compute"]["publication"]["recipe"]
    return {"spec": {"leaseExpiresAt": {"seconds": str(seconds)}, "installScript": script}}


def test_status_with_broken_neighbor(lease, monkeypatch):  # noqa: F811
    row = lease.row
    row.update(create_at=1_000)
    row["compute"]["ttl_seconds"] = 7200
    reply = spec(row, 6400)
    lease.m._store(HANDLE, row)
    data = json.loads(lease.m.path.read_text())
    data[OTHER] = None
    lease.m.path.write_text(json.dumps(data))
    before = lease.m.path.read_bytes()
    lease.m.asb.unary.return_value = reply
    monkeypatch.setattr(lifecycle.time, "time", lambda: 1_080)
    result, code = lifecycle.command(lease.m, "status", HANDLE)
    assert code == 1 and result["state"] == "degraded"
    assert result["short_grant"] and result["remaining_seconds"] == 5320
    assert result["ssh_argv"] is None and result["next_argv"][-2:] == ["checkpoint", HANDLE]
    assert lease.m.path.read_bytes() == before


def test_live_grant_unconfirmed(lease):  # noqa: F811
    lease.m.asb.unary.return_value = {"spec": {"environment_id": "replacement", "lease_expires_at": "tomorrow"}}
    result, code = lifecycle.command(lease.m, "status", HANDLE)
    assert code == 1 and result["remaining_seconds"] is None and result["service_expires_at"] is None


@pytest.mark.parametrize("value", ["2026-01-02", True, {"seconds": True}, {"seconds": 1, "nanos": -1}, None])
def test_invalid_deadline(value):
    with pytest.raises(lifecycle.BridgeError):
        lifecycle.timestamp(value)


def test_neighbor_only_reap_and_absent_retry(lease):  # noqa: F811
    lease.row["state"] = "cleanup_pending"
    lease.m._store(HANDLE, lease.row)
    lease.m._store(OTHER, {"mode": "fork", "state": "cleanup_pending"})
    lease.m._wait = Mock(return_value={"phase": "deleted"})
    for dry_run in (True, False, False):
        result, code = lifecycle.command(lease.m, "reap", HANDLE, dry_run=dry_run)
        assert code == 0
        assert result["reason"] in ("would_recheck", "lease_reconciled", "no_active_record")
    discarded = [c for c in lease.service._call.call_args_list if c.args[0] == "DISCARD_ONBOARDING"]
    assert len(discarded) == 1 and lease.m.record(OTHER)["state"] == "cleanup_pending"


def test_foreign_reap(lease):  # noqa: F811
    lease.m._store(OTHER, {"mode": "draft", "state": "cleanup_pending"})
    result, code = lifecycle.command(lease.m, "reap", OTHER)
    assert code == 1 and result["state"] == "refused"
    lease.service._call.assert_not_called()


def zip_bytes(name="outputs/out", data=b"done"):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as out:
        out.writestr(name, data)
    return stream.getvalue()


def collection(fixture, payload):
    receipt = {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(), "files": 1}

    def execute(env, argv, **kw):
        if argv[:2] == ["sh", "-c"] and "HOME" in argv[2]:
            return {"exit_code": 0, "stdout": "/home/user"}
        if argv[:2] == ["python3", "-I"]:
            # Staging is in the lease's own directory, named by the handle (never /tmp or platform state).
            assert argv[-1] == HANDLE
        return {"exit_code": 0, "stdout": json.dumps(receipt)}

    fixture.m.service.execute.side_effect = execute
    fixture.m.service.read_file.return_value = payload
    reader = fixture.m.service.read_file

    def read(env, path):
        assert path.startswith(f"/home/user/.local/state/dot-bridge-cloud-worker/leases/{HANDLE}/checkpoint-")
        return reader.return_value  # tests replace return_value to simulate a corrupt copy

    reader.side_effect = read


def test_checkpoint_then_failed_final_copy_and_scoped_retry(lease):  # noqa: F811
    original = zip_bytes()
    collection(lease, original)
    observed, code = lifecycle.command(lease.m, "checkpoint", HANDLE)
    assert code == 0, observed
    path = Path(observed["checkpoint"]["path"])
    assert path.read_bytes() == original
    lease.m.service.read_file.return_value = original[:-1]
    rejected, code = lifecycle.command(lease.m, "down", HANDLE)
    assert code == 1 and rejected["next_argv"][-2:] == ["reap", HANDLE]
    assert lease.m.record(HANDLE)["state"] == "cleanup_pending"
    assert path.read_bytes() == original
    assert all(c.args[0] != "DISCARD_ONBOARDING" for c in lease.service._call.call_args_list)
    lease.m.service.read_file.return_value = original
    lease.m._wait = Mock(return_value={"phase": "deleted"})
    retired, code = lifecycle.command(lease.m, "reap", HANDLE)
    assert code == 0 and retired["state"] == "released"
    assert Path(retired["checkpoint"]["path"]).read_bytes() == original
    assert lease.m.record(HANDLE) is None and path.read_bytes() == original
    lease.m.service.status.return_value = {"phase": "deleted", "status": "offline"}  # It is asked once more.
    assert lifecycle.command(lease.m, "down", HANDLE)[0]["reason"] == "no_active_record"


@pytest.mark.parametrize("name", ["../file", "outputs/CON", "outputs/A.", "elsewhere/x", "outputs/a\\b"])
def test_unsafe_archive(lease, name):  # noqa: F811
    collection(lease, zip_bytes(name.replace(chr(92), "_")).replace(b"outputs/a_b", name.encode()))
    report, code = lifecycle.command(lease.m, "checkpoint", HANDLE)
    assert code == 1 and report["checkpoint"] is None
    assert not list(lease.m.home.rglob("*.zip"))


@pytest.mark.skipif(sys.platform == "win32", reason="guest uses Linux directory descriptors")
def test_guest_collection(tmp_path):
    work = tmp_path / "workspace"
    outputs = work / "outputs"
    outputs.mkdir(parents=True)
    (outputs / "first").write_bytes(b"data")
    saved = tmp_path / "archive"
    result = guest.collect(work, saved, ["outputs"])
    data = (saved / "0").read_bytes()
    assert result["sha256"] == hashlib.sha256(data).hexdigest()
    checkpoint.verify_archive(io.BytesIO(data), ["outputs"], 1)
    (outputs / "other").symlink_to(outputs / "first")
    with pytest.raises(ValueError):
        guest.collect(work, tmp_path / "failed", ["outputs"])
    assert not (tmp_path / "failed").exists()


def test_public_cli_returns_one_json(tmp_path, monkeypatch, capsys):
    from dot_bridge import cli

    monkeypatch.setattr(cli, "resolve_profile", lambda **kwargs: SimpleNamespace(codex_home=tmp_path))
    monkeypatch.setattr(env_access.Environments, "record", lambda self, worker: None)
    for verb in ("status", "reap", "down", "checkpoint"):
        code = cli.main(["--codex-home", str(tmp_path), "compute", verb, HANDLE, "--json"])
        report = json.loads(capsys.readouterr().out)
        assert code == int(verb == "checkpoint")
        assert report["schema"] == "compute/1" and report["next_argv"][-1] == "list"


def test_maintenance_after_sleep_uses_same_lease(lease, monkeypatch):  # noqa: F811
    row = lease.row
    row.update(create_at=1_000)
    row["compute"].update(ttl_seconds=200, checkpoint_required=True)
    lease.m.asb.unary.return_value = spec(row, 2000)
    lease.m._store(HANDLE, row)
    collection(lease, zip_bytes())
    monkeypatch.setattr(lifecycle.time, "time", lambda: 1_040)
    assert not lifecycle.maintain(lease.m, HANDLE, row, now=1040)
    assert row["compute"]["timer"]["last_tick"] == 1040
    assert row["compute"]["checkpoint"]["verified_at"] == 1040
    # The requested 200 s are over, but the service still grants the machine: it stays.
    monkeypatch.setattr(lifecycle.time, "time", lambda: 1_300)
    kept, code = lifecycle.command(lease.m, "reap", HANDLE)
    assert code == 0 and kept["reason"] != "lease_reconciled" and lease.m.record(HANDLE)["state"] == "running"
    monkeypatch.setattr(lifecycle.time, "time", lambda: 2_000)
    dry, code = lifecycle.command(lease.m, "reap", HANDLE, dry_run=True)
    assert code == 0 and dry["reason"] == "would_recheck"
    assert lease.m.record(HANDLE)["state"] == "running"
    lease.m._wait = Mock(return_value={"phase": "deleted"})
    done, code = lifecycle.command(lease.m, "reap", None)
    assert code == 0 and done["results"][0]["reason"] == "lease_reconciled"
    assert lease.m.record(HANDLE) is None


def test_parser_failure_carries_recovery_argv(tmp_path, capsys):
    from dot_bridge import cli

    code = cli.main(["--codex-home", str(tmp_path), "compute", "status", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 2 and report["handle"] is None and report["schema"] == "compute/1"
    assert report["next_argv"] == [launcher_command(), "--codex-home", str(tmp_path.resolve()), "compute", "list"]


def test_lost_final_copy_blocks_retry_before_discard(lease, monkeypatch):  # noqa: F811
    original = zip_bytes()
    collection(lease, original)
    verified, code = lifecycle.command(lease.m, "checkpoint", HANDLE)
    assert code == 0
    row = lease.m.record(HANDLE)
    row["compute"]["final_copy"] = True
    row["state"] = "cleanup_pending"
    lease.m._store(HANDLE, row)
    assert checkpoint.verified_final_copy(lease.m, HANDLE, row)
    Path(verified["checkpoint"]["path"]).write_bytes(b"changed")
    lease.m.service.read_file.return_value = original[:-1]
    held, code = lifecycle.command(lease.m, "reap", HANDLE)
    assert code == 1 and held["next_argv"][-2:] == ["reap", HANDLE]
    assert lease.m.record(HANDLE)["compute"]["final_copy"] is False
    assert all(c.args[0] != "DISCARD_ONBOARDING" for c in lease.service._call.call_args_list)


def test_grant_requires_the_installed_recipe(lease):  # noqa: F811
    row = lease.row
    reply = spec(row, 6400)
    lease.m.asb.unary.return_value = reply
    assert lifecycle.grant_deadline(lease.m, row) == 6400
    for broken in ({"leaseExpiresAt": {"seconds": "6400"}}, {**reply["spec"], "installScript": "other"}):
        lease.m.asb.unary.return_value = {"spec": broken}
        with pytest.raises(lifecycle.BridgeError):
            lifecycle.grant_deadline(lease.m, row)


def test_checkpoint_can_stream_verified_ranges_after_transient_read_error(lease):  # noqa: F811
    import base64

    from dot_bridge.errors import AsbRpcError

    row = lease.row
    source = bytes(range(251)) * 1000
    lease.m.service.read_file.side_effect = AsbRpcError("unavailable", rpc_code="UNAVAILABLE")

    def execute(env, argv, **kw):
        assert argv[-4] == "/workspace/part"
        offset, length, total = map(int, argv[-3:])
        assert total == len(source) and length <= 192 * 1024
        return {"exit_code": 0, "stdout": base64.b64encode(source[offset : offset + length]).decode()}

    lease.m.service.execute.side_effect = execute
    assert checkpoint.read_part(lease.m, HANDLE, row, "/workspace/part", len(source)) == source
    assert lease.m.service.execute.call_count == 2
    lease.m.service.execute.reset_mock()
    lease.m.service.read_file.side_effect = AsbRpcError("denied", rpc_code="PERMISSION_DENIED")
    with pytest.raises(AsbRpcError):
        checkpoint.read_part(lease.m, HANDLE, row, "/workspace/part", len(source))
    lease.m.service.execute.assert_not_called()


def test_renew_rechecks_grant_and_throttles_an_unchanged_grant(lease):  # noqa: F811
    row = lease.row
    row.update(create_at=1000)
    row["compute"]["ttl_seconds"] = 7200
    lease.m._store(HANDLE, row)
    lease.m.asb.unary.return_value = spec(row, 2000)
    assert lifecycle.renew_if_due(lease.m, HANDLE, row, 2000, 1300) == 2000
    lease.m.asb.unary.assert_not_called()
    assert lifecycle.renew_if_due(lease.m, HANDLE, row, 2000, 1500) == 2000
    methods = [c.args[0] for c in lease.m.asb.unary.call_args_list]
    assert methods[-2:] == ["EnvironmentService/ResumeManagedEnvironment", "EnvironmentService/ReadEnvironmentSpec"]
    lease.m.asb.unary.reset_mock()
    assert lifecycle.renew_if_due(lease.m, HANDLE, row, 2000, 1510) == 2000
    assert lifecycle.renew_if_due(lease.m, HANDLE, row, 2000, 2001) == 2000
    lease.m.asb.unary.assert_not_called()


def test_timer_invalidates_the_proof_on_a_definitive_refusal(lease):  # noqa: F811
    import httpx

    row = lease.row
    row.update(create_at=1_000)
    row["compute"].update(ttl_seconds=7200, admission="admitted", proof={"wall": 1, "generation": HANDLE})
    lease.m._store(HANDLE, row)
    lease.m.asb.unary.side_effect = httpx.ConnectError("down")
    with pytest.raises(httpx.ConnectError):
        lifecycle.maintain(lease.m, HANDLE, row)
    assert "proof" in lease.m.record(HANDLE)["compute"]
    lease.m.asb.unary.side_effect = None
    lease.m.asb.unary.return_value = {"spec": {"leaseExpiresAt": {"seconds": "9000"}, "installScript": "other"}}
    with pytest.raises(lifecycle.BridgeError) as caught:
        lifecycle.maintain(lease.m, HANDLE, row)
    assert "proof" not in lease.m.record(HANDLE)["compute"], str(caught.value)


def test_down_rechecks_only_confirmed_cleanup_wait(monkeypatch):
    from dot_bridge import compute_lifecycle as lifecycle

    replies = iter(
        [({"handle": HANDLE, "detail": "Waiting for absence", "cleanup_wait": True}, 1), ({"state": "released"}, 0)]
    )
    actions = []

    def command(manager, action, worker):
        actions.append((action, worker))
        return next(replies)

    monkeypatch.setattr(lifecycle, "command", command)
    monkeypatch.setattr(lifecycle.time, "sleep", lambda _: None)
    messages = []
    assert lifecycle.down(None, HANDLE, messages.append) == ({"state": "released"}, 0)
    assert actions == [("down", HANDLE), ("reap", HANDLE)] and "Waiting for absence" in messages


def test_existing_profile_timer_prevents_second_spawn(tmp_path, monkeypatch):
    from filelock import FileLock

    from dot_bridge import compute_maintenance

    directory = tmp_path / ".dot_bridge/env"
    directory.mkdir(parents=True)
    with FileLock(str(directory / "compute-timer.lock")):
        monkeypatch.setattr(compute_maintenance.subprocess, "Popen", lambda *a, **kw: pytest.fail("duplicate timer"))
        assert compute_maintenance.spawn(tmp_path) is None


def test_status_keeps_utc_and_adds_local_offset_for_each_deadline(lease, monkeypatch):  # noqa: F811
    from datetime import datetime
    import time
    from dot_bridge import mcp_compute

    lease.row.update(create_at=1_800_000_000)
    lease.row["compute"]["ttl_seconds"] = 7200
    lease.m._store(HANDLE, lease.row)
    lease.m.asb.unary.return_value = spec(lease.row, 1_800_006_400)
    try:
        with monkeypatch.context() as env:
            if hasattr(time, "tzset"):
                env.setenv("TZ", "NPT-5:45")
                time.tzset()
            report, code = lifecycle.command(lease.m, "status", HANDLE)
            web = mcp_compute.compact(report, code, http=True)
            for key in ("allocated_at", "requested_expires_at", "service_expires_at", "expires_at"):
                assert report[key].endswith("Z")
                expected = datetime.fromisoformat(report[key]).astimezone().isoformat()
                assert report[key + "_local"] == web[key + "_local"] == expected
    finally:
        if hasattr(time, "tzset"):
            time.tzset()
