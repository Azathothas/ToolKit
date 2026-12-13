# SPDX-License-Identifier: 0BSD
from pathlib import Path

import pytest

from dot_bridge.workspace import workspace_tools


def test_list_pages_without_gaps_or_duplicates(tmp_path: Path) -> None:
    names = [f"file-{i:03}" for i in range(520)]
    for name in reversed(names):
        (tmp_path / name).touch()
    _, handle = workspace_tools(tmp_path, writable=False)

    args = {}
    for start in range(0, len(names), 256):
        page = handle("workspace_list", args)
        assert page == {"entries": names[start : start + 256]}
        args = {"after": page["entries"][-1]}
    assert handle("workspace_list", args) == {"entries": []}


def test_list_after_nonexistent_name_in_subdirectory(tmp_path: Path) -> None:
    folder = tmp_path / "nested"
    folder.mkdir()
    (folder / "Zebra").touch()
    (folder / "apple").mkdir()
    (folder / "pear").touch()
    _, handle = workspace_tools(tmp_path, writable=True)

    assert handle("workspace_list", {"path": "nested", "after": "a"}) == {"entries": ["apple", "pear"]}


def test_list_after_skips_ineligible_entries(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.touch()
    try:
        (tmp_path / "link").symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks unavailable")
    _, handle = workspace_tools(tmp_path, writable=False)

    assert handle("workspace_list", {"after": "k"}) == {"entries": ["target"]}


def test_list_schema(tmp_path: Path) -> None:
    specs, handle = workspace_tools(tmp_path, writable=False)
    spec = next(item for item in specs if item["name"] == "workspace_list")
    assert "after" in spec["description"]
    assert spec["inputSchema"] == {
        "type": "object",
        "properties": {
            "path": {"type": "string", "default": "."},
            "after": {"type": "string"},
        },
        "required": [],
        "additionalProperties": False,
    }
    with pytest.raises(TypeError):
        handle("workspace_list", {"after": 42})
