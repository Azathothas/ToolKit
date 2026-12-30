# SPDX-License-Identifier: 0BSD
"""The workflow runs every test file once, and a shard that is silent or red makes the result red."""

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import ci_shards
import pytest


def test_every_file_is_in_one_shard_and_a_new_one_counts_three_seconds():
    known = {"a": 10.0, "b": 6.0, "c": 5.0}
    assert ci_shards.split(["a", "b", "c", "new"], known, 2) == [["a", "new"], ["b", "c"]]
    files = ci_shards.test_files()
    for of in (4, 6):
        shards = ci_shards.split(files, ci_shards.seconds(), of)
        assert sorted(file for shard in shards for file in shard) == files


def test_a_shard_that_is_red_or_silent_makes_the_result_red(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    summary = dict(system="ubuntu", shard=1, of=2, status="green", files=1, tests=1, failures=0, errors=0)
    summary.update(skipped=0, seconds=1, broken="", green_alone=[], red_alone=[])

    def write(shard, **change):
        folder = tmp_path / str(shard)
        folder.mkdir(exist_ok=True)
        (folder / "summary.json").write_text(json.dumps({**summary, "shard": shard, **change}), encoding="utf8")

    write(1)
    assert ci_shards.report(tmp_path, ["ubuntu:2"]) == 1 and "2/2: did not report" in capsys.readouterr().out
    write(2)
    assert ci_shards.report(tmp_path, ["ubuntu:2"]) == 0
    write(2, status="red", green_alone=["tests/test_x.py::test_y"])
    assert ci_shards.report(tmp_path, ["ubuntu:2"]) == 1
    assert "failed in the run, green alone: tests/test_x.py::test_y" in capsys.readouterr().out


def test_a_killed_run_still_names_what_failed():
    log = (
        "tests/test_x.py::test_a PASSED [ 1%]\n"
        "tests/test_x.py::test_b[a b] FAILED [ 2%]\n"
        "tests/test_y.py::Test::test_c ERROR [ 3%]\n"
        "FAILED tests/test_x.py::test_b[a b] - boom\n"
    )
    assert ci_shards.failing(log) == ["tests/test_x.py::test_b[a b]", "tests/test_y.py::Test::test_c"]


@pytest.mark.skipif(os.name == "nt", reason="taskkill says nothing about a process that has ended")
def test_a_pass_over_its_limit_that_ends_by_itself_still_gets_its_summary(tmp_path):
    ready = tmp_path / "ready"
    # Short sleeps: Python sleeps on to the end if the interrupt comes just before the system call of a sleep.
    program = f"""
import time
try:
    open({str(ready)!r}, "w").close()
    while True:
        time.sleep(0.05)
except KeyboardInterrupt:
    pass
"""
    process = subprocess.Popen([sys.executable, "-c", program], start_new_session=True)
    while not ready.exists():
        assert process.poll() is None
    ci_shards.stop(process)  # The group is empty after the interrupt, so there is nobody left to end.
    assert process.returncode == 0
