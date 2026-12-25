# SPDX-License-Identifier: 0BSD
"""One more dialer for `compute ssh` and `compute proxy`: the tunnel of the official client program.

`codex tcp-tunnel` reaches port 22 of the machine, where the platform's own SSH server listens, and that one connects
us with the lease's SSH server on the loopback (`ssh -W`). It needs neither the portal nor our relay.

The login inside is the one of every other route, with the pinned host key and the client key of the lease. The
platform's server is only a part of the way: it asks for no key, gets none, and its own key is not checked. The user
of the machine can copy that key, so a pin would prove nothing.

The platform can change all this without notice. So it is the last route that `auto` tries, a failure pauses it for
longer and longer, and no failure here says anything about the lease.
"""

import json
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, suppress

from websockets.exceptions import ConnectionClosedError

from . import compute_keys, compute_transport
from .compute_draft import local, require, state
from .compute_errors import stderr_detail
from .errors import AuthError, BridgeError
from .fileio import atomic_write_bytes
from .runtime_env import (
    _owned_windows_child,
    codex_candidates,
    codex_child_env,
    run_subprocess_tree_safe,
    windows_image_problem,
)

ROUTE = "platform"
OLDEST = (0, 177, 0)  # 0.167 does not know --environment-id.
# Never `auto`, which one version is reported to hang with on Windows (#190). The portal is a WebSocket too, so the
# second one is for a network that lets none through.
TRANSPORTS = ("websocket", "connect")
OPEN_S = 20
END_S = 3
QUICK_S = 5  # A failure after this time was no dropped login.
# The portal gets this long before `auto` tries this route. A short fault is over by then.
AFTER_PORTAL_S = 8
PAUSE_S, LONGEST_PAUSE_S = 60, 600
# OpenSSH on Windows tells its children with this which kind of handles they got. `compute proxy` is such a child. An
# OpenSSH that it starts takes the note for its own handles, and then never answers.
HANDLE_NOTE = "_POSIX_FD_STATE"
# The program would take it in place of the login of the profile, and the tunnel refuses it.
OTHER_LOGIN = "CODEX_ACCESS_TOKEN"


def unreachable(what):
    return BridgeError(what, code="upstream_unavailable", details={"reason": "platform_unreachable"})


def environment(home):
    """What the program gets: its home, and nothing that belongs to the bridge or a lease."""
    env = {
        name: value
        for name, value in codex_child_env().items()
        if not name.upper().startswith(("DOT_BRIDGE_", "RUST_LOG", OTHER_LOGIN))
        and not name.upper().endswith(HANDLE_NOTE)
    }
    return {**env, "CODEX_HOME": str(home.resolve())}


def tunnel_home(auth, home):
    """A home for the tunnels of this profile: its access key, without the key that renews it.

    With the complete login each program renews by itself in the last 5 minutes of the access key. Many tunnels that
    start together would all do that with the same key, and the service can end the whole login for it. So only the
    bridge renews, one at a time for each profile (`auth.read`). This kind of login is one that its owner renews."""
    key = auth.read()
    tokens = dict(id_token=key.access_token, access_token=key.access_token, refresh_token="", account_id=key.account_id)
    # Without `last_refresh` or with no `refresh_token` at all the program takes this for no login.
    renewed = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(key.last_refresh_at or time.time()))
    login = {"auth_mode": "chatgptAuthTokens", "OPENAI_API_KEY": None, "tokens": tokens, "last_refresh": renewed}
    data = json.dumps(login).encode()
    path = home.resolve() / ".dot_bridge" / "tunnel" / "auth.json"
    if not path.is_file() or path.read_bytes() != data:
        atomic_write_bytes(path, data, require_private=True)
    return path.parent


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


