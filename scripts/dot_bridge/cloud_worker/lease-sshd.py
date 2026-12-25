"""Start the compute lease's public-key-only OpenSSH listener as the guest login user."""

import base64
import fcntl
import hashlib
import json
import os
import pwd
import re
import signal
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


PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy")
CA_NAMES = ("SSL_CERT_FILE", "CODEX_PROXY_CERT", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "PIP_CERT")
PROXY_URL = re.compile(r"https?://[A-Za-z0-9.\-]+(?::[0-9]{1,5})?/?")
NO_PROXY = re.compile(r"[A-Za-z0-9.,*:/\-\[\]]{1,4096}")


def session_environment(source=None):
    """The platform's proxy and CA settings for lease sessions, as validated data for sshd SetEnv.

    The daemon passes them to every session; nothing is sourced or evaluated as shell code."""
    environment = os.environ if source is None else source
    found = {name: environment[name] for name in PROXY_NAMES + CA_NAMES + ("PATH",) if environment.get(name)}
    out = {}
    # PATH: the platform runtime PATH plus the user's tool directories, so a non-login `ssh host cmd`
    # resolves the same attested binaries (python3, node, codex, uv) as the bake did. Validated entries only.
    if path := found.pop("PATH", None):
        home = Path.home()
        extra = [str(home / d) for d in (".local/bin", ".cargo/bin", ".local/opt/go/bin") if (home / d).is_dir()]
        entries = [e for e in path.split(":") if e]
        if all(re.fullmatch(r"/[A-Za-z0-9._/+\-]+", e) for e in extra + entries):
            out["PATH"] = ":".join(dict.fromkeys(extra + entries))
    for name, value in found.items():
        if name.lower() in ("http_proxy", "https_proxy"):
            ok = PROXY_URL.fullmatch(value) is not None
        elif name.lower() == "no_proxy":
            ok = NO_PROXY.fullmatch(value) is not None
        else:
            ok = value.startswith("/") and re.fullmatch(r"/[A-Za-z0-9._/\-]+", value) and Path(value).is_file()
        if ok:
            out[name] = value
    return out


def probe(port, key):
    result = subprocess.run(
        [KEYSCAN, "-4", "-T", "1", "-t", "ed25519", "-p", str(port), "127.0.0.1"],
        capture_output=True,
        timeout=4,
        text=True,
    )
    return any(line.split()[1:] == key.split() for line in result.stdout.splitlines())


# The container's PID 1 never reaps, and at about 32,000 processes the host cannot start another one. This parent
# of sshd adopts what sessions and detached jobs leave behind and reaps it. It ends after its last descendant.
# Its own process name and the ignored SIGTERM keep a user's `pkill python3` away from it. `compute status` reads
# the name, which is set only while it reaps. A handler, not SIG_IGN: sshd would inherit that.
REAPER = """
import os,signal,subprocess,sys
signal.signal(signal.SIGTERM,lambda *_:None)
try:
    import ctypes
    libc=ctypes.CDLL(None,use_errno=True)
    if libc.prctl(36,1,0,0,0):
        raise OSError(ctypes.get_errno(),"PR_SET_CHILD_SUBREAPER")
    libc.prctl(15,b"dbr-reaper",0,0,0)
except (ImportError,OSError,AttributeError) as exc:
    print("Ended sessions are not reaped:",exc,file=sys.stderr,flush=True)
daemon=subprocess.Popen(sys.argv[1:],stdin=subprocess.DEVNULL)
while True:
    try:
        os.wait()
    except ChildProcessError:
        break
"""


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
            environment = session_environment()
            setenv = (" ".join(f"{k}={v}" for k, v in sorted(environment.items())) + "\n") if environment else ""
            write(
                config,
                f'Port {port}\nHostKey "{host}"\nAuthorizedKeysFile "{authorized}"\n'
                f'PidFile "{work / "sshd.pid"}"\n' + (f"SetEnv {setenv}" if setenv else "") + template,
            )
        port = int(config.read_text().splitlines()[0].removeprefix("Port "))
        if not 1024 <= port <= 65535:
            raise ValueError("Invalid lease SSH port")
        argv = [SSHD, "-f", str(config)]
        subprocess.run([*argv, "-t"], check=True, stdin=subprocess.DEVNULL)
        existing = probe(port, pub)
        if not existing:
            with open_log(work, "sshd.log") as log:
                proc = subprocess.Popen(
                    [sys.executable, "-IB", "-c", REAPER, *argv, "-D", "-e"],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                    close_fds=True,
                    # The sessions get theirs from SetEnv above, and none of what the platform set for its programs.
                    env={k: os.environ[k] for k in ("PATH", "HOME", "USER", "LANG", "TZ") if k in os.environ},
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
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGTERM)  # the reaper and sshd
                    proc.wait(timeout=5)
                raise
        pid = int((work / "sshd.pid").read_text().strip())
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if Path(f"/proc/{pid}/comm").read_text().strip() != "sshd":
            raise RuntimeError("Lease listener process changed")
        if existing:
            with open_log(work, "sshd.log") as log:
                expected = os.fstat(log.fileno())
                descriptors = Path(f"/proc/{pid}/fd")
                stdout = (descriptors / "1").stat()
                stderr = (descriptors / "2").stat()
                if not os.path.samestat(stderr, expected) or not (
                    os.path.samestat(stdout, expected) or os.path.samestat(stdout, os.stat(os.devnull))
                ):
                    raise ValueError("unconfined lease daemon output")
        binding = dict(lease=handle, port=port, pid=pid, birth=fields[19])
        write(work / "listener.json", json.dumps(binding))
        digest = hashlib.sha256(base64.b64decode(pub.split()[1])).digest()
        return dict(
            handle=handle,
            port=port,
            host_key=pub,
            fingerprint="SHA256:" + base64.b64encode(digest).decode().rstrip("="),
            boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        )


if __name__ == "__main__":
    print(json.dumps(start(sys.argv[1], sys.argv[2])))
