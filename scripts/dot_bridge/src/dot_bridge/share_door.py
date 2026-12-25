# SPDX-License-Identifier: 0BSD
"""The door of a shared machine (compute_share). It runs on the machine as its user, with the standard library only.

    apply SPEC   bring the doors in line with the owner's list, and print their state as JSON
    serve ID     one connection of a receiver, on this process's stdin and stdout
    listen ID FD accept connections on a loopback socket and serve each of them

A share is a folder with the public key of its receiver, a host key of its own and an end. `serve` starts OpenSSH for
one connection, so nothing has to run while nobody is connected, and a restart of the machine changes nothing.
Everything that a receiver starts has DOT_BRIDGE_SHARE=ID in its environment. So the end of a share finds it, also a
job that went on in the background. The user of the machine can undo all of this: the lock against a receiver who does
not want to go is on the owner's PC, and in the end of the machine."""

import contextlib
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


def clear(path):
    """Take away what is at the place of a file, whatever it is."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def write(path, text):
    stage = path.with_name(path.name + ".new")
    clear(stage)
    with stage.open("x") as file:
        file.write(text)
    if path.is_dir():
        clear(path)
    os.replace(stage, path)


def read(path):
    """The text of a file. A receiver can put a pipe, a link or something without an end there, and that is no text."""
    try:
        with open(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)) as file:
            return file.read(LARGEST) if stat.S_ISREG(os.fstat(file.fileno()).st_mode) else ""
    except (OSError, ValueError):
        return ""


# --- processes ----------------------------------------------------------------------------------------------


def birth(pid):
    """The start time of a process that runs. One that ended stays in the list if the machine has nobody to reap it."""
    fields = read(Path(f"/proc/{pid}/stat")).rpartition(")")[2].split()
    return fields[19] if len(fields) > 19 and fields[0] != "Z" else None


def alive(note):
    """`note` is SECONDS-PID-BIRTH, the name of the log of a connection. A receiver can write there too."""
    parts = note.split("-")
    return len(parts) == 3 and parts[1].isdecimal() and birth(parts[1]) == parts[2]


def descendants(pids):
    children = {}
    for name in os.listdir("/proc"):
        if name.isdigit():
            fields = read(Path(f"/proc/{name}/stat")).rpartition(")")[2].split()
            if len(fields) > 1 and fields[0] != "Z":
                children.setdefault(int(fields[1]), []).append(int(name))
    found, todo = set(), list(pids)
    while todo:
        pid = todo.pop()
        if pid not in found:
            found.add(pid)
            todo += children.get(pid, [])
    return found


def members(ident):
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
    for log in (root() / ident / "run").glob("*.log"):
        if alive(log.stem):
            first.add(int(log.stem.split("-")[1]))
    listener = read(root() / ident / "listener").strip()
    if listener and alive("0-" + listener):
        first.add(int(listener.split("-")[0]))
    return descendants(first)


def end(find):
    """End all processes that `find` names, and look again until there are none."""
    ended, mine = set(), {os.getpid(), os.getppid()}
    for attempt in range(30):
        found = find() - mine
        if not found:
            break
        refused = []
        for pid in found:
            try:
                os.kill(pid, signal.SIGTERM if attempt == 0 else signal.SIGKILL)
                ended.add(pid)
            except ProcessLookupError:
                pass
            except PermissionError:
                refused.append(str(pid))
        if refused:  # Started with sudo, which a guest allows without a password.
            with contextlib.suppress(OSError):
                subprocess.run(["sudo", "-n", "kill", "-KILL", *refused], capture_output=True, stdin=subprocess.DEVNULL)
        time.sleep(0.1)
    return len(ended)


# --- one connection -----------------------------------------------------------------------------------------


def environment(**marks):
    """The words of SetEnv. A value that would need quotes, or an address with a password, is left out."""
    kept = {name: value for name, value in os.environ.items() if PASSED.fullmatch(name) and VALUE.fullmatch(value)}
    return " ".join(f"{name}={value}" for name, value in {**kept, **marks}.items())


def seconds_left(folder):
    return float(read(folder / "until") or 0) - time.time()


def over(*_):
    raise TimeoutError


def leave(*_):
    sys.exit(0)


def serve(ident):
    folder = root() / ident
    if seconds_left(folder) <= 0:
        print("This lease is not shared with you any more.", file=sys.stderr)
        return UNKNOWN
    os.umask(0o077)
    pid = os.getpid()
    log = folder / "run" / f"{int(time.time())}-{pid}-{birth(pid)}.log"
    argv = [
        SSHD,
        "-i",
        "-f",
        str(folder / "sshd_config"),
        "-E",
        str(log),
        "-o",
        "SetEnv=" + environment(**{MARK: ident}),
    ]
    log.touch()
    server = subprocess.Popen(argv, env={**os.environ, MARK: ident})
    # The connection is the server's alone, so its end is seen at once.
    nothing = os.open(os.devnull, os.O_RDWR)
    os.dup2(nothing, 0)
    os.dup2(nothing, 1)
    signal.signal(signal.SIGALRM, over)
    signal.signal(signal.SIGTERM, leave)
    try:
        while (left := seconds_left(folder)) > 0:  # The owner can have moved the end meanwhile.
            signal.alarm(int(left) + 1)
            with contextlib.suppress(TimeoutError):
                server.wait()
                return 0  # The receiver's ssh has told its user how the session ended.
        return UNKNOWN
    finally:
        signal.alarm(0)
        end(lambda: descendants([server.pid]) if server.poll() is None else set())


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
    end(lambda: members(ident) - {os.getpid()})


# --- the owner's list ---------------------------------------------------------------------------------------


def revision(path):
    """The number of the last list."""
    text = read(path).strip()
    return int(text) if text.isdecimal() and len(text) < 20 else 0


def tailnet(port, *target):
    program = Path.home() / ".dtn/bin/tailscale"
    argv = [str(program), "serve", *(["--bg"] if target else []), f"--tcp={port}", *(target or ["off"])]
    return subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL, timeout=60).returncode == 0


def open_listener(folder, port):
    """The loopback socket is made here, so a port that is taken fails now and not in a lost process."""
    note = read(folder / "listener").strip()
    if not (note and alive("0-" + note)):
        with socket.create_server(("127.0.0.1", port)) as server:
            argv = [sys.executable, "-IB", str(root() / "door.py"), "listen", folder.name, str(server.fileno())]
            quiet = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
            child = subprocess.Popen(argv, pass_fds=[server.fileno()], start_new_session=True, **quiet)
        write(folder / "listener", f"{child.pid}-{birth(child.pid)}")
    if not tailnet(port, f"tcp://127.0.0.1:{port}"):
        raise OSError("the tailnet node does not serve the port")


def close_listener(folder):
    """The way over the tailnet, with the connections that came over it."""
    note, port = read(folder / "listener").strip(), read(folder / "port")
    if note:
        end(lambda: descendants([int(note.split("-")[0])]) if alive("0-" + note) else set())
    if port.isdecimal() and len(port) < 6:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            tailnet(port)
    for name in ("listener", "port"):
        clear(folder / name)


def open_share(folder, share):
    (folder / "run").mkdir(mode=0o700, parents=True, exist_ok=True)
    if read(folder / "port") not in ("", str(share.get("port"))):  # The owner chose another way.
        close_listener(folder)
    if not (folder / "host.pub").exists():
        (folder / "host").unlink(missing_ok=True)
        argv = [KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(folder / "host")]
        subprocess.run(argv, check=True, stdin=subprocess.DEVNULL, capture_output=True)
    write(folder / "sshd_config", CONFIG.format(folder=folder))
    write(folder / "authorized_keys", share["key"] + "\n")
    write(folder / "until", str(share["until"]))
    if share.get("port"):
        write(folder / "port", str(share["port"]))
        open_listener(folder, share["port"])


def close(folder):
    """First no new login, then the end of everything that runs, then the folder."""
    for name in ("until", "authorized_keys"):
        clear(folder / name)
    close_listener(folder)
    ended = end(lambda: members(folder.name))
    shutil.rmtree(folder)
    return ended


def state(folder):
    """What the owner sees. The logs of ended connections are counted once and removed."""
    seen = json.loads(read(folder / "seen") or '{"logins": 0, "last_login": null}')
    sessions, logins, last = 0, seen["logins"], seen["last_login"] or 0
    for log in sorted((folder / "run").glob("*.log")):
        running, accepted = alive(log.stem), "Accepted publickey" in read(log)
        sessions += running and accepted
        if accepted:
            last = max(last, int(log.stem.split("-")[0]))
            logins += 1
        if not running:
            seen.update(logins=seen["logins"] + accepted, last_login=last or None)
            log.unlink()
    write(folder / "seen", json.dumps(seen))
    host = " ".join(read(folder / "host.pub").split()[:2])
    return {"host_key": host, "sessions": sessions, "logins": logins, "last_login": last or None}


def source():
    """This program, also when Python got it as an argument."""
    given = sys.orig_argv
    return given[given.index("-c") + 1] if "-c" in given else Path(__file__).read_text()


def apply(spec):
    os.umask(0o077)
    top = root()
    top.mkdir(parents=True, exist_ok=True)
    top.chmod(0o700)
    if (top / "lock").is_symlink() or not (top / "lock").is_file():
        clear(top / "lock")
    with (top / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if 0 < (known := revision(top / "revision")) - spec["revision"] <= AHEAD:
            return {"older": known}  # A newer list of the owner was here first.
        write(top / "revision", str(spec["revision"]))
        write(top / "door.py", source())
        out = {"ended": 0, "shares": {}, "failed": {}}
        for folder in top.iterdir():
            if folder.is_dir() and folder.name not in spec["shares"]:
                try:
                    out["ended"] += close(folder)
                except Exception as exc:  # noqa: BLE001 - one that cannot be removed holds back no other
                    out["failed"][folder.name] = f"{type(exc).__name__}: {exc}"[:200]
        for ident, share in spec["shares"].items():
            try:
                open_share(top / ident, share)
                out["shares"][ident] = state(top / ident)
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
