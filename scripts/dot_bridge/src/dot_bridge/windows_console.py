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
