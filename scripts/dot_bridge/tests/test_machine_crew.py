# SPDX-License-Identifier: 0BSD
"""A lead on one machine starts and follows workers on others, and the PC sees the same workers."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("The machine side is a Linux program.", allow_module_level=True)

from machine_harness import Crew, end_host, on_host, stand_ins, until
from machine_harness import farm as farm

from dot_bridge import dot_limits, machine_link, machine_workers, machines

WHO = ("--model", "m", "--effort", "low")


@pytest.fixture
def crew(farm):
    return Crew(farm, "m1", "m2")


def model_of(crew):
    """A model that the machines have in their catalog."""
    catalog = next(crew.home("m2").glob("dir/*/client-home/catalog.json"))
    return ("--model", json.loads(catalog.read_text())["models"][0]["slug"], "--effort", "low")


def test_a_lead_starts_waits_and_reads_and_the_pc_sees_the_same(crew):
    farm = crew.farm
    part = crew.order("m1", f"{farm.count('part')}MODEL the part\n")
    finished = farm.folder / "finished"

    def pc_calls():
        return [line for line in (crew.home("m2") / "calls").read_text().splitlines() if not line.endswith(" tunnel")]

    calls = pc_calls()
    order = farm.folder / "lead.md"
    order.write_text(
        f"SH dot_bridge machine run m2 part {part} --json\n"
        f"UNTIL {finished}\n"
        "SH dot_bridge machine wait --timeout 60s\n"
        "SH dot_bridge machine wait --timeout 60s\n"
        "SH dot_bridge machine answer m2 part\n"
    )
    started = crew.pc("run", "m1", "boss", str(order), "--lead", "--model", model_of(crew)[1])
    assert started["submission"] == "confirmed"
    until(
        lambda: any(
            json.loads(path.read_text()).get("terminal") == "completed"
            for path in crew.home("m2").glob("dir/*/workers/*/turns/*/state.json")
        ),
        seconds=120,
    )
    # The background supervisor may reconnect independently of the lead.
    farm.away("m2")
    farm.back("m2")
    farm.up("m2")
    finished.touch()
    text = farm.one("boss", seconds=150)["text"]
    assert "worker/m2/part" in text and "The turn finished" in text and "model says the part" in text, text
    assert "None of your workers runs" in text  # Each end is told once.
    assert farm.runs("part") == 1
    # The lead reached its worker directly. Reopening the supervisor tunnel is independent.
    assert pc_calls() == calls
    # Start, observe the finished turn, read its answer. The second wait needs no connection.
    assert (crew.home("m2") / "from-group").read_text().split() == ["m1"] * 3
    (row,) = [row for row in crew.pc("status", "m2") if row["name"] == "part"]
    assert (row["status"], row["started_by"], row["model"]) == ("completed", "boss on m1", started["model"])
    assert "model says the part" in crew.pc("answer", "m2", "part")["text"]
    order.write_text("a word from the PC")
    crew.pc("send", "m2", "part", str(order))
    until(lambda: (row := crew.row("m2", "part"))["state"] == "completed" and row["last_line"], seconds=120)
    assert "a word from the PC" in crew("m1", "answer", "m2", "part")["text"]


def test_the_order_of_a_lead_says_how_to_lead_and_to_wait_in_a_loop(crew):
    farm = crew.farm
    farm_order = farm.folder / "lead.md"
    farm_order.write_text("the work")
    crew.pc("run", "m1", "boss", str(farm_order), "--lead")
    farm.one("boss")
    (given,) = crew.home("m1").glob("dir/*/workers/*/turns/*/input.md")
    given = given.read_text()
    assert given.startswith("You lead workers on other machines of your group: m2.") and given.endswith("the work")
    assert "Wait in a loop" in given and crew.program("m1") + " machine wait" in given
    farm.good("send", name="boss", message="more")
    farm.one("boss")
    assert not [p for p in crew.home("m1").rglob("0002-*/input.md") if "You lead" in p.read_text()]
    farm.spawn("plain", "m1")
    farm.one("plain")
    assert sum("You lead" in p.read_text() for p in crew.home("m1").rglob("input.md")) == 1


def test_workers_outlive_a_killed_lead_and_it_goes_on(crew):
    farm = crew.farm
    part = crew.order("m1", f"{farm.count('part')}UNTIL {farm.folder / 'go'}\nMODEL done")
    order = farm.folder / "lead.md"
    order.write_text(f"SH dot_bridge machine run m2 part {part}\n{farm.count('boss')}SH dot_bridge machine wait")
    crew.pc("run", "m1", "boss", str(order), "--lead", "--model", model_of(crew)[1])
    until(lambda: farm.runs("boss") and farm.runs("part"))
    for pid in on_host(farm, "m1", " run ") + on_host(farm, "m1", "exec"):
        os.kill(pid, signal.SIGKILL)
    page = farm.one("boss")
    assert page["reason"] == "killed_on_machine"
    assert crew.row("m2", "part")["state"] == "running"
    (farm.folder / "go").touch()
    # The same lead in its next turn remembers what it started and waits for it without a name.
    farm.good("send", name="boss", message="SH dot_bridge machine wait --timeout 60s")
    assert "worker/m2/part" in farm.one("boss")["text"] and farm.runs("part") == 1


def test_two_leads_at_once_on_one_machine(farm):
    crew = Crew(farm, "m1", "m2", "m3")
    who = model_of(crew)
    both = [
        crew.start(name, "run", "m2", "part", crew.order(name, farm.count("part") + "SLEEP 2"), *who)
        for name in ("m1", "m3")
    ]
    done = [(child.communicate(timeout=60)[0], child.returncode) for child in both]
    assert sorted(code for _, code in done) == [0, 1], done
    (refused,) = [json.loads(out) for out, code in done if code]
    assert refused["code"] == "name_in_use" and "started by a person on m" in refused["error"]
    # Two messages at once wait in one queue, and each runs once in the same conversation.
    both = [crew.start(name, "send", "m2", "part", crew.order(name, farm.count("part"))) for name in ("m1", "m3")]
    assert [child.wait(60) for child in both] == [0, 0]
    until(lambda: crew.row("m2", "part")["state"] == "completed" and farm.runs("part") == 3)
    assert "message 3" in crew("m1", "answer", "m2", "part")["text"]


def test_a_lost_reply_of_a_start_starts_nothing_twice(crew):
    farm, ssh = crew.farm, crew.home("m1") / "bin/ssh"
    text = ssh.read_text()
    once = farm.folder / "cut"
    once.touch()
    # The machine did the work, and the connection broke before the answer came.
    cut = f"code = subprocess.run(['sh', '-c', command], env=env, cwd=home, start_new_session=True, stdout=-3).returncode if os.path.exists({str(once)!r}) else None\n"
    cut += f"if code is not None: os.unlink({str(once)!r}); sys.exit(255)\n"
    ssh.write_text(text.replace("sys.exit(subprocess.run", cut + "sys.exit(subprocess.run"))
    crew("m1", "run", "m2", "part", crew.order("m1", farm.count("part")), *model_of(crew))
    ended = crew("m1", "wait", "--timeout", "30s")["ended"]
    assert [row["name"] for row in ended] == ["part"] and farm.runs("part") == 1 and not once.exists()


def test_wait_names_the_first_of_several(farm):
    crew = Crew(farm, "m1", "m2", "m3")
    who = model_of(crew)
    crew("m1", "run", "m2", "long", crew.order("m1", f"UNTIL {farm.folder / 'go'}"), *who)
    crew("m1", "run", "m3", "short", crew.order("m1", "SLEEP 2"), *who)
    ended = crew("m1", "wait", "worker/m2/long", "worker/m3/short", "--timeout", "40s")["ended"]
    assert [(row["machine"], row["name"], row["state"]) for row in ended] == [("m3", "short", "completed")]
    begun = time.monotonic()
    nothing = crew("m1", "wait", "--timeout", "3s", code=75)
    assert nothing["ended"] == [] and "Call wait again" in nothing["detail"] and time.monotonic() - begun < 20
    (farm.folder / "go").touch()
    assert [row["name"] for row in crew("m1", "wait", "--timeout", "40s")["ended"]] == ["long"]
    assert "No worker other" in crew("m1", "wait", "worker/m2/other", "--timeout", "9s", code=1)["problems"][0]


def test_a_machine_that_is_away_for_a_moment_ends_no_wait(crew):
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", "SLEEP 1"), *model_of(crew))
    (crew.home("m2") / "alone").touch()
    child = crew.start("m1", "wait", "--timeout", "60s")
    time.sleep(8)
    assert child.poll() is None
    (crew.home("m2") / "alone").unlink()
    out, err = child.communicate(timeout=60)
    assert child.returncode == 0 and json.loads(out)["ended"][0]["state"] == "completed", (out, err)
    (crew.home("m2") / "alone").touch()
    table = crew("m1", "status", code=1)
    assert "node offline" in table["errors"]["worker/m2"] and "goes on" in table["errors"]["worker/m2"]
    assert farm.folder.is_dir()


def test_a_lead_reads_a_restart_a_limit_and_an_empty_disk(crew, monkeypatch):
    farm, who = crew.farm, model_of(crew)
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(reset_at="2026-12-29T03:36:00+00:00"))
    farm.gateway.mode = "limit"
    crew("m1", "run", "m2", "part", crew.order("m1", "MODEL x\nFAIL some words"), *who)
    (row,) = crew("m1", "wait", "--timeout", "30s")["ended"]
    assert row["code"] == "credit_limit" and "open again at 2026-12-29T03:36:00+00:00" in row["why"]
    assert row["reset_at"] == "2026-12-29T03:36:00+00:00"
    assert row["reset_in_s"] >= 0 and "remaining" in row["why"]
    farm.gateway.mode = "ok"
    crew("m1", "send", "m2", "part", crew.order("m1", farm.count("part") + "SLEEP 60"))
    until(lambda: farm.runs("part"))
    end_host(crew.home("m2"))
    for path in crew.home("m2").rglob("state.json"):
        path.write_text(path.read_text().replace(Path("/proc/sys/kernel/random/boot_id").read_text().strip(), "1" * 36))
    (row,) = crew("m1", "wait", "--timeout", "30s")["ended"]
    assert row["code"] == "machine_restarted" and "machine send m2 part FILE goes on" in row["why"]
    farm.up("m2")
    until(lambda: crew("m1", "list")["machines"][1]["tunnel_down_s"] is None)
    crew("m1", "send", "m2", "part", crew.order("m1", "MODEL after"))
    crew("m1", "wait", "--timeout", "30s")
    assert "message 3" in crew("m1", "answer", "m2", "part")["text"]
    crew("m1", "send", "m2", "part", crew.order("m1", "SLEEP 60"))
    end_host(crew.home("m2"))
    os.rename(crew.home("m2") / "dir", crew.home("m2") / "old")
    table = crew("m1", "status", code=1)
    assert [row["code"] for row in table["work"]] == ["new_disk"] and "empty disk" in table["errors"]["worker/m2"]
    (row,) = crew("m1", "wait", "--timeout", "30s")["ended"]
    assert row["code"] == "new_disk" and "NEW DISK" in row["why"]
    refused = crew("m1", "run", "m2", "next", crew.order("m1", "x"), *who, code=1)
    assert "empty disk" in refused["error"] and "machine add m2 --lease m2" in refused["error"]
    crew.prepare("m2")  # The PC sets it up again by itself at its next start there.
    crew("m1", "run", "m2", "next", crew.order("m1", "MODEL x"), *who)
    assert crew("m1", "wait", "--timeout", "30s")["ended"][0]["state"] == "completed"


def test_a_lead_starts_work_through_a_half_minute_tunnel_cut(crew):
    farm = crew.farm
    closed = farm.without_tunnel("m2")
    order = crew.order("m1", farm.count("part") + "MODEL ready")
    with crew.start("m1", "run", "m2", "part", order, *model_of(crew)) as child:
        until((crew.home("m2") / "from-group").exists)
        with pytest.raises(subprocess.TimeoutExpired):
            child.wait(timeout=30)
        assert not farm.runs("part")
        closed.unlink()
        (farm.supervisor.root / "wake-m2").touch()
        out, err = child.communicate(timeout=40)
        assert child.returncode == 0, (out, err)
    assert crew("m1", "wait", "--timeout", "30s")["ended"][0]["state"] == "completed"
    assert "model says ready" in crew("m1", "answer", "m2", "part")["text"] and farm.runs("part") == 1


def test_a_machine_without_its_tunnel_says_so(crew):
    farm, who = crew.farm, model_of(crew)
    crew("m1", "run", "m2", "part", crew.order("m1", f"UNTIL {farm.folder / 'go'}\nMODEL late"), *who)
    farm.without_tunnel("m2")
    until(lambda: "no tunnel to the PC" in crew.row("m2", "part")["why"])
    assert crew("m1", "list")["machines"][1]["tunnel_down_s"] is not None
    refused = crew("m1", "run", "m2", "two", crew.order("m1", farm.count("two")), *who, code=1)
    assert refused["code"] == "machine_tunnel_down" and "machine check m2" in refused["error"]
    assert not farm.runs("two") and [row["name"] for row in crew("m1", "status", "m2")["work"]] == ["part"]


def test_kill_keeps_the_conversation_and_the_pc_reads_the_end(crew):
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", farm.count("part") + "DETACH\nSLEEP 60"), *model_of(crew))
    until(lambda: farm.runs("part") and stand_ins(farm, "sleep 300"))
    assert crew("m1", "kill", "m2", "part")["stopped"] and not stand_ins(farm, "")
    assert "None of your workers" in crew("m1", "wait", "--timeout", "5s")["detail"]
    (row,) = crew.pc("status", "m2")
    assert (row["status"], row["reason"], row["started_by"]) == ("cancelled", "stopped", "a person on m1")
    crew("m1", "send", "m2", "part", crew.order("m1", "again"))
    ended = crew.pc("wait", "--timeout", "30s")["ended"]
    assert [(row["name"], row["state"]) for row in ended] == [("part", "completed")]
    assert crew.pc("wait", "--timeout", "3s") == dict(ended=[], detail="No worker runs, and each end was told.")
    assert "message 2" in crew.pc("answer", "m2", "part")["text"]


def test_the_pc_takes_a_name_that_it_uses_elsewhere(crew):
    farm = crew.farm
    farm.spawn("part", "m1")
    farm.one("part")
    crew("m1", "run", "m2", "part", crew.order("m1", "MODEL other"), *model_of(crew))
    crew("m1", "wait", "--timeout", "30s")
    (row,) = crew.pc("status", "m2")
    assert (row["name"], row["name_on_machine"]) == ("part.m2", "part")
    assert "model says other" in crew.pc("answer", "m2", "part")["text"]
    assert "message 1" in crew.pc("answer", "m1", "part")["text"]
    # The PC cannot take a name that a lead has on that machine, and gets it back after a close.
    crew("m1", "run", "m2", "own", crew.order("m1", "x"), *model_of(crew))
    taken = farm.tool("spawn", environment="machine", machine="m2", name="own", prompt="x")
    assert taken["code"] == "name_in_use" and "a person on m1" in taken["error"]
    crew("m1", "wait", "--timeout", "30s")
    crew.pc("status", "m2")
    assert farm.good("close", name="own", discard_unread=True)["name_free"]
    farm.spawn("own", "m2")
    farm.one("own")


def test_a_worker_of_an_earlier_version_goes_on_beside_a_new_one_with_its_name(crew):
    farm = crew.farm
    farm.spawn("part", "m2")
    farm.one("part")
    (note,) = crew.home("m2").rglob("worker.json")
    note.unlink()
    assert len(crew("m1", "status", "m2")["work"]) == 1  # A lead sees it, under the start of its id.
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), *model_of(crew))
    farm.good("send", name="part", message="go on")
    assert "message 2" in farm.one("part")["text"]


def test_the_table_of_the_pc_says_that_a_machine_is_away(crew, monkeypatch):
    from contextlib import nullcontext

    from dot_bridge import compute_job, machine_work

    monkeypatch.setattr(machine_work, "manager_for", lambda *a: nullcontext())
    monkeypatch.setattr(compute_job, "running_leases", lambda *a: [])
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), *model_of(crew))
    crew("m1", "wait", "--timeout", "30s")
    assert [(row["machine"], row["name"], row["started_by"]) for row in crew.pc("status")["work"]] == [
        ("m2", "part", "a person on m1")
    ]
    crew.farm.away("m2")
    table = crew.pc("status", code=1)
    assert [row["name"] for row in table["work"]] == ["part"] and "last look" in table["errors"]["worker/m2"]
    assert "worker/m1" not in table["errors"]


def test_a_name_that_was_closed_while_the_machine_was_away(farm):
    farm.add("m1")
    farm.spawn()
    farm.one()
    farm.away()
    assert "did not answer" in farm.good("close", name="w")["note"]
    farm.back()
    farm.up()
    farm.spawn(prompt="second")
    assert "last: second" in farm.one()["text"]


def test_a_lead_never_sees_a_token_of_another_machine(crew):
    farm = crew.farm
    secrets = {name: next(crew.home(name).glob("dir/*/client-home/token")).read_bytes() for name in ("m1", "m2")}
    order = farm.folder / "lead.md"
    order.write_text(
        f"SH dot_bridge machine run m2 part {crew.order('m1', 'MODEL x')}\nSH dot_bridge machine wait\n"
        "SH dot_bridge machine status --json\nSH dot_bridge machine list"
    )
    crew.pc("run", "m1", "boss", str(order), "--lead", "--model", model_of(crew)[1])
    assert "worker/m2/part" in farm.one("boss")["text"]
    held = b"".join(p.read_bytes() for p in crew.home("m1").rglob("*") if p.is_file() and p.stat().st_size < 1 << 20)
    assert secrets["m1"] in held and secrets["m2"] not in held and farm.gateway.token.encode() not in held


def test_without_a_group_and_with_a_wrong_name(farm):
    farm.add("m1")
    farm.up()
    machines.prepare(farm.home, "m1")
    order = farm.folder / "lead.md"
    order.write_text("x")
    from dot_bridge.cli import main

    assert main(["--codex-home", str(farm.home), "machine", "run", "m1", "boss", str(order), "--lead"]) == 1
    assert not machine_workers._rows(farm.home)  # The name is free again.
    home = farm.folder / "hosts/m1"
    env = dict(os.environ, HOME=str(home))
    (program,) = home.glob("dir/*/tools/dot_bridge")
    done = subprocess.run([program, "machine", "status"], env=env, capture_output=True, text=True)
    assert done.returncode == 1 and "compute group NAME --join TEAM" in done.stderr
    # Everything else belongs to a dot_bridge that somebody installed there.
    other = home / "bin/dot_bridge"
    other.write_text('#!/bin/sh\necho "own $*"\n')
    other.chmod(0o755)
    env["PATH"] = f"{program.parent}:{home / 'bin'}:/usr/bin:/bin"
    assert subprocess.run([program, "quota", "x"], env=env, capture_output=True, text=True).stdout == "own quota x\n"
    other.unlink()
    assert subprocess.run([program, "quota"], env=env, capture_output=True).returncode == 2


def test_wrong_machine_model_and_settings(crew):
    order = crew.order("m1", "x")
    assert "It has: m1, m2" in crew("m1", "run", "m9", "part", order, code=1)["error"]
    assert (
        "No model none" in crew("m1", "run", "m2", "part", order, "--model", "none", "--effort", "low", code=1)["error"]
    )
    assert "--model MODEL" in crew("m1", "run", "m2", "part", order, code=1)["error"]
    assert crew("m1", "send", "m2", "part", order, code=1)["code"] == "unknown_id"
    assert crew("m1", "status")["work"] == []


def test_the_tool_of_the_client_takes_the_same_words(crew):
    who = model_of(crew)
    env = dict(os.environ, HOME=str(crew.home("m1")), PATH=f"{crew.home('m1') / 'bin'}:/usr/bin:/bin")
    program = Path(crew.program("m1")).with_name("machine_crew.py")
    pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    child = subprocess.Popen([sys.executable, "-IB", str(program), "mcp"], env=env, **pipes)

    def ask(number, method, **params):
        child.stdin.write(json.dumps(dict(jsonrpc="2.0", id=number, method=method, params=params)) + "\n")
        child.stdin.flush()
        reply = json.loads(child.stdout.readline())
        assert reply["id"] == number
        return reply["result"]

    def tool(number, *args, **more):
        return ask(number, "tools/call", name="machine", arguments=dict(args=list(args), **more))

    assert ask(1, "initialize", protocolVersion="2025-06-18")["capabilities"] == dict(tools={})
    child.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
    (only,) = ask(2, "tools/list")["tools"]
    assert only["name"] == "machine" and "wait in a loop" in only["description"]
    started = tool(3, "run", "m2", "part", "-", *who, prompt="MODEL by the tool")
    assert not started["isError"], started
    assert "worker/m2/part" in tool(4, "wait", "--timeout", "30s")["content"][0]["text"]
    assert "model says by the tool" in tool(5, "answer", "m2", "part")["content"][0]["text"]
    assert tool(6, "answer", "m2", "nobody")["isError"]
    child.stdin.close()
    assert child.wait(10) == 0


def test_only_a_lead_gets_the_tool_and_every_worker_the_command(crew):
    farm = crew.farm
    order = farm.folder / "lead.md"
    order.write_text(farm.count("boss") + "SLEEP 30")
    crew.pc("run", "m1", "boss", str(order), "--lead")
    farm.spawn("plain", "m1", farm.count("plain") + "SLEEP 30")
    until(lambda: farm.runs("boss") and farm.runs("plain"))
    lines = {("mcp_servers.dot_bridge_machines" in line) for line in stand_ins(farm, "--json")}
    assert lines == {True, False}
    for pid in on_host(farm, "m1", "--json"):
        path = dict(v.split("=", 1) for v in Path(f"/proc/{pid}/environ").read_text().split("\0") if "=" in v)["PATH"]
        assert path.split(":")[0] == str(Path(crew.program("m1")).parent)


def test_the_two_boot_lines_are_one():
    from dot_bridge import compute_group, group_door, machine_agent, machine_crew

    assert machine_crew.BOOT == machine_link.BOOT
    # The group writes these files, and a lead reads them.
    assert compute_group.PLACE == "~/" + machine_agent.GROUP
    # group_door took the home of whoever imported it first, and that can be another test.
    assert group_door.TOP.as_posix().endswith("/" + machine_agent.GROUP)
    source = Path(group_door.__file__).read_text(encoding="utf8")
    assert 'TOP / "pairs"' in source and '("authorized_keys", "known_hosts", "name")' in source


def test_a_machine_cannot_fill_the_records_of_the_pc(crew, monkeypatch):
    monkeypatch.setattr(machine_workers, "LEARN_MAX", 1)
    for name in ("a", "b"):
        crew("m1", "run", "m2", name, crew.order("m1", "x"), *model_of(crew))
    assert len(crew.pc("status", "m2")) == 1 and len(crew.pc("status", "m2")) == 1


@pytest.fixture
def four_cpus():
    """A machine takes one heavy worker for each 4 CPUs. With 8 of them, one more was not too much."""
    own = os.sched_getaffinity(0)
    os.sched_setaffinity(0, sorted(own)[:4])
    yield
    os.sched_setaffinity(0, own)


def test_run_without_a_machine_takes_the_idle_one(four_cpus, farm):
    """Heavy work spreads over the machines first, and light work shares one."""
    crew = Crew(farm, "m1", "m2", "m3")
    who, hold = model_of(crew), f"UNTIL {farm.folder / 'go'}"
    first = crew("m1", "run", "a", crew.order("m1", hold), *who)
    second = crew("m1", "run", "b", crew.order("m1", hold), *who)
    third = crew("m1", "run", "c", crew.order("m1", hold), "--light", *who)
    assert len({row["machine"] for row in (first, second, third)}) == 3
    assert first["placement"]["used"] == 0 and "load" in first["placement"]["why"]
    assert f"on {len(os.sched_getaffinity(0))} CPUs" in first["placement"]["why"]
    fourth = crew("m1", "run", "d", crew.order("m1", hold), "--light", *who)
    assert fourth["machine"] == third["machine"] and fourth["placement"]["used"] == 1
    # One heavy worker for each four processors. All three names are this computer, which can have more than seven.
    last = crew("m1", "run", "e", crew.order("m1", hold), *who)
    for number in range(3 * (os.cpu_count() or 1) // 4):
        if last["placement"]["full"]:
            break
        last = crew("m1", "run", f"more{number}", crew.order("m1", hold), *who)
    assert last["placement"]["full"] and "one more" in last["placement"]["why"]


def test_two_leads_at_once_do_not_choose_the_same_idle_machine(farm):
    crew = Crew(farm, "m1", "m2")
    who, hold = model_of(crew), f"UNTIL {farm.folder / 'go'}"
    both = [crew.start(at, "run", name, crew.order(at, hold), *who) for at, name in (("m1", "a"), ("m2", "b"))]
    done = [json.loads(child.communicate(timeout=60)[0]) for child in both]
    assert {row["machine"] for row in done} == {"m1", "m2"}, done


def test_the_pc_counts_the_workers_of_a_lead_when_it_chooses(crew, monkeypatch):
    from types import SimpleNamespace

    from dot_bridge import work_placement

    farm, who = crew.farm, model_of(crew)
    crew("m2", "run", "m1", "a", crew.order("m2", f"UNTIL {farm.folder / 'go'}"), *who)
    manager = SimpleNamespace(home=farm.home, records=dict)
    choice = work_placement.choose(manager, True)
    assert choice["machine"] == "m2", choice
    crew("m1", "run", "m2", "b", crew.order("m1", f"UNTIL {farm.folder / 'go'}"), "--light", *who)
    assert work_placement.choose(manager, True, light=True)["machine"] == "m2"


def test_the_rank_of_machines():
    from dot_bridge.machine_rules import HEAVY, LIGHT, rank

    assert not rank(0, False, 4, 0.1, 10, "a")[0] and rank(LIGHT, False, 4, 0.1, 10, "a")[0]
    assert not rank(2 * LIGHT, True, 4, 0.1, 10, "a")[0] and rank(3 * LIGHT, True, 4, 0.1, 10, "a")[0]
    assert not rank(HEAVY, False, 8, 0.1, 10, "a")[0]
    # Something that no worker started can fill a machine too, and an unknown load is no load.
    assert rank(0, True, 4, 3.9, 10, "a")[0] and not rank(0, True, 4, None, None, "a")[0]
    assert min(rank(0, True, 4, 2.0, 10, "a"), rank(0, True, 4, 0.1, 10, "b"))[-1] == "b"


def test_a_handover_starts_a_new_worker_in_the_same_folder(crew):
    """The table shows what each request of a long conversation costs, and a new worker goes on without it."""
    farm, who = crew.farm, model_of(crew)
    work = farm.folder / "project"
    git = f"git -C {work} -c user.name=t -c user.email=t@t"
    text = f"SH git init -q {work} && {git} commit -q --allow-empty -m begun && echo x > {work}/changed\nTOKENS 669000"
    crew("m1", "run", "m2", "part", crew.order("m1", text), "--dir", str(work), *who)
    crew("m1", "wait", "--timeout", "30s")
    assert crew.row("m2", "part")["request_tokens"] == 669000
    env = dict(os.environ, HOME=str(crew.home("m1")), PATH=f"{crew.home('m1') / 'bin'}:/usr/bin:/bin")
    table = subprocess.run([crew.program("m1"), "machine", "status"], env=env, capture_output=True, text=True).stdout
    assert "669,000 LONG" in table and "--handover" in table
    new = crew("m1", "send", "m2", "part", crew.order("m1", "MODEL the next step"), "--handover")
    assert (new["name"], new["workdir"]) == ("part-2", str(work))
    crew("m1", "wait", "--timeout", "30s")
    answer = crew("m1", "answer", "m2", "part-2")["text"]
    assert "message 1 in " + str(work) in answer and "model says the next step" in answer
    (given,) = [p for p in crew.home("m2").rglob("0001-*/input.md") if "You take over" in p.read_text()]
    given = given.read_text()
    old = next(line.partition(": ")[2] for line in given.splitlines() if line.startswith("Its last answer"))
    assert "message 1" in Path(old).read_text() and "?? changed" in given and "begun" in given
    assert given.endswith("Your order:\n\nMODEL the next step") and "TOKENS 669000" not in given
    # The old conversation stays, and the PC can do the same with a worker that a lead started.
    assert crew.row("m2", "part")["state"] == "completed"
    order = farm.folder / "next.md"
    order.write_text("MODEL from the PC")
    assert crew.pc("status", "m2")[0]["request_tokens"] == 669000
    third = crew.pc("send", "m2", "part-2", str(order), "--handover")
    assert (third["name"], third["took_over"], third["workdir"]) == ("part-3", "part-2", str(work))
    assert "model says from the PC" in farm.one("part-3")["text"]
    farm.good("send", name="part-3", message="more")
    farm.one("part-3")
    assert sum("You take over" in p.read_text() for p in crew.home("m2").rglob("input.md")) == 2


def test_two_workers_never_get_one_folder_by_a_handover(crew):
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", f"UNTIL {farm.folder / 'go'}"), *model_of(crew))
    refused = crew("m1", "send", "m2", "part", crew.order("m1", farm.count("next")), "--handover", code=1)
    assert "still works in that folder" in refused["error"] and not farm.runs("next")
    farm.spawn("own", "m1", f"UNTIL {farm.folder / 'go'}")
    order = farm.folder / "next.md"
    order.write_text(farm.count("next"))
    from dot_bridge.cli import main

    assert main(["--codex-home", str(farm.home), "machine", "send", "m1", "own", str(order), "--handover"]) != 0
    assert not farm.runs("next")


def test_the_names_after_a_handover():
    from dot_bridge.machine_rules import successors

    assert successors("part")[:2] == ["part-2", "part-3"] and successors("part-2")[0] == "part-3"
    assert successors("fix-2026")[0] == "fix-2026-2" and len(successors("x" * 64)[-1]) <= 64


# --- after the review: never twice, and unknown is a state of its own ---


def cut(crew, name, arrives):
    """The next start from this machine gets no answer, whether it arrived or not. Returns the switch."""
    from test_rv_crew import shim

    return shim(crew, name, before="pass" if arrives else "sys.exit(255)", lose=True)


def test_a_start_that_never_arrived_is_told_once_and_can_be_repeated(crew):
    farm = crew.farm
    odd, order = cut(crew, "m1", False), crew.order("m1", farm.count("part"))
    first = crew("m1", "run", "m2", "part", order, *model_of(crew), code=1)
    assert first["code"] == "start_unknown" and first["retryable"] and "may be running" in first["error"]
    assert "machine status m2" in first["error"]
    odd.unlink()
    (row,) = crew("m1", "wait", "--timeout", "30s")["ended"]
    assert row["code"] == "never_started" and "cannot arrive late" in row["why"]
    assert "None of your workers" in crew("m1", "wait", "--timeout", "5s")["detail"]
    crew("m1", "run", "m2", "part", order, *model_of(crew))
    assert crew("m1", "wait", "--timeout", "30s")["ended"][0]["state"] == "completed" and farm.runs("part") == 1


def test_an_unanswered_start_is_unknown_until_the_machine_has_spoken(crew):
    farm = crew.farm
    odd, order = cut(crew, "m1", True), crew.order("m1", f"{farm.count('part')}UNTIL {farm.folder / 'go'}")
    crew("m1", "run", "m2", "part", order, *model_of(crew), code=1)
    (crew.home("m2") / "alone").touch()
    table = crew("m1", "status", code=1)
    assert [(row["name"], row["state"], row["code"]) for row in table["work"]] == [("part", "unknown", "start_unknown")]
    other = crew("m1", "send", "m2", "part", crew.order("m1", farm.count("more")), code=1)
    assert other["code"] == "start_unknown" and "Nothing new was sent" in other["error"]
    waited = crew("m1", "wait", "--timeout", "4s", code=75)
    assert waited["ended"] == [] and "may be running" in waited["problems"][-1]
    (crew.home("m2") / "alone").unlink()
    odd.unlink()
    assert crew.row("m2", "part")["state"] == "running"
    again = crew("m1", "run", "m2", "part", order, *model_of(crew))
    assert "Nothing was started twice" in again["detail"] and farm.runs("part") == 1 and not farm.runs("more")
    (farm.folder / "go").touch()
    assert [row["name"] for row in crew("m1", "wait", "--timeout", "30s")["ended"]] == ["part"]
    # Its end was read. From here on the same words are a new order.
    message = crew.order("m1", farm.count("again"))
    crew("m1", "send", "m2", "part", message)
    crew("m1", "send", "m2", "part", message)
    crew("m1", "wait", "--timeout", "30s")
    until(lambda: farm.runs("again") == 2)


def test_the_table_shows_a_start_that_is_under_way(crew):
    from test_rv_crew import shim

    odd = shim(crew, "m1", before="time.sleep(8)")
    child = crew.start("m1", "run", "m2", "part", crew.order("m1", "x"), *model_of(crew))
    time.sleep(2)
    (row,) = crew("m1", "status")["work"]
    assert (row["name"], row["state"]) == ("part", "starting") and "under way" in row["why"]
    assert child.wait(60) == 0
    odd.unlink()


def test_a_refusal_after_a_lost_try_shuts_the_door_for_the_lost_one(crew):
    """The first copy still waits for its tunnel on the machine. The second one is refused, and nothing may begin then."""
    farm, ssh = crew.farm, crew.home("m1") / "bin/ssh"
    once, late = farm.folder / "once", farm.folder / "late"
    text = ssh.read_text()
    head = text[: text.index("sys.exit(subprocess.run")]
    ssh.write_text(
        head
        + "data = sys.stdin.buffer.read()\n"
        + f"once, late = {str(once)!r}, {str(late)!r}\n"
        + 'if b\'"op": "start"\' in data and os.path.exists(once):\n'
        + "    os.unlink(once); open(late, 'wb').write(data); sys.exit(255)\n"
        + "done = subprocess.run(['sh', '-c', command], input=data, env=env, cwd=home, start_new_session=True)\n"
        + "sys.exit(done.returncode)\n"
    )
    once.touch()
    farm.without_tunnel("m2")
    refused = crew("m1", "run", "m2", "part", crew.order("m1", farm.count("part")), *model_of(crew), code=1)
    assert refused["code"] == "machine_tunnel_down"
    (crew.home("m2") / "no-forward").unlink()
    (farm.supervisor.root / "wake-m2").touch()
    farm.up("m2")
    until(lambda: crew("m1", "list")["machines"][1]["tunnel_down_s"] is None)
    env = dict(os.environ, HOME=str(crew.home("m2")), PATH=f"{crew.home('m2') / 'bin'}:/usr/bin:/bin")
    from dot_bridge.machine_crew import BOOT

    said = subprocess.run(["sh", "-c", BOOT], input=late.read_bytes(), env=env, capture_output=True).stdout
    assert b"not_submitted" in said and not farm.runs("part")


def test_a_handover_without_an_answer_is_repeated_and_not_doubled(crew):
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), *model_of(crew))
    crew("m1", "wait", "--timeout", "30s")
    odd, order = cut(crew, "m1", True), crew.order("m1", f"{farm.count('next')}UNTIL {farm.folder / 'go'}")
    crew("m1", "send", "m2", "part", order, "--handover", code=1)
    odd.unlink()
    assert crew("m1", "send", "m2", "part", order, "--handover")["name"] == "part-2"
    until(lambda: farm.runs("next"))
    assert farm.runs("next") == 1 and len(crew("m1", "status")["work"]) == 2


def test_the_line_of_a_handover_never_works_in_one_folder_together(crew):
    farm, who = crew.farm, model_of(crew)
    work, hold = str(farm.folder / "project"), f"UNTIL {farm.folder / 'go'}"
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), "--dir", work, *who)
    crew("m1", "wait", "--timeout", "30s")
    crew("m1", "send", "m2", "part", crew.order("m1", hold), "--handover")
    refused = crew("m1", "send", "m2", "part", crew.order("m1", farm.count("old")), code=1)
    assert "part-2 works in" in refused["error"] and not farm.runs("old")
    order = farm.folder / "pc.md"
    order.write_text(farm.count("old"))
    from dot_bridge.cli import main

    for extra in ([], ["--handover"]):
        assert main(["--codex-home", str(farm.home), "machine", "send", "m2", "part", str(order), *extra]) != 0
    assert not farm.runs("old")
    # A stranger in the same folder is the wish of the user, and it is said.
    beside = crew("m1", "run", "m2", "guest", crew.order("m1", hold), "--dir", work, *who)
    assert "part-2" in beside["warning"]
    row = farm.spawn("own", "m2", hold, workdir=work)
    assert "guest" in row["warning"] and "part-2" in row["warning"]
    (farm.folder / "go").touch()
    until(lambda: all(row["state"] == "completed" for row in crew("m1", "status")["work"]))
    crew("m1", "send", "m2", "part", crew.order("m1", farm.count("old")), "--handover")
    given = [p.read_text() for p in crew.home("m2").rglob("0001-*/input.md") if "since then" in p.read_text()]
    assert given and "part-2 has worked in this folder since then" in given[0]


def test_a_repeated_start_still_names_who_works_in_the_folder(crew, monkeypatch):
    """The first answer was lost on the way. The repetition found the turn there and said nothing of the others."""
    from dot_bridge import machines
    from dot_bridge.errors import BridgeError

    farm, call, starts = crew.farm, machines.call, []
    work, hold = str(farm.folder / "project"), f"UNTIL {farm.folder / 'go'}"
    crew("m1", "run", "m2", "guest", crew.order("m1", hold), "--dir", work, *model_of(crew))

    def cut(home, name, op, *args, **options):
        reply = call(home, name, op, *args, **options)
        if op == "start":
            starts.append(reply)
            if len(starts) == 1:
                raise BridgeError("The connection was cut.", code="machine_unreachable")
        return reply

    monkeypatch.setattr(machines, "call", cut)
    row = farm.spawn("own", "m2", hold, workdir=work)
    assert len(starts) == 2 and starts[1]["replayed"]
    assert "guest" in row["warning"]
    (farm.folder / "go").touch()


def test_a_lead_reads_the_ends_of_the_workers_that_it_took_over(crew):
    farm = crew.farm
    order = farm.folder / "lead.md"
    order.write_text(f"SH dot_bridge machine run m2 part {crew.order('m1', 'UNTIL ' + str(farm.folder / 'go'))}")
    crew.pc("run", "m1", "boss", str(order), "--lead", "--model", model_of(crew)[1])
    farm.one("boss")
    order.write_text(f"SH touch {farm.folder / 'go'}\nSH dot_bridge machine wait --timeout 40s")
    crew.pc("send", "m1", "boss", str(order), "--handover")
    assert "worker/m2/part  completed" in farm.one("boss-2")["text"]
    (given,) = [p.read_text() for p in crew.home("m1").rglob("0001-*/input.md") if "You take over" in p.read_text()]
    assert "worker/m2/part" in given.partition("Your order:\n\ntouch")[0] and "whose end nobody has read" in given


def test_the_pc_does_not_send_a_message_twice_after_no_answer(crew, monkeypatch):
    farm = crew.farm
    farm.spawn("own", "m2")
    farm.one("own")
    original, lost = machines.call, []

    def call(home, name, op, *args, **kwargs):
        reply = original(home, name, op, *args, **kwargs)
        if op == "start" and not lost:
            lost.append(reply)
            raise machines._unreachable(name, "cut")
        return reply

    monkeypatch.setattr(machines, "call", call)
    monkeypatch.setattr(machine_workers, "SUBMIT_S", 1)
    order = farm.folder / "pc.md"
    order.write_text(farm.count("work"))
    first = crew.pc("send", "m2", "own", str(order))
    assert first["submission"] == "pending" and "starts nothing twice" in first["detail"]
    again = crew.pc("send", "m2", "own", str(order))
    assert again["replayed"] and "Nothing was started twice" in again["detail"]
    farm.one("own")
    assert farm.runs("work") == 1
    crew.pc("send", "m2", "own", str(order))  # Its end was read, so this is a new order.
    farm.one("own")
    assert farm.runs("work") == 2


def test_an_end_that_the_pc_could_not_print_is_told_again(crew, monkeypatch):
    from dot_bridge import cli

    farm = crew.farm
    farm.spawn("own", "m2")
    until(lambda: farm.good("list", name="own")["agents"][0]["status"] == "completed")

    def broken(*_, **__):
        raise BrokenPipeError

    with monkeypatch.context() as patch:
        patch.setattr(cli, "_emit", broken)
        cli.main(["--codex-home", str(farm.home), "machine", "wait", "--timeout", "20s"])
    assert [row["name"] for row in crew.pc("wait", "--timeout", "20s")["ended"]] == ["own"]
    assert crew.pc("wait", "--timeout", "3s")["ended"] == []


def test_worker_result_knows_a_later_message_of_a_lead(crew):
    farm = crew.farm
    farm.spawn("own", "m2")
    farm.one("own")
    crew("m1", "send", "m2", "own", crew.order("m1", "of the lead"))
    crew("m1", "wait", "--timeout", "30s")
    time.sleep(5)
    assert "of the lead" in farm.good("result", name="own")["text"]


def test_help_and_wrong_words_do_not_break_the_tool(crew):
    env = dict(os.environ, HOME=str(crew.home("m1")), PATH=f"{crew.home('m1') / 'bin'}:/usr/bin:/bin")
    program = Path(crew.program("m1")).with_name("machine_crew.py")
    calls = [dict(args=["--help"]), dict(args=["fly"]), dict(args=["run", "--help"]), dict(args="status")]
    lines = [
        json.dumps(dict(jsonrpc="2.0", id=n, method="tools/call", params=dict(name="machine", arguments=given)))
        for n, given in enumerate(calls)
    ]
    argv = [sys.executable, "-IB", str(program), "mcp"]
    child = subprocess.Popen(argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    child.stdin.write("\n".join(lines) + "\n")
    child.stdin.flush()
    said = {reply["id"]: reply["result"] for reply in (json.loads(child.stdout.readline()) for _ in calls)}
    child.stdin.close()
    assert child.wait(10) == 0
    assert not said[0]["isError"] and "wait" in said[0]["content"][0]["text"]
    assert said[1]["isError"] and "usage" in said[1]["content"][0]["text"] and said[3]["isError"]
    assert subprocess.run([crew.program("m1"), "machine", "fly"], env=env, capture_output=True).returncode == 2
