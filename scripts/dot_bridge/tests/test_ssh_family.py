# SPDX-License-Identifier: 0BSD
"""Run unchanged on Windows and Linux. No server, credentials or shell needed."""

import asyncio
import contextlib
import gc
import os
from pathlib import Path
import subprocess
import sys
import time

import psutil
import pytest

from dot_bridge import machine_supervisor as supervisor, machines
from dot_bridge.errors import BridgeError

pytestmark = pytest.mark.skipif(sys.platform not in ("win32", "linux"), reason="SSH tree ownership")
STUB = """
import os, subprocess, sys, time
child = '''import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1], "w") as f:
    print(os.getppid(), os.getpid(), file=f)
time.sleep(60)
'''
options = {"group": dict(process_group=0), "session": dict(start_new_session=True)}.get(sys.argv[2], {})
subprocess.Popen([sys.executable, "-IS", "-c", child, sys.argv[1]], **options)
while not os.path.exists(sys.argv[1]) or not os.stat(sys.argv[1]).st_size:
    time.sleep(.005)
if sys.argv[2] == 'hold':
    time.sleep(60)
if sys.argv[2] == "ready-exit":
    print("ready", flush=True)
    sys.stdin.readline()
sys.exit(255)
"""


def argv(path, mode):
    return [sys.executable, "-IS", "-c", STUB, str(path), mode]


def gone(path):
    ids = list(map(int, path.read_text().split()))
    assert len(ids) == 2
    left = []
    for pid in ids:
        with contextlib.suppress(psutil.NoSuchProcess):
            left.append(psutil.Process(pid))
    _, alive = psutil.wait_procs(left, timeout=30)
    for process in alive:
        with contextlib.suppress(psutil.NoSuchProcess):
            if str(path) in process.cmdline():
                process.kill()
    assert not alive


def tunnel(path, mode):
    supervisor.ssh_argv = lambda *_: argv(path, mode)
    owner = supervisor.Supervisor(path.parent, "test", "test")
    owner.ports["a"] = 1
    owner.machines["a"] = dict(dir="work")
    return owner.connection("a")


def hundred_failed_connections(folder):
    """In a process of its own: threads that other tests left in theirs come, go and change the count."""
    supervisor.CONNECT_S, supervisor.BEAT_S = 3, 0.1
    exchange = supervisor.Supervisor.exchange

    async def after_start(owner, name, row, port, child):
        # The connect deadline covers the exchange after the stand-in has spawned its proxy.
        assert await child.stdout.readline() == b"ready" + os.linesep.encode()
        return await exchange(owner, name, row, port, child)

    supervisor.Supervisor.exchange = after_start
    me = psutil.Process()
    count = me.num_handles if os.name == "nt" else me.num_fds

    async def run():
        for i in range(101):
            path = folder / str(i)
            result = await tunnel(path, "ready-exit")
            gone(path)
            assert result == (None, "ssh exit 255")
            await asyncio.sleep(0)
            if i == 0:
                gc.collect()
                before = count()
        gc.collect()
        assert count() <= before, (count(), before)

    asyncio.run(run())


