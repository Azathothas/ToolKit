# SPDX-License-Identifier: 0BSD
"""The door of a shared machine (compute_share). It runs on the machine as its user, with the standard library only.

    apply SPEC   bring the doors in line with the owner's list, and print their state as JSON
    serve ID     one connection of a receiver, on this process's stdin and stdout
    listen ID FD accept connections on a loopback socket and serve each of them
    strike ...   end processes of root, named by number and start time (`end`)

A share is a folder with the public key of its receiver, a host key of its own and an end. `serve` starts OpenSSH for
one connection, so nothing has to run while nobody is connected, and a restart of the machine changes nothing.
Everything that a receiver starts has DOT_BRIDGE_SHARE=ID in its environment, and a process of the door above it as
long as it runs (`keep`). So the end of a share finds it, also a job that went on in the background and one of sudo.
The user of the machine can undo all of this: the lock against a receiver who does not want to go is on the owner's
PC, and in the end of the machine."""

import contextlib
import ctypes
import errno
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

SSHD, KEYGEN = "/usr/sbin/sshd", "/usr/bin/ssh-keygen"
MARK = "DOT_BRIDGE_SHARE"
UNKNOWN = 69  # EX_UNAVAILABLE: this machine has no such share, or its time is over.
CONNECTIONS = 32
LARGEST = 2**20  # No file that is read here is as large.
AHEAD = 10**6  # So far can another list of the owner be ahead. More is a number that a receiver wrote.
SUBREAPER = 36  # PR_SET_CHILD_SUBREAPER of prctl.
TICKS_PER_SECOND = os.sysconf("SC_CLK_TCK")
LOOK_S = 30  # The owner can move the end of a share also to an earlier time.
CONFIG = """HostKey "{folder}/host"
AuthorizedKeysFile "{folder}/authorized_keys"
PidFile none
AuthenticationMethods publickey
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
PermitRootLogin no
HostbasedAuthentication no
UsePAM no
AllowTcpForwarding yes
GatewayPorts no
ClientAliveInterval 15
ClientAliveCountMax 4
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
PermitUserEnvironment no
PermitUserRC no
PrintMotd no
UseDNS no
Subsystem sftp internal-sftp
"""
# What the session around `serve` got from its machine, and a receiver needs too.
PASSED = re.compile(
    r"(?:https?_proxy|no_proxy|ssl_cert_file|\w+_ca_\w+|pip_cert|uv_native_tls|node_use_env_proxy|path)", re.I
)
VALUE = re.compile(r"[A-Za-z0-9._/:,%+=*\[\]-]+")


def root():
    return Path.home() / ".local/state/dot-bridge-shares"


@contextlib.contextmanager
def directory(path, *, lock=False):
    """Keep file operations in the directory opened here, even if its name is replaced."""
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if lock:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield Path(f"/proc/self/fd/{fd}")
    finally:
        os.close(fd)


def clear(path):
    """Take away what is at the place of a file, whatever it is."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def write(path, text):
    stage = path.with_name(path.name + ".new")
    try:
        file = stage.open("x")
    except FileExistsError:
        # A writer that was stopped left it, or a receiver put a link or a folder there. "x" follows neither.
        clear(stage)
        file = stage.open("x")
    with file:
        file.write(text)
    if path.is_dir():
        clear(path)
    os.replace(stage, path)


def read(path):
    """The text of a file. A receiver can put a pipe, a link or something without an end there, and that is no text."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return ""
            with open(fd, closefd=False) as file:
                return file.read(LARGEST)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return ""


# --- processes ----------------------------------------------------------------------------------------------


def birth(pid):
    """The start time of a process that runs. One that ended stays in the list if the machine has nobody to reap it."""
    fields = read(Path(f"/proc/{pid}/stat")).rpartition(")")[2].split()
    return fields[19] if len(fields) > 19 and fields[0] != "Z" else None


def plain(path):
    """A path without its doubled slashes. A HOME that ends in a slash puts them into the command line of a door."""
    return re.sub(rb"/+", b"/", os.fsencode(path))


def door_words(pid, program):
    proc = Path(f"/proc/{pid}")
    argv = (proc / "cmdline").read_bytes().removesuffix(b"\0").split(b"\0")
    if [*argv[1:2], *map(plain, argv[2:3])] != [b"-IB", plain(program)] or not re.fullmatch(
        rb"python[0-9.]*", os.path.basename(argv[0])
    ):
        return []
    return argv[3:] if proc.stat().st_uid == os.getuid() else []


