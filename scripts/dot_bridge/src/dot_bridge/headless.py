# SPDX-License-Identifier: 0BSD
"""Opt-in headless Local Work. Only the signed-in forwarder needs the real profile."""

from __future__ import annotations

import hashlib
import json
import re
import signal
import socket
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from shutil import which
from subprocess import DEVNULL, PIPE, Popen, SubprocessError, TimeoutExpired, run
from sys import platform
from threading import Event, Thread
from time import monotonic, sleep
from uuid import UUID, uuid4

from filelock import Timeout

from .windows_console import BACKGROUND
from .profile_locks import FileLock
from .auth import AuthManager
from .backend import DotsBackendClient
from .errors import AuthError, BridgeError, ValidationError
from .fileio import atomic_write_text, read_shared
from .runtime_env import codex_child_env, find_codex_binary, terminate_process_tree

_REMOTE = "https://codex-cloud-environments.chatgpt.com/api"
_REGISTER = "This profile has no matching registration. Run dot_bridge local-work register."


def _login(home):
    from .post_install import sign_in_step

    return f"Codex cannot confirm your sign-in on this host. Run `{sign_in_step(home).command}`."


_MISMATCH = "The signed-in user or workspace differs from the registration. Run codex login with the original account."
_BUSY = "This profile already serves Local Work. Run dot_bridge local-work status."


class ComputerError(ValidationError):
    """Only these messages may reach the CLI. Upstream errors can contain identifiers."""


class ComputerAuth(AuthManager):
    """Pin both workspace and user, including on every subsequent HTTP request."""

    owner: str | None = None

    def read(self, *, refresh_if_expired=True):
        creds = super().read(refresh_if_expired=refresh_if_expired)
        user = creds.claims.chatgpt_user_id
        if not isinstance(user, str) or not user.strip() or not creds.account_id:
            raise ComputerError(_login(self.codex_home))
        owner = hashlib.sha256(json.dumps([creds.account_id, user]).encode()).hexdigest()
        if self.owner is not None and owner != self.owner:
            raise ComputerError(_MISMATCH)
        self.owner = owner
        return creds


@dataclass
class Registration:
    installation: str
    owner: str
    executor: str = ""
    serving_dot: str = ""
    unsandboxed: bool = False

    @classmethod
    def load(cls, path: Path):
        try:
            state = cls(**json.loads(read_shared(path)))
            UUID(state.installation)
            if (
                not state.owner
                or not isinstance(state.unsandboxed, bool)
                or not all(isinstance(v, str) for v in (state.owner, state.executor, state.serving_dot))
            ):
                raise ValueError
            return state
        except FileNotFoundError:
            return None
        except (TypeError, ValueError, AttributeError):
            raise ComputerError(
                "The computer record is invalid. Restore computer.json from backup. Run dot_bridge local-work status."
            ) from None

    def save(self, path):
        if not atomic_write_text(path, json.dumps(asdict(self)) + "\n", private=True):
            raise ComputerError(
                "The profile cannot protect computer.json. Use a private profile with dot_bridge local-work register."
            )


def _isolation(bwrap):
    # A remote process/start can choose sandbox.type=None even after a denial.
    # Confine the listener itself. Only networking is shared for the loopback forwarder.
    command = [bwrap, "--die-with-parent", "--new-session", "--unshare-all", "--unshare-user", "--share-net"]
    for directory in ("/usr", "/bin", "/lib", "/lib64", "/sbin", "/etc/alternatives", "/etc/ld.so.cache"):
        command.extend(["--ro-bind-try", directory, directory])
    return [*command, "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/tmp/codex"]


def _probe(command, env=None):
    try:
        result = run(
            command, env=env, stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL, timeout=5, check=False, **BACKGROUND
        )
        return result.returncode == 0
    except (OSError, SubprocessError):
        return False


def _sandbox():
    if platform == "win32":
        raise ComputerError(
            "Headless mode cannot verify the Windows desktop sandbox. Run dot_bridge local-work status on Linux."
        )
    if platform != "linux":
        raise ComputerError("This host lacks a supported sandbox. Run dot_bridge local-work status on Linux.")
    bwrap = which("bwrap")
    if bwrap and _probe([*_isolation(bwrap), "--", "/bin/true"]):
        return bwrap
    raise ComputerError(
        "The Linux sandbox needs working Bubblewrap (bwrap) and user namespaces. "
        "Check both before running dot_bridge local-work status."
    )


def _stop(proc):
    try:
        if proc.poll() is None:
            terminate_process_tree(proc)
        try:
            proc.wait(timeout=3)
        except TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
    finally:
        if proc.stdout:
            proc.stdout.close()


