# SPDX-License-Identifier: 0BSD
"""Control two copy endpoints over pinned lease SSH and the user's outside SSH configuration."""

import contextlib
import errno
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
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .windows_console import BACKGROUND
from . import ssh_family
from . import compute_keys, compute_session
from .compute_errors import printable, said
from .errors import BridgeError, ValidationError
from .msys_paths import windows_line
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


RELAY, RENDEZVOUS, PC = "relay", "rendezvous", "pc"
WAYS = {
    RELAY: "over the public relay of podnet, because both ends are other machines. No file data passes this PC.",
    RENDEZVOUS: "over the rendezvous Worker. No file data passes this PC.",
    PC: "through this PC, which carries each byte twice. This is the slow way.",
}
PC_STREAMS = 2  # More would take the line of this PC from the sessions beside the copy.
_pc_turn = threading.BoundedSemaphore(PC_STREAMS)
UNREACHED = 69
NEW_DISK = 79  # As for every compute command.


@dataclass
class Endpoint:
    kind: str
    path: str
    host: str = ""
    port: int | None = None
    missing: bool = field(default=False, compare=False, init=False)
    replacement: str = field(default="", compare=False)
    copy: str = field(default="", compare=False)  # The same in all tries of one copy.
    state_directory: str | None = field(default=None, compare=False)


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
            lease = letter in compute_session.guest_aliases(manager.records(alias=letter))
            if lease and not drive:
                return Endpoint("lease", path, letter + ".dbr")
            if lease or not drive:
                raise ValidationError(
                    f"Use {letter}.dbr:{path} for the lease. Use a drive path with backslashes for a local file."
                )
        return Endpoint("local", value)
    m = re.fullmatch(r"([a-z0-9][a-z0-9.-]*):(.+)", value, re.S)
    if m and is_lease(m[1], manager):
        return Endpoint("lease", m[2], m[1].removesuffix(".dbr") + ".dbr")
    if manager is not None and (m := re.fullmatch(r"((?:\w[\w.-]*@)?\w[\w.-]*):(.+)", value, re.S | re.A)):
        if m[1].endswith(".dbr") and "@" not in m[1]:
            return Endpoint("lease", m[2], m[1])
        return Endpoint("ssh", m[2], m[1])
    return Endpoint("local", value)


def is_lease(name, manager):
    """Any other name is one of the user's SSH configuration."""
    if manager is None or name.endswith(".dbr"):
        return True
    if re.fullmatch(r"env-[a-f0-9]{32}", name) or compute_session.GUEST_NAME.fullmatch(name):
        return True
    return name in compute_session.guest_aliases(manager.records(alias=name))


def bundle(way):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in (
            "copy_peer.py",
            "copy_files.py",
            "copy_policy.py",
            "copy_space.py",
            "copy_windows.py",
            "relay_copy.py",
            "ssh_family.py",
            "ssh_guard.py",
            "ssh_keeper.py",
        ):
            archive.write(Path(__file__).with_name(name), name)
        if way == RENDEZVOUS:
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
        ssh_family.stop(process)
        process.wait()
    process.stdout.close()


class TransferError(OSError):
    """`moved`: file data has arrived. `worked`: both ends have answered in this try, so their names and logins are
    right. A lost SSH connection (255) is then a break, and no refused login. The code None is an end that still runs.
    It has refused nothing."""

    def __init__(self, reason, codes, moved=False, worked=False, *, unreached=False):
        super().__init__(reason)
        self.moved = moved
        self.worked = worked or moved
        self.cut = all(code is None or code < 0 or code in (0, UNREACHED, 75, 255) for code in codes) and any(codes)
        self.away = codes == [255]  # Only SSH said something. It did not reach the machine, or was not let in.
        # Only the peer's setup refusal proves the relay carried no file data. The same process exit can follow a cut.
        self.unreached = unreached and not moved and self.cut
        self.retryable = not self.unreached and (
            (75 in codes and all(code in (None, 0, 75) for code in codes)) or (self.worked and self.cut)
        )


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
                        ssh_family.stop(process)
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