def door_pid(note, program, *words, listener_fd=False, session_leader=False):
    """Resolve a PID-BIRTH hint only for the expected live door command."""
    pid, _, born = note.partition("-")
    if not pid.isascii() or not pid.isdecimal() or not born.isdecimal():
        return None
    try:
        argv = door_words(pid, program)
        if listener_fd and (not argv or not argv.pop().isdigit()):
            return None
        if argv != list(map(os.fsencode, words)):
            return None
        number = int(pid)
        if session_leader and os.getsid(number) != number:
            return None
        return number if number not in ancestors() and birth(number) == born else None
    except (OSError, ValueError, OverflowError):
        return None


def alive(note, ident, verb):
    # keep() forks from serve and starts a new session. Older doors have the same argv.
    return (
        door_pid(
            note.partition("-")[2], root() / "door.py", verb, ident, listener_fd=verb == "listen", session_leader=True
        )
        is not None
    )


def ancestors():
    protected = {1, os.getpid()}
    pid = os.getppid()
    while pid and pid not in protected:
        protected.add(pid)
        fields = read(Path(f"/proc/{pid}/stat")).rpartition(")")[2].split()
        if len(fields) < 2:
            break
        pid = int(fields[1])
    return protected


def descendants(pids=None):
    """Descendants of verified roots. With no roots supplied, clean up this keeper's own children."""
    if pids is not None and not pids:
        return set()
    protected = ancestors()
    children = {}
    for name in os.listdir("/proc"):
        if name.isdigit():
            fields = read(Path(f"/proc/{name}/stat")).rpartition(")")[2].split()
            if len(fields) > 1 and fields[0] != "Z":
                children.setdefault(int(fields[1]), []).append(int(name))
    found, todo = set(), list(children.get(os.getpid(), []) if pids is None else pids)
    while todo:
        pid = todo.pop()
        if pid not in protected and pid not in found:
            found.add(pid)
            todo += children.get(pid, [])
    return found


def share_doors(ident):
    """Recover keepers and listeners even when the receiver-writable notes are missing."""
    doors = {"serve": {}, "listen": {}}
    program, share = root() / "door.py", os.fsencode(ident)
    for name in filter(str.isdigit, os.listdir("/proc")):
        try:
            words = door_words(name, program)
        except OSError:
            continue
        if len(words) < 2 or words[1] != share or words[0] not in (b"serve", b"listen"):
            continue
        verb = words[0].decode()
        born = birth(name)
        if born and alive(f"0-{name}-{born}", ident, verb):
            doors[verb][int(name)] = born
    return doors


def living(processes):
    return {pid for pid, born in processes.items() if birth(pid) == born}


def members(ident, doors=None, unverified=None):
    """Every process of a share: its connections, and what carries its mark, with all that these started."""
    mark, first, closed = f"{MARK}={ident}", set(), []
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                if mark.encode() in Path(f"/proc/{name}/environ").read_bytes().split(b"\0"):
                    first.add(int(name))
            except PermissionError:
                closed.append(f"/proc/{name}/environ")
            except OSError:
                pass
    if closed:  # Of root. What a receiver started with sudo has the mark in the environment of that sudo.
        with contextlib.suppress(OSError):
            argv = ["sudo", "-n", "grep", "-lszxF", "-e", mark, *closed]
            done = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL)
            first.update(int(line.split("/")[2]) for line in done.stdout.splitlines() if line in closed)
    # Other accounts can set this environment variable too. Their processes need a
    # verified parent in this share before cleanup can ask a privileged helper to signal them.
    disputed = set()
    for pid in first:
        try:
            if Path(f"/proc/{pid}").stat().st_uid != os.getuid():
                disputed.add(pid)
        except OSError:
            disputed.add(pid)
    first -= disputed
    for processes in (share_doors(ident) if doors is None else doors).values():
        first.update(living(processes))
    found = descendants(first)
    if unverified is not None:
        unverified.clear()
        unverified.update(pid for pid in disputed - found if birth(pid))
    return found


def strike(pid, born, number):
    """Signal this process, and never another one that got its number since the last look."""
    try:
        handle = os.pidfd_open(pid)
    except OSError as exc:
        if exc.errno != errno.ENOSYS:
            raise
        raise OSError(errno.ENOSYS, "No pidfd support. No signal sent. Retry on a kernel with pidfd support.") from exc
    try:
        if birth(pid) == born:
            signal.pidfd_send_signal(handle, number)
    finally:
        os.close(handle)


