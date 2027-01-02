# SPDX-License-Identifier: 0BSD
"""Own an SSH attempt, including wrappers and proxies holding inherited pipes."""

import contextlib
import functools
from contextvars import ContextVar
import os
import subprocess
import sys
import threading
from pathlib import Path


_native_popen = subprocess.Popen


@functools.lru_cache(maxsize=1)
def _linux_keeper():
    if os.path.exists("/proc/thread-self/status"):
        if __package__:
            from . import ssh_keeper
        else:
            import ssh_keeper
        if ssh_keeper.supported():
            return ssh_keeper


def _keeper():
    if sys.platform == "linux":
        return _linux_keeper()


def prepare():
    """Start the shared keeper while a foreground command can still fork safely."""
    if keeper := _keeper():
        keeper.control()


def _command(argv, options):
    if os.name == "nt":
        from dot_bridge.windows_console import NO_WINDOW, shared_streams, terminal_options

        units = len(subprocess.list2cmdline(argv).encode("utf-16-le", "surrogatepass")) // 2 + 1
        if units > 32767:
            from dot_bridge.errors import CommandTooLong

            raise CommandTooLong(
                f"The quoted SSH command needs {units:,} UTF-16 units. Windows allows 32,767. "
                "Nothing started. Send long data as a file."
            )

        flags = options.get("creationflags", 0)
        if not (flags & NO_WINDOW):
            flags |= terminal_options().get("creationflags", 0)
        if flags & NO_WINDOW and not {"stdin", "stdout", "stderr"} & options.keys():
            options.update(shared_streams())
        options["creationflags"] = flags | 4  # CREATE_SUSPENDED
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
def open_ssh(argv, *, launch=subprocess, use_keeper=True, **options):
    if use_keeper and launch.Popen is _native_popen and (keeper := _keeper()):
        proc = keeper.Process(argv, **options)
    else:
        proc = launch.Popen(_command(argv, options), **options)
    watcher = None
    try:
        if os.name == "nt":
            watcher = _job(proc)
        yield proc
    finally:
        if proc.poll() is None or sys.platform not in ("win32", "linux"):
            stop(proc)
        proc.wait()
        if watcher:
            watcher.join()
        if os.name == "nt":
            proc._handle.Close()
        for stream in (proc.stdin, proc.stdout, getattr(proc, "stderr", None)):
            if stream:
                with contextlib.suppress(OSError):
                    stream.close()


_probe = ContextVar("ssh_family_probe", default=None)


class ProbeCancelled(TimeoutError):
    """The preferred route passed while this optional SSH attempt was running."""


class OptionalProbe:
    """Cancel just the current SSH process of a speculative route check when the preferred route passes."""

    def __init__(self):
        self.lock = threading.Lock()
        self.process = None
        self.cancelled = False

    def cancel(self):
        with self.lock:
            self.cancelled = True
            if self.process is not None and self.process.poll() is None:
                stop(self.process)

    @contextlib.contextmanager
    def active(self, proc):
        with self.lock:
            if self.cancelled:
                raise ProbeCancelled("Another route finished certification.")
            self.process = proc
        try:
            yield
            if self.cancelled and proc.returncode:
                raise ProbeCancelled("Another route finished certification.")
        finally:
            with self.lock:
                self.process = None

    def call(self, fn, *args):
        token = _probe.set(self)
        try:
            return fn(*args)
        finally:
            _probe.reset(token)


def run(argv, *, input=None, timeout=None, capture_output=False, check=False, **options):
    if input is not None:
        options["stdin"] = subprocess.PIPE
    if capture_output:
        options.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    probe = _probe.get()
    with open_ssh(argv, **options) as proc, probe.active(proc) if probe else contextlib.nullcontext():
        out, err = proc.communicate(input, timeout=timeout)
        result = subprocess.CompletedProcess(argv, proc.returncode, out, err)
    if check:
        result.check_returncode()
    return result


@contextlib.asynccontextmanager
async def connect(argv, **options):
    import asyncio

    if keeper := _keeper():
        task = keeper.connect(argv, limit=options.pop("limit", 65536), **options)
    else:
        task = asyncio.create_subprocess_exec(*_command(argv, options), **options)
    start = asyncio.create_task(task)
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
