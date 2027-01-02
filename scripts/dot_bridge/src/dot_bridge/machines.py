# SPDX-License-Identifier: 0BSD
"""Linux machines that run workers: registration, SSH calls, preparation, check and the supervisor's life."""

import contextlib
import hashlib
import json
import os
import re
import secrets
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from filelock import Timeout

from .windows_console import BACKGROUND
from . import ssh_family
from .profile_paths import private_opener
from .profile_locks import FileLock
from .analytics import _ensure_private_dir
from .errors import BridgeError, ValidationError, redact_text
from .fileio import atomic_write_text, read_shared
from .machine_link import (
    BOOT,
    LINE_LIMIT,
    accept,
    config_conflicts,
    foreground_gateway,
    foreground_token,
    message,
    ours,
    owner_mark,
    parse_line,
    pool_home,
    program_id,
    read_json,
    ssh_argv,
    ssh_diagnostic,
    tools,
)
from .machine_rules import EXIT_HELP, HANDOVER_HELP, LIGHT_HELP, STILL_RUNS, VERDICTS, judged

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
HOST = re.compile(r"(?:[\w][\w.-]*@)?[A-Za-z0-9][A-Za-z0-9.:_-]*")
CALL_S = 120
CATALOG_S = 8  # A gateway that reaches the service has its model list long before.
MIN_FREE_MB = 1024
DEFAULT_DIR = "~/.dot_bridge/machine"
CLIENT_VERSION = "0.177.4"
_RELEASE = f"https://github.com/openai/codex/releases/download/rust-v{CLIENT_VERSION}/"
# Digests as published with the release.
CLIENT_FILES = {
    machine: [
        dict(name=name, url=f"{_RELEASE}{name}-{machine}-unknown-linux-musl.tar.gz", sha256=digest)
        for name, digest in files.items()
    ]
    for machine, files in {
        "x86_64": {
            "codex": "ce7f935d57c42f85e579062da33705e99bd1f88dd174d2abd866db077e63d22c",  # PinnedSha256
            "codex-code-mode-host": "cef25d7c09536ee5cf7584e8fb0ace45c8ea589079919c6fcdc1dcca9a8190ae",  # PinnedSha256
        },
        "aarch64": {
            "codex": "191243322a421a9d6004051abae7258438566b726ac748d91a10c6aaf01bfeff",  # PinnedSha256
            "codex-code-mode-host": "5137c24c435d6f1b1bc6961eb76774633e9672d4ae0ae4df915d021f2dac4dc4",  # PinnedSha256
        },
    }.items()
}


def add_parser(parser, parent):
    sub = parser.add_subparsers(dest="machine_action", required=True)
    add = sub.add_parser("add", parents=[parent], help="Register a Linux machine for worker_spawn environment=machine.")
    add.add_argument("name", metavar="NAME", help="Name for worker_spawn. Also the SSH host unless --host names one.")
    add.add_argument("--host", metavar="HOST", help="SSH host alias or [user@]hostname.")
    add.add_argument("--ssh-config", type=Path, metavar="FILE", help="OpenSSH config file that defines the host.")
    add.add_argument("--ssh-program", metavar="PROGRAM", help="OpenSSH-compatible executable that knows this host.")
    add.add_argument(
        "--install-client", action="store_true", help="Install the pinned client and companion, then check readiness."
    )
    add.add_argument("--lease", metavar="LEASE", help="Use a compute lease of this profile, by handle or guest name.")
    add.add_argument(
        "--dir",
        dest="machine_folder",
        metavar="FOLDER",
        help="Folder on the machine for worker files. Must survive a restart.",
    )
    add.add_argument(
        "--client", dest="machine_client", metavar="PROGRAM", help="Coding client on the machine, if it is not in PATH."
    )
    sub.add_parser("list", parents=[parent], help="Show machines, tunnels and running workers. Contacts no machine.")
    check = sub.add_parser("check", parents=[parent], help="Say what is missing on a machine and what to do.")
    check.add_argument("name", metavar="NAME")
    check.add_argument(
        "--install-client",
        action="store_true",
        help=f"Install client {CLIENT_VERSION} from its official release into the machine's worker folder, "
        "checked by digest.",
    )
    for action, help_text in (
        ("run", "Start a detached worker with a prompt file."),
        ("status", "List workers on a registered machine."),
        ("answer", f"Read the latest turn of a worker. {EXIT_HELP}"),
        ("send", "Continue a worker with another prompt file."),
        ("kill", "Stop a worker's current work and keep its conversation."),
    ):
        command = sub.add_parser(action, parents=[parent], help=help_text)
        command.add_argument("name", metavar="MACHINE", nargs="?" if action in ("run", "status") else None)
        if action != "status":
            command.add_argument("worker", metavar="WORKER")
        if action in ("run", "send"):
            command.add_argument("prompt_file", type=Path, metavar="PROMPT_FILE")
        if action == "send":
            command.add_argument("--handover", action="store_true", help=HANDOVER_HELP)
        if action == "run":
            command.add_argument("--workdir", "--dir", help="Working directory on the machine.")
            command.add_argument("--model")
            command.add_argument("--effort")
            command.add_argument(
                "--lead",
                action="store_true",
                help="Let this worker start and follow workers on the other machines of its group (compute group). "
                "Its order gets the commands and the advice to wait in a loop.",
            )
            command.add_argument("--light", action="store_true", help=LIGHT_HELP)
    wait = sub.add_parser("wait", parents=[parent], help=f"Return when any selected worker or job ends. {EXIT_HELP}")
    wait.add_argument(
        "work",
        nargs="*",
        metavar="KIND/MACHINE/NAME",
        help="Work shown by machine status. Without it: any worker, also one that a lead started. Each end is told once.",
    )
    wait.add_argument(
        "--timeout",
        metavar="DURATION",
        help="Maximum wait, for example 30m. Without it the wait ends after 24 hours with exit code 75.",
    )
    remove = sub.add_parser("remove", parents=[parent], help="Revoke the machine's token and forget it. Files stay.")
    remove.add_argument("name", metavar="NAME")
    remove.add_argument("--force", action="store_true", help="Remove it even while workers run there.")