def test_hundred_failed_connections(tmp_path):
    done = subprocess.run([sys.executable, __file__, "hundred", str(tmp_path)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


@pytest.mark.skipif(sys.platform != "linux", reason="A group proxy starts a separate process group on Linux.")
@pytest.mark.parametrize("mode", ["group", "session"])
def test_proxy_group(tmp_path, monkeypatch, mode):
    path = tmp_path / "ids"
    monkeypatch.setattr(machines, "ssh_argv", lambda *_: argv(path, mode))
    with pytest.raises(BridgeError):
        machines._by_ssh("a", {}, {}, 5)
    gone(path)


def test_direct_failure(tmp_path, monkeypatch):
    path = tmp_path / "ids"
    monkeypatch.setattr(machines, "ssh_argv", lambda *_: argv(path, "exit"))
    with pytest.raises(BridgeError):
        machines._by_ssh("a", {}, {}, 5)
    gone(path)


@pytest.fixture
def reap_orphans():
    # A container init may leave a dead guard as a zombie until pytest exits.
    # Adopt it here so wait_procs can prove every descendant was reaped.
    if sys.platform != "linux":
        yield
        return
    import ctypes

    libc = ctypes.CDLL(None)
    previous = ctypes.c_int()
    assert libc.prctl(37, ctypes.byref(previous), 0, 0, 0) == 0  # PR_GET_CHILD_SUBREAPER
    assert libc.prctl(36, 1, 0, 0, 0) == 0
    try:
        yield
    finally:
        assert libc.prctl(36, previous.value, 0, 0, 0) == 0


def test_supervisor_killed(tmp_path, reap_orphans):
    path = tmp_path / "ids"
    with subprocess.Popen([sys.executable, __file__, str(path)]) as owner:
        try:
            for _ in range(500):
                if path.exists() and path.stat().st_size:
                    break
                time.sleep(0.02)
            assert path.exists()
            descendants = psutil.Process(owner.pid).children(recursive=True)
        finally:
            owner.kill()
            owner.wait()
        gone(path)
        _, alive = psutil.wait_procs(descendants, timeout=30)
        assert not alive


if __name__ == "__main__":
    if sys.argv[1] == "hundred":
        hundred_failed_connections(Path(sys.argv[2]))
    else:
        asyncio.run(tunnel(Path(sys.argv[1]), "hold"))


def require_keeper():
    if not Path("/proc/thread-self/status").is_file() or os.readlink("/proc/self") != str(os.getpid()):
        pytest.skip("Requires procfs for this process namespace")
    try:
        os.close(os.pidfd_open(os.getpid()))
        os.close(os.memfd_create("probe"))
    except (AttributeError, OSError) as exc:
        pytest.skip(f"Requires pidfd and memfd support: {exc}")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux parent-death signal and subreaper")
def test_overlapping_ssh_attempts_share_a_keeper():
    from dot_bridge import ssh_family

    require_keeper()
    assert ssh_family._keeper()
    script = """
import ctypes, os, sys
sig = ctypes.c_int()
assert ctypes.CDLL(None).prctl(2, ctypes.byref(sig), 0, 0, 0) == 0
print(os.getppid(), os.getpid() == os.getpgrp(), sig.value, flush=True)
sys.stdin.buffer.read()
"""
    with contextlib.ExitStack() as stack:
        parents = set()
        for _ in range(4):
            proc = stack.enter_context(
                ssh_family.open_ssh(
                    [sys.executable, "-IS", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE
                )
            )
            parent, leader, death = proc.stdout.readline().split()
            parents.add(parent)
            assert leader == b"True"
            assert int(death) != 0
        assert len(parents) == 1

        async def interrupt_one():
            async with ssh_family.connect(
                [sys.executable, "-IS", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE
            ) as other:
                assert (await other.stdout.readline()).split()[0] in parents

        asyncio.run(interrupt_one())
        assert proc.poll() is None
        proc.stdin.close()
        assert proc.wait(timeout=30) == 0


@pytest.mark.skipif(sys.platform != "linux", reason="Linux kernel feature detection")
def test_kernel_without_pidfd_still_owns_ssh():
    script = """
import os, sys
def unsupported(pid, flags=0):
    raise OSError("pidfd_open unavailable")
os.pidfd_open = unsupported
from dot_bridge import ssh_family
assert ssh_family.run([sys.executable, "-IS", "-c", "pass"]).returncode == 0
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=10)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_windows_context_releases_the_process_handle(monkeypatch, asynchronous):
    """Holding a finished result must not hold a Windows process handle."""
    from types import SimpleNamespace
    from unittest.mock import Mock
    from dot_bridge import ssh_family

    # Keep the completed object reachable, as an asyncio transport or a caller can do.
    child = Mock(stdin=None, stdout=None, stderr=None, returncode=0)
    child.poll.return_value = 0
    monkeypatch.setattr(ssh_family, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ssh_family, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ssh_family, "_job", lambda proc: Mock())
    if asynchronous:

        async def start(*args, **options):
            async def waited():
                return 0

            transport = SimpleNamespace(get_extra_info=lambda name: child, get_pipe_transport=lambda fd: None)
            return SimpleNamespace(_transport=transport, returncode=0, wait=waited)

        async def use():
            async with ssh_family.connect(["ssh"]):
                pass

        monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
        asyncio.run(use())
    else:
        with ssh_family.open_ssh(["ssh"], launch=SimpleNamespace(Popen=lambda *a, **kw: child)):
            pass
    child._handle.Close.assert_called_once_with()


@pytest.mark.skipif(os.name != "nt", reason="Windows process handles")
def test_completed_process_handle_is_closed():
    from dot_bridge import ssh_family

    with ssh_family.open_ssh([sys.executable, "-IS", "-c", "pass"]) as child:
        child.wait()
        handle = child._handle
    assert handle.closed


@pytest.mark.skipif(sys.platform != "linux", reason="A stopped login cannot handle SIGTERM")
def test_cancel_stopped_login():
    import signal
    from dot_bridge import ssh_family

    require_keeper()
    assert ssh_family._keeper()

    async def freeze():
        async with ssh_family.connect([sys.executable, "-IS", "-c", "import time; time.sleep(60)"]) as child:
            proc = psutil.Process(child.pid)
            proc.suspend()
            try:
                for _ in range(100):
                    if proc.status() == psutil.STATUS_STOPPED:
                        break
                    await asyncio.sleep(0.01)
                assert proc.status() == psutil.STATUS_STOPPED
                ssh_family.stop(child)
                assert await asyncio.wait_for(child.wait(), 30) == 255
            finally:
                with contextlib.suppress(psutil.NoSuchProcess):
                    proc.send_signal(signal.SIGCONT)

    asyncio.run(freeze())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux shared keeper")
def test_keeper_inherits_each_callers_process_inputs():
    from dot_bridge import registry, ssh_family

    require_keeper()
    assert ssh_family._keeper()
    argv = [sys.executable, "-IS", "-c", "import os; print(os.getenv('LANG'))"]
    for value in ("C", "C.UTF-8"):
        token = registry.inputs.set({"LANG": value})
        try:
            assert ssh_family.run(argv, capture_output=True).stdout.strip() == value.encode()
            override = ssh_family.run(argv, env={}, capture_output=True)
            assert override.stdout.strip() == b"None"
        finally:
            registry.inputs.reset(token)
