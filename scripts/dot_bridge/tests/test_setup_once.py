# SPDX-License-Identifier: 0BSD
import os
import signal
import json
from pathlib import Path

import pytest

from dot_bridge import compute_calls, compute_job, compute_fleet
from dot_bridge.errors import BridgeError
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

    link = SimpleNamespace(lose_ack=False, mark=machine.home / "mark")
    staged = machine.home / "script"
    link.mark.write_text("w\n")  # As in the record of the lease (test_compute_fleet.cloud).
    machine.change = [("/workspace/.dot-bridge-lease", str(link.mark))]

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
                if cut == "dispatch" and args[2] == "start":
                    stop()
                answer = ask(*args, **spec)
                if cut == "request" and args[2] == "start":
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
    machine.change += [("KEPT_JOBS = 50", "KEPT_JOBS = 1")]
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
    assert answer["reason"] == "setup_request_missing" and "had started this setup" in answer["detail"]
    assert (machine.home / "count").read_text() == "run\n"


class Gone(Exception):
    """The program on the PC ends here."""


@pytest.fixture
def cut_before_start(setup_transport, monkeypatch):
    """The program dies after it saved that the request goes out. Returns what it would have sent."""
    lost, send = [], compute_job.ask

    def ask(manager, handle, verb, **spec):
        if verb == "start" and not lost:
            lost.append(lambda: send(manager, handle, verb, **{**spec, "argv": list(spec["argv"])}))
            raise Gone
        return send(manager, handle, verb, **spec)

    monkeypatch.setattr(compute_job, "ask", ask)
    return lost


def follow_advice(cloud, answer):
    """The command that the answer recommends, through the parser of the command line."""
    from dot_bridge import cli

    args = cli._build_parser().parse_args(answer["next_argv"][1:])
    args.as_json = True
    return compute_job.command(cloud.manager, args)


@LINUX
@pytest.mark.parametrize("late", ["after the second", "before the second"])
def test_a_lost_first_request_that_comes_late_starts_nothing(cloud, machine, cut_before_start, monkeypatch, late):
    handle, script = cloud.lease("box"), b"echo run >> count"
    with pytest.raises(Gone):
        setup(cloud.manager, handle, "script", script)
    [first] = cut_before_start
    send = compute_job.ask

    def ask(manager, lease, verb, **spec):
        if verb == "start" and late == "before the second":  # Between the answer of the machine and the new start.
            first()
        return send(manager, lease, verb, **spec)

    monkeypatch.setattr(compute_job, "ask", ask)
    done = setup(cloud.manager, handle, "script", script)
    assert (done["state"], done["exit_code"]) == ("ended", 0)
    if late == "after the second":
        with pytest.raises(BridgeError) as error:
            first()
        assert error.value.code == "request_used"
    assert setup(cloud.manager, handle, "script", script)["exit_code"] == 0
    assert (machine.home / "count").read_text() == "run\n"
    assert [job["name"] for job in machine("list")["jobs"]] == ["setup"]


@LINUX
@pytest.mark.parametrize("retry_second", [False, True])
def test_a_late_first_start_after_a_different_setup(cloud, machine, cut_before_start, retry_second):
    handle = cloud.lease("box")
    with pytest.raises(Gone):
        setup(cloud.manager, handle, "first", b"echo first >> count")
    [late] = cut_before_start
    if retry_second:
        cut_before_start.clear()
        with pytest.raises(Gone):
            setup(cloud.manager, handle, "second", b"echo second >> count")
    assert setup(cloud.manager, handle, "second", b"echo second >> count")["exit_code"] == 0
    with pytest.raises(BridgeError) as refused:
        late()
    assert refused.value.code == "setup_superseded"
    assert (machine.home / "count").read_text() == "second\n"


@LINUX
@pytest.mark.parametrize("disk", ["another", "no mark", "in the record"])
def test_a_setup_never_starts_by_itself_on_a_disk_that_can_be_another(
    cloud, machine, setup_transport, cut_before_start, disk
):
    from dot_bridge import compute_fleet_look

    handle = cloud.lease("box")
    with pytest.raises(Gone):
        setup(cloud.manager, handle, "script", b"echo run >> count")
    if disk == "another":
        setup_transport.mark.write_text("another")
    elif disk == "no mark":
        setup_transport.mark.unlink()
    else:
        new = {"at": 1.0, "reason": "new_disk"}
        compute_fleet_look.change(cloud.manager, handle, lambda member: member.update(replaced=new))
    answer = setup(cloud.manager, handle, "script", b"echo run >> count")
    assert answer["state"] == "unknown" and answer["reason"] == "setup_request_missing"
    assert not (machine.home / "count").exists()
    if disk != "no mark":
        assert answer["next_argv"] == ["dot_bridge", "compute", "down", handle]
        assert "its disk is not the one" in answer["detail"]
        return
    assert "nothing proves" in answer["detail"] and f"compute job start {handle}" in answer["detail"]
    job, code = follow_advice(cloud, answer)
    assert code == 0 and job["name"] == "setup"
    machine.ended("setup")
    assert (machine.home / "count").read_text() == "run\n"


