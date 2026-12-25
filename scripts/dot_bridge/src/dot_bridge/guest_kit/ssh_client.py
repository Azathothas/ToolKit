#!/usr/bin/python3 -I
"""Check the disk-derived host key before every local connection to guest sshd."""

import base64
import os
import subprocess
import sys
from pathlib import Path


def host_key(debugfs, disk):
    key = subprocess.run(
        [str(debugfs), "-R", "cat /etc/ssh/ssh_host_ed25519_key.pub", str(disk)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=5,
    ).stdout
    return checked(key)


def told_key(path):
    """The Ed25519 key in rw/ssh-host-keys of the seed: one public key on each line."""
    lines = [line for line in path.read_bytes()[:16384].splitlines() if line.startswith(b"ssh-ed25519 ")]
    return checked(lines[0] if lines else b"")


def checked(line):
    key = line.split()
    if len(key) < 2 or key[0] != b"ssh-ed25519":
        raise ValueError("guest SSH key is not available on the guest disk")
    wire = base64.b64decode(key[1], validate=True)
    if len(wire) != 51 or wire[:19] != bytes.fromhex("0000000b") + b"ssh-ed25519" + bytes.fromhex("00000020"):
        raise ValueError("invalid guest host key")
    return b" ".join(key[:2])


def pin(directory, key):
    path = directory / "known_hosts"
    line = b"[127.0.0.1]:2022 " + key + b"\n"
    # Publish the completed file without replacing a pin installed by another caller.
    import tempfile

    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass
        finally:
            tmp.unlink(missing_ok=True)
    if path.is_symlink() or path.read_bytes() != line:
        raise ValueError("guest host key changed")
    return path


def strict_options(known):
    return [
        "-F",
        "/dev/null",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"UserKnownHostsFile={known}",
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        "UpdateHostKeys=no",
        "-o",
        "HostKeyAlgorithms=ssh-ed25519",
        "-o",
        "IdentityAgent=none",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "PreferredAuthentications=publickey",
        "-o",
        "BatchMode=yes",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
        "-o",
        "ConnectTimeout=5",
    ]


if __name__ == "__main__":
    # This entry point replaces ssh inside the installer's mount namespace. OpenSSH
    # takes the first value of each -o setting, so its later defaults cannot undo the pin.
    directory = Path(os.environ["DOT_BRIDGE_GUEST_HOME"]).parent
    known = pin(directory, host_key(directory / "in/debugfs", directory / "vm/root.ext4"))
    os.execv("/usr/bin/ssh", ["ssh", *strict_options(known), *sys.argv[1:]])
