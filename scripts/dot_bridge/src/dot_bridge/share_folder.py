# SPDX-License-Identifier: 0BSD
"""The folder that a receiver of shared machines gets (compute_share): ssh_config, known_hosts, key and README.md.

One folder is for one receiver and holds all machines that this receiver has, from any profile. Sharing the machine of
a name again only changes its block, so the receiver changes nothing when a machine was replaced. The files name no
token, no account and no other machine. The private key in it is the receiver's own and opens only these machines."""

import hashlib
import os
import re
import subprocess
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path

from filelock import Timeout

from .windows_console import BACKGROUND
from .profile_locks import FileLock
from .profile_paths import make_directory
from . import compute_keys
from .errors import BridgeError
from .fileio import atomic_write_bytes, restrict_to_owner

BLOCK = re.compile(r"^# machine (\S+) ([0-9a-f]{12}): (.*)$", re.M)
README = """# Your machines

These are Linux machines that somebody shares with you. Use them as any other SSH machine. Your user there is `agent`.

{table}

{commands}

- Keep your files below /workspace. The machine can restart: that ends programs. Files written in the last minute may be lost or empty. Run sync or fsync important files before an outage.
- If a connection fails or ends with exit code 255, wait some seconds and try it again.
- At the end of the time your login ends, and so does every program that you started, also with sudo or in the
  background. Save your results before, and ask the owner if you need longer. You cannot move the end yourself.
- `ssh -L` opens a port on your computer, and `ssh -R` one on the machine, there for programs of that machine only.
- The owner can read everything on these machines. So can everybody else who has the same machine, and nothing keeps
  you apart there. Put no password or key on it that must stay yours, and never connect with `ssh -A`.
- Files, containers and services that you leave on a machine stay there after your time.
"""


def default(to):
    return Path.home() / "dot-bridge-shares" / to


def owner_mark(home):
    """Which profile wrote a block, without its name or path."""
    return hashlib.sha256(str(home.resolve()).encode()).hexdigest()[:12]


def day(seconds):
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%d %H:%M UTC")


@contextmanager
def opened(folder):
    """One writer at a time, also from several profiles."""
    try:
        make_directory(folder, parents=True, exist_ok=True)
        lock = FileLock(str(folder / ".lock"), timeout=30)
        with lock:
            yield
    except (OSError, Timeout) as exc:
        raise BridgeError(f"The folder {folder} cannot be written: {type(exc).__name__}.", code="local_io") from exc


def public_key(text):
    """One Ed25519 public key without its comment. Never echo the text: somebody can name the wrong file."""
    lines = [line for line in text.splitlines() if line.strip() and not line.startswith("#")]
    fields = lines[0].split() if len(lines) == 1 else []
    if len(fields) < 2 or fields[0] != "ssh-ed25519":
        raise BridgeError(
            "Name a file with one Ed25519 public key, usually one that ends with .pub. The receiver makes it with "
            "ssh-keygen -t ed25519.",
            code="invalid_input",
        )
    key = " ".join(fields[:2])
    try:
        compute_keys.fingerprint(key)
    except BridgeError as exc:
        raise BridgeError("The file has no valid Ed25519 public key.", code="invalid_input") from exc
    return key


def given_key(path):
    try:
        text = Path(path).expanduser().read_text(encoding="utf8")[:4000]
    except (OSError, ValueError) as exc:
        raise BridgeError(f"The public key cannot be read: {type(exc).__name__}.", code="invalid_input") from exc
    return public_key(text)


def key_name(ident):
    """Each share has a key of its own. So one that was taken back opens nothing any more, also not the next share of
    the same machine with the same person."""
    return f"key-{ident}"


KEYS = re.compile(r"\bkey-([0-9a-f]{16})\b")


def forget_key(folder, ident):
    for name in (key_name(ident), key_name(ident) + ".pub"):
        with suppress(OSError):
            (folder / name).unlink(missing_ok=True)