def way_of(grant):
    """What a transfer goes over: None is the SSH connection from this PC to the one other machine."""
    return grant and grant.get("via") or (None if grant is None else RENDEZVOUS)


def heard(process, progress):
    """The next word of an end while it gets ready. The login of a machine can print lines of its own before it."""
    while line := process.stdout.readline():
        progress()
        try:
            word = json.loads(line)
        except ValueError:
            continue
        if isinstance(word, dict) and "busy" not in word:
            return word
    return None


def reason_of(word, end):
    """What an end said. A problem with its files is one of that machine, so the machine is named."""
    return f"{end.host}: {word['error']}" if word.get("exit") == 1 and end.host else word["error"]


def no_start(end):
    text = "Endpoint ended during setup. "
    if end.missing:
        return text + compute_session.missing_lease_text(end.host.removesuffix(".dbr"))
    if end.kind == "local":
        return f"This PC: {text}Read the lines above and repeat the copy."
    if end.kind == "ssh":
        text += f"{end.host} is not a lease of this profile, so SSH looked for it with your own configuration. "
    return (
        f"{end.host}: {text}Read the line of SSH above. The copy needs a login without a question, a known "
        "host key and Python 3.10 or later there."
    )


def transfer(ends, commands, forward, grant, streams, show=show_progress, stop=None):
    """One try. A copy that was under way and fell silent is a break like any other."""
    seen = {}
    try:
        return exchange(ends, commands, forward, grant, streams, show, stop, seen)
    except TimeoutError as exc:
        if not seen.get("ready"):
            raise
        raise TransferError(str(exc), [75], moved=bool(seen.get("sent")), worked=True) from exc


def refused_copy(code):
    """Signals, a broken stream and a lost SSH session cannot revoke a publication receipt."""
    return code > 0 and code not in (75, 255)