@LINUX
def test_the_advice_for_a_setup_that_the_machine_lost_runs_it_again(cloud, machine, setup_transport, monkeypatch):
    handle, folder = cloud.lease("box"), machine.folder("setup")
    follow = compute_job.follow

    def restart(*args, **kwargs):
        meta = json.loads((folder / "job.json").read_text())
        os.killpg(meta["pid"], signal.SIGKILL)
        machine.ended("setup")
        (folder / "end.json").unlink()
        (folder / "job.json").write_text(json.dumps({**meta, "boot": "old-boot"}))
        return follow(*args, **kwargs)

    monkeypatch.setattr(compute_job, "follow", restart)
    answer = setup(cloud.manager, handle, "script", b"echo run >> count; sleep 30")
    assert answer["state"] == "lost" and "restarted" in answer["detail"]
    job, code = follow_advice(cloud, answer)
    assert code == 0 and job["name"] == "setup"
    test_compute_job.until(lambda: (machine.home / "count").read_text() == "run\nrun\n")


@LINUX
def test_continue_starts_a_setup_whose_request_never_left(cloud, machine, cut_before_start, tmp_path):
    script = tmp_path / "script"
    script.write_text("echo run >> count")
    out, code = cloud.up("box", "--count", "1", "--over", "1", "--setup", str(script))
    assert code and not (machine.home / "count").exists() and len(cut_before_start) == 1
    out, code = cloud.up("--continue", out["id"])
    assert code == 0 and out["given_out"] == ["box-1"]
    with pytest.raises(BridgeError, match="already received"):
        cut_before_start[0]()
    assert (machine.home / "count").read_text() == "run\n"


@LINUX
def test_a_taken_name_tells_of_the_setup_that_did_not_end(cloud, machine, cut_before_start):
    from dot_bridge.env_access import taken_name

    handle = cloud.lease("box")
    assert "setup" not in str(taken_name(cloud.home, "box", cloud.manager.records()))
    with pytest.raises(Gone):
        setup(cloud.manager, handle, "script", b"true")
    said = str(taken_name(cloud.home, "box", cloud.manager.records()))
    assert f"dot_bridge --codex-home {cloud.home.resolve()} compute up --resume box --setup FILE" in said
    assert setup(cloud.manager, handle, "script", b"true")["exit_code"] == 0
    assert "setup" not in str(taken_name(cloud.home, "box", cloud.manager.records()))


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
        if verb != "start":
            return result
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


@LINUX
@pytest.mark.parametrize("arrival", ["before advice", "after advice"])
def test_manual_recovery_shares_the_id_of_a_delayed_start(cloud, machine, setup_transport, cut_before_start, arrival):
    handle, script = cloud.lease("box"), b"echo run >> count"
    with pytest.raises(Gone):
        setup(cloud.manager, handle, "script", script)
    setup_transport.mark.unlink()
    answer = setup(cloud.manager, handle, "script", script)
    assert answer["reason"] == "setup_request_missing"
    [late] = cut_before_start
    advice = lambda: follow_advice(cloud, answer)
    first, second = (late, advice) if arrival == "before advice" else (advice, late)
    first()
    machine.ended("setup")
    try:
        second()
    except BridgeError as exc:
        assert exc.code == "request_used"
    machine.ended("setup")
    assert (machine.home / "count").read_text() == "run\n"


