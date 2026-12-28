# SPDX-License-Identifier: 0BSD
"""A killed test run leaves no process behind, whatever its tests started and however they detached it."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

TESTS = Path(__file__).parent
SLEEP = "import time; time.sleep(600)"
INNER = f"""
import os, subprocess, sys, time
from pathlib import Path


def test_starts_three(tmp_path):
    pids = Path(os.environ["PIDS"])
    plain = subprocess.Popen([sys.executable, "-c", {SLEEP!r}])
    own = {{k: v for k, v in os.environ.items() if k.upper() in ("PATH", "SYSTEMROOT")}}
    flags = dict(creationflags=0x208) if os.name == "nt" else dict(start_new_session=True)
    bare = subprocess.Popen([sys.executable, "-I", "-c", {SLEEP!r}], env=own, **flags)
    code = "import subprocess,sys; print(subprocess.Popen([sys.executable,'-c',sys.argv[1]],**eval(sys.argv[2])).pid)"
    options = dict(flags, stdout=-3, stderr=-3)
    orphan = subprocess.check_output([sys.executable, "-c", code, {SLEEP!r}, repr(options)], text=True)
    pids.with_suffix(".new").write_text(f"{{plain.pid}} {{bare.pid}} {{orphan}}")
    pids.with_suffix(".new").rename(pids)
    time.sleep(float(os.environ["STAY"]))
"""


def alive(proc):
    try:
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:  # It ended between the two questions.
        return False


def gone(procs, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not [p for p in procs if alive(p)]:
            return True
        time.sleep(0.1)
    return False


@pytest.mark.parametrize("ending", ["killed", "finished"])
def test_nothing_outlives_the_run(tmp_path, ending):
    folder = tmp_path / "suite"
    (folder / "offline").mkdir(parents=True)
    # The same few lines as in conftest.py, without its fixtures.
    (folder / "conftest.py").write_text(
        f"import sys; sys.path.insert(0, {str(TESTS / 'offline')!r})\n"
        "import process_watch\ndef pytest_configure(config): process_watch.start()\n"
    )
    (folder / "test_inner.py").write_text(INNER)
    pids = tmp_path / "pids"
    env = {**os.environ, "PIDS": str(pids), "STAY": "600" if ending == "killed" else "0"}
    argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", folder, folder]
    out = tmp_path / "out"
    with out.open("wb") as stream, subprocess.Popen(argv, env=env, stdout=stream, stderr=stream, cwd=folder) as run:
        deadline = time.monotonic() + 60
        while not pids.exists():
            assert run.poll() is None and time.monotonic() < deadline, out.read_text()
            time.sleep(0.05)
        numbers = [int(pid) for pid in pids.read_text().split()]
        assert len(numbers) == 3
        started = []
        for number in numbers:
            try:
                started.append(psutil.Process(number))
            except psutil.NoSuchProcess:
                assert ending == "finished"  # The run is over and the watcher was faster than this line.
        if ending == "killed":
            time.sleep(1)  # Its detached orphan has no parent any more.
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/PID", str(run.pid)], check=True, capture_output=True)
            else:
                run.send_signal(signal.SIGKILL)
        run.wait(timeout=30)
        try:
            assert gone(started)
        finally:
            for proc in started:
                if proc.is_running():
                    proc.kill()


def test_a_run_that_ends_between_two_looks_is_cleaned_up(monkeypatch):
    """The watcher asked whether the run lives and then for its state. A run that ended in between ended the watcher."""
    import uuid

    sys.path.insert(0, str(TESTS / "offline"))
    import process_watch

    mark = uuid.uuid4().hex
    argv = [sys.executable, "-I", "-c", SLEEP]
    env = {**os.environ, process_watch.MARK: mark}
    real = psutil.Process.status
    with subprocess.Popen(argv) as run, subprocess.Popen(argv, env=env) as left:

        def status(self):
            if self.pid == run.pid:
                run.kill()
                run.wait()
                raise psutil.NoSuchProcess(self.pid)
            return real(self)

        monkeypatch.setattr(psutil.Process, "status", status)
        try:
            process_watch.watch(run.pid, mark)
            left.wait(timeout=10)
        finally:
            run.kill()
            left.kill()


def test_a_program_of_somebody_else_is_never_taken(monkeypatch):
    """Windows gives the number of a dead parent to a new process. Its older "child" belongs to somebody else."""
    sys.path.insert(0, str(TESTS / "offline"))
    import process_watch

    argv = [sys.executable, "-I", "-c", SLEEP]
    with subprocess.Popen(argv) as run, subprocess.Popen(argv) as foreign:
        time.sleep(0.05)
        with subprocess.Popen(argv) as ours, subprocess.Popen(argv) as below:
            links = {ours.pid: run.pid, foreign.pid: ours.pid, below.pid: ours.pid}
            monkeypatch.setattr(process_watch, "parents", lambda: links, raising=False)
            monkeypatch.setattr(psutil, "_ppid_map", lambda: links)
            try:
                known = {run.pid: psutil.Process(run.pid)}
                process_watch.descendants(known)
                assert set(known) == {run.pid, ours.pid, below.pid}
                # The number of a process that has ended says nothing about the children of its successor.
                ours.kill()
                ours.wait()
                del known[below.pid]
                process_watch.descendants(known)
                assert below.pid not in known and foreign.pid not in known
            finally:
                for proc in (run, foreign, ours, below):
                    proc.kill()
