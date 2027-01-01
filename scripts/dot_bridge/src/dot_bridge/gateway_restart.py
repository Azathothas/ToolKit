# SPDX-License-Identifier: 0BSD
"""Replace the process accepting connections without closing the kernel accept queue."""

import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, suppress
from multiprocessing import connection, reduction
from pathlib import Path

import psutil

from .windows_console import terminal_options
from .profile_locks import FileLock
from .errors import BridgeError, ValidationError
from .fileio import atomic_write_text, read_shared
from .registry import process as bridge_env
from .release_layout import VERSIONS, install_root, newest_build, reader, selected

# For the new process to start and get ready. The old one serves meanwhile, and one that fails ends at once, so only a
# new process that hangs costs this time. Two seconds were too few on a computer with other work.
HANDOFF_SECONDS = 30.0
CLOSE_SECONDS = 10
# Requests that wait for a usage limit, and then a whole turn, fit in it. Without requests the old process ends at once.
DRAIN_SECONDS = 4 * 3600
DRAIN_LIMITS = (0, 86400)
_control = None
_listener = None
_controller_pid = None
# The supervisor did not read the options, so this first worker tells what is wrong or old in them.
answers_alone = False
after_crash = None  # What this gateway may not do since a crash, and the way out.
RECORD_LOOK_S = 1.0


class Drain(Exception):
    """The successor accepts now. `seconds`: how long the accepted requests may still run."""

    def __init__(self, seconds):
        super().__init__(seconds)
        self.seconds = seconds


def _send_socket(control, sock, pid):
    if os.name == "nt":
        control.send_bytes(sock.share(pid))
    else:
        reduction.send_handle(control, sock.fileno(), pid)


def _receive_socket(control):
    if os.name == "nt":
        return socket.fromshare(control.recv_bytes())
    return socket.socket(fileno=reduction.recv_handle(control))


def _worker(handle):
    global _control, _listener, _controller_pid, answers_alone, after_crash
    from . import gateway
    from .cli import main

    _control = connection.PipeConnection(handle) if os.name == "nt" else connection.Connection(handle)
    # Only a first worker, which has the version of its supervisor, gets the last word.
    args, gateway._crashes, replacing, _controller_pid, *alone = json.loads(_control.recv_bytes())
    answers_alone = bool(alone)
    after_crash = alone[1] if len(alone) > 1 else None
    if replacing:
        _control.send_bytes(str(os.getpid()).encode())
        _listener = _receive_socket(_control)

    def watch_parent():
        os.read(0, 1)  # A private pipe. Losing the supervisor ends every generation.
        os._exit(1)

    threading.Thread(target=watch_parent, daemon=True).start()
    return main(args)


def previous_generations():
    """Living workers started by our supervisor before this replacement was ready."""
    if _listener is None:
        return []
    # A Windows venv launcher can sit between the worker and the supervisor.
    current = psutil.Process()
    own_branch = {current, *current.parents()}
    return [child for child in psutil.Process(_controller_pid).children() if child not in own_branch]


def adopt_socket(server):
    if _listener is None:
        return False
    server.socket.close()
    server.socket = _listener
    server.server_address = _listener.getsockname()
    server.server_name, server.server_port = server.server_address[:2]
    return True


def ready(server):
    if _control is None:
        return
    if _listener is not None and server.gateway_activity is not None:
        from .gateway import _code_version

        server.gateway_activity.code_version = _code_version()
    # A first generation has the version of its supervisor. The supervisor of a later one ignores the text.
    home = server.state.dispatcher.profile_ctx.codex_home
    _control.send_bytes(f"{server.server_port} {home}".encode())
    if _control.recv_bytes() != b"start":
        raise KeyboardInterrupt


def check_control(server):
    if _control is not None and _control.poll():
        command = _control.recv_bytes()
        if command == b"socket":
            _send_socket(_control, server.socket, _controller_pid)
        elif command.startswith(b"drain "):
            raise Drain(float(command.split()[1]))
        else:
            raise KeyboardInterrupt


