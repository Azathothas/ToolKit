"""Profile-private SSH identities for compute-owned drafts."""

import base64
import hashlib
import os
import re
import shutil
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path

from .windows_console import BACKGROUND
from .compute_draft import require
from .env_access import _HANDLE
from .fileio import restrict_to_owner
from .registry import process as bridge_env
from .result_files import ResultFileError, pinned_parent


def fingerprint(public):
    fields = public.split() if isinstance(public, str) else []
    require(len(fields) == 2 and fields[0] == "ssh-ed25519", "Invalid lease host key.")
    try:
        data = base64.b64decode(fields[1], validate=True)
    except ValueError:
        data = b""
    require(
        len(data) == 51 and data[:19] == bytes.fromhex("0000000b") + b"ssh-ed25519" + bytes.fromhex("00000020"),
        "Invalid lease Ed25519 key.",
    )
    return "SHA256:" + base64.b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")


LAYOUTS = (".dbr", "")  # current HANDLE.dbr, and the pre-C7 HANDLE directory (cleanup only)


@contextmanager
def directory(home, worker, *, create=False, suffix=".dbr"):
    require(bool(_HANDLE.fullmatch(worker)) and suffix in LAYOUTS, "Invalid compute handle.")
    require(not create or suffix == ".dbr", "Only the current layout is created.")
    root = home.absolute()
    # Named HANDLE.dbr so an ssh_config stanza can address the key as %n/client (see compute ssh-config).
    with pinned_parent(root, [".dot_bridge", "compute-ssh", worker + suffix], root.lstat(), create=create) as parent:
        if create:
            require(
                restrict_to_owner(parent.path),
                f"Cannot protect the lease identity directory {parent.path.relative_to(root)} in the selected profile. "
                "Give this folder owner-only permissions and retry.",
            )
        yield parent


def binary(name):
    if os.name == "nt":
        native = Path(bridge_env.get("SystemRoot", r"C:\Windows")) / "System32/OpenSSH" / (name + ".exe")
        if native.is_file():
            return str(native)
    path = shutil.which(name)
    require(path, "OpenSSH is required for compute access.")
    return path


# OpenSSH on Windows tells its children with this which kind of handles they got, and every program below a login to a
# Windows PC, or below a ProxyCommand, inherits it. An OpenSSH that gets a pipe there takes the note for its own handles
# and never ends (MEASURED with 9.5p2: a login into a pipe hangs with it and takes 0.4 s without).
HANDLE_NOTE = "_POSIX_FD_STATE"


def own_pipes(env=None):
    """The environment (None: that of this process) for an OpenSSH that writes into a pipe of ours."""
    given = bridge_env.copy() if env is None else env
    kept = {name: value for name, value in given.items() if not name.upper().endswith(HANDLE_NOTE)}
    return env if len(kept) == len(given) else kept


def made(home, worker):
    """Whether this PC has a login key for the lease. identity() would make one."""
    return os.path.lexists(home.absolute() / ".dot_bridge/compute-ssh" / f"{worker}.dbr" / "client")


def identity(home, worker):
    """Generate only on the PC. Return the public half through the keygen pipe."""
    with directory(home, worker, create=True) as parent:
        private = parent.path / "client"
        if not os.path.lexists(private):
            subprocess.run(
                [binary("ssh-keygen"), "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(private)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=True,
                timeout=20,
                **({"umask": 0o077} if os.name == "posix" else {}),
                **BACKGROUND,
            )
        info = parent.inspect("client")
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Invalid local client identity.")
        require(restrict_to_owner(private), "Cannot secure the SSH key.")
        with os.fdopen(parent.open_file("client"), "rb") as stream:
            parent.verify_file("client", stream.fileno(), info, single_link=True)
            public = subprocess.check_output(
                [binary("ssh-keygen"), "-y", "-P", "", "-f", str(private)],
                text=True,
                stdin=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
                **BACKGROUND,
            ).strip()
        fingerprint(public)
        return public


def pin(home, worker, alias, public):
    require(alias in (worker, worker + "-tailnet", worker + "-host"), "Invalid lease host alias.")
    fingerprint(public)
    with directory(home, worker) as parent:
        try:
            existing = read_pins(parent)
        except FileNotFoundError:
            existing = {}
        require(alias not in existing or existing[alias] == public, "Lease SSH host key changed.")
        existing[alias] = public
        data = "".join(f"{name} {key}\n" for name, key in sorted(existing.items())).encode()
        with parent.stage("known_hosts", data, overwrite=True) as (publish, _):
            publish()


def read_pins(parent):
    with os.fdopen(parent.open_file("known_hosts"), "rb") as stream:
        parent.verify_file("known_hosts", stream.fileno(), parent.inspect("known_hosts"), single_link=True)
        rows = stream.read(2049)
    require(len(rows) <= 2048, "Invalid known_hosts size.")
    result = {}
    for row in rows.decode("ascii").splitlines():
        alias, _, public = row.partition(" ")
        require(
            re.fullmatch(r"env-[a-f0-9]{32}(?:-tailnet|-host)?", alias) and alias not in result, "Invalid host alias."
        )
        fingerprint(public)
        result[alias] = public
    return result


def erase(home, worker):
    """Remove this lease's own key files in both layouts (each directory is pinned and checked as owned);
    sibling leases' directories are never visited."""
    root = home.absolute()
    for suffix in LAYOUTS:
        try:
            with pinned_parent(root, [".dot_bridge", "compute-ssh"], root.lstat()) as base:
                _erase_directory(home, worker, suffix, base)
        except FileNotFoundError:
            continue


def listed(parent):
    if os.name == "nt":
        return os.listdir(parent.path)
    fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=parent.fd)  # Its own descriptor only names the folder.
    try:
        return os.listdir(fd)
    finally:
        os.close(fd)


STAGED = re.compile(r"\.dot-bridge-[0-9a-f]{32}")


def _erase_directory(home, worker, suffix, base):
    with directory(home, worker, suffix=suffix) as parent:
        from .compute_rendezvous import RECORDS, revoke_all

        revoke_all(parent)
        # A process that was killed while it stored one of these left its copy.
        copies = [name for name in listed(parent) if STAGED.fullmatch(name)]
        for name in (
            "client",
            "client.pub",
            "known_hosts",
            "portal-token",
            "portal-session",
            "group-pair",
            *RECORDS,
            *copies,
        ):
            parent.verify()
            try:
                info = parent.inspect(name)
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Invalid SSH state.")
                if os.name == "nt":
                    (parent.path / name).unlink()
                else:
                    os.unlink(name, dir_fd=parent.fd)
            except FileNotFoundError:
                pass
        expected = os.fstat(parent.fd)
    leaf = worker + suffix
    try:
        base.verify()
        current = base.inspect(leaf)
        if expected.st_ino and stat.S_ISDIR(current.st_mode) and os.path.samestat(expected, current):
            if os.name == "nt":
                (base.path / leaf).rmdir()
            else:
                os.rmdir(leaf, dir_fd=base.fd)
    except (OSError, ResultFileError):
        pass  # Preserve directories that changed or still contain other entries.
