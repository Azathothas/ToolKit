# SPDX-License-Identifier: 0BSD
"""Measure authenticated paths between two machines and carry an immutable archive.

Run the sender on the source. Each road starts a receiver on the SAME reserved
destination over a pinned login. argv belongs to the caller, never to a peer.
The receiver has only its own staging directory and never unpacks the archive.
"""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import zlib

BLOCK = 1 << 20
MAX_BLOCK = 4 << 20
TIMEOUT = 45


class IntegrityError(ValueError):
    pass


class TransportError(ConnectionError):
    pass


def checksum(stream, tick=None):
    digest = hashlib.sha256()
    while data := stream.read(1 << 20):
        digest.update(data)
        if tick:
            tick()
    return digest.hexdigest()


def rank(samples):
    return sorted(
        (key for key, rate in samples.items() if math.isfinite(rate) and rate > 0), key=lambda key: (-samples[key], key)
    )


def degraded(rate, baseline):
    return 2 * rate < baseline


def line(stream):
    raw = stream.readline(1025)
    if not raw:
        raise EOFError
    if len(raw) > 1024 or not raw.endswith(b"\n"):
        raise IntegrityError("Invalid transfer response.")
    return json.loads(raw)


def header(stream, value):
    stream.write(json.dumps(value, separators=(",", ":")).encode("ascii") + b"\n")


def diagnostic(raw):
    # Preserve known SSH endings only. Arbitrary proxy text may contain opaque credentials.
    last = (raw or b"").decode(errors="replace").strip().splitlines()
    line = last[-1] if last else ""
    for reason in (
        "Connection refused",
        "Connection timed out",
        "Connection reset by peer",
        "Broken pipe",
        "No route to host",
        "Network is unreachable",
        "Host key verification failed.",
        "Permission denied (publickey).",
        "Connection closed",
        "Connection reset",
        "Operation timed out",
        "Connection closed by remote host",
    ):
        if line.endswith(reason) or line.startswith(reason + " by "):
            return reason
    return "SSH ended without a receipt"


class Peer:
    def __init__(self, argv, proc=None):
        if proc is None:
            from . import ssh_family

            proc, self.stop = ssh_family.open_ssh, ssh_family.stop
        else:
            self.stop = lambda child: child.kill()
        self.errors = tempfile.TemporaryFile()
        self.connection = proc(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errors)
        self.deadline = math.inf
        self.closed = threading.Event()
        self.watcher = threading.Thread(target=self.watch, daemon=True)

    def watch(self):
        while not self.closed.wait(1):
            if time.monotonic() > self.deadline:
                self.stop(self.child)
                return

    def __enter__(self):
        self.child = self.connection.__enter__()
        try:
            self.watcher.start()
        except BaseException:
            self.stop(self.child)
            self.connection.__exit__(*sys.exc_info())
            raise
        return self

    def __exit__(self, *args):
        self.closed.set()
        self.watcher.join()
        self.stop(self.child)
        self.connection.__exit__(*args)
        self.errors.close()

    def request(self, action, *args, data=b""):
        self.deadline = time.monotonic() + TIMEOUT
        try:
            header(self.child.stdin, [action, *args])
            self.child.stdin.write(data)
            self.child.stdin.flush()
            result = line(self.child.stdout)
            while action in {"finish", "resume"} and result == "checking":
                self.deadline = time.monotonic() + TIMEOUT
                result = line(self.child.stdout)
        except (BrokenPipeError, ConnectionError, EOFError, OSError):
            self.errors.seek(max(0, os.fstat(self.errors.fileno()).st_size - 4096))
            raise TransportError(f"{action}: {diagnostic(self.errors.read())}") from None
        self.deadline = math.inf
        if result == "integrity":
            raise IntegrityError("The staged archive differs. Inspect the destination staging folder.")
        if result == "storage":
            raise ValueError("The destination could not store the archive. Check its free space and permissions.")
        return result

    def begin(self, digest, size, block):
        if self.request("begin", digest, size, block) != "ready":
            raise IntegrityError("Missing destination receipt.")

    def put(self, offset, data):
        digest = hashlib.sha256(data).hexdigest()
        state = self.request("need", offset, len(data), digest)
        if state == "present":
            return 0
        if isinstance(state, dict):
            start = state.get("offset")
            if (
                type(start) != int
                or not 0 < start <= len(data)
                or hashlib.sha256(data[:start]).hexdigest() != state.get("prefix")
            ):
                raise IntegrityError("The partial block differs. Inspect the destination staging folder.")
            data = data[start:]
        elif state != "send":
            raise IntegrityError("Missing transfer request.")
        if self.request("data", data=data) != digest:
            raise IntegrityError("Missing block receipt.")
        return len(data)

    def finish(self):
        return self.request("finish")