def end(find, spared=set):
    """End all processes that `find` names and `spared` does not, and look again until there are none. Returns how many
    ended, and those that did not."""
    seen, running, mine = set(), {}, set()
    for attempt in range(30):
        # What was found once stays on the list: a keeper can end before the jobs that only it could name.
        # Procfs dates births in whole ticks on CLOCK_BOOTTIME. A process born in or after this
        # tick may have replaced a candidate during discovery. Only a fresh scan can select it.
        scan_tick = time.clock_gettime_ns(time.CLOCK_BOOTTIME) * TICKS_PER_SECOND // 1_000_000_000
        before = [pid for pid, born in running.items() if birth(pid) == born]
        found = find() | descendants(before)
        if found:
            if not mine:
                mine = ancestors()
            found -= mine | spared()
        running = {pid: born for pid in found if (born := birth(pid))}
        deferred = [pid for pid, born in running.items() if int(born) >= scan_tick]
        if not running:
            break
        for pid in deferred:
            del running[pid]
        seen.update(running.items())
        refused = []
        for pid, born in running.items():
            try:
                strike(pid, born, signal.SIGTERM if attempt == 0 else signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                refused.append(f"{pid}-{born}")
        if refused:  # Started with sudo, which a guest allows without a password.
            with contextlib.suppress(OSError):
                argv = ["sudo", "-n", sys.executable, "-IB", "-c", source(), "strike", *refused]
                subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL)
        time.sleep(0.1)
    # A process from the last scan can exit during the final signal or wait.
    left = {pid for pid, born in running.items() if birth(pid) == born}
    ended = len(seen) - len(left)
    if deferred or (running and not left):
        # The last targets ended. One of them may have left a child during that wait.
        left |= {pid for pid in find() - mine - spared() if birth(pid)}
    return ended, left


def out_of_reach(pid):
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        pass
    return False


def finish(ident, *spared):
    """`end` for a whole share. A job of root can stay, on a machine whose sudo asks for a password. Then its keeper
    stays too, because nobody else can name the job at the next look. It goes by itself when it has no job left."""
    doors, unverified = share_doors(ident), set()

    def find():
        return members(ident, doors, unverified)

    ended, left = end(find, lambda: living(doors["serve"]) | {*spared})
    if not any(map(out_of_reach, left)):
        more, left = end(find, lambda: {*spared})
        ended += more
    if unverified:
        raise OSError(
            f"Share ownership unverified for {len(unverified)} marked processes. Inspect their owners and retry."
        )
    return ended, left


# --- one connection -----------------------------------------------------------------------------------------


def environment(ident):
    """The words of SetEnv. A value that would need quotes, or an address with a password, is left out."""
    kept = {name: value for name, value in os.environ.items() if PASSED.fullmatch(name) and VALUE.fullmatch(value)}
    return " ".join(f"{name}={value}" for name, value in {**kept, MARK: ident}.items())


def seconds_left(folder):
    return float(read(folder / "until") or 0) - time.time()


def let_go(*numbers):
    nothing = os.open(os.devnull, os.O_RDWR)
    for number in numbers:
        os.dup2(nothing, number)
    os.close(nothing)


def serve(ident):
    folder = root() / ident
    if seconds_left(folder) <= 0:
        print("This lease is not shared with you any more.", file=sys.stderr)
        return UNKNOWN
    os.umask(0o077)
    told, tell = os.pipe()
    keeper = os.fork()
    if keeper == 0:
        try:
            os.close(told)
            keep(ident, folder, tell)
        finally:
            os._exit(0)
    signal.signal(signal.SIGTERM, lambda *_: os.kill(keeper, signal.SIGTERM))
    # The connection is the server's alone, so its end is seen at once.
    let_go(0, 1, tell)
    return 0 if os.read(told, 1) else UNKNOWN  # The receiver's ssh has told its user how the session ended.


