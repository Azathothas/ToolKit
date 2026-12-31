# SPDX-License-Identifier: 0BSD
"""Identify service-owned state on the lease. Only paths leave the inventory."""

import base64
import hashlib
import json
import os
from pathlib import PurePosixPath
import posixpath
import re
import shlex

RUNTIME_NAMES = {
    "host_key",
    "host_key.pub",
    "authorized_keys",
    "authorized_keys2",
    "sshd_config",
    "port.json",
    "listener.json",
    "tailscaled.state",
    "tailscaled.log.conf",
    "machine-id",
}
PROJECT_LOCKS = {
    "cargo.lock",
    "gemfile.lock",
    "pipfile.lock",
    "poetry.lock",
    "uv.lock",
    "pdm.lock",
    "yarn.lock",
    "composer.lock",
    "flake.lock",
    "bun.lock",
    "mix.lock",
    "pubspec.lock",
    "packages.lock.json",
}
BRIDGE_DIRS = {".dot_bridge", ".dot-bridge", ".dot-bridge-cloud-worker", ".leasekit", ".pod-link", ".podnet-bin"}
NETWORK_SERVICES = {"tailscaled", "podnet"}
LOGIN_SERVICES = {"sshd", "sshd-session", "dropbear"}
HOST_LINE = re.compile(rb"(?im)^\s*HostKey[\s=]+([^\r\n]+)")


def runtime_name(path):
    parts = PurePosixPath(path.lower()).parts
    name = parts[-1]
    return (
        not BRIDGE_DIRS.isdisjoint(parts)
        or any(f"/.local/state/{service}/" in path + "/" for service in ("dot-bridge", "podnet", "leasekit"))
        or path.endswith(("/.local/bin/pod-link", "/.local/bin/pod-copy", "/.local/bin/podnet"))
        or name in RUNTIME_NAMES
        or name.startswith("ssh_host_")
        or name.startswith("pair-")
        and name.endswith(".json")
        or name.endswith((".pid", ".sock", ".lck", ".socket.lock"))
        or name in {"pidfile", "lockfile"}
        or name.endswith(".lock")
        and name not in PROJECT_LOCKS
    )


def state_record(data):
    """Recognizable daemon records, including copies stored under a different name."""
    if not data.lstrip().startswith(b"{"):
        return False
    try:
        obj = json.loads(data)
    except (ValueError, RecursionError):
        return False
    if not isinstance(obj, dict):
        return False
    keys = {key.lower().replace("_", "") for key in obj}
    return (
        bool(keys & {"connecttoken", "nodetoken"})
        and bool(keys & {"name", "pair", "relay"})
        or bool(keys & {"privatenodekey", "privatemachinekey", "machinekey"})
        and bool(keys & {"nodeid", "profile", "profiles", "nodekey", "privatenodekey", "machinekey"})
        or {"pid", "port"} <= keys
        and bool(keys & {"birth", "lease", "start"})
    )


