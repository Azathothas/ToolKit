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
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import compute_keys, compute_session
from .errors import ValidationError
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


def endpoint(value):
    if value.startswith("ssh://"):
        authority, slash, raw_path = value[6:].partition("/")
        u = urlsplit("ssh://" + authority)
        if (
            not u.hostname
            or not slash
            or u.password is not None
            or "?" in raw_path
            or "#" in raw_path
            or not re.fullmatch(r"(?:[\w.-]+@)?(?:[\w.-]+|\[[\da-fA-F:]+\])(?::\d+)?", authority, re.ASCII)
        ):
            raise ValidationError("Use ssh://[user@]host[:port]/path.")
        host = (u.username + "@" if u.username else "") + u.hostname
        if host.startswith("-") or u.hostname.startswith("-"):
            raise ValidationError("Invalid SSH host.")
        if u.port == 0:
            raise ValidationError("Specify an SSH port between 1 and 65535.")
        return Endpoint("ssh", "/" + unquote(raw_path, errors="surrogateescape"), host, u.port)
    if not (os.name == "nt" and re.match(r"^[A-Za-z]:", value)) and (
        m := re.fullmatch(r"([a-z0-9][a-z0-9.-]*):(.+)", value, re.S)
    ):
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
            raise ValidationError("Copy requires an HTTPS rendezvous origin.")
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
            raise ValueError("Invalid rendezvous lease handle")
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
            raise OSError(f"Destination already published. {error}")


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
def progress_deadline(processes):
    stopped = threading.Event()
    deadline = time.monotonic() + IDLE_TIMEOUT
    expired = False

    def progress():
        nonlocal deadline
        if expired:
            raise TimeoutError("Copy stopped making progress")
        deadline = time.monotonic() + IDLE_TIMEOUT

    def watch():
        nonlocal expired
        while not stopped.wait(max(0, deadline - time.monotonic())):
            if time.monotonic() >= deadline:
                expired = True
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
        if expired:
            raise TimeoutError("Copy stopped making progress. Repeat the command to resume.")


def transfer(ends, commands, forward, grant, streams):
    server = next(i for i, e in enumerate(ends) if e.kind == "lease")
    secret = secrets.token_hex(32)
    payload = bundle(grant is not None)
    with contextlib.ExitStack() as stack:
        processes = []
        progress = stack.enter_context(progress_deadline(processes))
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
                raise TransferError("Endpoint ended during setup", [proc.wait()])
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
        for line in processes[1].stdout:
            last = json.loads(line)
            progress()
            print(
                f"\rcopy {last['bytes']}/{last['total']} bytes  {last['rate'] / 1e6:.1f} MB/s",
                end="",
                file=sys.stderr,
                flush=True,
            )
        if last:
            print(file=sys.stderr)
        if (
            processes[1].wait()
            or last is None
            or last.pop("published", False) is not True
            or last["bytes"] != last["total"]
        ):
            # A source that refused a changed file closes its streams before SSH
            # has necessarily delivered its exit status. Preserve that refusal.
            with contextlib.suppress(subprocess.TimeoutExpired):
                processes[0].wait(3)
            raise TransferError("Receiver did not confirm publication", [p.poll() for p in processes])
        monitor.join()
        # The receiver published only what the source had confirmed. A connection that broke after that changes nothing.
        if processes[0].returncode not in (0, 75):
            raise OSError("Source failed")
        return last


def command(manager, args):
    try:
        ends = [endpoint(value) for value in (args.source, args.destination)]
        if any(not e.path or "\x00" in e.path for e in ends):
            raise ValidationError("Specify a nonempty path at each endpoint.")
        if not any(e.kind == "lease" for e in ends):
            raise ValidationError("Specify a lease as at least one endpoint.")
        with tempfile.TemporaryDirectory() as directory:
            conf = Path(directory) / "config"
            compute_session.write_ssh_names(manager.home, manager.records())
            conf.write_text(compute_session.ssh_config(manager.home), encoding="utf-8")
            ssh = compute_keys.binary("ssh")
            forward = [ssh, "-F", str(conf), "-T", "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3"]
            launch = shlex.join(["python3", "-IB", "-c", BOOT])
            commands = []
            for e in ends:
                if e.kind == "local":
                    commands.append([sys.executable, "-I", "-m", "dot_bridge.copy_peer"])
                elif e.kind == "lease":
                    commands.append([*forward, e.host, launch])
                else:
                    port = ["-p", str(e.port)] if e.port else []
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
                    commands.append(
                        [ssh, "-T", *(word for opt in options for word in ("-o", opt)), *port, e.host, launch]
                    )
            remote_pair = all(e.kind != "local" for e in ends)
            for attempt in range(3):
                try:
                    with pairing(args.streams) if remote_pair else contextlib.nullcontext() as grant:
                        result = transfer(ends, commands, forward, grant, args.streams)
                    return (result if args.as_json else None), 0
                except TransferError as exc:
                    if not exc.retryable:
                        raise
                    if attempt == 2:
                        print("compute copy: connection lost; repeat the command to resume", file=sys.stderr)
                        return None, 75
                    print("compute copy: connection lost, reconnecting", file=sys.stderr, flush=True)
                    time.sleep(1 + attempt)
    except KeyboardInterrupt:
        return None, 130
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"compute copy: {rdvlib.redact(str(exc))}", file=sys.stderr)
        return None, 1