def exchange(ends, commands, forward, grant, streams, show, stop, seen):
    way = way_of(grant)
    remote = [i for i, e in enumerate(ends) if e.kind != "local"]
    server = 0 if way == RELAY else next((i for i, e in enumerate(ends) if e.kind == "lease"), remote[0])
    secret = secrets.token_hex(32)
    payload = bundle(way)
    with contextlib.ExitStack() as stack:
        processes = []
        progress = stack.enter_context(progress_deadline(processes, stop))
        # Both logins first. SSH reads its input only after the login, and the program for the machine is larger than a
        # pipe of Windows, so writing it to the first one would hold back the second login until the first is through.
        for argv in commands:
            # A directly launched Python peer owns its own cleanup. If its keeper
            # dies, the worker must still release the relay pair. Only SSH and
            # its proxies belong to the transport process group.
            peer = argv[0] == sys.executable and argv[-1] in (BOOT, "dot_bridge.copy_peer")
            launch = subprocess.Popen if peer else ssh_family.open_ssh
            process = stack.enter_context(launch(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, **BACKGROUND))
            stack.callback(shutdown, process)
            processes.append(process)
            progress()
        for i, (end, process) in enumerate(zip(ends, processes)):
            cfg = dict(
                path=end.path,
                home=end.kind != "local",
                source=i == 0,
                streams=streams,
                server=i == server or way == PC,
                secret=secret,
                relay=way == RENDEZVOUS,
                copy=end.copy if end.kind != "local" else "",
            )
            if end.replacement:
                cfg["replacement"] = end.replacement
            if way == RENDEZVOUS:
                role = "container" if i == server else "client"
                cfg.update(url=grant["urls"][role], token=grant[role + "_token"])
            elif way == RELAY:
                cfg.update(podnet=grant["podnet"])
            elif end.kind == "local":
                if i == 0 and end.state_directory:
                    cfg["state_directory"] = end.state_directory
                cfg.update(forward=reach(ends[server], forward), host=ends[server].host)
            with contextlib.suppress(OSError):  # An end that is gone already has its reason, and it is read below.
                if end.kind != "local":
                    process.stdin.write(str(len(payload)).encode() + b"\n" + payload)
                send(process, cfg)
            progress()  # A stop meanwhile ends it here.
        ready = []
        for end, proc in zip(ends, processes):
            word = heard(proc, progress)
            if word is None:
                if end.missing:
                    raise compute_session.missing_lease(end.host.removesuffix(".dbr"))
                raise TransferError(no_start(end), [proc.wait()])
            if "error" in word:
                raise TransferError(reason_of(word, end), [word["exit"]], unreached=word["exit"] == UNREACHED)
            ready.append(word)
        seen["ready"] = True
        for i, proc in enumerate(processes):
            try:
                send(proc, ready[1 - i])
            except OSError:  # Windows says EINVAL, not EPIPE, for a pipe whose reader ended.
                # The peer may already have reported the reason on its output.
                while (word := heard(proc, progress)) is not None:
                    if "error" in word:
                        raise TransferError(
                            reason_of(word, ends[i]), [word["exit"]], worked=True, unreached=word["exit"] == UNREACHED
                        ) from None
                raise TransferError(
                    "The endpoint closed its control pipe before the copy started. Repeat the copy.",
                    [proc.wait()],
                    worked=True,
                ) from None
        if way == PC:
            stack.enter_context(carried(ends, forward, ready, streams, secret, processes))

        # A failed source closes the paired data streams. End its peer's control
        # input too, including when that peer is still waiting for a pairing.
        refused = []

        def monitor_source():
            with contextlib.suppress(OSError, ValueError):
                for line in processes[0].stdout:
                    word = json.loads(line)
                    if "error" in word:
                        refused.append(word)
            if processes[0].wait():
                with contextlib.suppress(OSError):
                    processes[1].stdin.close()

        monitor = threading.Thread(target=monitor_source, daemon=True)
        monitor.start()
        last = failure = opened = None
        for line in processes[1].stdout:
            event = json.loads(line)
            if "error" in event:
                failure = event
                break
            progress()
            if "notice" in event:
                print(f"compute copy: {event['notice']}", file=sys.stderr, flush=True)
                continue
            if "open" in event:
                opened = event
                continue
            last = event
            seen["sent"] = last.get("sent")
            show(last)
        if last and show is show_progress:
            print(file=sys.stderr)
        if (
            failure is not None
            or refused_copy(processes[1].wait())
            or last is None
            or last.pop("published", False) is not True
            or last["bytes"] != last["total"]
        ):
            # A source that refused a changed file closes its streams before SSH
            # has necessarily delivered its exit status. Preserve that refusal.
            monitor.join(3)
            codes = [refused[0]["exit"] if refused else processes[0].poll()]
            codes.append(failure["exit"] if failure and "exit" in failure else processes[1].poll())
            # What broke at the source is the cause. The target only sees that its streams end.
            at_source = refused and (refused[0]["exit"] != 75 or not failure)
            first = refused[0] if at_source else failure
            raise TransferError(
                reason_of(first, ends[0 if at_source else 1])
                if first
                else "Receiver did not confirm publication. Check the endpoint diagnostic and destination, then repeat the copy.",
                codes,
                moved=bool(last and last.get("sent")),
                worked=True,
                unreached=not opened and first is not None and first.get("exit") == UNREACHED,
            )
        monitor.join()
        # The receiver published only what the source had confirmed. A connection that broke after that changes nothing.
        if refused_copy(processes[0].returncode) or any(refused_copy(word["exit"]) for word in refused):
            raise OSError(
                "Receiver confirmed publication, but the source failed. Check the source diagnostic and verify the destination."
            )
        if processes[0].returncode or processes[1].returncode:
            end = "source" if processes[0].returncode else "receiver"
            last["endpoint_warning"] = (
                f"The {end} ended unexpectedly. The receiver confirmed publication. No repeat is needed."
            )
        if source_path := ready[0].get("manifest", {}).get("source_path"):
            last["source_path"] = printable(said(source_path))
        if "destination_path" in last:
            last["destination_path"] = printable(said(last["destination_path"]))
        denied = last.pop("omitted_links", [])
        for key in ("omitted_links", "omitted_state"):
            if omitted := ready[0].get("manifest", {}).get(key):
                last[key] = [said(path) for path in omitted]
        if ready[0].get("manifest", {}).get("state_unreadable"):
            last["state_unreadable"] = True
        if denied:
            # Keep destination privilege failures distinct from unresolved source links.
            last["links_requiring_privilege"] = [said(path) for path in denied]
            last.setdefault("omitted_links", []).extend(last["links_requiring_privilege"])
        if opened:
            last.update(streams=opened["open"], pairs=opened["pairs"])
            last["relay"] = urlsplit(ready[0]["pairs"][0].get("relay") or "").hostname  # podnet says which one it took.
        return last


