# SPDX-License-Identifier: 0BSD
"""Verify repository objects and refs on the guest during the final workspace comparison."""

import hashlib
import os
import shutil
import subprocess
from pathlib import Path


def git_receipt(root):
    """Check every repository against its own object database. Only reference digests leave the lease."""
    env = {"PATH": os.defpath, "LC_ALL": "C"}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ALLOW_PROTOCOL="",
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
    )
    results = {}

    def unreadable(error):
        raise error

    for folder, dirs, files in os.walk(root, onerror=unreadable):
        place = Path(folder)
        marker = place / ".git"
        if ".git" in dirs:
            dirs.remove(".git")
            db = marker
        elif ".git" in files:
            line = marker.read_text().strip()
            if not line.startswith("gitdir: "):
                raise ValueError("Invalid repository link.")
            db = (place / line[8:]).resolve()
        elif "HEAD" in files and {"refs", "objects"} <= set(dirs):
            db = place
            dirs.clear()
        else:
            continue
        if (
            not db.resolve().is_relative_to(root.resolve())
            or not db.is_dir()
            or any(
                (db / key).exists()
                for key in ("commondir", "worktrees", "objects/info/alternates", "objects/info/http-alternates")
            )
        ):
            raise ValueError("A repository depends on another worktree or object database.")
        git = [
            shutil.which("git") or "git",
            "--no-replace-objects",
            "--git-dir=" + str(db),
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
        ]
        subprocess.run(
            [*git, "fsck", "--full", "--no-dangling"],
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
        )
        refs = subprocess.check_output(
            [*git, "for-each-ref", "--format=%(refname) %(objectname)"], env=env, stderr=subprocess.DEVNULL, timeout=30
        )
        results[place.relative_to(root).as_posix()] = hashlib.sha256(refs).hexdigest()
    return results
