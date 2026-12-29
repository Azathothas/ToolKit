# SPDX-License-Identifier: 0BSD
"""Run the file program of a guest inside a test on Windows. A lease is always Linux, but the PC that drives it is not."""

import os
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from dot_bridge import replace_files


class LinuxOs:
    """The module `os` with the three calls that Windows does not have."""

    def __getattr__(self, name):
        return getattr(os, name)

    @staticmethod
    def listxattr(path, follow_symlinks=True):
        return []

    @staticmethod
    def getuid():
        return 0  # Windows reports this owner for each file.

    getgid = getuid


@contextmanager
def linux_files():
    if os.name != "nt":
        yield
        return
    # A rename on Windows also refuses a destination that exists.
    with patch.object(replace_files, "os", LinuxOs()), patch.object(replace_files, "publish", os.rename):
        yield


@pytest.fixture(autouse=True)
def guest_files():
    """Active in each test module that imports it."""
    with linux_files():
        yield