def valid_place(folder):
    info = folder.lstat()
    if (
        folder.is_symlink()
        or not folder.is_dir()
        or (os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))
    ):
        raise IntegrityError("Staging directory is not private.")


def receive(root, source, sink):
    folder = None
    pending = None
    last = time.monotonic()

    def checking():
        nonlocal last
        if time.monotonic() - last >= 2:
            header(sink, "checking")
            sink.flush()
            last = time.monotonic()

    while True:
        try:
            action, *args = line(source)
        except EOFError:
            return
        if action == "probe":
            (n,) = args
            if not 0 < n <= MAX_BLOCK or len(source.read(n)) != n:
                raise IntegrityError
            result = n
        elif action == "begin":
            digest, size, block = args
            if (
                not re.fullmatch(r"[a-f0-9]{64}", digest)
                or type(size) != int
                or size < 0
                or type(block) != int
                or not 0 < block <= MAX_BLOCK
            ):
                raise IntegrityError
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            valid_place(root)
            folder = root / digest
            folder.mkdir(mode=0o700, exist_ok=True)
            valid_place(folder)
            partial = folder / "partial"
            partial.mkdir(mode=0o700, exist_ok=True)
            valid_place(partial)
            result = "ready"
        elif folder is None:
            raise IntegrityError
        elif action == "resume":
            (limit,) = args
            if type(limit) is not int or not 0 <= limit <= size or (limit != size and limit % block):
                raise IntegrityError
            result = limit
            # Parts are renamed only after digest verification and fsync. A
            # reconnect can find gaps even before the last acknowledged range.
            if not (folder / "archive").exists():
                for pos in range(0, limit, block):
                    length = min(size - pos, block)
                    if not (folder / f"{pos}-{length}").is_file():
                        result = pos
                        break
                    checking()
        elif action == "need":
            offset, length, want = args
            if (
                not re.fullmatch(r"[a-f0-9]{64}", want)
                or type(offset) != int
                or not 0 <= offset < size
                or offset % block
                or length != min(size - offset, block)
            ):
                raise IntegrityError
            part = folder / f"{offset}-{length}"
            target = folder / "archive"
            present = target if target.exists() else part
            result = "send"
            if present.exists():
                with present.open("rb") as stream:
                    if present == target:
                        stream.seek(offset)
                    if hashlib.sha256(stream.read(length)).hexdigest() != want:
                        raise IntegrityError
                result = "present"
            pending = None
            if result == "send":
                prefix = b""
                for saved in partial.glob(part.name + "." + want + ".part-*"):
                    if saved.is_symlink() or not saved.is_file():
                        raise IntegrityError
                    with saved.open("rb") as stream:
                        existing = stream.read(length + 1)
                    if len(prefix) < len(existing) <= length:
                        prefix = existing
                if prefix:
                    result = dict(offset=len(prefix), prefix=hashlib.sha256(prefix).hexdigest())
                pending = part, length, want, prefix
        elif action == "data" and pending:
            part, length, want, prefix = pending
            with tempfile.NamedTemporaryFile(
                dir=partial, prefix=part.name + "." + want + ".part-", delete=False
            ) as out:
                temp = Path(out.name)
                out.write(prefix)
                proof = hashlib.sha256(prefix)
                remaining = length - len(prefix)
                while remaining:
                    data = source.read1(min(65536, remaining))
                    if not data:
                        out.flush()
                        os.fsync(out.fileno())
                        return
                    out.write(data)
                    out.flush()
                    proof.update(data)
                    remaining -= len(data)
                if proof.hexdigest() != want:
                    out.close()
                    temp.unlink()
                    raise IntegrityError
                os.fsync(out.fileno())
            os.replace(temp, part)
            pending = None
            result = want
        elif action == "finish":
            target = folder / "archive"
            if target.exists():
                with target.open("rb") as stream:
                    if checksum(stream, checking) != digest:
                        raise IntegrityError
            else:
                with tempfile.NamedTemporaryFile(dir=folder, delete=False) as out:
                    temp = Path(out.name)
                    try:
                        proof = hashlib.sha256()
                        for offset in range(0, size, block):
                            length = min(size - offset, block)
                            data = (folder / f"{offset}-{length}").read_bytes()
                            if len(data) != length:
                                raise IntegrityError
                            out.write(data)
                            proof.update(data)
                            checking()
                        if proof.hexdigest() != digest:
                            raise IntegrityError
                        out.flush()
                        os.fsync(out.fileno())
                        out.close()
                        with temp.open("rb") as check:
                            if checksum(check, checking) != digest:
                                raise IntegrityError
                        os.replace(temp, target)
                    finally:
                        out.close()
                        temp.unlink(missing_ok=True)
            result = digest
        else:
            raise IntegrityError
        header(sink, result)
        sink.flush()


