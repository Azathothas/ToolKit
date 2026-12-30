# SPDX-License-Identifier: 0BSD
"""One test for each finding of the first review of machine workers, on the real machine program."""

import logging
import json
import os
import subprocess
import sys
import threading
import time

import pytest

if sys.platform != "linux":
    pytest.skip("The machine side is a Linux program.", allow_module_level=True)

from machine_harness import end_host, on_host, stand_ins, tunnel_pids, until
from machine_harness import farm as farm

from dot_bridge import machine_workers, machines

SEND = "import sys;b=sys.stdin.buffer;SOURCE=b.read(int(b.readline()));exec(SOURCE)"


def test_a_machine_cannot_answer_for_another(farm):
    """A worker on m2 writes into the output of its tunnel program and guesses the calls for m1."""
    farm.add("m1", "m2")
    farm.up("m1")
    farm.up("m2")
    farm.spawn(prompt="SLEEP 4\nMODEL real")
    row = machine_workers._rows(farm.home)[0]
    turn = dict(id=row["turns"][0]["id"], seq=1, state="finished", terminal="completed", exit_code=0)
    forged = dict(workers=[dict(id=row["id"], exists=True, turns=[dict(turn, answer="FORGED", answer_bytes=6)])])
    forged.update(tunnel=True, found=False, stopped=False, worker=forged["workers"][0])
    pid = next(
        pid for pid in on_host(farm, "m2", "python3 -I -c") if os.path.samefile(f"/proc/{pid}/exe", sys.executable)
    )
    stop = threading.Event()

    def forge():
        with open(f"/proc/{pid}/fd/1", "w") as out:
            while not stop.is_set():
                for number in range(1, 60):
                    for key in (str(number), f"{number}:m1"):
                        out.write("DOT-BRIDGE-MACHINE " + json.dumps(dict(id=key, result=forged)) + "\n")
                out.flush()
                time.sleep(0.05)

    thread = threading.Thread(target=forge)
    thread.start()
    try:
        page = farm.one()
    finally:
        stop.set()
        thread.join()
    assert "FORGED" not in page["text"] and "model says real" in page["text"]


def cut_start(farm, when, prompt):
    """A start whose program dies at the moment of the launch of the runner."""
    machines.prepare(farm.home, "m1")
    row = machines.load(farm.home)["m1"]
    request = dict(op="start", worker="a" * 32, turn="b" * 32, name="w", prompt=prompt, model="m", effort="low")
    request.update(dir=row["dir"], client=row["client"])
    die = "os.kill(os.getpid(), 9)"
    lines = ["super().__init__(*a, **k)", die] if when == "after" else [die]
    patch = "import os, subprocess\nclass Cut(subprocess.Popen):\n    def __init__(self, *a, **k):\n"
    patch += "        if 'run' not in a[0]: return super().__init__(*a, **k)\n"
    patch += "".join(f"        {line}\n" for line in lines) + "subprocess.Popen = Cut\n"
    home = farm.folder / "hosts" / "m1"
    env = dict(os.environ, HOME=str(home), PATH=f"{home / 'bin'}:{os.environ['PATH']}")
    done = subprocess.run([sys.executable, "-I", "-c", patch + SEND], input=machines.message(request), env=env)
    assert done.returncode == -9
    return request


def look(farm):
    asked = dict(id="a" * 32, open=["b" * 32])
    return machines.call(farm.home, "m1", "poll", dict(workers=[asked]))["workers"][0]["turns"]


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_start_that_is_cut_off_is_never_lost_and_never_doubled(farm, when):
    farm.add("m1")
    farm.up()
    request = cut_start(farm, when, farm.count("w") + "SLEEP 2")
    if when == "after":
        until(lambda: farm.runs("w"))
        assert [turn["state"] for turn in look(farm)] == ["running"]
    again = {key: request[key] for key in ("worker", "turn", "name", "prompt", "model", "effort")}
    assert machines.call(farm.home, "m1", "start", again)["replayed"]
    until(lambda: look(farm)[0]["state"] == "finished")
    assert farm.runs("w") == 1


def test_stop_after_a_cut_start_ends_the_job(farm):
    farm.add("m1")
    farm.up()
    cut_start(farm, "after", "DETACH\nSLEEP 60")
    until(lambda: stand_ins(farm, "sleep 300"))
    reply = machines.call(farm.home, "m1", "stop", dict(worker="a" * 32, close=True))
    assert reply["stopped"] and not reply["processes_left"] and not stand_ins(farm, "")


def test_a_waiting_caller_brings_a_dead_supervisor_back(farm, monkeypatch):
    monkeypatch.setattr(machine_workers, "KEEP_S", 0.5, raising=False)
    farm.add("m1")
    farm.spawn(prompt="SLEEP 2\nMODEL late")
    farm.supervisor.close()
    farm.supervisor = None
    assert "model says late" in farm.one()["text"]


