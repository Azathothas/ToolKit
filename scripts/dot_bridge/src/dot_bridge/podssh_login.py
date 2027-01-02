# SPDX-License-Identifier: 0BSD
"""Managed commands over a strictly pinned SSH connection."""

import hashlib
import json
import re
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .windows_console import NO_WINDOW
from . import ssh_family
from . import compute_keys, compute_switch
from .compute_draft import local, require, state
from .errors import BridgeError
from .podssh_package import install, telling
from .registry import process as bridge_env


SIGNALLED = 255


class Unavailable(OSError):
    """Known failure before dispatch. The optional errno is the control command's exit code, `word` its reason."""

    word = None


def why(document):
    try:
        return json.loads(document).get("reason_code")
    except (ValueError, AttributeError):
        return None


def environment():
    from .compute_session import TICKET_ENV

    # A master serves several leases. No caller's short-lived ticket belongs to it.
    env = {
        k: v for k, v in bridge_env.copy().items() if k.upper() != TICKET_ENV and not k.upper().startswith("PODSSH_")
    }
    return compute_keys.own_pipes(env)


def read_settings(home):
    """[dot_bridge.compute] of config.toml. Raises OSError for a failed read and ValueError for bad TOML."""
    from .fileio import read_shared

    section = tomllib.loads(read_shared(home / "config.toml", encoding="utf-8-sig")).get("dot_bridge", {})
    compute = section.get("compute", {}) if isinstance(section, dict) else {}
    return compute if isinstance(compute, dict) else {}


def settings(home):
    try:
        return read_settings(home)
    except (OSError, ValueError):
        return {}


def backend(home, override):
    return override or settings(home).get("ssh_backend", "openssh")


def owns_stdout(home, args):
    """The user's command can have written to stdout before the login broke. So no report goes there after it."""
    command = args.compute_action == "ssh" and args.remote_command and not args.as_json
    return bool(command) and backend(home, getattr(args, "ssh_backend", None)) == "podssh"


def plan(manager, args, out):
    selected = getattr(args, "ssh_backend", None)
    if selected and out.get("ssh_argv"):
        same = out.get("next_argv") == out["ssh_argv"]
        out["ssh_argv"] = [*out["ssh_argv"], "--ssh-backend", selected]
        if same:
            out["next_argv"] = out["ssh_argv"]
    if selected or backend(manager.home, None) == "podssh":
        out["ssh_backend"] = backend(manager.home, selected)
    return out, 0


def outcome(path, code):
    """remote, unsent, unknown, or the name of the signal that surely ended the command, for example KILL."""
    try:
        result = json.loads(path.read_bytes())
        # The client can lose the reply after dispatch and still report sent=false.
        if (
            result.get("sent") is False
            and result.get("lost", False) is False
            and result.get("exit_code") is None
            and result.get("signal") is None
            and result.get("reason_code")
            in ("dial_failed", "login_failed", "login_refused", "host_key_changed", "command_refused")
        ):
            return "unsent"
        if result.get("sent") is True and not result.get("lost") and result.get("exit_code") == code:
            return "remote"
        signal = result.get("signal")
        if result.get("sent") is True and result.get("lost") is False and result.get("exit_code") is None:
            if isinstance(signal, str) and re.fullmatch(r"[A-Z][A-Z0-9]{0,15}", signal):
                return signal
    except (ValueError, AttributeError, OSError):
        pass
    return "unknown"


class Mux:
    def __init__(self, exe, home):
        self.home = home
        self.launched = False
        self.argv = [str(exe), "mux", "--home", str(home)]

    def control(self, *args, timeout=8):
        proc = subprocess.run(
            [*self.argv, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=environment(),
            timeout=45 if args[0] == "start" else timeout,
            creationflags=NO_WINDOW,
        )
        if proc.returncode:
            failure = Unavailable(proc.returncode, "SSH client unavailable")
            failure.word = why(proc.stdout)
            raise failure
        return proc.stdout

    def add(self, name, client, key, proxy, target):
        if any(set(word).intersection('"\n\r%') for word in proxy):
            raise Unavailable("Unsupported proxy path")
        road = "exec:" + " ".join('"' + word.replace("\\", "/") + '"' for word in proxy)
        self.control(
            "add",
            name,
            "--host-key",
            key,
            # A command for a session opened ahead leaves at once, also into a silent line, and nobody can call it
            # back. Without one it waits in the mux for the machine's answer, for one more round trip.
            "--ahead",
            "0",
            "--",
            "-F",
            "none",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "IdentityAgent=none",
            "-o",
            "BatchMode=yes",
            "-o",
            "ProxyCommand=" + road,
            "-i",
            str(client),
            target,
        )

    def start(self, name):
        self.control("start", "--json", "--wait", "30", name)

    def stop(self):
        self.control("stop", "--all")

    def exec(self, name, result, command):
        return [*self.argv, "exec", "--wait", "20", "--result", str(result), name, command]


def binding(home, worker, row, route, container):
    from .compute_admission import host_binding

    member = row["compute"]
    alias = worker + ("-host" if container else "")
    key = member["host_ssh" if container else "ssh"]["host_key"]
    with compute_keys.directory(home, worker) as directory:
        require(compute_keys.read_pins(directory).get(alias) == key, "Local SSH pin differs from lease.")
        client = directory.path / "client"
        info = directory.inspect("client")
    fields = [
        str(home.resolve()),
        worker,
        row.get("environment_id"),
        route,
        container,
        key,
        info.st_ino,
        info.st_mtime_ns,
    ]
    if container:  # The guest can restart, and the login of its container goes on.
        fields.append(host_binding(member))
    else:
        fields.append(None)  # The empty container-key field of the ordinary 0.2.4 binding.
        fields.append({way: v.get("ok") for way, v in member.get("routes", {}).items() if isinstance(v, dict)})
        fields.extend(
            member.get(k) for k in ("context", "generation", "workspace_id", "reservation", "ssh", "admission_revision")
        )
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:32], client, key