def keep(ident, folder, tell):
    """The server of one connection, and then the parent of what still runs from it, until the share is over.

    A job whose parent has ended goes to the first process of the machine, and sudo takes the mark out of its
    environment. Then nothing says any more who started it. As a subreaper this process gets such jobs instead."""
    os.setsid()
    if ctypes.CDLL(None, use_errno=True).prctl(SUBREAPER, 1, 0, 0, 0):
        why = os.strerror(ctypes.get_errno())  # Then the end of the share would not find every program.
        print(f"This machine cannot keep account of the programs of a share ({why}).", file=sys.stderr, flush=True)
        return
    pid = os.getpid()
    log = folder / "run" / f"{int(time.time())}-{pid}-{birth(pid)}.log"
    argv = [SSHD, "-i", "-f", str(folder / "sshd_config"), "-E", str(log), "-o", "SetEnv=" + environment(ident)]
    log.touch()
    server = subprocess.Popen(argv, env={**os.environ, MARK: ident})
    let_go(0, 1)
    signals = {signal.SIGCHLD, signal.SIGTERM}
    signal.signal(signal.SIGTERM, lambda *_: None)
    signal.pthread_sigmask(signal.SIG_BLOCK, signals)
    try:
        while (left := seconds_left(folder)) > 0:
            while gone := os.waitpid(-1, os.WNOHANG)[0]:
                if gone == server.pid:
                    let_go(2)  # The login of the owner ends when nobody holds its output.
                    log.with_suffix(".jobs").touch()
                    if seconds_left(folder) > 0:  # Else the share is over, and `serve` says so.
                        with contextlib.suppress(OSError):
                            os.write(tell, b"0")
            heard = signal.sigtimedwait(signals, min(left, LOOK_S))
            if heard and heard.si_signo == signal.SIGTERM:
                break
    except ChildProcessError:
        pass  # Nothing of this connection runs any more.
    finally:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, signals)
        while True:
            _, left = end(descendants)
            with contextlib.suppress(ChildProcessError):
                while os.waitpid(-1, os.WNOHANG)[0]:
                    pass  # A machine whose first process reaps nobody would keep them in its list.
            if not left:
                break
            let_go(2, tell)
            log.with_suffix(".jobs").touch()
            time.sleep(LOOK_S)
        log.with_suffix(".jobs").unlink(missing_ok=True)


def listen(ident, fd):
    """For a receiver who comes over the network of the machine. It ends with the share, also without the owner's PC."""
    folder, live = root() / ident, []
    with socket.socket(fileno=int(fd)) as server:
        server.settimeout(2)
        while seconds_left(folder) > 0:
            live = [one for one in live if one.poll() is None]
            try:
                peer, _ = server.accept()
            except TimeoutError:
                continue
            with peer:
                if len(live) < CONNECTIONS:
                    argv = [sys.executable, "-IB", str(root() / "door.py"), "serve", ident]
                    live.append(subprocess.Popen(argv, stdin=peer, stdout=peer, stderr=subprocess.DEVNULL))
    finish(ident, os.getpid())


# --- the owner's list ---------------------------------------------------------------------------------------


def revision(path):
    """The number of the last list."""
    text = read(path).strip()
    return int(text) if text.isdecimal() and len(text) < 20 else 0


def tailnet(port, *target):
    program = Path.home() / ".dtn/bin/tailscale"
    argv = [str(program), "serve", *(["--bg"] if target else []), f"--tcp={port}", *(target or ["off"])]
    return subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL, timeout=60).returncode == 0


def open_listener(folder, ident, port):
    """The loopback socket is made here, so a port that is taken fails now and not in a lost process."""
    note = read(folder / "listener").strip()
    if not (note and alive("0-" + note, ident, "listen")):
        with socket.create_server(("127.0.0.1", port)) as server:
            argv = [sys.executable, "-IB", str(root() / "door.py"), "listen", ident, str(server.fileno())]
            quiet = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
            child = subprocess.Popen(argv, pass_fds=[server.fileno()], start_new_session=True, **quiet)
        write(folder / "listener", f"{child.pid}-{birth(child.pid)}")
    if not tailnet(port, f"tcp://127.0.0.1:{port}"):
        raise OSError("the tailnet node does not serve the port")


def close_listener(folder, ident):
    """The way over the tailnet, with the connections that came over it."""
    note, port = read(folder / "listener").strip(), read(folder / "port")
    if note or port:
        doors = share_doors(ident)
        _, left = end(lambda: descendants(living(doors["listen"])), lambda: living(doors["serve"]))
        if left:
            raise OSError(f"{len(left)} listener processes did not end. Retry the share update.")
    if port.isdecimal() and len(port) < 6:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            tailnet(port)
    for name in ("listener", "port"):
        clear(folder / name)