def _listener_url(stream, stop):
    # Drain the pipe even after startup. Never echo arbitrary child output.
    found = []
    ready = Event()

    def drain():
        try:
            for line in stream:
                match = re.search(rb"(?:^|\s)(ws://127\.0\.0\.1:([0-9]{1,5})/?)(?=\s|$)", line)
                if not found and match and 0 < int(match[2]) <= 65535:
                    found.append(match[1].decode("ascii"))
                    ready.set()
        except (OSError, ValueError):
            pass
        finally:
            ready.set()

    Thread(target=drain, daemon=True).start()
    for _ in range(60):
        if stop.is_set() or ready.wait(0.25):
            break
    if not found:
        raise OSError
    return found[0]


def _commands(home, state, binary, bwrap):
    mode = "danger-full-access" if state.unsandboxed else "read-only"
    flags = [
        "-c",
        'forced_login_method="chatgpt"',
        "-c",
        'approval_policy="never"',
        "-c",
        f'sandbox_mode="{mode}"',
        "exec-server",
    ]
    env = codex_child_env()
    env["CODEX_HOME"] = str(home)
    env.pop("CODEX_EXEC_SERVER_EXIT_ON_STDIN_CLOSE", None)
    listener = [binary]
    listener_env = env
    if not state.unsandboxed:
        listener = [
            *_isolation(bwrap),
            "--ro-bind",
            binary,
            "/opt/codex",
            "--ro-bind",
            str(Path.cwd()),
            "/work",
            "--chdir",
            "/work",
            "--",
            "/opt/codex",
        ]
        listener_env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "CODEX_HOME": "/tmp/codex"}
        if not _probe([*listener, *flags, "--help"], listener_env):
            raise ComputerError(
                "The sandbox could not start Codex. Set DOT_BRIDGE_CODEX_BIN to a native Linux Codex binary. "
                "Retry dot_bridge local-work serve."
            )
    return [*listener, *flags], listener_env, [binary, *flags], env


def _pair(state, auth, stop, commands):
    listener, listener_env, forwarder, env = commands
    with ExitStack() as stack:

        def launch(cmd, child_env, stdout):
            proc = Popen(
                cmd, env=child_env, stdin=DEVNULL, stdout=stdout, stderr=DEVNULL, start_new_session=True, **BACKGROUND
            )
            stack.callback(_stop, proc)
            return proc

        local = launch([*listener, "--listen", "ws://127.0.0.1:0", "--concurrent-requests", "32"], listener_env, PIPE)
        url = _listener_url(local.stdout, stop)
        if stop.is_set() or local.poll() is not None:
            return
        auth.read(refresh_if_expired=False)
        remote = launch(
            [*forwarder, "forward", "--remote", _REMOTE, "--environment-id", state.executor, "--connect", url],
            env,
            DEVNULL,
        )
        check_at = monotonic() + 5
        while not stop.is_set() and local.poll() is None and remote.poll() is None:
            sleep(0.25)
            if monotonic() >= check_at:
                auth.read(refresh_if_expired=False)
                check_at = monotonic() + 5


@contextmanager
def _stop_signals():
    stop = Event()
    previous = {}
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, lambda *_: stop.set())
        yield stop
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _backoff(stop, delay):
    print(
        f"Executor stopped. Retrying in {delay}s. Run dot_bridge local-work attach after it reconnects.",
        file=sys.stderr,
    )
    stop.wait(delay)


def _supervise(home, state, backend, lock, path, bwrap):
    binary = find_codex_binary(reject_batch_shims=True)
    if not binary:
        raise ComputerError("Codex CLI is missing. Install Codex before running dot_bridge local-work serve.")
    if not state.unsandboxed and (home.is_relative_to(Path.cwd()) or Path.cwd().is_relative_to(home)):
        raise ComputerError(
            "The work directory overlaps your profile. Run dot_bridge local-work serve from a separate directory."
        )
    delay = 1
    with _stop_signals() as stop:
        while not stop.is_set():
            commands = _commands(home, state, binary, bwrap)
            if stop.is_set():
                break
            backend.auth.read(refresh_if_expired=False)
            started = monotonic()
            with lock:
                state.save(path)
            try:
                _pair(state, backend.auth, stop, commands)
            except (OSError, SubprocessError):
                pass
            except KeyboardInterrupt:
                stop.set()
            finally:
                with lock.acquire(timeout=-1):
                    idle = Registration(state.installation, state.owner, state.executor)
                    try:
                        idle.save(path)
                    finally:
                        _detach(backend, state, state.serving_dot)
            if stop.is_set():
                break
            if monotonic() - started >= 60:
                delay = 1
            _backoff(stop, delay)
            if stop.is_set():
                break
            bwrap = _sandbox()
            delay = min(30, delay * 2)
    return {"serving": False, "attached": False}


def _detach(backend, state, dot):
    try:
        backend.computer_action(state.executor, "disconnect", dot_name=dot)
    except (AuthError, ComputerError):
        raise ComputerError(
            "The sign-in no longer matches this computer. Run codex login with the original account. "
            "Retry dot_bridge local-work detach."
        ) from None
    except BridgeError:
        raise ComputerError("ChatGPT did not confirm disconnection. Retry dot_bridge local-work detach.") from None