# --- registry ----------------------------------------------------------------------------------------------------


def folder(home):
    path = home / ".dot_bridge" / "machines"
    _ensure_private_dir(home / ".dot_bridge")
    _ensure_private_dir(path)
    return path


def _lock(home, name="machines"):
    return FileLock(str(folder(home) / f"{name}.lock"), timeout=30)


def _read_list(home):
    path = home / ".dot_bridge" / "machines" / "machines.json"
    if not path.exists():
        return dict(version=1, machines={})
    try:
        data = json.loads(read_shared(path))
        rows = data["machines"]
        if not isinstance(rows, dict) or not all(isinstance(row, dict) for row in rows.values()):
            raise ValueError
        return data
    except (OSError, ValueError, KeyError, TypeError):
        raise BridgeError(
            f"The machine list is unreadable. Preserve {path} and register the machines again.",
            code="invalid_registry",
        ) from None


def load(home):
    """The machines that this PC registered for this profile. A copied list can hold others."""
    return ours(_read_list(home)["machines"], home)


def _change(home, change):
    """Change the list under its lock. `change` gets the machines and the id of this PC and profile."""
    with _lock(home):
        data = _read_list(home)
        # Random and stored once: the paths of two PCs can be equal, and both can use the same machine. A copy of the
        # profile gets an id of its own, so it never shares a folder on a machine with the first one.
        if data.get("owner") != (mark := owner_mark(home)):
            data.update(id=secrets.token_hex(8), owner=mark)
        result = change(data["machines"], data["id"])
        atomic_write_text(folder(home) / "machines.json", json.dumps(data, indent=1), private=True)
        return result


def _register_command(home, name, *options):
    from .msys_paths import bridge_command

    return bridge_command(["dot_bridge", "--codex-home", str(home.resolve()), "machine", "add", name, *options])


def _foreign(home, name, row):
    """Why this PC does not use the registration, with the one command that makes a new one."""
    base = str(row.get("dir", "")).rpartition("/")[0]
    host = row.get("host")
    options = dict(host=host if host != name else None, ssh_config=row.get("ssh_config"), client=row.get("client"))
    if row.get("lease"):
        options = dict(lease=row["lease"], client=row.get("client"))
    options["ssh_program"] = row.get("ssh_program")
    if base in ("", "~") and "/" in row.get("dir", ""):
        base += "/"
    options["dir"] = base if base != DEFAULT_DIR else None
    given = [f"--{key.replace('_', '-')}={value}" for key, value in options.items() if value]
    return (
        f"Another PC or another copy of this profile registered machine {name}, and only that one uses it. "
        f"Run {_register_command(home, name, *given)} to register it anew for this one."
    )


def _check_name(name):
    if not NAME.fullmatch(name):
        raise ValidationError(
            "Machine names must start with a letter or digit. Use 1 to 64 ASCII letters, digits, dots, underscores or hyphens."
        )


def machine(home, name):
    _check_name(name)
    row = load(home).get(name)
    if row is None and (other := _read_list(home)["machines"].get(name)):
        raise BridgeError(_foreign(home, name, other), code="machine_unknown", details=dict(retryable=False))
    if row is None:
        raise BridgeError(
            f"No machine is registered as {name!r}. Run {_register_command(home, name)} on the PC.",
            code="machine_unknown",
            details=dict(valid_names=sorted(load(home)), retryable=False),
        )
    return row


def _ssh():
    from .compute_keys import binary

    try:
        return binary("ssh")
    except BridgeError:
        raise BridgeError("OpenSSH is missing on this PC. Install its ssh client.", code="machine_not_ready") from None


# --- calls -------------------------------------------------------------------------------------------------------


