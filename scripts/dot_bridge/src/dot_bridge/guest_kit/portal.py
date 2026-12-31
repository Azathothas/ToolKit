"""Run on the container as its login user. Starts the relay of this lease behind the owner portal, and no other one.

Two programs can be the relay. dbrelay knows the listener of the machine only from its start, so it starts again with
each new listener. podportal reads the listener from an owner file for each connection: a keeper beside it writes that
file anew when the router of the guest started again, and starts podportal again if it dies."""

import hashlib
import json
import os
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


def open_log(root, name):
    with_directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, with_directory)
    try:
        parent = os.fstat(directory)
        if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
            raise ValueError("unsafe log directory")
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(name, flags, 0o600, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                raise ValueError("unsafe lease log")
            return os.fdopen(fd, "ab")
        except BaseException:
            os.close(fd)
            raise
    finally:
        os.close(directory)


def publish(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        stage = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.replace(stage, path)
        finally:
            stage.unlink(missing_ok=True)
    os.sync()


def listening(proc):
    held = set()
    for fd in (proc / "fd").iterdir():
        try:
            held.add(os.readlink(fd))
        except FileNotFoundError:
            pass
    port = int(LISTEN.rpartition(":")[2])
    for table in ("tcp", "tcp6"):
        with (proc / "net" / table).open() as lines:
            next(lines, None)
            for f in map(str.split, lines):
                if f[3] != "0A":
                    break  # The kernel lists what listens first. The rest is long after many short connections.
                if int(f[1].split(":")[1], 16) == port and f"socket:[{f[9]}]" in held:
                    return True
    return False


LISTEN = "0.0.0.0:8080"
RECORD = "guest-portal.json"


class MissingLegacyCredential(FileNotFoundError):
    pass


def relay_credentials(root, verifier, legacy):
    first_use = os.environ.pop("DBRELAY_FIRST_USE", "")
    if not re.fullmatch("[a-f0-9]{64}", verifier):
        raise ValueError("invalid portal verifier")
    if not legacy:
        return {"DBRELAY_LEASE_TOKEN": "", "DBRELAY_TOKEN_SHA256": verifier}
    # Already provisioned portals on the previous guest recipe compare the token itself.
    # Read the original single-link private file, never reopen it for writing.
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        try:
            fd = os.open("portal-token", flags, dir_fd=directory)
        except FileNotFoundError:
            if not first_use:
                raise MissingLegacyCredential from None
            if (
                not re.fullmatch("[a-f0-9]{64}", first_use)
                or hashlib.sha256(bytes.fromhex(first_use)).hexdigest() != verifier
            ):
                raise ValueError("unverified first-use portal credential") from None
            return {"DBRELAY_LEASE_TOKEN": first_use, "DBRELAY_TOKEN_SHA256": ""}
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                raise ValueError("unsafe original portal credential")
            raw = stream.read(65)
    finally:
        os.close(directory)
    if not re.fullmatch(rb"[a-f0-9]{64}", raw) or hashlib.sha256(bytes.fromhex(raw.decode())).hexdigest() != verifier:
        raise ValueError("original portal credential changed")
    return {"DBRELAY_LEASE_TOKEN": raw.decode(), "DBRELAY_TOKEN_SHA256": ""}


# The platform sets variables for its own programs, for example RUST_LOG, and they would change ours.
KEPT = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL")


def environment(**extra):
    return {**{key: os.environ[key] for key in KEPT if key in os.environ}, **extra}


def birth_of(pid):
    """The start time of a process, or None when it does not run. A dead one stays listed until its parent asks."""
    try:
        fields = Path(f"/proc/{int(pid)}/stat").read_text().rsplit(")", 1)[1].split()
        return None if fields[0] == "Z" else fields[19]
    except (OSError, ValueError, IndexError):
        return None


def put(path, data):
    """Replace a small private file in one step. What it says is gone after a restart, so it is not synced."""
    fd, stage = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(stage, path)
    except BaseException:
        Path(stage).unlink(missing_ok=True)
        raise


def portal_program():
    return Path.home() / ".local/bin/podportal"


def pinned(digest, manifest=""):
    """The digest of the podportal here, if the bridge pins it or the bake of this machine attested it. Else "".

    A later release pins another one. This machine then goes on with its own until another machine replaces it."""
    try:
        with portal_program().open("rb") as stream:
            found = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return ""  # Baked before podportal was part of a machine.
    return found if found in {digest, baked_digest(manifest)} else ""


def baked_digest(manifest):
    """What the manifest with this digest says about podportal."""
    for folder in (".local/share/dot-bridge-cloud-worker", ".local/state/dot-bridge-cloud-worker"):
        try:
            data = (Path.home() / folder / "compute-manifest.json").read_bytes()
            if manifest and hashlib.sha256(data).hexdigest() == manifest:
                return json.loads(data)["files"]["podportal"][1]
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            continue
    return None


def owner_file(root, target):
    return root / f"portal-{target}.json"


def own(root, target, port, pid, birth):
    data = json.dumps({"port": int(port), "pid": int(pid), "start": str(birth)}).encode()
    path = owner_file(root, target)
    if not path.is_file() or path.read_bytes() != data:
        put(path, data)


def portal_argv(root, origin, targets):
    """The first target is the machine of the user. A guest can stand still for 10 minutes while its disk is busy, so
    a target gets 15."""
    argv = [str(portal_program()), "serve", "--listen", LISTEN, "--path", "/ws"]
    for target in targets:
        argv += ["--target", f"{target}=@{owner_file(root, target)}"]
    argv += ["--target-header", "X-Dot-Plane", "--token-header", "X-Dot-Lease-Token", "--token-form", "hex"]
    argv += ["--token-sha256-file", str(root / "portal-token.sha256"), "--origin", origin]
    argv += ["--max-connections", "32", "--stall-after", "15m", "--drain", "7d"]
    # A running one hands its open port over and ends by itself when its last connection does.
    # Relative to the folder it runs in: the whole path is too long for the address of a socket on a plain machine.
    argv += ["--status-socket", "portal.sock", "--replace", "--wait-port", "3s"]
    return [*argv, "--log-file", str(root / "portal.log")]


@contextmanager
def alone(root, name, *, wait=True):
    """Only one process at a time starts the relay of a lease, and only one is its keeper. Yields False if taken."""
    import fcntl

    with os.fdopen(os.open(root / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600), "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def recorded(root):
    try:
        found = json.loads((root / RECORD).read_bytes())
        return found if isinstance(found, dict) and isinstance(found.get("argv"), list) else {}
    except (OSError, ValueError):
        return {}


def runs(record):
    return bool(record) and birth_of(record.get("pid")) == record.get("birth")


def running_pid(root):
    """The podportal that answers at the status socket, or None. A hanging one keeps its port and answers nobody."""
    argv = [str(portal_program()), "status", "--socket", "portal.sock", "--json"]
    try:
        done = subprocess.run(argv, cwd=root, env=environment(), capture_output=True, timeout=5)
        return json.loads(done.stdout)["pid"]
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return None


# A flag, the log file or the token is wrong: the same start fails again. 75: the old one hangs, or another program
# has the port.
SETTINGS_WRONG, PORT_TAKEN = (64, 73, 78), 75
READY_S = 20  # The hand-over takes 10 s at the most, and the wait for the port 3 s.
TRIES = 4


class RelayRefused(RuntimeError):
    """podportal does not take its settings."""


def launch(root, argv, facts):
    """Start podportal and write its record once it answers itself. Returns None, or its exit code.

    The old one is never signalled: it hands the port over, serves its open connections and ends with 0. If the new
    one ends before it is ready, the old one still serves."""
    with open_log(root, "portal.log") as log:
        child = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            cwd=root,
            start_new_session=True,
            env=environment(),
        )
    started, until = birth_of(child.pid), time.monotonic() + READY_S
    while child.poll() is None:
        if running_pid(root) == child.pid:
            put(root / RECORD, json.dumps(dict(pid=child.pid, birth=started, argv=argv, **facts)).encode())
            return None
        if time.monotonic() >= until:
            child.kill()
            child.wait(timeout=10)
        time.sleep(0.05)
    return child.returncode


def end_hung_portal(root, record):
    pid = record.get("pid")
    if type(pid) is not int or pid <= 1:
        return False
    proc = Path("/proc") / str(pid)
    try:
        fd = os.pidfd_open(pid)
        try:
            argv = (proc / "cmdline").read_bytes().split(b"\0")
            program = [os.fsencode(portal_program()), b"serve"]
            # An interpreter precedes the program for a script installation.
            if argv[:2] != program and argv[1:3] != program:
                return False
            if not (proc / "cwd").samefile(root) or not runs(record):
                return False
            signal.pidfd_send_signal(fd, signal.SIGKILL)
            return True
        finally:
            os.close(fd)
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False


def replace(root, argv, facts):
    """The same line for the first start, for a new podportal and after a crash. The caller holds the lock."""
    old = recorded(root)
    for attempt in range(TRIES):
        code = launch(root, argv, facts)
        if code is None:
            return
        if code in SETTINGS_WRONG:
            raise RelayRefused(f"podportal refused its settings (exit {code})")
        if code == PORT_TAKEN:
            if not (old.get("digest") and running_pid(root) != old.get("pid") and end_hung_portal(root, old)):
                for relay in dbrelays(root.name):
                    retire(relay)
        else:
            time.sleep(0.2 * (attempt + 1))  # It was killed, or the machine is short of memory.
    raise RuntimeError(f"podportal did not become ready (exit {code})")


def dbrelays(lease, proc=Path("/proc")):
    """The dbrelay servers of this lease. One on a plain machine has no record."""
    program, found = Path.home() / ".local/bin/dbrelay", []
    for entry in proc.iterdir():
        try:
            if not entry.name.isdigit() or not (entry / "exe").samefile(program):
                continue
            words = (entry / "cmdline").read_bytes().split(b"\0")
            if words[1:2] == [b"ws-serve"] and lease.encode() in words:
                found.append({"pid": int(entry.name), "birth": birth_of(entry.name)})
        except OSError:
            continue
    return found


def serve(root, origin, verifier, digest, targets):
    """podportal for these targets {name: (port, pid, birth)}. A running one with the same settings goes on."""
    if not re.fullmatch("[a-f0-9]{64}", verifier):
        raise ValueError("invalid portal verifier")
    argv, facts = portal_argv(root, origin, targets), {"verifier": verifier, "digest": digest}
    with alone(root, "portal.lock"):
        # podportal reads these files, and it needs the digest of the token at its start.
        put(root / "portal-token.sha256", verifier.encode())
        for target, endpoint in targets.items():
            own(root, target, *endpoint)
        now = recorded(root)
        same = now.get("argv") == argv and all(now.get(key) == value for key, value in facts.items())
        if not (same and runs(now) and running_pid(root) == now["pid"]):
            replace(root, argv, facts)
    # Nobody collects an ended process whose parent is gone in some containers, so only a missing keeper is started.
    with alone(root, "portal-keeper.lock", wait=False) as missing:
        pass
    if missing:
        detach(lambda: keep(root))


def retire(record):
    fd = os.pidfd_open(int(record["pid"]))
    try:
        if runs(record):
            signal.pidfd_send_signal(fd, signal.SIGTERM)
            if not select.select([fd], [], [], 10)[0]:
                raise RuntimeError("portal relay did not exit")
    finally:
        os.close(fd)


LOOK_S = 1
LIVED_S = 10  # A relay that lived shorter is started again later and later,
WAIT_S = 30  # up to this pause.
REFUSED_S = 300  # One that does not take its settings needs somebody, but a full disk can also become free again.


def keep(root):
    """One for each lease, for as long as its folder and its relay's record exist.

    It looks only at the podportal of the record. An older one that ended after a hand-over is no death."""
    router = guest_router(root)
    begun, short, due = time.monotonic(), 0, 0.0
    with alone(root, "portal-keeper.lock", wait=False) as mine:
        while mine and (record := recorded(root)) and record.get("digest"):
            time.sleep(LOOK_S)
            try:
                if router is not None:
                    known = json.loads(owner_file(root, "guest").read_bytes())
                    if birth_of(known["pid"]) != known["start"]:
                        found = router()  # Raises until the new router has the port and is one of ours.
                        own(root, "guest", found["port"], found["pid"], found["birth"])
            except (OSError, ValueError, KeyError):
                pass
            if runs(record):
                due = 0.0
                continue
            now = time.monotonic()
            if not due:
                short = short + 1 if now - begun < LIVED_S else 0
                due = now + (min(WAIT_S, 2 ** (short - 1)) if short else 0)
            if now < due:
                continue
            begun = now
            due = now + REFUSED_S
            try:
                with alone(root, "portal.lock"):
                    if recorded(root) == record:  # Nobody else replaced it meanwhile.
                        replace(root, record["argv"], {key: record[key] for key in ("verifier", "digest")})
                due, begun = 0.0, time.monotonic()
            except RelayRefused:
                pass
            except (OSError, RuntimeError, subprocess.SubprocessError):
                due = time.monotonic() + WAIT_S


def guest_router(root):
    """The kit's own proof of the router: its program, its mount and its listener. None on a plain machine."""
    kit = root / "kit"
    if not (kit / "endpoint.py").is_file():
        return None
    import runpy

    prove = runpy.run_path(str(kit / "endpoint.py"))["router"]
    rows = (kit / "pins.env").read_text().splitlines()
    pins = dict(row.split()[0].split("=", 1) for row in rows if row and not row.startswith("#"))
    return lambda: prove(root, pins)


def detach(run):
    """Go on in a process of its own. The caller's session ends without waiting for it."""
    if child := os.fork():
        os.waitpid(child, 0)
        return
    os.setsid()
    if os.fork():
        os._exit(0)
    try:
        null = os.open(os.devnull, os.O_RDWR)
        for fd in range(3):
            os.dup2(null, fd)
        os.closerange(3, 1024)
        run()
    finally:
        os._exit(0)


def plain(lease, origin, port, pid, birth, verifier, digest, manifest=""):
    """The relay of a machine without a guest. Its sshd was certified a moment ago."""
    if not re.fullmatch(r"env-[a-f0-9]{32}", lease) or not re.fullmatch(r"https://[a-z0-9-]+\.chatgpt\.site", origin):
        raise ValueError("invalid lease portal")
    root = Path.home() / ".local/state/dot-bridge-cloud-worker/leases" / lease
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o022:
        raise ValueError("unsafe lease root")
    if not (digest := pinned(digest, manifest)):
        return False
    serve(root, origin, verifier, digest, {"lease": (port, pid, birth)})
    return True


def start(lease, origin, pid, birth, verifier, *host, digest="", manifest=""):
    if not re.fullmatch(r"env-[a-f0-9]{32}", lease) or not re.fullmatch(r"https://[a-z0-9-]+\.chatgpt\.site", origin):
        raise ValueError("invalid guest portal")
    root = Path("/workspace") / lease
    if root.resolve(strict=True) != root or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise ValueError("unsafe guest lease root")
    if host and (digest := pinned(digest, manifest)):
        targets = {"guest": (2022, pid, birth)}
        if host != ("--guest-only",):
            targets["host"] = host
        return serve(root, origin, verifier, digest, targets)
    relay = Path.home() / ".local/bin/dbrelay"
    argv = [
        str(relay),
        "ws-serve",
        "-origin",
        origin,
        "-lease",
        lease,
        "-port",
        "2022",
        "-pid",
        pid,
        "-birth",
        birth,
        "-uml",
    ]
    legacy = not host
    if host and host != ("--guest-only",):
        host_port, host_pid, host_birth = host
        argv.extend(["-host-port", host_port, "-host-pid", host_pid, "-host-birth", host_birth])
    credentials = relay_credentials(root, verifier, legacy)
    record = root / "guest-portal.json"
    if record.is_file():
        previous = json.loads(record.read_bytes())
        proc = Path("/proc") / str(int(previous["pid"]))
        try:
            fd = os.pidfd_open(int(proc.name))
        except ProcessLookupError:
            fd = None
        if fd is not None:
            try:
                if (proc / "stat").read_text().rsplit(")", 1)[1].split()[19] == previous["birth"]:
                    owned = (proc / "exe").samefile(relay) and (proc / "cwd").samefile(root)
                    actual = (proc / "cmdline").read_bytes().split(b"\0")[:-1]
                    expected = [v.encode() for v in previous["argv"]]
                    if not owned or actual != expected or previous["argv"][4:6] != ["-lease", lease]:
                        raise ValueError("guest portal process ownership changed")
                    if previous["argv"] == argv and previous.get("verifier") == verifier and listening(proc):
                        return
                    signal.pidfd_send_signal(fd, signal.SIGTERM)
                    if not select.select([fd], [], [], 10)[0]:
                        raise RuntimeError("guest portal did not exit")
            finally:
                os.close(fd)
    with open_log(root, "portal.log") as log:
        child = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            cwd=root,
            start_new_session=True,
            env=environment(**credentials),
        )
    try:
        proc = Path("/proc") / str(child.pid)
        started = (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
        for _ in range(100):
            if child.poll() is not None:
                raise RuntimeError("guest portal exited before readiness")
            if listening(proc):
                publish(record, json.dumps(dict(pid=child.pid, birth=started, argv=argv, verifier=verifier)).encode())
                return
            time.sleep(0.1)
        raise RuntimeError("guest portal did not bind its listener")
    except BaseException:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=10)
        raise


if __name__ == "__main__":
    words = sys.argv[1:]
    pin = words.pop().partition("=")[2] if words[-1].startswith("podportal=") else ""
    bake = words.pop().partition("=")[2] if words[-1].startswith("baked=") else ""
    try:
        if words[0] == "plain":
            print("" if plain(*words[1:], digest=pin, manifest=bake) else "no-podportal", end="")
        else:
            start(*words, digest=pin, manifest=bake)
    except MissingLegacyCredential:
        print("legacy-first-use")
