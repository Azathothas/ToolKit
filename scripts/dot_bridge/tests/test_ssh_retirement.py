from unittest.mock import Mock

import pytest

from dot_bridge import compute_draft, compute_writers
from dot_bridge.errors import BridgeError
from test_compute_draft import HANDLE, lease  # noqa: F401


def test_failed_env_stop_does_not_authorize_a_later_discard(lease, monkeypatch):  # noqa: F811
    def failure(manager, worker, row):
        # The service proof can publish a changed admission before it returns a refusal.
        manager._store(worker, row)
        raise TimeoutError

    monkeypatch.setattr(compute_draft, "retirement_proof", failure)
    with compute_writers.end_sessions(), pytest.raises(TimeoutError):
        lease.m.stop(HANDLE)
    stored = lease.m.record(HANDLE)
    assert stored["state"] == "running" and not stored["compute"].get("allow_ssh_loss")


def test_ssh_command_that_starts_after_commit_delays_the_final_copy(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_checkpoint, compute_lifecycle

    manager = lease.m
    answers = iter(["[]", '["sleep 30"]'])
    manager.service.execute.side_effect = lambda *a, **kw: {"exit_code": 0, "stdout": next(answers)}
    copy = Mock(return_value={"files": 1})
    monkeypatch.setattr(compute_checkpoint, "copy_outputs", copy)
    with compute_writers.activity(manager, HANDLE, "SSH"):
        compute_lifecycle.request_retirement(manager, HANDLE, False)
        with pytest.raises(BridgeError, match="sleep 30"):
            manager._stop(HANDLE, manager.record(HANDLE))
    copy.assert_not_called()
    assert not manager.record(HANDLE)["compute"].get("final_copy")


def test_multi_down_passes_ssh_consent_to_the_workers(lease, monkeypatch, capsys):  # noqa: F811
    from dot_bridge import cli, compute_fleet_end, compute_fleet_look
    from dot_bridge import compute_lifecycle, env_access

    manager = lease.m
    monkeypatch.setattr(env_access, "Environments", lambda *a: manager)

    def several(m, args, **kwargs):
        def end(worker):
            compute_lifecycle.request_retirement(m, worker, False)
            return m.record(worker)["compute"]["allow_ssh_loss"]

        result = compute_fleet_look.side_by_side(end, [HANDLE], 1)
        assert result == {HANDLE: True}
        return {"state": "pending"}, 0

    monkeypatch.setattr(compute_fleet_end, "down_several", several)
    with compute_writers.activity(manager, HANDLE, "SSH"):
        code = cli.main(["--codex-home", str(manager.home), "compute", "down", HANDLE, "another", "--yes", "--json"])
    assert code == 0, capsys.readouterr().err


def test_terminated_ssh_login_cannot_hold_retirement(lease):  # noqa: F811
    import sys
    import subprocess
    from dot_bridge import compute_lifecycle

    code = """
from dot_bridge.compute_writers import activity
from dot_bridge.env_access import Environments
from pathlib import Path
import sys
with activity(Environments(Path(sys.argv[1]), None, None), sys.argv[2], "SSH"):
    print("connected", flush=True)
    sys.stdin.readline()
"""
    with subprocess.Popen(
        [sys.executable, "-c", code, str(lease.m.home), HANDLE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as login:
        try:
            assert login.stdout.readline().strip() == "connected"
        finally:
            login.kill()
    compute_lifecycle.request_retirement(lease.m, HANDLE, False)
    assert lease.m.record(HANDLE)["state"] == "cleanup_pending"
    assert not list(lease.m.path.parent.glob("*.writer-SSH-*.lock"))


def test_retry_after_discard_intent_checks_for_new_ssh_work(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_checkpoint, compute_lifecycle

    manager = lease.m
    original = manager.service.execute.side_effect
    busy = False

    def execute(env, argv, **options):
        if "Report commands in SSH" in " ".join(argv):
            return {"exit_code": 0, "stdout": '["vim"]' if busy else "[]"}
        return original(env, argv, **options)

    manager.service.execute.side_effect = execute
    monkeypatch.setattr(compute_checkpoint, "verified_final_copy", lambda *a: True)
    manager._wait = lambda *a, **kw: {"phase": "deleted"}
    with compute_writers.activity(manager, HANDLE, "SSH"):
        compute_lifecycle.request_retirement(manager, HANDLE, False)
        row = manager.record(HANDLE)
        row["compute"]["final_copy"] = True
        manager._store(HANDLE, row)
        call = lease.service._call.side_effect

        def interrupt(name, request):
            if name == "DISCARD_ONBOARDING":
                raise TimeoutError
            return call(name, request)

        lease.service._call.side_effect = interrupt
        with pytest.raises(TimeoutError):
            manager._stop(HANDLE, row)
        assert "discard_revision" in manager.record(HANDLE)
        lease.service._call.side_effect = call
        busy = True
        with pytest.raises(BridgeError, match="vim"):
            manager._stop(HANDLE, manager.record(HANDLE))
        stored = manager.record(HANDLE)
        assert not stored.get("discard_ack") and not stored["compute"]["final_copy"]


def test_disconnected_login_does_not_hide_detached_work_during_cleanup(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_checkpoint, compute_lifecycle

    manager = lease.m
    original = manager.service.execute.side_effect
    answers = iter(["[]", '["vim"]'])

    def execute(env, argv, **options):
        if "Report commands in SSH" in " ".join(argv):
            return {"exit_code": 0, "stdout": next(answers)}
        return original(env, argv, **options)

    manager.service.execute.side_effect = execute
    monkeypatch.setattr(compute_checkpoint, "verified_final_copy", lambda *a: True)
    manager._wait = lambda *a, **kw: {"phase": "deleted"}
    with compute_writers.activity(manager, HANDLE, "SSH"):
        compute_lifecycle.request_retirement(manager, HANDLE, False)
    # The login ended, but the editor in a terminal multiplexer survived.
    with pytest.raises(BridgeError, match="vim"):
        manager._stop(HANDLE, manager.record(HANDLE))
    assert "discard_revision" not in manager.record(HANDLE)
