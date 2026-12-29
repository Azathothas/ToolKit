# SPDX-License-Identifier: 0BSD
import os
import signal
import json
from pathlib import Path

import pytest

from dot_bridge import compute_calls, compute_job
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
        compute_job.refused(result)
        if verb == "start" and link.lose_ack:
            link.lose_ack = False
            machine.ended("setup")
            return {"state": "unknown", "reason": "start_unconfirmed"}, 1
        return result, 0

    def follow(manager, handle, name, show, *, job_id):
        return machine("follow", name=name, id=job_id)[-1]["job"], 0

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
