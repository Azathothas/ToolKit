# SPDX-License-Identifier: 0BSD
"""Second look of the reviewer, at the repairs. Each test says what a user expects."""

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


@pytest.fixture
def crew(farm):
    return Crew(farm, "m1", "m2")


def records(farm):
    return {json.loads(p.read_text())["name"]: p for p in (farm.home / ".dot_bridge/machines/workers").glob("*.json")}


def record(farm, name):
    found = records(farm)
    return json.loads(found[name].read_text()) if name in found else None


def pc_process(farm, *words):
    argv = [sys.executable, "-m", "dot_bridge", "--codex-home", str(farm.home), "machine", *words, "--json"]
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_a_wanted_second_run_of_a_lead(crew):
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), *model_of(crew))
    order = crew.order("m1", farm.count("work"))
    for _ in range(2):
        crew("m1", "send", "m2", "part", order)
    until(lambda: farm.runs("work") == 2)
    odd = shim(crew, "m1", lose=True)
    assert crew("m1", "send", "m2", "part", order, code=1)["code"] == "start_unknown"
    odd.unlink()
    assert "sent before" in crew("m1", "send", "m2", "part", order)["detail"]
    until(lambda: farm.runs("work") == 3)
    crew("m1", "send", "m2", "part", order)
    until(lambda: farm.runs("work") == 4)


def test_a_wanted_second_run_from_the_pc(crew):
    """The sender dies after its message has arrived. The next same message finds it, the one after that is wanted."""
    farm = crew.farm
    farm.spawn("own", "m2")
    farm.one("own")
    order = farm.folder / "o.md"
    order.write_text(farm.count("work"))
    child = pc_process(farm, "send", "m2", "own", str(order))
    until(lambda: list(crew.home("m2").glob("dir/*/workers/*/turns/0002-*")), every=0.002)
    child.kill()
    child.wait()
    turn = record(farm, "own")["turns"][-1]
    facts = [dict(state=turn["state"], unsure=turn.get("unsure"), runs=farm.runs("work"))]
    crew.pc("status", "m2")
    until(lambda: farm.runs("work") == 1)
    for _ in range(3):
        out = crew.pc("send", "m2", "own", str(order))
        time.sleep(2)
        facts.append(dict(detail=out.get("detail"), runs=farm.runs("work")))
    print("FACTS", facts)
    assert farm.runs("work") >= 2, facts


def test_the_newest_message_that_never_ran_is_not_hidden(crew):
    farm = crew.farm
    farm.spawn("own", "m2", "the first")
    farm.one("own")
    farm.without_tunnel("m2")
    order = farm.folder / "o.md"
    order.write_text("the newest")
    child = pc_process(farm, "send", "m2", "own", str(order))
    until(lambda: record(farm, "own")["turns"][-1]["state"] == "preparing" and len(record(farm, "own")["turns"]) == 2)
    child.kill()
    child.wait()
    (row,) = crew.pc("status", "m2")
    until(lambda: record(farm, "own")["turns"][-1]["state"] == "done" or crew.pc("status", "m2") is None)
    (row,) = crew.pc("status", "m2")
    seen = {key: row.get(key) for key in ("status", "turn", "error_code", "error")}
    said = crew.pc("answer", "m2", "own")
    assert row.get("error_code") == "not_submitted", (
        f"STATUS {seen} ANSWER {said['turn']} {said['text'][-80:]} {record(farm, 'own')['turns']}"
    )


def test_a_handover_of_the_pc_after_a_lost_answer(crew):
    farm = crew.farm
    farm.spawn("own", "m2")
    farm.one("own")
    order = farm.folder / "o.md"
    order.write_text(farm.count("work"))
    child = pc_process(farm, "send", "m2", "own", str(order), "--handover")
    until(lambda: farm.runs("work") == 1, every=0.01)
    child.kill()
    child.wait()
    first = record(farm, "own-2")["turns"][-1]["state"]
    time.sleep(3)
    child = pc_process(farm, "send", "m2", "own", str(order), "--handover")
    out, err = child.communicate(timeout=60)
    time.sleep(2)
    assert farm.runs("work") == 1, f"FIRST LEFT {first} RUNS {farm.runs('work')} SECOND {out[-900:]}"


def test_a_handover_beside_a_stranger_in_the_folder(crew):
    farm, who, work = crew.farm, model_of(crew), str(crew.farm.folder / "project")
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), "--dir", work, *who)
    crew("m1", "wait", "--timeout", "30s")
    other = crew("m1", "run", "m2", "tests", crew.order("m1", f"UNTIL {farm.folder / 'go'}"), "--dir", work, *who)
    plain = crew.start("m1", "send", "m2", "part", crew.order("m1", "x")).communicate(timeout=60)[0]
    until(lambda: crew.row("m2", "part")["state"] == "completed")
    child = crew.start("m1", "send", "m2", "part", crew.order("m1", "y"), "--handover")
    out = child.communicate(timeout=60)[0]
    assert child.returncode == 0, f"OTHER {other} PLAIN SEND {plain} HANDOVER {out}"


def test_an_unanswered_refusal_does_not_hide_the_running_worker(crew):
    """The lead takes a name twice by mistake, and the answer "name in use" is lost."""
    farm, who = crew.farm, model_of(crew)
    crew("m1", "run", "m2", "part", crew.order("m1", f"UNTIL {farm.folder / 'go'}"), *who)
    odd = shim(crew, "m1", lose=True)
    crew("m1", "run", "m2", "part", crew.order("m1", "another order"), *who, code=1)
    odd.unlink()
    seen = [crew.start("m1", "wait", "--timeout", "6s").communicate(timeout=60)[0] for _ in range(2)]
    (farm.folder / "go").touch()
    time.sleep(3)
    seen.append(crew.start("m1", "wait", "--timeout", "10s").communicate(timeout=60)[0])
    assert any("completed" in text for text in seen), seen


