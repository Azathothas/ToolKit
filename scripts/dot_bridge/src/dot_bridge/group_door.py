# SPDX-License-Identifier: 0BSD
"""The door of one machine of a group (compute_group). It runs on the machine as its user, with the standard library
only, and takes the care of processes and files from share_door, which lies beside it.

    apply      bring this machine in line with the owner's list, which is JSON on stdin, and print its own part of it
    look       start again what has ended, and print the same
    leave      end everything of the group here and delete its files, with the key
    run        hold the door: one OpenSSH server for each connection that the relay brings
    dial NAME  the way to another machine of the group, as the ProxyCommand of ssh

Both keys of the machine are made here and never leave it. The others get the public halves from the owner's PC, which
is in no connection. The relay carries SSH and sees no content. Nothing listens on the network of the machine: the
relay's program brings each connection to a socket in a folder of this user."""

import base64
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.append(os.path.dirname(os.path.abspath(__file__)))

import share_door as door  # noqa: E402

TOP = Path.home() / ".local/state/dot-bridge-group"
PODNET, SOCKET, UNIT = TOP / "podnet", TOP / "door.sock", "dot-bridge-group.service"
SYSTEMD = Path("/run/systemd/system")
CONFIG_LINE = b"Include dot-bridge-group.conf\n"
LEAD_S = 3600  # A pair with less time than this is replaced at a look.
READY_S = 20
CONNECTIONS = 64  # Maximum number of simultaneous server processes at the group door.
UNREACHED = 69  # EX_UNAVAILABLE includes a cut session.
TRY_S = 12  # So long can the other machine be away for a moment, for example because its door starts again.
CLOSE_S = 10  # So long can podnet take to end its session after ssh has ended.
RESTRICTED = "AllowTcpForwarding no\nAllowStreamLocalForwarding no\n"  # The first word about a thing counts.
SERVICE = """[Unit]
Description=The door of this machine for the other machines of its group
[Service]
User={user}
ExecStart=/usr/bin/python3 -IB {program} run
Restart=always
RestartSec=3
KillMode=process
TasksMax=infinity
OOMPolicy=continue
[Install]
WantedBy=multi-user.target
"""


def stored(name):
    return json.loads(door.read(TOP / name) or "{}")


# --- the relay: only these three know what a pair is and how podnet takes it ---------------------------------