def key_marks(data):
    """Local comparison only. OpenSSH carries the public blob before the private section."""
    begin = b"-----BEGIN "
    if not data.startswith(begin) or b"PRIVATE KEY-----" not in data[:80]:
        return ()
    marks = [hashlib.sha256(data).digest()]
    if data.startswith(begin + b"OPENSSH PRIVATE KEY-----"):
        try:
            body = b"".join(data.splitlines()[1:]).split(b"-----", 1)[0]
            raw = base64.b64decode(body[: len(body) // 4 * 4], validate=True)
            magic = b"openssh-key-v1\0"
            if not raw.startswith(magic):
                return marks
            at = len(magic)
            for _ in range(3):
                if at + 4 > len(raw):
                    return marks
                at += 4 + int.from_bytes(raw[at : at + 4], "big")
            if raw[at : at + 4] != b"\0\0\0\1":
                return marks
            length = int.from_bytes(raw[at + 4 : at + 8], "big")
            blob = raw[at + 8 : at + 8 + length]
            if len(blob) == length and length:
                marks.append(hashlib.sha256(blob).digest())
        except ValueError:
            pass
    return marks


def listening_sockets(folder):
    found = set()
    for name in ("tcp", "tcp6", "unix"):
        try:
            lines = (folder / name).read_bytes().splitlines()[1:]
        except FileNotFoundError:
            continue
        for line in lines:
            parts = line.split()
            if name == "unix":
                if len(parts) >= 7 and parts[3] == b"00010000":
                    found.add(parts[6].decode("ascii"))
            elif len(parts) >= 10 and parts[3] == b"0A":
                found.add(parts[9].decode("ascii"))
    return found


class IdentityScan:
    def __init__(self, root, homes, pins=()):
        self.root = root
        self.homes = homes
        self.paths = set()
        self.folders = set()
        self.host_keys = set()
        self.keys = {}
        self.host_marks = {
            base64.b64decode(pin[7:] + "=") for pin in pins if re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", pin)
        }
        self.configs = set()

    def owned(self, name):
        return (
            name in self.paths
            or runtime_name(name)
            or any(name == folder or name.startswith(folder + "/") for folder in self.folders)
        )

    def reference(self, value, base, *, directory=False, host_key=False):
        if not value or "\0" in value:
            return
        name = posixpath.normpath(posixpath.join(base, value))
        if not name.startswith("/") or name == "/":
            return
        path = self.root / name.lstrip("/")
        if path.is_file() or path.is_symlink() or directory and path.is_dir():
            self.paths.add(name)
            if directory and path.is_dir():
                self.folders.add(name)
            if host_key:
                self.host_keys.add(name)

    def config(self, name, data):
        for raw in data.splitlines():
            try:
                words = shlex.split(os.fsdecode(raw), comments=True)
            except ValueError:
                continue
            if not words:
                continue
            directive, eq, value = words[0].partition("=")
            args = ([value] if eq else []) + words[1:]
            directive = directive.lower()
            if directive not in {"hostkey", "authorizedkeysfile", "hostcertificate", "pidfile"}:
                continue
            for arg in args:
                if directive == "authorizedkeysfile" and (not arg.startswith("/") or "%h" in arg or "%u" in arg):
                    for user, home in self.homes:
                        self.reference(arg.replace("%h", home).replace("%u", user), home)
                else:
                    # Custom services commonly put relative state beside the configuration.
                    for base in {posixpath.dirname(name), "/etc/ssh"}:
                        self.reference(arg, base, host_key=directive == "hostkey")

    def read_config(self, name):
        if name in self.configs:
            return
        path = self.root / name.lstrip("/")
        if not path.is_file():
            return
        self.configs.add(name)
        with path.open("rb") as stream:
            data = stream.read((1 << 20) + 1)
        if len(data) > 1 << 20:
            raise OSError("Login configuration exceeds the inventory limit")
        self.config(name, data)

    def inspect_file(self, name, data):
        marks = key_marks(data)
        if marks:
            self.keys[name] = marks
        if HOST_LINE.search(data):
            self.paths.add(name)
            self.config(name, data)
        elif state_record(data):
            self.paths.add(name)
            parent = PurePosixPath(name).parent
            if parent.name == "relay" and PurePosixPath(name).name.startswith("pair-"):
                self.folders.update((str(parent), str(parent.parent / "run")))

    def finish(self):
        for name, marks in self.keys.items():
            if name in self.host_keys or self.owned(name):
                self.host_marks.update(marks)
        for name, marks in self.keys.items():
            if not self.host_marks.isdisjoint(marks):
                self.paths.add(name)

    def process(self, pid, program, opened, sockets, listen):
        if program not in NETWORK_SERVICES | LOGIN_SERVICES and sockets.isdisjoint(listen):
            return
        self.paths.update(opened)
        try:
            base = os.readlink(pid / "cwd")
        except OSError:
            base = "/"
        args = [os.fsdecode(arg) for arg in (pid / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")]
        if len(args) == 1 and args[0].startswith("sshd: "):
            try:
                args = shlex.split(args[0][6:])
            except ValueError:
                raise OSError("Unrecognized login service command line") from None
        previous = None
        for arg in args[1:]:
            if program in LOGIN_SERVICES and len(arg) > 2 and arg[:2] in {"-h", "-r", "-f"}:
                previous, arg = arg[:2], arg[2:]
            option, equals, value = arg.partition("=")
            value = value if equals else arg
            if value.startswith("unix:"):
                value = value.removeprefix("unix:")
            if not value.startswith("-"):
                is_dir = program in NETWORK_SERVICES and (
                    previous in {"--state-dir", "--statedir"} or option in {"--state-dir", "--statedir"}
                )
                self.reference(
                    value, base, directory=is_dir, host_key=program in LOGIN_SERVICES and previous in {"-h", "-r"}
                )
                if program in LOGIN_SERVICES and previous == "-f":
                    config = posixpath.normpath(posixpath.join(base, value))
                    self.paths.add(config)
                    self.read_config(config)
            previous = arg
        if program in NETWORK_SERVICES:
            # Select only the named state directory. Never put the process environment in the result.
            try:
                env = (pid / "environ").read_bytes().split(b"\0")
            except FileNotFoundError:
                return
            for field in env:
                if field.startswith(b"PODNET_STATE_DIR="):
                    self.reference(os.fsdecode(field.partition(b"=")[2]), base, directory=True)
