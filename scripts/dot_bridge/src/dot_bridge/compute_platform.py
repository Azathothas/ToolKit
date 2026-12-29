# SPDX-License-Identifier: 0BSD
"""One more dialer for `compute ssh` and `compute proxy`: the tunnel of the official client program.

`codex tcp-tunnel` reaches port 22 of the machine, where the platform's own SSH server listens, and that one connects
us with the lease's SSH server on the loopback (`ssh -W`). It needs neither the portal nor our relay.

The login inside is the one of every other route, with the pinned host key and the client key of the lease. The
platform's server is only a part of the way: it asks for no key, gets none, and its own key is not checked. The user
of the machine can copy that key, so a pin would prove nothing.

The platform can change all this without notice. So the portal comes first and this route starts beside it (`race`,
which also knows the tailnet of an enrolled guest), a failure pauses this route for longer and longer, and no failure
here says anything about the lease. A login takes as long as over the portal: 4.9 s and 4.8 s (MEASURED).
"""

import contextvars
import json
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

from .profile_paths import make_directory
from . import compute_keys, compute_transport
from .auth import EXPIRY_SKEW_SECONDS
from .compute_draft import local, require, state
from .compute_errors import Outcome, classify_failure, reason_of, stderr_detail
from .errors import AuthError, BridgeError
from .fileio import atomic_write_bytes, atomic_write_text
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
# A portal that is not open by then gets this route beside it, and the first open one wins.
BESIDE_S = 3
SLOW_S = 5  # This route usually opens in about 3 s.
LATELY_S = 300  # So long after a fault of the portal the next logins start with this route.
PAUSE_S, LONGEST_PAUSE_S = 60, 600
AGED_S = 3600  # Failures of so long ago say nothing about now.
DROPPED_S = 5  # A login that a busy server dropped ends sooner than this.
# The platform's server drops some logins when more than 10 are unfinished (MEASURED). We cannot change that.
OPENINGS = 8
PORTAL_CLOSED = (
    "The portal of this lease did not pass its checks, so the platform route admitted it. Logins use the portal again "
    "as soon as it opens. compute up --resume checks it."
)
NOTED_S = 30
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
        and not name.upper().endswith(compute_keys.HANDLE_NOTE)
    }
    return {**env, "CODEX_HOME": str(home.resolve())}


def tunnel_folder(home):
    return home.resolve() / ".dot_bridge" / "tunnel"


def tunnel_home(auth, home, renew=True):
    """A home for the tunnels of this profile: its access key, without the key that renews it.

    With the complete login each program renews by itself in the last 5 minutes of the access key. Many tunnels that
    start together would all do that with the same key, and the service can end the whole login for it. So only the
    bridge renews, one at a time for each profile (`auth.read`). This kind of login is one that its owner renews.

    `renew` is False for a tunnel that races the portal: the winner can end this process in the middle of a renewal,
    and the new key would be lost. An old key then leaves the login to the portal, which renews before it dials."""
    key = auth.read() if renew else auth.read(refresh_if_expired=False)
    if not renew and key.claims.is_expired(skew_seconds=EXPIRY_SKEW_SECONDS + PAUSE_S):
        raise BridgeError(
            "The login of this profile is due for its renewal.",
            code="upstream_unavailable",
            details={"reason": "login_renewal_due"},
        )
    tokens = dict(id_token=key.access_token, access_token=key.access_token, refresh_token="", account_id=key.account_id)
    # Without `last_refresh` or with no `refresh_token` at all the program takes this for no login. The time has to be
    # the same one at each login, or each of them would write the file again.
    renewed = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(key.last_refresh_at or key.claims.iat or 0))
    login = {"auth_mode": "chatgptAuthTokens", "OPENAI_API_KEY": None, "tokens": tokens, "last_refresh": renewed}
    data = json.dumps(login).encode()
    path = tunnel_folder(home) / "auth.json"
    if not holds(path, data):
        try:
            atomic_write_bytes(path, data, require_private=True)
        except OSError as exc:
            if not holds(path, data):  # Else another login of this moment wrote the same.
                raise unreachable(f"The login for the tunnels could not be written ({type(exc).__name__}).") from exc
    return path.parent


def holds(path, data):
    try:
        return path.read_bytes() == data
    except OSError:
        return False  # Not there yet, or another login replaces it at this moment.


def mark(path):
    """The file as it is now. An unpacked package can have an old date, but never the old time of its change."""
    seen = os.stat(path)
    return [path, seen.st_size, seen.st_mtime_ns, seen.st_ctime_ns]


