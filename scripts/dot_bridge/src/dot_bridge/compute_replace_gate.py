# SPDX-License-Identifier: 0BSD
"""`compute replace` is in the program and not offered yet. This is the one place that opens it.

While it is closed, the command line does not know the command, the MCP server does not list the tool, and the documents,
the notices and the events name the way by hand. What a replacement leaves behind for `compute down`, the lease timer and
the update is only looked at where a lease record or a journal of one exists, so nobody meets it."""

import re

from .errors import ValidationError

OFFERED = False
CODE = "not_in_this_version"
# compute copy takes no links and drops executable bits, so the work goes as one tar file. What it leaves out belongs to
# the old machine (save_rules.RUNTIME_WORK): with its disk mark the new one would count as another machine.
STEPS = (
    ("Start another machine, with the options of the first one", "dot_bridge compute up NEW"),
    (
        "Stop what writes in /workspace, then pack it",
        "dot_bridge compute ssh NAME -- tar -C /workspace --exclude=./.dot-bridge-lease --exclude=./.dot-bridge-setup "
        "--exclude=./.dot-bridge-setup.json --exclude=./compute-guest-in -cf /tmp/work.tar .",
    ),
    ("Copy the file", "dot_bridge compute copy NAME.dbr:/tmp/work.tar NEW.dbr:/tmp/work.tar"),
    ("Unpack it", "dot_bridge compute ssh NEW -- tar -C /workspace --no-overwrite-dir -xf /tmp/work.tar"),
    (
        "Look at the copy",
        "dot_bridge compute ssh NEW -- ls -la /workspace",
    ),
    (
        "Files that step 2 could not read, for example those of a database in a container, are missing there: it named "
        "them. Your home folder, installed packages and containers stay on the old machine too. End it when you have all",
        "dot_bridge compute down NAME",
    ),
)
VALUES = ("--trial", "--input", "--expect")  # Options of the command with a value of their own.


def steps(name=None):
    """[(what it does, the whole command)]. NEW is the only word to choose. Without a name NAME stands for it too."""
    name = (name or "").removesuffix(".dbr")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", name):
        name = "NAME"
    return [(text, command.replace("NAME", name)) for text, command in STEPS]


class NotOffered(ValidationError):
    def __init__(self, name=None):
        rows = steps(name)
        way = "\n".join(f"{n}. {text}:\n{command}" for n, (text, command) in enumerate(rows, 1))
        super().__init__(
            "compute replace is not in this version. It comes with a later one. Nothing was read or changed.\n"
            f"To move to another machine by hand, put a name of your choice in place of NEW:\n{way}",
            code=CODE,
            details={"steps": [command for _, command in rows]},
        )


def refuse(name=None):
    if not OFFERED:
        raise NotOffered(name)


def refuse_words(words):
    """The same for a command line that was not read further: `words` begin after `compute`."""
    rest = iter(words[words.index("replace") + 1 :])
    names = [w for w in rest if not (w in VALUES and next(rest, None)) and not w.startswith("-")]
    refuse(names[0] if names else None)
