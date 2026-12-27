# SPDX-License-Identifier: 0BSD
"""Control two copy endpoints over pinned lease SSH and the user's outside SSH configuration."""

import contextlib
import io
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import compute_keys, compute_session
from .errors import BridgeError, ValidationError
from .msys_paths import in_git_bash
from .rendezvous import rdvlib

# Anonymous zip on Linux. The fd closes on exit, including SIGKILL. SSH stdin
# remains the control channel and never carries remote-to-remote file content.
BOOT = """import os,sys,tempfile
if not os.path.isdir('/proc/self/fd'): raise SystemExit('compute copy needs Linux on the other computer. Use scp for this one.')
f=tempfile.TemporaryFile()
b=sys.stdin.buffer
n=int(b.readline())
p=b.read(n)
if len(p)!=n: raise SystemExit(1)
f.write(p)
f.flush()
sys.path.insert(0,'/proc/self/fd/'+str(f.fileno()))
import copy_peer
copy_peer.main()"""


@dataclass
class Endpoint:
    kind: str
    path: str
    host: str = ""
    port: int | None = None


def windows_drive_present(letter):
    # The drive mask includes removable drives even when no media is mounted.
    import ctypes

    drives = ctypes.windll.kernel32.GetLogicalDrives()
    if not drives:
        raise ctypes.WinError()
    return bool(drives & (1 << (ord(letter.upper()) - ord("A"))))


def endpoint(value, manager=None):
    if value.startswith("ssh://"):
        authority, slash, raw_path = value[6:].partition("/")
        form = "Use ssh://[user@]host[:port]/path."
        try:
            u = urlsplit("ssh://" + authority)
        except ValueError:
            raise ValidationError(form) from None
        if (
            not u.hostname
            or not slash
            or u.password is not None
            or "?" in raw_path
            or "#" in raw_path
            or not re.fullmatch(r"(?:[\w.-]+@)?(?:[\w.-]+|\[[\da-fA-F:]+\])(?::\d+)?", authority, re.ASCII)
        ):
            raise ValidationError(form)
        host = (u.username + "@" if u.username else "") + u.hostname
        if host.startswith("-") or u.hostname.startswith("-"):
            raise ValidationError("Use an SSH host and user whose names do not start with a hyphen.")
        try:
            port = u.port
        except ValueError:
            raise ValidationError("Specify an SSH port between 1 and 65535.") from None
        if port == 0:
            raise ValidationError("Specify an SSH port between 1 and 65535.")
        return Endpoint("ssh", "/" + unquote(raw_path, errors="surrogateescape"), host, port)
    if os.name == "nt" and re.match(r"^[A-Za-z]:", value):
        if manager is not None and value[2:].startswith("/"):
            letter, path = value[0].lower(), value[2:]
            drive = windows_drive_present(letter)
            lease = letter in compute_session.guest_aliases(manager.records())
            if lease and not drive:
                return Endpoint("lease", path, letter + ".dbr")
            if lease or not drive:
                raise ValidationError(
                    f"Use {letter}.dbr:{path} for the lease. Use a drive path with backslashes for a local file."
                )
        return Endpoint("local", value)
    if m := re.fullmatch(r"([a-z0-9][a-z0-9.-]*):(.+)", value, re.S):
        return Endpoint("lease", m[2], m[1].removesuffix(".dbr") + ".dbr")
    return Endpoint("local", value)


def bundle(relay):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in ("copy_peer.py", "copy_files.py", "copy_windows.py"):
            archive.write(Path(__file__).with_name(name), name)
        if relay:
            from importlib.metadata import distribution

            import websockets

            base = Path(websockets.__file__).parent
            for path in base.rglob("*.py"):
                archive.write(path, str(path.relative_to(base.parent)))
            dist = distribution("websockets")
            for item in dist.files or ():
                if item.name == "LICENSE":
                    archive.write(dist.locate_file(item), "websockets/LICENSE")
    return result.getvalue()


