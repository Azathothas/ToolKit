# SPDX-License-Identifier: 0BSD
"""State between versions, with work that runs: the notes of an earlier lead, and the way back to 0.2.0."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("The machine side is a Linux program.", allow_module_level=True)

from machine_harness import Crew, until
from machine_harness import farm as farm
from test_rv_crew import model_of, shim
from test_rv_crew2 import FOURTH_JOIN, commit_of, pc_process, record

LEADS_BEFORE = FOURTH_JOIN  # The notes of a lead had no state yet.


@pytest.fixture
def crew(farm):
    return Crew(farm, "m1", "m2")


def earlier(folder, ref):
    """The whole bridge of an earlier version."""
    top = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True, cwd=Path(__file__).parent).strip()
    pack = subprocess.run(["git", "archive", ref, "scripts/dot_bridge"], cwd=top, capture_output=True)
    if pack.returncode:
        pytest.skip(f"This copy of the repository has no {ref}.")
    folder.mkdir()
    subprocess.run(["tar", "-x", "-C", str(folder)], input=pack.stdout, check=True)
    return folder / "scripts/dot_bridge"


def test_the_notes_of_an_earlier_lead_are_read(crew):
    farm, who = crew.farm, model_of(crew)
    old = earlier(farm.folder / "earlier", commit_of(LEADS_BEFORE)) / "src/dot_bridge"
    tools = Path(crew.program("m1")).parent
    names = ("machine_agent.py", "machine_crew.py", "machine_rules.py")
    present = {name: (tools / name).read_bytes() for name in names}
    for name in names:
        (tools / name).write_bytes((old / name).read_bytes())
    crew("m1", "run", "m2", "told", crew.order("m1", "x"), *who)
    assert crew("m1", "wait", "--timeout", "30s")["ended"][0]["name"] == "told"
    crew("m1", "run", "m2", "ended", crew.order("m1", "MODEL early"), *who)
    crew("m1", "run", "m2", "runs", crew.order("m1", f"UNTIL {farm.folder / 'go'}"), *who)
    until(lambda: crew.row("m2", "ended")["state"] == "completed")
    notes = json.loads((tools / "crew.json").read_text())
    assert set(notes) == {"m2/told", "m2/ended", "m2/runs"} and not any("sure" in note for note in notes.values())
    for name in names:
        (tools / name).write_bytes(present[name])
    assert {row["name"]: row["state"] for row in crew("m1", "status")["work"]}["runs"] == "running"
    assert [row["name"] for row in crew("m1", "wait", "--timeout", "30s")["ended"]] == ["ended"]
    assert crew("m1", "wait", "--timeout", "3s", code=75)["ended"] == []
    crew("m1", "send", "m2", "told", crew.order("m1", farm.count("more")))
    assert [row["name"] for row in crew("m1", "wait", "--timeout", "30s")["ended"]] == ["told"]
    (farm.folder / "go").touch()
    assert [row["name"] for row in crew("m1", "wait", "--timeout", "30s")["ended"]] == ["runs"]
    assert "None of your workers" in crew("m1", "wait", "--timeout", "3s")["detail"] and farm.runs("more") == 1


BACK = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1] + "/tests")
import dot_bridge
from test_fix_f import server
from test_qa_blind_fixes import make_bundle
from test_worker_plane import FakeAsb
from dot_bridge.agent_spec import worker_tool
folder, go, done = Path(sys.argv[2]), Path(sys.argv[3]), []
session = server(folder, make_bundle(FakeAsb()), result_root=folder)
def do(tool, **args):
    message = {"id": 7, "method": "tools/call", "params": {"name": worker_tool(tool), "arguments": args}}
    out = session.handle_message(message)["result"]["structuredContent"]
    done.append([tool, args.get("name"), out])
    return out
def states(): return {row["name"]: row["status"] for row in do("list")["agents"]}
def end(names):
    until = time.monotonic() + 60
    while time.monotonic() < until:
        seen = states(); done.pop()
        if all(seen[name] not in ("running", "queued") for name in names): return
        time.sleep(1)
    raise SystemExit("not ended: " + json.dumps(done)[-3000:])
before = states()
for name in ("runs", "part"): do("send", name=name, message="0.2.0 goes on")
go.touch()
end(["runs", "part"])
texts = {name: do("result", name=name)["text"] for name in before}
do("send", name="lost", message="0.2.0 sends it"); end(["lost"])
do("spawn", name="new", environment="machine", machine="m2", prompt="made by 0.2.0"); end(["new"])
for name in ("done",): do("close", name=name, discard_unread=True)
print("OUT" + json.dumps(dict(program=dot_bridge.__file__, before=before, texts=texts, steps=done), default=str))
session.close()
"""


