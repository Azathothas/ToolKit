# SPDX-License-Identifier: 0BSD
from pathlib import Path
from unittest.mock import patch

import pytest

from dot_bridge.workspace_path import checked_path


@pytest.mark.parametrize("path", ["\ud800.txt", "dir/\udfff.txt", "dir\udc80/file.txt"])
@pytest.mark.parametrize("create", [False, True])
def test_surrogates_rejected_before_inspection(tmp_path: Path, path: str, create: bool):
    with (
        patch.object(Path, "lstat", side_effect=AssertionError("Unexpected inspection")),
        pytest.raises(ValueError, match="UTF-8"),
    ):
        checked_path(tmp_path, path, create=create)


def test_unicode_filename_preserved(tmp_path: Path):
    name = "\U0001f680-cafe\u0301.txt"
    target = tmp_path / name
    assert checked_path(tmp_path, name, create=True) == target
    target.touch()
    assert checked_path(tmp_path, name) == target


def test_non_string_path_rejected(tmp_path: Path):
    with pytest.raises(TypeError, match="Workspace path must be a string"):
        checked_path(tmp_path, b"file.txt")
