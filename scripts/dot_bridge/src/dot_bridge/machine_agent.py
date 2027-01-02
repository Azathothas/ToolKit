# SPDX-License-Identifier: 0BSD
"""The program that dot_bridge runs on a Linux machine. Python 3.10 standard library only.

The PC sends this file and one JSON request over SSH standard input, so nothing has to be installed first. A worker
is a folder with one folder for each turn. A detached runner owns the client process of a turn. It needs neither SSH
nor the PC: its files say what happened, and every later call reads them.

A turn has a random id that the PC chose before it sent anything. The id is taken once, under the worker's lock, so a
request that arrives twice starts nothing twice.
"""

import contextlib
import ctypes
import errno
import fcntl
import glob
import hashlib
import http.client
import json
import os
import platform
import queue
import re
import select
import shlex
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from pathlib import Path

MARK = "DOT-BRIDGE-MACHINE "
CLIENT = "codex"
COMPANION = "codex-code-mode-host"
TURN_ENV = "DOT_BRIDGE_MACHINE_TURN"
# One reply holds this much of answers and of events. What does not fit comes with the next look.
ANSWER_CAP = 1 << 20
EVENTS_ROOM = 256 << 10
EVENTS_CAP = 64 << 10
# A request waits this long for a PC that is off. After that the client ends with an error and the files stay.
OUTAGE_S = 24 * 3600
# So long may the processes of a killed runner take to end before a new start is refused.
ORPHANS_S = 8
LEAD_GRACE_S = 3600
LEAD_CHECK_S = 300
FINAL = ("finished", "stopped", "timed_out", "interrupted", "dropped")
# Below the home of the user: where worker folders are, and the list of the machine's group (group_door).
PLACES = ".dot_bridge/machine"
GROUP = ".local/state/dot-bridge-group"
CREW = "machine_crew.py"
LISTED_TURNS = 50
HEAVY = 3  # machine_rules.HEAVY. So much counts a worker that says nothing about itself.
STARTS_S = 15
GIT_CAP = 4000
LISTED_ORDERS = 20
# The PC runs this text with exec(SOURCE). The saved copy of a runner does not need it.
SOURCE = globals().get("SOURCE") or b""
UMASK = 0o022
NOTE = "Your previous turn was interrupted. Check the state of your files, then continue.\n\n"


class Refusal(Exception):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.payload = dict(details, code=code, message=message)


OUTPUT = threading.Lock()


def emit(data):
    try:
        with OUTPUT:
            sys.stdout.write(MARK + json.dumps(data) + "\n")
            sys.stdout.flush()
    except OSError:
        pass  # The PC has gone. The files hold the outcome.


# --- files -------------------------------------------------------------------------------------------------------