def server_argv(program, row, transport):
    from .compute_session import proxy_command

    name = row["environment_id"]
    plain = isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][\w.:-]{0,199}", name, re.ASCII)
    require(plain, "Invalid environment id.")  # It becomes part of a command that a shell reads.
    tunnel = [*program, "tcp-tunnel", "--environment-id", name, "--port", "22", "--transport", transport]
    argv = [compute_keys.binary("ssh"), "-F", "none", "-T"]
    for option in (
        "ProxyCommand=" + proxy_command(tunnel),
        # OpenSSH refuses a new key if it has no file for it (`none`), so it gets the null device.
        *("StrictHostKeyChecking=no", "UserKnownHostsFile=" + os.devnull, "GlobalKnownHostsFile=none"),
        *("PreferredAuthentications=none", "PubkeyAuthentication=no", "PasswordAuthentication=no"),
        *("KbdInteractiveAuthentication=no", "IdentityAgent=none", "IdentitiesOnly=yes", "BatchMode=yes"),
        *("ForwardAgent=no", "ForwardX11=no", "ControlMaster=no", "ControlPath=none", "LogLevel=ERROR"),
        f"ConnectTimeout={OPEN_S}",
        # A dead network ends the connection after two minutes. A guest that stands still does not: the container
        # answers these, and it goes on.
        *("ServerAliveInterval=20", "ServerAliveCountMax=6"),
    ):
        argv += ["-o", option]
    return [*argv, "-W", f"127.0.0.1:{compute_transport.port_number(row)}", "agent@machine"]


class Stream:
    """The bytes of the lease's SSH server behind one OpenSSH process, with the calls of PortalSocket.

    It is open once that server has spoken: SSH servers speak first. Until then nothing of the client is read, so the
    caller can still take another way."""

    def __init__(self, argv, env, limit):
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
        timer = threading.Timer(limit, self._expire)
        timer.daemon = True
        timer.start()
        self.first = b""
        try:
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

    def _expire(self):
        self.late = True
        self._kill()

    def _unopened(self, limit):
        found = re.findall(rb"rejected with status:? (\d{3})\b", self.said)
        status = int(found[-1]) if found else None
        if status in (401, 403):
            return BridgeError(
                f"HTTP {status}: the platform's tunnel refused this account.",
                code="environment_unverified",
                details={"reason": "platform_refused"},
            )
        if status:  # Also 404, which it says while a machine starts again.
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


def connect(manager, worker, row, deadline, because=None):
    """An open Stream to the lease's SSH server, or why there is none. A failure starts or doubles the pause.
    `because` is the reason of the portal that failed before."""
    from .compute_session import failure

    program = program_argv(manager.home)
    if program is None:
        raise BridgeError(
            "The platform route needs the Codex program 0.177.0 or later. DOT_BRIDGE_CODEX_BIN selects one.",
            code="environment_unverified",
            details={"reason": "tunnel_program_missing"},
        )
    home = tunnel_home(manager.asb.auth, manager.home)
    try:
        for transport in (*TRANSPORTS, None):
            begun = time.monotonic()
            try:
                limit = max(1, min(OPEN_S, deadline - begun))
                argv = server_argv(program, row, transport or TRANSPORTS[0])
                stream = Stream(argv, environment(home), limit)
                break
            except BridgeError as exc:
                quick = time.monotonic() - begun < QUICK_S
                if transport is None or getattr(exc, "code", None) != "upstream_unavailable":
                    raise
                if transport == TRANSPORTS[-1]:
                    if not quick:
                        raise
                    # OpenSSH servers drop some of many logins that begin at once. Those come back spread out.
                    time.sleep(random.uniform(0.5, 2))
    except Exception as exc:
        note(manager, worker, failure(exc)[0])
        raise
    note(manager, worker, because=because)
    return stream