def measure(open_peer, road, count, seconds):
    payload = os.urandom(128 << 10)
    with ExitStack() as opened, ThreadPoolExecutor(count) as pool:
        peers = [opened.enter_context(open_peer(road)) for _ in range(count)]

        def ack(peer):
            if peer.request("probe", len(payload), data=payload) != len(payload):
                raise IntegrityError("Probe acknowledgement differs.")

        list(pool.map(ack, peers))
        began = time.monotonic()

        def sample(peer):
            moved = 0
            while not moved or time.monotonic() - began < seconds:
                ack(peer)
                moved += len(payload)
            return moved

        total = sum(pool.map(sample, peers))
        return total / (time.monotonic() - began)


def same_disk(root, kind, expected):
    if kind not in {"machine_id", "workspace"} or not re.fullmatch("[0-9a-f]{64}", expected):
        return False
    path = root / ("etc/machine-id" if kind == "machine_id" else "workspace/.dot-bridge-lease")
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as stream:
        mark = stream.read(4097).strip()
    return bool(mark and len(mark) <= 4096 and hashlib.sha256(mark).hexdigest() == expected)


def ssh_roads(config, aliases, *, jump=None, disk=None):
    """Use the source login's provisioned config and known-host pins for this disk.
    A relay alias has its own ProxyCommand. The named jump needs its own pin.
    """
    if any(not re.fullmatch(r"direct|tailnet|relay(?:-[1-3])?", k) for k in aliases):
        raise ValueError("Unknown clone route.")
    if not all(
        re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", alias)
        for alias in [*aliases.values(), *([jump] if jump else [])]
    ):
        raise ValueError("Invalid SSH alias.")
    packed = base64.b64encode(zlib.compress(Path(__file__).read_bytes())).decode("ascii")
    program = f"import base64,zlib;exec(zlib.decompress(base64.b64decode('{packed}')))"
    guard = [disk["kind"], disk["disk_hash"]] if disk else []
    remote = shlex.join(["python3", "-IB", "-c", program, "receive", *guard])
    base = [
        "ssh",
        "-F",
        str(config),
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "UpdateHostKeys=no",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "Compression=no",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
    ]
    roads = {road: [*base, alias, remote] for road, alias in aliases.items()}
    if jump:
        roads["via " + jump] = [*base, "-J", jump, aliases.get("direct", "direct"), remote]
    return roads


def next_road(roads, name):
    if name == "relay":
        key = next(k for k in roads if k.startswith("relay"))
        roads[key] = roads.pop(key)
        return roads[key]
    return roads[name]


