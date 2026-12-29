# SPDX-License-Identifier: 0BSD
import os
import signal
import json
from pathlib import Path

import pytest

from dot_bridge import compute_calls, compute_job, compute_fleet
import test_compute_fleet
import test_compute_job

cloud = test_compute_fleet.cloud
machine = test_compute_job.machine
LINUX = test_compute_job.LINUX

# The fleet fixture normally substitutes the entire setup operation.
setup = compute_job.setup


@pytest.fixture
def setup_transport(cloud, machine, monkeypatch):
    from types import SimpleNamespace

    link = SimpleNamespace(lose_ack=False)
    staged = machine.home / "script"

    def push(manager, handle, local, remote):
        staged.write_bytes(Path(local).read_bytes())
        return {"sha256": "ok"}, 0

    def ask(manager, handle, verb, **spec):
        if verb == "start":
            spec["argv"][-1] = str(staged)
        result = machine(verb, **spec)
        compute_job.refused(result, manager, handle, False)
        if verb == "start" and link.lose_ack:
            link.lose_ack = False
            machine.ended("setup")
            return {"state": "unknown", "reason": "start_unconfirmed"}, 1
        return result, 0

    def follow(manager, handle, name, show, *, job_id):
        frames = machine("follow", name=name, id=job_id)
        for frame in frames:
            if show and "output" in frame:
                page = frame["output"]
                show(compute_job.page_bytes(page), page["dropped"])
        return frames[-1]["job"], 0

    monkeypatch.setattr(compute_calls, "push", push)
    monkeypatch.setattr(compute_job, "ask", ask)
    monkeypatch.setattr(compute_job, "follow", follow)
    monkeypatch.setattr(compute_job, "setup", setup)
    return link


@LINUX
def test_retry_after_lost_start_ack(cloud, machine, setup_transport):
    handle = cloud.lease("box")
    script = b"echo run >> count"
    setup_transport.lose_ack = True
    assert setup(cloud.manager, handle, "script", script)["state"] == "unknown"
    assert setup(cloud.manager, handle, "renamed", script)["exit_code"] == 0
    assert (machine.home / "count").read_text().splitlines() == ["run"]


@LINUX
@pytest.mark.parametrize("cut", ["before_save", "after_save", "dispatch", "request", "ack", "end"])
def test_client_killed_during_setup(cloud, machine, setup_transport, monkeypatch, cut):
    from dot_bridge import compute_fleet_look

    handle = cloud.lease("box")
    data = b"echo run >> count; sleep .1; echo ready"

    def stop():
        os.kill(os.getpid(), signal.SIGKILL)

    child = os.fork()
    if child == 0:
        try:
            change, push = compute_fleet_look.change, compute_calls.push
            ask, follow = compute_job.ask, compute_job.follow

            def write(*args):
                if cut == "before_save":
                    stop()
                return change(*args)

            def upload(*args):
                if cut == "after_save":
                    stop()
                return push(*args)

            def send(*args, **spec):
                if cut == "dispatch":
                    stop()
                answer = ask(*args, **spec)
                if cut == "request":
                    stop()
                return answer

            def wait(*args, **spec):
                if cut == "ack":
                    stop()
                answer = follow(*args, **spec)
                if cut == "end":
                    stop()
                return answer

            monkeypatch.setattr(compute_fleet_look, "change", write)
            monkeypatch.setattr(compute_calls, "push", upload)
            monkeypatch.setattr(compute_job, "ask", send)
            monkeypatch.setattr(compute_job, "follow", wait)
            manager = type(cloud.manager)(cloud.home, None, None)
            setup(manager, handle, "script", data)
        except BaseException:
            import traceback

            (machine.home / "child-error").write_text(traceback.format_exc())
        finally:
            os._exit(2)
    _, status = os.waitpid(child, 0)
    assert os.waitstatus_to_exitcode(status) == -signal.SIGKILL, (machine.home / "child-error").read_text()
    answer = setup(cloud.manager, handle, "script", data)
    if cut == "dispatch":
        assert answer["reason"] == "setup_request_missing"
        assert not (machine.home / "count").exists()
    else:
        assert answer["exit_code"] == 0
        assert (machine.home / "count").read_text() == "run\n"


@LINUX
def test_signal_and_changed_script_allow_a_new_run(cloud, machine, setup_transport):
    handle = cloud.lease("box")
    for script in (b"echo run >> count; kill -TERM $$",) * 2:
        assert setup(cloud.manager, handle, "script", script) == {"state": "ended", "exit_code": 143, "signal": 15}
    assert setup(cloud.manager, handle, "script", b"echo run >> count")["exit_code"] == 0
    assert (machine.home / "count").read_text() == "run\n" * 3


