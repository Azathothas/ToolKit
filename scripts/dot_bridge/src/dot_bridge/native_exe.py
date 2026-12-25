# SPDX-License-Identifier: 0BSD
"""Screen Windows program headers before starting a process.

Running a file that is not a Windows program (plain text, a DOS or 16-bit image, a
program for another machine) does not just fail: Windows can show a modal "Unsupported
16-Bit Application" dialog on the user's desktop. This preliminary screen checks the header shape and
machine type only. A matching image can still fail to load on this host.
"""

from __future__ import annotations

import os
from pathlib import Path

# Recognized IMAGE_FILE_MACHINE values for x86, x64 and ARM64.
_RECOGNIZED_MACHINES = {0x014C: "x86", 0x8664: "x64", 0xAA64: "ARM64"}
# Scripts run through their interpreter, not the image loader.
_SCRIPT_SUFFIXES = {".cmd", ".bat"}
_MAX_HEADER_OFFSET = 1 << 20


def windows_image_problem(path: str | os.PathLike[str]) -> str | None:
    """Return a header problem or None. A real probe must still check that the program runs.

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
                return "no executable header with a complete DOS signature and offset"
            offset = int.from_bytes(dos[60:64], "little")
            if not 64 <= offset <= _MAX_HEADER_OFFSET:
                return "PE header offset outside the checked range"
            handle.seek(offset)
            nt = handle.read(6)
    except OSError as exc:
        return exc.strerror or str(exc)
    if nt[:4] != b"PE\0\0":
        return "missing PE signature"
    machine = int.from_bytes(nt[4:6], "little")
    if machine not in _RECOGNIZED_MACHINES:
        return f"unrecognized PE machine type (0x{machine:04x})"
    return None