def _inventory(backend, state, dot):
    inventory = backend.list_computers(dot_name=dot, include_shareable_computers=False)
    for row in inventory["computers"]:
        if row.get("environment_id") == state.executor:
            if row.get("installation_id") != state.installation or row.get("kind") != "user":
                raise ComputerError(
                    "The listed computer belongs to another installation. Run dot_bridge local-work register."
                )
            return inventory, row
    if inventory.get("next_cursor"):
        raise ComputerError(
            "The computer list is incomplete. Check the ChatGPT UI before running dot_bridge local-work status."
        )
    return inventory, {}


def _active(path):
    try:
        with FileLock(path, timeout=0):
            return False
    except Timeout:
        return True


def _command(args, home, backend):
    op = args.computer_command
    path = home / ".dot_bridge" / "computer.json"
    service = path.with_suffix(".serve.lock")
    lock = FileLock(path.with_suffix(".lock"), timeout=35)
    sandbox = "ready"
    if op != "detach":
        try:
            bwrap = _sandbox()
        except ComputerError:
            if op != "status":
                raise
            sandbox = "unavailable"

    with ExitStack() as stack:
        if op in ("serve", "register"):
            try:
                stack.enter_context(FileLock(service, timeout=0))
            except Timeout:
                raise ComputerError(_BUSY) from None
        with lock:
            state = Registration.load(path)
            if state or op == "register":
                if state:
                    backend.auth.owner = state.owner
                backend.auth.read(refresh_if_expired=False)
            if op == "register":
                name = socket.gethostname() if args.display_name is None else args.display_name.strip()
                if not name:
                    raise ComputerError("The name is empty. Run dot_bridge local-work register --display-name NAME.")
                if not state:
                    # Persist before the first POST, even if its reply never arrives.
                    state = Registration(str(uuid4()), backend.auth.owner)
                    state.save(path)
                state.executor = backend.register_computer(state.installation, name)
                state.save(path)
                return {"registered": True}
            row = {}
            if state and state.executor:
                inventory, row = _inventory(backend, state, args.dot)
            if op == "status":
                if state and state.serving_dot and _active(service):
                    sandbox = "unsandboxed" if state.unsandboxed else "read-only"
                connected = row.get("status") == "connected"
                attached = row.get("is_attached") is True
                return {
                    "registered": bool(row),
                    "connected": connected,
                    "attached": attached,
                    "usable": connected and attached and row.get("can_use_for_tasks") is True,
                    "sandbox": sandbox,
                }
            if not row:
                raise ComputerError(_REGISTER)
            dot = inventory.get("dot_id")
            if not isinstance(dot, str) or not dot.strip():
                raise ComputerError("The computer list names no Dot. Run dot_bridge local-work status.")
            if op == "detach":
                _detach(backend, state, dot)
                return {"attached": False}
            if op == "attach":
                if not _active(service) or state.serving_dot != dot or row.get("status") != "connected":
                    raise ComputerError(
                        "This host has no connected executor for this Dot. Run dot_bridge local-work serve."
                    )
                thread = inventory.get("thread_id")
                if not isinstance(thread, str) or not thread.strip():
                    raise ComputerError("The Dot has no current thread. Run dot_bridge local-work status.")
                action = "connect-and-replace" if args.replace else "connect"
                backend.computer_action(state.executor, action, dot_name=dot, expected_thread_id=thread)
                return {"attached": True}
            state.serving_dot = dot
            state.unsandboxed = args.allow_unsandboxed
        return _supervise(home, state, backend, lock, path, bwrap)


def computer_command(args, home):
    auth = ComputerAuth(home, allow_direct_refresh=args.allow_direct_refresh)
    try:
        # A repeated disconnect is safe, even after a lost reply. Never replay a replacement.
        retries = 1 if args.computer_command in ("serve", "detach") else 0
        with DotsBackendClient(auth, base_url=args.base_url, max_retries=retries) as backend:
            return _command(args, home, backend)
    except ComputerError:
        raise
    except AuthError:
        raise ComputerError(_login(home)) from None
    except (BridgeError, KeyError, TypeError, ValueError, AttributeError):
        if args.computer_command == "register":
            raise ComputerError("ChatGPT did not confirm registration. Retry dot_bridge local-work register.") from None
        raise ComputerError("ChatGPT did not confirm the computer request. Run dot_bridge local-work status.") from None
    except Timeout:
        raise ComputerError(
            "Another command still holds the computer record. Retry dot_bridge local-work status."
        ) from None
    except OSError:
        raise ComputerError(
            "The profile cannot access computer state. Check permissions before running dot_bridge local-work status."
        ) from None
