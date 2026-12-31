# SPDX-License-Identifier: 0BSD
"""Run only on two disposable guests selected by the operator."""

from pathlib import Path
import re
import secrets
import subprocess
import sys

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / "src/dot_bridge"


def compute(*args):
    result = subprocess.run(
        [sys.executable, "-m", "dot_bridge", "compute", *args],
        capture_output=True,
        timeout=900,
        check=True,
        encoding="utf8",
    )
    return result.stdout.strip()


class MissingRecovery(Exception):
    """A guest cannot restore a displaced save at the next login."""


class Guest:
    def __init__(self, name, root):
        self.name, self.root = name, root

    def ssh(self, *args):
        return compute("ssh", self.name, "--", *args)

    def remote(self, file):
        return f"{self.name}.dbr:{self.root}/{file}"

    def run(self, *args):
        return self.ssh("python3", "-IB", self.root + "/replace_probe.py", *args)

    def send(self, other, name):
        digest = self.run("pack", name)
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("missing digest")
        compute("copy", self.remote(name + ".tar"), other.remote("received.tar"))
        return digest


def run(drill, names):
    try:
        if (
            len(names) != 2
            or len(set(names)) != 2
            or not all(re.fullmatch("[a-z0-9][a-z0-9.-]{0,62}", n) and not n.endswith(".dbr") for n in names)
        ):
            print("Supply two distinct guest aliases without the .dbr suffix.", file=sys.stderr)
            print("FAIL")
            return 1
        root = "/workspace/replace-drill-" + secrets.token_hex(10)
        print(f"Checking {root}", file=sys.stderr)
        pair = [Guest(name, root) for name in names]
        for guest in pair:
            # Exclusive creation also catches two aliases for one disk.
            guest.ssh("mkdir", "-m", "700", root)
            for file in (
                SOURCE / "replace_files.py",
                SOURCE / "replace_repos.py",
                SOURCE / "compute_clone_sparse.py",
                SOURCE / "copy_policy.py",
                SOURCE / "job_remote.py",
                HERE / "replace_probe.py",
            ):
                compute("copy", str(file), guest.remote(file.name))
        drill(*pair)
        for guest in pair:
            guest.ssh("python3", "-IB", "-c", "import shutil,sys; shutil.rmtree(sys.argv[1])", root)
    except MissingRecovery:
        print(
            "Both guests need login-time exchange recovery, so use two guests started with the current kit.",
            file=sys.stderr,
        )
        print("FAIL")
        return 1
    except (Exception, KeyboardInterrupt) as exc:
        print(f"Drill stopped ({type(exc).__name__}). Inspect the drill paths before retrying.", file=sys.stderr)
        print("FAIL")
        return 1
    print("PASS")
    return 0