def reach(end, forward):
    return forward if end.kind == "lease" else outside(end)


@contextlib.contextmanager
def carried(ends, forward, ready, streams, secret, processes):
    """This PC as the way: one SSH forwarding to each end for each stream, and it hands on what they say."""
    hello = len(secret).to_bytes(4, "big") + secret.encode()

    def pump(source, sink):
        with contextlib.suppress(OSError, ValueError):
            while data := source.stdout.read1(256 << 10):
                sink.stdin.write(data)
                sink.stdin.flush()
        with contextlib.suppress(OSError, ValueError):
            sink.stdin.close()

    with contextlib.ExitStack() as stack:
        for _ in range(streams):
            both = []
            for end, word in zip(ends, ready):
                argv = [*reach(end, forward), "-W", f"127.0.0.1:{word['port']}", end.host]
                process = stack.enter_context(ssh_family.open_ssh(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE))
                stack.callback(shutdown, process)
                processes.append(process)
                both.append(process)
            for process in both:
                with contextlib.suppress(OSError):
                    process.stdin.write(hello)
                    process.stdin.flush()
            for process in both:
                if process.stdout.read(9) != b"\0\0\0\x05ready":
                    raise TransferError("SSH could not forward a connection to one of the machines.", [process.poll()])
            for source, sink in (both, both[::-1]):
                threading.Thread(target=pump, args=(source, sink), daemon=True).start()
        yield


SIDE_BY_SIDE = 4
AWAY_S = 120  # So long does a copy that was under way wait for the line of this PC.
STOPPED = "stopped at the keyboard"


@contextlib.contextmanager
def routes(manager, *, replacement_copy=None):
    """What reaches the ends: `argv(end)` starts the program there, `forward` carries a local end into a lease."""
    with tempfile.TemporaryDirectory() as directory:
        conf = Path(directory) / "config"
        compute_session.write_ssh_names(manager.home, manager.records)
        options = {"replacement_copy": replacement_copy} if replacement_copy else {}
        conf.write_text(compute_session.ssh_config(manager.home, **options), encoding="utf-8")
        ssh = compute_keys.binary("ssh")
        forward = [ssh, "-F", str(conf), "-T", "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3"]
        launch = shlex.join(["python3", "-IB", "-c", BOOT])

        def argv(end):
            if end.kind == "local":
                return [sys.executable, "-I", "-m", "dot_bridge.copy_peer"]
            if end.kind == "lease":
                end.missing = same_disk(manager, end.host) is False
            return [*reach(end, forward), end.host, launch]

        yield argv, forward


def same_disk(manager, host):
    """Before each start and before each reconnection: on an empty disk nothing is there that a copy could go on with."""
    try:
        row = manager.record(compute_session.resolve_handle(manager, host))
    except BridgeError as exc:
        return False if exc.code == compute_session.NO_ACTIVE_RECORD else None
    compute_session.require_same_disk((row or {}).get("compute") or {})
    return row is not None


