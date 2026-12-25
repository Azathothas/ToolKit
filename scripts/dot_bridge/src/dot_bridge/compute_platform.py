# SPDX-License-Identifier: 0BSD
"""One more dialer for `compute ssh` and `compute proxy`: the tunnel of the official client program.

`codex tcp-tunnel` reaches port 22 of the machine, where the platform's own SSH server listens, and that one connects
us with the lease's SSH server on the loopback (`ssh -W`). It needs neither the portal nor our relay.

The login inside is the one of every other route, with the pinned host key and the client key of the lease. The
platform's server is only a part of the way: it asks for no key, gets none, and its own key is not checked. The user
of the machine can copy that key, so a pin would prove nothing.

The platform can change all this without notice. So the portal is always beside it, a failure pauses this route for
longer and longer, and no failure here says anything about the lease.

One login or command takes this route first, because it opens sooner (`quick`). A connection that lasts, and a copy,
take the portal first (`instead`).
"""

import contextvars
import os
import queue
import random
import re
import signal
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager, suppress

from filelock import Timeout
from websockets.exceptions import ConnectionClosedError

from . import compute_keys, compute_transport
from .compute_draft import local, require, state
from .compute_errors import reason_of, stderr_detail
from .errors import AuthError, BridgeError
from .runtime_env import (
    _owned_windows_child,
    codex_candidates,
    codex_child_env,
    run_subprocess_tree_safe,
    windows_image_problem,
)

ROUTE = "platform"
OLDEST = (0, 177, 0)  # 0.167 does not know --environment-id.
# MEASURED 2026-12-25: in about 700 logins this one never hung. `connect` and `auto` did, 4 times in about 500.
TRANSPORT = "websocket"
OPEN_S = 20
END_S = 3
# It opens in about 3 s (MEASURED). Later than this the portal starts as well, and the first one that is open wins.
QUICK_S = 3
# Where the portal is first, it gets this long before this route is tried. A short fault is over by then.
AFTER_PORTAL_S = 8
PAUSE_S, LONGEST_PAUSE_S = 60, 3600
# The platform's server drops some logins when more than 10 are unfinished (MEASURED). We cannot change that.
OPENINGS = 8
NOTED_S = 60
# OpenSSH on Windows tells its children with this which kind of handles they got. `compute proxy` is such a child. An
# OpenSSH that it starts takes the note for its own handles, and then never answers.
HANDLE_NOTE = "_POSIX_FD_STATE"


def unreachable(what):
    return BridgeError(what, code="upstream_unavailable", details={"reason": "platform_unreachable"})


def environment(home):
    """The program signs in with the login of this profile. It gets nothing that belongs to the bridge or a lease."""
    env = {
        name: value
        for name, value in codex_child_env().items()
        if not name.upper().startswith(("DOT_BRIDGE_", "RUST_LOG")) and not name.upper().endswith(HANDLE_NOTE)
    }
    return {**env, "CODEX_HOME": str(home.resolve())}


def program_argv(home):
    """The first client program of this PC that is new enough, or None."""
    try:
        found = codex_candidates(reject_batch_shims=True)
    except AuthError:
        return None  # The program that the user selected is not there.
    for candidate in found:
        with suppress(OSError, subprocess.SubprocessError):
            if windows_image_problem(candidate.path):
                continue
            shown = run_subprocess_tree_safe([candidate.path, "--version"], env=environment(home), timeout=OPEN_S)
            version = re.match(r"codex(?:-cli)?\s+(\d+)\.(\d+)\.(\d+)", shown.stdout or "")
            if version and tuple(map(int, version.groups())) >= OLDEST:
                return [candidate.path]
    return None


def server_argv(program, row):
    from .compute_session import proxy_command

    name = row["environment_id"]
    plain = isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][\w.:-]{0,199}", name, re.ASCII)
    require(plain, "Invalid environment id.")  # It becomes part of a command that a shell reads.
    tunnel = [*program, "tcp-tunnel", "--environment-id", name, "--port", "22", "--transport", TRANSPORT]
    argv = [compute_keys.binary("ssh"), "-F", "none", "-T"]
    for option in (
        "ProxyCommand=" + proxy_command(tunnel),
        # OpenSSH refuses a new key if it has no file for it (`none`), so it gets the null device.
        *("StrictHostKeyChecking=no", "UserKnownHostsFile=" + os.devnull, "GlobalKnownHostsFile=none"),
        *("PreferredAuthentications=none", "PubkeyAuthentication=no", "PasswordAuthentication=no"),
        *("KbdInteractiveAuthentication=no", "IdentityAgent=none", "IdentitiesOnly=yes", "BatchMode=yes"),
        *("ForwardAgent=no", "ForwardX11=no", "ControlMaster=no", "ControlPath=none", "LogLevel=ERROR"),
        f"ConnectTimeout={OPEN_S}",
        # The service cuts a tunnel after 300 s without a byte (MEASURED), and these are bytes. A dead network ends
        # the connection after two minutes. A guest that stands still does not: the container answers.
        *("ServerAliveInterval=15", "ServerAliveCountMax=8"),
    ):
        argv += ["-o", option]
    return [*argv, "-W", f"127.0.0.1:{compute_transport.port_number(row)}", "agent@machine"]