def container_proof(manager, worker):
    """The record, if the container was proven in the last minutes: `connect_host` has just made the whole proof for
    this command, and OpenSSH passes it on with a ticket. A refusal since then changes the binding of the login."""
    from .compute_admission import enough_time, standing_host_proof

    row = manager.record(worker)
    require(row and row.get("state") == "running", "The lease has ended and is being retired.", "lease_ended")
    member = local(manager, worker, row)
    if standing_host_proof(member):
        enough_time(row, member["grant"])
        return row
    return None


def authorize(manager, worker, route, container, expected):
    from .compute_admission import authorize as check

    compute_switch.refuse(manager.home)
    if container and (row := container_proof(manager, worker)):
        resolved = worker
    else:
        resolved, row = check(manager, worker + ".dbr", purpose="host-proxy" if container else "proxy")
    require(
        resolved == worker and binding(manager.home, worker, row, route, container)[0] == expected,
        "Lease login changed.",
    )
    return row


@contextmanager
def dispatch(manager, worker, route, container, expected):
    from .compute_admission import enough_time, recent, session_admitted

    with state(manager, worker):
        compute_switch.refuse(manager.home)
        row = manager.record(worker)
        require(row and row.get("state") == "running", "The lease ended first. Nothing sent.")
        member = local(manager, worker, row)
        require(
            not member.get("replaced") and binding(manager.home, worker, row, route, container)[0] == expected,
            "The lease changed first. Nothing sent.",
        )
        if container:
            from .compute_admission import standing_host_proof

            require(standing_host_proof(member), "Container proof expired or changed.")
        else:
            require(
                session_admitted(member)
                and recent(member, worker, time.time(), time.monotonic())
                and not member.get("restart"),
                "The proof of the lease expired first. Nothing sent.",
            )
        enough_time(row, member["grant"])
        yield


def dial(home, worker, route, plane, expected):
    """Recheck on every reconnect. Only foreground commands hold writer locks."""
    from . import compute_session
    from .asb import AsbClient
    from .auth import AuthManager
    from .backend import DotsBackendClient
    from .env_access import Environments
    from .upstream import request_deadline

    home = Path(home)
    if not (home / ".dot_bridge" / "env" / "leases.json").is_file():
        return 78
    auth = AuthManager(home)
    container = plane == "container"
    with DotsBackendClient(auth) as backend_client, AsbClient(auth) as asb:
        manager = Environments(home, backend_client, asb)

        def connect():
            deadline = time.monotonic() + compute_session.SETUP_SECONDS
            with request_deadline(deadline):
                row = authorize(manager, worker, route, container, expected)
            return compute_session._authorized_proxy(manager, worker, row, route, container, deadline, None)

        return compute_session.helper("proxy", manager, worker, connect)


@contextmanager
def connection(exe, home, worker, route, container, login, slot=None):
    name = login[0]
    proxy = [
        sys.executable,
        "-I",
        "-m",
        "dot_bridge.podssh_login",
        str(home.resolve()),
        worker,
        route,
        "container" if container else "guest",
        name,
    ]
    from .podssh_pool import Pool

    reuse = settings(home).get("podssh_reuse", True) is not False
    with Pool(home, exe).use(worker, route, container, login, proxy, reuse=reuse, slot=slot) as mux:
        yield mux


def execute(mux, argv, capture, fence):
    """Release the lease lock at process launch, before waiting for any output."""
    with ExitStack() as stack:
        with fence:
            if capture is None:
                # In the caller's own console, as OpenSSH: a hidden one would swallow all three streams.
                child = stack.enter_context(ssh_family.open_ssh(argv, env=environment()))
            else:
                from .compute_calls import _spawn

                capture.check_deadline()
                child, kill = stack.enter_context(_spawn(argv, environment(), subprocess.DEVNULL))
            mux.launched = True
        if capture is not None:
            try:
                return capture._collect(argv, child, kill)
            except subprocess.TimeoutExpired as exc:
                raise BridgeError(
                    f"SSH timed out after {exc.timeout:g} s. Command may have run. Check its result before repeating.",
                    code="command_outcome_unknown",
                    details={"reason": "timeout"},
                ) from None
        try:
            return subprocess.CompletedProcess(argv, child.wait())
        except KeyboardInterrupt:
            ssh_family.stop(child)
            raise