def own_pair():
    """The pair of this machine at the relay: its name, the token of those who connect, and its end. The token of the
    node stays in podnet's own folder."""
    pair = stored("pair")
    if pair.get("expires", 0) - time.time() < LEAD_S:
        done = podnet("pair", "--json")
        if done.returncode:
            raise OSError("the relay gave no pair: " + told(done.stderr))
        made = json.loads(done.stdout)
        pair = {"name": made["name"], "token": made["connect_token"], "expires": made["expires"] // 1000}
        door.write(TOP / "pair", json.dumps(pair))
    return pair


def node(pair):
    return [str(PODNET), "relay", "node", pair["name"], "--to", f"unix:{SOCKET}", "--resume", "--json", "-q"]


def router_identity():
    info = PODNET.stat()
    return [info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size]


def accepts_wait():
    # Probe the installed parser without connecting to a peer or reading user input.
    help_result = subprocess.run(
        [str(PODNET), "relay", "connect", "--wait", "0", "--help"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
    )
    return help_result.returncode != 64


def way_in(pair, token_file):
    # An interrupted update may leave the pairs and the installed binary from different revisions.
    supported = pair.get("wait_supported")
    if type(supported) is not bool or pair.get("router") != router_identity():
        supported = accepts_wait()
    wait = ["--wait", str(TRY_S)] if supported else []
    return [
        str(PODNET),
        "relay",
        "connect",
        pair["name"],
        "--token-file",
        str(token_file),
        "--resume",
        *wait,
        "-q",
    ]


def environment():
    """The way out of the machine, as the list found it, also for a program of the user with an empty environment."""
    return {**stored("proxy"), **os.environ, "PODNET_STATE_DIR": str(TOP / "relay")}


def podnet(*words):
    argv = [str(PODNET), "relay", *words]
    return subprocess.run(argv, env=environment(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)


def told(text, which=-1):
    return " ".join((text.strip().splitlines() or ["no reason given"])[which].split())[:300]


def fetch(sha256, sources):
    """podnet by its digest. In a guest the copy of the router is outside of the guest."""

    def right(path):
        with contextlib.suppress(OSError), path.open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest() == sha256

    new = PODNET.with_suffix(".new")
    if right(PODNET):
        return
    try:
        for source in sources:
            limits = ["--proto", "=https", "--proto-redir", "=https", "--connect-timeout", "20", "--max-time", "150"]
            argv = ["curl", "-fsSL", *limits, "-H", "Accept: application/octet-stream", "-o", str(new), source]
            subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True)
            if right(new):
                new.chmod(0o700)
                os.replace(new, PODNET)
                return
        raise OSError(
            "The pinned podnet download was unavailable or incomplete. Check access to its release and repeat the group update."
        )
    finally:
        new.unlink(missing_ok=True)


# --- the door ------------------------------------------------------------------------------------------------


def permitted():
    """The fingerprints of the keys that the list has now."""
    keys = [line.split()[2] for line in door.read(TOP / "authorized_keys").splitlines()]
    return {
        "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(k)).digest()).decode().rstrip("=") for k in keys
    }


def accepted(log):
    found = re.search(r"^Accepted publickey for .* (SHA256:\S+)$", door.read(log), re.M)
    return found and found[1]


def serve(peer, number):
    """A login finds the same settings as one of the owner: the way out of the machine, and a PATH from its shell."""
    log = TOP / "run" / f"{number}.log"
    words = [f"{name}={value}" for name, value in stored("proxy").items() if door.VALUE.fullmatch(value)]
    argv = [door.SSHD, "-i", "-f", str(TOP / "sshd_config"), "-E", str(log)]
    argv += ["-o", "SetEnv=" + " ".join(words)] if words else []
    with peer:
        return subprocess.Popen(argv, stdin=peer, stdout=peer, stderr=subprocess.DEVNULL), log


def running():
    """The process that holds the door, or None."""
    note = door.read(TOP / "runs").strip()
    return int(note.split("-")[0]) if note and door.alive("0-" + note) else None


def shut():
    door.end(lambda: door.descendants([pid]) if (pid := running()) else set())


def run():
    """Until the machine leaves the group. A connection of somebody who is not in the list any more ends."""
    os.umask(0o077)
    with (TOP / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        door.write(TOP / "runs", f"{os.getpid()}-{door.birth(os.getpid())}")
        libc = ctypes.CDLL(None)  # The node ends with the door, also if that is killed: a node alone says it is there.
        shutil.rmtree(TOP / "run", ignore_errors=True)
        (TOP / "run").mkdir()
        door.clear(SOCKET)
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(SOCKET))
            server.listen(CONNECTIONS)
            server.settimeout(1)
            relay, live, number, pause, again = None, [], 0, 1, 0.0
            while pair := stored("pair"):
                now = time.monotonic()
                if (relay is None or relay.poll() is not None) and now >= again and (TOP / "authorized_keys").exists():
                    pause = 1 if now - again > 120 else min(60, pause * 2)
                    again = now + pause
                    with (TOP / "ready").open("w") as ready, (TOP / "node.log").open("a") as log:
                        relay = subprocess.Popen(
                            node(pair),
                            env=environment(),
                            stdin=subprocess.DEVNULL,
                            stdout=ready,
                            stderr=log,
                            preexec_fn=lambda: libc.prctl(1, signal.SIGKILL),
                        )
                with contextlib.suppress(OSError):  # Nobody came, or no process is free.
                    peer, _ = server.accept()
                    if len(live) < CONNECTIONS:
                        live.append(serve(peer, number := number + 1))
                    peer.close()
                if (TOP / "node.log").stat().st_size > door.LARGEST:
                    os.truncate(TOP / "node.log", 0)
                known = permitted()
                for one in list(live):
                    if one[0].poll() is not None:
                        live.remove(one)
                        door.clear(one[1])
                    elif (who := accepted(one[1])) and who not in known:
                        # Each sshd owns exactly one transport, including all its multiplexed channels.
                        # A detached job can still be its descendant. Revoke the login alone.
                        one[0].terminate()


def unit(program):
    """A guest starts the door again by itself after a restart. A container has nothing that could do that."""
    if not SYSTEMD.is_dir():
        return False
    text = SERVICE.format(user=pwd.getpwuid(os.getuid()).pw_name, program=program)
    order = 'printf %s "$1" > "/etc/systemd/system/$2" && systemctl daemon-reload && systemctl enable "$2" && '
    argv = ["sudo", "-n", "sh", "-c", order + 'systemctl restart "$2"', "_", text, UNIT]
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True).returncode == 0


def start():
    if running():
        return
    program = TOP / "group_door.py"
    if not unit(program):
        quiet = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
        subprocess.Popen([sys.executable, "-IB", str(program), "run"], cwd=TOP, start_new_session=True, **quiet)


# --- the owner's list ----------------------------------------------------------------------------------------


@contextlib.contextmanager
def alone():
    os.umask(0o077)
    with (TOP / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def key(name):
    if not (TOP / f"{name}.pub").exists():
        door.clear(TOP / name)
        argv = [door.KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(TOP / name)]
        subprocess.run(argv, check=True, stdin=subprocess.DEVNULL, capture_output=True)
    return " ".join(door.read(TOP / f"{name}.pub").split()[:2])


def ssh_config(text):
    """At the start of the user's own file, so that no `Host *` there takes the user or the pinned host key from a
    machine of the group. A name that leads somewhere in the user's file stays the user's. None: out with it."""
    folder = (Path.home() / ".ssh").resolve()
    config, own = folder / "config", folder / "dot-bridge-group.conf"
    record = stored("ssh-files")
    if record and text is not None and (str(config.resolve()), str(folder)) != (record["place"], record["folder"]):
        # A user may redirect config between syncs. Finish with the old target
        # before recording the initial state of the new one.
        ssh_config(None)
        (TOP / "ssh-files").unlink()
        record = {}
    if not record:
        legacy = (
            (TOP / "sshd_config").exists()
            and own.is_file()
            and not own.is_symlink()
            and own.read_bytes().startswith(b"# Written by dot_bridge: the other machines of this group.")
        )
        if text is None and not legacy:
            return
        if os.path.lexists(own) and not legacy:
            raise OSError(f"{own} already exists. Move it aside before joining the group.")
        line = CONFIG_LINE
        old_lines = config.read_bytes().splitlines() if config.exists() else []
        while not legacy and line.rstrip() in old_lines:
            line = b" " + line
        # Publish ownership before creating anything in the user's directory. An old
        # installation did not record absence, so preserve an empty file in that case.
        record = dict(
            folder=str(folder),
            place=str(config.resolve()),
            had_folder=folder.exists(),
            had_config=config.exists(),
            line=line.decode(),
            stage=".dot-bridge-" + secrets.token_hex(16),
        )
        door.write(TOP / "ssh-files", json.dumps(record))

    folder, place = Path(record["folder"]), Path(record["place"])
    own = folder / "dot-bridge-group.conf"
    line = record["line"].encode()

    def publish(target, data):
        stage = target.with_name(record["stage"])
        stage.unlink(missing_ok=True)
        with stage.open("xb") as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(data)
        if target.exists():
            info = target.stat()
            os.chown(stage, info.st_uid, info.st_gid)
            shutil.copystat(target, stage)
        os.replace(stage, target)

    old = place.read_bytes() if place.is_file() and not place.is_symlink() else b""
    users = re.sub(rb"^" + re.escape(line[:-1]) + rb"(?:\r?\n|\Z)", b"", old, count=1, flags=re.M)
    if text is None:
        own.unlink(missing_ok=True)
    else:
        folder.mkdir(mode=0o700, exist_ok=True)
        blocks = re.split(r"^\s*(?=(?:Host|Match)[\s=])", users.decode(errors="replace"), flags=re.M | re.I)
        ways = [one for one in blocks if re.search(r"^\s*(HostName|ProxyCommand|ProxyJump)[\s=]", one, re.M | re.I)]
        lines = [found[1] for one in ways if (found := re.match(r"Host[\s=]+(.*)", one, re.I))]
        taken = {name.strip('"') for line in lines for name in line.split()}
        parts = re.split(r"^(?=# machine )", text, flags=re.M)
        publish(own, "".join(part for part in parts if taken.isdisjoint(part.split()[2:3])).encode())
    new = users if text is None else line + users
    if new != old:
        if not new and not record["had_config"]:
            place.unlink()
        else:
            publish(place, new)
    if text is None:
        for parent in {folder, place.parent}:
            (parent / record["stage"]).unlink(missing_ok=True)
        if not record["had_folder"] and folder.exists():
            try:
                folder.rmdir()
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY:
                    raise


def apply(spec):
    with alone():
        if 0 < (known := door.revision(TOP / "revision")) - spec["revision"] <= door.AHEAD:
            return {"older": known}
        fetch(**spec["podnet"])
        proxy = {k: v for k, v in os.environ.items() if door.PASSED.fullmatch(k) and k.upper() != "PATH"}
        door.write(TOP / "proxy", json.dumps(proxy))
        for name in ("authorized_keys", "known_hosts", "name"):
            door.write(TOP / name, spec[name])
        door.write(TOP / "sshd_config", RESTRICTED + door.CONFIG.format(folder=TOP))
        (TOP / "tokens").mkdir(exist_ok=True)
        capability = {}
        if spec["pairs"]:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                capability = dict(router=router_identity(), wait_supported=accepts_wait())
        for name, pair in spec["pairs"].items():
            pair.update(capability)
            door.write(TOP / "tokens" / name, pair.pop("token"))
        door.write(TOP / "pairs", json.dumps(spec["pairs"]))
        for old in (TOP / "tokens").iterdir():
            if old.name not in spec["pairs"]:
                door.clear(old)
        ssh_config(spec["ssh_config"])
        door.write(TOP / "revision", str(spec["revision"]))
        return state()


def state():
    """Start what does not run, and say what the others have to know of this machine."""
    before = stored("pair")
    keys, pair = {name: key(name) for name in ("client", "host")}, own_pair()
    if before and before != pair:
        shut()
    start()
    until = time.monotonic() + READY_S
    while not (up := bool(running() and door.read(TOP / "ready").strip())) and time.monotonic() < until:
        time.sleep(0.2)
    return {**keys, "pair": pair, "up": up, "why": None if up else told(door.read(TOP / "node.log"))}


def look():
    with alone():
        return state()


def leave():
    """First the ways in and out, then the pair, then the files. It can be repeated."""
    if not TOP.is_dir():
        return {"left": True}
    with alone():
        pair = stored("pair")
        for name in ("authorized_keys", "client", "client.pub", "tokens"):
            door.clear(TOP / name)
        # Keep the node alive until it has told operators that this pair ended.
        if pair and PODNET.exists():
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                podnet("stop", pair["name"])
        door.clear(TOP / "pair")
        if SYSTEMD.is_dir():
            order = 'systemctl disable --now "$1"; rm -f "/etc/systemd/system/$1"; systemctl daemon-reload'
            subprocess.run(["sudo", "-n", "sh", "-c", order, "_", UNIT], stdin=subprocess.DEVNULL, capture_output=True)
        shut()
        door.end(lambda: door.descendants(dials()))
        ssh_config(None)
        shutil.rmtree(TOP)
    return {"left": True}


def dials():
    """The connections from here to the others."""
    mark = f"{TOP / 'group_door.py'}\0dial\0".encode()
    for name in filter(str.isdigit, os.listdir("/proc")):
        with contextlib.suppress(OSError):
            if mark in Path(f"/proc/{name}/cmdline").read_bytes():
                yield int(name)


# --- to another machine --------------------------------------------------------------------------------------


def dial(name):
    """Let podnet wait for the node before it opens the SSH stream. A cut stream cannot be replayed."""
    pair = stored("pairs").get(name)
    if pair is None:
        print(f"{name} is not in the group of this lease any more.", file=sys.stderr)
        return UNREACHED
    child = None

    def stop(number, _):
        """ssh has ended, and podnet sees that on its stdin. A session that is cut before podnet has ended it keeps its
        place at the other machine for 10 minutes, and after 40 of them nobody comes in there."""
        with contextlib.suppress(OSError):  # A second signal finds it closed.
            os.close(2)  # Who reads the output of ssh waits for its end.
        if child is not None:
            if number != signal.SIGTERM:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    child.wait(CLOSE_S)
            child.terminate()
        os._exit(1)

    for number in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(number, stop)
    began = time.monotonic()
    argv = way_in(pair, TOP / "tokens" / name)  # A Ctrl-C of the terminal must not cut it either.
    child = subprocess.Popen(argv, env=environment(), stderr=subprocess.PIPE, process_group=0)
    with contextlib.suppress(subprocess.TimeoutExpired):
        child.wait(2)
    if child.returncode is None:
        # ssh sees EOF from podnet only after this parent releases its copy of the output.
        nothing = os.open(os.devnull, os.O_RDWR)
        try:
            os.dup2(nothing, 0)
            os.dup2(nothing, 1)
        finally:
            os.close(nothing)
    said = child.stderr.read().decode(errors="replace")
    code, now = child.wait(), time.monotonic()
    if code == 66:
        print(
            f"The group token file for {name} is missing. No connection opened. "
            "On your PC, run dot_bridge compute group LEASE --join TEAM again for this lease.",
            file=sys.stderr,
        )
        return code
    if code:
        own = door.read(TOP / "name").strip()
        over = "Its pair at the relay is over, and your PC has to bring the next one. " * (
            pair["expires"] < time.time()
        )
        # podnet ends with 69 for a session that was cut, too. Then what ssh carried is not whole.
        what = "Cut or failed: the connection" if code == UNREACHED else "Connection failed"
        if code == UNREACHED:
            over += "The remote command may have run. Check its result before repeating it. "
        print(
            f"{what} to {name} over the relay: {told(said, 0)}\n{over}The way through your PC is slower and "
            f"needs no relay. Run there: scp -3 {own}.dbr:FILE {name}.dbr:FILE",
            file=sys.stderr,
        )
    elif now - began < 2:  # podnet says nothing about it.
        print(
            f"{name} closed the connection. Its group door accepts up to {CONNECTIONS} connections. If it is full, close one and retry.",
            file=sys.stderr,
        )
    return code


def main(verb, *words):
    if verb == "run":
        run()
    elif verb == "dial":
        sys.exit(dial(*words))
    else:
        print(json.dumps({"apply": apply, "look": look, "leave": leave}[verb](*words)))


if __name__ == "__main__":
    main(*sys.argv[1:])
