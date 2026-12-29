# SPDX-License-Identifier: 0BSD
"""What a program that leads workers can rely on: exit codes, `verdict`, and a word about a machine that is away."""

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
from test_rv_crew2 import pc_process

from dot_bridge import machine_rules, machine_work


@pytest.fixture
def crew(farm):
    return Crew(farm, "m1", "m2")


CASES = [("MODEL well", 0, "finished"), ("FAIL no", 1, "ended_badly"), ("UNTIL {go}", 75, "no_end_yet")]


@pytest.mark.parametrize("prompt, code, verdict", CASES)
def test_exit_codes_on_the_pc_and_for_a_lead(crew, prompt, code, verdict):
    farm = crew.farm
    order = farm.folder / "o.md"
    order.write_text(prompt.format(go=farm.folder / "go"))
    crew.pc("run", "m2", "own", str(order))
    crew("m1", "run", "m2", "part", crew.order("m1", order.read_text()), *model_of(crew))
    limit = ("--timeout", "4s" if code == 75 else "40s")
    if code != 75:
        until(lambda: crew.pc("status", "m2")[0]["status"] not in ("running", "queued"))
    for words in (("wait", "worker/m2/own", *limit), ("answer", "m2", "own")):
        said = crew.pc(*words, code=code)
        assert said["verdict"] == verdict, said
    for words in (("wait", *limit), ("wait", "worker/m2/part", *limit), ("answer", "m2", "part")):
        said = crew("m1", *words, code=code)
        assert said["verdict"] == verdict, said
    if code != 75:
        assert crew.pc("wait", *limit, code=code)["verdict"] == verdict
    # Without --json the answer stands alone on standard output, and an error never looks like one.
    argv = [sys.executable, "-m", "dot_bridge", "--codex-home", str(farm.home), "machine", "answer", "m2", "own"]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    assert done.returncode == code
    if code == 0:
        assert "model says well" in done.stdout
    if code == 1:
        assert done.stdout == "" and "exit code 1" in done.stderr


def test_a_limit_and_a_stop_are_bad_ends(crew):
    farm = crew.farm
    farm.gateway.mode = "limit"
    order = farm.folder / "o.md"
    order.write_text("MODEL x\nFAIL no")
    crew.pc("run", "m2", "own", str(order))
    said = crew.pc("wait", "worker/m2/own", "--timeout", "40s", code=1)
    assert (said["reason"], said["verdict"]) == ("credit_limit", "ended_badly")
    order.write_text("SLEEP 60")
    crew.pc("run", "m2", "two", str(order))
    crew.pc("kill", "m2", "two")
    assert crew.pc("wait", "worker/m2/two", "--timeout", "40s", code=1)["reason"] == "stopped"


def test_jobs_have_the_same_codes():
    def ends(ok):
        row = dict(kind="job", machine="m", name="w", state="ended", ok=ok, why="", last_line="")
        return machine_work.wait(["job/m/w"], lambda group: [row], timeout=5)

    assert (ends(True)[1], ends(True)[0]["verdict"]) == (0, "finished")
    assert (ends(False)[1], ends(False)[0]["verdict"]) == (1, "ended_badly")


def test_a_wait_without_a_limit_ends_after_a_named_time(monkeypatch):
    monkeypatch.setattr(machine_work, "DAY_S", 1)
    row = dict(kind="job", machine="m", name="w", state="running", why="", last_line="")
    said, code = machine_work.wait(["job/m/w"], lambda group: [row])
    assert code == 75 and "24 hours" in said["detail"] and said["verdict"] == "no_end_yet"


def test_a_wait_says_when_a_machine_goes_away_and_comes_back(crew):
    farm = crew.farm
    farm.spawn("own", "m2", f"UNTIL {farm.folder / 'go'}")
    farm.away("m2")
    began = time.time()
    out, err = pc_process(farm, "wait", "worker/m2/own", "--timeout", "6s").communicate(timeout=90)
    said = json.loads(out)
    away = said["away"]["worker/m2"]
    assert "m2 is away since 20" in away["detail"] and "I go on waiting" in away["detail"]
    assert began <= away["since"] <= time.time() and "m2 is away since" in err
    child = pc_process(farm, "wait", "worker/m2/own", "--timeout", "90s")
    try:
        away_line = child.stderr.readline()
        assert "m2 is away since" in away_line
        farm.back("m2")
        farm.up("m2")
        back_line = child.stderr.readline()
        assert "m2 answers again" in back_line
        (farm.folder / "go").touch()
        out, err = child.communicate(timeout=120)
    finally:
        child.kill()
        child.wait()
    assert child.returncode == 0 and json.loads(out)["verdict"] == "finished" and "away" not in json.loads(out)
    assert (away_line + back_line + err).count("m2 is away since") == 1
    farm.away("m2")
    farm.spawn("other", "m1", f"UNTIL {farm.folder / 'never'}")
    out, err = pc_process(farm, "wait", "--timeout", "8s").communicate(timeout=90)
    assert "worker/m2" in json.loads(out)["away"] and "m2 is away since" in err


def test_a_lead_reads_since_when_a_machine_is_away(crew):
    crew("m1", "run", "m2", "part", crew.order("m1", f"UNTIL {crew.farm.folder / 'go'}"), *model_of(crew))
    (crew.home("m2") / "alone").touch()
    said = crew("m1", "wait", "--timeout", "14s", code=75)
    assert "m2 is away since 20" in said["problems"][0] and said["away"]["m2"]["since"] > time.time() - 60


def test_a_lead_reads_that_a_covered_order_has_run(crew):
    """Only because it was told may the same words run again."""
    farm = crew.farm
    crew("m1", "run", "m2", "part", crew.order("m1", "x"), *model_of(crew))
    first = crew.order("m1", farm.count("first"))
    odd = shim(crew, "m1", lose=True)
    crew("m1", "send", "m2", "part", first, code=1)
    odd.unlink()
    crew("m1", "send", "m2", "part", crew.order("m1", "y"))
    (row,) = crew("m1", "wait", "--timeout", "30s")["ended"]
    assert "COUNT" in row["also_ran"][0] and "have run too" in row["why"]
    crew("m1", "send", "m2", "part", first)
    (row,) = crew("m1", "wait", "--timeout", "30s")["ended"]
    assert "also_ran" not in row and farm.runs("first") == 2


def test_the_clock_of_a_machine_that_is_away():
    said = machine_rules.away_since("m2", 0, "No answer.")
    assert said == "m2 is away since 1970-01-01T00:00:00Z. I go on waiting. No answer."