@LINUX
@pytest.mark.parametrize("cut", ["before_id", "after_send", "exit_failure"])
def test_printed_setup_retry_recovers_on_the_selected_profile(
    cloud, machine, setup_transport, tmp_path, monkeypatch, cut
):
    from dot_bridge import cli, compute_admission, compute_up
    import shlex

    handle = cloud.lease("box")
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "setup file.sh"
    data = b"echo run >> count"
    if cut == "exit_failure":
        data = b"if test ! -e tried; then touch tried; exit 7; fi\n" + data
    script.write_bytes(data)
    monkeypatch.setattr(compute_admission, "launch", lambda *a: ({"state": "ready", "handle": handle}, 0))
    monkeypatch.setattr(compute_admission, "prefix", lambda m: ["dot_bridge", "--codex-home", str(m.home), "compute"])
    parser = cli._build_parser()
    args = parser.parse_args(["compute", "up", "--resume", handle, "--setup", script.name, "--json"])
    messages = []
    args.progress = messages.append
    with monkeypatch.context() as patch:
        if cut == "before_id":

            def interrupt(*a):
                raise KeyboardInterrupt

            patch.setattr(compute_job, "setup", interrupt)
        setup_transport.lose_ack = cut == "after_send"
        report, code = compute_up.start(cloud.manager, args, data)
    assert code
    retry = report["setup"]["next_argv"]
    parsed = parser.parse_args(retry[1:])
    assert parsed.codex_home and Path(parsed.codex_home) == cloud.home
    assert parsed.resume == handle and parsed.setup_file == script
    assert any(shlex.join(retry) in message for message in messages)
    monkeypatch.chdir(machine.home)
    parsed.progress = messages.append
    report, code = compute_up.start(cloud.manager, parsed, compute_job.setup_script(parsed.setup_file))
    assert code == 0 and report["setup"]["exit_code"] == 0
    assert (machine.home / "count").read_text() == "run\n"


@LINUX
@pytest.mark.parametrize("legacy", [True, False])
def test_disk_changes_between_absent_receipt_and_start(
    cloud, machine, setup_transport, cut_before_start, monkeypatch, legacy
):
    from dot_bridge.compute_fleet_look import change

    handle, script = cloud.lease("box"), b"echo run >> count"
    with pytest.raises(Gone):
        setup(cloud.manager, handle, "script", script)
    if legacy:

        def keep_old_fields(member):
            for digest, attempt in member["setup_requests"].items():
                member["setup_requests"][digest] = {"request_id": attempt["request_id"], "phase": "sent"}

        change(cloud.manager, handle, keep_old_fields)
    push = compute_calls.push

    def replace_disk_then_upload(*args):
        setup_transport.mark.write_text("replacement")
        return push(*args)

    monkeypatch.setattr(compute_calls, "push", replace_disk_then_upload)
    answer = setup(cloud.manager, handle, "script", script)
    assert not (machine.home / "count").exists()
    if legacy:
        assert answer["reason"] == "setup_history_unknown"
        assert "--request-id" in answer["next_argv"]
    else:
        assert answer["next_argv"] == ["dot_bridge", "compute", "down", handle]


@LINUX
@pytest.mark.parametrize("same", [True, False])
def test_two_resumes_finish_the_requested_script(cloud, machine, setup_transport, tmp_path, monkeypatch, same):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from dot_bridge import cli, compute_admission, compute_up

    handle = cloud.lease("box")
    monkeypatch.setattr(compute_admission, "launch", lambda *a: ({"state": "ready", "handle": handle}, 0))
    first = tmp_path / "first.sh"
    first.write_text("echo first >> count; while test ! -e release; do sleep .05; done")
    second = first if same else tmp_path / "second.sh"
    if not same:
        second.write_text("echo second >> count")

    # Each staged digest has its own remote path, as on the actual lease.
    def push(manager, handle, local, remote):
        (machine.home / Path(remote).name).write_bytes(Path(local).read_bytes())
        return {"sha256": "ok"}, 0

    following = Event()

    def ask(manager, lease, verb, **spec):
        if verb == "start":
            spec["argv"][-1] = str(machine.home / Path(spec["argv"][-1]).name)
        result = machine(verb, **spec)
        compute_job.refused(result, manager, lease, False)
        return result, 0

    def command(words):
        args = cli._build_parser().parse_args(words)
        args.as_json = True
        if args.compute_action == "job":
            return compute_job.command(cloud.manager, args)
        args.progress = lambda text: None
        return compute_up.start(cloud.manager, args, compute_job.setup_script(args.setup_file))

    monkeypatch.setattr(compute_calls, "push", push)
    monkeypatch.setattr(compute_job, "ask", ask)
    follow = compute_job.follow

    def watch(*args, **kwargs):
        kwargs.pop("until", None)
        if len(args) == 3:
            args = (*args, None)
        if "job_id" not in kwargs:
            kwargs["job_id"] = machine.state("setup")["id"]
        if following.is_set():
            (machine.home / "release").touch()
        else:
            following.set()
        return follow(*args, **kwargs)

    monkeypatch.setattr(compute_job, "follow", watch)
    base = ["compute", "up", "--resume", handle, "--json", "--setup"]
    with ThreadPoolExecutor(1) as pool:
        left = pool.submit(command, [*base, str(first)])
        try:
            assert following.wait(10)
            report, code = command([*base, str(second)])
        finally:
            (machine.home / "release").touch()
        assert left.result(timeout=10)[1] == 0
    if code:
        assert not same and report["setup"]["reason"] == "job_runs"
        report, code = command(report["setup"]["next_argv"][1:])
    assert code == 0
    assert (machine.home / "count").read_text().splitlines() == (["first"] if same else ["first", "second"])


