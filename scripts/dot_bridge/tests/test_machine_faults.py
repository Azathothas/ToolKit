# SPDX-License-Identifier: 0BSD
"""Lost replies, broken and frozen connections, restarts and missing parts of a machine."""

import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("The machine side is a Linux program.", allow_module_level=True)

from machine_harness import LocalSupervisor, end_host, stand_ins, tunnel_pids, until
from machine_harness import farm as farm

from dot_bridge import machine_workers, machines
from dot_bridge.errors import BridgeError


@pytest.mark.parametrize("way", ["tunnel", "ssh"])
def test_lost_reply_of_a_start_runs_once(farm, monkeypatch, way):
    farm.add("m1")
    farm.up()
    name = "_by_tunnel" if way == "tunnel" else "_by_ssh"
    original, lost = getattr(machines, name), []

    def lose(*args):
        if way == "tunnel" or args[2]["op"] == "start":
            answer = original(*args)
            if args[2]["op"] == "start" and not lost:
                lost.append(answer)
                if way == "tunnel":
                    return None
                raise machines._unreachable("m1", "cut")
            return answer
        return original(*args)

    if way == "ssh":
        monkeypatch.setattr(machines, "_by_tunnel", lambda *_: None)
    monkeypatch.setattr(machines, name, lose)
    # The harness gives a start 12 seconds and repeats nothing in the last five. A slow first answer took ten.
    monkeypatch.setattr(machine_workers, "SUBMIT_S", 60)
    monkeypatch.setattr(machine_workers, "REPLY_S", 60)
    row = farm.spawn(prompt=farm.count("w"))
    assert "result" in lost[0] and row["submission"] == "confirmed"
    assert farm.one()["status"] == "completed" and farm.runs("w") == 1


def test_killed_ssh_process_inside_a_start(farm, monkeypatch):
    """A real cut: the process ends after the machine got the request and before the answer comes back."""
    host = farm.add("m1")
    farm.up()
    machines.prepare(farm.home, "m1")
    monkeypatch.setattr(machines, "prepare", lambda *_: (host / "lose").touch() or {})
    monkeypatch.setattr(machines, "_by_tunnel", lambda *_: None)
    row = farm.spawn(prompt=farm.count("w"))
    assert not (host / "lose").exists() and row["submission"] == "confirmed"
    assert farm.one()["status"] == "completed" and farm.runs("w") == 1


def test_connection_cut_and_machine_away_during_a_start(farm, monkeypatch):
    """The machine took the start, then it cannot be reached. A new session finds the work by its id."""
    farm.add("m1")
    original = machines.call

    def call(home, name, op, *args, **kwargs):
        if op != "start":
            return original(home, name, op, *args, **kwargs)
        original(home, name, op, *args, **kwargs)
        farm.away()
        raise machines._unreachable(name, "cut")

    monkeypatch.setattr(machines, "call", call)
    monkeypatch.setattr(machine_workers, "SUBMIT_S", 1)
    row = farm.spawn(prompt=farm.count("w") + "SLEEP 1")
    assert row["submission"] == "pending" and row["next_call"]["tool"] == "worker_wait"
    farm.session.close()
    farm.connect()
    # A wait ends on time, also while the machine has not refused yet. On a busy PC that takes more than one second.
    for _ in range(20):
        waiting = farm.good("wait", names=["w"], timeout=1)
        assert not waiting["ready"]
        if waiting["agents"][0].get("error_code"):
            break
    assert waiting["agents"][0]["error_code"] == "machine_unreachable"
    farm.back()
    page = farm.one()
    assert page["status"] == "completed" and page["turn"] == 1 and farm.runs("w") == 1


def test_start_that_never_arrived_is_fenced(farm, monkeypatch):
    farm.add("m1")
    original, sent = machines.call, []

    def call(home, name, op, *args, **kwargs):
        if op == "start":
            sent.append(args[0])
            raise machines._unreachable(name, "cut")
        return original(home, name, op, *args, **kwargs)

    monkeypatch.setattr(machines, "call", call)
    monkeypatch.setattr(machine_workers, "SUBMIT_S", 1)
    farm.spawn(prompt=farm.count("w"))
    page = farm.one()
    assert (page["status"], page["error_code"], page["submission"]) == ("failed", "not_submitted", "not_submitted")
    with pytest.raises(BridgeError) as late:  # the lost copy arrives after all
        original(farm.home, "m1", "start", sent[0])
    assert late.value.code == "not_submitted" and farm.runs("w") == 0