def open_share(folder, ident, share):
    (folder / "run").mkdir(mode=0o700, exist_ok=True)
    if read(folder / "port") not in ("", str(share.get("port"))):  # The owner chose another way.
        close_listener(folder, ident)
    if not (folder / "host.pub").exists():
        (folder / "host").unlink(missing_ok=True)
        argv = [KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", "host"]
        subprocess.run(argv, check=True, stdin=subprocess.DEVNULL, capture_output=True, cwd=folder)
    write(folder / "sshd_config", CONFIG.format(folder=root() / ident))
    write(folder / "authorized_keys", share["key"] + "\n")
    write(folder / "until", str(share["until"]))
    if share.get("port"):
        write(folder / "port", str(share["port"]))
        open_listener(folder, ident, share["port"])


def close(path):
    """First no new login, then the end of everything that runs, then the folder."""
    present = os.path.lexists(path)
    if present:
        with directory(path) as folder:
            for name in ("until", "authorized_keys"):
                clear(folder / name)
            close_listener(folder, path.name)
    ended, left = finish(path.name)
    if left:
        raise OSError(f"{len(left)} of its programs did not end")
    if present:
        shutil.rmtree(path)
    return ended


def state(folder, ident, run):
    """What the owner sees. The logs of ended connections are counted once and removed."""
    seen = json.loads(read(folder / "seen") or '{"logins": 0, "last_login": null}')
    sessions, logins, last = 0, seen["logins"], seen["last_login"] or 0
    for log in sorted(run.glob("*.log")):
        running = alive(log.stem, ident, "serve") and not log.with_suffix(".jobs").exists()
        accepted = "Accepted publickey" in read(log)
        sessions += running and accepted
        if accepted:
            last = max(last, int(log.stem.split("-")[0]))
            logins += 1
        if not running:
            seen.update(logins=seen["logins"] + accepted, last_login=last or None)
            log.unlink()
    for note in run.glob("*.jobs"):
        if not alive(note.stem, ident, "serve"):
            clear(note)
    write(folder / "seen", json.dumps(seen))
    host = " ".join(read(folder / "host.pub").split()[:2])
    return {"host_key": host, "sessions": sessions, "logins": logins, "last_login": last or None}


def source():
    """This program, also when Python got it as an argument."""
    if "__file__" in globals():
        return Path(__file__).read_text(encoding="utf-8")
    given = sys.orig_argv
    return given[given.index("-c") + 1]


def apply(spec):
    os.umask(0o077)
    top = root()
    top.mkdir(parents=True, exist_ok=True)
    with directory(top, lock=True) as pinned:
        pinned.chmod(0o700)
        return sync(pinned, spec)


def sync(top, spec):
    path = top / "lock"
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            clear(path)
    except FileNotFoundError:
        pass  # Concurrent first writers must open the same inode.
    # Older writers lock this file. New writers also hold the directory while repairing it.
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Invalid share lock. Retry the share update.")
        fcntl.flock(lock, fcntl.LOCK_EX)
        if 0 < (known := revision(top / "revision")) - spec["revision"] <= AHEAD:
            return {"older": known}  # A newer list of the owner was here first.
        write(top / "revision", str(spec["revision"]))
        write(top / "door.py", source())
        out = {"ended": 0, "shares": {}, "failed": {}}
        closing = {p.name for p in top.iterdir() if re.fullmatch(r"[0-9a-f]{16}", p.name)} | set(spec.get("ending", ()))
        for ident in closing - spec["shares"].keys():
            try:
                if not re.fullmatch(r"[0-9a-f]{16}", ident):
                    raise ValueError("Invalid share ID. Check the share record and retry.")
                out["ended"] += close(top / ident)
            except Exception as exc:  # noqa: BLE001 - one that cannot be removed holds back no other
                out["failed"][ident] = f"{type(exc).__name__}: {exc}"[:200]
        for ident, share in spec["shares"].items():
            try:
                if not re.fullmatch(r"[0-9a-f]{16}", ident):
                    raise ValueError("Invalid share ID. Check the share record and retry.")
                path = top / ident
                path.mkdir(mode=0o700, exist_ok=True)
                with directory(path) as folder:
                    open_share(folder, ident, share)
                    with directory(folder / "run") as run:
                        out["shares"][ident] = state(folder, ident, run)
            except Exception as exc:  # noqa: BLE001
                out["failed"][ident] = f"{type(exc).__name__}: {exc}"[:200]
        return out


if __name__ == "__main__":
    verb, *words = sys.argv[1:]
    if verb == "apply":
        print(json.dumps(apply(json.loads(words[0]))))
    elif verb == "serve":
        sys.exit(serve(*words))
    elif verb == "listen":
        listen(*words)
    elif verb == "strike":  # As root, for `end`.
        for pid, born in (target.split("-") for target in words):
            with contextlib.suppress(OSError):
                strike(int(pid), born, signal.SIGKILL)
