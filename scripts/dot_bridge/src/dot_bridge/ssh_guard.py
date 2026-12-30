# SPDX-License-Identifier: 0BSD
"""Linux only. Run isolated, never in a preexec hook of a threaded caller."""

import ctypes
import os
import signal
import sys


def pipes(pid):
    for fd in range(3):
        try:
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if target.startswith("pipe:["):
            yield target


def reap_proxies(inherited):
    """The group dialer starts a second group. Only adopted children remain here."""
    while True:
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return

        # Some kernels omit /proc/thread-self/children. Verify parenthood
        # with waitid before acting on any PID. As the only reaper we know
        # this PID cannot be reused until we wait for it.
        try:
            if os.readlink("/proc/self") != str(os.getpid()):
                return
            candidates = os.listdir("/proc")
        except OSError:
            return  # The original process group works without procfs.
        killed = False
        for word in candidates:
            if not word.isdecimal():
                continue
            pid = int(word)
            try:
                os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                # Detached services in their own session with independent
                # streams (such as a shared master) own their own lifetime.
                if os.getsid(pid) == os.getsid(0) or inherited.intersection(pipes(pid)):
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
                    killed = True
            except (ChildProcessError, ProcessLookupError):
                continue
        if not killed:
            return


def main(owner, argv):
    # Only the immediate child receives the death signal. Stay alive to kill
    # the whole group, even when the configured wrapper exits before SSH.
    events = {signal.SIGCHLD, signal.SIGTERM}
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, events)
    libc = ctypes.CDLL(None)
    if libc.prctl(36, 1, 0, 0, 0) or libc.prctl(1, signal.SIGTERM, 0, 0, 0) or os.getppid() != owner:
        return 255

    # Preserve terminal input for interactive logins.
    tty = None
    for fd in range(3):
        try:
            if os.isatty(fd) and os.tcgetpgrp(fd) == os.getpgrp():
                tty = fd
                break
        except OSError:
            continue  # An inherited terminal may belong to a different session.
    signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    inherited = set(pipes("self"))
    child = os.fork()
    if not child:
        os.setpgid(0, 0)
        if tty is not None:
            os.tcsetpgrp(tty, os.getpgrp())
        for sig in (signal.SIGTTOU, signal.SIGPIPE, signal.SIGINT):
            signal.signal(sig, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        try:
            os.execvp(argv[0], argv)
        except OSError:
            os._exit(255)

    try:
        try:
            os.setpgid(child, child)
        except PermissionError:
            pass  # Already in exec.
        for fd in range(3):
            if fd != tty:
                try:
                    os.close(fd)
                except OSError:
                    pass
        while signal.sigwait(events) == signal.SIGCHLD:
            if os.waitid(os.P_PID, child, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                break
    finally:
        # Keep the leader unreaped until after killpg so its id cannot be reused.
        try:
            os.killpg(child, signal.SIGKILL)
        except ProcessLookupError:
            pass
        result = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        if tty is not None:
            try:
                os.tcsetpgrp(tty, os.getpgrp())
            except OSError:
                pass
        # Wait for the group first so orphaned proxies reach the subreaper.
        while True:
            try:
                os.waitpid(-child, 0)
            except ChildProcessError:
                break
        reap_proxies(inherited)
    # A signal means the SSH transport ended. Never wrap a negative
    # signal number into a successful remote command or shell error.
    return 255 if result < 0 else result


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]), sys.argv[2:]))