def write(path, data, mode=0o600):
    data = data.encode() if isinstance(data, str) else data
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def digest(path):
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def tail(path, size):
    try:
        with open(path, "rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - size))
            return stream.read(size).decode("utf8", "replace")
    except OSError:
        return ""


def private(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(path)
    if path.is_symlink() or info.st_uid != os.geteuid():
        raise Refusal("machine_not_ready", f"{path} must be a folder of its own that belongs to this user.")
    if info.st_mode & 0o077:
        os.chmod(path, 0o700)
    return path


def root_of(request):
    root = private(Path(os.path.expanduser(request.get("dir") or folder_for(request.get("owner")))).absolute())
    disk_of(root)
    return root


def folder_for(owner):
    """The worker folder of this machine for a lead on another one, which cannot know its path.

    The PC and the profile that set the lead up come first. A lease that belongs to another profile has only that one.
    """
    places = [p.resolve() for p in (Path.home() / PLACES).glob("*") if (p / "client-home" / "token").is_file()]
    mine = [p for p in places if p.name.partition("-")[0] == owner] or places
    if not mine:
        text = "This machine is not set up for workers. It is new, or it came back with an empty disk."
        raise Refusal("machine_not_ready", text, reason="not set up")
    return max(mine, key=lambda p: (p / "client-home" / "token").stat().st_mtime)


def disk_of(root):
    """The random id of this folder, made at its first use. Another id later means that the disk is a new one."""
    path = root / "disk"
    if not path.exists():
        with contextlib.suppress(OSError), locked(root, "disk.lock"):
            if not path.exists():
                write(path, os.urandom(16).hex())
    return tail(path, 32)


@contextlib.contextmanager
def locked(folder, name="lock"):
    with open(folder / name, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


# --- processes ---------------------------------------------------------------------------------------------------


def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def process(pid):
    """(state, parent, start time) of a process, or None."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text(errors="replace").rsplit(")", 1)[1].split()
        return fields[0], int(fields[1]), int(fields[19])
    except (OSError, IndexError, ValueError):
        return None


def proof(pid):
    seen = process(pid)
    return dict(pid=pid, start=seen[2] if seen else 0, boot=boot_id())


def alive(mark):
    """A process id alone proves nothing: it can belong to a stranger after a restart."""
    if not isinstance(mark, dict) or mark.get("boot") != boot_id():
        return False
    seen = process(mark.get("pid"))
    return bool(seen and seen[0] not in "ZX" and seen[2] == mark.get("start"))


def table():
    rows = {}
    for name in os.listdir("/proc"):
        if name.isdigit() and (seen := process(int(name))):
            rows[int(name)] = seen
    return rows


def has_turn_mark(pid, wanted):
    try:
        return bool(wanted.intersection(Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")))
    except OSError:
        return False


def marked(*turns):
    """Every live process that carries the random id of one of these turns in its environment."""
    wanted = {f"{TURN_ENV}={turn}".encode() for turn in turns}
    found = {}
    for pid, seen in table().items():
        if seen[0] in "ZX" or pid == os.getpid():
            continue
        if has_turn_mark(pid, wanted):
            found[pid] = seen[2]
    return found


def descendants(top, start=None):
    rows = table()
    if start is not None and (top not in rows or rows[top][2] != start):
        return {}
    found, seen = [top], {top}
    for parent in found:
        for pid, row in rows.items():
            if row[1] == parent and pid not in seen:
                seen.add(pid)
                found.append(pid)
    return {pid: rows[pid][2] for pid in found[1:] if rows[pid][0] not in "ZX"}


def signal_all(pids, number):
    for pid, start in pids.items():
        with contextlib.suppress(OSError):
            try:
                handle = os.pidfd_open(pid)
            except (AttributeError, OSError) as exc:
                if isinstance(exc, OSError) and exc.errno != errno.ENOSYS:
                    raise
                # Older kernels have no process handles. Recheck immediately before signaling.
                if (seen := process(pid)) and seen[2] == start:
                    os.kill(pid, number)
                continue
            try:
                if (seen := process(pid)) and seen[2] == start:
                    signal.pidfd_send_signal(handle, number)
            finally:
                os.close(handle)


# --- the client --------------------------------------------------------------------------------------------------


def select_client(root, chosen=None):
    """Prefer a complete private installation. Probe each executable at most once per search."""
    places = (
        [chosen]
        if chosen
        else [
            (root / "bin/current").resolve() / CLIENT,
            root / "bin" / CLIENT,
            shutil.which(CLIENT),
            Path.home() / ".local/bin" / CLIENT,
            "/usr/local/bin/" + CLIENT,
            "/opt/codex/bin/" + CLIENT,
        ]
    )
    first = None
    seen = set()
    for place in filter(None, places):
        path = Path(place).expanduser()
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        real = path.resolve()
        for candidate in dict.fromkeys((path, real)):
            if not os.access(candidate.with_name(COMPANION), os.X_OK):
                continue
            if real in seen:
                break
            seen.add(real)
            version = verified_client_version(root, candidate)
            if version is not None:
                return str(candidate), True, version
            first = (str(candidate), True, None)
            break
        if first is None:
            first = (str(path), False, None)
    return first or (None, False, None)


def find_client(root, chosen=None):
    path, companion, _ = select_client(root, chosen)
    return path, companion


def client_version(path):
    """The version, None for a program that names none, or "" for one that did not answer in time.

    A machine where many workers start at once can be that slow. This says nothing against its client."""
    try:
        done = subprocess.run(
            [path, "--version"], capture_output=True, text=True, errors="replace", timeout=20, stdin=subprocess.DEVNULL
        )
        # One whole line, also of a preview such as 0.178.0-alpha.3. Another program can print a notice beside it.
        number = r"\d{1,9}(?:\.\d{1,9}){2,3}(?:[-+][0-9A-Za-z][0-9A-Za-z.+-]{0,63})?"
        found = re.search(rf"(?m)^[ \t]*codex(?:-cli)?[ \t]+({number})[ \t\r]*$", done.stdout)
        return found[1] if done.returncode == 0 and found else None
    except subprocess.TimeoutExpired:
        return ""
    except (OSError, subprocess.SubprocessError):
        return None


def verified_client_version(root, path):
    def stamp():
        st = path.stat()
        return [str(path), st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size]

    try:
        before = stamp()
        receipt = root / "client-version.json"
        previous = read_json(receipt)
        if previous.get("file") == before and isinstance(previous.get("version"), str):
            return previous["version"]
        version = client_version(str(path))
        if version and stamp() == before:
            with contextlib.suppress(OSError):
                write(receipt, json.dumps(dict(file=before, version=version)))
        return version
    except OSError:
        pass
    return None


def require_client(root, chosen=None):
    path, complete, version = select_client(root, chosen)
    if not complete:
        missing = [COMPANION] if path else [CLIENT, COMPANION]
        raise Refusal("machine_client_missing", "Missing on the machine: " + ", ".join(missing) + ".", missing=missing)
    if version is None:
        message = f"The version of {path} could not be verified."
        if chosen:
            message += " Remove the explicit --client choice to use the private client."
        raise Refusal("machine_client_missing", message, unverified_client=path)
    return path


# --- the way back to the PC --------------------------------------------------------------------------------------


def tunnel_state(root):
    data = read_json(root / "tunnel.json")
    # The tunnel program removes the port when the PC falls silent. After a restart nobody could do that.
    if data.get("port") and not alive(data.get("owner")):
        data = dict(data, port=None)
    return data


def publish(root, port, mine):
    """Name the present port. An earlier tunnel program that ends late cannot take it back."""
    with locked(root, "tunnel.lock"):
        now = dict(port=port, generation=mine, owner=proof(os.getpid()), at=time.time())
        write(root / "tunnel.json", json.dumps(now))


def withdraw(root, mine):
    with locked(root, "tunnel.lock"):
        if read_json(root / "tunnel.json").get("generation") == mine:
            write(root / "tunnel.json", json.dumps(dict(port=None, generation=mine, down_since=time.time())))


def machine_token(home):
    fd = os.open(home / "token", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise OSError("Machine token needs replacement")
        token = stream.read(65)
        if not re.fullmatch(b"[0-9a-f]{64}", token):
            raise OSError("Invalid machine token")
        return token


def ask(root, path, timeout=20):
    """One request through the tunnel. The certificate proves the PC before the token leaves this machine."""
    port = tunnel_state(root).get("port")
    if not port:
        raise OSError("no tunnel")
    home = root / "client-home"
    context = ssl.create_default_context(cafile=str(home / "ca.pem"))
    conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=timeout, context=context)
    try:
        conn.request("GET", path, headers={"Authorization": "Bearer " + machine_token(home).decode("ascii")})
        reply = conn.getresponse()
        return reply.status, reply.read()
    finally:
        conn.close()


def reach(root, seconds):
    """(ok, reason). Wait for a tunnel that is only just starting."""
    end = time.monotonic() + seconds
    while True:
        try:
            status, body = ask(root, "/healthz")
            if status == 200:
                return True, None
            return False, "refused" if status in (401, 403) else f"status {status}"
        except ssl.SSLCertVerificationError:
            return False, "certificate"
        except (OSError, http.client.HTTPException, ValueError):
            if time.monotonic() >= end:
                return False, "no tunnel"
            time.sleep(0.5)


def op_tunnel(request):
    """The far end of the reverse forward. It publishes the port and takes it back when the PC falls silent.

    The same connection carries the other operations, one line each, so they need no SSH connection of their own.
    """
    root = root_of(request)
    port, limit = request["port"], request["silence"]
    end = time.monotonic() + 10
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
            break
        except OSError:
            if time.monotonic() > end:
                raise Refusal("machine_not_ready", "The SSH server did not open the reverse forward.") from None
            time.sleep(0.2)
    mine = request["generation"]
    publish(root, port, mine)
    emit(dict(ready=True))
    last, rest = time.monotonic(), b""

    notes = queue.SimpleQueue()

    def answer(asked):
        emit(dict(perform(asked), id=asked["id"]))

    def write_notes():
        while True:
            answer(notes.get())

    # Each operation has its own thread, but a later note replaces an earlier one. Only one thread writes notes.
    threading.Thread(target=write_notes, daemon=True).start()
    try:
        while time.monotonic() - last < limit:
            if not tunnel_state(root).get("port"):
                publish(root, port, mine)  # The PC counts this tunnel as up, so the file must say the same.
            if select.select([0], [], [], 1)[0]:
                data = os.read(0, 1 << 16)
                if not data:
                    break
                last = time.monotonic()
                *lines, rest = (rest + data).split(b"\n")
                for line in lines:
                    if not line:
                        emit(dict(beat=True))
                    elif (asked := json.loads(line))["op"] == "note":
                        notes.put(asked)
                    else:
                        threading.Thread(target=answer, args=(asked,), daemon=True).start()
    finally:
        withdraw(root, mine)
    return dict(ended=True)


class Forwarder:
    """A port that stays the same for the whole life of a runner.

    Every reconnect of the tunnel gets a new port, because a dead SSH session can hold the old one for many minutes.
    The client keeps its address and never sees that. Without a tunnel its connection waits here, so a turn survives
    any outage of the network or the PC. The bytes stay encrypted from the client to the PC.
    """

    def __init__(self, root):
        self.root = root
        self.server = socket.create_server(("127.0.0.1", 0), backlog=64)
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                near, _ = self.server.accept()
            except OSError:
                time.sleep(0.1)
                continue
            threading.Thread(target=self.serve, args=(near,), daemon=True).start()

    def connect(self, near):
        while True:
            state = tunnel_state(self.root)
            if not state.get("port") and time.time() - state.get("down_since", state.get("at", 0)) > OUTAGE_S:
                return None, None
            if state.get("port"):
                with contextlib.suppress(OSError):
                    return socket.create_connection(("127.0.0.1", state["port"]), timeout=5), state["generation"]
            # The client speaks first, so readable data is normal. An empty read means that it gave up.
            if select.select([near], [], [], 0.5)[0]:
                if not near.recv(1, socket.MSG_PEEK):
                    return None, None
                time.sleep(0.5)

    def serve(self, near):
        far = None
        try:
            far, generation = self.connect(near)
            if far is None:
                return
            far.settimeout(None)
            done = threading.Event()

            def copy(source, sink):
                try:
                    while data := source.recv(65536):
                        sink.sendall(data)
                    sink.shutdown(socket.SHUT_WR)
                except OSError:
                    done.set()
                finally:
                    if source is far:
                        done.set()

            for pair in ((near, far), (far, near)):
                threading.Thread(target=copy, args=pair, daemon=True).start()
            # A replaced or silent tunnel never closes this connection by itself. Close it, so the client asks again.
            while not done.wait(1):
                state = tunnel_state(self.root)
                if not state.get("port") or state["generation"] != generation:
                    break
        except OSError:
            pass
        finally:
            for end in (near, far):
                if end is not None:
                    with contextlib.suppress(OSError):
                        end.shutdown(socket.SHUT_RDWR)
                    end.close()


# --- workers and turns -------------------------------------------------------------------------------------------


def worker_folder(root, worker, create=False):
    if not re.fullmatch("[0-9a-f]{32}", worker):
        raise Refusal("validation_error", "Invalid worker id.")
    folder = root / "workers" / worker
    if create:
        private(root / "workers")
        private(folder)
        private(folder / "turns")
    return folder


def workers_of(root):
    """[(folder, its note)] of every worker that is not closed, oldest first."""
    rows = []
    for folder in (root / "workers").glob("*"):
        if re.fullmatch("[0-9a-f]{32}", folder.name) and not (folder / "closed").exists() and turns_of(folder):
            note = read_json(folder / "worker.json")
            rows.append((note.get("at") or folder.stat().st_mtime, folder, note))
    return [(folder, note) for _, folder, note in sorted(rows, key=lambda row: (row[0], row[1]))]


def name_of(folder, note):
    return note.get("name") or folder.name[:8]  # A worker of an earlier version has its name only on the PC.


def called(root, name):
    found = [folder.name for folder, note in workers_of(root) if name_of(folder, note) == name]
    if not found:
        raise Refusal("unknown_id", f"No worker {name} is on this machine.")
    return found[-1]


def claim(root, folder, request):
    """Take the name of a new worker. Caller holds names.lock, so two leads cannot take one name at once.

    A worker that the PC has closed while this machine was away gives its name back here.
    """
    for other, note in workers_of(root):
        if other.name == request.get("replaces"):
            (other / "closed").touch(mode=0o600)
        elif other != folder and note.get("name") == request["name"] and not request.get("follows"):
            by = note.get("by") or {}
            who = f"by {by.get('worker') or 'a person'} on {by.get('machine')}" if by else "by the PC"
            text = f"The name {request['name']} is in use on this machine, started {who}. Take another name."
            raise Refusal("name_in_use", text)
    # The caller chose this machine for its free room. Somebody else can have taken that in the meantime.
    if request.get("room") is not None and units(root) > request["room"]:
        raise Refusal("machine_busy", "Another worker started here a moment ago. Choose again.")
    keys = ("name", "by", "lead", "weight", "took_over")
    kept = {key: request.get(key) for key in keys}
    if request.get("follows"):
        kept["by"] = None  # A worker of an earlier version. Whoever writes to it now did not start it.
    write(folder / "worker.json", json.dumps(dict(kept, at=time.time())))


def units(root):
    """How much runs here. Reads only: a caller can hold the lock of one worker, and must not wait for another's."""
    total = 0
    for folder, note in workers_of(root):
        if works(folder):
            total += note.get("weight") or HEAVY
    return total


def works(folder):
    last = turns_of(folder)[-1][2]
    return read_json(last / "state.json").get("state") not in FINAL and (
        alive(read_json(folder / "runner.json")) or time.time() - last.stat().st_mtime < STARTS_S
    )


def line_of(root, worker):
    """This worker and those that it took over from, one after the other."""
    found = []
    while worker and worker not in found:
        found.append(worker)
        worker = read_json(root / "workers" / worker / "worker.json").get("took_over")
    return found


def company(root, folder, request, workdir):
    """The names of others that work in this folder now. Caller holds names.lock, so no start slips in between.

    Workers of one line of handovers never work there together: each of them would do the work of the others again.
    """
    names, place = [], os.path.realpath(workdir)
    line, handover = {*line_of(root, folder.name), *line_of(root, request.get("took_over"))}, request.get("handover")
    for other, note in workers_of(root):
        if other == folder or not works(other):
            continue
        if os.path.realpath(read_json(turns_of(other)[-1][2] / "request.json").get("workdir") or "/") != place:
            continue
        name = name_of(other, note)
        if line.intersection(line_of(root, other.name)):
            text = f"{name} works in {workdir} now, and nothing was started beside it. Go on with {name}: wait for it, "
            raise Refusal("validation_error", text + "send to it, or kill it first.", reason="folder in use")
        if handover and "took_over" not in note:
            text = f"{name} works in {workdir} now. An earlier version started it, so it can be a handover of the same "
            text += "worker, and nothing was started beside it. Wait for it. If it has another task, start with run."
            raise Refusal("validation_error", text, reason="folder in use")
        names.append(name)
    return names


def group():
    """(own name, names of all machines) of the group that the owner's PC keeps on this machine."""
    top = Path.home() / GROUP
    return tail(top / "name", 200).strip(), sorted(read_json(top / "pairs"))


def turns_of(folder):
    """[(sequence, id, path)] in the order of submission."""
    found = []
    for path in (folder / "turns").glob("[0-9]*-*"):
        number, _, name = path.name.partition("-")
        if number.isdigit():
            found.append((int(number), name, path))
    return sorted(found)


def events(path):
    """Complete lines of an event stream. The client writes one JSON object for each event."""
    try:
        with open(path, "rb") as stream:
            for line in stream:
                if line.endswith(b"\n"):
                    try:
                        data = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(data, dict):
                        yield data
    except OSError:
        return


def thread_of(folder):
    """The conversation of this worker, from its newest turn that has one."""
    for _, _, path in reversed(turns_of(folder)):
        for data in events(path / "events.jsonl"):
            if data.get("type") == "thread.started" and re.fullmatch(
                r"[A-Za-z0-9][\w.-]{0,199}", str(data.get("thread_id"))
            ):
                return data["thread_id"]
    return None


def runs(folder):
    """Whether a runner owns this worker. Caller holds the worker's lock.

    A runner holds this kernel lock from before its own start until its end. Whatever dies in between, the answer
    is right: no file has to be written for it.
    """
    with open(folder / "runner.lock", "a") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def launch(root, folder, program):
    """Start a runner. Caller holds the worker's lock and has seen that none runs."""
    with open(folder / "runner.lock", "a") as owner, open(folder / "runner.log", "ab") as log:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The child shares this open file, and with it the lock. It keeps it even if we end right here.
        subprocess.Popen(
            [sys.executable, "-I", str(program), "run", str(root), str(folder), str(owner.fileno())],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            cwd="/",
            start_new_session=True,
            pass_fds=(owner.fileno(),),
        )


def end_orphans(folder):
    """End what a killed runner left of its turn. Caller holds the lock and has seen that no runner lives.

    Select live programs carrying the turn id. After a reported end, also match the recorded client identity. Returns the processes that do not end.
    """
    stuck = []
    for _, name, path in turns_of(folder):
        state = read_json(path / "state.json")
        if not state or state.get("state") in FINAL:
            continue
        # After a reported end only the client must go. Its programs may stay, as after every finished turn.
        reported, end = bool(conclusion(path)), time.monotonic() + ORPHANS_S
        while True:
            if reported:
                child, left = state.get("child"), {}
                if alive(child) and type(pid := child.get("pid")) is int and pid > 1 and pid != os.getpid():
                    if has_turn_mark(pid, {f"{TURN_ENV}={name}".encode()}):
                        left[pid] = child["start"]
            else:
                left = marked(name)
            if not left or time.monotonic() > end:
                break
            signal_all(left, signal.SIGKILL)
            time.sleep(0.05)
        stuck += left
    return sorted(stuck)


def settle(folder, keep=None):
    """Give every open turn of a dead runner its final state. Caller holds the lock. False if a runner lives.

    Two clients must never work in one conversation, so nothing new starts before the old processes are gone.
    """
    if runs(folder):
        return False
    if left := end_orphans(folder):
        text = f"The runner of an earlier turn was killed, and its processes do not end: {', '.join(map(str, left))}."
        raise Refusal("machine_not_ready", text)
    for _, name, path in turns_of(folder):
        state = read_json(path / "state.json")
        if state.get("state") not in FINAL and name != keep:
            write(path / "state.json", json.dumps(dict(closing_state(path, state), ended_at=time.time())))
    return True


def closing_state(path, state):
    """What became of an open turn whose runner is gone."""
    if not state:
        return dict(state="dropped")
    # A runner of an earlier version wrote no boot id. Then only its client can tell the boot.
    boot = state.get("boot") or (state.get("child") or {}).get("boot")
    # A full disk can stop the runner from writing the end of a turn. The client's own events still tell it.
    end = conclusion(path)
    if end:
        return {**state, **end, "state": "finished", "exit_code": 0 if end["terminal"] == "completed" else 1}
    return dict(state, state="interrupted", restarted=bool(boot and boot != boot_id()))


def conclusion(path):
    """The end of a turn as the client reported it."""
    end = {}
    for data in events(path / "events.jsonl"):
        if data.get("type") == "turn.completed":
            end = dict(terminal="completed", usage=data.get("usage"))
        elif data.get("type") == "turn.failed":
            error = data.get("error")
            end = dict(terminal="failed", error=str(error.get("message") if isinstance(error, dict) else "")[:2000])
    return end


def outcome(path, seq, name, running):
    state = read_json(path / "state.json")
    if state.get("state") not in FINAL:
        state = dict(state, state=state.get("state", "queued")) if running else closing_state(path, state)
    keys = (
        "state",
        "started_at",
        "ended_at",
        "exit_code",
        "terminal",
        "error",
        "usage",
        "workdir",
        "restarted",
        "lead_deadline",
        "lead_expired",
    )
    return dict({key: state[key] for key in keys if key in state}, id=name, seq=seq)


def view(folder, wanted, cursor=None, want_events=False, room=None):
    """One consistent look. Without the lock, a turn that starts meanwhile could seem to have no runner."""
    if not folder.is_dir():
        return dict(id=folder.name, exists=False, turns=[], disk=disk_of(folder.parent.parent))
    with locked(folder):
        # What the PC hears must stay true: nothing of a cut turn goes on, and a dropped one cannot start late.
        with contextlib.suppress(OSError, Refusal):
            settle(folder)
        return snapshot(folder, wanted, cursor, want_events, room)


def snapshot(folder, wanted, cursor=None, want_events=False, room=None):
    """What became of the turns that the caller waits for, and only of those. Caller holds the lock.

    A conversation can have any number of older turns, and their answers must not take the place of a new one.
    `room` is what is left for answers and for events in this reply. The first answer always fits. A caller that names
    only its open turns therefore gets on with every look.
    """
    room = [ANSWER_CAP, EVENTS_ROOM] if room is None else room
    running = runs(folder)
    result = dict(id=folder.name, exists=True, turns=[], files=str(folder), disk=disk_of(folder.parent.parent))
    rows = [(outcome(path, seq, name, running), path) for seq, name, path in turns_of(folder)]
    for turn, path in rows:
        if turn["id"] not in wanted:
            continue
        if turn["state"] in FINAL:
            answer = path / "answer.md"
            size = answer.stat().st_size if answer.is_file() else 0
            if min(size, ANSWER_CAP) > room[0]:
                turn["later"] = True  # The next look brings it.
            else:
                room[0] -= min(size, ANSWER_CAP)
                if size:
                    with open(answer, "rb") as stream:
                        turn["answer"] = stream.read(ANSWER_CAP).decode("utf8", "replace")
                turn["answer_bytes"] = size
                turn["log_tail"] = tail(path / "err.log", 1500)
        result["turns"].append(turn)
    begun = [turn["id"] for turn, _ in rows if "started_at" in turn]
    if begun:
        paths = {turn["id"]: path for turn, path in rows}
        last = (tail(paths[begun[-1]] / "events.jsonl", 8192).rstrip("\n").rsplit("\n", 1) or [""])[-1]
        result["last_event"] = last if last.startswith("{") else ""
        result["last_log"] = tail(paths[begun[-1]] / "err.log", 500).strip().rsplit("\n", 1)[-1]
        if want_events and room[1] >= EVENTS_CAP:
            result["events"] = news_of(paths, begun, cursor or {})
            room[1] -= len(result["events"]["data"].encode())
    return result


def news_of(paths, begun, cursor):
    """The next complete lines of the event streams. Finish the stream that the caller was reading first."""
    name = cursor.get("turn") if cursor.get("turn") in begun else begun[-1]
    offset = cursor.get("offset", 0) if cursor.get("turn") == name else 0
    while True:
        data, offset = next_lines(paths[name] / "events.jsonl", offset)
        if data or name == begun[-1]:
            return dict(turn=name, offset=offset, data=data.decode("utf8", "replace"))
        name, offset = begun[begun.index(name) + 1], 0


def next_lines(path, offset):
    """(complete lines from this offset, offset after them). A line that is too long for a reply is left out."""
    with contextlib.suppress(OSError), open(path, "rb") as stream:
        while True:
            stream.seek(offset)
            data = stream.read(EVENTS_CAP)
            end = data.rfind(b"\n") + 1
            if end or len(data) < EVENTS_CAP:
                return data[:end], offset + end
            while part := stream.read(1 << 20):
                if (found := part.find(b"\n")) >= 0:
                    offset = stream.tell() - len(part) + found + 1
                    break
            else:
                return b"", offset  # Its end is not written yet.
    return b"", offset


def conversation(folder):
    """How long the conversation is: the client writes the tokens of each model request into its session file."""
    thread = thread_of(folder)
    places = (folder.parent.parent / "client-home" / "sessions").rglob(f"*{thread}*.jsonl") if thread else ()
    try:
        path = max(places, key=lambda p: p.stat().st_mtime, default=None)
    except OSError:
        path = None
    for line in reversed(tail(path, 1 << 20).splitlines() if path else ()):
        if '"token_count"' in line:
            with contextlib.suppress(ValueError, KeyError, TypeError):
                info = json.loads(line)["payload"]["info"]
                return dict(request_tokens=info["last_token_usage"]["input_tokens"])
    return {}


def op_poll(request):
    root = root_of(request)
    end = time.monotonic() + request.get("wait", 0)
    while True:
        rows, news, room = [], False, [ANSWER_CAP, EVENTS_ROOM]
        for want in request["workers"]:
            folder = worker_folder(root, want["id"])
            row = view(folder, want.get("open", ()), want.get("cursor"), want.get("events"), room)
            rows.append(row)
            news = news or not row["turns"] or any(turn["state"] in FINAL for turn in row["turns"])
            news = news or bool(row.get("events", {}).get("data"))
        left = end - time.monotonic()
        if news or left <= 0:
            for row in rows:
                row.update(conversation(worker_folder(root, row["id"])))
            return dict(workers=rows, tunnel=bool(tunnel_state(root).get("port")))
        time.sleep(min(0.3, left))


def op_list(request):
    """Every worker on this machine with its turns, whoever started it. `watch` waits for the end of one of them."""
    root = root_of(request)
    generation, child_turn = request.get("lead_generation"), request.get("child_turn")
    if generation or child_turn:
        for folder, _ in workers_of(root):
            if generation:
                follows = generation in line_of(root, folder.name)
            else:
                crew = read_json(folder / "crew.json")
                follows = any(isinstance(note, dict) and note.get("turn") == child_turn for note in crew.values())
            if follows:
                with locked(folder):
                    if runs(folder):
                        return dict(lead_active=True)
        return dict(lead_active=False)
    end = time.monotonic() + request.get("wait", 0)
    while request.get("watch") and time.monotonic() < end:
        rows = {name: view(worker_folder(root, name), {turn}) for name, turn in request["watch"].items()}
        if any(not row["turns"] or row["turns"][0]["state"] in FINAL for row in rows.values()):
            break
        time.sleep(max(0, min(1, end - time.monotonic())))
    names = request.get("names")
    rows = [
        listed(folder, note, bool(request.get("answer")))
        for folder, note in workers_of(root)
        if names is None or name_of(folder, note) in names
    ]
    tunnel, now = tunnel_state(root), time.time()
    down = None if tunnel.get("port") else max(0, now - (tunnel.get("down_since") or tunnel.get("at") or now))
    facts = dict(units=units(root), disk=disk_of(root), clock=now, tunnel_down_s=down)
    # The PC can close a worker that a lead still waits for. Its files stay, so it is not lost.
    facts["closed"] = [name for name in request.get("mine", ()) if (worker_folder(root, name) / "closed").exists()]
    return dict(workers=rows, **facts, **pressure(), **space(root))


def listed(folder, note, answer=False):
    with locked(folder):
        with contextlib.suppress(OSError, Refusal):
            settle(folder)
        row, running, turns = snapshot(folder, ()), runs(folder), []
        for seq, name, path in turns_of(folder)[-LISTED_TURNS:]:
            asked, kept = read_json(path / "request.json"), path / "answer.md"
            turn = outcome(path, seq, name, running)
            turn.update(by=asked.get("by"), refusal=read_json(path / "refusal.json") or None)
            turn["answer_bytes"] = kept.stat().st_size if kept.is_file() else 0
            turns.append(turn)
        if turns[-1]["state"] in FINAL:
            turns[-1]["log_tail"] = tail(path / "err.log", 1500)
            if kept.is_file():
                with open(kept, "rb") as stream:
                    said = stream.read(ANSWER_CAP if answer else 200).decode("utf8", "replace")
                turns[-1]["answer" if answer else "begins"] = said
        with contextlib.suppress(OSError), open(path / "prompt.md", encoding="utf8", errors="replace") as stream:
            row["prompt"] = stream.read(160)
    row.update({key: asked.get(key) for key in ("model", "effort", "workdir")}, turns=turns)
    row.update(conversation(folder))
    named = {key: note.get(key) for key in ("by", "lead", "at")}
    return dict(row, name=name_of(folder, note), named=bool(note.get("name")), **named)


def op_lookup(request):
    """Answer once and for all whether a turn exists. A missing turn is fenced, so a late copy cannot start."""
    root = root_of(request)
    worker = request["worker"] if request.get("worker") else called(root, request["called"])
    folder = worker_folder(root, worker, create=True)
    with locked(folder):
        found = any(name == request["turn"] for _, name, _ in turns_of(folder))
        if not found:
            private(folder / "fenced")
            (folder / "fenced" / request["turn"]).touch(mode=0o600)
    return dict(found=found, worker=view(folder, {request["turn"], *request.get("open", ())}))


def op_note(request):
    """The typed refusal of the gateway for a turn, from the PC. Here a lead on another machine can read it too."""
    root, turn = root_of(request), request["turn"]
    if not re.fullmatch("[0-9a-f]{32}", turn):
        raise Refusal("validation_error", "Invalid turn id.")
    path = next((root / "workers").glob(f"*/turns/[0-9]*-{turn}"), None)
    if path and request.get("refusal"):
        write(path / "refusal.json", json.dumps(request["refusal"]))
    elif path:
        (path / "refusal.json").unlink(missing_ok=True)
    return dict(noted=bool(path))


def op_start(request):
    root = root_of(request)
    if request.get("called"):
        request = dict(request, worker=called(root, request["called"]), name=request["called"], follows=True)
    folder = worker_folder(root, request["worker"], create=True)
    with locked(folder, "submission.lock"):
        return start_turn(root, folder, request)


def start_turn(root, folder, request):
    turn = request["turn"]
    if not re.fullmatch("[0-9a-f]{32}", turn):
        raise Refusal("validation_error", "Invalid turn id.")
    wanted = {turn, *request.get("open", ())}

    program = root / f"agent-{hashlib.sha256(SOURCE).hexdigest()[:16]}.py"
    if not program.is_file():
        write(program, SOURCE)

    def replayed():
        for _, name, path in turns_of(folder):
            if name == turn:
                # A copy that was cut off before its runner started left the turn behind. Nothing of it ran yet.
                fresh = not (path / "state.json").exists() and not (folder / "closed").exists()
                with contextlib.suppress(Refusal):
                    if settle(folder, turn if fresh else None) and fresh:
                        launch(root, folder, program)
                # The answer with these names can be the one that was lost.
                beside = read_json(path / "request.json").get("beside") or []
                return dict(replayed=True, worker=snapshot(folder, wanted), beside=beside)
        if (folder / "fenced" / turn).exists():
            raise Refusal("not_submitted", "This submission was given up before it reached the machine.")
        if (folder / "closed").exists():
            raise Refusal("worker_closing", "This worker is closed on the machine.")
        return None

    with locked(folder):
        if done := replayed():
            return done
    if request.get("handover"):
        request = taken_over(root, request)
    earlier = turns_of(folder)
    if request.get("follows") and not earlier:
        raise Refusal("worker_lost", "The files of this worker are gone from the machine.")
    if request.get("by"):
        request = from_lead(root, earlier, request)
    if request.get("lead") and len(group()[1]) < 2:
        text = "This machine is in no group with another one, so nobody can be led from here. "
        raise Refusal("validation_error", text + "On the PC: dot_bridge compute group NAME --join TEAM for each lease.")
    require_client(root, request.get("client"))
    workdir = Path(os.path.expanduser(request.get("workdir") or str(root / "work" / request["name"])))
    if not workdir.is_absolute():
        raise Refusal("validation_error", "workdir must be an absolute path on the machine.")
    try:
        os.umask(UMASK)  # Project files keep the permissions that this user normally gets.
        workdir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise Refusal("validation_error", f"Cannot use workdir {workdir}: {exc.strerror}.") from None
    finally:
        os.umask(0o077)
    if request.get("interrupt"):
        halt(folder, unless=turn)
    with locked(folder):
        if done := replayed():
            return done
        idle = settle(folder)
        rows = turns_of(folder)
        seq = rows[-1][0] + 1 if rows else 1
        # A folder appears under its final name complete or not at all.
        staged = folder / "turns" / f".new-{turn}"
        shutil.rmtree(staged, ignore_errors=True)
        private(staged)
        write(staged / "prompt.md", request["prompt"])
        keys = ("model", "effort", "timeout", "client", "force", "preferred", "by")
        kept = {key: request.get(key) for key in keys}
        kept.update(workdir=str(workdir), umask=UMASK)
        write(staged / "request.json", json.dumps(kept))
        with locked(root, "names.lock"):
            try:
                beside = company(root, folder, request, str(workdir))
            except Refusal:
                shutil.rmtree(staged, ignore_errors=True)
                raise
            if beside:
                write(staged / "request.json", json.dumps(dict(kept, beside=beside)))
            if not (folder / "worker.json").exists():
                claim(root, folder, request)
            if request.get("crew"):
                write(folder / "crew.json", json.dumps(request["crew"]))
            os.rename(staged, folder / "turns" / f"{seq:04d}-{turn}")
        if idle:
            launch(root, folder, program)
    # A parser error or a missing library shows at once. A long or a queued turn does not hold up the caller.
    end = time.monotonic() + (1.5 if idle else 0)
    now = dict(id=folder.name, exists=True, turns=[dict(id=turn, seq=seq, state="queued")])
    # From here on the turn runs. A failed look must not turn the answer into a refusal.
    with contextlib.suppress(Exception):
        now = view(folder, wanted)
        while time.monotonic() < end:
            now = view(folder, wanted)
            if now["turns"] and (now["turns"][-1]["state"] in FINAL or now.get("last_event")):
                break
            time.sleep(0.1)
    return dict(replayed=False, workdir=str(workdir), worker=now, beside=beside)


def taken_over(root, request):
    """A new worker in the folder of an old one. It gets pointers to the old answer and orders, not the conversation."""
    name = request["handover"]
    old = worker_folder(root, name if re.fullmatch("[0-9a-f]{32}", name) else called(root, name))
    if not turns_of(old):
        raise Refusal("worker_lost", "The files of the old worker are gone from the machine.")
    with locked(old):
        if not settle(old):
            raise Refusal(
                "validation_error", "The old worker still works in that folder. Wait for it, or kill it first."
            )
        paths = [path for _, _, path in turns_of(old)]
        last = read_json(paths[-1] / "request.json")
    workdir = request.get("workdir") or last["workdir"]
    note = read_json(old / "worker.json")
    title = name_of(old, note)
    text = f"You take over the work of {title} in {workdir}. That conversation became long, so you begin without it.\n"
    text += answer_of(paths)
    text += f"Its orders, the oldest first ({len(paths)}):\n  {paths[0] / 'prompt.md'}\n"
    if (left := len(paths) - LISTED_ORDERS) > 0:
        text += f"  ({left} older orders are not listed here. They are in {old / 'turns'})\n"
    text += "".join(f"  {path / 'prompt.md'}\n" for path in paths[1:][1 - LISTED_ORDERS :])
    for other, later in workers_of(root):
        if old.name in line_of(root, other.name)[1:]:
            text += f"{name_of(other, later)} has worked in this folder since then. "
            text += answer_of([path for _, _, path in turns_of(other)])
    with locked(old, "crew.lock"):
        crew = {key: row for key, row in read_json(old / "crew.json").items() if not row.get("told")}
    if crew:
        text += (
            f"It leads workers whose end nobody has read yet: {', '.join(f'worker/{key}' for key in sorted(crew))}. "
        )
        text += "They are yours now. machine wait tells their ends.\n"
    text += f"Read the last answer first, and look at the files themselves before you rely on it.\n{git_state(workdir)}"
    found = {key: request.get(key) or last.get(key) for key in ("model", "effort")}
    found.update({key: request.get(key) or note.get(key) for key in ("lead", "weight")})
    found["timeout"] = request.get("timeout") or last.get("timeout")  # A limit of the user holds for the work.
    prompt = f"{text}\nYour order:\n\n{request['prompt']}"
    return dict(request, **found, workdir=workdir, prompt=prompt, crew=crew, took_over=old.name)


def answer_of(paths):
    """Where the last answer is, and how the last turn ended if that answer is not from it."""
    given = [path for path in paths if (path / "answer.md").is_file()]
    text = f"Its last answer: {given[-1] / 'answer.md' if given else 'none'}\n"
    end = read_json(paths[-1] / "state.json")
    if end.get("terminal") != "completed":
        how = "failed" if end.get("state") == "finished" else end.get("state") or "never started"
        text += f"Its LAST TURN did not finish ({how}): {paths[-1]}. Its work can be half done.\n"
    elif given and given[-1] != paths[-1]:
        text += f"That answer is from an earlier turn. The last turn left none: {paths[-1]}\n"
    return text


def git_state(folder):
    """Branch, changed files and the last commits, or nothing outside of a git folder."""
    said = []
    for words in (("status", "--short", "--branch"), ("log", "-5", "--oneline")):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            argv = ["git", "-C", folder, *words]
            env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, env=env)
            if done.returncode == 0:
                out = done.stdout.decode("utf8", "replace")
                cut = "\n(more: run it yourself)" if len(out) > GIT_CAP else ""
                said.append(f"git {' '.join(words)}:\n{out[:GIT_CAP].rstrip()}{cut}\n")
    return "".join(said)


def from_lead(root, earlier, request):
    """Fill in what a lead does not know, and look first whether this machine can reach its model.

    For a start of the PC the PC does both. The lead gets no token and no way of its own: only the answer.
    """
    last = read_json(earlier[-1][2] / "request.json") if earlier else {}
    found = {key: request.get(key) or last.get(key) for key in ("model", "effort", "workdir", "timeout")}
    found["client"] = read_json(root / "setup.json").get("client")
    if not found["model"] or not found["effort"]:
        raise Refusal("validation_error", "Say which model and effort: --model MODEL --effort EFFORT.")
    ok, reason = reach(root, request.get("wait", 20))
    if not ok:
        text = "This machine cannot reach the model gateway on the PC, so nothing was started."
        raise Refusal("machine_tunnel_down", text, reason=reason)
    rows = read_json(root / "client-home" / "catalog.json").get("models") or []
    models = sorted(str(row.get("slug")) for row in rows if isinstance(row, dict))
    if models and found["model"] not in models:
        raise Refusal("validation_error", f"No model {found['model']}. Models here: {', '.join(models)}."[:480])
    return dict(request, **found)


def owns_runner(folder, mark):
    if not alive(mark):
        return False
    proc = Path("/proc") / str(mark["pid"])
    try:
        argv = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        return (
            len(argv) == 7
            and argv[1] == b"-I"
            and argv[3:6] == [b"run", os.fsencode(folder.parent.parent), os.fsencode(folder)]
            and argv[6].isdigit()
            and (proc / "fd" / os.fsdecode(argv[6])).samefile(folder / "runner.lock")
        )
    except OSError:
        return False


def halt(folder, unless=None):
    """End the running turn and drop queued ones. Signals reach only processes that are proven to be ours.

    Signals come first and files later, so a full disk cannot keep a job alive.
    """
    with locked(folder):
        if any(name == unless for _, name, _ in turns_of(folder)):
            return dict(stopped=False)  # A second copy of a request must not stop the turn that the first one started.
        running = runs(folder)
        states = [(name, read_json(path / "state.json").get("state")) for _, name, path in turns_of(folder)]
        current = next((name for name, state in states if state and state not in FINAL), None)
    end, told, mark = time.monotonic() + 15, None, {}
    while running:
        # A runner that has just started writes its proof first. Look again until it is there.
        mark = read_json(folder / "runner.json")
        if owns_runner(folder, mark) and told != mark["pid"]:
            told = mark["pid"]
            signal_all({told: mark["start"]}, signal.SIGTERM)
        if time.monotonic() > end:
            break
        time.sleep(0.1)
        with locked(folder):
            running = runs(folder)
    if running and owns_runner(folder, mark):
        signal_all(descendants(mark["pid"], mark["start"]) | {mark["pid"]: mark["start"]}, signal.SIGKILL)
    for _ in range(50):
        left = marked(current) if current else []
        if not left:
            break
        told = told or left
        signal_all(left, signal.SIGKILL)
        time.sleep(0.1)
    with contextlib.suppress(OSError, Refusal), locked(folder):
        settle(folder)
    return dict(stopped=bool(told and current))


def op_stop(request):
    root = root_of(request)
    # Closing leaves a mark even before the first start arrived, so a late start finds a closed worker.
    worker = called(root, request["called"]) if request.get("called") else request["worker"]
    folder = worker_folder(root, worker, create=bool(request.get("close")))
    if not folder.is_dir():
        return dict(stopped=False, processes_left=0)
    with locked(folder, "submission.lock"):
        through = request.get("through")
        if through is not None:
            turns = turns_of(folder)
            path = next((path for _, name, path in turns if name == through), None)
            if path and (prior := read_json(path / "stop.json")):
                return prior
            if not path or path != turns[-1][2]:
                raise Refusal("validation_error", "The worker changed before the stop arrived. Check machine status.")
        result = stop_work(folder, request)
        if through is not None:
            write(path / "stop.json", json.dumps(result))
        return result


def stop_work(folder, request):
    try:
        if request.get("close"):
            with locked(folder):
                (folder / "closed").touch(mode=0o600)
    finally:
        result = halt(folder)
    return dict(result, processes_left=len(marked(*(name for _, name, _ in turns_of(folder)))))


class Runner:
    """Owns the client process of one worker, one turn after the other."""

    def __init__(self, root, folder, owner):
        self.root, self.folder = root, folder
        # The open file with the lock that says that this worker has a runner. Our client must not inherit it.
        self.owner = owner
        os.set_inheritable(owner, False)
        self.stopping = False
        # Detached grandchildren come back to this process when their parents exit, so a stop can find them.
        ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)
        signal.signal(signal.SIGTERM, self.on_term)
        # A handler and not SIG_IGN: programs that the worker starts would inherit an ignored signal.
        for number in (signal.SIGHUP, signal.SIGINT):
            signal.signal(number, lambda *_: None)
        write(folder / "runner.json", json.dumps(proof(os.getpid())))
        self.forwarder = Forwarder(root)

    def on_term(self, *_):
        self.stopping = True

    def loop(self):
        while True:
            with locked(self.folder):
                path = None
                if not self.stopping:
                    for _, name, folder in turns_of(self.folder):
                        if not (folder / "state.json").exists():
                            path, turn = folder, name
                            break
                if path is None:
                    # Still under the lock: a new turn either sees this runner and is taken, or starts its own.
                    (self.folder / "runner.json").unlink(missing_ok=True)
                    os.close(self.owner)
                    return
                state = dict(state="running", started_at=time.time(), boot=boot_id())
                write(path / "state.json", json.dumps(state))
            try:
                self.execute(path, turn, state)
            except Exception as exc:  # A failed start must leave a final state, never a turn that seems to run.
                self.end_all(turn, None)
                state.update(state="finished", exit_code=None, error=f"{type(exc).__name__}: {exc}"[:500])
            state["ended_at"] = time.time()
            write(path / "state.json", json.dumps(state))

    def prompt(self, path, thread):
        """The first message, or a later one with what the model could not know."""
        rows = turns_of(self.folder)
        index = [row[2] for row in rows].index(path)
        text = (path / "prompt.md").read_text(encoding="utf8")
        earlier = [(row[2], read_json(row[2] / "state.json").get("state")) for row in rows[:index]]
        if thread:
            cut = earlier and earlier[-1][1] in ("interrupted", "stopped", "timed_out")
            return (NOTE if cut else "") + text
        # No conversation exists, so no earlier message ever reached the model.
        lost = [(p / "prompt.md").read_text(encoding="utf8") for p, state in earlier if state != "dropped"]
        return "\n\n".join([*lost, text])

    def execute(self, path, turn, state):
        request = read_json(path / "request.json")
        thread = thread_of(self.folder)
        client = require_client(self.root, request.get("client"))
        home = self.root / "client-home"
        base = f"https://127.0.0.1:{self.forwarder.port}/v1"
        provider = "model_providers.dot_bridge."
        settings = {
            provider + "base_url": base,
            provider + "model_catalog_url": base + "/codex/models",
            provider + "http_headers.x-dot-bridge-machine-turn": turn,
            "model_reasoning_effort": request["effort"],
        }
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CODEX_", "DOT_BRIDGE_"))}
        if request.get("preferred"):
            settings[provider + "http_headers.x-dot-bridge-preferred-model"] = request["model"]
        if request.get("force"):
            # A single-use pass. It travels in the environment, not in the command line.
            settings[provider + "env_http_headers.x-dot-bridge-force-once"] = "DOT_BRIDGE_FORCE_ONCE"
            env["DOT_BRIDGE_FORCE_ONCE"] = request["force"]
        env.update({"CODEX_HOME": str(home), "CODEX_CA_CERTIFICATE": str(home / "ca.pem"), TURN_ENV: turn})
        env["PATH"] = os.pathsep.join([str(self.root / "tools"), str(Path(client).parent), env.get("PATH", os.defpath)])
        if read_json(self.folder / "worker.json").get("lead"):
            settings.update(self.lead_tool(turn))
        argv = [client, "exec", *(["resume"] if thread else []), "--json", "--skip-git-repo-check"]
        argv += ["--dangerously-bypass-approvals-and-sandbox", "-m", request["model"], "-o", str(path / "answer.md")]
        for key, value in settings.items():
            argv += ["-c", f"{key}={json.dumps(value)}"]
        argv += [*([thread] if thread else []), "--", "-"]
        write(path / "input.md", self.prompt(path, thread) if thread else self.guide() + self.prompt(path, thread))
        state["workdir"] = request["workdir"]
        with (
            open(path / "input.md", "rb") as source,
            open(path / "events.jsonl", "ab") as out,
            open(path / "err.log", "ab") as err,
        ):
            for stream in (out, err):
                os.fchmod(stream.fileno(), 0o600)
            child = subprocess.Popen(
                argv,
                stdin=source,
                stdout=out,
                stderr=err,
                cwd=request["workdir"],
                env=env,
                start_new_session=True,
                umask=request["umask"],
            )
        state["child"] = proof(child.pid)
        by = request.get("by") or {}
        lead_end = time.monotonic() + LEAD_GRACE_S if by.get("worker") else None
        confirmed, probe = threading.Event(), None
        next_check = time.monotonic() + LEAD_CHECK_S
        if lead_end is not None:
            state["lead_deadline"] = time.time() + LEAD_GRACE_S
        write(path / "state.json", json.dumps(state))
        end = time.monotonic() + request["timeout"] if request.get("timeout") else None
        ended, swept = None, time.monotonic()
        while child.poll() is None:
            tick = time.monotonic()
            if lead_end is not None:
                if confirmed.is_set():
                    confirmed.clear()
                    lead_end = tick + LEAD_GRACE_S
                    state["lead_deadline"] = time.time() + LEAD_GRACE_S
                    write(path / "state.json", json.dumps(state))
                if tick >= next_check and (probe is None or not probe.is_alive()):
                    next_check = tick + LEAD_CHECK_S
                    probe = threading.Thread(target=self.check_lead, args=(by, confirmed, turn), daemon=True)
                    probe.start()
            if self.stopping:
                ended = "stopped"
            elif lead_end is not None and tick >= lead_end:
                state["lead_expired"] = True
                ended = "timed_out"
            elif end and time.monotonic() > end:
                ended = "timed_out"
            if ended:
                self.end_all(turn, child)
                break
            time.sleep(0.2)
            if time.monotonic() - swept > 10:
                self.reap(child.pid)
                swept = time.monotonic()
        state.update(state=ended or "finished", exit_code=child.returncode, terminal=None)
        state.update(conclusion(path))

    def check_lead(self, by, confirmed, turn):
        # SSH can wait through a tunnel outage. Only a positive answer moves the
        # runner's monotonic deadline, and the runner never waits for this probe.
        tools = str(self.root / "tools")
        if tools not in sys.path:
            sys.path.insert(0, tools)
        try:
            import machine_crew
        except ImportError:
            return
        try:
            identity = dict(lead_generation=by["generation"]) if by.get("generation") else dict(child_turn=turn)
            seen = machine_crew.ask(by["machine"], "list", names=[by["worker"]], **identity)
        except (machine_crew.Problem, OSError):
            return
        if "lead_active" in seen:
            if seen["lead_active"]:
                confirmed.set()
            return
        # Earlier machine tools return the named worker list.
        for worker in seen.get("workers", ()):
            if worker["name"] == by["worker"] and worker["id"] == by.get("generation", worker["id"]):
                if any(t["state"] == "running" for t in worker["turns"]):
                    confirmed.set()
                return

    def guide(self):
        """What a lead must know before its first order: the commands, the machines, and to wait in a loop."""
        if not read_json(self.folder / "worker.json").get("lead"):
            return ""
        own, names = group()
        sys.path.insert(0, str(self.root / "tools"))
        from machine_rules import LEAD

        others = ", ".join(name for name in names if name != own)
        return LEAD.format(command=f"{shlex.quote(str(self.root / 'tools' / 'dot_bridge'))} machine", others=others)

    def lead_tool(self, turn):
        """The same commands as one tool of the client. It hands its own tools only a few variables, so name the turn."""
        tool = "mcp_servers.dot_bridge_machines."
        return {
            tool + "command": sys.executable,
            tool + "args": ["-IB", str(self.root / "tools" / CREW), "mcp"],
            tool + "env." + TURN_ENV: turn,
            tool + "tool_timeout_sec": 7200,
        }

    @staticmethod
    def reap(child):
        """Collect adopted processes that ended. The client itself belongs to its Popen object."""
        me = os.getpid()
        for pid, row in table().items():
            if row[1] == me and row[0] == "Z" and pid != child:
                with contextlib.suppress(OSError):
                    os.waitpid(pid, os.WNOHANG)

    def end_all(self, turn, child):
        if child is not None and child.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(child.pid, signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(3)
        end = time.monotonic() + 8
        while time.monotonic() < end:
            left = descendants(os.getpid()) | marked(turn)
            if not left:
                break
            signal_all(left, signal.SIGKILL)
            time.sleep(0.05)
            self.reap(child.pid if child else 0)
            if child is not None:
                child.poll()
        if child is not None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(2)


# --- preparation and check ---------------------------------------------------------------------------------------


def op_prepare(request):
    """Bring the private client folder up to date and prove the way to the model. Starts no work."""
    root = root_of(request)
    if request.get("tools"):
        put_tools(root, request["tools"])
        if read_json(root / "setup.json") != (setup := dict(client=request.get("client"))):
            write(root / "setup.json", json.dumps(setup))
    home = private(root / "client-home")
    for name, key in (("ca.pem", "ca"), ("config.toml", "config")):
        text = request[key].replace("@HOME@", json.dumps(str(home))[1:-1])
        if digest(home / name) != hashlib.sha256(text.encode()).hexdigest():
            write(home / name, text)
    if request.get("token"):
        write(home / "token", request["token"])
    try:
        token_digest = hashlib.sha256(machine_token(home)).hexdigest()
    except OSError:
        token_digest = None
    if not token_digest or token_digest != request["token_sha256"]:
        return dict(token_needed=True)
    client = require_client(root, request.get("client"))
    ok, reason = reach(root, request.get("wait", 20))
    if not ok:
        raise Refusal("machine_tunnel_down", "The machine cannot reach the model gateway on the PC.", reason=reason)
    catalog = home / "catalog.json"
    if not catalog.is_file() or time.time() - catalog.stat().st_mtime > 3600:
        version = verified_client_version(root, Path(client))
        try:
            path = "/v1/codex/models" + (f"?client_version={version}" if version else "")
            status, body = ask(root, path, request.get("catalog_wait", 60))
            rows, reason = json.loads(body).get("models") if status == 200 else None, "catalog"
        except (OSError, http.client.HTTPException):
            rows, reason = None, "no tunnel"  # It was cut after the first question.
        except ValueError:
            rows, reason = None, "catalog"
        if rows:
            write(catalog, body)
        elif not catalog.is_file():
            raise Refusal("machine_tunnel_down", "The gateway gave the machine no model list.", reason=reason)
    return dict(ready=True, client=client)


def put_tools(root, tools):
    """`dot_bridge machine ...` for the workers here: the same commands as on the PC, for the machines of the group."""
    folder = private(root / "tools")
    shim = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -IB {shlex.quote(str(folder / CREW))} "$@"\n'
    for name, text in {**tools, "machine_agent.py": SOURCE.decode(), "dot_bridge": shim}.items():
        if text and digest(folder / name) != hashlib.sha256(text.encode()).hexdigest():
            write(folder / name, text, 0o700 if name == "dot_bridge" else 0o600)
    known = Path.home() / PLACES / root.name
    if known.resolve() != root.resolve():  # Another --dir. A lead elsewhere looks only in the usual place.
        with contextlib.suppress(OSError):
            known.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            known.unlink(missing_ok=True)
            known.symlink_to(root)


def pressure():
    memory = dict(re.findall(r"^(MemTotal|MemAvailable):\s+(\d+)", tail("/proc/meminfo", 65536), re.M))
    known = memory.get("MemTotal") and "MemAvailable" in memory and int(memory["MemTotal"])
    used = 100 * (1 - int(memory["MemAvailable"]) / int(memory["MemTotal"])) if known else None
    # The ones that its workers may use, not all of the host.
    return dict(load_1m=os.getloadavg()[0], memory_used_percent=used, cpus=len(os.sched_getaffinity(0)))


def space(root):
    found = os.statvfs(root)
    return dict(free_mb=found.f_bavail * found.f_frsize >> 20)


def sshd_lines(path, depth=0):
    """Settings before the first Match block, in the order in which sshd reads them. The first value counts."""
    for line in Path(path).read_text(errors="replace").splitlines():
        words = line.replace("=", " ", 1).split()
        key = words[0].lower() if words else ""
        if key == "match":
            return
        if key == "include" and depth < 4:
            for part in (found for word in words[1:] for found in sorted(glob.glob(os.path.join("/etc/ssh", word)))):
                with contextlib.suppress(OSError):
                    yield from sshd_lines(part, depth + 1)
        elif len(words) > 1:
            yield key, words[1]


def sshd_setting(name, default):
    """One setting of the SSH server that serves this session. None when its files cannot be read."""
    config, pid = "/etc/ssh/sshd_config", os.getppid()
    while pid > 1 and (seen := process(pid)):
        try:
            words = Path(f"/proc/{pid}/cmdline").read_text(errors="replace").replace("\0", " ").split()
        except OSError:
            break
        if any("sshd" in word for word in words[:2]) and "-f" in words[:-1]:
            config = words[words.index("-f") + 1]
            break
        pid = seen[1]
    try:
        return next((value for key, value in sshd_lines(config) if key == name.lower()), default)
    except OSError:
        return None


def op_check(request):
    root = root_of(request)
    path, complete, version = select_client(root, request.get("client"))
    logind = "\n".join(
        tail(p, 1 << 16) for p in ["/etc/systemd/logind.conf", *glob.glob("/etc/systemd/logind.conf.d/*")]
    )
    ok, reason = (
        reach(root, request.get("wait", 0)) if (root / "client-home" / "token").is_file() else (False, "not set up")
    )
    return dict(
        **pressure(),
        **space(root),
        dir=str(root),
        python=platform.python_version(),
        architecture=platform.machine(),
        client=path,
        client_version=version or None,
        companion=complete,
        gateway=ok,
        gateway_reason=reason,
        client_alive_interval=sshd_setting("ClientAliveInterval", "0"),
        ends_user_processes=bool(re.search(r"(?m)^\s*KillUserProcesses\s*=\s*(yes|true|1)", logind)),
        clock=time.time(),
    )


def op_install(request):
    """Only on an explicit order: the client and its companion from the given release, checked by digest."""
    root = root_of(request)
    files = request["files"].get(platform.machine())
    if not files:
        raise Refusal("machine_client_missing", f"No client release is known for {platform.machine()}.")
    target = private(root / "bin")
    release_id = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    installed = target / release_id
    with locked(target, "install.lock"):
        # A killed download never becomes current. Its successor can reclaim its staging space.
        stage = target / ".installing"
        if stage.exists():
            shutil.rmtree(stage)
        private(stage)
        try:
            download_pair(files, stage)
            if installed.is_dir():
                # Reinstalling the same release also repairs damaged executables.
                for item in files:
                    (stage / item["name"]).replace(installed / item["name"])
            else:
                stage.rename(installed)
            pointer = target / ".next"
            pointer.unlink(missing_ok=True)
            pointer.symlink_to(installed.name)
            pointer.replace(target / "current")
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    return dict(installed=str(installed / CLIENT), version=client_version(str(installed / CLIENT)))


def download_pair(files, target):
    for item in files:
        archive = target / (".download-" + item["name"])
        try:
            seen = hashlib.sha256()
            with urllib.request.urlopen(item["url"], timeout=60) as source, open(archive, "wb") as out:
                while data := source.read(1 << 20):
                    seen.update(data)
                    out.write(data)
            if seen.hexdigest() != item["sha256"]:
                raise Refusal("machine_not_ready", f"The digest of {item['name']} differs. Nothing was installed.")
            with tarfile.open(archive) as bundle:
                member = next((m for m in bundle if m.isfile() and Path(m.name).name.startswith(item["name"])), None)
                if member is None:
                    raise Refusal("machine_not_ready", f"The release holds no {item['name']}.")
                staged = target / item["name"]
                with bundle.extractfile(member) as source, open(staged, "wb") as out:
                    shutil.copyfileobj(source, out)
            os.chmod(staged, 0o700)
        except (OSError, tarfile.TarError) as exc:
            raise Refusal("machine_not_ready", f"Could not download {item['name']}: {exc}") from None
        finally:
            archive.unlink(missing_ok=True)


OPS = {
    "check": op_check,
    "install": op_install,
    "list": op_list,
    "lookup": op_lookup,
    "note": op_note,
    "poll": op_poll,
    "prepare": op_prepare,
    "start": op_start,
    "stop": op_stop,
    "tunnel": op_tunnel,
}


def perform(request):
    """One operation, with a typed answer in every case."""
    try:
        return dict(result=OPS[request["op"]](request))
    except Refusal as exc:
        return dict(error=exc.payload)
    except Exception as exc:
        return dict(error=dict(code="machine_not_ready", message=f"{request['op']}: {type(exc).__name__}: {exc}"))


def main():
    global UMASK
    UMASK = os.umask(0o077)
    if sys.argv[1:2] == ["run"]:
        Runner(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4])).loop()
        return
    request = json.loads(sys.stdin.buffer.readline())
    if sys.version_info < (3, 10):  # noqa: UP036 - the PC does not choose the interpreter of the machine
        emit(dict(error=dict(code="machine_not_ready", message="The machine needs Python 3.10 or newer.")))
        return
    emit(dict(hello=True))
    emit(perform(request))


if __name__ == "__main__":
    main()
