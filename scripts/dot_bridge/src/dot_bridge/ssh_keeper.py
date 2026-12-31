# SPDX-License-Identifier: 0BSD
"""Linux SSH subreaper. One private socket per caller and one status socket per login."""

import atexit
import contextlib
import gc
import ctypes
import json
import os
import selectors
import signal
import socket
import struct
import subprocess
import sys
import threading
from pathlib import Path

if sys.platform == "linux":
    libc = ctypes.CDLL(None, use_errno=True)
NUMBER = struct.Struct("=i")


def supported():
    if sys.platform != "linux":
        return False
    # The Python build can expose pidfd_open even when the running kernel lacks it.
    try:
        if os.readlink("/proc/self") != str(os.getpid()):
            return False
        os.close(os.pidfd_open(os.getpid()))
        os.close(os.memfd_create("ssh"))
        return True
    except (AttributeError, OSError):
        return False


def set_option(option, value):
    if libc.prctl(option, value, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "Cannot set Linux process ownership")


def pipes(pid):
    for fd in range(3):
        try:
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if target.startswith("pipe:["):
            yield target


def tty_group(fd):
    try:
        return os.tcgetpgrp(fd)
    except OSError:
        return None


def children():
    try:
        with open("/proc/thread-self/children") as stream:
            return map(int, stream.read().split())
    except OSError:
        try:
            return (int(word) for word in os.listdir("/proc") if word.isdecimal())
        except OSError:
            return ()


def reap_proxies(attempt, active):
    # Only adopted children can satisfy waitid. Their PIDs cannot be reused until we reap them.
    try:
        os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return
    others = {entry.pid for entry in active}
    while True:
        changed = False
        for pid in children():
            if pid in others:
                continue
            try:
                status = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                sid = os.getsid(pid)
                if not status:
                    # Interactive attempts can share a session. Only a pipe unique
                    # to this attempt identifies a proxy in that case.
                    if sid != attempt.sid or any(entry.sid == sid for entry in active):
                        owned = attempt.pipes.difference(*(entry.pipes for entry in active))
                        if not owned.intersection(pipes(pid)):
                            continue
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                changed = True
            except (ChildProcessError, ProcessLookupError):
                continue
        if not changed:
            return


class Attempt:
    def __init__(self, channel, stdio, argv, env, cwd, mask, foreground, keep_session, blocked):
        self.channel = channel
        owner = os.getpid()
        # Keep only a terminal used for job control. A reference to a pipe would postpone EOF.
        self.tty = next((os.dup(fd) for fd in stdio if tty_group(fd) == foreground), None) if foreground else None
        self.foreground = foreground
        self.pipes = set()
        for fd in stdio:
            try:
                name = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                continue
            if name.startswith("pipe:["):
                self.pipes.add(name)

        try:
            self.pid = os.fork()
        except OSError:
            if self.tty is not None:
                os.close(self.tty)
            raise
        if not self.pid:
            try:
                set_option(1, signal.SIGKILL)
                if os.getppid() != owner:
                    os._exit(255)
                if keep_session:
                    os.setpgid(0, 0)
                else:
                    os.setsid()
                if self.tty is not None:
                    os.tcsetpgrp(self.tty, os.getpgrp())
                for sig in (signal.SIGPIPE, signal.SIGINT, signal.SIGTERM, signal.SIGCHLD, signal.SIGTTOU):
                    signal.signal(sig, signal.SIG_DFL)
                signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
                os.chdir(cwd)
                os.umask(mask)
                for target, fd in enumerate(stdio):
                    os.dup2(fd, target)
                # Every received descriptor is close-on-exec, including all other logins' control channels.
                if env is None:
                    # Standalone crew and copy programs inherit the keeper's environment.
                    os.execvp(argv[0], argv)
                else:
                    os.execvpe(argv[0], argv, env)
            except BaseException:
                os._exit(255)
        self.sid = os.getsid(0) if keep_session else self.pid

    def finish(self, active):
        pid = self.pid
        # Keep the group leader waitable until its group has received the signal.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)
        # Cancellation may precede setpgid/setsid in the child.
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        if self.tty is not None:
            with contextlib.suppress(OSError):
                if tty_group(self.tty) in (0, pid):
                    os.tcsetpgrp(self.tty, self.foreground)
            os.close(self.tty)
        while True:
            try:
                os.waitpid(-pid, 0)
            except ChildProcessError:
                break
        reap_proxies(self, active)
        with self.channel, contextlib.suppress(OSError):
            self.channel.sendall(NUMBER.pack(255 if code < 0 else code))


