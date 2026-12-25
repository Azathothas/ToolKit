# SPDX-License-Identifier: 0BSD
"""The commit of a source folder. Standard library only: the build hook also runs this file."""

import subprocess


def source_commit(folder, version):
    """The commit when the folder is not the clean release of this version. None also when git cannot tell."""

    def git(*args):
        result = subprocess.run(
            ["git", "-C", str(folder), *args],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.stdout.strip() if result.returncode == 0 else None

    try:
        # A copy without its own history can lie inside another repository.
        if not git("ls-files", "--", "pyproject.toml"):
            return None
        commit = git("rev-parse", "HEAD")
        changed = git("status", "--porcelain", "--", ".")
        released = git("rev-parse", "--verify", "--quiet", f"refs/tags/dot-bridge-v{version}^{{commit}}")
    except (OSError, subprocess.SubprocessError):
        return None
    if not commit or (commit == released and not changed):
        return None
    return commit + ("+changes" if changed else "")