@contextlib.contextmanager
def pairing(streams):
    store_hint = (
        "Remote-to-remote copy needs a configured rendezvous operator store. "
        "Stage the transfer on the PC with a local path. Use stock scp for an outside SSH host."
    )
    try:
        origin = rdvlib.base_url()
        if not origin.startswith("https://"):
            raise ValidationError(
                "Configure an HTTPS rendezvous origin, or stage the copy on the PC using a local path."
            )
        grant = rdvlib.mint(origin=origin, ttl_s=3600, max_clients=streams, max_legs=streams)
    except rdvlib.MissingOrigin as exc:
        raise ValueError(store_hint) from exc
    except KeyError as exc:
        if exc.args != ("mint_key",):
            raise
        raise ValueError(store_hint) from exc
    except rdvlib.MintLedgerError as exc:
        rdvlib.revoke(exc.minted["lease"], exc.minted["client_token"], origin=origin)
        raise

    def release():
        try:
            status, _ = rdvlib.revoke(grant["lease"], grant["client_token"], origin=origin)
        except Exception as exc:
            return f"Could not revoke copy pairing ({type(exc).__name__})"
        if status not in (200, 404, 410):
            return f"Could not revoke copy pairing (HTTP {status})"
        return None

    try:
        # Bind role tokens to the configured origin, including after an operator
        # update. The mint result supplies a handle, never a dial destination.
        lease = grant["lease"]
        if not re.fullmatch(r"[a-f0-9]{32}\.[a-z0-9]+\.[a-f0-9]{32}", lease):
            raise ValueError(
                "Invalid rendezvous lease handle. Ask the operator to check the pairing service or stage the copy on the PC."
            )
        base = "wss" + origin[5:] + "/v1/"
        yield {**grant, "urls": {"container": base + "c/" + lease, "client": base + "p/" + lease}}
    except BaseException as exc:
        if error := release():
            print(f"compute copy: {error}", file=sys.stderr)
            if isinstance(exc, TransferError):
                exc.retryable = False
        raise
    else:
        if error := release():
            raise OSError(f"Destination already published. {error}. Ask the rendezvous operator to check the pairing.")


def send(process, value):
    process.stdin.write(json.dumps(value).encode() + b"\n")
    process.stdin.flush()