def outside(end):
    """OpenSSH for a machine that is not a lease, with the user's own configuration."""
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
    port = ["-p", str(end.port)] if end.port else []
    return [compute_keys.binary("ssh"), "-T", *(word for opt in options for word in ("-o", opt)), *port]


def over_relay():
    from .compute_group import podnet

    return contextlib.nullcontext({"via": RELAY, "podnet": podnet()})


@contextlib.contextmanager
def over_pc():
    with _pc_turn:
        yield {"via": PC}


def copy_error(exc):
    return rdvlib.redact(said(exc))


def one(ends, argv, forward, streams, show=show_progress, say=None, stop=None, via=None, *, manager=None):
    from .compute_writers import activity

    ends = list(ends)
    with contextlib.ExitStack() as active:
        held = set()
        for index, end in enumerate(ends):
            if manager is None or end.kind != "lease":
                continue
            try:
                worker = compute_session.resolve_handle(manager, end.host)
            except BridgeError as exc:
                if exc.code != compute_session.NO_ACTIVE_RECORD:
                    raise
                continue  # A configured SSH route can own a name outside this profile.
            if worker not in held:
                active.enter_context(activity(manager, worker, "copy"))
                held.add(worker)
            replacement = end.replacement
            if index == 0 and end.path.endswith("/left.tar"):
                member = (manager.record(worker) or {}).get("compute") or {}
                ident = (member.get("replacement_old") or {}).get("id")
                if ident and end.path.endswith(f"/.cache/dot-bridge/replace-{ident}/left.tar"):
                    replacement = ident
            ends[index] = replace(end, host=worker + ".dbr", replacement=replacement)
        result, code = _one(ends, argv, forward, streams, show, say, stop, via)
        source, destination = ends
        worker = source.host.removesuffix(".dbr")
        if (
            not code
            and not source.replacement
            and source.kind == "lease"
            and worker in held
            and source.host != destination.host
            and result
        ):
            try:
                remember_copy(manager, worker, destination, result)
            except (OSError, BridgeError) as exc:
                result["receipt_warning"] = f"Copy verified, but its location could not be recorded: {copy_error(exc)}"
                (say or (lambda msg: print(msg, file=sys.stderr)))(result["receipt_warning"])
        return result, code


def remember_copy(manager, worker, destination, result):
    from .compute_draft import state

    if not result.get("source_path") or not result.get("destination_path"):
        return
    place = result["destination_path"]
    if destination.kind == "ssh" and destination.port:
        place = f"ssh://{destination.host}:{destination.port}{place}"
    elif destination.host:
        place = f"{destination.host}:{place}"
    receipt = {"source": printable(said(result["source_path"])), "destination": printable(said(place))}
    with state(manager, worker):
        row = manager.record(worker)
        member = row["compute"]
        history = [entry for entry in member.get("verified_copies", []) if entry != receipt]
        member["verified_copies"] = [*history[-63:], receipt]
        manager._store(worker, row)


def _one(ends, argv, forward, streams, show, say, stop, via):
    """One verified copy: (result, 0), (None, 75) after the third break without progress, or an exception."""
    say = say or (lambda text: print(f"compute copy: {text}", file=sys.stderr, flush=True))
    began = time.monotonic()
    if all(e.kind != "local" for e in ends):
        ways = [via] if via else [RELAY, RENDEZVOUS]
    else:
        ways = [None]
    why = ""
    for way in ways:
        if way:
            say(WAYS[way])
        try:
            result, code = attempts(way, ends, argv, forward, streams, show, say, stop)
        except TransferError as exc:
            if not exc.unreached or way == ways[-1]:
                raise OSError(f"{exc} Before that: {why}") if why else exc
            why = copy_error(exc).rstrip(".") + "."
            say(f"the relay did not work before a byte had moved: {why} It takes the next way.")
        except (BridgeError, ValueError, OSError) as exc:
            if not why:
                raise
            raise OSError(f"{why} The next way did not work either: {exc} --via pc copies through this PC.") from exc
        else:
            if result:
                result.update({"via": way or "ssh", "seconds": round(time.monotonic() - began, 1)})
            return result, code


