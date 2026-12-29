# SPDX-License-Identifier: 0BSD
"""Startup hook copied beside an early installation's released dispatcher."""

import os
import sys
from pathlib import Path


def install():
    from dot_bridge import release_layout

    original = release_layout.forward
    if original.__module__ == __name__:
        return

    def forward(entry):
        if entry == "dot_bridge":
            versions = Path(sys.prefix) / release_layout.VERSIONS
            tag = release_layout.selected(versions)
            site = "Lib/site-packages" if os.name == "nt" else "lib/python*/site-packages"
            if tag and any((versions / tag / "tools/dot-bridge").glob(f"{site}/dot_bridge/autostart.py")):
                from dot_bridge.cli import _build_parser

                opts, _ = _build_parser().parse_known_args()
                if opts.command == "gateway" and opts.action == "autostart" and opts.registration == "check":
                    entry = "dot-bridge"
        return original(entry)

    release_layout.forward = forward