def serve(server):
    if _control is None:
        server.serve_forever()
        return
    # Both generations can see the same readable listener. If the other accepts first,
    # socketserver must return to service_actions to read the next control message.
    server.socket.setblocking(False)
    _control.send_bytes(b"ready to accept")
    if _control.recv_bytes() != b"accept":
        return
    try:
        # Only the messages of the supervisor wait for this. A connection ends the wait at once.
        server.serve_forever(poll_interval=0.05)
    except Drain as drain:
        server.retiring.set()
        server.socket.close()
        _control.send_bytes(b"draining")
        server.wait_for_connections(drain.seconds)


def _python(stack, replacing):
    if not replacing:
        return sys.executable
    root = install_root()
    versions = root / VERSIONS
    tag = selected(versions)
    if tag:
        folder = versions / tag
        stack.enter_context(reader(folder))
        root = folder / "tools" / "dot-bridge"
    elif root == Path(sys.prefix):
        # The Windows installer puts a new build beside the running one.
        if (root := newest_build(root)) == Path(sys.prefix):
            return sys.executable
    return root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _wait(control, deadline):
    left = deadline - time.monotonic()
    if left <= 0 or not control.poll(left):
        raise BridgeError(f"Replacement was not ready within {HANDOFF_SECONDS:.0f} seconds.")


