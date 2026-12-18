"""Start the compute lease's public-key-only OpenSSH listener as the guest login user."""

import base64
import fcntl
import hashlib
import json
import os
import pwd
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SSHD = "/usr/sbin/sshd"
KEYGEN = "/usr/bin/ssh-keygen"
KEYSCAN = "/usr/bin/ssh-keyscan"


def ed25519(value):
    fields = value.split()
    if len(fields) != 2 or fields[0] != "ssh-ed25519":
        raise ValueError("Expected one Ed25519 public key")
    data = base64.b64decode(fields[1], validate=True)
    if len(data) != 51 or data[:19] != bytes.fromhex("0000000b") + b"ssh-ed25519" + bytes.fromhex("00000020"):
        raise ValueError("Invalid Ed25519 public key")
    return "ssh-ed25519 " + base64.b64encode(data).decode()


def private_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Unsafe lease state directory")
    return path


def write(path, value):
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def probe(port, key):
    result = subprocess.run(
        [KEYSCAN, "-4", "-T", "1", "-t", "ed25519", "-p", str(port), "127.0.0.1"],
        capture_output=True,
        timeout=4,
        text=True,
    )
    return any(line.split()[1:] == key.split() for line in result.stdout.splitlines())


def start(handle, client):
    user = pwd.getpwuid(os.getuid())
    if user.pw_name != "agent" or os.geteuid() == 0 or not re.fullmatch("env-[0-9a-f]{32}", handle):
        raise ValueError("Expected an agent-owned compute lease")
    os.umask(0o077)
    client = ed25519(client)
    home = Path(user.pw_dir)
    parent = home / ".local/state/dot-bridge-cloud-worker"
    work = private_dir(private_dir(parent / "leases") / handle)
    with (work / "start.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        authorized = work / "authorized_keys"
        if authorized.exists():
            if authorized.read_text().strip() != client:
                raise ValueError("Lease client identity changed")
        else:
            write(authorized, client + "\n")
        host = work / "host"
        if not host.exists():
            subprocess.run([KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(host)], check=True)
        pub = ed25519(subprocess.check_output([KEYGEN, "-y", "-P", "", "-f", str(host)], text=True))
        if pub == client:
            raise ValueError("Conflicting SSH identities")
        config = work / "sshd_config"
        if not config.exists():
            with socket.socket() as candidate:
                candidate.bind(("127.0.0.1", 0))
                port = candidate.getsockname()[1]
            template = Path(__file__).with_name("lease-sshd.conf").read_text()
            write(
                config,
                f'Port {port}\nHostKey "{host}"\nAuthorizedKeysFile "{authorized}"\n'
                f'PidFile "{work / "sshd.pid"}"\n' + template,
            )
        port = int(config.read_text().splitlines()[0].removeprefix("Port "))
        if not 1024 <= port <= 65535:
            raise ValueError("Invalid lease SSH port")
        argv = [SSHD, "-f", str(config)]
        subprocess.run([*argv, "-t"], check=True, stdin=subprocess.DEVNULL)
        if not probe(port, pub):
            with (work / "sshd.log").open("ab") as log:
                proc = subprocess.Popen(
                    [*argv, "-D", "-e"],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                    close_fds=True,
                )
            try:
                for _ in range(30):
                    if proc.poll() is not None:
                        raise RuntimeError("Lease SSH daemon exited")
                    if probe(port, pub):
                        break
                    time.sleep(0.1)
                else:
                    raise RuntimeError("Lease SSH host identity unavailable")
            except BaseException:
                proc.terminate()
                proc.wait(timeout=5)
                raise
        pid = int((work / "sshd.pid").read_text().strip())
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if Path(f"/proc/{pid}/comm").read_text().strip() != "sshd":
            raise RuntimeError("Lease listener process changed")
        binding = dict(lease=handle, port=port, pid=pid, birth=fields[19])
        write(work / "listener.json", json.dumps(binding))
        digest = hashlib.sha256(base64.b64decode(pub.split()[1])).digest()
        return dict(
            handle=handle,
            port=port,
            host_key=pub,
            fingerprint="SHA256:" + base64.b64encode(digest).decode().rstrip("="),
        )


if __name__ == "__main__":
    print(json.dumps(start(sys.argv[1], sys.argv[2])))