def accept(control):
    _, fds, _, _ = socket.recv_fds(control, 1, 5, socket.MSG_CMSG_CLOEXEC)
    if not fds:
        return None
    for fd in fds:
        os.set_inheritable(fd, False)
    channel_fd, message, *stdio = fds
    channel = socket.socket(fileno=channel_fd)
    try:
        with os.fdopen(message, "rb") as stream:
            attempt = Attempt(channel, stdio, *json.load(stream))
        with contextlib.suppress(OSError):
            channel.sendall(NUMBER.pack(attempt.pid))
        return attempt
    except (OSError, ValueError, subprocess.SubprocessError):
        # As for the old guard, an executable which cannot start is a failed SSH attempt.
        with channel, contextlib.suppress(OSError):
            channel.sendall(NUMBER.pack(0) + NUMBER.pack(255))
    finally:
        for fd in stdio:
            os.close(fd)
    return False


def serve(control, owner):
    # In a forked keeper a collection could finalize objects referring to the
    # caller's closed descriptors after their numbers have been reused.
    gc.freeze()
    signal.set_wakeup_fd(-1)
    set_option(36, 1)  # PR_SET_CHILD_SUBREAPER
    signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    with selectors.DefaultSelector() as ready, control:
        parent = os.pidfd_open(owner)
        ready.register(parent, selectors.EVENT_READ, "parent")
        ready.register(control, selectors.EVENT_READ, "request")
        active = {}
        try:
            while True:
                for key, _ in ready.select():
                    if key.data == "parent":
                        return
                    if key.data == "request":
                        attempt = accept(control)
                        if attempt is None:
                            return
                        if attempt:
                            try:
                                pidfd = os.pidfd_open(attempt.pid)
                            except OSError:
                                attempt.finish(active)
                                continue
                            active[attempt] = pidfd
                            ready.register(pidfd, selectors.EVENT_READ, attempt)
                            ready.register(attempt.channel, selectors.EVENT_READ, attempt)
                    elif key.data in active:
                        # Both events can arrive in one batch. A later login can
                        # reuse the fd before the second event is processed.
                        attempt = key.data
                        pidfd = active.pop(attempt)
                        ready.unregister(pidfd)
                        ready.unregister(attempt.channel)
                        os.close(pidfd)
                        attempt.finish(active)
        finally:
            os.close(parent)
            while active:
                attempt, pidfd = active.popitem()
                os.close(pidfd)
                attempt.finish(active)


if __name__ == "__main__":
    serve(socket.socket(fileno=int(sys.argv[1])), int(sys.argv[2]))


# Caller side. Popen still constructs and drains all its ordinary pipes. The keeper alone
# forks the executable, waits for its status and closes its proxies before returning it.
_lock = threading.Lock()
_server = None


def _end():
    global _server
    if _server:
        control, process = _server
        _server = None
        with contextlib.suppress(OSError):
            control.send(b"-")
        control.close()
        if isinstance(process, int):
            os.waitpid(process, 0)
        else:
            process.wait()


def _forked():
    global _lock, _server
    if _server:
        _server[0].close()
    _server = None
    _lock = threading.Lock()


if sys.platform == "linux":
    atexit.register(_end)
    os.register_at_fork(after_in_child=_forked)