class Generation:
    def __init__(self, args, listener, deadline=None, *, alone=False, crashes=0, overrides=None, note=None):
        self.crashes = crashes
        self.resources = ExitStack()
        try:
            python = _python(self.resources, listener is not None)
            self.control, child = connection.Pipe()
            self.resources.callback(self.control.close)
            with child:
                handle = child.fileno()
                options = {}
                if os.name == "nt":
                    os.set_handle_inheritable(handle, True)
                    options["startupinfo"] = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]})
                else:
                    options["pass_fds"] = (handle,)
                # glibc chooses its arenas before Python starts. Limit only this gateway process.
                bootstrap = "import sys; "
                if sys.platform == "linux" and bridge_env.get("MALLOC_ARENA_MAX") is None:
                    options["env"] = {**bridge_env.copy(), "MALLOC_ARENA_MAX": "2"}
                    bootstrap += "import os; del os.environ['MALLOC_ARENA_MAX']; "
                if overrides is not None:
                    from .gateway import ENV_OVERRIDES

                    env = options.setdefault("env", bridge_env.copy())
                    for var in ENV_OVERRIDES.values():
                        env.pop(var, None)
                    env.update(overrides)
                self.proc = subprocess.Popen(
                    [
                        python,
                        "-P",
                        "-c",
                        bootstrap
                        + "from dot_bridge.gateway_restart import _worker; sys.exit(_worker(int(sys.argv[1])))",
                        str(handle),
                    ],
                    stdin=subprocess.PIPE,
                    **options,
                    **terminal_options(),
                )
            self.resources.callback(self._end)
            self.control.send_bytes(
                json.dumps(
                    [
                        args,
                        crashes,
                        listener is not None,
                        os.getpid(),
                        *([True] if alone else []),
                        *([note] if alone and note else []),
                    ]
                ).encode()
            )
            if listener is not None:
                _wait(self.control, deadline)
                _send_socket(self.control, listener, int(self.control.recv_bytes()))
        except BaseException:
            self.resources.close()
            raise

    def _end(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self.proc.stdin.close()

    def start(self, deadline=None):
        self.control.send_bytes(b"start")
        if deadline is not None:
            _wait(self.control, deadline)
        if self.control.recv_bytes() != b"ready to accept":
            raise BridgeError("Replacement did not confirm readiness.")
        # A timed-out candidate cannot have accepted anything before this commit.
        self.control.send_bytes(b"accept")

    def replace(self, args, deadline, overrides=None):
        self.control.send_bytes(b"socket")
        _wait(self.control, deadline)
        with _receive_socket(self.control) as listener:
            pending = Generation(args, listener, deadline, crashes=self.crashes, overrides=overrides)
        try:
            _wait(pending.control, deadline)
            pending.control.recv_bytes()
            pending.start(deadline)
            return pending
        except BaseException:
            pending.resources.close()
            raise

    def begin_drain(self, seconds, deadline):
        try:
            self.control.send_bytes(f"drain {seconds}".encode())
            if self.control.poll(max(0, deadline - time.monotonic())):
                return self.control.recv_bytes() == b"draining"
        except (OSError, EOFError):
            pass
        return self.proc.poll() is not None


def _listen(crashes, argv):
    import _thread
    from .clean_stop import clean_stop

    split = argv.index("--")
    home = Path(argv[argv.index("--codex-home") + 1])
    instance = argv[argv.index("--instance") + 1]
    stop = home / ".dot_bridge" / f"stop-{instance}"

    def watch_stop():
        while not stop.exists():
            time.sleep(0.2)
        _thread.interrupt_main()

    def watch_lease():
        # stdin is a private pipe. EOF means the supervisor lost the lease.
        os.read(0, 1)
        os._exit(1)

    threading.Thread(target=watch_stop, daemon=True).start()
    threading.Thread(target=watch_lease, daemon=True).start()
    os.environ["DOT_BRIDGE_MANAGED_INSTANCE"] = instance
    with clean_stop():
        return supervise(
            ["--codex-home", str(home), "serve", *argv[split + 1 :]], alone=True, crashes=crashes, instance=instance
        )


def quick(args):
    """Watch a plain `serve` without loading the program: its first worker checks the options and answers for them.

    None: the whole command line has to decide."""
    at = 0
    while at < len(args) and args[at].startswith("--"):
        name, given, _ = args[at].partition("=")
        if name not in ("--codex-home", "--profile", "--cg-config", "--json"):
            return None
        at += 1 if given or name == "--json" else 2
    if args[at : at + 1] != ["serve"] or bridge_env.get("MSYSTEM") or bridge_env.get("DOT_BRIDGE_MSYS_ARGS"):
        return None
    if any(a in ("-h", "--help") or "echo" in a or a.startswith("--test") for a in args):
        return None
    from .clean_stop import clean_stop

    with clean_stop():
        return supervise(args, alone=True)


def _managed_args(root, instance, port, *, saved):
    from .gateway import _read_record, _saved_settings, gateway_settings, require_dot_settings, serve_argv

    path = root / "managed.json"
    record = _read_record(path)
    if record["instance"] != instance:
        raise BridgeError("Gateway ownership changed. Check gateway status.")
    values = _saved_settings(root.parent) if saved else record["settings"]
    if saved:
        try:
            require_dot_settings(record["settings"])
        except BridgeError:
            pass  # Somebody allowed it for the gateway that runs.
        else:
            require_dot_settings(values)  # As at a start: a saved route cannot spend other credits without a new word.
    settings, _ = gateway_settings(**values, environ={})
    if str(settings.port) != port:
        raise BridgeError("The saved port changed. Stop and start the gateway.")
    record.update(mode=settings.mode, settings=settings.serve_settings())
    for key in ("after_crash", "starting"):
        record.pop(key, None)
    env = settings.overrides()
    if settings.dot_pool and (profiles := record.get("profiles_config")):
        env["CG_PROFILES_CONFIG"] = profiles
    return ["--codex-home", str(root.parent), "serve", *serve_argv(settings, root)], record, env


# What a damaged record can raise. None of it may end a gateway.
UNREADABLE = (OSError, ValueError, KeyError, TypeError, AttributeError, BridgeError)


def _checked(values):
    """These settings if a gateway can use them, else an error."""
    from .gateway import gateway_settings

    return gateway_settings(**values, environ={})[0].serve_settings()


def _good_record(path, instance):
    """The text and the content of managed.json, if it is the record of this gateway and not damaged."""
    from .gateway import _read_record

    text = read_shared(path)
    record = _read_record(path)
    if record["instance"] != instance:
        raise BridgeError("Gateway ownership changed. Check gateway status.")
    return text, dict(record, settings=_checked(record["settings"]))


class _Known:
    """The last good record of a gateway that runs. Whoever damages the file, it is written again from here."""

    def __init__(self, path, instance):
        self.path, self.instance = path, instance
        self.text = self.seen = None
        self.pending = False  # The text here is newer than the file, which then had the stamp `seen`.
        self.check()

    def _stamp(self):
        try:
            stat = self.path.stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    def put(self, record):
        self.text, self.pending, self.seen = json.dumps(record), True, self._stamp()
        return self.check()

    def _read(self):
        """The text of the file and its instance. An error if it is damaged.

        This process stays small, so it reads only JSON. The settings of a gateway that runs change only by `put`."""
        text = read_shared(self.path)
        row = json.loads(text)
        owner, settings = row["instance"], row.get("settings")
        if not isinstance(owner, str) or not isinstance(settings, (dict, type(None))):
            raise ValueError
        if self.text and owner == self.instance:
            known = json.loads(self.text)
            if settings != known.get("settings") or row.get("port") != known.get("port"):
                raise ValueError
        return text, owner

    def check(self):
        """True if the file is good now."""
        if self.pending and self._stamp() != self.seen:
            with suppress(*UNREADABLE):
                self._read()
                self.pending = False  # Somebody wrote a good record since. It is newer, or not ours.
        if not self.pending:
            if self.text and self._stamp() == self.seen:
                return True
            self.seen = self._stamp()
            try:
                text, owner = self._read()
                if owner != self.instance:
                    return False  # The record of another gateway is not ours to change.
                self.text = text
                return True
            except UNREADABLE:
                if not self.text:
                    return False
            print("The gateway record was damaged. It is written again.", file=sys.stderr)
            row = json.loads(self.text)
            row.pop("starting", None)  # It serves. The end of the start can be what got lost.
            self.text = json.dumps(row)
        try:
            atomic_write_text(self.path, self.text, private=True)
        except OSError as exc:
            self.pending, self.error, self.seen = True, exc, self._stamp()
            return False
        self.seen, self.pending = self._stamp(), False
        return True


def _both_allow(now, saved):
    """Codex credits are spent after a crash only as far as the record and the saved settings allow it.

    The record can be older than the last restart, and `gateway configure` can have taken the consent back since."""
    out = dict(now)
    allowed = all(s.get("allow_codex_credits") is True for s in (now, saved))
    for key, safe in (("mode", "worker"), ("fallback", "none")):
        if out.get(key) == "subagent" and not (allowed and saved.get(key) == "subagent"):
            out[key] = safe
    out["codex_models"] = [
        m for m in now.get("codex_models") or () if allowed and m in (saved.get("codex_models") or ())
    ]
    if not (allowed and saved.get("codex_fallback_model")):
        out["codex_fallback_model"] = None
    limits = [s["codex_daily_limit"] for s in (now, saved) if s.get("codex_daily_limit") is not None]
    out["codex_daily_limit"] = min(limits, default=None) if out.get("codex_fallback_model") else None
    out["codex_accounts"] = [
        a for a in now.get("codex_accounts") or () if allowed and a in (saved.get("codex_accounts") or ())
    ]
    pool_spends = out["codex_models"] or out.get("codex_fallback_model")
    out["allow_codex_credits"] = bool(allowed and (pool_spends or not now.get("dot_pool")))
    return out


def _settled(root):
    """What the user saved last. Their copy with a checksum repairs a damaged file. None if neither is good."""
    from .gateway import _journal_policy, _saved_settings

    try:
        if (root / "gateway-settings.json").is_file():
            return _checked(_saved_settings(root.parent))
    except UNREADABLE:
        pass
    try:
        if policy := _journal_policy(root):
            atomic_write_text(root / "gateway-settings.json", json.dumps(policy, sort_keys=True))
            return _checked(policy)
    except UNREADABLE:
        pass
    return None


def _supervisor():
    """The process that the start recorded: the outermost one of this gateway."""
    found = None
    with suppress(psutil.Error, OSError):
        for proc in psutil.Process().parents():
            if "dot_bridge.gateway" in proc.cmdline()[:5]:
                found = proc
    return dict(pid=found.pid, process_created=found.create_time()) if found else {}


def _after_crash(root, instance, args):
    """What a gateway may do after a crash: its arguments, its environment and its record.

    Nobody pays with something that nobody chose. Without a good record only the saved settings count, and Codex
    credits need both. If that leaves nobody, the gateway runs and refuses each message with the way out."""
    from .gateway import RECORD_VERSION, _code_version, gateway_settings, serve_argv
    from .distribution import installed_command

    port = args[args.index("--port") + 1]
    first = args[args.index("--force-plane") + 1] if "--force-plane" in args else "worker"
    try:
        _, record = _good_record(root / "managed.json", instance)
        if str(record["port"]) != port or str(record["settings"]["port"]) != port:
            raise ValueError
    except UNREADABLE as exc:
        if isinstance(exc, BridgeError) and "ownership" in str(exc):
            raise
        record = None
    before = (record or {}).get("after_crash")
    # A gateway for which nobody pays wrote its record itself. That is nobody's word.
    now = record["settings"] if record and not (before and before["pays"] == "nobody") else None
    starting = bool(now and record.get("starting"))
    with suppress(OSError):
        # The program that started it can have ended before it took this mark away. What was saved since counts.
        file, kept = root / "managed.json", root / "gateway-settings.json"
        starting = starting and not (kept.exists() and kept.stat().st_mtime_ns > file.stat().st_mtime_ns)
    if starting:
        # It crashed before its start could save anything. The record is a minute old and says what was asked.
        allowed, pays = now, True
    else:
        saved = _settled(root)
        allowed = _both_allow(now, saved or {}) if now else _both_allow(saved, {}) if saved else {}
        # A mode that only knows Codex credits leaves nobody, and so does a good word for Dot that is missing.
        wanted = (saved or now or {}).get("mode")
        pays = (
            allowed.get("allow_codex_credits")
            if allowed.get("mode") == "subagent"
            else wanted not in (None, "subagent")
        )
        if pays and now and saved and now["mode"] == "subagent" != saved["mode"]:
            allowed = _both_allow(saved, {})  # The user chose Dot since.
    settings = gateway_settings(**{"mode": "worker", **allowed, "port": int(port)}, environ={})[0]
    asked = [s for s in (now, not starting and saved) if s]
    note = None if settings.allow_codex_credits else before
    if not pays:
        mode = (asked[-1] if asked else {"mode": first})["mode"]
        words = "--allow-codex-credits" if mode == "subagent" else ""
        if not saved:
            words = f"--port {port} --mode {mode} {words}".strip()
        note = dict(
            pays="nobody",
            why="The gateway crashed, and its record is damaged or does not agree with the saved settings. "
            "So nobody knows who may pay for messages.",
            command=f"dot_bridge gateway start {words}",
        )
    elif any(s.get("allow_codex_credits") for s in asked) and not settings.allow_codex_credits:
        last = asked[-1]
        if last is now:
            command = f"dot_bridge gateway configure --port {port} --allow-codex-credits"
            command += f" --dot-pool {now['dot_pool']}" if now.get("dot_pool") else ""
            command += "".join(f" --codex-model {model}" for model in now.get("codex_models") or ())
            if model := now.get("codex_fallback_model"):
                command += f" --codex-fallback-model {model}"
            command += ", then dot_bridge gateway restart --graceful"
        elif last.get("allow_codex_credits") and last.get("dot_pool"):
            command = "dot_bridge gateway restart --graceful"
        elif last.get("allow_codex_credits"):
            command = "dot_bridge gateway start --allow-codex-credits"
        else:
            command = ""  # The user took the consent back. That is no damage.
        why = "The gateway crashed, and its record and the saved settings do not both allow Codex credits."
        note = dict(pays="dot", why=why, command=command) if command else None
    elif note and note["pays"] == "nobody":
        note = None  # The user has chosen since.
    env = None
    if record:
        env = settings.overrides()
        if settings.dot_pool and (profiles := record.get("profiles_config")):
            env["CG_PROFILES_CONFIG"] = profiles
    else:
        record = dict(
            install_launcher=str(installed_command()),
            version=RECORD_VERSION,
            code_version=_code_version(),
            instance=instance,
            port=int(port),
            **_supervisor(),
        )
    record = dict(record, mode=settings.mode, settings=settings.serve_settings())
    record.pop("after_crash", None)
    if not starting:
        record.pop("starting", None)
    if note:
        record["after_crash"] = note
        print(f"{note['why']} Paid by: {note['pays']}. Run {note['command']}", file=sys.stderr)
    return ["--codex-home", str(root.parent), "serve", *serve_argv(settings, root)], env, record


def supervise(args, *, alone=False, crashes=0, instance=None):
    overrides = known = note = None
    if instance:
        folder = Path(args[1]) / ".dot_bridge"
        row = None
        if crashes and "--port" in args:
            args, overrides, row = _after_crash(folder, instance, args)
        known = _Known(folder / "managed.json", instance)
        if row:
            known.put(row)
            note = row.get("after_crash")
    active = Generation(args, None, alone=alone, crashes=crashes, overrides=overrides, note=note)
    draining = []
    marker = request = None
    try:
        try:
            port, _, home = active.control.recv_bytes().decode().partition(" ")
            active.start()
        except EOFError:
            return active.proc.wait()
        root = Path(home) / ".dot_bridge"
        marker = root / f"restart-{port}.json"
        record = dict(pid=os.getpid(), started=psutil.Process().create_time(), generation=secrets.token_hex(16))
        atomic_write_text(marker, json.dumps(record), private=True)
        look = time.monotonic()
        while active.proc.poll() is None:
            if known and time.monotonic() >= look:
                look = time.monotonic() + RECORD_LOOK_S
                known.check()
            for worker, deadline in draining.copy():
                if worker.proc.poll() is not None or time.monotonic() >= deadline:
                    worker.resources.close()
                    draining.remove((worker, deadline))
            request = root / ("restart-" + record["generation"])
            if request.is_file():
                try:
                    asked, _, drain = read_shared(request).partition(" ")
                    drain = float(drain) if drain else DRAIN_SECONDS
                    deadline = min(float(asked), time.monotonic() + HANDOFF_SECONDS)
                    candidate, owner, env = args, None, overrides
                    if known:
                        known.check()
                    if instance and not (root / "gateway-settings.json").is_file():
                        if note and note["pays"] == "nobody":
                            raise BridgeError(f"{note['why']} Run {note['command']}")
                    elif instance:
                        candidate, owner, env = _managed_args(root, instance, port, saved=True)
                    replacement = active.replace(candidate, deadline, env)
                except (EOFError, *UNREADABLE) as exc:
                    ended = isinstance(exc, (EOFError, ConnectionError))
                    why = "The new gateway ended during its start. Its log says more." if ended else str(exc)
                    if isinstance(exc, (KeyError, TypeError, AttributeError)):
                        why = "The gateway record or its saved settings are damaged. Run dot_bridge gateway configure."
                    print(f"Gateway replacement failed: {why}", file=sys.stderr)
                    # The one who asked reads it here. The log of this gateway is not where anybody looks.
                    record["refused"] = {"request": record["generation"], "why": why[:500]}
                    with suppress(OSError):
                        atomic_write_text(marker, json.dumps(record), private=True)
                else:
                    # Its own deadline comes first. Then it closes its connections and its workers.
                    stop_by = time.monotonic() + drain + CLOSE_SECONDS
                    previous, active = active, replacement
                    # A later restart or a missing file goes on from here, not from the first start.
                    args, overrides, note = candidate, env, None
                    draining.append((previous, stop_by))
                    for left in reversed(range(5 if owner else 0)):
                        if known.put(owner):
                            break
                        # The successor serves already. Its record must not end both. It is tried again later.
                        if not left:
                            print(f"Gateway settings are in force but not recorded: {known.error}", file=sys.stderr)
                        time.sleep(0.2)
                    # The successor already accepts. Keep it even if retirement cannot be confirmed.
                    record["previous_draining"] = previous.begin_drain(drain, min(deadline, stop_by))
                    record["generation"] = secrets.token_hex(16)
                    atomic_write_text(marker, json.dumps(record), private=True)
                finally:
                    request.unlink(missing_ok=True)
            time.sleep(0.04)
        if known and active.proc.returncode:
            known.check()  # The next start after this crash reads it.
        return active.proc.returncode
    except KeyboardInterrupt:
        return 0
    finally:
        for worker in [active, *(w for w, _ in draining)]:
            with suppress(OSError):
                worker.control.send_bytes(b"stop")
            with suppress(subprocess.TimeoutExpired):
                worker.proc.wait(timeout=3)
            worker.resources.close()
        if marker is not None:
            marker.unlink(missing_ok=True)


def request_restart(home, port=None, drain=None):
    if drain is not None and not DRAIN_LIMITS[0] <= drain <= DRAIN_LIMITS[1]:
        raise ValidationError(f"Set --drain-seconds from {DRAIN_LIMITS[0]} to {DRAIN_LIMITS[1]}.")
    drain = DRAIN_SECONDS if drain is None else drain
    root = home / ".dot_bridge"
    # Serialize handoffs while the candidate can still take gateway.lock to save its pool.
    with FileLock(root / "gateway-restart.lock"):
        targets = []
        for marker in root.glob(f"restart-{port if port is not None else '*'}.json"):
            try:
                record = json.loads(read_shared(marker))
                if psutil.Process(record["pid"]).create_time() == record["started"]:
                    targets.append((marker, record))
            except (psutil.Error, OSError, KeyError, ValueError):
                continue
        if not targets:
            raise BridgeError(
                "No matching gateway in this profile registered for graceful restart. "
                "Check serve_gateways in dot_bridge doctor --local-only --json."
            )
        if len(targets) > 1:
            raise BridgeError("Select one running restart-capable gateway with --port PORT.")
        marker, record = targets[0]
        owner = record["pid"], record["started"]

        def read_target():
            updated = json.loads(read_shared(marker))
            if (updated["pid"], updated["started"]) != owner:
                raise BridgeError("The gateway supervisor changed during restart. Check gateway status.")
            return updated

        request = root / ("restart-" + record["generation"])
        # A killed requester releases its lock while the supervisor still owns the pending handoff.
        end = time.monotonic() + HANDOFF_SECONDS + 3
        while request.exists():
            if time.monotonic() >= end:
                raise BridgeError("The previous restart is still pending. Check gateway status.")
            time.sleep(0.025)
        try:
            record = read_target()
        except FileNotFoundError:
            raise BridgeError("The gateway stopped before the restart. Check gateway status.") from None
        request = root / ("restart-" + record["generation"])
        atomic_write_text(request, f"{time.monotonic() + HANDOFF_SECONDS} {drain}", private=True)
        # Allow the retiring process to acknowledge and publish the handoff.
        end = time.monotonic() + HANDOFF_SECONDS + 3
        while time.monotonic() < end:
            try:
                pending = request.exists()
                updated = read_target()
                if updated["generation"] != record["generation"]:
                    if updated.get("previous_draining") is False:
                        raise BridgeError(
                            "The replacement started but the old gateway did not confirm draining. Check gateway status."
                        )
                    return dict(restarted=True, port=int(marker.stem.split("-")[1]), drain_seconds=drain)
            except FileNotFoundError:
                raise BridgeError(
                    "The gateway was stopped during the restart. Check gateway status, then start it if it should run."
                ) from None
            if not pending:
                refused = updated.get("refused") or {}
                if refused.get("request") == record["generation"]:
                    raise BridgeError(f"Not restarted, the gateway goes on as before. {refused['why']}")
                break
            time.sleep(0.025)
        raise BridgeError("Replacement did not confirm readiness. Check gateway status.")