class Stream:
    """The bytes of the lease's SSH server behind one OpenSSH process, with the calls of PortalSocket.

    It is open once that server has spoken: SSH servers speak first. Until then nothing of the client is read, so the
    caller can still take another way."""

    def __init__(self, argv, env, limit, started=lambda stream: None):
        windows = os.name == "nt"
        # Suspended (0x4) until it is owned: the program that it starts must not outlive it, whoever ends first.
        apart = {"creationflags": subprocess.CREATE_NO_WINDOW | 0x4} if windows else {"start_new_session": True}
        pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
        self.said, self.writing, self.late, self.family = b"", threading.Lock(), False, ExitStack()
        self.proc = subprocess.Popen(argv, env=env, **pipes, **apart)
        if windows:
            self.family.enter_context(_owned_windows_child(self.proc))
        self.listener = threading.Thread(target=self._listen, daemon=True)
        self.listener.start()
        timer = threading.Timer(limit, self.abandon)
        timer.daemon = True
        timer.start()
        self.first = b""
        try:
            started(self)
            while len(self.first) < 4 and (part := self.proc.stdout.read1(compute_transport.CHUNK)):
                self.first += part
        except BaseException:
            self.stop()
            raise
        finally:
            timer.cancel()
        if not self.first.startswith(b"SSH-"):
            self.stop()
            raise self._unopened(limit)

    def _listen(self):
        """Kept and not shown: at a normal end the tunnel says `SSH tunnel stream failed`, too."""
        with suppress(OSError, ValueError):
            while part := self.proc.stderr.read1(4096):
                self.said = (self.said + part)[-4096:]

    def abandon(self):
        self.late = True
        self._kill()

    def _unopened(self, limit):
        found = re.findall(rb"rejected with status:? (\d{3})\b", self.said)
        status = int(found[-1]) if found else None
        if status in (400, 401, 403):
            return BridgeError(
                f"HTTP {status}: the platform's tunnel refused this account or does not know this machine.",
                code="environment_unverified",
                details={"reason": "platform_refused"},
            )
        if status:  # 404 also while a machine starts again, 503 also after its end. The proof of the lease decides.
            return unreachable(f"HTTP {status}: the platform's tunnel does not reach the machine now.")
        if self.late:
            return unreachable(f"No answer over the platform's tunnel in {limit:.0f} s.")
        detail = stderr_detail(self.said)[:200]
        return unreachable("The platform's tunnel did not open." + (f" {detail}" if detail else ""))

    def recv(self):
        data, self.first = self.first or self.proc.stdout.read1(compute_transport.CHUNK), b""
        if not data:
            raise ConnectionClosedError(None, None)  # What `pump` expects of a connection that has ended.
        return data

    def send(self, data):
        with self.writing:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()

    def close(self):
        """No more input. A write that is blocked ends with the process, in `stop`."""
        if self.writing.acquire(blocking=False):
            try:
                with suppress(OSError, ValueError):
                    self.proc.stdin.close()
            finally:
                self.writing.release()

    @property
    def lost(self):
        """Why the connection ended although neither side finished, or None. OpenSSH ends with 0 if a side did."""
        with suppress(subprocess.TimeoutExpired):
            if self.proc.wait(END_S) == 0:
                return None
        return "the connection over the platform's tunnel broke"

    def _kill(self):
        """OpenSSH and the program that it started."""
        if os.name == "nt":
            self.family.close()
        else:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(self.proc.pid, signal.SIGKILL)

    def stop(self):
        self.close()
        with suppress(subprocess.TimeoutExpired):
            self.proc.wait(END_S)
        self._kill()
        with suppress(subprocess.TimeoutExpired):
            self.proc.wait(END_S)
        self.listener.join(END_S)
        for pipe in (self.proc.stdout, self.proc.stderr):
            with suppress(OSError, ValueError):
                pipe.close()


@contextmanager
def opening(manager, worker, wait_until):
    """One of a few places for unfinished logins to one machine. A login that finds none takes the portal."""
    while True:
        for n in random.sample(range(OPENINGS), OPENINGS):
            lock = manager._lease_lock(worker, f"tunnel{n}")
            try:
                lock.acquire(timeout=0)
            except Timeout:
                continue
            try:
                yield
            finally:
                lock.release()
            return
        if time.monotonic() >= wait_until:
            raise BridgeError(
                "Too many logins to this machine start at the same time over the platform's tunnel.",
                code="upstream_unavailable",
                details={"reason": "platform_crowded"},
            )
        time.sleep(0.1)


def connect(manager, worker, row, deadline, wait_until=0, started=lambda stream: None):
    """An open Stream to the lease's SSH server, or why there is none. `started` gets it before it is open."""
    program = program_argv(manager.home)
    if program is None:
        raise BridgeError(
            "The platform route needs the Codex program 0.177.0 or later. DOT_BRIDGE_CODEX_BIN selects one.",
            code="environment_unverified",
            details={"reason": "tunnel_program_missing"},
        )
    manager.asb.auth.read()  # Renews a login that ended, so the program does not use the refresh token beside us.
    with opening(manager, worker, wait_until):
        limit = max(1, min(OPEN_S, deadline - time.monotonic()))
        return Stream(server_argv(program, row), environment(manager.home), limit, started)


