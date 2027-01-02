"""A transfer and a retirement in independent clients of the same profile."""

import json
import subprocess
import sys

import pytest

from test_compute_draft import HANDLE, lease  # noqa: F401
from dot_bridge import compute_lifecycle
from dot_bridge.errors import BridgeError

# Replace the network transport at the point where an incoming copy can write.
COPY = """
import contextlib, sys
from pathlib import Path
from dot_bridge import cli, compute_copy
from dot_bridge.env_access import Environments
manager = Environments(Path(sys.argv[1]), None, None)
compute_copy.routes = lambda manager: contextlib.nullcontext((None, None))
def transfer(*args, **kwargs):
    print('writing', flush=True)
    sys.stdin.readline()
    return {}, 0
compute_copy.attempts = transfer
args = cli._build_parser().parse_args(['compute','copy','local',sys.argv[2]+':/out'])
print("ready", flush=True)
if sys.stdin.readline() != "go\\n":
    sys.exit(2)
report, code = compute_copy.command(manager, args)
print(report, flush=True)
sys.exit(code)
"""


def child(manager):
    proc = subprocess.Popen(
        [sys.executable, "-c", COPY, str(manager.home), HANDLE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "ready"
        proc.stdin.write("go\n")
        proc.stdin.flush()
    except BaseException:
        proc.kill()
        proc.communicate()
        raise
    return proc


def test_retirement_checks_another_process_and_recovers_after_kill(lease):  # noqa: F811
    manager = lease.m
    with child(manager) as proc:
        try:
            assert proc.stdout.readline().strip() == "writing"
            with pytest.raises(BridgeError, match="copy") as error:
                compute_lifecycle.request_retirement(manager, HANDLE, False)
            assert error.value.code == "lease_writer_active"
            assert manager.record(HANDLE)["state"] == "running"
        finally:
            proc.kill()
    compute_lifecycle.request_retirement(manager, HANDLE, False)
    assert manager.record(HANDLE)["state"] == "cleanup_pending"


def test_incoming_copy_cannot_start_after_retirement(lease):  # noqa: F811
    manager = lease.m
    compute_lifecycle.request_retirement(manager, HANDLE, False)
    with child(manager) as proc:
        output, _ = proc.communicate("", timeout=15)
        assert "writing" not in output
        assert proc.returncode == 1


def test_copy_blocks_mcp_down(lease, monkeypatch):  # noqa: F811
    from test_mcp_compute import call, ready_lease, server

    ready_lease(lease, monkeypatch)
    dispatcher = server(lease.m.home)
    try:
        with child(lease.m) as proc:
            try:
                assert proc.stdout.readline().strip() == "writing"
                report, failed = call(dispatcher, "compute_down", lease=HANDLE, yes=True, verbose=True)
                assert failed and report["reason"] == "lease_writer_active", report
                assert lease.m.record(HANDLE)["state"] == "running"
            finally:
                proc.kill()
    finally:
        dispatcher.close()


@pytest.mark.parametrize("upload", [False, True])
def test_foreground_transfer_names_the_active_operation(lease, monkeypatch, upload):  # noqa: F811
    from test_mcp_compute import ready_lease
    from dot_bridge import compute_calls

    guest, _ = ready_lease(lease, monkeypatch)
    start = guest.spawn

    def spawn(*args, **kwargs):
        with pytest.raises(BridgeError, match="upload" if upload else "command"):
            compute_lifecycle.request_retirement(lease.m, HANDLE, False)
        return start(*args, **kwargs)

    monkeypatch.setattr(compute_calls, "_spawn", spawn)
    if upload:
        local = lease.m.home / "payload"
        local.write_bytes(b"x")
        _, code = compute_calls.push(lease.m, HANDLE, local, "/out")
    else:
        _, code = compute_calls.run(lease.m, HANDLE, ["true"])
    assert code == 0
    compute_lifecycle.request_retirement(lease.m, HANDLE, False)


def test_copy_can_start_after_inspecting_process_dies(lease):  # noqa: F811
    inspecting = """
import sys
from pathlib import Path
from dot_bridge.compute_writers import activity
from dot_bridge.env_access import Environments
with activity(Environments(Path(sys.argv[1]), None, None), sys.argv[2], "inspection"):
    print("inspecting", flush=True)
    sys.stdin.readline()
"""
    with subprocess.Popen(
        [sys.executable, "-c", inspecting, str(lease.m.home), HANDLE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as end:
        try:
            assert end.stdout.readline().strip() == "inspecting"
            with child(lease.m) as copy:
                output, _ = copy.communicate("", timeout=15)
                assert copy.returncode == 1 and "lease_closing" in output
        finally:
            end.kill()
    with child(lease.m) as copy:
        output, _ = copy.communicate("", timeout=15)
        assert copy.returncode == 0 and "writing" in output


@pytest.mark.parametrize("verb", ["exec", "write", "push"])
def test_direct_environment_writer_uses_the_same_lease_fence(lease, monkeypatch, verb):  # noqa: F811
    from dot_bridge.env_access import EnvAccess

    target = lease.m.target(HANDLE)
    client = EnvAccess(lease.m.home, lease.m.asb, target)

    def observe(*args, **kwargs):
        with pytest.raises(BridgeError, match="command" if verb == "exec" else "upload"):
            compute_lifecycle.request_retirement(lease.m, HANDLE, False)
        return {"exit_code": 0, "stdout": "", "stderr": ""}

    if verb == "exec":
        monkeypatch.setattr(client.service, "execute", observe)
        client.exec(["true"])
    else:
        monkeypatch.setattr(client, "_put", observe)
        if verb == "push":
            source = lease.m.home / "payload"
            source.write_bytes(b"x")
            client.push(source, "/out")
        else:
            client.write("/out", b"x")


@pytest.mark.parametrize("operation_busy", [False, True])
def test_env_stop_preserves_the_copy_and_does_not_queue_a_stop(lease, monkeypatch, operation_busy):  # noqa: F811
    from contextlib import nullcontext
    from dot_bridge import env_access
    from dot_bridge.compute_writers import activity

    manager = lease.m
    monkeypatch.setitem(env_access.STOP_WAIT_S, "stop", 0)
    monkeypatch.setattr(manager, "_stop", lambda *args: {})  # The service accepted retirement.
    with activity(manager, HANDLE, "copy"), manager._operation(HANDLE) if operation_busy else nullcontext():
        with pytest.raises(BridgeError) as refused:
            manager.stop(HANDLE)
        assert refused.value.code == "lease_writer_active"
    assert manager.record(HANDLE)["state"] == "running"
    assert not manager._stop_request(HANDLE).exists()


def test_finished_copy_can_return_while_the_timer_holds_state(lease, monkeypatch):  # noqa: F811
    from contextlib import ExitStack
    from dot_bridge import compute_writers

    # Bound the old 30-second wait. The timer holds a distinct lock object until the copy returns.
    state = compute_writers.state
    monkeypatch.setattr(compute_writers, "state", lambda m, w, wait=0.1: state(m, w, wait))
    with ExitStack() as timer:
        with compute_writers.activity(lease.m, HANDLE, "copy"):
            timer.enter_context(state(lease.m, HANDLE))
    compute_lifecycle.request_retirement(lease.m, HANDLE, False)
    assert lease.m.record(HANDLE)["state"] == "cleanup_pending"


def test_writer_refusals_give_local_recovery(lease):  # noqa: F811
    from dot_bridge.compute_writers import activity

    with activity(lease.m, HANDLE, "copy"):
        with pytest.raises(BridgeError) as busy:
            compute_lifecycle.request_retirement(lease.m, HANDLE, False)
    assert "retirement" in busy.value.recovery
    with activity(lease.m, HANDLE, "inspection"):
        with pytest.raises(BridgeError) as closing:
            with activity(lease.m, HANDLE, "copy"):
                pass
    assert "compute status" in closing.value.recovery


def test_outgoing_copy_keeps_lease_during_reconnect(lease, monkeypatch):  # noqa: F811
    from contextlib import nullcontext
    from unittest.mock import Mock

    from dot_bridge import cli, compute_copy

    transfer = Mock(side_effect=[compute_copy.TransferError("connection closed", [75], moved=True), {"bytes": 8}])

    def pause(seconds, stop):
        with pytest.raises(BridgeError) as refused:
            compute_lifecycle.request_retirement(lease.m, HANDLE, False)
        assert refused.value.code == "lease_writer_active"

    monkeypatch.setattr(compute_copy, "routes", lambda manager: nullcontext((lambda end: [], None)))
    monkeypatch.setattr(compute_copy, "transfer", transfer)
    monkeypatch.setattr(compute_copy, "pause", pause)
    args = cli._build_parser().parse_args(["compute", "copy", HANDLE + ":/out", "local", "--json"])
    report, code = compute_copy.command(lease.m, args)
    assert code == 0 and report["interruptions"] == 1 and transfer.call_count == 2
    compute_lifecycle.request_retirement(lease.m, HANDLE, False)
    assert lease.m.record(HANDLE)["state"] == "cleanup_pending"


def test_retirement_preserves_an_unrelated_lock_with_the_same_prefix(lease):  # noqa: F811
    path = lease.m.path.parent / (HANDLE + ".writer-index.lock")
    path.write_bytes(b"old record")
    compute_lifecycle.request_retirement(lease.m, HANDLE, False)
    assert lease.m.record(HANDLE)["state"] == "cleanup_pending"
    assert path.read_bytes() == b"old record"


def test_writer_label_is_independent_of_marker_identity(lease):  # noqa: F811
    from dot_bridge.compute_writers import activity

    with activity(lease.m, HANDLE, "file upload"):
        with pytest.raises(BridgeError, match="file upload") as blocked:
            compute_lifecycle.request_retirement(lease.m, HANDLE, False)
    assert blocked.value.code == "lease_writer_active"


def test_second_stop_does_not_commit_while_first_awaits_service(lease, monkeypatch):  # noqa: F811
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from dot_bridge import env_access

    entered, answer = threading.Event(), threading.Event()

    def status(environment):
        entered.set()
        assert answer.wait(10)
        raise TimeoutError()

    monkeypatch.setitem(env_access.STOP_WAIT_S, "stop", 0)
    lease.m.service.status.side_effect = status
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(lease.m.stop, HANDLE)
        try:
            assert entered.wait(10)
            with pytest.raises(BridgeError):
                lease.m.stop(HANDLE)
            assert lease.m.record(HANDLE)["state"] == "running"
            assert not lease.m._stop_request(HANDLE).exists()
        finally:
            answer.set()
        with pytest.raises((BridgeError, TimeoutError)):
            first.result()
    lease.slot.release.assert_not_called()


def test_recover_stop_checks_writers_before_reading_service(lease):  # noqa: F811
    from dot_bridge.compute_writers import activity

    row = lease.m.record(HANDLE)
    row.update(owner="a" * 64, guarded=True)
    lease.m._store(HANDLE, row)
    with activity(lease.m, HANDLE, "copy"):
        with pytest.raises(BridgeError) as refused:
            lease.m.stop(HANDLE, recover=True)
    assert refused.value.code == "lease_writer_active"
    lease.m.service.status.assert_not_called()


@pytest.mark.skipif(sys.platform != "linux", reason="fork and immediate process death")
@pytest.mark.parametrize("cut", ["proof", "before_discard", "after_ack", "before_release"])
def test_env_stop_recovers_at_durable_boundaries(lease, cut):  # noqa: F811
    import os
    from dot_bridge import compute_draft

    manager = lease.m
    pid = os.fork()
    if not pid:
        try:
            manager.lock = type(manager)(manager.home, manager.backend, manager.asb).lock

            def die(*args, **kwargs):
                os._exit(97)

            if cut == "proof":
                manager.service.status.side_effect = die
            elif cut == "before_discard":
                original = lease.service._call.side_effect
                lease.service._call.side_effect = lambda name, req: (
                    die() if name == "DISCARD_ONBOARDING" else original(name, req)
                )
            elif cut == "after_ack":
                manager._wait = die
            else:
                manager._wait = lambda *a, **kw: {"phase": "deleted"}
                lease.slot.release.side_effect = die
            manager.stop(HANDLE)
        except BaseException:
            import traceback

            traceback.print_exc()
        finally:
            os._exit(98)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 97
    current = manager.record(HANDLE)
    assert current["state"] == ("running" if cut == "proof" else "cleanup_pending")
    if cut == "before_discard":
        assert current["discard_revision"] and not current.get("discard_ack")
    if cut in ("after_ack", "before_release"):
        assert compute_draft.own_discard(current)
    if cut == "proof":
        from dot_bridge.compute_writers import activity

        with activity(manager, HANDLE, "copy"):
            pass
    manager._wait = lambda *a, **kw: {"phase": "deleted"}
    assert manager.stop(HANDLE)["phase"] == "deleted"
    assert manager.record(HANDLE) is None


def test_env_stop_preserves_a_renewal_while_service_proof_is_pending(lease, monkeypatch):  # noqa: F811
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from test_compute_lifecycle import spec
    from test_compute_routes import admitted_row
    from dot_bridge import compute_draft

    now = 1800000000
    grant = now + 90
    row = admitted_row(lease, clock=now - 3600, grant=grant)
    entered, answer = threading.Event(), threading.Event()

    def delayed(*args):
        entered.set()
        assert answer.wait(10)
        raise TimeoutError

    monkeypatch.setattr(compute_draft, "retirement_proof", delayed)
    lease.m.asb.unary.side_effect = [spec(row, grant), {}, spec(row, grant + 21600)]
    with ThreadPoolExecutor(max_workers=1) as pool:
        stop = pool.submit(lease.m.stop, HANDLE)
        try:
            assert entered.wait(10)
            assert compute_lifecycle.renew(lease.m, HANDLE, now, ahead=1)
        finally:
            answer.set()
        with pytest.raises(TimeoutError):
            stop.result()
    current = lease.m.record(HANDLE)
    assert current["state"] == "running" and current["compute"]["grant"] == grant + 21600


@pytest.mark.parametrize("action", ["SSH", "SSH-container"])
def test_idle_ssh_can_stay_connected_through_the_final_copy(lease, monkeypatch, action):  # noqa: F811
    from dot_bridge import compute_writers

    monkeypatch.setattr(lease.m.service, "execute", lambda *a, **kw: {"exit_code": 0, "stdout": "[]"})
    with compute_writers.activity(lease.m, HANDLE, action):
        compute_lifecycle.request_retirement(lease.m, HANDLE, False)
    assert lease.m.record(HANDLE)["compute"]["checkpoint_required"]


def test_session_command_is_rechecked_after_copy_and_can_be_ended(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_writers, compute_checkpoint
    from dot_bridge.compute_unsaved import guard
    from contextlib import ExitStack

    manager = lease.m
    replies = iter(["[]", '["sleep 30"]'])
    original = manager.service.execute.side_effect

    def execute(env, argv, **kwargs):
        if "Report commands in SSH" in " ".join(argv):
            return {"exit_code": 0, "stdout": next(replies)}
        return original(env, argv, **kwargs)

    manager.service.execute.side_effect = execute
    monkeypatch.setattr(compute_checkpoint, "verified_final_copy", lambda *a: True)
    manager._wait = lambda *args, **kwargs: {"phase": "deleted"}
    with compute_writers.activity(manager, HANDLE, "SSH"):
        compute_lifecycle.request_retirement(manager, HANDLE, False)
        row = manager.record(HANDLE)
        row["compute"]["final_copy"] = True
        manager._store(HANDLE, row)
        with pytest.raises(BridgeError, match="sleep 30") as busy:
            manager._stop(HANDLE, row)
        assert busy.value.code == "ssh_command_active"
        row = manager.record(HANDLE)
        assert not row["compute"]["final_copy"] and "discard_revision" not in row
        with ExitStack() as end:
            assert guard(manager, HANDLE, yes=True, until_end=end) is None
            compute_lifecycle.request_retirement(manager, HANDLE, False)
        assert manager._stop(HANDLE, manager.record(HANDLE))["phase"] == "deleted"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux guest process inventory")
def test_session_inventory_distinguishes_idle_shell_and_editor_from_commands(tmp_path):
    from dot_bridge.compute_ssh_work import commands

    def proc(pid, parent, name, exe, *argv):
        path = tmp_path / str(pid)
        path.mkdir()
        (path / "stat").write_text(f"{pid} ({name}) S {parent} " + "0 " * 17 + "99")
        (path / "exe").symlink_to(exe)
        (path / "cmdline").write_bytes(b"\0".join(s.encode() for s in argv) + b"\0")

    proc(1, 0, "sshd", "/usr/sbin/sshd", "sshd")
    proc(2, 1, "sshd-session", "/usr/lib/sshd-session", "session")
    proc(3, 2, "bash", "/bin/bash", "-bash")
    proc(4, 2, "node", "/work/.vscode-server/bin/node", "node", "/work/out/server-main.js")
    proc(5, 2, "python3", "/bin/python3", "python3", "-c", "self inspection")
    assert commands(tmp_path, 1, "99", 5) == []
    proc(6, 3, "sleep", "/bin/sleep", "sleep", "30")
    proc(7, 4, "python3", "/bin/python3", "python3", "--password", "sensitive-value")
    assert commands(tmp_path, 1, "99", 5) == ["python3 [arguments hidden]", "sleep 30"]
    proc(8, 0, "node", "/work/.vscode-server/bin/node", "node", "/work/out/server-main.js")
    proc(9, 8, "bash", "/bin/bash", "-bash")
    proc(10, 9, "python3", "/bin/python3", "python3", "-m", "pytest", "--token=private")
    proc(11, 0, "unrelated", "/bin/unrelated", "unrelated")
    assert commands(tmp_path, 1, "99", 5) == [
        "python3 -m pytest [arguments hidden]",
        "python3 [arguments hidden]",
        "sleep 30",
    ]


@pytest.mark.skipif(sys.platform != "linux", reason="job keeper runs on Linux")
def test_late_job_start_cannot_run_after_retirement(lease, monkeypatch, tmp_path):  # noqa: F811
    import json
    from contextlib import ExitStack
    from test_compute_job import Machine
    from test_mcp_compute import ready_lease
    from dot_bridge import compute_job, compute_unsaved

    machine = Machine(tmp_path)
    guest, _ = ready_lease(lease, monkeypatch)
    delayed = []

    def disconnect(command, data):
        delayed.append(command)
        return 255, b"", b""

    guest.extra = disconnect
    result, code = compute_job.ask(
        lease.m, HANDLE, "start", name="late", argv=["sh", "-c", "echo ran > outcome"], dir=str(tmp_path)
    )
    assert code and result["reason"] == "start_unconfirmed"

    original = lease.m.service.execute.side_effect

    def execute(env, command, **kwargs):
        if command[0] == "/usr/bin/python3":
            proc = subprocess.run(
                [sys.executable, *command[1:]], env=machine.env, capture_output=True, text=True, check=True, timeout=10
            )
            return {"exit_code": 0, "stdout": proc.stdout}
        return original(env, command, **kwargs)

    lease.m.service.execute.side_effect = execute
    with pytest.raises(BridgeError, match="job start"):
        compute_lifecycle.request_retirement(lease.m, HANDLE, False)
    assert lease.m.record(HANDLE)["state"] == "running"
    with ExitStack() as end:
        assert compute_unsaved.guard(lease.m, HANDLE, yes=True, until_end=end) is None
        compute_lifecycle.request_retirement(lease.m, HANDLE, False)
    [start] = delayed
    reply = subprocess.run(
        [sys.executable, *start[1:]], env=machine.env, capture_output=True, text=True, check=True, timeout=10
    )
    assert json.loads(reply.stdout)["code"] == "request_used"
    assert not (tmp_path / "outcome").exists()


@pytest.mark.parametrize("way", ["openssh", "podssh", "podssh falls back", "podssh sends nothing"])
def test_a_job_start_is_booked_before_it_can_leave(lease, monkeypatch, way):  # noqa: F811
    """`compute down` must know of a start whose answer got lost, whichever client carried it."""
    from test_mcp_compute import ready_lease
    from dot_bridge import compute_job, podssh_login

    guest, _ = ready_lease(lease, monkeypatch)
    seen = []

    def booked():
        return lease.m.record(HANDLE)["compute"].get("pending_job_starts")

    def lost(command, data):
        seen.append(booked())
        return 255, b"", b""

    def run(manager, worker, row, route, args, **options):
        seen.append(booked())
        if way == "podssh":
            raise BridgeError("The command may have run.", code="command_outcome_unknown")
        if way == "podssh sends nothing":
            raise BridgeError("SSH login refused. Nothing sent.", code="environment_unverified")
        return None

    guest.extra = lost
    if way != "openssh":
        (lease.m.home / "config.toml").write_text('[dot_bridge.compute]\nssh_backend = "podssh"\n')
        monkeypatch.setattr(podssh_login, "run", run)
    _, code = compute_job.ask(lease.m, HANDLE, "start", name="late", argv=["true"])
    assert code and len(seen) == (2 if way == "podssh falls back" else 1)
    assert all(requests and requests == seen[0] for requests in seen)
    assert lease.m.record(HANDLE)["compute"]["job_generation"] == 1
    if way == "podssh sends nothing":
        assert not booked()
        return
    original = lease.m.service.execute.side_effect

    def execute(env, argv, **options):
        if argv[0] == "/usr/bin/python3":
            answer = {"requests": booked(), "missing": [], "running": ["late"]}
            return {"exit_code": 0, "stdout": json.dumps(answer)}
        return original(env, argv, **options)

    lease.m.service.execute.side_effect = execute
    with pytest.raises(BridgeError, match="still runs"):
        compute_lifecycle.request_retirement(lease.m, HANDLE, False)
    assert lease.m.record(HANDLE)["state"] == "running"


def test_open_session_gives_the_same_override_over_mcp(lease, monkeypatch):  # noqa: F811
    from test_mcp_compute import ready_lease, call, server
    from dot_bridge.compute_writers import activity

    ready_lease(lease, monkeypatch)
    dispatcher = server(lease.m.home)
    original = lease.m.service.execute.side_effect

    def execute(env, argv, **options):
        if "Report commands in SSH" in " ".join(argv):
            return {"exit_code": 0, "stdout": '["sleep 30"]'}
        return original(env, argv, **options)

    lease.m.service.execute.side_effect = execute
    try:
        with activity(lease.m, HANDLE, "SSH"):
            result, failed = call(dispatcher, "compute_down", lease=HANDLE)
            assert failed and result["reason"] == "ssh_command_active"
            assert result["next"] == {"tool": "compute_down", "arguments": {"lease": HANDLE, "yes": True}}
            assert lease.m.record(HANDLE)["state"] == "running"
    finally:
        dispatcher.close()


@pytest.mark.parametrize("boundary", ["inspecting", "final copy"])
def test_job_admission_refuses_after_retirement_begins(lease, monkeypatch, boundary):  # noqa: F811
    from contextlib import ExitStack
    from test_mcp_compute import ready_lease
    from dot_bridge import compute_job
    from dot_bridge.compute_writers import activity

    guest, _ = ready_lease(lease, monkeypatch)
    with ExitStack() as stop:
        if boundary == "inspecting":
            stop.enter_context(activity(lease.m, HANDLE, "inspection"))
        else:
            compute_lifecycle.request_retirement(lease.m, HANDLE, False)
        _, code = compute_job.ask(lease.m, HANDLE, "start", name="late", argv=["true"])
        assert code and not guest.calls
        assert not lease.m.record(HANDLE)["compute"].get("pending_job_starts")


@pytest.mark.skipif(sys.platform != "linux", reason="job keeper runs on Linux")
def test_retirement_recovers_a_running_job_after_lost_ack(lease, monkeypatch, tmp_path):  # noqa: F811
    import json
    from test_compute_job import Machine
    from test_mcp_compute import ready_lease
    from dot_bridge import compute_job

    machine = Machine(tmp_path)
    guest, _ = ready_lease(lease, monkeypatch)

    def run(command):
        return subprocess.run(
            [sys.executable, *command[1:]], env=machine.env, capture_output=True, text=True, check=True, timeout=10
        ).stdout

    def lost(command, data):
        assert json.loads(run(command))["state"] == "running"
        return 255, b"", b""

    guest.extra = lost
    original = lease.m.service.execute.side_effect
    lease.m.service.execute.side_effect = lambda env, argv, **kw: (
        {"exit_code": 0, "stdout": run(argv)} if argv[0] == "/usr/bin/python3" else original(env, argv, **kw)
    )
    try:
        outcome, code = compute_job.ask(
            lease.m,
            HANDLE,
            "start",
            name="build",
            argv=["sh", "-c", "while test ! -e release; do sleep 0.05; done; echo done > result"],
            dir=str(tmp_path),
        )
        assert code and outcome["reason"] == "start_unconfirmed"
        with pytest.raises(BridgeError, match="build still runs") as blocked:
            compute_lifecycle.request_retirement(lease.m, HANDLE, False)
        assert blocked.value.details["retirement_next"] == ["job", "wait", HANDLE, "build"]
        assert lease.m.record(HANDLE)["state"] == "running"
    finally:
        (tmp_path / "release").touch()
    assert machine.ended("build")["exit_code"] == 0
    compute_lifecycle.request_retirement(lease.m, HANDLE, False)
    assert (tmp_path / "result").read_text() == "done\n"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux guest process inventory")
@pytest.mark.parametrize("server", ["screen", "tmux: server"])
def test_detached_terminal_work_blocks_retirement(tmp_path, server):
    from dot_bridge.compute_ssh_work import commands

    def process(pid, parent, comm, exe, *argv):
        path = tmp_path / str(pid)
        path.mkdir()
        (path / "stat").write_text(f"{pid} ({comm}) S {parent} 0 0 42 " + "0 " * 14 + "99")
        (path / "exe").symlink_to("/bin/" + exe)
        (path / "cmdline").write_bytes(b"\0".join(word.encode() for word in (exe, *argv)))

    process(2, 1, "sshd", "sshd")
    process(3, 1, server, server.split(":")[0])
    process(4, 3, "bash", "bash")
    assert commands(tmp_path, 2, "99", 0) == []
    process(5, 4, "vim", "vim", "private-file")
    assert commands(tmp_path, 2, "99", 0) == ["vim [arguments hidden]"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux guest process inventory")
def test_background_server_survives_its_launching_subshell(tmp_path):
    from dot_bridge.compute_ssh_work import commands

    def process(pid, parent, session, name, *args):
        path = tmp_path / str(pid)
        path.mkdir()
        (path / "stat").write_text(f"{pid} ({name}) S {parent} {pid} {session} 0 " + "0 " * 14 + "99")
        (path / "exe").symlink_to("/bin/" + name)
        (path / "cmdline").write_bytes(b"\0".join(word.encode() for word in (name, *args)))

    process(2, 1, 2, "sshd")
    process(3, 2, 3, "bash", "-i")
    # A short-lived subshell started a background server and exited.
    # Its child was reparented to init but kept the login session ID.
    process(5, 1, 3, "python3", "-m", "http.server", "private")
    process(6, 1, 6, "unrelated")
    assert commands(tmp_path, 2, "99", 0) == ["python3 [arguments hidden]"]


def test_clone_login_names_last_pass_and_reopens(lease):  # noqa: F811
    from dot_bridge.compute_writers import activity

    with activity(lease.m, HANDLE, "inspection", exclusive=True, clone_seconds=41):
        with pytest.raises(BridgeError, match="last pass, about 41 s"):
            with activity(lease.m, HANDLE, "SSH"):
                pytest.fail("admitted during handover")
    with activity(lease.m, HANDLE, "SSH"):
        pass


@pytest.mark.parametrize("plane", ["SSH", "SSH-container"])
def test_existing_idle_login_cannot_outlive_clone_fence(lease, monkeypatch, plane):  # noqa: F811
    from dot_bridge import compute_writers as writers

    monkeypatch.setattr(writers, "check_sessions", lambda *a: None)
    with writers.activity(lease.m, HANDLE, plane):
        with pytest.raises(BridgeError) as exc:
            with writers.activity(lease.m, HANDLE, "inspection", exclusive=True, clone_seconds=1):
                pytest.fail("an existing shell could start a write after verification")
        assert exc.value.code == "lease_writer_active"
    with writers.activity(lease.m, HANDLE, "inspection", exclusive=True, clone_seconds=1):
        pass
