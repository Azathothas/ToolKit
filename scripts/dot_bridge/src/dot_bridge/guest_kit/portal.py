"""Run on the container as its login user. Rebind only this lease's certified relay."""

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
    for table in ("tcp", "tcp6"):
        for line in (proc / "net" / table).read_text().splitlines()[1:]:
            f = line.split()
            if f[3] == "0A" and int(f[1].split(":")[1], 16) == 8080 and f"socket:[{f[9]}]" in held:
                return True
    return False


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


def start(lease, origin, pid, birth, verifier, *host):
    if not re.fullmatch(r"env-[a-f0-9]{32}", lease) or not re.fullmatch(r"https://[a-z0-9-]+\.chatgpt\.site", origin):
        raise ValueError("invalid guest portal")
    root = Path("/workspace") / lease
    if root.resolve(strict=True) != root or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise ValueError("unsafe guest lease root")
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
            env={**os.environ, **credentials},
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
    try:
        start(*sys.argv[1:])
    except MissingLegacyCredential:
        print("legacy-first-use")