def quiet_notice(home, registration):
    if registration.get("lease"):
        from .compute_lifecycle import quiet_notice as lease_notice
        from .compute_session import SUFFIX
        from .env_access import Environments

        handle = registration["host"].removesuffix(SUFFIX)
        return lease_notice(Environments(home, None, None).record(handle))
    return None


def call(home, name, op, request=None, *, timeout=CALL_S, alone=False):
    """Run one operation on the machine and return its checked result.

    The standing connection of the tunnel is the short way. Without it, or when it breaks, ask again over SSH: every
    operation can run twice without harm, and a start is known by the id of its turn.
    """
    row = machine(home, name)
    if notice := quiet_notice(home, row):
        raise BridgeError(notice, code="lease_quiet")
    request = dict(request or {}, op=op, dir=row["dir"], client=row.get("client"))
    answer = None if alone else _by_tunnel(home, name, request, timeout)
    if answer is None:
        try:
            answer = _by_ssh(name, row, request, timeout)
        except BridgeError as exc:
            if exc.code == "machine_unreachable" and (notice := outages(home).get(name)):
                raise _connection_error(notice, retryable=False) from None
            raise
    answer = accept(request, answer)
    if "result" in answer:
        return answer["result"]
    error = answer["error"]
    code, text = error.pop("code"), error.pop("message")
    text = f"{text} {STEPS.get(code, '').format(name=name)}".strip()
    raise BridgeError(redact_text(text), code=code, details=dict(error, retryable=False))


def _snapshot(home):
    return read_json(home / ".dot_bridge" / "machines" / "supervisor.json")


def outages(home, state=None):
    root = home / ".dot_bridge" / "machines"
    if state is None:
        state = _snapshot(home)
    down = {
        name: row["notice"]
        for name, row in state.get("tunnels", {}).items()
        if row.get("state") == "unreachable" and row.get("notice")
    }
    if down and not _running(root, 0):
        return {}
    return down


def wake_unreachable(home, name):
    if name in outages(home):
        (folder(home) / f"wake-{name}").touch(mode=0o600)


def _by_tunnel(home, name, request, timeout):
    state = _snapshot(home)
    tunnel = state.get("tunnels", {}).get(name, {})
    if tunnel.get("state") == "unreachable" and (notice := outages(home, state).get(name)):
        if request["op"] in ("list", "poll", "lookup"):
            raise _connection_error(notice, retryable=False, retry_at=tunnel.get("retry_at"))
        if request["op"] == "check":
            (folder(home) / f"wake-{name}").touch(mode=0o600)
    if tunnel.get("state") != "up" or state.get("program") != program_id():
        return None
    return _control(state, name, timeout, request=request)


def _control(state, name, timeout, **fields):
    end, data = time.monotonic() + timeout, bytearray()
    try:
        with socket.create_connection(("127.0.0.1", state["control"]), timeout=3) as link:
            asked = dict(secret=state["secret"], machine=name, timeout=timeout, **fields)
            link.sendall(json.dumps(asked).encode() + b"\n")
            link.settimeout(0.5)
            while not data.endswith(b"\n"):
                if time.monotonic() > end:
                    return None
                try:
                    part = link.recv(1 << 16)
                except TimeoutError:
                    continue
                if not part:
                    return None
                data += part
        answer = json.loads(data)
    except (OSError, ValueError, KeyError, RecursionError):
        return None
    return answer if "result" in answer or "error" in answer else None


def _by_ssh(name, row, request, timeout):
    from .compute_keys import own_pipes

    pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
    argv = ssh_argv(row, BOOT, "-o", "ClearAllForwardings=yes")
    try:
        with ssh_family.open_ssh(argv, env=own_pipes(), bufsize=0, **pipes, **BACKGROUND) as child:
            return _exchange(child, name, request, timeout)
    except OSError as exc:
        raise BridgeError(f"Cannot start ssh: {exc}", code="machine_not_ready") from None