def program_argv(home):
    """The first client program of this PC that is new enough, or None. One that was asked before is not asked again."""
    try:
        found = codex_candidates(reject_batch_shims=True)
        make_directory(tunnel_folder(home), parents=True, exist_ok=True)
    except (AuthError, OSError):
        return None  # The program that the user selected is not there, or its folder cannot be made.
    known = tunnel_folder(home) / "program.json"
    for candidate in found:
        with suppress(OSError, ValueError):
            if json.loads(known.read_text(encoding="utf-8")) == mark(candidate.path):
                return [candidate.path]
    env = environment(tunnel_folder(home))  # No program that this route starts ever sees the complete login.
    for candidate in found:
        with suppress(OSError, subprocess.SubprocessError):
            if windows_image_problem(candidate.path):
                continue
            asked = mark(candidate.path)
            shown = run_subprocess_tree_safe([candidate.path, "--version"], env=env, timeout=OPEN_S)
            version = re.match(r"codex(?:-cli)?\s+(\d+)\.(\d+)\.(\d+)", shown.stdout or "")
            if version and tuple(map(int, version.groups())) >= OLDEST:
                with suppress(OSError):
                    atomic_write_text(known, json.dumps(asked))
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
            self.abandon()  # At once: a short command of the other route can end this process within `stop`.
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
        detail = stderr_detail(self.said, child=True)[:200]
        fault = unreachable("The platform's tunnel did not open." + (f" {detail}" if detail else ""))
        fault.dropped = True  # As far as we can see: no answer of the service, and no silence.
        return fault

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
def opening(manager, worker, wait_until, check):
    """One of a few places for unfinished logins to one machine. The others wait, and `check` ends that."""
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
        check()
        time.sleep(random.uniform(0.05, 0.2))


TRIES = 3


def connect(manager, worker, row, deadline, started=lambda stream=None: None, renew=True):
    """An open Stream to the lease's SSH server, or why there is none. `started` gets it before it is open."""
    program = program_argv(manager.home)
    if program is None:
        raise BridgeError(
            "The platform route needs the Codex program 0.177.0 or later. DOT_BRIDGE_CODEX_BIN selects one.",
            code="environment_unverified",
            details={"reason": "tunnel_program_missing"},
        )
    for left in reversed(range(TRIES)):
        try:
            with opening(manager, worker, deadline - OPEN_S, started):
                home = tunnel_home(manager.asb.auth, manager.home, renew)
                started()  # The version check can take a while, and the portal can be open by now.
                begun = time.monotonic()
                limit = max(1, min(OPEN_S, deadline - begun))
                return Stream(server_argv(program, row), environment(home), limit, started)
        except BridgeError as exc:
            # OpenSSH servers drop some of many logins that begin at once. Those come back spread out.
            if not getattr(exc, "dropped", False) or not left or time.monotonic() - begun >= DROPPED_S:
                raise
        time.sleep(random.uniform(0.5, 2))


def dialed(manager, worker, row, deadline, because=None):
    """`connect`, and its result is kept: a failure starts or doubles the pause, a success ends it. `because` is the
    reason of the portal that failed before."""
    try:
        stream = connect(manager, worker, row, deadline)
    except Exception as exc:
        failed(manager, worker, exc)
        raise
    worked(manager, worker, row, because)
    return stream


NO_FAULT = ("tunnel_program_missing", "platform_crowded", "login_renewal_due")


def failed(manager, worker, exc):
    from .compute_session import failure

    if reason_of(exc) not in NO_FAULT:  # Those say nothing about this route.
        note(manager, worker, failure(exc)[0], for_long=reason_of(exc) == "platform_refused")


def worked(manager, worker, row, because=None):
    before = row["compute"].get("platform") or {}
    at = before.get("portal_failed_at", 0) if because else before.get("at", 0)
    if not before.get("ok") or not 0 <= time.time() - at < NOTED_S:
        note(manager, worker, because=because)


