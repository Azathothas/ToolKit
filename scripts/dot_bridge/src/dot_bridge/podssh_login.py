# SPDX-License-Identifier: 0BSD
"""Managed commands over a strictly pinned SSH connection."""

import hashlib
import json
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from . import compute_keys, compute_switch
from .compute_draft import local, require, state
from .errors import BridgeError
from .podssh_package import HIDDEN, install
from .registry import process as bridge_env


class Unavailable(OSError):
    pass


def environment():
    from .compute_session import TICKET_ENV

    # A master serves several leases. No caller's short-lived ticket belongs to it.
    env = {
        k: v for k, v in bridge_env.copy().items() if k.upper() != TICKET_ENV and not k.upper().startswith("PODSSH_")
    }
    return compute_keys.own_pipes(env)


def backend(home, override):
    if override:
        return override
    try:
        config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))
        return config.get("dot_bridge", {}).get("compute", {}).get("ssh_backend", "openssh")
    except (OSError, ValueError, AttributeError):
        return "openssh"


def outcome(path, code):
    try:
        result = json.loads(path.read_bytes())
        if result.get("sent") is False:
            return "unsent"
        if result.get("sent") is True and not result.get("lost") and result.get("exit_code") == code:
            return "remote"
    except (ValueError, AttributeError, OSError):
        pass
    return "unknown"


class Mux:
    def __init__(self, exe, home):
        self.home = home
        self.argv = [str(exe), "mux", "--home", str(home)]

    def control(self, *args):
        proc = subprocess.run(
            [*self.argv, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=environment(),
            timeout=45,
            creationflags=HIDDEN,
        )
        if proc.returncode:
            raise Unavailable(proc.returncode, "SSH client unavailable")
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
        self.control("start", "--wait", "30", name)

    def stop(self):
        self.control("stop", "--all")

    def exec(self, name, result, command):
        return [*self.argv, "exec", "--wait", "20", "--result", str(result), name, command]


def binding(home, worker, row, route, container):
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
    fields.extend(member.get(k) for k in ("context", "generation", "reservation", "ssh", "admission_revision"))
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:32], client, key


def authorize(manager, worker, route, container, expected):
    from .compute_admission import authorize as check

    compute_switch.refuse(manager.home)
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
        require(row and row.get("state") == "running", "Lease ended before dispatch.")
        member = local(manager, worker, row)
        require(
            not member.get("replaced") and binding(manager.home, worker, row, route, container)[0] == expected,
            "Lease changed before dispatch.",
        )
        if container:
            require(member.get("host_route", {}).get("ok"), "Container route changed.")
        else:
            require(
                session_admitted(member)
                and recent(member, worker, time.time(), time.monotonic())
                and not member.get("restart"),
                "Lease proof expired before dispatch.",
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
def connection(exe, home, worker, route, container, login):
    name, client, key = login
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
    with tempfile.TemporaryDirectory(dir=exe.parent, ignore_cleanup_errors=True) as folder:
        mux = Mux(exe, Path(folder))
        try:
            mux.add(name, client, key, proxy, "agent@" + worker + ".dbr")
            mux.start(name)
            yield mux
        finally:
            with suppress(OSError, subprocess.SubprocessError):
                mux.stop()


def execute(argv, capture, fence):
    """Release the lease lock at process launch, before waiting for any output."""
    with ExitStack() as stack:
        with fence:
            if capture is None:
                child = stack.enter_context(subprocess.Popen(argv, env=environment(), creationflags=HIDDEN))
            else:
                from .compute_calls import _spawn

                child, kill = stack.enter_context(_spawn(argv, environment(), subprocess.DEVNULL))
        if capture is not None:
            return capture._collect(argv, child, kill)
        try:
            return subprocess.CompletedProcess(argv, child.wait())
        except KeyboardInterrupt:
            child.kill()
            raise


def run(manager, worker, row, route, args, *, container=False):
    from .compute_session import forwarding

    home = manager.home
    if backend(home, getattr(args, "ssh_backend", None)) != "podssh":
        return None
    capture = getattr(args, "capture", None)
    if capture is not None and (
        getattr(capture, "activity", "command") != "command" or not hasattr(capture, "_collect")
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
    login = binding(home, worker, row, route, container)
    name = login[0]
    exe = install(home)
    authorize(manager, worker, route, container, name)
    started = False
    try:
        if exe is None:
            raise Unavailable("No verified SSH client")
        with connection(exe, home, worker, route, container, login) as mux:
            with tempfile.TemporaryDirectory(dir=mux.home, ignore_cleanup_errors=True) as folder:
                result = Path(folder) / "result"
                argv = mux.exec(name, result, shlex.join(command))
                started = True
                proc = execute(argv, capture, dispatch(manager, worker, route, container, name))
                status = outcome(result, proc.returncode)
                if status == "remote":
                    proc.remote_exit = True
                    return proc
                if status == "unsent":
                    started = False
                    raise Unavailable(proc.returncode, "Command not sent")
    except (OSError, subprocess.SubprocessError) as exc:
        if not started or (isinstance(exc, OSError) and exc.filename == str(exe)):
            print("podssh unavailable. Nothing sent. Using OpenSSH (--ssh-backend openssh).", file=sys.stderr)
            return None
    raise BridgeError(
        f"Connection lost. Command may have run. Check dot_bridge compute status {worker} and verify the result before repeating.",
        code="command_outcome_unknown",
    )


if __name__ == "__main__":
    raise SystemExit(dial(*sys.argv[1:]))