def note(manager, worker, reason=None, because=None):
    """How this route was last, for `auto`, status and ls. `reason` names a failure, `because` the one of the portal
    that this login had before."""
    try:
        with state(manager, worker, 2):
            row = manager.record(worker)
            local(manager, worker, row)
            # A client that tries again and again within one pause counts once.
            before = row["compute"].get("platform") or {}
            now, fails = time.time(), before.get("fails", 0) + (not paused(row["compute"]))
            seen = {"ok": True, "at": now, "reason": "connected"}
            if because:
                seen["portal_failed"] = because
            if reason:
                if before.get("ok") and 0 <= now - before["at"] < PAUSE_S:
                    return  # It worked a moment ago, so one login was dropped. That is no reason for a pause.
                pause = min(LONGEST_PAUSE_S, PAUSE_S * 2 ** min(fails - 1, 10))
                seen = {"ok": False, "at": now, "reason": reason, "fails": fails, "paused_until": now + pause}
            row["compute"]["platform"] = seen
            manager._store(worker, row)
    except Exception:  # noqa: BLE001
        return  # A login never fails for its note.


def paused(member):
    left = (member.get("platform") or {}).get("paused_until", 0) - time.time()
    return 0 < left <= LONGEST_PAUSE_S  # More is another clock.


def instead(manager, worker, row, deadline, exc):
    """`auto`, after the portal failed with `exc`: an open Stream, or `exc` again."""
    from .compute_session import failure

    if paused((manager.record(worker) or row)["compute"]):
        raise exc
    try:
        stream = connect(manager, worker, row, deadline, failure(exc)[0])
    except Exception as second:
        code, what, _ = failure(second)
        if code != "tunnel_program_missing":  # Then this PC has no such route.
            print(f"dot_bridge compute proxy: the platform route failed too: {code}: {what}", file=sys.stderr)
        raise exc from None
    why = failure(exc)[0]
    print(f"dot_bridge compute proxy: the portal failed ({why}). Using the platform route.", file=sys.stderr)
    return stream


def after_portal(manager, worker, row):
    """`auto` on an enrolled guest whose portal does not answer: the tailnet if it does, else this route."""
    from .compute_session import ssh

    with suppress(Exception):
        if ssh(manager, worker, row, "tailnet", ["true"], timeout=OPEN_S, capture_output=True).returncode == 0:
            return "tailnet"
    return "tailnet" if paused(row["compute"]) or program_argv(manager.home) is None else ROUTE


def helped(member):
    """The last login, a moment ago, came through here because the portal had failed."""
    seen = member.get("platform") or {}
    return bool(seen.get("portal_failed")) and 0 <= time.time() - seen["at"] < PAUSE_S


def warnings(member, now):
    """A portal that fails while the logins go on is still a fault that somebody has to see."""
    seen = member.get("platform") or {}
    if seen.get("portal_failed") and 0 <= now - seen["at"] < LONGEST_PAUSE_S:
        yield f"The portal failed at the last login ({seen['portal_failed']}). Logins use the platform route."


def certify_instead(manager, worker, row, wrong):
    """No route of an admission passed. The same checks over this one, or None: then the others say what is wrong."""
    from .compute_admission import certify, issue, observe
    from .compute_session import ticket

    if program_argv(manager.home) is None:
        return None
    local(manager, worker, row)
    token = issue(row["compute"], "certify")  # A route that was refused has ended the ticket of this pass.
    manager._store(worker, row)
    with ticket(token):
        verdict = observe(lambda: certify(manager, worker, row, ROUTE, wrong, lambda: None))
    return verdict if verdict["ok"] else None


def certified_alone(member):
    """The last admission found the portal closed, and ran its checks over this route."""
    routes = member.get("routes", {})
    return bool(routes.get(ROUTE, {}).get("ok")) and not routes.get("portal", {}).get("ok")


def shown_routes(member):
    """The routes of a lease for status and ls. Null says that nobody used this one yet."""
    routes = member.get("routes")
    used = member.get("platform") or (routes or {}).get(ROUTE) or {"ok": None, "reason": "on_demand"}
    return {**routes, ROUTE: used} if routes else {}
