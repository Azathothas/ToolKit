# SPDX-License-Identifier: 0BSD
"""A Windows command reclaims everything it started, and nothing else.

Every process here is a stand-in that these tests start and that ends by itself.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from dot_bridge import exec_store, exec_wrapper, runtime_env

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows process handles")

# The interpreter itself: a venv's python.exe is a launcher with the interpreter as its child.
PYTHON = getattr(sys, "_base_executable", sys.executable)

LEAF = "import os, sys, time; open(sys.argv[1], 'w').write(f'{os.getpid()}.'); time.sleep(30)"
QUIET = "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL"


def _shim(ready, *, pipes=False, through=False):
    """A command that starts a leaf, waits until it runs, and exits. `through`: with a process between them."""
    stdio = "" if pipes else QUIET
    leaf = f"subprocess.Popen([sys.executable, '-c', {LEAF!r}, sys.argv[1]], {stdio})"
    wait = "\nwhile not os.path.exists(sys.argv[1]): time.sleep(0.02)\ntime.sleep(0.6)"
    code = f"import os, subprocess, sys, time\n{leaf}{wait}"
    if through:
        run = f"subprocess.run([sys.executable, '-c', {code!r}, sys.argv[1]])"
        code = f"import subprocess, sys, time\n{run}\ntime.sleep(0.6)"
    return [PYTHON, "-c", code, str(ready)]


def _leaf(ready):
    import psutil

    deadline = time.monotonic() + 10
    while not ready.exists() or not ready.read_text().endswith("."):
        assert time.monotonic() < deadline, "the stand-in did not start"
        time.sleep(0.02)
    pid = int(ready.read_text()[:-1])
    try:
        return psutil.Process(pid)
    except psutil.NoSuchProcess:
        return None


def _assert_gone(leaf):
    import psutil

    if leaf is None:
        return
    try:
        leaf.wait(timeout=3)
    except psutil.TimeoutExpired:
        leaf.kill()
        pytest.fail("the leaf outlived its command")


@pytest.fixture
def no_job(monkeypatch):
    class Denied(exec_wrapper._Win32JobGuard):
        def __init__(self):
            super().__init__()
            self.close()

    monkeypatch.setattr(exec_wrapper, "_Win32JobGuard", Denied)


@pytest.fixture(params=["job", "job denied"])
def both(request):
    if request.param == "job denied":
        request.getfixturevalue("no_job")


@pytest.mark.parametrize("through", [False, True])
def test_a_finished_command_leaves_no_descendant(tmp_path, both, through):
    ready = tmp_path / "ready"
    done = runtime_env.run_subprocess_tree_safe(_shim(ready, through=through), timeout=20)
    assert done.returncode == 0, done.stderr
    _assert_gone(_leaf(ready))


def test_a_timeout_after_the_launcher_exited_ends_the_pipe_holder(tmp_path, both):
    ready = tmp_path / "ready"
    with pytest.raises(subprocess.TimeoutExpired):
        runtime_env.run_subprocess_tree_safe(_shim(ready, pipes=True), timeout=3)
    _assert_gone(_leaf(ready))


def test_output_and_exit_code_survive_the_job(both):
    code = "import sys; print(sys.stdin.read().upper()); sys.exit(7)"
    done = runtime_env.run_subprocess_tree_safe([PYTHON, "-c", code], input_text="abc", timeout=20)
    assert (done.returncode, done.stdout.strip()) == (7, "ABC")


def test_an_exited_child_still_identifies_what_it_started(tmp_path):
    ready = tmp_path / "ready"
    root = subprocess.Popen(_shim(ready))
    root.wait(timeout=20)
    leaf = _leaf(ready)
    runtime_env.terminate_process_tree(root)
    _assert_gone(leaf)


def test_an_older_process_with_a_matching_parent_id_is_spared(monkeypatch):
    with subprocess.Popen([PYTHON, "-c", "import time; time.sleep(30)"]) as victim:
        time.sleep(0.05)
        with subprocess.Popen([PYTHON, "-c", "import time; time.sleep(30)"]) as root:
            # What a snapshot shows when the root was given the PID of the victim's former parent.
            monkeypatch.setattr(runtime_env, "_windows_children", lambda: {root.pid: [victim.pid]}, raising=False)
            try:
                assert runtime_env.terminate_process_tree(root) == {root.pid}
                root.wait(timeout=5)
                assert victim.poll() is None
            finally:
                root.kill()
                victim.kill()


def _kill(monkeypatch, starts):
    monkeypatch.setattr(exec_store, "_scan_windows_proc_env", lambda *a: starts)
    return exec_store.find_and_kill_dot_processes("thread-1")


def test_a_spared_process_is_reported_as_skipped(monkeypatch):
    with subprocess.Popen([PYTHON, "-c", "import time; time.sleep(30)"]) as proc:
        try:
            started = runtime_env.windows_start(proc.pid)
            out = _kill(monkeypatch, {proc.pid: started - 1})
            assert proc.poll() is None
            assert out["killed_pids"] == []
            assert out["skipped"] == [{"pid": proc.pid, "reason": "pid_reused"}]

            out = _kill(monkeypatch, {proc.pid: started})
            proc.wait(timeout=5)
            assert out["killed_pids"] == [proc.pid] and "skipped" not in out
        finally:
            proc.kill()
    out = _kill(monkeypatch, {proc.pid: started})
    assert out["killed_pids"] == [] and out["skipped"] == [{"pid": proc.pid, "reason": "already_gone"}]


def test_a_process_that_has_ended_is_never_called_unstoppable(monkeypatch):
    """Windows lists an ended process until the last program lets it go. A busy scanner made that last."""
    with subprocess.Popen([PYTHON, "-c", "pass"]) as proc:
        started = runtime_env.windows_start(proc.pid) or 1.0
        proc.wait(timeout=60)
        # Our own handle holds it. What the list says in that time is given here.
        monkeypatch.setattr(exec_store, "windows_start", lambda pid: started)
        assert runtime_env.process_ended(proc.pid)
        out = _kill(monkeypatch, {proc.pid: started})
        assert out["killed_pids"] == [] and out["skipped"] == [{"pid": proc.pid, "reason": "already_gone"}]
    with subprocess.Popen([PYTHON, "-c", "import time; time.sleep(30)"]) as proc:
        assert not runtime_env.process_ended(proc.pid)
        proc.kill()


def test_the_scan_asks_only_a_match_for_its_start_time(monkeypatch):
    # For a process of another user that question takes about 20 ms.
    asked = []

    def start(pid):
        asked.append(pid)
        return runtime_env.windows_start(pid)

    monkeypatch.setattr(exec_store, "windows_start", start)
    env = {**os.environ, "CODEX_THREAD_ID": "scan-thread", "CODEX_TOOL_CALL_ID": "call-1"}
    with subprocess.Popen([PYTHON, "-c", "import time; time.sleep(30)"], env=env) as proc:
        try:
            started = runtime_env.windows_start(proc.pid)
            assert exec_store._scan_windows_proc_env("scan-thread", "call-1", set()) == {proc.pid: started}
            assert asked == [proc.pid]
            assert exec_store._scan_windows_proc_env("scan-thread", "call-2", set()) == {}
            # The PID passes to another process between the two looks.
            real, looks = exec_store._read_windows_process_env, []

            def reused(pid):
                if pid != proc.pid:
                    return real(pid)
                looks.append(pid)
                return real(pid) if len(looks) == 1 else {"CODEX_THREAD_ID": "other"}

            monkeypatch.setattr(exec_store, "_read_windows_process_env", reused)
            assert exec_store._scan_windows_proc_env("scan-thread", None, set()) == {}
        finally:
            proc.kill()


def test_a_parent_that_ends_with_its_stopped_child_counts_as_killed(tmp_path, monkeypatch):
    ready = tmp_path / "ready"
    code = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {LEAF!r}, sys.argv[1]])"
    with subprocess.Popen([PYTHON, "-c", code, str(ready)]) as root:
        try:
            leaf = _leaf(ready)
            starts = {p: runtime_env.windows_start(p) for p in (leaf.pid, root.pid)}
            real = exec_store.terminate_process_tree

            def stop(pid, *, started):
                out = real(pid, started=started)
                if pid == leaf.pid:
                    root.wait(timeout=10)
                return out

            monkeypatch.setattr(exec_store, "terminate_process_tree", stop)
            out = _kill(monkeypatch, starts)
            assert out["killed_pids"] == [leaf.pid, root.pid] and "skipped" not in out
        finally:
            root.kill()


def test_a_child_stopped_with_its_root_counts_as_killed(tmp_path, monkeypatch):
    ready = tmp_path / "ready"
    code = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {LEAF!r}, sys.argv[1]])"
    with subprocess.Popen([PYTHON, "-c", code, str(ready)]) as root:
        try:
            leaf = _leaf(ready)
            out = _kill(monkeypatch, {p: runtime_env.windows_start(p) for p in (root.pid, leaf.pid)})
            assert out["killed_pids"] == [root.pid, leaf.pid] and "skipped" not in out
        finally:
            root.kill()