def test_two_names_for_one_host_and_a_lost_tunnel_file(farm):
    host = farm.add("m1")
    for name in ("x", "y"):
        config = farm.folder / "ssh_config"
        machines.add(farm.home, name, host="m1", ssh_config=config, directory="~/dir", client="~/bin/codex")
        farm.up(name)
        machines.prepare(farm.home, name)
    machines.remove(farm.home, "y")
    until(lambda: "y" not in farm.supervisor.value.states)
    farm.spawn("one", "x", "MODEL still there")
    assert "model says still there" in farm.one("one")["text"]
    for path in host.rglob("tunnel.json"):
        path.write_text(json.dumps(dict(port=None, generation="other", down_since=time.time())))
    farm.spawn("two", "x", "MODEL again")
    assert "model says again" in farm.one("two")["text"]


def test_activity_goes_on_after_one_large_event(farm, tmp_path):
    from dot_bridge import machine_agent as agent

    folder = agent.worker_folder(tmp_path / "m", "a" * 32, create=True)
    path = folder / "turns" / ("0001-" + "b" * 32)
    path.mkdir()
    agent.write(path / "state.json", json.dumps(dict(state="finished", started_at=1.0)))
    (path / "events.jsonl").write_text('{"n":1}\n' + json.dumps("x" * 200_000) + '\n{"n":2}\n{"n":3}\n')
    cursor, seen = None, ""
    for _ in range(4):
        news = agent.view(folder, (), cursor, True)["events"]
        cursor, seen = dict(turn=news["turn"], offset=news["offset"]), seen + news["data"]
    assert [line for line in seen.splitlines() if len(line) < 100] == ['{"n":1}', '{"n":2}', '{"n":3}']


def test_a_full_disk_does_not_keep_a_job_alive(farm, monkeypatch):
    from dot_bridge import machine_agent as agent

    farm.add("m1")
    farm.spawn(prompt="DETACH\nSLEEP 60")
    until(lambda: stand_ins(farm, "sleep 300"))
    farm.good("send", name="w", message="queued")
    row = machine_workers._rows(farm.home)[0]
    folder = str(farm.folder / "hosts/m1" / machines.load(farm.home)["m1"]["dir"].removeprefix("~/"))

    def full(*_, **__):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(agent, "write", full)
    agent.op_stop(dict(dir=folder, worker=row["id"], close=True))
    assert not stand_ins(farm, "")


def test_a_finished_turn_whose_state_was_never_written(tmp_path):
    from dot_bridge import machine_agent as agent

    folder = agent.worker_folder(tmp_path / "m", "a" * 32, create=True)
    path = folder / "turns" / ("0001-" + "b" * 32)
    path.mkdir()
    agent.write(path / "state.json", json.dumps(dict(state="running", started_at=1.0)))
    (path / "events.jsonl").write_text('{"type":"turn.completed","usage":{"input_tokens":3}}\n')
    (path / "answer.md").write_text("the answer")
    turn = agent.view(folder, ["b" * 32])["turns"][0]
    assert (turn["state"], turn["terminal"], turn["answer"]) == ("finished", "completed", "the answer")


def test_close_tells_what_a_finished_worker_left_behind(farm):
    farm.add("m1")
    farm.spawn(prompt="DETACH")
    farm.one()
    until(lambda: stand_ins(farm, "sleep 300"))
    receipt = farm.good("close", name="w")
    assert receipt["status"] == "closed" and receipt["processes_left"] == 1 and "left behind" in receipt["note"]
    farm.spawn("v")
    farm.one("v")
    farm.away()
    assert "did not answer" in farm.good("close", name="v")["note"]


def test_four_worst_answers_at_once_do_not_cut_the_tunnel(farm):
    farm.add("m1")
    farm.up()
    port = farm.supervisor.value.states["m1"]["port"]
    names = ["a", "b", "c", "d"]
    for name in names:
        farm.spawn(name, prompt=f"UNTIL {farm.folder / 'go'}\nBIG {(1 << 20) - 500}")
    farm.good("wait", names=names, timeout=0)
    (farm.folder / "go").touch()
    farm.finish(*names, include_text=False)
    rows = {row["name"]: row["turns"][0] for row in machine_workers._rows(farm.home)}
    assert all(rows[name]["answer_bytes"] > (1 << 20) - 500 for name in names)
    assert farm.supervisor.value.states["m1"]["port"] == port


