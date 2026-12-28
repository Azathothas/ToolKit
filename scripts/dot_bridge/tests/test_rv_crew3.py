# SPDX-License-Identifier: 0BSD
"""Third look of the reviewer. Each test says what a user expects."""

import json
import subprocess
import sys
import time

import pytest

if sys.platform != "linux":
    pytest.skip("The machine side is a Linux program.", allow_module_level=True)

from machine_harness import Crew, until
from machine_harness import farm as farm
from test_rv_crew import model_of, shim
from test_rv_crew2 import pc_process, record


@pytest.fixture
def crew(farm):
    return Crew(farm, "m1", "m2")


def test_twenty_workers_of_an_orchestrator(farm):
    """Run, wait and answer as programs of their own, all at once, as somebody with 20 workers does it."""
    names = [f"m{n}" for n in range(1, 6)]
    farm.add(*names)
    for name in names:
        farm.up(name)
    works = [(names[n % 5], f"w{n}") for n in range(20)]

    def all_of(make, ok=(0,)):
        begun, children = time.monotonic(), [pc_process(farm, *make(*work)) for work in works]
        done = [(child.communicate(timeout=150), child.returncode) for child in children]
        bad = [(work, code, out[-300:], err[-300:]) for work, ((out, err), code) in zip(works, done) if code not in ok]
        assert not bad, bad
        return [json.loads(out) for (out, _), _ in done], round(time.monotonic() - begun, 1)

    for _, name in works:
        (farm.folder / f"{name}.md").write_text(f"{farm.count(name)}SLEEP 5\nMODEL answer of {name}")
    started, took = all_of(lambda machine, name: ("run", machine, name, str(farm.folder / f"{name}.md")))
    print("RUN", took, {row["submission"] for row in started})
    ended, took = all_of(lambda machine, name: ("wait", f"worker/{machine}/{name}", "--timeout", "120s"))
    print("WAIT", took)
    assert [(row["name"], row["state"]) for row in ended] == [(name, "completed") for _, name in works], ended
    said, took = all_of(lambda machine, name: ("answer", machine, name))
    print("ANSWER", took)
    assert all(f"model says answer of {name}" in page["text"] for (_, name), page in zip(works, said))
    assert [farm.runs(name) for _, name in works] == [1] * 20


def test_a_wait_for_a_machine_that_is_away_says_so(crew):
    farm = crew.farm
    farm.spawn("own", "m2", f"UNTIL {farm.folder / 'go'}")
    until(lambda: crew.pc("status", "m2")[0]["status"] == "running")
    farm.away("m2")
    child = pc_process(farm, "wait", "worker/m2/own", "--timeout", "15s")
    out, err = child.communicate(timeout=100)
    assert "m2" in out + err, (child.returncode, out, err)


def test_a_link_to_our_command_does_not_run_for_ever(farm):
    from dot_bridge import machines

    farm.add("m1")
    farm.up()
    machines.prepare(farm.home, "m1")
    home = farm.folder / "hosts/m1"
    (ours,) = home.glob("dir/*/tools/dot_bridge")
    (home / "bin/dot_bridge").symlink_to(ours)
    env = dict(HOME=str(home), PATH=f"{home / 'bin'}:/usr/bin:/bin")
    done = subprocess.run(["dot_bridge", "machine", "list"], env=env, capture_output=True, text=True, timeout=10)
    assert "in no group" in done.stderr


def test_a_lead_whose_machine_left_the_group_beside_an_installation(crew):
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", f"UNTIL {farm.folder / 'go'}"), *model_of(crew))
    other = crew.home("m1") / "bin/dot_bridge"
    other.write_text('#!/bin/sh\necho "own $*"\n')
    other.chmod(0o755)
    (crew.home("m1") / ".local/state/dot-bridge-group/pairs").unlink()
    out, err = crew.start("m1", "wait", "--timeout", "9s").communicate(timeout=60)
    assert "left_group" in out, out + err


