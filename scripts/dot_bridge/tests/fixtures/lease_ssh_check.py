"""Run inside a disposable Linux PID, network and private mount namespace."""

import json
import os
import pwd
import socket
import subprocess
import sys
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


def ssh(identity):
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
            "agent@127.0.0.1",
            "id -un",
        ],
        capture_output=True,
        timeout=8,
    )


accepted = ssh(good)
assert accepted.returncode == 0 and accepted.stdout.strip() == b"agent", (accepted.stderr, accepted.stdout)
rejected = ssh(wrong)
assert rejected.returncode == 255 and b"Permission denied (publickey)" in rejected.stderr, rejected.stderr
known.write_text(handle + " " + wrong.with_suffix(".pub").read_text())
mismatch = ssh(good)
assert mismatch.returncode == 255 and b"Host key verification failed" in mismatch.stderr
print("uid=1000 correct key accepted; wrong key refused; wrong host refused; repeat start preserved identity")
