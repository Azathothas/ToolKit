# SPDX-License-Identifier: 0BSD
"""What a test takes from the history of this repository: an old release, or a commit between two releases.

A download or a clone of one commit has no history. Such a test then skips and says what is missing. Our own runs set
DOT_BRIDGE_TEST_HISTORY=required, and there it fails: a test that did not run is not green."""

import io
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]


def missing(what):
    text = f"needs the history: git fetch --unshallow --tags ({what} is not here)"
    if os.environ.get("DOT_BRIDGE_TEST_HISTORY") == "required":
        pytest.fail(text, pytrace=False)
    pytest.skip(text)


def _git(*argv):
    try:
        return subprocess.run(["git", *argv], cwd=PACKAGE, capture_output=True)
    except FileNotFoundError:
        missing("git")


def need(*refs):
    """Each of them is a commit here, or the test ends."""
    for ref in refs:
        if _git("cat-file", "-e", ref + "^{commit}").returncode:
            missing(ref)


def commit_of(subject):
    """The one commit with this subject. Its number changes when the history is written again."""
    found = _git("log", "--format=%H", "-F", "--grep", subject, "HEAD").stdout.decode().split()
    if not found:
        missing(f'the commit "{subject}"')
    assert len(found) == 1, (subject, found)
    return found[0]


def unpack(folder, ref, *paths):
    """These paths of the package as they were at ref."""
    need(ref)
    data = subprocess.check_output(["git", "archive", "--format=tar", ref, *paths], cwd=PACKAGE)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(folder, filter="data")
    return folder
