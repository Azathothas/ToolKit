# SPDX-License-Identifier: 0BSD
"""OpenSSH starts the public command twice for each login: `compute proxy` and `compute known-host`.

A saved ssh_config names that command, because the Python of an installation moves with each `dot_bridge update`. The
command belongs to the first installation, which hands every call to the selected release (release_layout.forward). For
a login this short way does it: it imports next to nothing and leaves the cleaning up to the other commands. Whatever is
not as expected goes the ordinary way, which also says what is wrong."""

import os
import sys

VERBS = {"proxy", "known-host"}


def hand_over(argv):
    """The exit code of the selected release, or None if this is no login or no other release is selected.

    A login has the form that the bridge itself writes into the settings of OpenSSH: --codex-home HOME compute VERB."""
    if len(argv) < 5 or (argv[0], argv[2]) != ("--codex-home", "compute") or argv[3] not in VERBS:
        return None
    versions = os.path.join(sys.prefix, ".bridge-versions")
    lease = None
    try:
        tag = _selected(versions)
        python = os.path.join(versions, tag, "tools", "dot-bridge", *_PYTHON)
        if not _is_release(tag) or not os.path.isfile(python):
            return None
        # While it is open, no update removes this release.
        lease = open(os.path.join(versions, tag, "lease"), "rb")  # noqa: SIM115
        command = [python, "-I", "-m", "dot_bridge", *argv]
        if os.name == "nt":
            if _selected(versions) != tag:
                return None
            from dot_bridge.windows_console import BACKGROUND

            import subprocess

            return subprocess.call(command, **BACKGROUND)
        import fcntl

        fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if _selected(versions) != tag:
            return None
        os.set_inheritable(lease.fileno(), True)  # The lock stays with the program that takes over.
        os.execv(python, command)
    except (OSError, ValueError):
        return None
    finally:
        if lease:
            lease.close()


def _is_release(tag):
    """The form of release_layout.TAG, so that no other text leads out of the folder. This needs no import."""
    name, _, version = tag.partition("-v")
    numbers = version.split(".")
    return name == "dot-bridge" and len(numbers) == 3 and all(n.isascii() and n.isdigit() for n in numbers)


def _selected(versions):
    with open(os.path.join(versions, "current"), encoding="ascii") as stream:
        return stream.read().strip()


_PYTHON = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")