def note(manager, worker, reason=None, because=None, for_long=False, portal_works=False):
    """How this route was last, for the next login, status and ls. `reason` names a failure, `because` the one of the
    portal that this login had before. `portal_works` takes that one back."""
    try:
        with state(manager, worker, 2):
            row = manager.record(worker)
            local(manager, worker, row)
            before, now = row["compute"].get("platform") or {}, time.time()
            if portal_works:
                rest = {key: value for key, value in before.items() if not key.startswith("portal_failed")}
                row["compute"]["platform"] = rest
                manager._store(worker, row)
                return
            seen = {"ok": True, "at": now, "reason": "connected"}
            if reason:
                ago = now - before.get("at", 0)
                if before.get("ok") and 0 <= ago < PAUSE_S:
                    return  # It worked a moment ago, so one login was dropped. That is no reason for a pause.
                # A client that tries again and again within one pause counts once.
                fails = (before.get("fails", 0) if 0 <= ago < AGED_S else 0) + (not paused(row["compute"]))
                pause = LONGEST_PAUSE_S if for_long else min(LONGEST_PAUSE_S, PAUSE_S * 2 ** min(fails - 1, 10))
                seen = {"ok": False, "at": now, "reason": reason, "fails": fails, "paused_until": now + pause}
            kept = {key: before[key] for key in ("portal_failed", "portal_failed_at") if key in before}
            portal = {"portal_failed": because, "portal_failed_at": now} if because else kept
            row["compute"]["platform"] = {**seen, **portal}
            manager._store(worker, row)
    except Exception:  # noqa: BLE001
        return  # A login never fails for its note.


def paused(member):
    left = (member.get("platform") or {}).get("paused_until", 0) - time.time()
    return 0 < left <= LONGEST_PAUSE_S  # More is another clock.


class Superseded(Exception):
    """Another way is open already, or nobody waits any more."""


PORTAL, TAILNET, STUMBLED, SLOW = "portal", "tailnet", "portal stumbled", "portal_slow"
FULL = "portal_busy"  # All connections that the relay takes are in use. That is no fault, so nobody is warned.


class Lanes:
    """The ways of one login, each in a thread of its own. The first one that opens wins, and the others end."""

    def __init__(self):
        self.results, self.lock = queue.SimpleQueue(), threading.Lock()
        self.winner, self.opening = None, []

    def check(self, stream=None):
        """Before each try of the portal, and with each tunnel that starts."""
        with self.lock:
            if self.winner:
                raise Superseded
            if stream:
                self.opening.append((stream, time.monotonic()))

    def enter(self, name, opener):
        def run():
            try:
                found = opener()
            except Exception as exc:  # noqa: BLE001 - raised in the thread of the caller, or not needed any more
                self.results.put((name, exc))
                return
            with self.lock:
                if not self.winner:
                    self.winner = name
                    # Before the other thread can report that it was superseded.
                    self.results.put((name, found))
                    return
            found.close()
            found.stop()

        threading.Thread(target=contextvars.copy_context().run, args=(run,), daemon=True).start()

    def result(self, until):
        while (left := until - time.monotonic()) > 0:
            with suppress(queue.Empty):
                return self.results.get(timeout=min(0.2, left))  # Short, so that Ctrl-C is heard on Windows.
        return None, None

    def __enter__(self):
        return self

    def __exit__(self, fault, *rest):
        """The tunnel has a session of its own. It hears nothing of Ctrl-C, and it has not read our side yet, so it
        would outlive this process for up to OPEN_S."""
        with self.lock:
            won, self.winner = self.winner, self.winner or "nobody"
        for stream, _ in self.opening if fault or won != ROUTE else ():
            stream.abandon()


def tailnet_certified(member):
    """The last admission took a login over the tailnet, and the guest still is this device."""
    found = (member.get("routes") or {}).get("tailnet") or {}
    return bool(found.get("ok") and (member.get("guest_node") or {}).get("node_sha"))


def over_tailnet(manager, worker, deadline):
    """The guest itself, past the service. The other ways end where the service ended the lease, but a guest that still
    runs answers here for as long as it lives. So this way asks the service first. If that does not answer, the proof
    of the last minutes counts, as for every login."""
    from .compute_admission import LeaseRowChanged, authorize, prove
    from .compute_guest_tailnet import Wire, ssh_target  # The code of the workers comes with it, 0.15 s.
    from .upstream import request_deadline

    with request_deadline(deadline):
        for left in (2, 1, 0):
            try:
                _, row = authorize(manager, worker, purpose="proxy")
                prove(manager, worker, row, renews=False)
                break
            except LeaseRowChanged:  # Another login stored something meanwhile, maybe a refusal. Look at that.
                if not left:
                    raise
            except Exception as exc:
                exc.from_the_proof = True
                raise
    return Wire(ssh_target(manager, row["compute"]))