def test_an_old_order_is_wanted_again_after_its_answer_was_read(crew):
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), *model_of(crew))
    first, second = crew.order("m1", farm.count("first")), crew.order("m1", farm.count("second"))
    odd = shim(crew, "m1", lose=True)
    crew("m1", "send", "m2", "part", first, code=1)
    odd.unlink()
    crew("m1", "send", "m2", "part", second)
    crew("m1", "wait", "--timeout", "30s")
    crew("m1", "answer", "m2", "part")
    until(lambda: farm.runs("first") == 1 and farm.runs("second") == 1)
    said = [crew("m1", "send", "m2", "part", first).get("detail") for _ in range(2)]
    until(lambda: crew.row("m2", "part")["state"] == "completed")
    print("PAST", said, farm.runs("first"))
    assert farm.runs("first") == 3, (said, farm.runs("first"))


def test_an_unread_start_of_a_closed_worker_is_not_unknown_for_ever(crew):
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), *model_of(crew))
    first = crew.order("m1", farm.count("first"))
    odd = shim(crew, "m1", lose=True)
    crew("m1", "send", "m2", "part", first, code=1)
    odd.unlink()
    crew("m1", "send", "m2", "part", crew.order("m1", "y"))
    crew("m1", "wait", "--timeout", "30s")
    crew.pc("status", "m2")
    farm.good("close", name="part", discard_unread=True)
    said = [crew("m1", "send", "m2", "part", first, code=1) for _ in range(3)]
    assert said[-1]["code"] != "start_unknown", said


def test_a_message_that_was_not_sent_and_a_newer_answer(crew):
    farm = crew.farm
    farm.spawn("own", "m2", "the first")
    farm.one("own")
    plug = farm.without_tunnel("m2")
    order = farm.folder / "o.md"
    order.write_text("not sent")
    child = pc_process(farm, "send", "m2", "own", str(order))
    until(lambda: len(record(farm, "own")["turns"]) == 2 and record(farm, "own")["turns"][-1]["state"] == "preparing")
    child.kill()
    child.wait()
    plug.unlink()
    (farm.supervisor.root / "wake-m2").touch()
    farm.up("m2")
    crew("m1", "send", "m2", "own", crew.order("m1", "newer of a lead"))
    crew("m1", "wait", "--timeout", "30s")
    until(lambda: crew.pc("status", "m2")[0]["status"] != "running")
    texts = [crew.pc("answer", "m2", "own")["text"] for _ in range(3)]
    print("TEXTS", texts)
    assert "NOT SENT" in texts[0] and "newer of a lead" in texts[1] and "newer of a lead" in texts[2], texts
    order.write_text("newest of the PC")
    crew.pc("send", "m2", "own", str(order))
    until(lambda: crew.pc("status", "m2")[0]["status"] == "completed")
    assert "newest of the PC" in crew.pc("answer", "m2", "own")["text"]


@pytest.mark.parametrize("kind", ["run", "send", "handover"])
def test_wanted_and_lost_on_the_pc(crew, kind):
    """A lost answer finds the first start. Once it was read, the same order is a new one (run: the name is taken)."""
    farm = crew.farm
    farm.spawn("own", "m2")
    farm.one("own")
    order = farm.folder / "o.md"
    order.write_text(farm.count("work"))
    words = dict(
        run=("run", "m2", "new", str(order)),
        send=("send", "m2", "own", str(order)),
        handover=("send", "m2", "own", str(order), "--handover"),
    )[kind]
    before = set(crew.home("m2").glob("dir/*/workers/*/turns/0*"))
    child = pc_process(farm, *words)
    until(lambda: set(crew.home("m2").glob("dir/*/workers/*/turns/0*")) - before, every=0.002)
    child.kill()
    child.wait()
    until(lambda: farm.runs("work") == 1)
    first = crew.pc(*words)
    assert first["replayed"] and farm.runs("work") == 1
    until(lambda: {row["status"] for row in crew.pc("status", "m2")} == {"completed"})
    if kind == "run":
        assert crew.pc(*words, code=1)["code"] == "name_in_use"
        assert farm.runs("work") == 1
    else:
        assert not crew.pc(*words).get("replayed")
        until(lambda: farm.runs("work") == 2)