def test_the_way_back_to_the_release_with_work_that_runs(crew):
    """Its real session on the state of this version: list, send, result, start and close, while two workers run."""
    farm, go = crew.farm, crew.farm.folder / "go"
    old = earlier(farm.folder / "earlier", "dot-bridge-v0.2.0")
    farm.spawn("done", "m2", "first")
    farm.one("done")
    farm.spawn("runs", "m2", f"{farm.count('runs')}UNTIL {go}")
    farm.good("send", name="runs", message="queued before the way back")
    crew("m1", "run", "m2", "part", crew.order("m1", f"{farm.count('part')}UNTIL {go}"), *model_of(crew))
    crew.pc("status", "m2")
    farm.spawn("lost", "m2", "x")
    farm.one("lost")
    farm.without_tunnel("m2")
    order = farm.folder / "o.md"
    order.write_text("never sent")
    child = pc_process(farm, "send", "m2", "lost", str(order))
    until(lambda: record(farm, "lost")["turns"][-1]["state"] == "preparing" and len(record(farm, "lost")["turns"]) == 2)
    child.kill()
    child.wait()
    (crew.home("m2") / "no-forward").unlink()
    (farm.supervisor.root / "wake-m2").touch()
    farm.up("m2")
    env = dict(os.environ, PYTHONPATH=str(old / "src"), DOT_BRIDGE_WORKER_SPARES="0")
    argv = [sys.executable, "-P", "-c", BACK, str(old), str(farm.folder), str(go)]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=200)
    assert "OUT" in done.stdout, done.stdout[-2000:] + done.stderr[-4000:]
    seen = json.loads(done.stdout.partition("OUT")[2].splitlines()[0])
    assert "/earlier/" in seen["program"]
    assert {name: seen["before"][name] for name in ("done", "runs", "part")} == dict(
        done="completed", runs="running", part="running"
    )
    assert "message 3" in seen["texts"]["runs"] and "0.2.0 goes on" in seen["texts"]["part"]
    assert farm.runs("runs") == farm.runs("part") == 1
    assert not [step for step in seen["steps"] if "code" in step[2]], seen["steps"]
    rows = {row["name"]: row["status"] for row in crew.pc("status", "m2")}
    assert rows == dict(runs="completed", part="completed", lost="completed", new="completed")
    assert "0.2.0 sends it" in crew.pc("answer", "m2", "lost")["text"]
    order.write_text("and forward again")
    crew.pc("send", "m2", "new", str(order))
    until(lambda: crew.pc("status", "m2")[-1]["status"] == "completed")
    assert "message 2" in crew.pc("answer", "m2", "new")["text"]


# --- one rule for a repeat, on both sides ---


def test_a_message_that_was_not_sent_stays_in_sight_and_can_be_sent_again(crew):
    farm = crew.farm
    farm.spawn("own", "m2", "the first")
    farm.one("own")
    farm.without_tunnel("m2")
    order = farm.folder / "o.md"
    order.write_text(farm.count("newest"))
    child = pc_process(farm, "send", "m2", "own", str(order))
    until(lambda: record(farm, "own")["turns"][-1]["state"] == "preparing" and len(record(farm, "own")["turns"]) == 2)
    child.kill()
    child.wait()
    until(lambda: crew.pc("status", "m2")[0].get("error_code") == "not_submitted")
    (row,) = crew.pc("status", "m2")
    assert row["reason"] == "not_sent" and "NOT SENT" in row["error"]
    assert "dot_bridge machine send m2 own FILE" in row["error"]
    page = crew.pc("answer", "m2", "own")
    assert page["error_code"] == "not_submitted" and "NOT SENT" in page["text"]
    assert crew.pc("kill", "m2", "own")["stopped"] is False  # It names a turn that the machine has.
    (crew.home("m2") / "no-forward").unlink()
    (farm.supervisor.root / "wake-m2").touch()
    farm.up("m2")
    crew.pc("send", "m2", "own", str(order))
    assert farm.one("own")["status"] == "completed" and farm.runs("newest") == 1
    assert "the first" not in crew.pc("answer", "m2", "own")["text"]