def attempts(way, ends, argv, forward, streams, show, say, stop):
    if way != RELAY:
        streams = streams or 1
    if way == PC and streams > PC_STREAMS:
        say(f"{PC_STREAMS} streams instead of {streams}: more would hold up the sessions of this PC.")
        streams = PC_STREAMS
    breaks = interruptions = 0
    worked, away, told_away = False, None, False
    name = secrets.token_hex(16)
    ends = [replace(end, copy=name) for end in ends]
    while True:
        if stop is not None and stop.is_set():
            raise RuntimeError(STOPPED)
        opening = {RELAY: over_relay, PC: over_pc, RENDEZVOUS: lambda: pairing(streams), None: contextlib.nullcontext}
        commands = [argv(end) for end in ends]
        opened = False
        try:
            with opening[way]() as grant:
                opened = True
                result = transfer(ends, commands, forward, grant, streams, show, stop=stop)
                if warning := result.get("endpoint_warning"):
                    say(warning)
                if interruptions:
                    result["interruptions"] = interruptions
                return result, 0
        except TransferError as exc:
            if worked and exc.away:
                # Both logins have worked in this copy, so the line is away and the name is right.
                away = away or time.monotonic()
                if time.monotonic() - away < AWAY_S:
                    if not told_away:
                        say("a machine cannot be reached now; trying again for two minutes")
                    told_away = True
                    pause(5, stop)
                    continue
                say("connection lost; repeat the command to resume")
                return None, 75
            if not exc.retryable:
                raise
            worked, away, told_away = worked or exc.worked, None, False
            interruptions += 1
            breaks = 1 if exc.moved else breaks + 1
            if breaks == 3:
                say("connection lost; repeat the command to resume")
                return None, 75
            say("connection lost, reconnecting")
            pause(breaks, stop)
        except OSError:
            if not opened:
                missing = next((end for end in ends if end.missing), None)
                if missing:
                    raise compute_session.missing_lease(missing.host.removesuffix(".dbr")) from None
            raise


def pause(seconds, stop):
    if stop is None:
        time.sleep(seconds)
    else:
        stop.wait(seconds)


def copy_status(result):
    if result.get("omitted_links") or result.get("omitted_state"):
        return "verified with omissions"
    return "complete"


def omission_warning(results):
    total = 0
    examples = []
    for result in results:
        for key in ("omitted_state", "omitted_links"):
            paths = result.get(key, ())
            total += len(paths)
            where = f" at {result['destination']!r}" if "destination" in result else ""
            examples.extend(repr(path) + where for path in paths[: 3 - len(examples)])
    if total:
        noun = "entry" if total == 1 else "entries"
        return f"Warning, {total} {noun} omitted, including " + ", ".join(examples) + "."
    return ""