@LINUX
def test_pruned_setup_returns_terminal_receipt(cloud, machine, setup_transport):
    handle = cloud.lease("box")
    data = b"echo run >> count; exit 9"
    setup_transport.lose_ack = True
    setup(cloud.manager, handle, "script", data)
    machine.change = [("KEPT_JOBS = 50", "KEPT_JOBS = 1")]
    for name in ("second", "third"):
        machine.sh("true", name=name)
        machine.ended(name)
    assert not machine.folder("setup").exists()
    answer = setup(cloud.manager, handle, "script", data)
    assert answer["exit_code"] == 9 and "pruned" in answer["detail"]
    assert (machine.home / "count").read_text() == "run\n"


@LINUX
def test_restart_or_lost_disk_never_restarts_setup(cloud, machine, setup_transport):
    handle = cloud.lease("box")
    data = b"echo run >> count"
    setup_transport.lose_ack = True
    setup(cloud.manager, handle, "script", data)
    job = machine.folder("setup")
    meta = job / "job.json"
    meta.write_text(json.dumps({**json.loads(meta.read_text()), "boot": "old-boot"}))
    (job / "end.json").unlink()
    answer = setup(cloud.manager, handle, "script", data)
    assert answer["state"] == "lost" and "restarted" in answer["detail"]
    job.parent.rename(job.parent.with_name("previous-disk"))
    answer = setup(cloud.manager, handle, "script", data)
    assert answer["reason"] == "setup_request_missing" and "job list" in answer["detail"]
    assert (machine.home / "count").read_text() == "run\n"


@LINUX
def test_repeating_named_up_resumes_lease_with_matching_setup(cloud, machine, setup_transport, monkeypatch, tmp_path):
    from dot_bridge import cli, compute_admission, compute_up, compute_maintenance

    handle = cloud.lease("box")
    script = tmp_path / "script"
    script.write_bytes(b"echo run >> count")
    setup_transport.lose_ack = True
    setup(cloud.manager, handle, script.name, script.read_bytes())

    resumed = []

    def resume(manager, worker, args, kept, say):
        resumed.append(worker)
        return {"state": "ready", "handle": worker}, 0

    monkeypatch.setattr(compute_admission, "launch", compute_admission.launched)
    monkeypatch.setattr(compute_admission, "resume", resume)
    monkeypatch.setattr(compute_maintenance, "spawn", lambda *args: None)
    args = cli._build_parser().parse_args(["compute", "up", "box", "--setup", str(script), "--json"])
    args.progress = lambda text: None
    out, code = compute_up.start(cloud.manager, args, script.read_bytes())
    assert code == 0 and out["setup"]["exit_code"] == 0 and resumed == [handle]
    assert (machine.home / "count").read_text() == "run\n"


@LINUX
def test_continue_after_end_before_fleet_checkpoint(cloud, machine, setup_transport, tmp_path, monkeypatch):
    script = tmp_path / "script"
    script.write_text("echo run >> count")
    record = compute_fleet.Fleet.record_setup

    def interrupt(*args):
        raise RuntimeError("PC stopped before status write")

    monkeypatch.setattr(compute_fleet.Fleet, "record_setup", interrupt)
    out, code = cloud.up("box", "--count", "1", "--over", "1", "--setup", str(script))
    assert code
    monkeypatch.setattr(compute_fleet.Fleet, "record_setup", record)
    out, code = cloud.up("--continue", out["id"])
    assert code == 0
    assert (machine.home / "count").read_text().splitlines() == ["run"]


def interrupted_fleet(cloud, monkeypatch, script):
    def stop(*args, **kwargs):
        raise RuntimeError("client stopped")

    with monkeypatch.context() as patch:
        patch.setattr(compute_job, "setup", stop)
        out, code = cloud.up("box", "--count", "1", "--over", "1", "--setup", str(script))
    assert code
    fleet = compute_fleet.Fleet.read(cloud.home, out["id"])
    [(handle, _)] = compute_fleet.mine(cloud.manager, fleet.ident).values()
    return fleet, handle