def own_key(folder, ident):
    """The key of the receiver for this share. Returns its public half."""
    private = folder / key_name(ident)
    if not private.exists():
        subprocess.run(
            [compute_keys.binary("ssh-keygen"), "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(private)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=20,
            **BACKGROUND,
        )
    if not restrict_to_owner(private):
        raise BridgeError("Cannot secure the key of the receiver.", code="local_io")
    shown = subprocess.run(
        [compute_keys.binary("ssh-keygen"), "-y", "-P", "", "-f", str(private)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
        **BACKGROUND,
    )
    return public_key(shown.stdout)


def blocks(folder):
    """{machine: (who wrote it, its text)}"""
    try:
        text = (folder / "ssh_config").read_text(encoding="utf8")
    except FileNotFoundError:
        return {}
    starts = list(BLOCK.finditer(text))  # None after the last machine was taken back: the folder and its key stay.
    ends = [m.start() for m in starts[1:]] + [len(text)] * bool(starts)
    return {m[1]: (m[2], text[m.start() : end].rstrip() + "\n") for m, end in zip(starts, ends, strict=True)}


ENDED = "Ended."


def still_open(known):
    return {name: (mark, text) for name, (mark, text) in known.items() if BLOCK.match(text)[3] != ENDED}


def free_name(folder, wanted, mark):
    """The name of the machine for the receiver, or lease-N. Another profile's machine keeps its name."""
    known = still_open(blocks(folder))
    if wanted is None:
        wanted = next(name for n in range(1, len(known) + 2) if (name := f"lease-{n}") not in known)
    if known.get(wanted, (mark, ""))[0] != mark:
        raise BridgeError(
            f"The folder has a {wanted} of another profile already. Choose another name with --as.",
            code="lease_share_name_taken",
        )
    return wanted


def usable(folder):
    """OpenSSH replaces words with a percent sign or a dollar sign in a path, and ends it at a quote. Only the first of
    these can be escaped."""
    if re.search(r'["\x00-\x1f]|\$\{', str(folder)):
        raise BridgeError("OpenSSH cannot use a folder with a quote or ${ in its name.", code="invalid_input")


def block(name, mark, told, *, key, where, known):
    """The part of the ssh_config for one machine. `where`: the lines that say how to reach it."""
    key, known = key and key.replace("%", "%%"), known.replace("%", "%%")
    lines = [f"# machine {name} {mark}: {told}", f"Host {name}", "    User agent", f"    HostKeyAlias {name}"]
    if key:
        lines += [f'    IdentityFile "{key}"', "    IdentitiesOnly yes", "    IdentityAgent none"]
    lines += [
        "    HostKeyAlgorithms ssh-ed25519",
        "    PreferredAuthentications publickey",
        "    StrictHostKeyChecking yes",
        f'    UserKnownHostsFile "{known}"',
        "    GlobalKnownHostsFile none",
        "    UpdateHostKeys no",
        "    CheckHostIP no",
        "    ConnectTimeout 120",
        "    ServerAliveInterval 20",
        "    ServerAliveCountMax 40",
        *(f"    {line}" for line in where),
    ]
    return "\n".join(lines) + "\n"


def save(folder, known, hosts):
    """Write all files anew from the blocks."""
    known, every = still_open(known), known
    portable = all("ProxyCommand" not in text for _, text in known.values())
    config = "ssh_config" if portable else (folder / "ssh_config").resolve().as_posix()
    rows = []
    for name, (_, text) in sorted(known.items()):
        size, _, until = BLOCK.match(text)[3].rpartition(" Yours until ")
        rows.append(f"| `{name}` | {size.rstrip('.')} | {until.rstrip('.')} |")
    table = "\n".join(["| Machine | What it is | Yours until |", "| --- | --- | --- |", *rows])
    some = next(iter(sorted(known)), "NAME")
    commands = [
        f'ssh -F "{config}" {some} uname -a',
        f'scp -F "{config}" file.txt {some}:/workspace/',
        f"rsync -a -e 'ssh -F \"{config}\"' folder {some}:/workspace/",
    ]
    text = "```\n" + "\n".join(commands) + "\n```"
    if portable:
        text = "Run these commands in this folder:\n\n" + text
    else:
        text += "\n\nThis works on the computer where the folder was made."
    files = {
        "ssh_config": "# Written by the owner of these machines. Use it with ssh -F.\n\n"
        + "\n".join(text for _, (_, text) in sorted(every.items())),
        "known_hosts": "".join(f"{name} {key}\n" for name, key in sorted(hosts.items())),
        "README.md": README.format(table=table, commands=text),
    }
    gone = set(KEYS.findall("".join(text for _, text in blocks(folder).values()))) - set(
        KEYS.findall(files["ssh_config"])
    )
    for name, content in files.items():
        atomic_write_bytes(folder / name, content.encode(), require_private=True)
    for ident in gone:
        forget_key(folder, ident)


def hosts(folder):
    try:
        lines = (folder / "known_hosts").read_text(encoding="utf8").splitlines()
    except FileNotFoundError:
        return {}
    return {name: key for name, _, key in (line.partition(" ") for line in lines) if key}


def put(folder, name, mark, text, host_key):
    save(folder, {**blocks(folder), name: (mark, text)}, {**hosts(folder), name: host_key})


def drop(folder, name, mark, host_key, *, ended=False):
    """Take one machine out. A folder that somebody deleted or moved needs nothing, and a name that another machine has
    by now stays: its host key is another one.

    `ended`: the owner took it back. Without its name ssh says that it cannot resolve it, which sounds like a fault. So
    the line that leads through this PC stays, and tells each login that the share is over."""
    if not (folder / "ssh_config").is_file():
        return
    with opened(folder):
        known = blocks(folder)
        if known.get(name, (None, ""))[0] == mark and hosts(folder).get(name) == host_key:
            _, text = known.pop(name)
            way = [line for line in text.splitlines() if line.startswith("    ProxyCommand ")]
            if ended and way:
                known[name] = (mark, "\n".join([f"# machine {name} {mark}: {ENDED}", f"Host {name}", *way]) + "\n")
            save(folder, known, {k: v for k, v in hosts(folder).items() if k != name})


def key_beside(path):
    """The private half of a key file on this PC, for the receiver's stanza."""
    private = Path(path).expanduser().with_suffix("")
    return private.resolve().as_posix() if Path(path).suffix == ".pub" and os.path.isfile(private) else None