@LINUX
@pytest.mark.parametrize("disk", ["no mark there", "an empty mark", "another mark", "no mark in the record"])
@pytest.mark.parametrize("cut", [False, True])
def test_the_disk_check_refuses_no_start_that_it_cannot_judge(
    cloud, machine, setup_transport, cut_before_start, monkeypatch, disk, cut
):
    """A lease of an older release has no mark, and a user can lose or replace one. `up` has just seen the machine, so
    a first start is never refused for it. After a break only the start that is sent again looks at the mark."""
    from dot_bridge.compute_fleet_look import change

    handle, script = cloud.lease("box"), b"echo run >> count"
    push = compute_calls.push

    def alter():
        if disk == "no mark there":
            setup_transport.mark.unlink()
        elif disk == "no mark in the record":
            change(cloud.manager, handle, lambda member: member.pop("workspace_id"))
        else:
            setup_transport.mark.write_text("" if disk == "an empty mark" else "another")

    if cut:
        with pytest.raises(Gone):
            setup(cloud.manager, handle, "script", script)

        def alter_then_upload(*args):
            alter()
            return push(*args)

        monkeypatch.setattr(compute_calls, "push", alter_then_upload)
    else:
        cut_before_start.append(None)  # Nothing is cut.
        alter()
    answer = setup(cloud.manager, handle, "script", script)
    if cut and disk == "another mark":
        assert answer["reason"] == "setup_disk_changed" and not (machine.home / "count").exists()
    else:
        assert answer["exit_code"] == 0 and (machine.home / "count").read_text() == "run\n"


@LINUX
def test_an_ordinary_job_knows_nothing_of_the_disk_mark(machine, cloud, setup_transport):
    setup_transport.mark.write_text("any other")
    machine("start", argv=["sh", "-c", "echo run >> count"], name="build")
    machine.ended("build")
    assert (machine.home / "count").read_text() == "run\n"


@LINUX
def test_recovery_uses_the_disk_that_answered_the_receipt_lookup(
    cloud, machine, setup_transport, cut_before_start, monkeypatch
):
    from dot_bridge.compute_fleet_look import change

    handle, script = cloud.lease("box"), b"echo run >> count"
    with pytest.raises(Gone):
        setup(cloud.manager, handle, "script", script)
    upload = compute_calls.push

    def replace_during_upload(*args):
        setup_transport.mark.write_text("replacement")
        change(cloud.manager, handle, lambda member: member.update(workspace_id="replacement"))
        return upload(*args)

    monkeypatch.setattr(compute_calls, "push", replace_during_upload)
    answer = setup(cloud.manager, handle, "script", script)
    assert not (machine.home / "count").exists()
    assert answer["reason"] == "setup_disk_changed"


@LINUX
def test_moved_history_after_lost_reply_never_repeats_setup(cloud, machine, setup_transport):
    handle = cloud.lease("box")
    data = b"echo once >> count"
    setup_transport.lose_ack = True
    assert setup(cloud.manager, handle, "script", data)["reason"] == "start_unconfirmed"
    jobs = machine.folder("setup").parent
    jobs.rename(jobs.with_name("previous-jobs"))
    result = setup(cloud.manager, handle, "script", data)
    assert (machine.home / "count").read_text() == "once\n"
    assert result["state"] == "unknown" and "job history" in result["detail"]


@LINUX
def test_moved_receipts_fence_a_delayed_first_setup(cloud, machine, cut_before_start):
    handle = cloud.lease("box")
    script = b"echo once >> count"
    with pytest.raises(Gone):
        setup(cloud.manager, handle, "script", script)
    jobs = machine.folder("setup").parent
    (jobs / ".requests").rename(jobs / "moved-receipts")
    [late] = cut_before_start
    with pytest.raises(BridgeError) as error:
        late()
    assert error.value.code == "setup_history_changed"
    assert not (machine.home / "count").exists()