def shutdown(process):
    with contextlib.suppress(OSError):
        process.stdin.close()
    try:
        process.wait(3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    process.stdout.close()


class TransferError(OSError):
    def __init__(self, reason, codes):
        super().__init__(reason)
        self.retryable = 75 in codes and all(code in (0, 75) for code in codes)


IDLE_TIMEOUT = 180


@contextlib.contextmanager
def progress_deadline(processes, stop=None, *, operation="Copy"):
    stopped = threading.Event()
    deadline = time.monotonic() + IDLE_TIMEOUT
    expired = False

    def progress():
        nonlocal deadline
        if stop is not None and stop.is_set():
            raise RuntimeError(STOPPED)
        if expired:
            raise TimeoutError(f"{operation} stopped making progress")
        deadline = time.monotonic() + IDLE_TIMEOUT

    def watch():
        nonlocal expired
        while True:
            delay = max(0, deadline - time.monotonic())
            if stopped.wait(min(delay, 0.1) if stop is not None else delay):
                return
            expired = time.monotonic() >= deadline
            if expired or (stop is not None and stop.is_set()):
                for process in processes.copy():
                    with contextlib.suppress(OSError):
                        process.kill()
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield progress
    finally:
        stopped.set()
        watcher.join()
        if stop is not None and stop.is_set() and any(p.returncode for p in processes):
            raise RuntimeError(STOPPED)
        if expired:
            raise TimeoutError(f"{operation} stopped making progress. Repeat the command to resume.")


def show_progress(last):
    print(
        f"\rcopy {last['bytes']}/{last['total']} bytes  {last['rate'] / 1e6:.1f} MB/s",
        end="",
        file=sys.stderr,
        flush=True,
    )


def transfer(ends, commands, forward, grant, streams, show=show_progress, stop=None):
    server = next(i for i, e in enumerate(ends) if e.kind == "lease")
    secret = secrets.token_hex(32)
    payload = bundle(grant is not None)
    with contextlib.ExitStack() as stack:
        processes = []
        progress = stack.enter_context(progress_deadline(processes, stop))
        for i, (end, argv) in enumerate(zip(ends, commands)):
            process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            stack.callback(shutdown, process)
            processes.append(process)
            progress()
            if end.kind != "local":
                process.stdin.write(str(len(payload)).encode() + b"\n" + payload)
            cfg = dict(
                path=end.path,
                source=i == 0,
                streams=streams,
                server=i == server,
                secret=secret,
                relay=grant is not None,
            )
            if grant:
                role = "container" if i == server else "client"
                cfg.update(url=grant["urls"][role], token=grant[role + "_token"])
            elif end.kind == "local":
                cfg.update(forward=forward, host=ends[server].host)
            send(process, cfg)
        ready = []
        for proc in processes:
            line = proc.stdout.readline()
            if not line:
                raise TransferError(
                    "Endpoint ended during setup. Check its SSH diagnostic, login and Python installation.",
                    [proc.wait()],
                )
            ready.append(json.loads(line))
            progress()
        for i, proc in enumerate(processes):
            send(proc, ready[1 - i])

        # A failed source closes the paired data streams. End its peer's control
        # input too, including when that peer is still waiting for a pairing.
        def monitor_source():
            if processes[0].wait():
                with contextlib.suppress(OSError):
                    processes[1].stdin.close()

        monitor = threading.Thread(target=monitor_source, daemon=True)
        monitor.start()
        last = None
        failure = None
        for line in processes[1].stdout:
            event = json.loads(line)
            if "error" in event:
                failure = event["error"]
                break
            last = event
            progress()
            show(last)
        if last and show is show_progress:
            print(file=sys.stderr)
        if (
            processes[1].wait()
            or failure is not None
            or last is None
            or last.pop("published", False) is not True
            or last["bytes"] != last["total"]
        ):
            # A source that refused a changed file closes its streams before SSH
            # has necessarily delivered its exit status. Preserve that refusal.
            with contextlib.suppress(subprocess.TimeoutExpired):
                processes[0].wait(3)
            raise TransferError(
                failure
                or "Receiver did not confirm publication. Check the endpoint diagnostic and destination, then repeat the copy.",
                [p.poll() for p in processes],
            )
        monitor.join()
        # The receiver published only what the source had confirmed. A connection that broke after that changes nothing.
        if processes[0].returncode not in (0, 75):
            raise OSError(
                "Receiver confirmed publication, but the source failed. Check the source diagnostic and verify the destination."
            )
        return last


SIDE_BY_SIDE = 4
STOPPED = "stopped at the keyboard"


@contextlib.contextmanager
def routes(manager):
    """What reaches the ends: `argv(end)` starts the program there, `forward` carries a local end into a lease."""
    with tempfile.TemporaryDirectory() as directory:
        conf = Path(directory) / "config"
        compute_session.write_ssh_names(manager.home, manager.records())
        conf.write_text(compute_session.ssh_config(manager.home), encoding="utf-8")
        ssh = compute_keys.binary("ssh")
        forward = [ssh, "-F", str(conf), "-T", "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3"]
        launch = shlex.join(["python3", "-IB", "-c", BOOT])
        options = [
            "BatchMode=yes",
            "StrictHostKeyChecking=yes",
            "ControlPath=none",
            "ControlMaster=no",
            "ClearAllForwardings=yes",
            "ForwardAgent=no",
            "ServerAliveInterval=20",
            "ServerAliveCountMax=3",
            "ConnectTimeout=30",
        ]

        def argv(end):
            if end.kind == "local":
                return [sys.executable, "-I", "-m", "dot_bridge.copy_peer"]
            if end.kind == "lease":
                return [*forward, end.host, launch]
            port = ["-p", str(end.port)] if end.port else []
            return [ssh, "-T", *(word for opt in options for word in ("-o", opt)), *port, end.host, launch]

        yield argv, forward


def one(ends, argv, forward, streams, show=show_progress, say=None, stop=None):
    """One verified copy: (result, 0), (None, 75) after the third break, or an exception."""
    say = say or (lambda text: print(f"compute copy: {text}", file=sys.stderr, flush=True))
    commands = [argv(end) for end in ends]
    remote_pair = all(e.kind != "local" for e in ends)
    for attempt in range(3):
        if stop is not None and stop.is_set():
            raise RuntimeError(STOPPED)
        try:
            with pairing(streams) if remote_pair else contextlib.nullcontext() as grant:
                return transfer(ends, commands, forward, grant, streams, show, stop=stop), 0
        except TransferError as exc:
            if not exc.retryable:
                raise
            if attempt == 2:
                say("connection lost; repeat the command to resume")
                return None, 75
            say("connection lost, reconnecting")
            if stop is None:
                time.sleep(1 + attempt)
            else:
                stop.wait(1 + attempt)


def command_text(words, *, powershell=None):
    if powershell is None:
        powershell = os.name == "nt" and not in_git_bash()
    if powershell:
        from .remote_mcp import _ps_quote

        return "& " + " ".join(map(_ps_quote, words))
    return shlex.join(words)


def retry_words(args, failed):
    first, *more = [r["destination"] for r in failed]
    words = ["dot_bridge"]
    for flag, attr in (("--profile", "profile"), ("--config", "cg_config"), ("--codex-home", "codex_home")):
        if value := getattr(args, attr, None):
            words.extend([flag, str(value)])
    if getattr(args, "allow_cross_profile", False):
        words.append("--allow-cross-profile")
    words.extend(["compute", "copy", args.source, first])
    for name in more:
        words.extend(["--to", name])
    if args.streams != 1:
        words.extend(["--streams", str(args.streams)])
    if args.as_json:
        words.append("--json")
    return words


def progress_line(state, columns):
    fields = []
    for name, row in state.items():
        if "exit_code" in row:
            status = "failed" if row["exit_code"] else "done"
        elif row.get("total"):
            status = f"{100 * row['bytes'] // row['total']}%"
        else:
            status = "checking" if row else "waiting"
        # A path can contain terminal escapes or line breaks. Keep its display on one row.
        fields.append(f"{ascii(name)[1:-1]} {status}")
    line = " | ".join(fields)
    if len(line) > columns:
        finished = sum("exit_code" in row for row in state.values())
        checked = sum(row.get("bytes", 0) for row in state.values())
        line = f"{finished}/{len(state)} finished, {checked} bytes verified"
    return line[:columns]


def several(args, pairs, argv, forward):
    """The same source to many places. Each copy ends alone, so one that fails stops nobody."""
    lock, stop = threading.RLock(), threading.Event()
    state = {name: {} for name, _ in pairs}
    terminal = sys.stderr.isatty()
    last_width = 0

    def draw():
        nonlocal last_width
        if terminal:
            try:
                columns = os.get_terminal_size(sys.stderr.fileno()).columns
            except OSError:
                columns = 80
            width = max(1, columns - 1)
            line = progress_line(state, width)
            print("\r" + line.ljust(min(last_width, width)), end="", file=sys.stderr, flush=True)
            last_width = len(line)

    def tell(text):
        nonlocal last_width
        with lock:
            if last_width:
                print("\r" + " " * last_width + "\r", end="", file=sys.stderr)
                last_width = 0
            print(f"compute copy: {text}", file=sys.stderr, flush=True)

    def run(item):
        name, ends = item

        def show(last):
            if stop.is_set():  # Each copy ends at its next sign of life. What it has stays for a repeat.
                raise RuntimeError(STOPPED)
            with lock:
                state[name] = last
                draw()

        try:
            found, code = one(ends, argv, forward, args.streams, show, lambda text: tell(f"{name}: {text}"), stop)
            result = {**found, "exit_code": 0} if found else {"exit_code": code, "reason": "connection_lost"}
        except (BridgeError, ValueError, OSError, RuntimeError) as exc:
            result = {"exit_code": 1, "reason": rdvlib.redact(str(exc))}
        with lock:
            state[name] = {"destination": name, **result}
            left = sum("exit_code" not in s for s in state.values())
            tell(f"{name}: {'complete' if not result['exit_code'] else 'FAILED: ' + result['reason']}. {left} to go.")
            if left:
                draw()
        return state[name]

    draw()
    with ThreadPoolExecutor(max_workers=SIDE_BY_SIDE) as pool:
        try:
            futures = [pool.submit(run, pair) for pair in pairs]
            while wait(futures, timeout=0.3).not_done:  # Without a limit Windows would not hear Ctrl-C here.
                pass
        except KeyboardInterrupt:
            stop.set()
            pool.shutdown(wait=True, cancel_futures=True)
            results = [
                row if "exit_code" in row else {"destination": name, "exit_code": 130, "reason": STOPPED}
                for name, row in state.items()
            ]
        else:
            results = [future.result() for future in futures]
    failed = [r for r in results if r["exit_code"]]
    if failed:
        words = retry_words(args, failed)
        powershell = os.name == "nt" and not in_git_bash()
        if any(not re.fullmatch(r"[A-Za-z0-9_./:=+-]+", word) for word in words):
            other = "sh" if powershell else "PowerShell"
            tell(f"For {other}: {command_text(words, powershell=not powershell)}")
        tell(
            f"{len(results) - len(failed)} of {len(results)} are complete. For the rest: {command_text(words, powershell=powershell)}"
        )
    code = 0 if not failed else 75 if all(r["exit_code"] == 75 for r in failed) else 1
    return ({"source": args.source, "receivers": results} if args.as_json else None), 130 if stop.is_set() else code


def command(manager, args):
    try:
        places = [args.destination, *(getattr(args, "copy_to", None) or ())]
        if len(set(places)) != len(places):
            raise ValidationError("Name each destination once.")
        source = endpoint(args.source, manager)
        pairs = [(place, [source, endpoint(place, manager)]) for place in places]
        for _, ends in pairs:
            if any(not e.path or "\x00" in e.path for e in ends):
                raise ValidationError("Specify a nonempty path without NUL at each endpoint. Remove %00 from SSH URLs.")
            if not any(e.kind == "lease" for e in ends):
                hint = ""
                if os.name == "nt":
                    spellings = [
                        f"{end.path[0].lower()}.dbr:{end.path[2:]}"
                        for end in ends
                        if end.kind == "local" and re.match(r"^[A-Za-z]:/", end.path)
                    ]
                    if spellings:
                        hint = " To name the lease, use " + " or ".join(spellings) + "."
                raise ValidationError("Specify a lease as at least one endpoint." + hint)
        with routes(manager) as (argv, forward):
            if len(pairs) > 1:
                return several(args, pairs, argv, forward)
            result, code = one(pairs[0][1], argv, forward, args.streams)
            return (result if args.as_json else None), code
    except KeyboardInterrupt:
        return None, 130
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"compute copy: {rdvlib.redact(str(exc))}", file=sys.stderr)
        return None, 1
