# SPDX-License-Identifier: 0BSD
"""The suite starts no program that shows a desktop notice, neither itself nor in a child process."""

import os
import subprocess
import sys
from pathlib import Path

from dot_bridge import events

SRC = Path(__file__).resolve().parents[1] / "src"
# The real notice function with a stand-in for the program that it would start. Prints how often it would.
CHILD = """
import subprocess, sys, threading
sys.path.insert(0, sys.argv[1])
from dot_bridge import events
started = []
subprocess.run = subprocess.Popen = lambda argv, **kwargs: started.append(argv)
events.notify_ending("dev", "Lease ends within 30 minutes.")
for thread in threading.enumerate():
    if thread is not threading.current_thread():
        thread.join(10)
print(len(started))
"""


def started_by_a_child(env):
    argv = [sys.executable, "-I", "-c", CHILD, str(SRC)]
    return int(subprocess.run(argv, env=env, capture_output=True, text=True, check=True, timeout=60).stdout)


def test_the_suite_itself_starts_none(monkeypatch):
    started = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs: started.append(argv))
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kwargs: started.append(argv))
    events.notify_ending("dev", "Lease ends within 30 minutes.")
    assert not started


def test_a_child_process_of_a_test_starts_none():
    assert started_by_a_child(None) == 0


def test_without_the_switch_the_notice_program_is_started():
    env = {name: value for name, value in os.environ.items() if name != "DOT_BRIDGE_NO_NOTICES"}
    assert started_by_a_child(env) == 1