def transfer(source, roads, *, start=None, sample_seconds=3, streams=(1, 4, 16)):
    """roads maps labels to pre-authorized receiver invocations on the same disk."""
    if sample_seconds <= 0 or any(type(n) != int or not 1 <= n <= 16 for n in streams):
        raise ValueError("Invalid transfer measurement.")
    open_peer = start or (lambda name: Peer(next_road(roads, name)))
    samples = {}
    last = "no probe receipt"
    for attempt in range(2):
        if attempt and not start:
            # A failed pair can spoil a pooled sample. Measure each pair independently on fallback.
            open_peer = lambda name: Peer(roads[name])
        for road in list(roads):
            if not attempt and road.startswith("relay-"):
                continue
            for count in streams:
                try:
                    samples[road, count] = measure(open_peer, road, count, sample_seconds)
                except (ConnectionError, TimeoutError) as exc:
                    samples[road, count] = 0
                    last = f"{road} probe: {exc}"
        choices = rank(samples)
        if choices:
            break
    if not choices:
        raise TransportError(last)
    with source.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        digest = checksum(stream)
    offset = sent = 0
    last_gap = None
    failures = 0
    decisions = []
    reason = "highest acknowledged bytes per second"
    while choices:
        road, count = choices[0]
        decisions.append(dict(road=road, streams=count, offset=offset, reason=reason))
        try:
            with ExitStack() as opened, ThreadPoolExecutor(count) as pool:
                peers = [opened.enter_context(open_peer(road)) for _ in range(count)]
                for peer in peers:
                    peer.begin(digest, size, BLOCK)
                if offset and reason == "connection ended":
                    resume = peers[0].request("resume", offset)
                    if type(resume) is not int or not 0 <= resume <= offset or (resume != size and resume % BLOCK):
                        raise IntegrityError("Invalid resume offset. Check the destination staging folder.")
                    offset = resume
                    decisions[-1]["offset"] = offset
                with source.open("rb") as stream:
                    stream.seek(offset)
                    began = time.monotonic()
                    window = 0
                    idle = peers.copy()
                    jobs = {}
                    next_offset = offset
                    switching = False
                    while jobs or (not switching and next_offset < size):
                        while idle and not switching and next_offset < size:
                            peer = idle.pop()
                            length = min(BLOCK, size - next_offset)
                            data = stream.read(length)
                            if len(data) != length:
                                raise IntegrityError("Source archive changed.")
                            jobs[pool.submit(peer.put, next_offset, data)] = (peer, next_offset)
                            next_offset += length
                        done, _ = wait(jobs, return_when=FIRST_COMPLETED)
                        for job in done:
                            moved = job.result()
                            sent += moved
                            window += moved
                            idle.append(jobs.pop(job)[0])
                        # On reconnect, start at the earliest gap. Later blocks are
                        # queried by digest so an out-of-order receipt costs no data.
                        offset = min((pos for _, pos in jobs.values()), default=next_offset)
                        elapsed = time.monotonic() - began
                        if not switching and elapsed >= sample_seconds:
                            if (
                                window
                                and degraded(window / elapsed, samples[road, count])
                                and any(r != road for r, _ in choices)
                            ):
                                choices = [key for key in choices if key[0] != road]
                                reason = "below half the measured rate"
                                switching = True
                            began = time.monotonic()
                            window = 0
                if offset == size:
                    if peers[0].finish() != digest:
                        raise IntegrityError("Missing archive checksum.")
                    return dict(
                        sha256=digest,
                        bytes=size,
                        sent_bytes=sent,
                        decisions=decisions,
                        measurements=[dict(road=r, streams=n, bytes_per_second=v) for (r, n), v in samples.items()],
                    )
        except (ConnectionError, TimeoutError) as exc:
            last = f"{road} transfer: {exc}"
            if last_gap != offset:
                last_gap = offset
                failures = 0
            failures += 1
            choices.append(choices.pop(0))
            # Try every measured path before waiting. Bound a permanent outage
            # while allowing a new retry budget once verified progress resumes.
            rounds, remaining = divmod(failures, len(choices))
            if rounds >= 6:
                break
            if not remaining:
                time.sleep(2 ** (rounds - 1))
            reason = "connection ended"
    raise TransportError(last)


if __name__ == "__main__" and sys.argv[1:2] == ["receive"] and len(sys.argv) <= 4:
    try:
        if len(sys.argv) == 4 and not same_disk(Path("/"), *sys.argv[2:]):
            raise IntegrityError("Receiver disk differs.")
        receive(
            Path(sys.argv[2]) if len(sys.argv) == 3 else Path.home() / ".cache" / "dot-bridge-clone",
            sys.stdin.buffer,
            sys.stdout.buffer,
        )
    except (IntegrityError, ValueError, TypeError):
        header(sys.stdout.buffer, "integrity")
    except OSError:
        header(sys.stdout.buffer, "storage")
