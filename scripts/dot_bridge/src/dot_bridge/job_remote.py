# SPDX-License-Identifier: 0BSD
"""Runs on a leased machine: start, list, read and stop long jobs. It needs only the Python of the system.

A job has a keeper, a process of its own that outlives the login. The keeper writes the output and the exit code, and it
collects every process that the job leaves, because in some containers nobody else does."""

import base64
import ctypes
import fcntl
import json
import os
import re
import secrets
import select
import shutil
import signal
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}")
PART_BYTES = 100 << 20  # The output has two parts. The older one goes when the newer one is full.
READ_BYTES = 64 << 10
KEPT_JOBS = 50
STOP_S = 10
BEAT_S = 15  # A quiet connection still says that it lives.
END_BYTES = 512  # The end of a job has its place on the disk from the start: a full disk must not cost the exit code.
STREAM = "stream"  # The pipe of a running job, in its folder.
SUBREAPER = 36  # PR_SET_CHILD_SUBREAPER of prctl.


class Refused(Exception):
    def __init__(self, code, text, **more):
        super().__init__(text)
        self.code, self.more = code, more


def folder():
    path = Path.home() / ".local/state/dot-bridge/jobs"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if path.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise Refused(
            "unsafe_folder",
            f"{path} must be a real directory owned by the login user. Check its owner and remove group and other write permission.",
        )
    return path


