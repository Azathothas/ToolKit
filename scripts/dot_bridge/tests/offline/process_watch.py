# SPDX-License-Identifier: 0BSD
"""End every process that a test run started, also when the run itself is killed.

A finally block does not run after kill -9 or taskkill, and a detached child outlives its parent on purpose. So a
small program outside the process tree of the run watches it. It notes the descendants while the run lives. When the
run is gone, it ends those that remain, and each process that carries the mark of the run in its environment.
"""

import os
import subprocess
import sys
import time
import uuid

MARK = "DOT_BRIDGE_TEST_RUN"
TEST = "PYTEST_CURRENT_TEST"
LOOK_SECONDS = 0.25


def carried(env):
    """The environment of a child with the mark of this run, for a test that gives its own environment."""
    marks = {name: os.environ[name] for name in (MARK, TEST) if name in os.environ}
    return {**marks, **env} if marks else env


def marked(run):
    """(process, name of its test) for each living process of this run, without this one."""
    import psutil

    found = []
    for proc in psutil.process_iter():
        if proc.pid == os.getpid():
            continue
        try:
            env = proc.environ()
            if run in env.get(MARK, "").split(",") and proc.status() != psutil.STATUS_ZOMBIE:
                found.append((proc, env.get(TEST, "")))
        except (psutil.Error, OSError):
            continue
    return found


def parents():
    """{process ID: that of its parent}, from one look at the system."""
    import psutil

    if hasattr(psutil, "_ppid_map"):
        return psutil._ppid_map()  # One call for all. On Windows a single question costs as much as this one.
    return {proc.pid: proc.info["ppid"] for proc in psutil.process_iter(["ppid"])}


def descendants(known):
    """Add the children of the known processes. `known` maps a process ID to its process, with its start time.

    Windows keeps the number of a dead parent and gives it away again. So a child counts only below a parent that
    lives and is older than the child. A number can also change hands between the look at the system and the moment
    when the process is opened, so the opened one is asked for its parent again. psutil.Process.children checks
    neither, and a program of somebody else was taken for one of this run and ended (exit code 15 on Windows)."""
    import psutil

    found, grown = parents(), True
    while grown:
        grown = False
        for pid, parent in found.items():
            above = known.get(parent)
            if above is None or pid in (os.getpid(), parent) or (pid in known and alive(known[pid])):
                continue
            try:
                child = psutil.Process(pid)
                if above.is_running() and above.create_time() <= child.create_time() and child.ppid() == parent:
                    known[pid] = child
                    grown = True
            except (psutil.Error, OSError):
                continue


def alive(proc):
    """A process can end between two questions about it. That is an answer too, and no error."""
    import psutil

    try:
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except (psutil.Error, OSError):
        return False


def end(procs):
    import psutil

    for proc in procs:
        try:
            proc.kill()  # psutil compares the start time first, so a reused number is safe.
        except (psutil.Error, OSError):
            continue


def watch(pid, run):
    import psutil

    try:
        owner = psutil.Process(pid)
        owner.create_time()
    except psutil.Error:
        owner = None
    known = {pid: owner} if owner else {}
    while owner and alive(owner):
        descendants(known)
        time.sleep(LOOK_SECONDS)
    known.pop(pid, None)
    quiet = 0
    for _ in range(40):
        descendants(known)
        left = [p for p in known.values() if alive(p)] + [p for p, _ in marked(run)]
        end(left)
        quiet = 0 if left else quiet + 1
        if quiet == 3:
            return
        time.sleep(LOOK_SECONDS)


def start():
    """Mark this run and start its watcher. The program between them ends at once, so no tree kill reaches it."""
    run = uuid.uuid4().hex
    os.environ[MARK] = ",".join(filter(None, [os.environ.get(MARK), run]))
    env = {key: value for key, value in os.environ.items() if key != MARK}
    subprocess.run([sys.executable, "-I", __file__, "detach", str(os.getpid()), run], env=env, check=True)
    return run


def detach(pid, run):
    pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
    # The watcher of a run inside a test of another run must not carry the mark of that one: it ends by itself.
    pipes["env"] = {key: value for key, value in os.environ.items() if key not in (MARK, TEST)}
    argv = [sys.executable, "-I", __file__, "watch", pid, run]
    if os.name != "nt":
        subprocess.Popen(argv, **pipes, start_new_session=True, cwd="/")
        return
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    pipes["cwd"] = os.environ.get("SYSTEMROOT")
    try:
        subprocess.Popen(argv, **pipes, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB)
    except OSError:
        subprocess.Popen(argv, **pipes, creationflags=flags)  # The job of the caller forbids it.


if __name__ == "__main__":
    if sys.argv[1] == "detach":
        detach(*sys.argv[2:])
    else:
        watch(int(sys.argv[2]), sys.argv[3])
