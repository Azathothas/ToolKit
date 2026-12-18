"""Run inside a disposable Linux PID, network and private mount namespace."""

import hashlib
import json
import os
import pwd
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path

root = Path(sys.argv[1])
home = root / "home"
home.mkdir()
os.chown(home, 1000, 1000)
uid = pwd.getpwuid(1000)
passwd = root / "passwd"
lines = [line for line in Path("/etc/passwd").read_text().splitlines() if line.split(":")[2] != "1000"]
lines.append(f"agent:x:1000:1000:Fixture:{home}:/bin/sh")
passwd.write_text("\n".join(lines) + "\n")
subprocess.run(["mount", "--bind", str(passwd), "/etc/passwd"], check=True)
subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
# These addresses exist only inside the fixture's private network namespace.
tail_v4 = "100.64.0.2"
tail_v6 = "fd7a:115c:a1e0::2"
subprocess.run(["ip", "address", "add", tail_v4 + "/32", "dev", "lo"], check=True)
subprocess.run(["ip", "-6", "address", "add", tail_v6 + "/128", "dev", "lo", "nodad"], check=True)
# Ensure locked-account policy on the host does not affect the isolated test account.
shadow = root / "shadow"
shadow.write_text("agent:*:19000:0:99999:7:::\n")
shadow.chmod(0o600)
subprocess.run(["mount", "--bind", str(shadow), "/etc/shadow"], check=True)
share = home / ".local/share/dot-bridge-cloud-worker"
state = home / ".local/state/dot-bridge-cloud-worker"
for directory in (share, state):
    directory.mkdir(parents=True)
for filename in ("lease-sshd.py", "lease-sshd.conf"):
    (share / filename).write_bytes((root / filename).read_bytes())
subprocess.run(["chown", "-R", "1000:1000", str(home)], check=True)
os.setgroups([])
os.setgid(1000)
os.setuid(1000)
os.environ["HOME"] = str(home)
handle = "env-" + "c" * 32


def key(name):
    path = home / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-C", "", "-N", "", "-f", str(path)], check=True)
    return path


good, wrong = key("client"), key("wrong")
argv = [sys.executable, "-IB", str(share / "lease-sshd.py"), handle, good.with_suffix(".pub").read_text().strip()]
try:
    receipt = json.loads(subprocess.check_output(argv))
except subprocess.CalledProcessError:
    log = state / "leases" / handle / "sshd.log"
    if log.exists():
        print(log.read_text(), file=sys.stderr)
    raise
assert receipt == json.loads(subprocess.check_output(argv))
assert receipt["port"] > 1023 and receipt["handle"] == handle
# Prove the daemon is alive on loopback while the same port refuses both addresses.
for address in (tail_v4, tail_v6):
    try:
        with socket.create_connection((address, receipt["port"]), timeout=2):
            raise AssertionError(f"lease daemon reachable at {address}")
    except ConnectionRefusedError:
        pass
with socket.create_connection(("127.0.0.1", receipt["port"]), timeout=2) as listener:
    assert listener.makefile("rb").readline(256).startswith(b"SSH-2.0-OpenSSH")
known = home / "known_hosts"
known.write_text(handle + " " + receipt["host_key"] + "\n")


def ssh(identity, command, *, proxy=None, payload=None):
    extra = ["-o", "ProxyCommand=" + proxy] if proxy else []
    return subprocess.run(
        [
            "ssh",
            "-F",
            "/dev/null",
            "-T",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "HostKeyAlias=" + handle,
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            "UserKnownHostsFile=" + str(known),
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "IdentityAgent=none",
            "-i",
            str(identity),
            "-p",
            str(receipt["port"]),
            *extra,
            "agent@127.0.0.1",
            command,
        ],
        input=payload,
        capture_output=True,
        timeout=30,
    )


with socket.socket() as origin:
    origin.bind(("127.0.0.1", 0))
    port = origin.getsockname()[1]
os.environ["DBRELAY_LEASE_TOKEN"] = "a1" * 32
listener = json.loads(
    (Path.home() / ".local/state/dot-bridge-cloud-worker/leases" / handle / "listener.json").read_text()
)
certified = [str(receipt["port"]), str(listener["pid"]), listener["birth"]]
with subprocess.Popen(
    [
        str(root / "dbrelay"),
        "ws-serve",
        "-listen",
        f"127.0.0.1:{port}",
        "-origin",
        "https://fixture.chatgpt.site",
        "-lease",
        handle,
        "-port",
        certified[0],
        "-pid",
        certified[1],
        "-birth",
        certified[2],
    ],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
) as relay:
    try:
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.025)
        for mode, proxy in (
            ("direct", None),
            ("exec-stream", shlex.join([str(root / "dbrelay"), "stream", handle, *certified])),
            ("portal", shlex.join([sys.executable, "-IB", str(root / "proxy.py"), str(port)])),
        ):
            known.write_text(handle + " " + receipt["host_key"] + "\n")
            accepted = ssh(good, "id -un", proxy=proxy)
            assert accepted.returncode == 0 and accepted.stdout.strip() == b"agent", (accepted.stderr, accepted.stdout)
            rejected = ssh(wrong, "true", proxy=proxy)
            assert rejected.returncode == 255 and b"Permission denied (publickey)" in rejected.stderr, rejected.stderr
            # Modern OpenSSH charges all loopback relays to one source. Preserve
            # its failed-auth penalty and wait for the harmless positive control.
            until = time.monotonic() + 30
            while ssh(good, "true", proxy=proxy).returncode != 0:
                assert time.monotonic() < until, "SSH positive control did not recover"
                time.sleep(2)
            for size in (262144, 4194304):
                payload = os.urandom(size)
                result = ssh(good, "tee fixture-output | sha256sum", proxy=proxy, payload=payload)
                assert (
                    result.returncode == 0 and result.stdout.split()[0].decode() == hashlib.sha256(payload).hexdigest()
                ), (mode, size, result.returncode, result.stderr[-1200:], result.stdout[:80])
                result = ssh(good, "cat fixture-output", proxy=proxy)
                assert result.returncode == 0 and result.stdout == payload
            # Aborted handshakes from loopback (the source every relay shares) must not lock the next login
            # out: the lease config exempts loopback from OpenSSH per-source penalties.
            for _ in range(20):
                with socket.create_connection(("127.0.0.1", receipt["port"]), timeout=2) as aborted:
                    aborted.recv(64)
            for _ in range(3):
                assert ssh(wrong, "true", proxy=proxy).returncode == 255
            started = time.monotonic()
            assert ssh(good, "true", proxy=proxy).returncode == 0, "login penalised after aborted handshakes"
            assert time.monotonic() - started < 10
            known.write_text(handle + " " + wrong.with_suffix(".pub").read_text())
            mismatch = ssh(good, "true", proxy=proxy)
            assert mismatch.returncode == 255 and b"Host key verification failed" in mismatch.stderr
            print(
                mode, "correct key accepted, wrong key and wrong host refused, 256 KiB and 4 MiB round trips verified"
            )
    finally:
        for line in (state / "leases" / handle / "sshd.log").read_text().splitlines():
            if any(word in line.lower() for word in ("penalty", "penalised", "penalized", "refusing", "throttl")):
                print(line, file=sys.stderr)
        relay.terminate()