def told_end(result):
    """`300.0 MB in 14.2 s, 21.1 MB/s over the relay with 10 connections`"""
    if "seconds" not in result:
        return ""
    size, seconds = result["bytes"] / 1e6, result["seconds"]
    text = f"{size:.1f} MB in {seconds:.1f} s, {size / max(seconds, 0.1):.1f} MB/s"
    text += {RELAY: " over the relay", RENDEZVOUS: " over rendezvous", PC: " through this PC"}.get(result["via"], "")
    if result.get("relay"):
        text += " " + result["relay"]
    if result.get("pairs"):
        text += f" with {result['streams']} connections in {result['pairs']} pairs"
    if count := result.get("interruptions"):
        text += f". It went on after {count} interruption{'s' * (count > 1)}"
    elif result.get("sent", result["bytes"]) < result["bytes"]:
        text += f". {result['sent'] / 1e6:.1f} MB had to be sent"
    text += ". SHA-256 is equal at both ends."
    if count := result.get("expanded_sparse_files"):
        text += f"\nSparse files stored at full size: {count}. This destination cannot store holes."
    for path in result.get("omitted_state", []):
        text += f"\nMachine state omitted: {path!r}."
    if result.get("state_unreadable"):
        text += "\nCould not check all machine state. Unverified hard links were omitted. Restore access and repeat the copy."
    denied = set(result.get("links_requiring_privilege", []))
    for path in result.get("omitted_links", []):
        reason = "Windows denied link creation" if path in denied else "target outside the copied entries"
        text += f"\nLink omitted: {path!r} ({reason})."
    if denied:
        text += "\nEnable Developer Mode on the destination and repeat the copy to create these links."
    if count := result.get("extra_files"):
        noun = "file there is" if count == 1 else "files there are"
        text += f"\n{count} {noun} not in the source."
    elif error := result.get("extra_files_error"):
        text += f"\n{error}"
    return text


def command_text(words, *, powershell=None):
    if powershell is None and os.name == "nt" and (line := windows_line(words)):
        return line
    if os.name == "nt" if powershell is None else powershell:
        from .remote_mcp import _ps_quote

        return "& " + " ".join(map(_ps_quote, words))
    return shlex.join(words)


def retry_words(args, failed, pairs):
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
    if args.streams:
        words.extend(["--streams", str(args.streams)])
    pending = {r["destination"] for r in failed}
    if args.via and any(name in pending and ends[1].kind != "local" for name, ends in pairs):
        words.extend(["--via", args.via])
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


def several(args, pairs, argv, forward, manager=None):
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
            found, code = one(
                ends,
                argv,
                forward,
                args.streams,
                show,
                lambda text: tell(f"{name}: {text}"),
                stop,
                args.via,
                manager=manager,
            )
            result = {**found, "exit_code": 0} if found else {"exit_code": code, "reason": "connection_lost"}
        except (BridgeError, ValueError, OSError, RuntimeError) as exc:
            new = isinstance(exc, compute_session.NewDisk)
            result = {"exit_code": NEW_DISK if new else 1, "reason": copy_error(exc)}
            if result["reason"] == STOPPED:
                result["code"] = "interrupted"
        with lock:
            state[name] = {"destination": name, **result}
            left = sum("exit_code" not in s for s in state.values())
            end = "FAILED: " + result["reason"] if result["exit_code"] else copy_status(result)
            tell(" ".join(filter(None, (f"{name}: {end}.", told_end(result), f"{left} to go."))))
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
                row
                if "exit_code" in row
                else {"destination": name, "exit_code": 130, "reason": STOPPED, "code": "interrupted"}
                for name, row in state.items()
            ]
        else:
            results = [future.result() for future in futures]
    failed = [r for r in results if r["exit_code"]]
    if failed:
        words = retry_words(args, failed, pairs)
        powershell = os.name == "nt"
        alike = powershell and windows_line(words)
        if not alike and any(not re.fullmatch(r"[A-Za-z0-9_./:=+-]+", word) for word in words):
            other = "sh" if powershell else "PowerShell"
            tell(f"For {other}: {command_text(words, powershell=not powershell)}")
        status = "complete" if all(copy_status(r) == "complete" for r in results) else "verified, some with omissions"
        tell(f"{len(results) - len(failed)} of {len(results)} are {status}. For the rest: {command_text(words)}")
    if warning := omission_warning(results):
        tell(warning)
    codes = {r["exit_code"] for r in failed}
    code = 0 if not failed else codes.pop() if len(codes) == 1 else 1
    return ({"source": args.source, "receivers": results} if args.as_json else None), 130 if stop.is_set() else code


