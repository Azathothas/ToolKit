"""`keepalive stop` ends only a process that is provably the supervisor it recorded: pid and start time."""

import subprocess
import sys

import pytest

from gcprofile import keepalive
from gcprofile.fsutil import read_json, write_json
from test_lifecycle import colab, profile  # noqa: F401


@pytest.fixture
def standin():
    proc = subprocess.Popen([getattr(sys, "_base_executable", sys.executable), "-c", "import time; time.sleep(60)"])
    yield proc
    proc.kill()
    proc.wait()


def _stop(monkeypatch, record):
    monkeypatch.setattr(keepalive, "STOP_WAIT", 0.6)
    p = profile()
    write_json(keepalive._state_path(p, "dev"), {"state": "running", "pidFrom": "supervisor", **record})
    return keepalive.stop(p, "dev"), read_json(keepalive._state_path(p, "dev"), default={})


@pytest.mark.parametrize("started", [None, "unknown"])
def test_stop_skips_a_process_whose_start_time_was_never_recorded(colab, monkeypatch, standin, started):
    answer, record = _stop(monkeypatch, {"pid": standin.pid, "pidStarted": started})
    assert standin.poll() is None
    assert answer["terminated"] is False and answer["exited"] is False
    assert answer["skipped"] == [{"pid": standin.pid, "cause": "start_time_unverified"}]
    assert record["stopMethod"] == keepalive.SKIPPED and record["stopReason"] == keepalive.REQUESTED


def test_stop_ends_the_recorded_process(colab, monkeypatch, standin):
    started = keepalive.process_started(standin.pid)
    answer, record = _stop(monkeypatch, {"pid": standin.pid, "pidStarted": started})
    standin.wait(timeout=5)
    assert answer["terminated"] is True and answer["exited"] is True and "skipped" not in answer
    assert record["stopMethod"] == keepalive.TERMINATED


def test_terminate_checks_the_start_time_of_the_process_it_ends(standin):
    # The pid was reused after the check that selected it.
    for started in (None, "unknown", "1"):
        assert keepalive._terminate(standin.pid, started) is False
    assert standin.poll() is None
    assert keepalive._terminate(standin.pid, keepalive.process_started(standin.pid)) is True
    standin.wait(timeout=5)
