# SPDX-License-Identifier: 0BSD
"""Trials of the reviewer. Each test says what a user expects, so a red one shows a fault."""

import json
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("The machine side is a Linux program.", allow_module_level=True)

from machine_harness import Crew, until
from machine_harness import farm as farm

from dot_bridge import machine_rules


def model_of(crew):
    catalog = next(crew.home("m2").glob("dir/*/client-home/catalog.json"))
    return ("--model", json.loads(catalog.read_text())["models"][0]["slug"], "--effort", "low")


@pytest.fixture
def crew(farm):
    return Crew(farm, "m1", "m2")


def shim(crew, name, before="", lose=False):
    """Change the group ssh of one machine for starts only, while the file `odd` exists."""
    path, odd = crew.home(name) / "bin/ssh", crew.farm.folder / "odd"
    text = path.read_text()
    new = "data = sys.stdin.buffer.read()\n"
    new += f'odd = b\'"op": "start"\' in data and os.path.exists({str(odd)!r})\n'
    new += f"if odd:\n    import time\n    {before or 'pass'}\n"
    new += "done = subprocess.run(['sh', '-c', command], input=data, env=env, cwd=home, start_new_session=True, capture_output=True)\n"
    new += f"if odd and {lose}: sys.exit(255)\n"
    new += "sys.stdout.buffer.write(done.stdout); sys.stdout.flush(); sys.exit(done.returncode)\n"
    head = text[: text.index("sys.exit(subprocess.run")]
    path.write_text(head + new)
    odd.touch()
    return odd


def test_wait_beside_a_start_that_is_under_way(crew):
    farm = crew.farm
    odd = shim(crew, "m1", before="time.sleep(6)")
    start = crew.start("m1", "run", "m2", "part", crew.order("m1", farm.count("part") + "SLEEP 8"), *model_of(crew))
    time.sleep(2)
    wait = crew.start("m1", "wait", "--timeout", "40s")
    out, err = wait.communicate(timeout=80)
    assert start.wait(60) == 0
    odd.unlink()
    until(lambda: farm.runs("part") == 1)
    again = crew.start("m1", "wait", "--timeout", "30s").communicate(timeout=60)[0]
    said = [(row["name"], row["state"], row["code"], row["why"]) for row in json.loads(out)["ended"]]
    assert [row[1] for row in said] == ["completed"], f"FIRST WAIT {said} SECOND WAIT {again} RUNS {farm.runs('part')}"


def test_send_again_after_no_answer(crew):
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), *model_of(crew))
    crew("m1", "wait", "--timeout", "30s")
    odd = shim(crew, "m1", lose=True)
    order = crew.order("m1", farm.count("work"))
    first = crew("m1", "send", "m2", "part", order, code=1)
    odd.unlink()
    crew.start("m1", "send", "m2", "part", order).communicate(timeout=60)
    crew("m1", "wait", "--timeout", "30s")
    time.sleep(3)
    assert farm.runs("work") == 1, f"RUNS {farm.runs('work')} AFTER {first}"


def test_run_again_without_a_machine_after_no_answer(crew):
    farm = crew.farm
    odd = shim(crew, "m1", lose=True)
    order = crew.order("m1", f"{farm.count('work')}UNTIL {farm.folder / 'go'}")
    first = crew("m1", "run", "part", order, *model_of(crew), code=1)
    odd.unlink()
    out, err = crew.start("m1", "run", "part", order, *model_of(crew)).communicate(timeout=60)
    time.sleep(3)
    where = [(row["machine"], row["name"], row["state"]) for row in crew("m1", "status")["work"]]
    assert farm.runs("work") == 1, f"RUNS {farm.runs('work')} WHERE {where} AFTER {first}"


def test_two_handovers_of_one_worker(crew):
    farm = crew.farm
    work = str(farm.folder / "project")
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), "--dir", work, *model_of(crew))
    crew("m1", "wait", "--timeout", "30s")
    hold = f"{farm.count('next')}UNTIL {farm.folder / 'go'}"
    crew("m1", "send", "m2", "part", crew.order("m1", hold), "--handover")
    until(lambda: farm.runs("next") == 1)
    child = crew.start("m2", "send", "m2", "part", crew.order("m2", hold), "--handover")
    out, err = child.communicate(timeout=60)
    time.sleep(2)
    now = [(row["name"], row["state"]) for row in crew("m1", "status", "m2")["work"]]
    assert child.returncode, f"SECOND {out} WORKERS IN ONE FOLDER {now} RUNS {farm.runs('next')}"


def test_a_handover_of_a_lead_keeps_its_workers(crew):
    farm = crew.farm
    part = crew.order("m1", f"UNTIL {farm.folder / 'go'}")
    order = farm.folder / "lead.md"
    order.write_text(f"SH dot_bridge machine run m2 part {part}")
    crew.pc("run", "m1", "boss", str(order), "--lead", "--model", model_of(crew)[1])
    farm.one("boss")
    order.write_text("SH dot_bridge machine wait --timeout 5s")
    crew.pc("send", "m1", "boss", str(order), "--handover")
    text = farm.one("boss-2")["text"]
    given = [p.read_text() for p in crew.home("m1").rglob("0001-*/input.md") if "You take over" in p.read_text()][0]
    assert "None of your workers runs" not in text, f"{text} GIVEN {given}"