@LINUX
def test_fleet_kill_and_two_simultaneous_continues(cloud, machine, setup_transport, tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from dot_bridge.errors import BridgeError

    script = tmp_path / "script"
    script.write_text("echo run >> count")
    fleet, handle = interrupted_fleet(cloud, monkeypatch, script)

    child = os.fork()
    if child == 0:
        try:
            manager = type(cloud.manager)(cloud.home, None, None)
            push = compute_calls.push

            def upload(*args):
                stored = compute_fleet.Fleet.read(cloud.home, fleet.ident)
                [attempt] = manager.record(handle)["compute"]["setup_requests"].values()
                assert stored.data["setup_requests"][handle]["request_id"] == attempt["request_id"]
                return push(*args)

            monkeypatch.setattr(compute_calls, "push", upload)
            monkeypatch.setattr(fleet, "record_setup", lambda *args: os.kill(os.getpid(), signal.SIGKILL))
            with fleet.alone():
                compute_fleet.finish(manager, fleet, "box-1", handle, script.read_bytes(), lambda *args: None)
        finally:
            os._exit(2)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == -signal.SIGKILL
    entered, release = threading.Event(), threading.Event()
    ask = compute_job.ask

    def pause(*args, **kwargs):
        assert args[2] == "setup_request"
        entered.set()
        assert release.wait(10)
        return ask(*args, **kwargs)

    monkeypatch.setattr(compute_job, "ask", pause)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(cloud.up, "--continue", fleet.ident)
        try:
            assert entered.wait(10)
            with pytest.raises(BridgeError, match="Another command still works") as error:
                cloud.up("--continue", fleet.ident)
            assert error.value.code == "busy"
        finally:
            release.set()
        assert first.result()[1] == 0
    assert (machine.home / "count").read_text() == "run\n"


@LINUX
@pytest.mark.parametrize("previous", [None, 0, 7])
def test_continue_legacy_list(cloud, machine, setup_transport, tmp_path, monkeypatch, previous):
    script = tmp_path / "script"
    script.write_text("echo run >> count")
    fleet, handle = interrupted_fleet(cloud, monkeypatch, script)
    machine.sh("echo run >> count; exit " + str(previous or 0), name="setup")
    machine.ended("setup")
    del fleet.data["setup_requests"]
    fleet.save(setup_done={} if previous is None else {handle: previous})
    out, code = cloud.up("--continue", fleet.ident)
    if previous is None:
        assert code and "no setup request ID" in out["machines"][0]["detail"]
        assert (machine.home / "count").read_text() == "run\n"
        script.write_text("echo run >> count # intentionally revised")
        out, code = cloud.up("--continue", fleet.ident)
    assert code == 0 and out["given_out"] == ["box-1"]
    assert (machine.home / "count").read_text() == "run\n" * (1 if previous == 0 else 2)


@LINUX
def test_recovery_waits_for_original_and_streams_its_output(cloud, machine, setup_transport, monkeypatch):
    handle = cloud.lease("box")
    script = b"echo run >> count; echo before; while test ! -e release; do sleep .05; done; echo after"
    original = compute_job.ask

    def cut(manager, lease, verb, **spec):
        result = original(manager, lease, verb, **spec)
        assert result[0]["state"] == "running"
        return {"state": "unknown", "reason": "start_unconfirmed"}, 1

    with monkeypatch.context() as patch:
        patch.setattr(compute_job, "ask", cut)
        assert setup(cloud.manager, handle, "script", script)["reason"] == "start_unconfirmed"

    follow = compute_job.follow

    def finish(*args, **kwargs):
        assert machine.state("setup")["state"] == "running"
        (machine.home / "release").touch()
        return follow(*args, **kwargs)

    monkeypatch.setattr(compute_job, "follow", finish)
    output = []
    answer = setup(cloud.manager, handle, "script", script, lambda data, lost: output.append(data))
    assert answer["exit_code"] == 0 and b"".join(output) == b"before\nafter\n"
    assert (machine.home / "count").read_text() == "run\n"


@LINUX
def test_fleet_recovers_failure_before_permitting_a_fresh_attempt(
    cloud, machine, setup_transport, tmp_path, monkeypatch
):
    script = tmp_path / "script"
    script.write_text("echo run >> count; exit 7")

    def stop(*args):
        raise RuntimeError("before fleet recorded the exit")

    with monkeypatch.context() as patch:
        patch.setattr(compute_fleet.Fleet, "record_setup", stop)
        out, code = cloud.up("box", "--count", "1", "--over", "1", "--setup", str(script))
    assert code
    for count in (1, 2):
        out, code = cloud.up("--continue", out["id"])
        assert code and "exit 7" in out["machines"][0]["detail"]
        assert (machine.home / "count").read_text() == "run\n" * count