def _exchange(child, name, request, timeout):
    def ready(stream, *, writing=False):
        # A proxy can inherit the SSH pipes. EOF then depends on the proxy's lifetime.
        if os.name == "nt":
            return True
        poll = select.poll()
        poll.register(stream, select.POLLOUT if writing else select.POLLIN)
        while True:
            if poll.poll(200):
                return True
            if child.poll() is not None:
                return False

    def feed():
        with contextlib.suppress(OSError), child.stdin:
            data = memoryview(message(request))
            while data and ready(child.stdin, writing=True):
                count = child.stdin.write(data[: select.PIPE_BUF] if os.name != "nt" else data)
                data = data[count:]

    def take(stream, into, cap):
        # The machine decides how much it sends, this PC how much it keeps.
        with contextlib.suppress(OSError, ValueError), stream:
            while ready(stream) and (data := stream.read(1 << 16)):
                if len(into) + len(data) > cap:
                    ssh_family.stop(child)
                    return
                into.extend(data)

    out, err = bytearray(), bytearray()
    threads = [
        threading.Thread(target=feed, daemon=True),
        threading.Thread(target=take, args=(child.stdout, out, LINE_LIMIT), daemon=True),
        threading.Thread(target=take, args=(child.stderr, err, 1 << 16), daemon=True),
    ]
    for thread in threads:
        thread.start()
    try:
        child.wait(timeout)
    except subprocess.TimeoutExpired:
        raise _unreachable(name, "no answer in time") from None
    finally:
        ssh_family.stop(child)
        child.wait()
        # Each thread owns its pipe. Closing a blocked reader from this thread can wait forever.
        end = time.monotonic() + 0.5
        for thread in threads:
            thread.join(max(0, end - time.monotonic()))
    answers = [data for line in bytes(out).splitlines() if (data := parse_line(line))]
    if answers and ("result" in answers[-1] or "error" in answers[-1]):
        return answers[-1]
    if child.returncode == 127:
        text = f"Machine {name} has no python3. Install Python 3.10 or newer there, then run machine check."
        raise BridgeError(text, code="machine_not_ready", details=dict(retryable=False))
    said = ssh_diagnostic(err)
    if not answers and child.returncode not in (0, 255) and child.returncode > 0:
        # ssh itself ends with 255. Any other code came from the machine's shell, before our program ran.
        raise BridgeError(
            f"Machine {name} did not run the worker program (exit {child.returncode}"
            + (f": {said}" if said else "")
            + ").",
            code="machine_not_ready",
            details=dict(retryable=False),
        )
    raise _unreachable(name, f"ssh exit {child.returncode}" + (f": {said}" if said else ""))


STEPS = {
    "machine_client_missing": "Run dot_bridge machine check {name} --install-client on the PC.",
    "machine_not_ready": "Run dot_bridge machine check {name} on the PC.",
    "machine_tunnel_down": "Run dot_bridge machine check {name} on the PC. The tunnel reconnects by itself.",
    "invalid_response": "Run dot_bridge machine check {name} on the PC.",
    "worker_lost": "Call worker_close, then worker_spawn.",
    "worker_closing": "Call worker_spawn with a new name.",
    "not_submitted": "Nothing ran. Call it again.",
}


def _connection_error(text, **details):
    return BridgeError(text, code="machine_unreachable", details=details)


def _unreachable(name, detail):
    remedy = {
        "ssh exit 255: host key verification failed": "verify the host fingerprint with its administrator and configure trust in the selected SSH client",
        "ssh exit 255: connection refused": "check that the SSH server is listening on the configured host and port",
    }.get(detail)
    advice = (
        f"To reconnect, {remedy}, then run dot_bridge machine check {name}."
        if remedy
        else "The selected OpenSSH client must know the host. Use machine add with --ssh-program PROGRAM or --ssh-config FILE. "
        f"Try again, or run dot_bridge machine check {name} on the PC. If the machine is gone for good, run "
        f"dot_bridge machine remove {name} --force and close its workers."
    )
    exc = _connection_error(
        f"Machine {name} does not answer over SSH ({detail}). Work that already runs there goes on. " + advice,
        retryable=True,
        retry_after_s=15,
    )
    exc.retry_after = 15
    return exc


# --- supervisor --------------------------------------------------------------------------------------------------


def _running(root, timeout=0.15):
    try:
        # Another caller can hold the lock for the moment of the same test. Only a supervisor keeps it.
        with FileLock(str(root / "supervisor.lock")).acquire(timeout=timeout, poll_interval=0.02):
            return False
    except Timeout:
        return True


def supervisor(home):
    """Its published state, or {} when it does not run."""
    root = home / ".dot_bridge" / "machines"
    if not root.is_dir() or not _running(root):
        return {}
    # Windows refuses the read for the moment in which the file is replaced.
    return _await(lambda: read_json(root / "supervisor.json"), 1) or {}


def _await(check, seconds):
    end = time.monotonic() + seconds
    while not (result := check()):
        if time.monotonic() > end:
            return None
        time.sleep(0.1)
    return result


def ensure_supervisor(home, *, replace=False):
    """One process keeps the tunnels of all machines. Start it if none runs.

    `replace` also ends one of another version. Only the command line and the scheduled check do that: they are the
    installed version, while an old session would put an old supervisor back.
    """
    if not load(home):
        return {}
    root = folder(home)
    with FileLock(str(root / "supervisor-start.lock"), timeout=60):
        state = supervisor(home)
        if state and not replace:
            return state
        from .gateway import _code_version, _spawn_child, child_env
        from .remote_mcp import prepare_tls

        version = _code_version()
        if state.get("version") == version:
            return state
        if state:
            (root / f"supervisor.stop-{state['instance']}").touch(mode=0o600)
        if _running(root) and not _await(lambda: not _running(root), 20):
            raise BridgeError("The old machine supervisor does not end. Retry shortly.", code="busy")
        # A supervisor can run for weeks, so it never starts with a certificate that ends soon.
        prepare_tls(root / "tls", days=60)
        instance = secrets.token_hex(8)
        argv = [sys.executable, "-P", "-m", "dot_bridge.machine_supervisor", str(home), instance, version]
        with open(root / "supervisor-start.log", "wb", opener=private_opener) as out:
            _spawn_child(argv, out, child_env(home, None))
        state = _await(lambda: (s := read_json(root / "supervisor.json")).get("instance") == instance and s, 20)
        if not state:
            raise BridgeError(
                f"The machine supervisor did not start. See {root / 'supervisor.log'}.", code="machine_not_ready"
            )
        return state