def command(manager, args):
    pairs = []
    try:
        places = [args.destination, *(getattr(args, "copy_to", None) or ())]
        if len(set(places)) != len(places):
            raise ValidationError("Name each destination once.")
        source = endpoint(args.source, manager)
        if manager is not None and source.kind == "local":
            source.state_directory = str(manager.home / ".dot_bridge")
        pairs = [(place, [source, endpoint(place, manager)]) for place in places]
        for _, ends in pairs:
            if any(not e.path or "\x00" in e.path for e in ends):
                raise ValidationError("Specify a nonempty path without NUL at each endpoint. Remove %00 from SSH URLs.")
            if all(e.kind == "local" for e in ends):
                hint = ""
                if os.name == "nt":
                    spellings = [
                        f"{end.path[0].lower()}.dbr:{end.path[2:]}"
                        for end in ends
                        if end.kind == "local" and re.match(r"^[A-Za-z]:/", end.path)
                    ]
                    if spellings:
                        hint = " To name the lease, use " + " or ".join(spellings) + "."
                raise ValidationError(
                    "Specify another machine as at least one endpoint: a lease or a name of your SSH configuration."
                    + hint
                )
        if args.via and all(any(e.kind == "local" for e in ends) for _, ends in pairs):
            raise ValidationError(
                "--via chooses the way between two other machines. A copy from or to this PC has only one way. Omit --via."
            )
        # A syntactically valid name may be known only to the configured SSH route.
        for _, ends in pairs:
            for end in ends:
                if end.kind == "lease" and manager is not None:
                    name = end.host.removesuffix(".dbr")
                    if not (
                        compute_session.valid_alias(name)
                        or compute_session.GUEST_NAME.fullmatch(name)
                        or re.fullmatch(r"env-[a-f0-9]{32}", name)
                    ):
                        raise compute_session.missing_lease(name)
        options = {"replacement_copy": args.replacement_copy} if getattr(args, "replacement_copy", None) else {}
        if options:
            for _, ends in pairs:
                for end in ends:
                    end.replacement = args.replacement_copy[1]
        with routes(manager, **options) as (argv, forward):
            if len(pairs) > 1:
                return several(args, pairs, argv, forward, manager)
            result, code = one(pairs[0][1], argv, forward, args.streams, via=args.via, manager=manager)
            if result and (text := told_end(result)):
                print(f"compute copy: {copy_status(result)}. {text}", file=sys.stderr)
                if warning := omission_warning([result]):
                    print(warning, file=sys.stderr)
            if args.as_json and result is None:
                detail = "The connection broke again and again without progress. Repeat the command to go on."
                result = {"reason": "connection_lost", "detail": detail}
            return (result if args.as_json else None), code
    except KeyboardInterrupt:
        return ({"reason": "interrupted", "detail": "Stopped at the keyboard."} if args.as_json else None), 130
    except compute_session.NewDisk as exc:
        return {"reason": compute_session.NEW_DISK, "detail": str(exc)}, 1
    except BridgeError as exc:
        if exc.code not in ("lease_closing", "no_active_record"):
            raise
        print(f"compute copy: {exc}", file=sys.stderr)
        return {"reason": exc.code, "detail": str(exc)}, 1
    except (ValueError, OSError, RuntimeError) as exc:
        reason, detail = "copy_failed", copy_error(exc)
        if isinstance(exc, OSError) and exc.errno in (errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH):
            for place, ends in pairs:
                for value, end in zip((args.source, place), ends):
                    if end.kind == "local" or value.startswith("ssh://") or manager is None:
                        continue
                    name = end.host.removesuffix(".dbr")
                    if compute_session.valid_alias(name) and not manager.records(alias=name):
                        reason = compute_session.NO_ACTIVE_RECORD
                        detail = f"{detail}. {compute_session.missing_lease_text(name)}"
                        break
                if reason == compute_session.NO_ACTIVE_RECORD:
                    break
        print(f"compute copy: {detail}", file=sys.stderr)
        return ({"reason": reason, "detail": detail} if args.as_json else None), 1
