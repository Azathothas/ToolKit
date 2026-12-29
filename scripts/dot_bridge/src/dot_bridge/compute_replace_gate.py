# SPDX-License-Identifier: 0BSD
"""`compute replace` is in the program and not offered yet. This is the one place that opens it.

While it is closed, the command line does not know the command, the MCP server does not list the tool, and the documents,
the notices and the events name the way by hand. What a replacement leaves behind for `compute down`, the lease timer and
the update is only looked at where a lease record or a journal of one exists, so nobody meets it."""

import re

from .errors import ValidationError

OFFERED = False
CODE = "not_in_this_version"
PROFILE = (("cg_config", "--config"), ("profile", "--profile"), ("codex_home", "--codex-home"))


def steps(name=None, profile=()):
    """[(what it does, the words of the whole command)]. NEW is a word to choose, and so is NAME when no name is certain.
    `profile`: the options that chose the profile. In another profile the same name can be another machine.

    compute copy takes no links and drops executable bits, so the work goes as one tar file. What tar leaves out belongs
    to the old machine (save_rules.RUNTIME_WORK): with its disk mark the new one would count as another machine."""
    name = (name or "").removesuffix(".dbr")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", name):
        name = "NAME"
    file = f"/tmp/dot-bridge-move-{name}.tar"
    own = [f"--exclude=./{n}" for n in (".dot-bridge-lease", ".dot-bridge-setup", ".dot-bridge-setup.json")]

    def compute(verb, *words):
        return ["dot_bridge", "compute", verb, *profile, *words]

    return [
        ("Start another machine, with the options of the first one", compute("up", "NEW")),
        (
            "Stop what writes in /workspace, then pack it. The file needs as much free room as the workspace",
            compute(
                "ssh", name, "--", "tar", "-C", "/workspace", *own, "--exclude=./compute-guest-in", "-cf", file, "."
            ),
        ),
        (
            "Go on only when tar has reported no error, or when you do not need what it named. Copy the file",
            compute("copy", f"{name}.dbr:{file}", f"NEW.dbr:{file}"),
        ),
        ("Unpack it", compute("ssh", "NEW", "--", "tar", "-C", "/workspace", "--no-overwrite-dir", "-xpf", file)),
        ("Look at the copy", compute("ssh", "NEW", "--", "ls", "-la", "/workspace")),
        (
            "Your home folder, installed packages and containers stay on the old machine. End it when you have all",
            compute("down", name),
        ),
    ]


class NotOffered(ValidationError):
    def __init__(self, name=None, profile=()):
        from .compute_copy import command_text

        rows = [(text, command_text(words)) for text, words in steps(name, profile)]
        way = "\n".join(f"{n}. {text}:\n{command}" for n, (text, command) in enumerate(rows, 1))
        choose = "a name of your choice in place of NEW"
        if rows[-1][1].endswith(" NAME"):
            choose += " and the name of the old machine in place of NAME"
        super().__init__(
            "compute replace is not in this version. It comes with a later one. Nothing was read or changed.\n"
            f"To move to another machine by hand, put {choose}:\n{way}",
            code=CODE,
            details={"steps": [command for _, command in rows]},
        )


def refuse():
    """For a caller without a command line. It gets no name, because it may mean another profile."""
    if not OFFERED:
        raise NotOffered()


def refuse_line(words, parser):
    """`words`: the whole command line. `parser`: one that knows the command, so it alone says which word is the name."""
    import contextlib
    import io

    for tried in (words, [*words, "NAME"]):  # A line without a name is refused by it, and still has a profile.
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                args = parser.parse_args(tried)
        except (SystemExit, ValidationError):
            continue
        chosen = [w for dest, option in PROFILE if (value := getattr(args, dest, None)) for w in (option, str(value))]
        raise NotOffered(args.handle, chosen)
    raise NotOffered()
