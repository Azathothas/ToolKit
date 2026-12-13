# SPDX-License-Identifier: 0BSD
import pytest

from dot_bridge.workspace import workspace_tools


@pytest.fixture
def handle(tmp_path):
    return workspace_tools(tmp_path, writable=True)[1]


def test_search_reports_one_based_lines_and_snippets(tmp_path, handle):
    (tmp_path / "a.txt").write_bytes(b"other\nabc here\nother\nalso abc\n")
    result = handle("workspace_search", {"path": "a.txt", "query": "abc"})
    assert [(m["line"], m["snippet"]) for m in result["matches"]] == [(2, "abc here"), (4, "also abc")]


def test_replace_preserves_crlf(tmp_path, handle):
    path = tmp_path / "a.txt"
    path.write_bytes(b"first\r\nabc\r\nlast\r\n")
    handle("workspace_replace", {"path": "a.txt", "old": "abc", "new": "xyz"})
    assert path.read_bytes() == b"first\r\nxyz\r\nlast\r\n"


def test_replace_rejects_overlapping_matches(tmp_path, handle):
    path = tmp_path / "a.txt"
    path.write_bytes(b"aaa")
    with pytest.raises(ValueError):
        handle("workspace_replace", {"path": "a.txt", "old": "aa", "new": "x"})
    assert path.read_bytes() == b"aaa"


@pytest.mark.parametrize(
    "tool, args",
    [
        ("workspace_write", {"path": "a.txt", "text": "abc"}),
        ("workspace_exec", {"command": "echo hello"}),
    ],
)
def test_read_only_rejects_mutating_tools(tmp_path, tool, args):
    _, handle = workspace_tools(tmp_path, writable=False)
    with pytest.raises((ValueError, PermissionError)):
        handle(tool, args)
    assert not (tmp_path / "a.txt").exists()