def test_two_copies_of_one_start(farm):
    farm.add("m1")
    farm.spawn(prompt=farm.count("w") + "SLEEP 1")
    row = machine_workers._rows(farm.home)[0]
    copy = dict(worker=row["id"], turn=row["turns"][0]["id"], name="w", prompt=farm.count("w"), interrupt=True)
    reply = machines.call(farm.home, "m1", "start", dict(copy, model="m", effort="low"))
    assert reply["replayed"] and farm.one()["status"] == "completed" and farm.runs("w") == 1


def test_restart_of_the_machine(farm):
    farm.add("m1")
    farm.spawn(prompt=farm.count("w") + "SLEEP 60")
    farm.phase("w", "working")
    until(lambda: farm.runs("w"))
    end_host(farm.folder / "hosts")  # every process of the machine ends at once
    page = farm.one()
    assert (page["status"], page["error_code"]) == ("interrupted", "interrupted")
    assert "worker_send" in page["suggested_action"] and Path(page["workdir"]).is_dir()
    farm.good("send", name="w", message="go on")
    page = farm.one()
    assert page["status"] == "completed" and "message 2" in page["text"]
    assert "previous turn was interrupted" in page["text"] and farm.runs("w") == 1


def test_turn_that_ended_before_a_conversation_existed(farm):
    farm.add("m1")
    farm.spawn(prompt="SILENT first order")
    page = farm.one()
    assert (page["status"], page["error_code"], page["exit_code"]) == ("failed", "worker_failed", 3)
    assert "refused to start" in page["text"]


@pytest.mark.parametrize(
    "options, missing",
    [(dict(companion=False), "codex-code-mode-host"), (dict(client=False, companion=False), "codex,")],
)
def test_missing_programs(farm, options, missing):
    host = farm.add("m1", **options)
    refused = farm.tool("spawn", environment="machine", machine="m1", name="w", prompt="hello")
    assert refused["code"] == "machine_client_missing" and missing in refused["error"]
    assert "--install-client" in refused["error"] and refused["retry_safe"]
    assert not farm.good("list")["agents"]  # the name is free
    report = machines.check(farm.home, "m1", wait=5)
    assert not report["ready"] and "codex-code-mode-host" in machines._text(report)
    assert host.is_dir()


def test_unknown_and_unreachable_machine(farm, monkeypatch):
    farm.add("m1")
    farm.up()
    args = dict(environment="machine", name="w", prompt="hello")
    unknown = farm.tool("spawn", **args, machine="m9")
    assert unknown["code"] == "machine_unknown" and "machine add" in unknown["error"]
    assert "Registered: m1" in farm.tool("spawn", **args)["error"]
    farm.away()
    monkeypatch.setattr(machine_workers, "SUBMIT_S", 1)
    away = farm.tool("spawn", **args, machine="m1")
    assert away["code"] == "machine_unreachable" and away["retry_safe"] and away["retryable"]
    report = machines.check(farm.home, "m1", wait=1)
    assert not report["reachable"] and not report["ready"]


def test_machine_without_python(farm):
    farm.add("m1", python=False)
    refused = farm.tool("spawn", environment="machine", machine="m1", name="w", prompt="hello")
    assert refused["code"] == "machine_not_ready" and "Python 3.10" in refused["error"]


def test_session_that_ended_inside_a_submission(farm):
    farm.add("m1")
    farm.spawn()
    farm.one()
    farm.session.close()
    path = next((farm.home / ".dot_bridge/machines/workers").glob("*.json"))
    row = json.loads(path.read_text())
    ghost = dict(row["turns"][0], turn=2, id="0" * 32, state="preparing", status="running", sender=[os.getpid(), 1.0])
    ghost = {key: ghost[key] for key in ("turn", "id", "state", "status", "sender", "submitted_at", "timeout_s")}
    row["turns"].append(ghost)
    path.write_text(json.dumps(row))
    farm.connect()
    page = farm.one()
    assert (page["turn"], page["error_code"]) == (2, "not_submitted")
    farm.good("send", name="w", message="next")
    assert farm.one()["status"] == "completed"


def test_replaced_machine(farm):
    host = farm.add("m1")
    farm.spawn(prompt="SLEEP 60")
    farm.phase("w", "working")
    end_host(farm.folder / "hosts")
    os.rename(host / "dir", host / "old")
    page = farm.one()
    assert page["error_code"] == "worker_lost" and "worker_spawn" in page["suggested_action"]
    farm.good("close", name="w")
    until(lambda: farm.supervisor.value.states["m1"]["state"] == "up")
    farm.spawn(prompt="MODEL new")  # a new token comes by itself
    assert "model says new" in farm.one()["text"]


