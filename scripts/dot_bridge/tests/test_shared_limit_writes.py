# SPDX-License-Identifier: 0BSD
"""A failed read must never turn a shared account store into an empty one."""

import os
from pathlib import Path

import pytest

from dot_bridge import codex_limits, dot_limits


@pytest.mark.parametrize("store", ["dot", "codex"])
@pytest.mark.parametrize("failure", ["unreadable", "unknown_format"])
def test_preserve_other_accounts_on_failed_read(tmp_path, monkeypatch, store, failure):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / "profile"
    home.mkdir()
    if store == "dot":
        path = dot_limits._path(home, dot_limits.WORKER)

        def write(key):
            dot_limits.remember_success(home, key)
    else:
        path = codex_limits._path()
        monkeypatch.setattr(codex_limits, "scope", lambda key: key)
        write = codex_limits.remember

    write("first")
    if failure == "unknown_format":
        path.write_text('[{"version": 2}]')
    original = path.read_bytes()
    try:
        if failure == "unreadable":
            path.chmod(0o200)
            if os.access(path, os.R_OK):
                pytest.skip("The current user can still read a write-only file.")
        write("second")
    finally:
        path.chmod(0o600)
    assert path.read_bytes() == original