def keep_supervisor(home):
    """For the scheduled gateway check: bring the tunnels back after sign-in. Never disturb that check."""
    try:
        ensure_supervisor(home, replace=True)
    except (BridgeError, OSError, Timeout) as exc:
        sys.stderr.write(f"Machine supervisor: {exc}\n")


# --- preparation -------------------------------------------------------------------------------------------------


def client_config():
    """The provider of the machine's private client folder. The runner adds its own port to every call."""
    import tomli_w

    from .install_mcp import build_model_provider_entry

    provider = build_model_provider_entry(base_url="https://127.0.0.1:1/v1", usage_url=False)
    del provider["env_key"]
    # The client asks this command for its token, so neither its arguments nor its environment show it.
    provider["auth"] = {"command": "cat", "args": ["@HOME@/token"], "timeout_ms": 5000}
    return tomli_w.dumps(
        {
            "model_provider": "dot_bridge",
            "model_catalog_json": "@HOME@/catalog.json",
            "check_for_update_on_startup": False,
            "model_providers": {"dot_bridge": provider},
        }
    )


def require_gateway(home):
    """Machine workers use the profile's managed gateway and Dot credits, like every worker."""
    from .gateway import _probe, _reusable_token, _saved_settings, manage, require_dot_settings

    root = home / ".dot_bridge"
    if row := foreground_gateway(root):
        proof = _probe(row["port"], foreground_token(row), None)
        if proof is None:
            raise BridgeError("The foreground worker gateway is busy. Retry shortly.", code="gateway_busy")
        if proof:
            return dict(row["settings"], port=row["port"])
    if pool_home(home):
        raise BridgeError(
            "The gateway of this profile does not run, and the profile has no sign-in to start one of its own. "
            "Start dot_bridge serve again for it.",
            code="gateway_busy",
        )
    from . import credit_order

    settings = _saved_settings(home)
    row = read_json(root / "managed.json")
    if (
        type(row.get("port")) is int
        and row.get("instance")
        and _probe(row["port"], _reusable_token(root / "managed-token.txt"), row["instance"])
    ):
        require_dot_settings(row)
        if credit_order.ordered_worker(row.get("settings") or {}):
            return dict(row["settings"], port=row["port"])
        require_dot_settings(settings)
        require_dot_settings(row.get("settings") or {})
        return {**settings, **(row.get("settings") or {}), "port": row["port"]}
    require_dot_settings(settings)
    return manage(home, "start", machine_start=True)["settings"]


def gateway_catalog(home, port):
    from .desktop import _gateway_catalog
    from .gateway import _gateway_request

    row = foreground_gateway(home / ".dot_bridge")
    if row and row["port"] == port:
        result = _gateway_request(row, foreground_token(row), "/codex/models", timeout=30)
        if result.status_code == 200:
            rows = result.json().get("models")
            if isinstance(rows, list):
                return [item for item in rows if isinstance(item, dict) and item.get("slug")]
        return []
    return _gateway_catalog(home, f"http://127.0.0.1:{port}/v1", False)


def tunnel_returns(home, name, details):
    """Whether a missing tunnel is only cut for the moment, so a start waits for it.

    One that was up under this supervisor comes back. One that never was gets a few tries and then a clear refusal.
    """
    tunnel = supervisor(home).get("tunnels", {}).get(name, {})
    if tunnel.get("state") == "unreachable":
        return False
    if details.get("reason") != "no tunnel" or tunnel.get("reason") == "ssh_config_conflict":
        return False
    return "up_at" in tunnel or tunnel.get("attempts", 0) < 3


def model_list_ready(home):
    """False if the gateway of this PC has no model list. Without the service it can try for a minute and longer.

    This is the question of the machine, asked on the way that the supervisor takes for it. A gateway that cannot be
    asked says nothing here: the machine then finds out by itself.
    """
    from http.client import HTTPException

    from .gateway_client import verified_connection

    root = home / ".dot_bridge"
    try:
        row = foreground_gateway(root) or read_json(root / "managed.json")
        token = foreground_token(row) if row.get("token_file") else (root / "managed-token.txt").read_text().strip()
        link = verified_connection(row, token, CATALOG_S)
    except (BridgeError, HTTPException, OSError, ValueError, KeyError):
        return True
    try:
        link.request("GET", "/v1/codex/models", headers={"Authorization": f"Bearer {token}"})
        reply = link.getresponse()
        return reply.status == 200 and bool(json.loads(reply.read()).get("models"))
    except (HTTPException, OSError, ValueError, AttributeError):
        return False
    finally:
        link.close()


