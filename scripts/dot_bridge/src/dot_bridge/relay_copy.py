# SPDX-License-Identifier: 0BSD
"""The relay way of `compute copy` on the two machines (copy_peer), with Linux and the standard library only.

The source makes a few pairs at the public relay and holds a podnet node for each of them, in front of a private
socket. The target opens connections to them. Everything here belongs to one copy: a second process waits for the end
of the working one, also for a kill, and then ends podnet, gives the pairs back and deletes the private folder. Only
podnet itself stays, in the cache folder under its digest."""

import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PLACES = 64  # Default for relay nodes. The listening socket opens before the nodes start.
SHARE = 4  # Connections for each pair. Several pairs are faster than one with many connections.
MOST = 16  # More connections than this get slower.
PART, FILES = 4 << 20, 64  # What makes one more connection worth its start.
READY_S = 20
TRY_S = 6  # The node has said that it is there, so only a short trouble is waited for.
ANSWER_S = 25
CLOSE_S = 3  # podnet gives its place back only when it ends by itself.
FOLDER = f"dot-bridge-copy-{os.getuid()}-"
PR_SET_PDEATHSIG, PR_SET_CHILD_SUBREAPER = 1, 36


class Unreached(OSError):
    """This way did not come up and no byte of the copy has moved, so another way can take it."""


def told(text):
    return " ".join((text.strip().splitlines() or ["it gave no reason"])[-1].split())[:300]