def control():
    global _server
    with _lock:
        if _server is None:
            left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            owner = os.getpid()
            try:
                if threading.current_thread() is threading.main_thread() and len(os.listdir("/proc/self/task")) == 1:
                    process = os.fork()
                    if not process:
                        try:
                            # Never keep a lock, pipe or output file of the caller alive.
                            fd = right.fileno()
                            for word in os.listdir("/proc/self/fd"):
                                if int(word) != fd:
                                    with contextlib.suppress(OSError):
                                        os.close(int(word))
                            null = os.open(os.devnull, os.O_RDWR)
                            for std in range(3):
                                os.dup2(null, std)
                            serve(right, owner)
                        finally:
                            os._exit(0)
                else:
                    path = Path(__file__)
                    script = [str(path)] if path.is_file() else ["-c", __loader__.get_data(str(path)).decode()]
                    process = subprocess.Popen(
                        [sys.executable, "-IS", *script, str(right.fileno()), str(owner)],
                        pass_fds=(right.fileno(),),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
            except BaseException:
                left.close()
                raise
            finally:
                right.close()
            _server = left, process
        return _server[0]


class Process(subprocess.Popen):
    """Keep Popen's pipe setup and communicate. Only the keeper can waitpid the login."""

    def _execute_child(
        self,
        args,
        executable,
        preexec_fn,
        close_fds,
        pass_fds,
        cwd,
        env,
        startupinfo,
        creationflags,
        shell,
        p2cread,
        p2cwrite,
        c2pread,
        c2pwrite,
        errread,
        errwrite,
        restore_signals,
        gid,
        gids,
        uid,
        umask,
        start_new_session,
        *group,
    ):
        if executable or preexec_fn or pass_fds or shell or any(x is not None for x in (gid, gids, uid)):
            raise ValueError("Unsupported SSH process options")
        std = [fd if fd >= 0 else i for i, fd in enumerate((p2cread, c2pwrite, errwrite))]
        parent = control()
        local, remote = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            if umask < 0:
                with open("/proc/thread-self/status", "rb") as stream:
                    umask = next(int(line.split()[1], 8) for line in stream if line.startswith(b"Umask:"))
            foreground = (
                os.getpgrp() if not start_new_session and any(tty_group(fd) == os.getpgrp() for fd in std) else None
            )
            keep_session = bool(foreground)
            if not start_new_session and not keep_session:
                try:
                    tty = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
                except OSError:
                    pass
                else:
                    keep_session = True
                    os.close(tty)
            if env is None and __package__:
                # A long-running client can supply different inputs for each call.
                from .registry import process as bridge_env

                env = bridge_env.copy()
            request = [
                [os.fsdecode(word) for word in args],
                dict(env) if env is not None else None,
                os.path.abspath(cwd or "."),
                umask,
                foreground,
                keep_session,
                list(signal.pthread_sigmask(signal.SIG_BLOCK, [])),
            ]
            # A large command or environment can exceed a Unix socket's maximum packet size.
            with os.fdopen(os.memfd_create("ssh"), "w+b") as message:
                message.write(json.dumps(request).encode())
                message.seek(0)
                socket.send_fds(parent, [b"+"], [remote.fileno(), message.fileno(), *std])
            remote.close()
            data = local.recv(NUMBER.size, socket.MSG_WAITALL)
            if len(data) != NUMBER.size:
                raise OSError(
                    "The SSH keeper stopped during launch. The command may have started. Check its result before repeating."
                )
            self.pid = NUMBER.unpack(data)[0]
            self.status = local
            self._child_created = True
            self._close_pipe_fds(p2cread, p2cwrite, c2pread, c2pwrite, errread, errwrite)
        except BaseException:
            local.close()
            raise
        finally:
            remote.close()

    def _wait(self, timeout=None):
        with self._waitpid_lock:
            if self.returncode is None:
                with selectors.DefaultSelector() as ready:
                    ready.register(self.status, selectors.EVENT_READ)
                    if not ready.select(timeout):
                        raise subprocess.TimeoutExpired(self.args, timeout)
                data = self.status.recv(NUMBER.size, socket.MSG_WAITALL)
                self.returncode = NUMBER.unpack(data)[0] if data else 255
                self.status.close()
            return self.returncode

    def _internal_poll(self, *args, **kwargs):
        if self.returncode is None and self._waitpid_lock.acquire(False):
            try:
                try:
                    data = self.status.recv(NUMBER.size, socket.MSG_DONTWAIT | socket.MSG_PEEK)
                except BlockingIOError:
                    return None
                if len(data) == NUMBER.size or not data:
                    self.returncode = NUMBER.unpack(data)[0] if data else 255
                    self.status.close()
            finally:
                self._waitpid_lock.release()
        return self.returncode

    def send_signal(self, sig):
        # The channel identifies this attempt even after its PID has been reused.
        with contextlib.suppress(OSError):
            self.status.shutdown(socket.SHUT_WR)


async def connect(argv, *, limit, **options):
    import asyncio
    from asyncio.base_subprocess import BaseSubprocessTransport

    class Transport(BaseSubprocessTransport):
        def send_signal(self, sig):
            # On Unix asyncio otherwise signals the numeric PID directly.
            # A suspended login cannot process SIGTERM. Cancel via its keeper.
            self._check_proc()
            self._proc.send_signal(sig)

        def _start(self, args, shell, stdin, stdout, stderr, bufsize, **kwargs):
            self._proc = Process(args, stdin=stdin, stdout=stdout, stderr=stderr, bufsize=bufsize, **kwargs)

    loop = asyncio.get_running_loop()
    protocol = asyncio.subprocess.SubprocessStreamProtocol(limit=limit, loop=loop)
    waiter = loop.create_future()
    transport = Transport(
        loop,
        protocol,
        argv,
        False,
        options.pop("stdin", None),
        options.pop("stdout", None),
        options.pop("stderr", None),
        0,
        waiter=waiter,
        **options,
    )
    proc = transport.get_extra_info("subprocess")
    fd = proc.status.fileno()

    def exited():
        loop.remove_reader(fd)
        transport._process_exited(proc.wait())

    loop.add_reader(fd, exited)
    try:
        await waiter
    except BaseException:
        proc.kill()
        transport.close()
        raise
    return asyncio.subprocess.Process(transport, protocol, loop)
