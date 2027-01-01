# SPDX-License-Identifier: 0BSD
"""Run a program for a machine in a test on this system."""

import hashlib
from pathlib import Path


def from_file(argv, folder):
    """`python -c PROGRAM ARGS` with the program in a file of `folder`. The product sends these programs through the
    service, where an argument can have 131,071 bytes. A command line of Windows ends after 32,767 characters."""
    at = list(argv).index("-c")
    text = argv[at + 1]
    path = Path(folder) / f"program-{hashlib.sha256(text.encode()).hexdigest()[:12]}.py"
    path.write_text(text, encoding="utf-8")
    return [*argv[:at], str(path), *argv[at + 2 :]]