def connections(asked, sizes=None):
    """As many as were asked for. Else the most, and no more than the files need to be under way at once."""
    if asked:
        return min(MOST, asked)
    processors = len(os.sched_getaffinity(0))
    most = MOST if processors > 2 else 2 * processors
    if sizes is None:
        return most
    return max(1, min(most, max(-(-sum(sizes) // PART), -(-len(sizes) // FILES))))


# --- the program and the private folder ----------------------------------------------------------------------


def cache():
    folder = Path.home() / ".cache/dot-bridge"
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise Unreached(f"podnet has no place in the home folder: {exc}") from None
    return folder


def podnet(sha256, sources, busy):
    """podnet by its digest, checked before each copy. `busy` is called while it downloads."""

    def right(path):
        with contextlib.suppress(OSError), path.open("rb") as file:
            return digest_of(file) == sha256

    if (machine := os.uname().machine) != "x86_64":
        raise Unreached(f"podnet is built for x86_64, and this machine is {machine}")
    path = cache() / f"podnet-{sha256}"
    if right(path):
        return path
    with one_download(busy) as lock:
        new, why = path.with_suffix(".part"), "no source"
        # The one before can have brought it, also one whose helper was killed: curl goes on alone and holds the lock.
        if right(path):
            return path
        try:
            for source in [None, *sources]:
                if source:
                    why = download(source, new, lock, busy)
                if right(new):
                    new.chmod(0o700)
                    os.replace(new, path)
                    return path
        finally:
            new.unlink(missing_ok=True)
    raise Unreached(f"podnet could not be downloaded: {why}")


@contextlib.contextmanager
def one_download(busy):
    """One at a time on this machine, so the unfinished file has one name and is never left twice. The lock is on the
    folder and passes to curl."""
    lock = os.open(cache(), os.O_RDONLY | os.O_DIRECTORY)
    try:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                busy()
                time.sleep(0.2)
        yield lock
    finally:
        os.close(lock)


def download(source, new, lock, busy):
    """Bring one file. curl ends by itself if it gets less than 20 kB a second for 30 seconds. Returns what was wrong."""
    limits = ["--proto", "=https", "--proto-redir", "=https", "--connect-timeout", "20"]
    limits += ["--speed-limit", "20000", "--speed-time", "30"]
    argv = ["curl", "-fsSL", *limits, "-H", "Accept: application/octet-stream", "-o", str(new), source]
    quiet = dict.fromkeys(("stdin", "stdout"), subprocess.DEVNULL)
    try:
        child = subprocess.Popen(argv, stderr=subprocess.PIPE, pass_fds=(lock,), **quiet)
    except FileNotFoundError:
        raise Unreached("podnet could not be downloaded: curl is not installed") from None
    with child.stderr:
        while child.poll() is None:
            busy()
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(5)
        return told(child.stderr.read().decode(errors="replace")) if child.returncode else "its digest is wrong"


def digest_of(file):
    """hashlib.file_digest came with Python 3.11, and a machine can have 3.10."""
    whole = hashlib.sha256()
    while part := file.read(1 << 20):
        whole.update(part)
    return whole.hexdigest()


def environment(folder):
    return {**os.environ, "PODNET_STATE_DIR": str(folder / "state")}


@contextlib.contextmanager
def held(folder):
    """The lock says that somebody still looks after the folder. It is shared by the two processes of one copy."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def places():
    shm = Path("/dev/shm")
    return [shm, cache()] if shm.is_dir() and os.access(shm, os.W_OK | os.X_OK) else [cache()]


def sweep(program):
    """What an earlier copy left when both of its processes were killed at once."""
    for place in places():
        for folder in place.glob(FOLDER + "*"):
            with contextlib.suppress(OSError):
                info = folder.lstat()
                if info.st_uid != os.getuid():
                    continue
                age = time.time() - info.st_mtime
                # Pair records and target names only appear after the keeper holds the lock.
                # They remain evidence of initialization if the wall clock steps back.
                if age > 5 or (age < 0 and ((folder / "names").is_file() or (folder / "state/relay").is_dir())):
                    with held(folder):
                        tidy(program, folder)


def running(program, verb, names):
    marks = [f"{program}\0relay\0{verb}\0{name}\0".encode() for name in names]
    for pid in filter(str.isdigit, os.listdir("/proc")):
        with contextlib.suppress(OSError):
            line = Path(f"/proc/{pid}/cmdline").read_bytes()
            if any(mark in line for mark in marks):
                yield int(pid)


def finish(program, verb, names, patience):
    for number, seconds in ((None, patience), (signal.SIGTERM, 2), (signal.SIGKILL, 2)):
        until = time.monotonic() + seconds
        for pid in running(program, verb, names) if number else ():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, number)
        while (left := list(running(program, verb, names))) and time.monotonic() < until:
            reap()
            time.sleep(0.02)
        if not left:
            return


def reap():
    with contextlib.suppress(ChildProcessError):
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass


def tidy(program, folder):
    """End what belongs to this folder. The name of a pair is unique, so nothing of another copy can match."""
    own = [file.stem.removeprefix("pair-") for file in folder.glob("state/relay/pair-*.json")]
    with contextlib.suppress(FileNotFoundError):
        finish(program, "connect", (folder / "names").read_text().split(), CLOSE_S)
    if own:
        with ThreadPoolExecutor(len(own)) as pool:
            list(pool.map(lambda name: give_back(program, folder, name), own))
        # Stop tells operators to end their sessions. Reap any older or unresponsive node afterwards.
        finish(program, "node", own, 0)
    shutil.rmtree(folder, ignore_errors=True)


def give_back(program, folder, name):
    quiet = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run([str(program), "relay", "stop", name, "-q"], env=environment(folder), timeout=15, **quiet)


def guarded(program, work):
    """Run `work(folder, leave)` in a second process and tidy up after it. It never returns.

    This first process is the one that SSH started and waits for. It takes the orphans of the second one, so that no
    dead process stays in a container whose first process does not collect them."""
    os.umask(0o077)
    sweep(program)
    folder = Path(tempfile.mkdtemp(prefix=FOLDER, dir=places()[0]))
    (folder / "state").mkdir()
    libc = ctypes.CDLL(None)
    with held(folder):
        libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
        ours, theirs = os.pipe()
        worker = os.fork()
        if worker == 0:
            os.close(theirs)
            leaving = threading.Lock()

            def leave(code):
                """Each end of this process comes here. The keeper tidies up, and without it this one does."""
                leaving.acquire()
                # The keeper's exit closes its pipe before the kernel necessarily
                # updates our parent PID. EOF stays readable for every exit path.
                if select.select([ours], [], [], 0)[0]:
                    tidy(program, folder)
                os._exit(code)

            threading.Thread(target=lambda: (os.read(ours, 1), leave(75)), daemon=True).start()
            work(folder, leave)
            leave(0)
        os.close(ours)
        nothing = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):  # The end of the worker is the end of what the PC reads.
            os.dup2(nothing, fd)
        status = os.waitstatus_to_exitcode(os.waitpid(worker, 0)[1])
        tidy(program, folder)
        reap()
        os._exit(status if status >= 0 else 75)


# --- the source ----------------------------------------------------------------------------------------------


def pair(program, folder):
    argv = [str(program), "relay", "pair", "--json", "-q"]
    try:
        done = subprocess.run(
            argv, env=environment(folder), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=40
        )
        if done.returncode:
            raise Unreached("the relay gave no pair: " + told(done.stderr))
        made = json.loads(done.stdout)
        return {
            "name": made["name"],
            "token": made["connect_token"],
            "relay": made["relay"],
            "relay_token": made.get("relay_token", made["connect_token"]),
        }
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        return exc if isinstance(exc, Unreached) else Unreached(f"the relay gave no pair ({type(exc).__name__})")


def nodes(program, folder, count):
    """A listening socket and the pairs that lead to it. Call it in the main thread: the nodes end with that thread."""
    door = socket.socket(socket.AF_UNIX)
    door.bind(str(folder / "door"))
    door.listen(PLACES * SHARE)
    with ThreadPoolExecutor(count) as pool:
        made = list(pool.map(lambda _: pair(program, folder), range(count)))
    pairs = [one for one in made if isinstance(one, dict)]
    if not pairs:
        raise made[0]
    libc, started = ctypes.CDLL(None), []
    for one in pairs:
        argv = [
            str(program),
            "relay",
            "node",
            one["name"],
            "--to",
            f"unix:{folder / 'door'}",
            "--resume",
            "--json",
            "-q",
        ]
        with (folder / f"{one['name']}.log").open("w") as log:
            child = subprocess.Popen(
                argv,
                env=environment(folder),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=log,
                preexec_fn=lambda: libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0),
            )
        started.append((one, child))
    until, ready = time.monotonic() + READY_S, []
    for one, child in started:
        if select.select([child.stdout], [], [], max(0, until - time.monotonic()))[0] and child.stdout.readline():
            ready.append(one)
    if not ready:
        said = (folder / f"{pairs[0]['name']}.log").read_text(errors="replace")
        raise Unreached("the source did not reach the relay: " + told(said))
    return door, ready


# --- the target ----------------------------------------------------------------------------------------------


class Link:
    """One `podnet relay connect`: it carries the bytes on its stdin and stdout."""

    def __init__(self, program, folder, one):
        self.received, self.patience, self.began = False, ANSWER_S, time.monotonic()
        token = os.memfd_create("token")  # In no argument list and in no file.
        try:
            os.write(token, one["token"].encode())
            argv = [str(program), "relay", "connect", one["name"], "--token-file", f"/proc/self/fd/{token}"]
            self.child = subprocess.Popen(
                [*argv, "--resume", "-q"],
                env=environment(folder),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=(token,),
                bufsize=0,
            )
        finally:
            os.close(token)
        self.source, self.sink = self.child.stdout.fileno(), self.child.stdin.fileno()
        for fd in (self.source, self.sink):
            with contextlib.suppress(OSError):
                fcntl.fcntl(fd, fcntl.F_SETPIPE_SZ, 1 << 20)

    def read(self, size):
        if self.patience and not select.select([self.source], [], [], self.patience)[0]:
            raise TimeoutError("no answer")
        data = os.read(self.source, size)
        self.received = self.received or bool(data)
        return data

    def write(self, data):
        rest = memoryview(data)
        while rest:
            rest = rest[os.write(self.sink, rest) :]

    def close(self):
        """Close the input and wait. A kill would keep the place at the node."""
        with contextlib.suppress(OSError):
            self.child.stdin.close()
        try:
            self.child.wait(CLOSE_S)
        except subprocess.TimeoutExpired:
            self.child.terminate()
            try:
                self.child.wait(CLOSE_S)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()
        said = self.child.stderr.read().decode(errors="replace")
        self.child.stdout.close()
        self.child.stderr.close()
        return said


def connect(program, folder, one, opened, greet):
    """A connection whose other end has answered `greet`. One that ended without a byte is tried again: nothing of the
    copy was in it. `opened` counts the connections of each pair."""
    until = time.monotonic() + TRY_S
    while True:
        link = Link(program, folder, one)
        try:
            channel = greet(link)
            link.patience = None  # From here on the PC looks after both ends.
            opened[one["name"]] = opened.get(one["name"], 0) + 1
            return link, channel
        except (OSError, EOFError) as exc:
            said, code, took = link.close(), link.child.returncode, time.monotonic() - link.began
            if link.received:
                raise
            if isinstance(exc, TimeoutError):
                raise Unreached(f"the target got no answer from the source over the relay in {ANSWER_S} s") from None
            if code not in (0, 69, 74, 75) or time.monotonic() + 1 >= until:
                raise Unreached(refusal(one, code, took, said)) from None
            time.sleep(1)
            if time.monotonic() >= until:
                raise Unreached(refusal(one, code, took, said)) from None


def refusal(one, code, took, said):
    if code == 66:
        return "the relay token file is missing. No connection opened. Repeat the copy"
    if code:
        return f"the target did not reach the source over the relay: {told(said)}"
    # A node without a free place ends a connection like this, and only the relay knows the reason.
    count, places = taken(one)
    if count is not None and count >= places:
        return f"the node of the source is full: {count} of {places} places are taken"
    known = "" if count is None else f". {count} of {places} places of its node are taken"
    return f"the target did not reach the source over the relay: the connection ended after {took:.1f} s without a byte{known}"


def taken(one):
    """Occupied and total relay places. Older status answers only report occupancy."""
    request = urllib.request.Request(
        f"{one['relay'].rstrip('/')}/v1/status/{one['name']}",
        headers={"X-Relay-Token": one["relay_token"], "User-Agent": "podnet"},
    )
    with (
        contextlib.suppress(OSError, ValueError, KeyError, TypeError),
        urllib.request.urlopen(request, timeout=5) as answer,
    ):
        status = json.loads(answer.read(4096))
        count = int(status["sessions"])
        for key in ("max_sessions", "session_limit", "sessions_limit", "capacity", "limit", "places"):
            limit = status.get(key)
            if type(limit) is int and 1 <= limit <= 1024:
                return count, limit
        return count, PLACES
    return None, PLACES