def update_missing_notice(home, exe):
    """Share one missing-client warning across CLI processes until installation succeeds."""
    from .fileio import _ensure_private_dir

    marker = home / ".dot_bridge" / "podssh" / "missing.warned"
    try:
        if exe is not None:
            marker.unlink(missing_ok=True)
        else:
            _ensure_private_dir(marker.parent)
            marker.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        return False
    except OSError:
        pass  # A read-only profile must still get the diagnostic.
    return True


def fallback_reason(exc):
    """Why this command goes by OpenSSH, in words of the user."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return "the client did not answer in time"
    if not isinstance(exc, Unavailable):
        return f"the client did not run ({type(exc).__name__})"
    if exc.errno == 75:
        return "the connection was lost and is being opened again"
    if exc.errno == 69:
        return "its background process had ended"
    text = exc.strerror or str(exc)
    if text == "Previous version draining":
        return "commands of the previous podssh version still run"
    return text[:1].lower() + text[1:]


def run(manager, worker, row, route, args, *, container=False):
    from .compute_session import forwarding

    home = manager.home
    if backend(home, getattr(args, "ssh_backend", None)) != "podssh":
        return None
    from .compute_admission import early_route

    if not container and early_route(row["compute"]):
        return None  # Its connections outlive a command. They wait until all checks have passed.
    capture = getattr(args, "capture", None)
    if capture is not None and (
        getattr(capture, "activity", "command") != "command"
        or not hasattr(capture, "_collect")
        or not hasattr(capture, "check_deadline")
        or getattr(capture, "source", None) is not None
        or getattr(capture, "sink", None) is not None
    ):
        return None
    command = args.remote_command
    if not command or args.compute_action != "ssh" or forwarding(args) or route == "tailnet":
        print("Using OpenSSH for this SSH session.", file=sys.stderr)
        return None
    require(
        route in ("auto", "portal", "platform", "rendezvous") and (not container or route == "portal"),
        "Unverified SSH route.",
    )
    # OpenSSH setup runs inside the timed child. Charge the separate mux login
    # to the same budget, including any subsequent stock fallback.
    if capture is not None and capture.deadline is None:
        capture.deadline = time.monotonic() + capture.timeout_s
    login = binding(home, worker, row, route, container)
    name = login[0]
    with telling(None if capture is not None else lambda text: print(text, file=sys.stderr, flush=True)) as told:
        exe = install(home)
    authorize(manager, worker, route, container, name)
    mux = None
    try:
        if exe is None:
            raise Unavailable("No verified SSH client")
        update_missing_notice(home, exe)
        slot = manager._reservation(row).path
        with connection(exe, home, worker, route, container, login, slot) as mux:
            with tempfile.TemporaryDirectory(dir=mux.home, ignore_cleanup_errors=True) as folder:
                result = Path(folder) / "result"
                argv = mux.exec(mux.machine, result, shlex.join(command))
                proc = execute(mux, argv, capture, dispatch(manager, worker, route, container, name))
                status = outcome(result, proc.returncode)
                if status == "remote":
                    proc.remote_exit = True
                    return proc
                if status.isupper():
                    # OpenSSH ends with 255 here and says nothing (-1 on Windows).
                    proc.remote_exit, proc.returncode = True, SIGNALLED
                    note = f"The signal {status} ended the command on the machine."
                    if capture is None:
                        print(note, file=sys.stderr)
                    else:
                        capture.ssh_note = note
                    return proc
                if status == "unsent":
                    mux.launched = False
                    failure = Unavailable(proc.returncode, "Command not sent")
                    failure.word = why(result.read_bytes())
                    raise failure
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        if mux is None or not mux.launched:
            if isinstance(exc, Unavailable) and exc.errno in (77, 78):
                cause = (
                    "The machine showed another SSH host key than its lease has"
                    if exc.word == "host_key_changed"
                    else "SSH login refused"
                )
                raise BridgeError(
                    f"{cause} on {route}. Nothing sent. Check dot_bridge compute status {worker}.",
                    code="environment_unverified",
                ) from None
            with dispatch(manager, worker, route, container, name):
                pass
            if capture is not None:
                capture.check_deadline()
            if exe is None and not update_missing_notice(home, exe):
                return None
            reason = told.reason if exe is None else fallback_reason(exc)
            note = f"podssh unavailable on {route}: {reason}. Nothing sent. Using OpenSSH (--ssh-backend openssh)."
            if capture is None:
                print(note, file=sys.stderr)
            else:
                capture.ssh_note = note
            return None
    raise BridgeError(
        f"The connection was lost on {route}. The command may have run. Check its result before you repeat it.",
        code="command_outcome_unknown",
    )


if __name__ == "__main__":
    raise SystemExit(dial(*sys.argv[1:]))