@contextmanager
def alone(root):
    with os.fdopen(os.open(root / ".lock", os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock  # Last close releases the lock, even if the starter dies before publication.


def put(path, value):
    stage = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    with os.fdopen(os.open(stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stage, path)


def load(path):
    try:
        value = json.loads(path.read_bytes())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def write_end(job, end):
    data = json.dumps(end).encode().ljust(END_BYTES)
    try:
        with open(job / "end.json", "r+b", buffering=0) as stream:
            while data:
                written = stream.write(data)
                if not written:
                    raise OSError("Empty write to the job exit record")
                data = data[written:]
            os.fsync(stream.fileno())
    except OSError:
        put(job / "end.json", end)


def boot():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def process(pid):
    """Linux process identity and scheduler state."""
    try:
        fields = Path(f"/proc/{int(pid)}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[19], fields[0]
    except (OSError, ValueError, IndexError, TypeError):
        return None, None


def birth(pid):
    born, status = process(pid)
    return born if status != "Z" else None


def runs(pid, born):
    return born is not None and birth(pid) == born


def marked_processes(meta, number=None):
    """Look for this run after keeper loss. Pin each PID before inspecting its environment and signalling it."""
    token = meta.get("process_mark")
    if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token):
        return False
    mark = b"DOT_BRIDGE_JOB_RUN=" + token.encode()
    owner = str(os.getuid()).encode()
    found = False
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            with ExitStack() as stack:
                if number is not None:
                    fd = os.pidfd_open(int(proc.name))
                    stack.callback(os.close, fd)
                if mark in (proc / "environ").read_bytes().split(b"\0"):
                    # A privileged login can also see a service that changed user after inheriting the mark.
                    if not any(
                        line.split()[:3] == [b"Uid:", owner, owner]
                        for line in (proc / "status").read_bytes().splitlines()
                    ):
                        continue
                    if number is None:
                        return True
                    signal.pidfd_send_signal(fd, number)
                    found = True
        except (OSError, AttributeError):
            continue  # Already exited, inaccessible, or the kernel cannot pin a PID.
    return found


def state(job):
    """What is known about a job. "running" needs a live keeper, and "ended" needs the exit code that it wrote."""
    meta = load(job / "job.json")
    if (
        not {"boot", "keeper", "keeper_birth", "pid", "pid_birth", "name", "id", "argv", "dir", "started"}
        <= meta.keys()
    ):
        return None
    alive = meta["boot"] == boot() and runs(meta["keeper"], meta["keeper_birth"])
    end = load(job / "end.json")  # After the look at the keeper: it writes this last.
    out = {key: meta[key] for key in ("name", "id", "argv", "dir", "started")}
    if "request_id" in meta:
        out["request_id"] = meta["request_id"]
    if end:
        return {**out, "state": "stopped" if end.get("stopped") else "ended", **end}
    if alive:
        born, status = process(meta["pid"])
        phase = (
            "finishing"
            if born != meta["pid_birth"] or status in (None, "Z")
            else "suspended"
            if status in ("T", "t")
            else None
        )
        return {**out, "state": "running", **({"phase": phase} if phase else {})}
    same = meta["boot"] == boot()
    reason = "The keeper of the job was ended." if same else "The machine restarted while the job ran."
    left = {"still_runs": True} if same and (runs(meta["pid"], meta["pid_birth"]) or marked_processes(meta)) else {}
    return {**out, "state": "lost", "reason": reason, **left}


def find(root, name, job_id=None):
    """The folder and the state of a job. With `job_id` that run, also after a new one took over its name."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
        raise Refused(
            "invalid_name", "Use the name shown by dot_bridge compute job list, including the suffix for an older run."
        )
    job = root / name
    if not (found := state(job)):
        raise Refused(
            "no_such_job",
            f"No readable job record for {name!r}. Run dot_bridge compute job list to see the available names.",
        )
    if job_id and found["id"] != job_id:
        for older in root.glob(f"{name}.*"):
            if (found := state(older)) and found["id"] == job_id:
                return older, found
        raise Refused(
            "another_run",
            f"The name {name!r} now refers to a different run. Check the retained runs with dot_bridge compute job list.",
        )
    return job, found


# --- the output ------------------------------------------------------------------------------------------------------


def parts(job):
    """The parts of the output, oldest first: (offset of the first byte, path)."""
    return sorted((int(p.name[4:]), p) for p in job.glob("log-*") if p.name[4:].isdigit())


class Log:
    def __init__(self, job):
        self.job, self.at, self.size, self.lost = job, 0, 0, 0
        self.open()

    def open(self):
        flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_CLOEXEC
        self.fd, self.size = os.open(self.job / f"log-{self.at:018d}", flags, 0o600), 0

    def write(self, data):
        while data:
            if self.size >= PART_BYTES:
                previous = self.fd
                try:
                    self.open()
                except OSError:
                    self.lost += len(data)
                    return
                os.close(previous)
                for _, old in parts(self.job)[:-2]:
                    with suppress(OSError):
                        old.unlink(missing_ok=True)
            piece = data[: PART_BYTES - self.size]
            try:
                done = os.write(self.fd, piece)
            except OSError:  # A full disk costs output, never the job. What is not written gets no number either.
                self.lost, data = self.lost + len(piece), data[len(piece) :]
                continue
            self.at, self.size, data = self.at + done, self.size + done, data[done:]


def read(job, since, limit=READ_BYTES):
    """Up to `limit` bytes from `since`, or the last ones. `dropped`: bytes that the machine no longer has."""
    with ExitStack() as stack:
        streams = []
        while files := parts(job):
            # Pin the newest part first. Rotation removes a prefix of the list.
            for start, path in reversed(files):
                try:
                    stream = stack.enter_context(path.open("rb"))
                except FileNotFoundError:
                    break
                streams.append((start, stream))
            if streams:
                break
        end = streams[0][0] + os.fstat(streams[0][1].fileno()).st_size if streams else 0
        first = streams[-1][0] if streams else 0
        tail = since is None
        at = max(first, end - limit) if tail else min(max(since, first), end)
        data, spot = b"", at
        for start, stream in reversed(streams):
            size = os.fstat(stream.fileno()).st_size
            if start <= spot < start + size and len(data) < limit:
                stream.seek(spot - start)
                piece = stream.read(min(end - spot, limit - len(data)))
                data, spot = data + piece, spot + len(piece)
    if tail and at > first and b"\n" in data[:-1]:  # Begin with a whole line.
        cut = data.index(b"\n") + 1
        data, at = data[cut:], at + cut
    dropped = 0 if tail else max(0, first - since)
    return {"at": at, "next": spot, "end": end, "dropped": dropped, "data": base64.b64encode(data).decode()}


def last_line(job):
    data = base64.b64decode(read(job, None, 2048)["data"]).decode("utf-8", "replace")
    lines = [line.strip() for line in data.replace("\r", "\n").splitlines() if line.strip()]
    return "".join(c for c in lines[-1] if c.isprintable())[:200] if lines else ""


# --- the keeper ------------------------------------------------------------------------------------------------------


def group(pid, number):
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, number)
        return True
    return False


def stop_requested(job, meta):
    return (job / "stop").exists() or (meta.get("stop_reserved") and not (job / "stop.pending").exists())


def output_pipe():
    """The pipe for the output of the job. It has a name in the folder of the job, so that `stop` can later see whose
    program writes into it, also without the keeper and without the environment."""
    with suppress(OSError):
        os.mkfifo(STREAM, 0o600)
        source = os.open(STREAM, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)  # Else it waits for a writer.
        sink = os.open(STREAM, os.O_WRONLY | os.O_CLOEXEC)
        os.set_blocking(source, True)
        return source, sink
    return os.pipe()


def adopted_children():
    parent = str(os.getpid()).encode()
    children = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with suppress(OSError):
            fields = stat.read_bytes().rpartition(b")")[2].split()
            if fields[1:2] == [parent]:
                children.append(int(stat.parent.name))
    return children


def recover_exchange():
    for state, prefix in (
        (Path("/var/lib/dot-bridge-exchange"), ["/usr/bin/sudo", "-n", "--"]),
        (Path.home() / ".local/state/dot-bridge-cloud-worker/exchange", []),
    ):
        if (state / "pending.json").exists():
            result = subprocess.run(
                [*prefix, "/usr/bin/python3", "-IB", state / "recover.py", "recover"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
            if result.returncode:
                raise Refused("not_started", "Workspace recovery failed. Inspect the incoming directory.")


def keep(job, meta, ready, lock, setup_limit=None, program=None):
    """Run the job to its end. `ready` tells the starter that the job runs, or why it does not."""
    collects_children = False
    try:
        recover_exchange()
    except (OSError, Refused):
        os.write(ready, b"Workspace recovery failed. Inspect the incoming directory.")
        return
    with suppress(OSError, AttributeError):
        collects_children = ctypes.CDLL(None).prctl(SUBREAPER, 1, 0, 0, 0) == 0
    if setup_limit is not None and not collects_children:
        os.write(ready, b"no_subreaper")
        return
    for number in (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM):
        signal.signal(number, signal.SIG_IGN)
    os.chdir(job)  # Not the folder of the login: it can go away.
    job = Path(".")  # Keep final writes in this directory if a new run takes the original name.
    began = time.monotonic()
    source, sink = output_pipe()
    log = Log(job)
    (job / "stop.pending").touch(mode=0o600, exist_ok=False)
    meta["stop_reserved"] = True

    with os.fdopen(os.open(job / "end.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(b" " * END_BYTES)
        stream.flush()
        os.fsync(stream.fileno())

    # The child may exec only after its identity is on disk. EOF means the keeper died.
    gate, release = os.pipe()
    errors, report = os.pipe()
    pid = os.fork()
    if not pid:
        try:
            os.close(release)
            os.close(ready)
            lock.close()
            os.setsid()
            for number in (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGPIPE):
                signal.signal(number, signal.SIG_DFL)
            if program is not None:
                os.dup2(program.fileno(), 0)
                os.environ["DOT_BRIDGE_JOB_DIR"] = os.getcwd()
            else:
                os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
            os.dup2(sink, 1)
            os.dup2(sink, 2)
            if os.read(gate, 1) != b"1":
                os._exit(125)
            os.chdir(meta["dir"])
            os.environ["DOT_BRIDGE_JOB"] = meta["name"]
            os.environ["DOT_BRIDGE_JOB_RUN"] = meta["process_mark"]
            os.execvp(meta["argv"][0], meta["argv"])
        except OSError as exc:
            os.write(report, f"The program did not start: {exc.strerror}: {meta['argv'][0]!r}.".encode()[:2048])
        finally:
            os._exit(127)
    os.close(gate)
    os.close(report)
    os.close(sink)
    meta.update(pid=pid, pid_birth=birth(pid), keeper=os.getpid(), keeper_birth=birth(os.getpid()))
    try:
        put(job / "job.json", meta)
    except OSError as exc:  # A job without a record would run unseen.
        os.close(release)
        os.write(ready, f"The record of the job was not written: {exc.strerror or exc}.".encode())
        return
    with suppress(BrokenPipeError):
        os.write(release, b"1")
    os.close(release)
    with os.fdopen(errors, "rb") as stream:
        error = stream.read()
    if error:
        os.write(ready, error)
        return
    lock.close()
    with suppress(BrokenPipeError):
        os.write(ready, b"ok")
    os.close(ready)
    null = os.open(os.devnull, os.O_RDWR)
    for fd in range(3):
        os.dup2(null, fd)

    status, opened, closing = None, True, None
    while True:
        if opened and select.select([source], [], [], 0.2)[0]:
            if data := os.read(source, 1 << 16):
                log.write(data)
            else:
                opened = False
        elif not opened:
            time.sleep(0.05)
        with suppress(ChildProcessError):
            while (gone := os.waitpid(-1, os.WNOHANG))[0]:
                if gone[0] == pid:
                    status = gone[1]
        if status is None:
            continue
        # The job ends with its first process. What it left in its group ends with it.
        now = time.monotonic()
        if closing is None:
            closing = now
            group(pid, signal.SIGTERM)
        elif now - closing > 2:
            group(pid, signal.SIGKILL)
        timed_out = (
            setup_limit is not None
            and closing - began >= setup_limit
            and os.waitstatus_to_exitcode(status) in (124, 137, -signal.SIGKILL)
        )
        if timed_out or stop_requested(job, meta):
            # Once their parent exits, even new-session descendants are adopted by this subreaper.
            # Until this single-threaded keeper reaps a child, its PID cannot belong to anyone else.
            children = adopted_children()
            for child in children:
                with suppress(ProcessLookupError):
                    os.kill(child, signal.SIGKILL if now - closing > 2 else signal.SIGTERM)
            if children:
                continue
        if (not opened and not group(pid, 0)) or now - closing > 3:
            break
    code = os.waitstatus_to_exitcode(status)
    end = {
        "exit_code": code if code >= 0 else 128 - code,
        "ended": time.time(),
        "elapsed": time.monotonic() - began,
        "bytes": log.at,
    }
    if code < 0:
        end["signal"] = -code
    if log.lost:
        end["output_lost"] = log.lost
    if stop_requested(job, meta):
        end["stopped"] = True
    with suppress(OSError):
        (job / STREAM).unlink(missing_ok=True)
    write_end(job, end)


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def migrate_requests(root):
    """Before pruning older runs, retain the request IDs from versions without receipts."""
    directory = root / ".requests"
    complete = directory / ".migrated"
    if not complete.exists():
        directory.mkdir(mode=0o700, exist_ok=True)
        for record in root.glob("*/job.json"):
            request = load(record).get("request_id")
            if isinstance(request, str) and re.fullmatch("[0-9a-f]{32}", request):
                (directory / request).touch(mode=0o600)
        sync_directory(directory)
        complete.touch(mode=0o600)
        sync_directory(directory)
        sync_directory(root)
    return directory


def check_disk(spec):
    # A mark that is there and is another one: a different disk. One that cannot be read says nothing.
    seen = disk() if (expected := spec.get("expected_disk")) else {}
    if any(
        (seen.get(key) if spec.get("require_disk") else seen.get(key) or value) != value
        for key, value in (expected or {}).items()
    ):
        raise Refused("setup_disk_changed", "The disk changed before the setup could start. It did not run there.")


def check_setup(history, request):
    if request in history.get("superseded", ()):
        raise Refused(
            "setup_superseded",
            f"This setup did not start. The machine accepted a newer setup "
            f"(request {history['request_id']}, SHA-256 {history['digest']}). Inspect it with dot_bridge compute job list.",
            current_request=history["request_id"],
            current_digest=history["digest"],
        )


def setup_history(spec):
    """Accept a setup before dispatch, in lock order. A retry never takes a new place."""
    request, digest = spec.get("request_id"), spec.get("digest")
    if not isinstance(request, str) or not re.fullmatch("[0-9a-f]{32}", request):
        raise Refused("invalid_request_id", "Invalid setup request ID.")
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise Refused("invalid_command", "Invalid setup digest. Check the setup file.")
    root = folder()
    with alone(root):
        check_disk(spec)
        requests = migrate_requests(root)
        path = requests / ".history"
        history = load(path)
        if path.exists() and not history.get("history"):
            raise Refused("setup_history_changed", "The setup history is unreadable. Inspect the job directory.")
        check_setup(history, request)
        current = history.get("request_id")
        # Published receipts (including older releases) already fence their own
        # starts. Only displaced, unstarted requests need an additional record.
        received = (requests / request).exists()
        if not history or (current != request and not received):
            superseded = history.get("superseded", [])
            if current and not (requests / current).exists():
                superseded.append(current)
            # Rotate the token checked even by older starters. Publish the new
            # owner and its fences together, before replying or launching.
            history = {"history": secrets.token_hex(16)}
            if not received:
                history.update(request_id=request, digest=digest, superseded=superseded)
            put(path, history)
            sync_directory(requests)
        return {"history": history["history"]}


def reserve_request(directory, request, supersedes=()):
    """Keep a receipt after job history expires. The caller holds the start lock."""
    if not isinstance(supersedes, (list, tuple)) or not all(
        isinstance(item, str) and re.fullmatch("[0-9a-f]{32}", item) for item in (request, *supersedes)
    ):
        raise Refused("invalid_request_id", "Use a start request ID of 32 lowercase hexadecimal digits.")
    try:
        if supersedes and (directory / request).exists():
            raise FileExistsError
        for older in supersedes:
            if older != request:
                with suppress(FileExistsError):
                    (directory / older).touch(mode=0o600, exist_ok=False)
        (directory / request).touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        raise Refused(
            "request_used",
            f"Start request {request} was already received. Inspect the retained runs with dot_bridge compute job list --json.",
        ) from None
    sync_directory(directory)


def settle_starts(spec):
    """Read publication under the keeper's start lock. Fence late requests only on explicit retirement."""
    root = folder()
    wanted = spec["requests"]
    if not all(isinstance(r, str) and re.fullmatch("[0-9a-f]{32}", r) for r in wanted):
        raise Refused("invalid_request_id", "Invalid job request ID.")
    with alone(root):
        directory = migrate_requests(root)
        superseded = load(directory / ".history").get("superseded", ())
        confirmed, running = set(), []
        for request in wanted:
            if request in superseded:
                confirmed.add(request)
            if (request in confirmed or spec.get("cancel") is True) and not (directory / request).exists():
                reserve_request(directory, request)
        for record in root.glob("*/job.json"):
            if (request := load(record).get("request_id")) in wanted:
                job = state(record.parent)
                if not job:
                    raise Refused("job_unknown", "The recorded job could not be inspected.")
                confirmed.add(request)
                if job["state"] == "running" or job.get("still_runs"):
                    running.append(job["name"])
        # An empty reservation without a readable job is ambiguous after a
        # moved history. Only explicit consent can settle it.
        missing = [] if spec.get("cancel") is True else [req for req in wanted if req not in confirmed]
        return dict(requests=wanted, missing=missing, running=running)


def start(spec):
    if "input_sha256" not in spec:
        return start_job(spec)
    import hashlib
    import tempfile

    # An unnamed file survives fork. Even a cut before the keeper starts leaves no input to copy or collect.
    with tempfile.TemporaryFile() as program:
        digest = hashlib.sha256()
        while chunk := sys.stdin.buffer.read(65536):
            program.write(chunk)
            digest.update(chunk)
        if digest.hexdigest() != spec["input_sha256"]:
            raise Refused("not_started", "Incomplete machine input. Repeat compute apply.")
        program.seek(0)
        return start_job(spec, program)


def start_job(spec, program=None):
    root, argv = folder(), spec.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and "\0" not in a for a in argv):
        raise Refused(
            "invalid_command",
            "Put the program and its arguments after -- (MCP: pass a nonempty argv array of strings without NUL).",
        )
    # The saved recovery command carries the same timeout argv as an automatic dispatch.
    setup_limit = None
    if spec.get("name") == "setup" and argv[:2] == ["timeout", "--kill-after=5s"] and len(argv) >= 4:
        if re.fullmatch(r"[1-9][0-9]{0,11}", argv[2]):
            setup_limit = int(argv[2])
    workspace = Path("/workspace")
    place = Path(spec.get("dir") or (workspace if workspace.is_dir() else Path.home())).expanduser().resolve()
    if not place.is_dir():
        raise Refused(
            "no_such_folder", f"Choose an existing directory on the lease with --dir. Cannot use {str(place)!r}."
        )
    with alone(root) as lock:
        check_disk(spec)
        name = spec.get("name")
        if name is None:
            used = [int(m[1]) for p in root.iterdir() if (m := re.fullmatch(r"job-(\d+)(\.\d+)?", p.name))]
            name = f"job-{max(used, default=0) + 1}"
        elif not isinstance(name, str) or not NAME.fullmatch(name):
            raise Refused(
                "invalid_name",
                "Start with an ASCII letter or digit. Use up to 48 ASCII letters, digits, underscores or hyphens.",
            )
        requests = migrate_requests(root)
        if "request_id" in spec:
            # Pin the directory so moving the history between the comparison and
            # O_EXCL cannot place the receipt in a different history.
            fd = os.open(requests, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                pinned = Path(f"/proc/self/fd/{fd}")
                history = load(pinned / ".history") if name == "setup" or "expected_history" in spec else {}
                if name == "setup":
                    check_setup(history, spec["request_id"])
                if "expected_history" in spec and history.get("history") != spec["expected_history"]:
                    raise Refused("setup_history_changed", "The original job history is missing or has moved.")
                reserve_request(pinned, spec["request_id"], spec.get("supersedes", ()))
            finally:
                os.close(fd)
        job = root / name
        if job.exists():
            before = state(job)
            if before and (before["state"] == "running" or before.get("still_runs")):
                since = max(0, int(time.time() - before["started"]))
                raise Refused("job_runs", f"{name!r} already runs, since {since} s. Stop it, or take another name.")
            number = 1
            while (root / f"{name}.{number}").exists():
                number += 1
            job.rename(root / f"{name}.{number}")  # Its output stays readable under this name.
        done = [
            p
            for p in root.iterdir()
            if p.is_dir() and (s := state(p)) and s["state"] != "running" and not s.get("still_runs")
        ]
        for old in sorted(done, key=lambda p: p.stat().st_mtime)[: -KEPT_JOBS or None]:
            final = state(old)
            if final and final["name"] == "setup" and re.fullmatch("[0-9a-f]{32}", final.get("request_id", "")):
                put(requests / final["request_id"], {k: v for k, v in final.items() if k not in ("argv", "dir")})
                sync_directory(requests)
            shutil.rmtree(old, ignore_errors=True)
        job.mkdir(mode=0o700)
        meta = dict(name=name, id=secrets.token_hex(4), argv=argv, dir=str(place), started=time.time(), boot=boot())
        meta["process_mark"] = secrets.token_hex(16)
        if "request_id" in spec:
            meta["request_id"] = spec["request_id"]
        told, ready = os.pipe()
        if not (first := os.fork()):
            os.close(told)
            os.setsid()
            if os.fork():
                os._exit(0)
            try:
                keep(job, meta, ready, lock, setup_limit, program)
            finally:
                os._exit(0)
        os.close(ready)
        os.waitpid(first, 0)
        with os.fdopen(told, "rb") as stream:
            said = stream.read().decode("utf-8", "replace")
        if not said and (record := state(job)):
            return record  # Published, but the keeper died before acknowledging the start.
        if said != "ok":
            shutil.rmtree(job, ignore_errors=True)
            if said == "no_subreaper":
                raise Refused(
                    "not_started",
                    "Timed setup did not start because the kernel refused child collection. "
                    "Use a lease that permits child collection.",
                )
            raise Refused(
                "not_started",
                (said or "The keeper ended before confirming startup.")
                + " Check the executable, working directory and free space on the lease.",
            )
        return state(job)


# --- the other verbs -------------------------------------------------------------------------------------------------


def disk():
    """The marks by which the PC knows whether this is still the disk of its lease."""
    marks = {}
    for name, path in (("machine_id", "/etc/machine-id"), ("workspace", "/workspace/.dot-bridge-lease")):
        with suppress(OSError, ValueError):
            marks[name] = Path(path).read_text().strip()
    return marks


def setup_request(spec):
    request = spec.get("request_id")
    if not isinstance(request, str) or not re.fullmatch("[0-9a-f]{32}", request):
        raise Refused("invalid_request_id", "Invalid setup request ID.")
    root = folder()
    with alone(root):
        for path in root.glob("setup*"):
            if (job := state(path)) and job.get("request_id") == request and job["name"] == "setup":
                return job
        receipt = root / ".requests" / request
        saved = load(receipt)
        if saved.get("request_id") == request:
            return {**saved, "output_pruned": True}
        check_setup(load(receipt.parent / ".history"), request)
        if receipt.exists():
            raise Refused("setup_result_missing", "The machine received the setup request but has no result.")
        raise Refused("setup_request_missing", "The machine has no record of receiving the setup request.", disk=disk())


def listing(spec):
    root = folder()
    with alone(root):
        jobs = [
            {**found, "name": p.name, "last_line": last_line(p)}
            for p in root.iterdir()
            if p.is_dir() and (found := state(p))
        ]
    return {"jobs": sorted(jobs, key=lambda j: j["started"])}


def selected(action):
    def call(spec):
        root = folder()
        with alone(root):
            job, found = find(root, spec.get("name"), spec.get("id"))
            fd = os.open(job, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return action(spec, Path(f"/proc/self/fd/{fd}"), found)
        finally:
            os.close(fd)

    return call


def as_root(*argv):
    """A lease allows its user sudo without a password. Where it does not, this fails at once."""
    return subprocess.run(["sudo", "-n", *argv], stdin=subprocess.DEVNULL, capture_output=True, text=True)


def belongs(job, pid, run=None):
    """Whether this program has the mark of the job in its environment or writes into the pipe of the job.

    `run`: the mark of this one run. Jobs of earlier versions have only their name.
    """
    environment, streams = f"/proc/{pid}/environ", [f"/proc/{pid}/fd/{number}" for number in (1, 2)]
    mark = f"DOT_BRIDGE_JOB_RUN={run}" if run else "DOT_BRIDGE_JOB=" + job.resolve().name
    try:
        if os.fsencode(mark) in Path(environment).read_bytes().split(b"\0"):
            return True
        pipe = (job / STREAM).stat()
        return any(os.path.samestat(os.stat(path), pipe) for path in streams if os.path.exists(path))
    except PermissionError:  # A program of root, for example sudo itself.
        if as_root("grep", "-qszxF", "-e", mark, environment).returncode == 0:
            return True
        pipe = (job / STREAM).stat()
        return f"{pipe.st_dev}:{pipe.st_ino}" in as_root("stat", "-Lc", "%d:%i", *streams).stdout.split()


def owns_job_group(job, meta):
    pid = meta["pid"]
    proc = Path("/proc") / str(pid)
    try:
        if pid <= 1 or os.getsid(pid) != pid:
            return False
        # The keeper stays in this directory even when the program clears its environment.
        parent = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[1])
        if (
            parent == meta["keeper"]
            and runs(parent, meta["keeper_birth"])
            and (Path(f"/proc/{parent}/cwd")).samefile(job)
        ):
            return True
        return belongs(job, pid, meta.get("process_mark"))
    except (OSError, ValueError, TypeError, OverflowError):
        return False


@selected
def stop(spec, job, found):
    meta = load(job / "job.json")

    def result(found, *, already=False):
        if found["state"] == "lost" and meta["boot"] == boot():
            return {
                **found,
                "stop_unconfirmed": True,
                "reason": "The keeper ended. Some descendants may still run. Inspect the machine's process list.",
            }
        return {**found, "already": True} if already else found

    if found["state"] != "running" and not found.get("still_runs"):
        return result(found, already=True)
    if meta.get("stop_reserved"):
        (job / "stop.pending").unlink(missing_ok=True)
    else:
        with suppress(OSError):  # Older keepers can only see a newly created stop marker.
            (job / "stop").touch(mode=0o600)
    unverified = False
    for number, wait in ((signal.SIGTERM, STOP_S), (signal.SIGKILL, 5)):
        lost = found["state"] == "lost" and meta["boot"] == boot()
        if runs(meta["pid"], meta["pid_birth"]):
            if owns_job_group(job, meta):
                sent = not runs(meta["pid"], meta["pid_birth"]) or group(meta["pid"], number)
                if not sent and runs(meta["pid"], meta["pid_birth"]):
                    with suppress(OSError):  # The whole group is of root.
                        code = "import os, sys; os.killpg(int(sys.argv[1]), int(sys.argv[2]))"
                        as_root(sys.executable, "-IB", "-c", code, str(meta["pid"]), str(int(number)))
            elif unverified or lost and marked_processes(meta):
                unverified = True  # Its leader cleared the mark. Others of this run still carry it.
            else:
                raise Refused(
                    "still_runs", "Cannot verify process group ownership. Inspect the machine's process list."
                )
        if lost:
            marked_processes(meta, number)
        until = time.monotonic() + wait
        while time.monotonic() < until:
            found = state(job)
            if not found:
                raise Refused("another_run", "The old job record was removed.")
            if found["state"] != "running" and not found.get("still_runs"):
                return result(found)
            if unverified and not marked_processes(meta):
                return result(found)
            time.sleep(0.1)
    raise Refused(
        "still_runs",
        "Could not confirm the job ended after the stop signals. Check its state with dot_bridge compute job list.",
    )


def say(value):
    sys.stdout.write(json.dumps(value) + "\n")
    sys.stdout.flush()


@selected
def follow(spec, job, found):
    """One line for each new piece of output, a beat while nothing comes, and the state at the end."""
    run = found["id"]
    if spec.get("identify"):
        say({"watching": run})
    at, quiet = spec.get("since"), time.monotonic()
    until = time.monotonic() + spec.get("for_s", 3000)
    while True:
        found = state(job)  # Before the read, so that nothing is missed when the job just ended.
        if not found:
            raise Refused("another_run", "The old job record was removed.")
        if spec.get("output", True):
            page = read(job, at)
            if page["data"] or page["dropped"]:
                say({"output": page})
                at, quiet = page["next"], time.monotonic()
                continue
            at = page["next"]
        if found["state"] != "running":
            say({"job": found})
            return
        if time.monotonic() >= until:
            say({"again": True})
            return
        if time.monotonic() - quiet >= BEAT_S:
            say({"beat": True})
            quiet = time.monotonic()
        time.sleep(0.25)


@selected
def page(spec, job, found):
    since = spec.get("since")
    limit = min(READ_BYTES, max(1, int(spec.get("limit") or READ_BYTES)))
    return {"job": found, "output": read(job, since, limit)}


def main():
    verb, spec = sys.argv[1], json.loads(base64.b64decode(sys.argv[2]))
    if verb == "start" and "DOT_BRIDGE_JOB_RUN" in os.environ:
        # /proc exposes the initial environment even after unsetenv. Give the new keeper a clean exec.
        del os.environ["DOT_BRIDGE_JOB_RUN"]
        os.execv(sys.executable, Path("/proc/self/cmdline").read_bytes().rstrip(b"\0").split(b"\0"))
    try:
        recover_exchange()
        if verb == "follow":
            follow(spec)
        else:
            say(
                {
                    "start": start,
                    "setup_history": setup_history,
                    "settle_starts": settle_starts,
                    "setup_request": setup_request,
                    "list": listing,
                    "log": page,
                    "stop": stop,
                }[verb](spec)
            )
    except Refused as exc:
        say({"error": str(exc), "code": exc.code, **exc.more})
    except OSError as exc:
        if isinstance(exc, BrokenPipeError):
            os._exit(0)
        say({"error": f"The machine could not do it: {exc.strerror or exc}.", "code": "machine_error"})


if __name__ == "__main__":
    main()