def prepare(home, name, *, wait=20, catalog_wait=60, install_missing=True):
    """Make the machine ready to start work. Starts nothing there, so it is safe to repeat."""
    ensure_supervisor(home)
    root = folder(home)
    if supervisor(home).get("tunnels", {}).get(name, {}).get("state") != "up":
        (root / f"wake-{name}").touch(mode=0o600)
    request = dict(ca=(root / "tls" / "ca.pem").read_text(encoding="ascii"), config=client_config(), wait=wait)
    request.update(tools=tools(), catalog_wait=catalog_wait)
    with _lock(home, f"prepare-{hashlib.sha256(name.encode()).hexdigest()[:16]}"):
        row = machine(home, name)
        request["token_sha256"] = row.get("token_sha256")

        def ready():
            return call(home, name, "prepare", request)

        try:
            result = ready()
            if result.get("token_needed"):
                # The PC keeps only the digest. A machine that lost its files gets a new token.
                token = secrets.token_hex(32)
                digest = hashlib.sha256(token.encode()).hexdigest()

                def store(rows, _):
                    if name in rows:
                        rows[name]["token_sha256"] = digest

                _change(home, store)
                request.update(token_sha256=digest, token=token)
                result = ready()
        except BridgeError as exc:
            if exc.code != "machine_client_missing" or not install_missing or machine(home, name).get("client"):
                raise
            skipped = exc.details.get("unverified_client")
            notice = (
                f"Skipping {skipped} because its version could not be verified. " if skipped else ""
            ) + "Installing the private worker client."
            print(notice, file=sys.stderr, flush=True)
            call(home, name, "install", dict(files=CLIENT_FILES), timeout=900, alone=True)
            result = ready()
            result["client_notice"] = notice
    return result


# --- commands ----------------------------------------------------------------------------------------------------


def add(home, name, *, host=None, ssh_config=None, ssh_program=None, lease=None, directory=None, client=None):
    _check_name(name)
    if lease and (host or ssh_config):
        raise ValidationError("--lease already names the host. Omit --host and --ssh-config.")
    root = folder(home)
    if lease:
        from .compute_session import SUFFIX, resolve_handle
        from .compute_session import ssh_config as lease_config
        from .env_access import Environments

        host = resolve_handle(Environments(home, None, None), lease) + SUFFIX
        ssh_config = root / "lease-ssh-config"
        atomic_write_text(ssh_config, lease_config(home), private=True)
    host = host or name
    if not HOST.fullmatch(host):
        raise ValidationError("Use an SSH host alias or [user@]hostname. Put a port into an SSH config file.")
    if ssh_config:
        ssh_config = Path(ssh_config).expanduser().absolute()
        if not ssh_config.is_file():
            raise ValidationError(f"No SSH config file at {ssh_config}.")
    if directory and not directory.startswith(("/", "~/")):
        raise ValidationError("--dir must be an absolute path on the machine, or start with ~/.")
    ssh = shutil.which(ssh_program) if ssh_program else _ssh()
    if not ssh:
        raise ValidationError(
            f"No executable found for --ssh-program {ssh_program!r}. Supply its path or a program in PATH."
        )
    if ssh_program and Path(ssh_program).name != ssh_program:
        ssh_program = str(Path(ssh).absolute())
    row = dict(
        host=host,
        ssh=str(Path(ssh).absolute()),
        ssh_program=ssh_program,
        ssh_config=ssh_config.as_posix() if ssh_config else None,
        lease=lease,
        client=client,
        added_at=time.time(),
    )

    def store(rows, identity):
        # Two PCs, two profiles and two names for one host keep apart: each has its token, tunnel and workers.
        row.update(dir=f"{(directory or DEFAULT_DIR).rstrip('/')}/{identity}-{name}", owner=owner_mark(home))
        if other := next((known for known in rows if known != name and known.lower() == name.lower()), None):
            raise ValidationError(f"Machine {other} is registered already, and the names differ only in case.")
        old = ours(rows, home).get(name)
        if old and any(old.get(key) != row[key] for key in ("host", "ssh_config", "dir")):
            raise ValidationError(f"Machine {name} is registered with another address. Remove it first.")
        rows[name] = dict(row, token_sha256=old.get("token_sha256")) if old else row

    _change(home, store)
    return row


def _conflict(row, lines):
    return dict(
        what=f"Your SSH config adds to the connection of host {row['host']}: {'; '.join(lines)}. The bridge cannot "
        "switch that off, and with it every worker there could use that way.",
        do="Give the machine a host alias of its own without these lines, then remove it here and add it again.",
    )