def test_an_own_installation_keeps_its_machine_commands(farm):
    from dot_bridge import machines

    farm.add("m1")
    farm.up()
    machines.prepare(farm.home, "m1")
    home = farm.folder / "hosts/m1"
    other = home / "bin/dot_bridge"
    other.write_text('#!/bin/sh\necho "own $*"\n')
    other.chmod(0o755)
    farm.spawn("w", "m1", "SH dot_bridge machine list\nSH dot_bridge machine check a")
    text = farm.one("w")["text"]
    assert "own machine list" in text and "own machine check a" in text, text


def test_a_dead_successor_blocks_nobody(crew):
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), *model_of(crew))
    crew("m1", "wait", "--timeout", "30s")
    hold = f"{farm.count('next')}UNTIL {farm.folder / 'go'}"
    crew("m1", "send", "m2", "part", crew.order("m1", hold), "--handover")
    until(lambda: farm.runs("next") == 1)
    from machine_harness import end_host

    end_host(crew.home("m2"))
    for path in crew.home("m2").rglob("state.json"):
        path.write_text(path.read_text().replace(Path("/proc/sys/kernel/random/boot_id").read_text().strip(), "1" * 36))
    farm.up("m2")
    until(lambda: crew("m1", "list")["machines"][1]["tunnel_down_s"] is None)
    crew("m1", "send", "m2", "part", crew.order("m1", farm.count("old")))
    until(lambda: farm.runs("old") == 1)
    until(lambda: crew.row("m2", "part")["state"] == "completed")
    assert crew("m1", "send", "m2", "part", crew.order("m1", "third"), "--handover")["name"] == "part-3"


# Two versions between releases. Their numbers change when the history is written again, their subjects do not.
THIRD_JOIN = "Generate the documents after the third join"
FOURTH_JOIN = "Generate the documents after the fourth join"


def commit_of(ref):
    """The one commit of this history with this subject. A tag stands for itself."""
    if " " not in ref:
        return ref
    argv = ["git", "log", "--format=%H", "-F", "--grep", ref, "HEAD"]
    found = subprocess.check_output(argv, text=True, cwd=Path(__file__).parent).split()
    assert len(found) == 1, (ref, found)
    return found[0]


BEFORE = """
import json, sys, threading
from pathlib import Path
from types import SimpleNamespace
import dot_bridge
from dot_bridge import machine_workers as mw
from dot_bridge.agents import AgentTeam
home, go = Path(sys.argv[1]), sys.argv[2]
team = AgentTeam(home, lambda: None, max_chars=1 << 20)
ctx = SimpleNamespace(cancel_event=threading.Event(), emit_progress=lambda *a: None, received_at=None, http_client=None)
def do(action, **args): return mw.call(team, action, args, ctx)
def spawn(name, text): return do("spawn", name=name, environment="machine", machine="m2", prompt=text)
spawn("ended", "made before")
for _ in range(15):
    if do("wait", names=["ended"], timeout=2)["ready"]: break
spawn("runs", "UNTIL " + go)
do("send", name="runs", message="queued before")
print("OUT", dot_bridge.__file__)
team.close()
"""


@pytest.mark.parametrize("ref", ["dot-bridge-v0.2.0", THIRD_JOIN, FOURTH_JOIN])
def test_state_of_an_earlier_version_goes_on(crew, ref):
    farm = crew.farm
    top = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True, cwd=Path(__file__).parent).strip()
    place = farm.folder / "earlier"
    place.mkdir()
    pack = subprocess.run(["git", "archive", commit_of(ref), "scripts/dot_bridge/src"], cwd=top, capture_output=True)
    assert not pack.returncode, pack.stderr
    subprocess.run(["tar", "-x", "-C", str(place)], input=pack.stdout, check=True)
    env = dict(os.environ, PYTHONPATH=str(place / "scripts/dot_bridge/src"))
    argv = [sys.executable, "-P", "-c", BEFORE, str(farm.home), str(farm.folder / "go")]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=120)
    assert "OUT" in done.stdout and "/earlier/" in done.stdout, done.stderr[-3000:]
    assert not any("seq" in turn for turn in record(farm, "ended")["turns"])
    order = farm.folder / "o.md"
    order.write_text("from the new one")
    assert {row["name"]: row["status"] for row in crew.pc("status", "m2")} == dict(ended="completed", runs="running")
    crew.pc("send", "m2", "ended", str(order))
    farm.one("ended")
    assert "from the new one" in crew.pc("answer", "m2", "ended")["text"]
    crew.pc("send", "m2", "runs", str(order))
    (farm.folder / "go").touch()
    until(lambda: crew.pc("status", "m2")[1]["status"] == "completed")
    text = crew.pc("answer", "m2", "runs")["text"]
    assert "message 3" in text and "from the new one" in text, text
    new = crew.pc("send", "m2", "runs", str(order), "--handover")
    assert new["name"] == "runs-2"
    until(lambda: crew.pc("status", "m2")[2]["status"] == "completed")
    names = {row["name"]: row["id"][:8] for row in crew("m1", "status", "m2")["work"]}
    lead = next(name for name in names if name not in ("runs-2",))
    crew("m1", "send", "m2", lead, crew.order("m1", "a lead"))
    assert crew("m1", "wait", "--timeout", "30s")["ended"][0]["state"] == "completed"