def released_setup(tag):
    """Use the previous release's dispatch decision with the fixture's upload and process transport."""
    import ast
    import subprocess

    project = Path(__file__).resolve().parents[3]
    if subprocess.run(["git", "cat-file", "-e", tag], cwd=project, capture_output=True).returncode:
        pytest.skip(f"The reference {tag} is unavailable.")
    source = subprocess.run(
        ["git", "show", tag + ":scripts/dot_bridge/src/dot_bridge/compute_job.py"],
        cwd=project,
        check=True,
        capture_output=True,
    ).stdout
    tree = ast.parse(source)
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "setup"]
    assert len(tree.body) == 1
    namespace = vars(compute_job).copy()
    exec(compile(tree, tag, "exec"), namespace)
    return namespace["setup"]


@LINUX
def test_released_client_cannot_replay_an_unconfirmed_setup_after_history_moves(cloud, machine, setup_transport):
    script = b"echo once >> count"
    handle = cloud.lease("box")
    setup_transport.lose_ack = True
    assert setup(cloud.manager, handle, "script", script)["reason"] == "start_unconfirmed"
    jobs = machine.folder("setup").parent
    jobs.rename(jobs.with_name("previous-jobs"))

    answer = released_setup("dot-bridge-v0.2.1")(cloud.manager, handle, "script", script)
    assert (machine.home / "count").read_text() == "once\n"
    assert answer["state"] == "unknown" and answer["reason"] == "setup_request_missing"


@LINUX
def test_two_profiles_with_the_same_lease_before_setup_run_it_once(cloud, machine, setup_transport, tmp_path):
    from dot_bridge.env_access import Environments

    handle = cloud.lease("box")
    other = Environments(tmp_path / "second", None, None)
    other.path.parent.mkdir(parents=True)
    other._store(handle, dict(cloud.manager.record(handle)))
    data = b"echo run >> count"
    setup_transport.lose_ack = True
    assert setup(cloud.manager, handle, "script", data)["reason"] == "start_unconfirmed"
    assert setup(other, handle, "renamed", data)["exit_code"] == 0
    assert setup(cloud.manager, handle, "script", data)["exit_code"] == 0
    assert (machine.home / "count").read_text() == "run\n"


@LINUX
def test_cached_success_does_not_certify_a_different_disk(cloud, machine, setup_transport):
    handle = cloud.lease("box")
    data = b"echo run >> count"
    assert setup(cloud.manager, handle, "script", data)["exit_code"] == 0
    jobs = machine.folder("setup").parent
    jobs.rename(jobs.with_name("previous-disk"))
    setup_transport.mark.write_text("replacement")
    answer = setup(cloud.manager, handle, "script", data)
    assert answer["state"] == "unknown" and answer["reason"] == "setup_disk_changed"
    assert answer["next_argv"][-2:] == ["down", handle]
    assert (machine.home / "count").read_text() == "run\n"

    # Once admitted as a fresh lease, the replacement needs its own setup.
    from dot_bridge.compute_fleet_look import change

    replacement = cloud.lease("replacement")
    change(cloud.manager, replacement, lambda member: member.update(workspace_id="replacement"))
    assert setup(cloud.manager, replacement, "script", data)["exit_code"] == 0
    assert (machine.home / "count").read_text() == "run\nrun\n"


@LINUX
def test_setup_deadline_applies_on_the_machine(cloud, machine, setup_transport):
    from dot_bridge.cli import _build_parser

    args = _build_parser().parse_args(["compute", "up", "box", "--setup", "script", "--setup-timeout", "1s"])
    handle = cloud.lease("box")
    result = setup(cloud.manager, handle, "script", b"sleep 5\necho late > late\n", timeout=args.setup_timeout)
    assert result["exit_code"] == 124 and result["timeout_s"] == 1
    from dot_bridge.msys_paths import bridge_command

    assert bridge_command(result["next_argv"]) in result["detail"]
    assert not (machine.home / "late").exists()


@LINUX
def test_bounded_setup_recovery_keeps_its_limit_after_a_lost_dispatch(cloud, machine, setup_transport, monkeypatch):
    handle = cloud.lease("box")
    ask = compute_job.ask
    script = b"sleep 5\necho late > late\n"

    def lost(manager, lease, verb, **spec):
        if verb == "start":
            return {"state": "unknown", "reason": "start_unconfirmed"}, 1
        return ask(manager, lease, verb, **spec)

    monkeypatch.setattr(compute_job, "ask", lost)
    assert setup(cloud.manager, handle, "script", script, timeout="1s")["reason"] == "start_unconfirmed"
    attempts = cloud.manager.record(handle)["compute"]["setup_requests"]
    (attempt,) = attempts.values()
    assert attempt["phase"] not in ("prepared", "sent", "sent_with_history")
    monkeypatch.setattr(compute_job, "ask", ask)
    for ref in ("dot-bridge-v0.2.1", "c83ea62b10d3"):
        older = released_setup(ref)(cloud.manager, handle, "script", script)
        assert older["state"] == "unknown" and not (machine.home / "late").exists()
    end = setup(cloud.manager, handle, "script", script)
    assert end["exit_code"] == 124 and end["timeout_s"] == 1
    assert not (machine.home / "late").exists()