def _problems(name, facts, tunnel, behind=0):
    """What is missing, in plain words, each with one thing to do."""
    out = []
    install = f"dot_bridge machine check {name} --install-client"
    if not facts["companion"]:
        what = "The coding client (codex) and its companion codex-code-mode-host are missing."
        if facts["client"]:
            what = (
                f"The coding client is at {facts['client']}, but its companion codex-code-mode-host is not beside it. "
                "Without it no shell tool works."
            )
        out.append(dict(what=what, do=f"Run {install}. Or install both programs yourself into one folder of PATH."))
    elif not facts["client_version"]:
        out.append(
            dict(
                what=f"The version of the coding client at {facts['client']} could not be verified.",
                do=f"Clear any explicit --client choice and run {install}.",
            )
        )
    if facts["free_mb"] < MIN_FREE_MB:
        out.append(dict(what=f"Only {facts['free_mb']} MB are free below {facts['dir']}.", do="Free disk space."))
    if facts["gateway_reason"] == "certificate":
        what = "The machine does not accept the certificate of this PC."
        if abs(behind) > 5:
            what += f" Its clock is {abs(behind):.0f} s {'behind' if behind > 0 else 'ahead'}."
        out.append(dict(what=what, do="Set the clock of the machine, or wait until it has passed the time of this PC."))
    elif not facts["gateway"]:
        reason = facts["gateway_reason"]
        if reason == "no tunnel" and tunnel.get("reason"):
            reason = f"tunnel {tunnel['state']}, last reason {tunnel['reason']}"
        out.append(
            dict(
                what=f"The machine cannot reach the model gateway on this PC ({reason}).",
                do="Wait a minute and check again. If it stays, the SSH server may forbid reverse forwards "
                "(AllowTcpForwarding).",
            )
        )
    return out


def _advice(facts, machines=1, turns=16):
    from .machine_supervisor import MAX_PER_MINUTE, MAX_REQUESTS

    out = [
        f"This PC lets {MAX_REQUESTS} model requests of a machine run at once and {MAX_PER_MINUTE} start in a minute. "
        "More of them wait."
    ]
    if machines > turns:
        from .gateway import WORKER_MAX_LIMITS

        target = min(machines, WORKER_MAX_LIMITS[1])
        out.append(
            f"The gateway runs {turns} model turns at once and {machines} machines are registered. More turns wait "
            "and repeat."
        )
        if target > turns:
            out[-1] += f" To raise the limit, set the original gateway command's option to --worker-max {target}."
    if facts["client_alive_interval"] == "0":
        out.append(
            "The SSH server never notices a dead connection (ClientAliveInterval 0). The tunnel recovers without it, "
            "but old sessions stay for a while. Recommended in sshd_config: ClientAliveInterval 15 and "
            "ClientAliveCountMax 2."
        )
    if facts["ends_user_processes"]:
        out.append("This machine ends user processes at logout (KillUserProcesses). Run loginctl enable-linger there.")
    return out


def check(home, name, *, install=False, wait=30):
    machine(home, name)
    from .http_server import DEFAULT_WORKER_MAX as turns

    wake_unreachable(home, name)
    report = dict(name=name, ready=False)
    if lines := config_conflicts(machine(home, name)):
        return dict(report, reachable=True, problems=[_conflict(machine(home, name), lines)])
    prep_error, served = None, True
    try:
        if install:
            report["installed"] = call(home, name, "install", dict(files=CLIENT_FILES), timeout=900, alone=True)
        ensure_supervisor(home, replace=True)
        try:
            turns = require_gateway(home).get("worker_max") or turns
            served = model_list_ready(home)
            prepare(home, name, wait=wait, install_missing=False, **({} if served else {"catalog_wait": 1}))
        except BridgeError as exc:
            if exc.code not in ("machine_client_missing", "machine_tunnel_down"):
                raise
            prep_error = str(exc)
        asked = time.time()
        facts = call(home, name, "check")
        behind = asked - facts["clock"] if facts["clock"] else 0
    except BridgeError as exc:
        return dict(report, reachable=exc.code != "machine_unreachable", problems=[dict(what=str(exc), do="")])
    tunnel = supervisor(home).get("tunnels", {}).get(name, {})
    problems = _problems(name, facts, tunnel, behind)
    if not served:
        what = f"The gateway on this PC runs, but it got no model list from the service within {CATALOG_S} seconds. "
        what += "The machine itself answers."
        problems.append(
            dict(what=what, do="Check the network and the sign-in of this PC: dot_bridge doctor --network.")
        )
    if prep_error and not problems:
        problems.append(dict(what=prep_error, do=f"Retry dot_bridge machine check {name}."))
    report.update(
        ready=not problems,
        reachable=True,
        problems=problems,
        advice=_advice(facts, len(load(home)), turns),
        tunnel=tunnel,
        **facts,
    )
    return report


def listing(home):
    from .machine_workers import running_on, worker_status

    state = supervisor(home)
    rows = []
    for name, row in sorted(load(home).items()):
        tunnel = state.get("tunnels", {}).get(name, dict(state="off" if not state else "starting"))
        shown = {key: row[key] for key in ("host", "ssh_config", "lease", "dir") if row.get(key)}
        if status := worker_status(home, name, state):
            shown["worker_status"] = status
        rows.append(dict(shown, name=name, tunnel=tunnel, workers=running_on(home, name)))
    mine = load(home)
    for name, row in sorted(_read_list(home)["machines"].items()):
        if name not in mine:
            rows.append(
                dict(name=name, host=row.get("host"), tunnel=dict(state="refused"), problem=_foreign(home, name, row))
            )
    return dict(machines=rows, supervisor=bool(state))


