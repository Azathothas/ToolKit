# SPDX-License-Identifier: 0BSD
"""Own an SSH attempt, including wrappers and proxies holding inherited pipes."""

import contextlib
import os
import subprocess
import sys
import threading
from pathlib import Path


def _command(argv, options):
    if os.name == "nt":
        options["creationflags"] = options.get("creationflags", 0) | 4  # CREATE_SUSPENDED
    elif sys.platform == "linux":
        script = Path(__file__).with_name("ssh_guard.py")
        if script.is_file():
            guard = [str(script)]
        else:  # Copy peer imported from the transfer zip.
            guard = ["-c", __loader__.get_data(str(script)).decode()]
        return [sys.executable, "-IS", *guard, str(os.getpid()), *argv]
    else:
        options["start_new_session"] = True
    return argv


def _job(proc):
    import ctypes
    from .exec_wrapper import _Win32JobGuard

    guard = _Win32JobGuard()
    handle = ctypes.c_void_p(int(proc._handle))
    try:
        if not guard._handle or not guard._k32.AssignProcessToJobObject(ctypes.c_void_p(guard._handle), handle):
            raise OSError("Cannot own the SSH process tree. Check Windows job permissions.")
        if ctypes.WinDLL("ntdll").NtResumeProcess(handle):
            raise OSError("Cannot resume SSH. Check Windows process permissions.")

        # A wrapper may exit while a proxy keeps communicate() waiting for EOF.
        def close_on_exit():
            try:
                proc.wait()
            finally:
                guard.close()

        watcher = threading.Thread(target=close_on_exit, daemon=True)
        watcher.start()
        return watcher
    except BaseException:
        guard.close()
        proc.kill()
        proc.wait()
        raise


def stop(proc):
    with contextlib.suppress(ProcessLookupError):
        if sys.platform == "linux":
            proc.terminate()  # The guard kills and reaps the group.
        elif os.name == "nt":
            proc.kill()
        else:
            import signal

            os.killpg(proc.pid, signal.SIGKILL)


@contextlib.contextmanager
def open_ssh(argv, *, launch=subprocess, **options):
    proc = launch.Popen(_command(argv, options), **options)
    watcher = _job(proc) if os.name == "nt" else None
    try:
        yield proc
    finally:
        if proc.poll() is None or sys.platform not in ("win32", "linux"):
            stop(proc)
        proc.wait()
        if watcher:
            watcher.join()
            proc._handle.Close()
        for stream in (proc.stdin, proc.stdout, getattr(proc, "stderr", None)):
            if stream:
                with contextlib.suppress(OSError):
                    stream.close()


def run(argv, *, input=None, timeout=None, capture_output=False, check=False, **options):
    if input is not None:
        options["stdin"] = subprocess.PIPE
    if capture_output:
        options.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with open_ssh(argv, **options) as proc:
        out, err = proc.communicate(input, timeout=timeout)
        result = subprocess.CompletedProcess(argv, proc.returncode, out, err)
    if check:
        result.check_returncode()
    return result


@contextlib.asynccontextmanager
async def connect(argv, **options):
    import asyncio

    start = asyncio.create_task(asyncio.create_subprocess_exec(*_command(argv, options), **options))
    watcher = None
    try:
        proc = await asyncio.shield(start)
        if os.name == "nt":
            watcher = _job(proc._transport.get_extra_info("subprocess"))
        yield proc
    finally:
        # Cancellation during creation must not lose the process handle.
        proc = await start
        if proc.returncode is None or sys.platform not in ("win32", "linux"):
            stop(proc)
        if watcher:
            watcher.join()
        # A cancelled reader may have paused a full pipe. asyncio waits for
        # pipe closure too, even after the child has died.
        for fd in range(3):
            if pipe := proc._transport.get_pipe_transport(fd):
                pipe.close()
        await proc.wait()
        if os.name == "nt":
            proc._transport.get_extra_info("subprocess")._handle.Close()