def test_an_answer_that_makes_no_sense_never_reads_as_nothing_ran(farm, monkeypatch):
    farm.add("m1")
    farm.up()
    original, spoiled = machines._by_tunnel, []

    def spoil(home, name, request, *rest):
        answer = original(home, name, request, *rest)
        if request["op"] == "start" and not spoiled:
            spoiled.append(answer)
            return dict(result=dict(worker=dict(id=request["worker"], exists=True, turns="none")))
        return answer

    monkeypatch.setattr(machines, "_by_tunnel", spoil)
    row = farm.spawn(prompt=farm.count("w"))
    assert spoiled and row["submission"] == "pending"
    assert farm.one()["status"] == "completed" and farm.runs("w") == 1


def test_a_flood_from_a_machine_without_a_tunnel_is_bounded(farm, monkeypatch):
    host = farm.add("m1", python=False)
    (host / "bin" / "python3").write_text("#!/bin/sh\nyes 01234567890123456789\n")
    monkeypatch.setattr(machines, "LINE_LIMIT", 1 << 20)
    with pytest.raises(machines.BridgeError) as refused:
        machines.call(farm.home, "m1", "check", timeout=30)
    assert refused.value.code == "machine_unreachable"
    end_host(farm.folder / "hosts")


def test_a_flood_over_the_standing_connection_ends_it(farm, monkeypatch, caplog):
    from dot_bridge import machine_supervisor

    caplog.set_level(logging.INFO, logger=machine_supervisor.log.name)
    # A concurrent logging configuration can stop propagation at the package logger.
    monkeypatch.setattr(machine_supervisor.log, "handlers", [*machine_supervisor.log.handlers, caplog.handler])
    monkeypatch.setattr(machine_supervisor.log, "propagate", False)
    # One pipe write exceeds the line limit without depending on the producer's scheduling.
    monkeypatch.setattr(machine_supervisor, "FLOOD_LINES", 64)
    farm.add("m1", "m2")
    farm.up("m1")
    farm.up("m2")
    links = farm.supervisor.value.links
    first, other = links["m1"], links["m2"]
    # The guard closes its copy. Write to the actual SSH stand-in.
    (pid,) = tunnel_pids(farm.folder / "hosts" / "m1")
    with open(f"/proc/{pid}/fd/1", "wb", buffering=0) as output:
        output.write(b'DOT-BRIDGE-MACHINE {"beat":true}\n' * 65)

    until(lambda: links.get("m1") not in (None, first))
    assert "tunnel machine=m1 state=waiting reason=flood" in caplog.messages
    assert links["m2"] is other


def test_failed_state_write_releases_partial_file(tmp_path):
    import subprocess
    import sys

    source = """
import resource, signal, sys
from pathlib import Path
from dot_bridge.machine_agent import write

path = Path(sys.argv[1])
write(path, "previous")
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (4096, 4096))
try:
    write(path, b"x" * 65536)
except OSError:
    pass
assert path.read_text() == "previous"
assert list(path.parent.iterdir()) == [path]
"""
    subprocess.run([sys.executable, "-I", "-c", source, str(tmp_path / "state")], check=True)


def test_close_stops_current_work_when_closure_record_cannot_be_created(farm, monkeypatch):
    import errno
    from pathlib import Path
    from dot_bridge import machine_agent as agent

    host = farm.add("m1")
    farm.spawn(prompt="SLEEP 60")
    row = machine_workers._rows(farm.home)[0]
    root = host / machines.load(farm.home)["m1"]["dir"].removeprefix("~/")
    touch = Path.touch

    def full(path, *args, **kwargs):
        if path.name == "closed":
            raise OSError(errno.ENOSPC, "No space left on device")
        return touch(path, *args, **kwargs)

    monkeypatch.setattr(Path, "touch", full)
    assert stand_ins(farm, "exec")
    with pytest.raises(OSError, match="space"):
        agent.op_stop(dict(dir=str(root), worker=row["id"], close=True))
    assert not stand_ins(farm, "exec")


def test_prepare_replaces_a_restored_machine_token_with_loose_permissions(tmp_path, monkeypatch):
    import hashlib
    from dot_bridge import machine_agent as agent

    home = tmp_path / "client-home"
    home.mkdir()
    token = home / "token"
    previous = "1" * 64
    token.write_text(previous)
    token.chmod(0o644)
    (home / "catalog.json").write_text("{}")
    monkeypatch.setattr(agent, "require_client", lambda *_: "codex")
    monkeypatch.setattr(agent, "reach", lambda *_: (True, None))
    req = dict(dir=str(tmp_path), ca="ca", config="config", token_sha256=hashlib.sha256(previous.encode()).hexdigest())
    assert agent.op_prepare(req) == {"token_needed": True}
    new = "2" * 64
    assert agent.op_prepare(dict(req, token=new, token_sha256=hashlib.sha256(new.encode()).hexdigest()))["ready"]
    assert token.stat().st_mode & 0o777 == 0o600 and token.read_text() == new
