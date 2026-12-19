# SPDX-License-Identifier: 0BSD
"""Tell whether Windows can load a file as a native program, without running it.

Running a file that is not a Windows program (plain text, a DOS or 16-bit image, a
program for another machine) does not just fail: Windows can show a modal "Unsupported
16-Bit Application" dialog on the user's desktop. So every place that probes a
candidate executable by running it checks the image header here first.
"""

from __future__ import annotations

import os
from pathlib import Path

# IMAGE_FILE_MACHINE values a 64-bit Windows host can load: x86, x64 and ARM64.
_LOADABLE_MACHINES = {0x014C: "x86", 0x8664: "x64", 0xAA64: "ARM64"}
# Scripts run through their interpreter, not the image loader.
_SCRIPT_SUFFIXES = {".cmd", ".bat"}
_MAX_HEADER_OFFSET = 1 << 20


def windows_image_problem(path: str | os.PathLike[str]) -> str | None:
    """Return why Windows cannot load ``path`` as a program, or None when it can.

    Always None off Windows and for .cmd and .bat scripts. Reads at most a few
    hundred bytes and never starts a process.
    """
    if os.name != "nt":
        return None
    file = Path(path)
    if file.suffix.lower() in _SCRIPT_SUFFIXES:
        return None
    try:
        with file.open("rb") as handle:
            dos = handle.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return "not a Windows program: it has no executable header"
            offset = int.from_bytes(dos[60:64], "little")
            if not 64 <= offset <= _MAX_HEADER_OFFSET:
                return "a DOS or 16-bit program, which 64-bit Windows cannot run"
            handle.seek(offset)
            nt = handle.read(6)
    except OSError as exc:
        return exc.strerror or str(exc)
    if nt[:4] != b"PE\0\0":
        return "a DOS or 16-bit program, which 64-bit Windows cannot run"
    machine = int.from_bytes(nt[4:6], "little")
    if machine not in _LOADABLE_MACHINES:
        return f"a program for another machine type (0x{machine:04x})"
    return None