def remove(home, name, *, force=False):
    from .machine_workers import running_on

    rows = _read_list(home)["machines"]
    if name not in rows:
        machine(home, name)
    # A registration of another PC runs nothing for this one, whatever its copied records say.
    if name in ours(rows, home) and (busy := running_on(home, name)) and not force:
        raise BridgeError(
            f"Workers run on {name}: {', '.join(busy)}. Close them with worker_close, or repeat with --force.",
            code="machine_busy",
            details=dict(workers=busy, retryable=False),
        )
    _change(home, lambda rows, _: rows.pop(name, None))
    result = dict(removed=name, token="revoked", files="Worker files stay on the machine.")
    root = folder(home)
    if _running(root, 0):
        state = _snapshot(home)
        answer = _control(state, name, 3, removed=True)
        if not (answer and answer.get("result")) and _running(root, 0):
            result["notice"] = (
                "Registration removed. Local tunnel shutdown was not confirmed. Check dot_bridge machine list."
            )
    return result


def _text(report):
    lines = [f"{report['name']}: {'ready' if report['ready'] else 'not ready'}"]
    if report.get("registered"):
        lines[0] = f"{report['name']}: registered, " + ("ready" if report["ready"] else "not ready")
    for item in report["problems"]:
        lines.append("- " + " ".join(part for part in (item["what"], item["do"]) if part))
    lines += ["  Note: " + text for text in report.get("advice", ())]
    if report.get("client"):
        lines.append(f"  Client {report.get('client_version') or 'unknown'} at {report['client']}")
    if "free_mb" in report:
        lines.append(f"  {report['free_mb']} MB free, {report['cpus']} CPUs, worker folder {report['dir']}")
    return "\n".join(lines)


def _signin_note(home):
    from .autostart import registration

    try:
        if registration(home, "status").get("registered"):
            return None
    except (BridgeError, OSError):
        pass
    return "The tunnels do not come back after sign-in yet. Run dot_bridge gateway autostart enable."


def run(args, home, emit):
    if args.machine_action in ("run", "status", "answer", "send", "kill", "wait"):
        from .agents import wait_delivery

        with wait_delivery() as delivered:
            code = _work(args, home, emit)
            delivered()  # Only what was written out counts as read.
        return code
    return _manage(args, home, emit)


def _work(args, home, emit):
    action = args.machine_action
    if action == "wait" or (action == "status" and args.name is None):
        from .machine_work import command

        result, code = command(home, args)
        emit(result, as_json=args.as_json)
        return code
    from .machine_workers import cli_command

    if action == "run" and args.name is None:
        from .work_placement import manager_for, placement

        with manager_for(home, args) as manager, placement(manager, worker=True, light=args.light) as choice:
            args.name = choice["machine"]
            result = dict(cli_command(home, args), placement=choice)
    else:
        result = cli_command(home, args)
    if action == "status" and (notice := outages(home).get(args.name)):
        result = dict(workers=result, notice=notice)
    if action == "answer":
        return _answer(args, result, emit)
    emit(result, as_json=args.as_json)
    return 0


def _answer(args, page, emit):
    """The answer alone on standard output. What a program must know is in the exit code, or in `verdict` with --json."""
    if page["status"] in ("running", "queued"):
        code = STILL_RUNS
    else:
        code = judged([dict(state=page["status"])])
    page = dict(page, verdict=VERDICTS[code])
    if args.as_json or code == STILL_RUNS:
        emit(page, as_json=args.as_json)
        return code
    beside = [page.get("answer_cut"), page.get("error") if code else None]
    for line in filter(None, beside):
        print(line, file=sys.stderr)
    if page.get("has_answer_text"):
        emit(page["text"], as_json=False)
    return code


def _manage(args, home, emit):
    action = args.machine_action
    if action == "list":
        emit(listing(home), as_json=args.as_json)
        return 0
    if action == "remove":
        emit(remove(home, args.name, force=args.force), as_json=args.as_json)
        return 0
    if action == "add":
        add(
            home,
            args.name,
            host=args.host,
            ssh_config=args.ssh_config,
            ssh_program=args.ssh_program,
            lease=args.lease,
            directory=args.machine_folder,
            client=args.machine_client,
        )
    report = check(home, args.name, install=getattr(args, "install_client", False))
    if action == "add":
        report["registered"] = True
    if action == "add" and (note := _signin_note(home)):
        report.setdefault("advice", []).append(note)
    emit(report if args.as_json else _text(report), as_json=args.as_json)
    return 0 if report["ready"] else 1


if __name__ == "__main__":
    # Called by the tunnel supervisor when its gateway must come back.
    require_gateway(Path(sys.argv[1]))