def test_frozen_connection_moves_to_another_port(farm):
    """Packets are dropped and nothing closes. The old port stays held, and the worker does not notice."""
    host = farm.add("m1")
    go = farm.folder / "go"
    farm.spawn(prompt=farm.count("w") + f"UNTIL {go}\nMODEL late\nSLEEP 1\nMODEL later")
    until(lambda: farm.runs("w"))  # A pending receipt can come before the machine has its model list.
    until(lambda: farm.supervisor.value.states["m1"]["state"] == "up")
    port = farm.supervisor.value.states["m1"]["port"]
    (frozen,) = tunnel_pids(host)
    dump = lambda: json.loads(next(host.rglob("tunnel.json")).read_text())  # noqa: E731
    os.kill(frozen, signal.SIGSTOP)
    go.touch()
    until(lambda: farm.supervisor.value.states["m1"].get("port") not in (None, port))
    until(lambda: dump().get("port") == farm.supervisor.value.states["m1"]["port"])
    page = farm.one()
    assert "model says late" in page["text"] and "model says later" in page["text"] and farm.runs("w") == 1


def test_work_outlives_a_long_outage_of_the_pc(farm):
    host = farm.add("m1")
    # A late spawn reply can arrive after a fixed sleep has already ended.
    go = farm.folder / "go"
    farm.spawn(prompt=farm.count("w") + f"UNTIL {go}\n" + farm.count("calling") + "MODEL late")
    until(lambda: farm.runs("w"))
    (host / "down").touch()
    farm.supervisor.close()
    farm.supervisor = None
    go.touch()
    until(lambda: farm.runs("calling"))
    time.sleep(6)  # longer than the client's own patience in the stand-in
    assert stand_ins(farm, "exec")
    (host / "down").unlink()
    farm.supervisor = LocalSupervisor(farm.home)
    assert "model says late" in farm.one()["text"] and farm.runs("w") == 1


def test_close_before_a_late_start_arrives(farm):
    farm.add("m1")
    machines.prepare(farm.home, "m1")
    worker = "a" * 32
    machines.call(farm.home, "m1", "stop", dict(worker=worker, close=True))
    late = dict(worker=worker, turn="b" * 32, name="w", prompt=farm.count("w"), model="m", effort="low")
    with pytest.raises(BridgeError) as refused:
        machines.call(farm.home, "m1", "start", late)
    assert refused.value.code == "worker_closing" and farm.runs("w") == 0


def test_a_slow_answer_does_not_lose_a_newer_turn(farm):
    """The look began before the second message. Its answer cannot say anything about that turn."""
    farm.add("m1")
    farm.spawn()
    farm.one()
    mine = machine_workers.MachineWorkers.of(farm.session.team)
    row = mine.find("w")
    asked = dict(id=row["id"], open=[row["turns"][0]["id"]])
    old = machines.call(farm.home, "m1", "poll", dict(workers=[asked]))["workers"][0]
    farm.good("send", name="w", message="SLEEP 3")
    mine._merge("w", row["id"], old, asked=[row["turns"][0]["id"]])
    assert farm.good("list", name="w")["agents"][0]["status"] in ("queued", "running")
    assert farm.one()["status"] == "completed"


def test_a_look_waits_for_a_start_that_is_under_way(tmp_path):
    import fcntl
    import threading

    from dot_bridge import machine_agent as agent

    folder = agent.worker_folder(tmp_path, "a" * 32, create=True)
    seen = []
    with open(folder / "lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        thread = threading.Thread(target=lambda: seen.append(agent.view(folder, ["b" * 32])))
        thread.start()
        time.sleep(0.3)
        (folder / "turns" / ("0001-" + "b" * 32)).mkdir()
        owner = open(folder / "runner.lock", "a")  # noqa: SIM115 - held like a runner holds it
        fcntl.flock(owner, fcntl.LOCK_EX)
    thread.join(5)
    owner.close()
    assert [turn["state"] for turn in seen[0]["turns"]] == ["queued"]


def test_http_clients_need_the_command_opt_in(farm):
    farm.add("m1")
    args = dict(environment="machine", machine="m1", name="w", prompt="hello")
    with pytest.raises(BridgeError) as refused:
        machine_workers.call(farm.session.team, "spawn", args, None, commands=False)
    assert refused.value.code == "destructive_tool_disabled"
