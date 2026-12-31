# SPDX-License-Identifier: 0BSD
"""Resolve the two test release tags to real wheels for the tag-only published updater."""

import io
import json
import os
import subprocess
import socket
import sys
import urllib.request
from pathlib import Path


def mirror(protect):
    wheels = {
        "dot-bridge-v0.2.2": os.environ["UPGRADE_TEST_PREVIOUS"],
        "dot-bridge-v0.2.5": os.environ["UPGRADE_TEST_CANDIDATE"],
    }

    # The selected updater also installs the first copy in a detached interpreter.
    if "finish_first_update" in " ".join(sys.orig_argv) or "update" in sys.argv:
        from dot_bridge import updater

        if hasattr(updater, "pinned_archive"):
            updater.pinned_archive = lambda tag: (wheels[tag], None)
            updater.release = lambda tag: tag or "dot-bridge-v0.2.5"

    urlopen = urllib.request.urlopen
    start = subprocess.Popen.__init__
    sandbox = Path(os.environ["UPGRADE_TEST_ROOT"])

    def release_url(url, *args, **kwargs):
        from dot_bridge.updater import API

        if url == f"{API}?per_page=100&page=1":
            releases = [dict(tag_name=tag, draft=False, prerelease=False) for tag in wheels]
            return io.BytesIO(json.dumps(releases).encode())
        for tag in wheels:
            if url == f"{API}/tags/{tag}":
                if os.environ.get("DOT_BRIDGE_TEST_FAILURE") == "network":
                    Path(os.environ["CODEX_HOME"], "fault-hit").write_text("network")
                    # A bound socket that does not listen refuses this actual TCP connection.
                    with socket.socket() as closed:
                        closed.bind(("127.0.0.1", 0))
                        return urlopen(f"http://127.0.0.1:{closed.getsockname()[1]}/", timeout=2)
                return io.BytesIO(json.dumps(dict(tag_name=tag, draft=False, prerelease=False)).encode())
        return urlopen(url, *args, **kwargs)

    def launch(self, args, *rest, **kwargs):
        if isinstance(args, (tuple, list)) and args:
            if list(args[1:5]) == ["tool", "install", "--python", "3.13"]:
                from dot_bridge.updater import REPO

                for tag, wheel in wheels.items():
                    if args[-1] == f"git+{REPO}@{tag}#subdirectory=scripts/dot_bridge":
                        args = [*args[:-1], wheel]
                        Path(os.environ["CODEX_HOME"], "mirror-used").touch()
                        break
            elif Path(args[0]).stem.lower() in ("python", "dot_bridge", "dot-bridge"):
                prefix = Path(args[0]).parent.parent
                if prefix.is_relative_to(sandbox) and (prefix / "uv-receipt.toml").is_file():
                    protect(prefix)
        return start(self, args, *rest, **kwargs)

    urllib.request.urlopen = release_url
    subprocess.Popen.__init__ = launch