def race(manager, worker, row, deadline, over_portal):
    """`auto`: an open connection over the portal, this route or the tailnet of the guest, or the fault of the portal.

    The portal starts first. The next way starts beside it after BESIDE_S, or as soon as a try of the portal fails. If
    the portal of this lease failed in the last minutes, this route is the first. `over_portal(check, stumbled)` calls
    `check` before each of its tries and `stumbled` with the fault of each one.

    No way is tried out before: a login that only looks costs as much as the login itself, 4.4 s (MEASURED)."""
    from .compute_session import failure

    member = row["compute"]
    waiting = [ROUTE, PORTAL] if portal_failed(member, LATELY_S) else [PORTAL, ROUTE]
    if paused(member):
        waiting.remove(ROUTE)
    if tailnet_certified(member):
        waiting.append(TAILNET)
    if waiting == [PORTAL]:
        found = over_portal()
        portal_works(manager, worker, member)
        return found
    with Lanes() as lanes:
        openers = {
            PORTAL: lambda: over_portal(lanes.check, lambda exc: lanes.results.put((STUMBLED, exc))),
            ROUTE: lambda: connect(manager, worker, row, deadline, started=lanes.check, renew=False),
            TAILNET: lambda: over_tailnet(manager, worker, deadline),
        }
        ways, faults, trouble, beside = list(waiting), {}, None, 0

        def begin():
            nonlocal beside
            if waiting:
                name, beside = waiting.pop(0), time.monotonic() + BESIDE_S
                lanes.enter(name, openers[name])

        begin()
        while True:
            name, found = lanes.result(beside if waiting else float("inf"))
            if name in openers and not isinstance(found, Exception):
                break
            if name in openers:
                faults[name] = found
                if name == ROUTE:
                    failed(manager, worker, found)
            if getattr(found, "from_the_proof", False) and classify_failure(found) != Outcome.TRANSIENT:
                raise found  # The machine was replaced or started again, or is gone. This route cannot change that.
            if name not in (ROUTE, TAILNET) and PORTAL not in waiting and trouble in (None, SLOW):
                trouble = failure(found)[0] if found else SLOW
            if len(faults) == len(ways):
                return last_try(manager, worker, row, deadline, faults, trouble)
            begin()
        if name == ROUTE:
            if trouble not in (None, FULL):
                say(f"the portal failed ({trouble}). Using the platform route.")
            worked(manager, worker, row, trouble)
        else:
            begun = [at for _, at in lanes.opening[-1:]]
            if ROUTE not in faults and any(time.monotonic() - at >= SLOW_S for at in begun):
                note(manager, worker, "platform_slow")
            if name == PORTAL:
                portal_works(manager, worker, member)
            elif trouble not in (None, FULL):
                say(f"the portal failed ({trouble}). Using the tailnet.")
        return found


def portal_works(manager, worker, member):
    if portal_failed(member, float("inf")):
        note(manager, worker, portal_works=True)


def last_try(manager, worker, row, deadline, faults, trouble):
    """All failed, and nothing runs beside this process any more. A login that was only due can be renewed now."""
    from .compute_session import failure

    if fault := faults.get(TAILNET):
        code, what, _ = failure(fault)
        say(f"the tailnet failed too: {code}: {what}")
    if (fault := faults.get(ROUTE)) is None:  # It is left out for a while.
        raise faults[PORTAL]
    if reason_of(fault) == "login_renewal_due":
        try:
            stream = dialed(manager, worker, row, deadline, trouble)
            say(f"the portal failed ({trouble}). Using the platform route.")
            return stream
        except Exception as exc:  # noqa: BLE001 - the portal has the last word
            fault = exc
    code, what, _ = failure(fault)
    if code != "tunnel_program_missing":  # Then this PC has no such route.
        say(f"the platform route failed too: {code}: {what}")
    raise faults[PORTAL]


def say(text):
    print(f"dot_bridge compute proxy: {text}", file=sys.stderr)


def portal_failed(member, seconds):
    """A login came through here in the last `seconds` because the portal had failed, and none over the portal since."""
    seen = member.get("platform") or {}
    return bool(seen.get("portal_failed")) and 0 <= time.time() - seen.get("portal_failed_at", 0) < seconds


def warnings(member, now):
    """A portal that fails while the logins go on is still a fault that somebody has to see."""
    seen = member.get("platform") or {}
    if portal_failed(member, LONGEST_PAUSE_S) and seen["portal_failed"] != FULL:
        yield f"The portal failed when a login last used it ({seen['portal_failed']}). Logins use the platform route."


# `compute up` repeats an admission after a fault of the moment. Until its last try the portal gets that chance.
PORTAL_COMES_BACK = contextvars.ContextVar("compute_portal_comes_back", default=False)


def certify_instead(manager, worker, row, wrong, faults):
    """No route of an admission passed. The same checks over this one, or None: then the others say what is wrong."""
    from .compute_admission import certify, issue, observe
    from .compute_session import ticket

    passing = all(fault.get("error_class") == Outcome.TRANSIENT.value for fault in faults if "error_class" in fault)
    if PORTAL_COMES_BACK.get() and passing or program_argv(manager.home) is None:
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
