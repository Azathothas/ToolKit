# SPDX-License-Identifier: 0BSD
"""Windows process creation options for background work and terminal commands."""

import sys

if sys.platform == "win32":
    from subprocess import CREATE_NO_WINDOW as NO_WINDOW

    BACKGROUND = {"creationflags": NO_WINDOW}
else:
    NO_WINDOW = 0
    BACKGROUND = {}


def terminal_options():
    """Share the caller's console for prompts and Ctrl-C, including with redirected standard handles."""
    if BACKGROUND:
        import ctypes

        if not ctypes.windll.kernel32.GetConsoleCP():
            return BACKGROUND
    return {}


def shared_streams():
    """For a program that speaks for this one: our input and output, by name.

    A program that Windows starts without a window gets a console of its own, and our pipes only when one of them is
    named. Without that it runs, hears nothing and is heard by nobody."""
    import os

    found = {}
    for name, fd in (("stdin", 0), ("stdout", 1), ("stderr", 2)):
        try:
            os.fstat(fd)
        except OSError:
            continue  # This program was started without it.
        found[name] = fd
    return found


def takeover_options():
    """terminal_options() for a program that takes over our input and output."""
    options = terminal_options()
    return {**shared_streams(), **options} if options else {}