@LINUX
def test_setup_can_limit_one_step_and_continue_with_the_next(cloud, machine, setup_transport):
    handle = cloud.lease("box")
    data = b'timeout --kill-after=5s 1s sh -c "sleep 5; touch late"\n[ "$?" = 124 ] && touch next-step\n'
    result = setup(cloud.manager, handle, "script", data)
    assert result["exit_code"] == 0
    assert (machine.home / "next-step").exists() and not (machine.home / "late").exists()


@LINUX
def test_timed_out_setup_collects_its_detached_child(cloud, machine, setup_transport):
    handle = cloud.lease("box")
    script = b"""setsid sh -c 'trap "" TERM; exec sleep 30' </dev/null >/dev/null 2>&1 &
echo $! > pid
exec sleep 30
"""
    result = setup(cloud.manager, handle, "script", script, timeout="1s")
    assert result["exit_code"] in (124, 137)
    child = int((machine.home / "pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


@pytest.mark.parametrize("release", ["dot-bridge-v0.2.1", "c83ea62b10d3"])
def test_previous_fleet_reader_cannot_drop_setup_deadline(cloud, tmp_path, release):
    from importlib.util import module_from_spec, spec_from_file_location

    import history
    from dot_bridge import cli
    from dot_bridge.errors import ValidationError

    script = tmp_path / "script"
    script.write_text("echo once")
    args = cli._build_parser().parse_args(
        ["compute", "up", "work", "--count", "1", "--setup", str(script), "--setup-timeout", "1s"]
    )
    fleet = compute_fleet.begin(cloud.manager, args, lambda message: None)
    source = "src/dot_bridge/compute_fleet.py"
    folder = history.unpack(tmp_path / "release", release, source)
    spec = spec_from_file_location("dot_bridge.previous_fleet", folder / source)
    previous = module_from_spec(spec)
    spec.loader.exec_module(previous)
    with pytest.raises(ValidationError, match="unsupported"):
        previous.Fleet.read(cloud.home, fleet.ident)
    recovered = compute_fleet.Fleet.read(cloud.home, fleet.ident)
    assert recovered.data["setup_timeout"] == "1s" and recovered.data["setup"] == str(script)
    assert cloud.up("--cancel", fleet.ident)[1] == 0


@LINUX
def test_explicit_bounded_setup_recovery_collects_detached_children(cloud, machine, cut_before_start, setup_transport):
    handle = cloud.lease("box")
    script = b"setsid sleep 30 </dev/null >/dev/null 2>&1 &\necho $! > pid\nsleep 30\n"
    with pytest.raises(Gone):
        setup(cloud.manager, handle, "script", script, timeout="1s")
    setup_transport.mark.unlink()
    advice = setup(cloud.manager, handle, "script", script)
    assert advice["reason"] == "setup_request_missing"
    assert not (machine.home / "pid").exists()
    job, code = follow_advice(cloud, advice)
    assert code == 0 and machine.ended(job["name"])["exit_code"] == 124
    with pytest.raises(ProcessLookupError):
        os.kill(int((machine.home / "pid").read_text()), 0)


@LINUX
def test_bounded_setup_needs_kernel_support_for_collecting_children(cloud, machine, setup_transport):
    handle = cloud.lease("box")
    machine.change += [("ctypes.CDLL(None).prctl(SUBREAPER, 1, 0, 0, 0)", "-1")]
    with pytest.raises(BridgeError) as refusal:
        setup(cloud.manager, handle, "script", b"touch started", timeout="1s")
    assert refusal.value.code == "not_started" and "kernel refused child collection" in str(refusal.value)
    assert not (machine.home / "started").exists()
    assert setup(cloud.manager, handle, "script", b"touch ordinary")["exit_code"] == 0


def test_unreadable_setup_reports_local_repair(tmp_path, capsys):
    from dot_bridge import cli

    path = tmp_path / "absent"
    assert cli.main(["--codex-home", str(tmp_path), "compute", "up", "box", "--setup", str(path), "--json"]) == 1
    error = json.loads(capsys.readouterr().out)
    assert error["reason"] == "validation_error" and error["error_class"] == "local_precondition"
    assert error["next_argv"] is None and error["argument"] == "--setup"
    assert str(path) in error["detail"] and "readable" in error["detail"]


@LINUX
def test_replacement_resume_after_confirmed_nonstart(cloud, machine, setup_transport, monkeypatch):
    from dot_bridge import compute_replace_work as work

    handle = cloud.lease("box")
    monkeypatch.setattr(work, "recorded_disk", lambda *a: ({}, {"workspace": "w"}))
    item = dict(winner="slot", candidates={"slot": {"handle": handle}}, requested_setup={"name": "setup.sh"})
    script = b"echo run >> count"
    with monkeypatch.context() as patch:
        ask = compute_job.ask

        def busy(manager, handle, verb, **options):
            if verb == "start":
                raise BridgeError("Setup busy.", code="job_runs")
            return ask(manager, handle, verb, **options)

        patch.setattr(compute_job, "ask", busy)
        with pytest.raises(BridgeError, match="Setup busy"):
            work.requested_setup(cloud.manager, item, script, None)
    work.requested_setup(cloud.manager, item, script, None)
    assert (machine.home / "count").read_text().splitlines() == ["run"]


@LINUX
def test_a_failed_supersession_can_retry_before_launch(tmp_path, monkeypatch):
    import errno
    from dot_bridge import job_remote

    request, older = "2" * 32, "1" * 32
    touch = Path.touch

    def full(path, *args, **kwargs):
        if path.name == older:
            raise OSError(errno.ENOSPC, "full")
        return touch(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "touch", full)
        with pytest.raises(OSError) as error:
            job_remote.reserve_request(tmp_path, request, [older])
        assert error.value.errno == errno.ENOSPC

    job_remote.reserve_request(tmp_path, request, [older])
    assert (tmp_path / older).exists()
    later = "3" * 32
    with pytest.raises(job_remote.Refused, match="already received"):
        job_remote.reserve_request(tmp_path, request, [later])
    assert not (tmp_path / later).exists()


@LINUX
@pytest.mark.parametrize("cut", ["start", "history_reply", "before_new_start", "lost_new_ack"])
def test_guest_orders_independent_setups(cloud, machine, setup_transport, tmp_path, monkeypatch, cut):
    import hashlib
    from dot_bridge.env_access import Environments

    handle = cloud.lease("box")
    other = Environments(tmp_path / "independent", None, None)
    other.path.parent.mkdir(parents=True)
    other._store(handle, dict(cloud.manager.record(handle)))
    old, new = b"echo first >> count", b"echo second >> count"
    ask = compute_job.ask
    delayed = []

    # Keep each upload at its own path, just as on the guest.
    def upload(manager, lease, name, data, digest):
        path = machine.home / digest
        path.write_bytes(data)
        return ["sh", str(path)]

    def send(manager, lease, verb, **spec):
        if verb == "start":
            if manager is cloud.manager and not delayed:
                delayed.append(lambda: machine(verb, **spec))
                raise Gone
            if manager is other and cut == "before_new_start":
                raise Gone
            answer = machine(verb, **spec)
            compute_job.refused(answer, manager, lease, False)
            if manager is other and cut == "lost_new_ack":
                machine.ended("setup")
                raise Gone
            return answer, 0
        answer = ask(manager, lease, verb, **spec)
        if manager is cloud.manager and verb == "setup_history" and cut == "history_reply" and not delayed:
            delayed.append(None)
            raise Gone
        return answer

    with monkeypatch.context() as patch:
        patch.setattr(compute_job, "upload_setup", upload)
        patch.setattr(compute_job, "ask", send)
        with pytest.raises(Gone):
            setup(cloud.manager, handle, "first", old)
        if cut in ("before_new_start", "lost_new_ack"):
            with pytest.raises(Gone):
                setup(other, handle, "second", new)
        else:
            assert setup(other, handle, "second", new)["exit_code"] == 0

        if late := delayed[0]:
            reply = late()
            if "started" in reply:
                machine.ended("setup")
            assert reply.get("code") == "setup_superseded", reply
        result = setup(cloud.manager, handle, "first", old)
        assert result["state"] == "not_started" and result["reason"] == "setup_superseded"
        assert hashlib.sha256(new).hexdigest() in result["detail"]
        assert result["next_argv"][-3:] == ["job", "list", handle]
    assert setup(other, handle, "second", new)["exit_code"] == 0
    assert (machine.home / "count").read_text() == "second\n"
    # Who was told and asks again wants the first script now. It runs once, and the late request still does not.
    assert setup(cloud.manager, handle, "first", old) == {"state": "ended", "exit_code": 0}
    for name in ("first", "renamed"):
        again = setup(cloud.manager, handle, name, old)
        assert again["exit_code"] == 0 and "already ran" in again["detail"] and "exit code 0" in again["detail"]
    if late:
        assert late()["code"] in ("setup_superseded", "request_used")
    assert (machine.home / "count").read_text() == "second\nfirst\n"


@LINUX
def test_old_keeper_and_delayed_old_starter_share_setup_history(machine):
    import subprocess

    tag = "dot-bridge-v0.2.4"
    project = Path(__file__).resolve().parents[3]
    if subprocess.run(["git", "cat-file", "-e", tag], cwd=project, capture_output=True).returncode:
        pytest.skip(f"The reference {tag} is unavailable.")
    released = subprocess.check_output(
        ["git", "show", tag + ":scripts/dot_bridge/src/dot_bridge/job_remote.py"], cwd=project, text=True
    )
    original = Path(compute_job.__file__).with_name("job_remote.py").read_text(encoding="utf8")
    old = [(original, released)]
    machine.change = old
    history = machine("setup_history")["history"]
    first = dict(name="setup", request_id="1" * 32, expected_history=history)
    machine.sh("echo first >> count", **first)
    machine.ended("setup")

    machine.change = ()
    assert machine("setup_request", request_id=first["request_id"])["exit_code"] == 0
    request = "2" * 32
    accepted = machine("setup_history", request_id=request, digest="a" * 64)
    # A profile without local receipts asks about the completed setup again.
    assert machine("setup_history", request_id=first["request_id"], digest="b" * 64) == accepted
    assert (
        machine.sh("echo second >> count", name="setup", request_id=request, expected_history=accepted["history"])[
            "name"
        ]
        == "setup"
    )
    machine.ended("setup")
    machine.change = old
    delayed = machine.sh("echo late >> count", name="setup", request_id="3" * 32, expected_history=history)
    assert delayed.get("code") == "setup_history_changed"
    machine.change = ()
    assert machine("setup_request", request_id=first["request_id"])["exit_code"] == 0
    assert (machine.home / "count").read_text() == "first\nsecond\n"


@LINUX
def test_setup_on_wrong_replacement_disk_cannot_displace_pending_start(
    cloud, machine, setup_transport, cut_before_start
):
    handle = cloud.lease("box")
    first = b"echo first >> count"
    with pytest.raises(Gone):
        setup(cloud.manager, handle, "first", first)
    setup_transport.mark.write_text("other")
    answer = setup(cloud.manager, handle, "second", b"echo second >> count", once_on={"workspace": "w"})
    assert answer["reason"] == "setup_disk_changed"
    setup_transport.mark.write_text("w")
    assert setup(cloud.manager, handle, "first", first)["exit_code"] == 0
    assert (machine.home / "count").read_text() == "first\n"


@LINUX
def test_retirement_knows_a_superseded_start_cannot_arrive(machine):
    request = "1" * 32
    machine("setup_history", request_id=request, digest="a" * 64)
    machine("setup_history", request_id="2" * 32, digest="b" * 64)
    assert machine("settle_starts", requests=[request], cancel=False)["missing"] == []


@LINUX
def test_displaced_attempt_stops_offering_resume_and_tracks_current_setup(cloud, machine, cut_before_start, tmp_path):
    import hashlib
    from dot_bridge.env_access import Environments, taken_name

    handle = cloud.lease("box")
    other = Environments(tmp_path / "other", None, None)
    other.path.parent.mkdir(parents=True)
    other._store(handle, dict(cloud.manager.record(handle)))
    going_on = dict(once_on={"workspace": "w"})  # As a replacement does: it repeats its one request.
    with pytest.raises(Gone):
        setup(cloud.manager, handle, "first", b"echo first >> count", **going_on)
    for data in (b"echo second >> count", b"echo third >> count"):
        assert setup(other, handle, "new", data)["exit_code"] == 0
        refused = setup(cloud.manager, handle, "first", b"echo first >> count", **going_on)
        assert refused["current_digest"] == hashlib.sha256(data).hexdigest()
        assert "--resume" not in str(taken_name(cloud.home, "box", cloud.manager.records()))
    jobs = machine.folder("setup").parent
    jobs.rename(jobs.with_name("previous-jobs"))
    assert setup(cloud.manager, handle, "first", b"echo first >> count", **going_on)["reason"] == "setup_superseded"
    assert (machine.home / "count").read_text() == "second\nthird\n"