def test_a_machine_that_left_the_group_ends_the_wait(crew):
    crew("m1", "run", "m2", "part", crew.order("m1", "SLEEP 1"), *model_of(crew))
    (crew.home("m1") / ".local/state/dot-bridge-group/pairs").write_text(json.dumps({"m1": {}}))
    (crew.home("m2") / "alone").touch()
    seen = []
    for _ in range(2):
        child = crew.start("m1", "wait", "--timeout", "8s")
        out = child.communicate(timeout=60)[0]
        seen.append((child.returncode, out))
    table = crew.start("m1", "status").communicate(timeout=60)[0]
    assert seen[-1][0] != 75, f"WAIT {seen} STATUS {table}"


def test_a_worker_that_the_pc_closed(crew):
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", f"UNTIL {farm.folder / 'go'}"), *model_of(crew))
    crew.pc("status", "m2")
    farm.good("close", name="part", discard_unread=True)
    (row,) = crew("m1", "wait", "--timeout", "20s")["ended"]
    left = [str(p) for p in crew.home("m2").rglob("prompt.md")]
    assert row["code"] != "files_gone", f"{row} FILES {left}"


def test_an_end_that_a_dead_wait_was_told(crew):
    """The client of the lead dies (no memory) while its wait runs. The end belongs to the next turn of the lead."""
    farm = crew.farm
    part = crew.order("m1", f"UNTIL {farm.folder / 'go'}")
    order = farm.folder / "lead.md"
    order.write_text(
        f"SH dot_bridge machine run m2 part {part}\n{farm.count('boss')}SH dot_bridge machine wait --timeout 60s"
    )
    crew.pc("run", "m1", "boss", str(order), "--lead", "--model", model_of(crew)[1])
    until(lambda: farm.runs("boss") == 1)
    time.sleep(2)
    (pid,) = [int(line) for line in (farm.folder / "boss.runs").read_text().split()]
    os.kill(pid, signal.SIGKILL)
    page = farm.one("boss")
    time.sleep(1)
    (farm.folder / "go").touch()
    time.sleep(8)
    farm.good("send", name="boss", message="SH dot_bridge machine wait --timeout 20s")
    text = farm.one("boss")["text"]
    assert "worker/m2/part" in text, f"FIRST {page['reason']} THEN {text}"


def test_a_wait_whose_reader_is_gone(crew):
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", f"UNTIL {farm.folder / 'go'}"), *model_of(crew))
    child = crew.start("m1", "wait", "--timeout", "40s")
    time.sleep(2)
    child.stdout.close()
    (farm.folder / "go").touch()
    child.wait(60)
    again = crew("m1", "wait", "--timeout", "20s")
    assert again["ended"], f"EXIT {child.returncode} AGAIN {again}"


def test_one_machine_cannot_write_into_the_record_of_a_worker_elsewhere(crew):
    farm = crew.farm
    farm.spawn("good", "m1", f"UNTIL {farm.folder / 'go'}\nMODEL fine")
    until(lambda: crew.pc("status", "m1")[0]["status"] == "running")
    worker = crew.pc("status", "m1")[0]["generation_id"]
    # Any worker on m2 can make a folder. The id stands in every `machine status --json` of the group.
    root = next(crew.home("m2").glob("dir/*/tools")).parent
    fake = root / "workers" / worker
    turn = fake / "turns" / f"0001-{secrets.token_hex(16)}"
    turn.mkdir(parents=True, mode=0o700)
    by = dict(machine="m2", worker="evil")
    (fake / "worker.json").write_text(json.dumps(dict(name="good", by=by, at=time.time())))
    (turn / "request.json").write_text(json.dumps(dict(by=by, model="x", effort="low", workdir="/")))
    (turn / "state.json").write_text(json.dumps(dict(state="finished", exit_code=0, terminal="completed")))
    (turn / "prompt.md").write_text("x")
    crew.pc("status", "m2")
    (farm.folder / "go").touch()
    until(lambda: farm.tool("list", name="good")["agents"][0]["status"] not in ("running", "queued"), 40)
    seen = farm.tool("list", name="good")["agents"][0]
    kept = {key: seen.get(key) for key in ("status", "error_code", "reason", "error", "turns")}
    assert seen["status"] == "completed", kept


def test_a_client_that_crashes_by_itself_was_not_killed():
    turn = dict(state="finished", exit_code=-signal.SIGABRT, terminal=None, log_tail="panicked at main.rs: abort")
    said = machine_rules.stop(turn, go_on="g", new="n", place="p")
    assert said[2] != "killed_on_machine", said


