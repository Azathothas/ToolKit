# SPDX-License-Identifier: 0BSD
"""Report commands in SSH sessions on the machine without exporting private argument values."""

import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

SERVERS = {"sshd", "sshd-session", "sshd-auth", "dropbear"}
MULTIPLEXERS = {"tmux: server", "screen", "SCREEN"}
SHELLS = {"bash", "sh", "dash", "zsh", "fish", "ksh"}
EDITOR_DIRS = {".vscode-server", ".vscode-server-insiders", ".cursor-server"}
SAFE_SUBCOMMANDS = {"git": {"push", "pull", "fetch", "clone", "status"}, "cargo": {"build", "run", "test"}}


def arguments(proc):
    with (proc / "cmdline").open("rb") as stream:
        return stream.read(8192).rstrip(b"\0").split(b"\0")


def editor_server(proc):
    exe = Path(os.readlink(proc / "exe"))
    if EDITOR_DIRS.isdisjoint(exe.parts):
        return False
    args = arguments(proc)[1:]
    if exe.name == "node":
        return any(
            arg.endswith((b"/out/server-main.js", b"/out/bootstrap-fork", b"/out/bootstrap-fork.js")) for arg in args
        )
    return (exe.name == "code" or exe.name.startswith("code-")) and b"command-shell" in args


def command_label(proc, comm, state, tty):
    words = arguments(proc)
    args = words[1:]
    if comm in SHELLS and state != "R" and (tty or words[0].startswith(b"-") or b"-i" in args):
        if all(arg in (b"-i", b"-l", b"--login", b"-il", b"-li") for arg in args):
            return None
    if comm == "tmux: client":
        return None
    name = Path(os.readlink(proc / "exe")).name
    if not re.fullmatch(r"[A-Za-z0-9_.+-]{1,64}", name):
        name = "command"
    # Even a positional argument can be a credential. Show only argument
    # forms with known meanings, and keep arbitrary strings on the machine.
    if name == "sleep" and len(args) == 1 and re.fullmatch(rb"[0-9]{1,7}[smhd]?", args[0]):
        return name + " " + args[0].decode("ascii")
    if (
        re.fullmatch(r"python[0-9.]*", name)
        and args[:1] == [b"-m"]
        and args[1:2] in ([b"pytest"], [b"unittest"], [b"pip"], [b"compileall"])
    ):
        return name + " -m " + args[1].decode("ascii") + (" [arguments hidden]" if args[2:] else "")
    if name in SHELLS and args[:1] == [b"-c"]:
        return name + " -c [script hidden]"
    if args and args[0].decode("ascii", "replace") in SAFE_SUBCOMMANDS.get(name, ()):
        return name + " " + args[0].decode("ascii") + (" [arguments hidden]" if args[1:] else "")
    return name + (" [arguments hidden]" if args else "")


def commands(root, listener, birth, own):
    processes, children, roots = {}, defaultdict(list), set()
    for proc in root.iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            title, _, rest = (proc / "stat").read_text(errors="replace").rpartition(")")
            fields = rest.split()
            if fields[0] == "Z":
                continue
            pid, parent, name = int(proc.name), int(fields[1]), title.partition("(")[2]
            processes[pid] = parent, name, fields[0], fields[19], int(fields[4])
            children[parent].append(pid)
            # Orphaned background jobs keep the login session even when
            # their immediate parent has exited. Follow a known leader only.
            session = int(fields[3])
            if session > 1 and session not in (pid, parent):
                children[session].append(pid)
            if not listener and name in SERVERS:
                roots.add(pid)
            # An editor server or terminal multiplexer can detach from the SSH session that
            # started it. Include the user's terminals beneath those servers.
            if name in MULTIPLEXERS or name == "node" or name.startswith("code"):
                if proc.stat().st_uid == os.geteuid() and (name in MULTIPLEXERS or editor_server(proc)):
                    roots.add(pid)
        except (FileNotFoundError, ProcessLookupError):
            continue
    if listener:
        if listener not in processes or processes[listener][3] != birth:
            raise ValueError("SSH listener changed")
        roots.add(listener)
    ancestors = set()
    while own in processes and own not in ancestors:
        ancestors.add(own)
        own = processes[own][0]
    result, seen, todo = set(), set(roots), list(roots)
    while todo:
        for pid in children[todo.pop()]:
            if pid in seen:
                continue
            seen.add(pid)
            todo.append(pid)
            _, name, state, _, tty = processes[pid]
            if pid in ancestors or name in SERVERS:
                continue
            try:
                label = command_label(root / str(pid), name, state, tty)
            except (FileNotFoundError, ProcessLookupError):
                continue
            if label:
                result.add(label)
    return sorted(result)[:20]


if __name__ == "__main__":
    print(json.dumps(commands(Path("/proc"), int(sys.argv[1]), sys.argv[2], os.getpid())))