def dialed(manager, worker, row, deadline):
    """`connect`, and its result is kept: a failure starts or doubles the pause, a success ends it."""
    try:
        stream = connect(manager, worker, row, deadline, wait_until=time.monotonic() + OPEN_S)
    except Exception as exc:
        failed(manager, worker, exc)
        raise
    worked(manager, worker, row)
    return stream


def failed(manager, worker, exc):
    from .compute_session import failure

    reason = reason_of(exc)
    if reason not in ("tunnel_program_missing", "platform_crowded"):  # Neither is a fault of this route.
        note(manager, worker, failure(exc)[0], for_long=reason == "platform_refused")


def worked(manager, worker, row):
    before = row["compute"].get("platform") or {}
    if not before.get("ok") or not 0 <= time.time() - before["at"] < NOTED_S:
        note(manager, worker)


def note(manager, worker, reason=None, for_long=False):
    """How this route was last, for the next login, status and ls. `reason` names a failure."""
    try:
        with state(manager, worker, 2):
            row = manager.record(worker)
            local(manager, worker, row)
            # A client that tries again and again within one pause counts once.
            before = row["compute"].get("platform") or {}
            now, fails = time.time(), before.get("fails", 0) + (not paused(row["compute"]))
            seen = {"ok": True, "at": now, "reason": "connected"}
            if reason:
                pause = LONGEST_PAUSE_S if for_long else min(LONGEST_PAUSE_S, PAUSE_S * 2 ** min(fails - 1, 10))
                seen = {"ok": False, "at": now, "reason": reason, "fails": fails, "paused_until": now + pause}
            row["compute"]["platform"] = seen
            manager._store(worker, row)
    except Exception:  # noqa: BLE001
        return  # A login never fails for its note.


def paused(member):
    return time.time() < (member.get("platform") or {}).get("paused_until", 0)


class Superseded(Exception):
    """The other route is open already."""


def quick(manager, worker, row, deadline, over_portal):
    """For one login or command: this route first. The portal starts as soon as this one failed, or as well if it is
    not open after QUICK_S. The first open one wins. `over_portal(check)` calls `check` before each of its tries."""
    if paused(row["compute"]):
        return over_portal(lambda: None)
    results, lock, winner, opening_now = queue.SimpleQueue(), threading.Lock(), [], []

    def check(stream=None):
        with lock:
            if winner:
                raise Superseded
            opening_now.extend([stream] if stream else [])

    def enter(name, opener):
        def run():
            try:
                found = opener()
            except Exception as exc:  # noqa: BLE001 - raised in the thread of the caller, or not needed any more
                results.put((name, exc))
                return
            with lock:
                if not winner:
                    winner.append(name)
                    results.put((name, found))
                    return
            found.close()
            found.stop()

        threading.Thread(target=contextvars.copy_context().run, args=(run,), daemon=True).start()

    def result(seconds=float("inf")):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            with suppress(queue.Empty):
                return results.get(timeout=min(0.2, seconds))  # Short, so that Ctrl-C is heard on Windows.
        return None, None

    enter(ROUTE, lambda: connect(manager, worker, row, deadline, started=check))
    name, found = result(QUICK_S)
    if isinstance(found, Exception):
        failed(manager, worker, found)
        return over_portal(lambda: None)
    faults = {}
    if name is None:
        enter("portal", lambda: over_portal(check))
        while isinstance((answer := result())[1], Exception):
            faults.update([answer])
            if answer[0] == ROUTE:
                failed(manager, worker, answer[1])
            if len(faults) == 2:
                raise faults["portal"]
        name, found = answer
    if name == ROUTE:
        worked(manager, worker, row)
        return found
    for stream in opening_now:  # OpenSSH has not read our side yet, so it would outlive a short command.
        stream.abandon()
    if ROUTE not in faults:  # Else each login of a network that swallows the tunnel waited QUICK_S again.
        note(manager, worker, "platform_slow")
    return found


def instead(manager, worker, row, deadline, exc):
    """`auto`, after the portal failed with `exc`: an open Stream, or `exc` again."""
    from .compute_session import failure

    if paused((manager.record(worker) or row)["compute"]):
        raise exc
    try:
        stream = dialed(manager, worker, row, deadline)
    except Exception as second:
        code, what, _ = failure(second)
        if code != "tunnel_program_missing":  # Then this PC has no such route.
            print(f"dot_bridge compute proxy: the platform route failed too: {code}: {what}", file=sys.stderr)
        raise exc from None
    why = failure(exc)[0]
    print(f"dot_bridge compute proxy: the portal failed ({why}). Using the platform route.", file=sys.stderr)
    return stream


def shown_routes(member):
    """The routes of a lease for status and ls. No admission checks this one: null says that nobody used it yet."""
    routes = member.get("routes")
    return {**routes, ROUTE: member.get("platform") or {"ok": None, "reason": "on_demand"}} if routes else {}