def test_a_handover_names_every_order_and_a_cut_turn(tmp_path, monkeypatch):
    from dot_bridge import machine_agent as agent

    monkeypatch.setenv("HOME", str(tmp_path))
    worker = secrets.token_hex(16)
    old = agent.worker_folder(agent.private(tmp_path / "r"), worker, create=True)
    for number in range(1, 26):
        turn = old / "turns" / f"{number:04d}-{secrets.token_hex(16)}"
        turn.mkdir()
        (turn / "prompt.md").write_text(f"order {number}")
        (turn / "request.json").write_text(json.dumps(dict(workdir=str(tmp_path), model="m", effort="low")))
        end = dict(state="interrupted") if number == 25 else dict(state="finished", exit_code=0, terminal="completed")
        (turn / "state.json").write_text(json.dumps(end))
        if number < 25:
            (turn / "answer.md").write_text(f"answer {number}")
    (old / "worker.json").write_text(json.dumps(dict(name="part")))
    text = agent.taken_over(tmp_path / "r", dict(handover=worker, prompt="go", name="part-2"))["prompt"]
    first = next(old.glob("turns/0001-*"))
    facts = dict(first=first.name in text, says_more="more" in text or "older" in text, cut="interrupt" in text)
    assert all(facts.values()), f"{facts} TEXT {text[:900]}"


OLD = """
import json, sys, threading
from pathlib import Path
from types import SimpleNamespace
import dot_bridge
from dot_bridge import machine_workers as mw
from dot_bridge.agents import AgentTeam
home, done = Path(sys.argv[1]), [["program", dot_bridge.__file__]]
team = AgentTeam(home, lambda: None, max_chars=1 << 20)
ctx = SimpleNamespace(cancel_event=threading.Event(), emit_progress=lambda *a: None, received_at=None, http_client=None)
def do(action, **args):
    try: out = mw.call(team, action, args, ctx)
    except Exception as exc: out = dict(raised=type(exc).__name__, text=str(exc), code=getattr(exc, "code", None))
    done.append([action, args.get("name"), json.loads(json.dumps(out, default=str))])
    return out
def end(name):
    for _ in range(15):
        out = do("wait", names=[name], timeout=2)
        if out.get("ready") or "raised" in out: return
        done.pop()
do("list")
do("result", name="part")
do("send", name="part", message="old goes on"); end("part")
do("send", name="own", message="old goes on"); end("own")
do("spawn", name="old", environment="machine", machine="m2", prompt="made by the old one"); end("old")
print("OUT" + json.dumps(done))
team.close()
"""


def test_the_earlier_program_reads_what_this_one_wrote_and_back(crew):
    """0.2.0 on the same profile and machine, with its own worker functions. 0.1.20 has no machine workers."""
    farm, who = crew.farm, model_of(crew)
    top = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True, cwd=Path(__file__).parent).strip()
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), *who)
    crew("m1", "wait", "--timeout", "30s")
    crew.pc("status", "m2")
    farm.spawn("own", "m2")
    farm.one("own")
    place = farm.folder / "v020"
    place.mkdir()
    pack = subprocess.run(
        ["git", "archive", "dot-bridge-v0.2.0", "scripts/dot_bridge/src"], cwd=top, capture_output=True, check=True
    )
    subprocess.run(["tar", "-x", "-C", str(place)], input=pack.stdout, check=True)
    env = dict(os.environ, PYTHONPATH=str(place / "scripts/dot_bridge/src"))
    argv = [sys.executable, "-P", "-c", OLD, str(farm.home)]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=160)
    assert "OUT" in done.stdout, done.stderr[-3000:]
    steps = json.loads(done.stdout.partition("OUT")[2].splitlines()[0])
    print("OLD", json.dumps(steps)[:6000])
    assert "v020" in steps[0][1]
    rows = crew("m1", "status", "m2")["work"]
    print("LEAD", [(row["name"], row["state"], row["started_by"]) for row in rows])
    print("PC", [(row["name"], row["status"], row["turn"]) for row in crew.pc("status", "m2")])
    name = next(row["name"] for row in rows if row["name"] not in ("part", "own"))
    crew("m1", "send", "m2", name, crew.order("m1", "after"))
    print("LEAD WAITS", crew("m1", "wait", "--timeout", "30s")["ended"])
    assert "message 2" in crew("m1", "answer", "m2", name)["text"]
    farm.good("send", name="old", message="new PC")
    until(lambda: farm.tool("list", name="old")["agents"][0]["status"] == "completed", 30)
    print("PC ANSWER", crew.pc("answer", "m2", "old")["text"])
    assert not [step for step in steps[2:] if "raised" in step[2]], steps


def test_the_last_answer_is_the_answer_to_the_last_message(crew):
    """A lead sends, then the PC sends with worker_send, and only then the PC looks what leads did."""
    farm = crew.farm
    farm.spawn("own", "m2")
    farm.one("own")
    crew("m1", "send", "m2", "own", crew.order("m1", "of the lead"))
    crew("m1", "wait", "--timeout", "30s")
    farm.good("send", name="own", message="newest of the PC")
    farm.one("own")
    pc, lead = crew.pc("answer", "m2", "own")["text"], crew("m1", "answer", "m2", "own")["text"]
    pc = crew.pc("answer", "m2", "own")["text"]
    assert "newest of the PC" in lead and "newest of the PC" in pc, f"PC READS {pc} LEAD READS {lead}"