def test_a_lost_message_is_named_beside_a_later_answer_of_a_lead(crew):
    farm = crew.farm
    farm.spawn("own", "m2", "the first")
    farm.one("own")
    child = pc_process(farm, "send", "m2", "own", str(farm.folder / "o.md"))
    child.communicate()  # No such file: nothing changed.
    farm.without_tunnel("m2")
    (farm.folder / "o.md").write_text("lost")
    child = pc_process(farm, "send", "m2", "own", str(farm.folder / "o.md"))
    until(lambda: record(farm, "own")["turns"][-1]["state"] == "preparing" and len(record(farm, "own")["turns"]) == 2)
    child.kill()
    child.wait()
    (crew.home("m2") / "no-forward").unlink()
    (farm.supervisor.root / "wake-m2").touch()
    farm.up("m2")
    until(lambda: crew("m1", "list")["machines"][1]["tunnel_down_s"] is None)
    crew("m1", "send", "m2", "own", crew.order("m1", f"UNTIL {farm.folder / 'go'}"))
    until(lambda: crew.pc("status", "m2")[0]["status"] == "running")
    (row,) = crew.pc("status", "m2")
    assert row["not_sent"] == [2] and "NOT SENT" in row["warning_not_sent"]
    (farm.folder / "go").touch()
    assert crew.pc("wait", "--timeout", "30s")["ended"]
    assert "message 2" in crew.pc("answer", "m2", "own")["text"]  # The loss was read, so the answer comes last.


@pytest.mark.parametrize("arrived", [True, False])
def test_a_start_of_the_pc_after_a_lost_answer(crew, arrived):
    farm = crew.farm
    order = farm.folder / "o.md"
    order.write_text(farm.count("work"))
    if not arrived:
        farm.without_tunnel("m2")
    child = pc_process(farm, "run", "m2", "own", str(order))
    if arrived:
        until(lambda: list(crew.home("m2").glob("dir/*/workers/*/turns/0001-*")), every=0.002)
    else:
        until(lambda: (record(farm, "own") or dict(turns=[{}]))["turns"][-1].get("state") == "preparing")
    child.kill()
    child.wait()
    if not arrived:
        (crew.home("m2") / "no-forward").unlink()
        (farm.supervisor.root / "wake-m2").touch()
        farm.up("m2")
        crew.pc("status", "m2")
    again = crew.pc("run", "m2", "own", str(order))
    assert bool(again.get("replayed")) == arrived, again
    until(lambda: farm.runs("work") == 1)
    farm.one("own")
    time.sleep(1)
    assert farm.runs("work") == 1


def test_an_earlier_unanswered_order_of_a_lead_is_found_after_another_one(crew):
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), *model_of(crew))
    first, second = crew.order("m1", farm.count("first")), crew.order("m1", farm.count("second"))
    odd = shim(crew, "m1", lose=True)
    crew("m1", "send", "m2", "part", first, code=1)
    odd.unlink()
    crew("m1", "send", "m2", "part", second)
    assert "sent before" in crew("m1", "send", "m2", "part", first)["detail"]
    crew("m1", "wait", "--timeout", "30s")
    assert farm.runs("first") == farm.runs("second") == 1
    crew("m1", "send", "m2", "part", first)
    crew("m1", "wait", "--timeout", "30s")
    assert farm.runs("first") == 2


def test_a_time_limit_goes_with_a_handover_and_with_the_message_of_a_lead(crew):
    farm = crew.farm
    farm.spawn("own", "m2", "x", timeout_s=3)
    farm.one("own")
    crew("m1", "send", "m2", "own", crew.order("m1", "SLEEP 60"))
    assert crew("m1", "wait", "--timeout", "30s")["ended"][0]["code"] == "timed_out"
    crew("m1", "send", "m2", "own", crew.order("m1", "SLEEP 60"), "--handover")
    assert crew("m1", "wait", "--timeout", "30s")["ended"][0]["code"] == "timed_out"
    order = farm.folder / "o.md"
    order.write_text("SLEEP 60")
    name = crew.pc("send", "m2", "own", str(order), "--handover")["name"]
    assert farm.one(name)["error_code"] == "turn_timeout"


def test_in_a_group_the_commands_of_the_group_win(crew):
    other = crew.home("m1") / "bin/dot_bridge"
    other.write_text('#!/bin/sh\necho "own $*"\n')
    other.chmod(0o755)
    crew.farm.spawn("w", "m1", "SH dot_bridge machine list\nSH dot_bridge machine check a\nSH dot_bridge quota")
    text = crew.farm.one("w")["text"]
    assert "m2: 0 workers" in text and "own machine check a" in text and "own quota" in text
