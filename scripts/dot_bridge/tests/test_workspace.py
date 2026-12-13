# SPDX-License-Identifier: 0BSD
# tests/test_workspace.py

import os
from collections.abc import Mapping
from pathlib import Path

import pytest

from dot_bridge.workspace import workspace_tools
from dot_bridge.workspace_path import checked_path

MAX_BYTES = 256 * 1024


@pytest.fixture
def root(tmp_path: Path) -> Path:
    workspace = tmp_path.resolve() / "workspace"
    workspace.mkdir()
    return workspace


def _tool_names(specs):
    assert isinstance(specs, list)
    names = [spec["name"] if isinstance(spec, Mapping) else spec.name for spec in specs]
    assert all(isinstance(name, str) for name in names)
    return sorted(names)


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symbolic links unavailable on this filesystem: {exc}")


def _assert_file_rejected(root: Path, path: str) -> None:
    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        checked_path(root, path)

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        checked_path(root, path, create=True)

    _, handle = workspace_tools(root, writable=True)

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        handle("workspace_read", {"path": path})

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        handle("workspace_write", {"path": path, "text": "changed"})


def _assert_directory_rejected(root: Path, path: str) -> None:
    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        checked_path(root, path, directory=True)

    _, handle = workspace_tools(root, writable=True)

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        handle("workspace_list", {"path": path})


def _assert_root_rejected(root: Path) -> None:
    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        checked_path(root, ".", directory=True)

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        checked_path(root, "existing.txt")

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        checked_path(root, "new.txt", create=True)

    # Validation may happen during construction or invocation.
    for name, args in [
        ("workspace_list", {}),
        ("workspace_read", {"path": "existing.txt"}),
        ("workspace_write", {"path": "new.txt", "text": "changed"}),
    ]:
        with pytest.raises((ValueError, OSError, KeyError, TypeError)):
            _, handle = workspace_tools(root, writable=True)
            handle(name, args)


@pytest.mark.parametrize(
    ("writable", "expected"),
    [
        (False, ["workspace_list", "workspace_read", "workspace_search"]),
        (
            True,
            [
                "workspace_list",
                "workspace_read",
                "workspace_replace",
                "workspace_search",
                "workspace_write",
            ],
        ),
    ],
)
def test_tool_specs(root: Path, writable: bool, expected: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOT_BRIDGE_PODMAN", raising=False)
    specs, handle = workspace_tools(root, writable=writable)

    assert _tool_names(specs) == expected
    assert callable(handle)


@pytest.mark.parametrize("writable", [False, True])
def test_list_default_and_explicit_root(root: Path, writable: bool) -> None:
    _, handle = workspace_tools(root, writable=writable)

    assert handle("workspace_list", {}) == {"entries": []}
    assert handle("workspace_list", {"path": "."}) == {"entries": []}

    (root / "one.txt").write_text("one", encoding="utf-8")
    (root / "two.txt").write_text("two", encoding="utf-8")
    (root / "nested").mkdir()
    (root / "nested" / "child.txt").write_text("child", encoding="utf-8")

    for args in ({}, {"path": "."}):
        result = handle("workspace_list", args)
        assert isinstance(result, dict)
        assert set(result) == {"entries"}
        assert isinstance(result["entries"], list)
        assert sorted(result["entries"]) == ["nested", "one.txt", "two.txt"]


@pytest.mark.parametrize("writable", [False, True])
def test_list_nested_directory(root: Path, writable: bool) -> None:
    nested = root / "nested"
    nested.mkdir()
    (nested / "child.txt").write_text("child", encoding="utf-8")
    (root / "other.txt").write_text("other", encoding="utf-8")

    _, handle = workspace_tools(root, writable=writable)

    assert handle("workspace_list", {"path": "nested"}) == {"entries": ["child.txt"]}


@pytest.mark.parametrize("writable", [False, True])
@pytest.mark.parametrize("text", ["", "hello", "caf\u00e9 \u4e16\u754c \U0001f30d\nsecond line\n"])
def test_read_exact_text(root: Path, writable: bool, text: str) -> None:
    nested = root / "nested"
    nested.mkdir()
    (nested / "my file.txt").write_bytes(text.encode("utf-8"))

    _, handle = workspace_tools(root, writable=writable)

    assert handle("workspace_read", {"path": "nested/my file.txt"}) == {"text": text}


def test_write_creates_overwrites_and_truncates(root: Path) -> None:
    nested = root / "nested"
    nested.mkdir()
    destination = nested / "notes.txt"
    path = "nested/notes.txt"

    _, handle = workspace_tools(root, writable=True)

    for text in ("caf\u00e9 \u4e16\u754c \U0001f30d\nsecond line\n", "short", ""):
        result = handle("workspace_write", {"path": path, "text": text})

        assert result == {"ok": True}
        assert result["ok"] is True
        assert destination.is_file()
        assert destination.read_text(encoding="utf-8") == text
        assert handle("workspace_read", {"path": path}) == {"text": text}

    assert destination.stat().st_size == 0


def test_read_only_handler_rejects_direct_writes(root: Path) -> None:
    existing = root / "existing.txt"
    existing.write_bytes(b"original")

    _, handle = workspace_tools(root, writable=False)

    for path in ("existing.txt", "new.txt"):
        with pytest.raises((ValueError, OSError, KeyError, TypeError)):
            handle("workspace_write", {"path": path, "text": "changed"})

    assert existing.read_bytes() == b"original"
    assert not (root / "new.txt").exists()


def test_handlers_keep_independent_roots_and_permissions(root: Path) -> None:
    other = root.parent / "other"
    other.mkdir()
    (root / "file.txt").write_bytes(b"first")
    (other / "file.txt").write_bytes(b"second")

    _, reader = workspace_tools(root, writable=False)
    _, writer = workspace_tools(other, writable=True)

    assert reader("workspace_read", {"path": "file.txt"}) == {"text": "first"}
    assert writer("workspace_read", {"path": "file.txt"}) == {"text": "second"}

    assert writer("workspace_write", {"path": "file.txt", "text": "updated"}) == {"ok": True}

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        reader("workspace_write", {"path": "file.txt", "text": "changed"})

    assert (root / "file.txt").read_bytes() == b"first"
    assert (other / "file.txt").read_bytes() == b"updated"


@pytest.mark.parametrize("writable", [False, True])
def test_unknown_tool_rejected(root: Path, writable: bool) -> None:
    _, handle = workspace_tools(root, writable=writable)

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        handle("workspace_unknown", {})


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("workspace_read", {}),
        ("workspace_read", {"path": None}),
        ("workspace_read", {"path": 123}),
        ("workspace_write", {}),
        ("workspace_write", {"path": "file.txt"}),
        ("workspace_write", {"text": "hello"}),
        ("workspace_write", {"path": "file.txt", "text": None}),
        ("workspace_write", {"path": "file.txt", "text": 123}),
    ],
)
def test_invalid_arguments_raise_without_modifying_files(root: Path, name: str, args: dict) -> None:
    destination = root / "file.txt"
    destination.write_bytes(b"original")
    _, handle = workspace_tools(root, writable=True)

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        handle(name, args)

    assert destination.read_bytes() == b"original"
    assert list(root.iterdir()) == [destination]


def test_checked_path_existing_files_and_directories(root: Path) -> None:
    nested = root / "nested"
    nested.mkdir()
    existing = nested / "file.txt"
    existing.write_bytes(b"original")

    assert checked_path(root, ".", directory=True) == root
    assert checked_path(root, "nested", directory=True) == nested
    assert checked_path(root, "nested/file.txt") == existing
    assert checked_path(root, "nested/file.txt", create=True) == existing
    assert existing.read_bytes() == b"original"


def test_checked_path_create_allows_only_missing_final_file(root: Path) -> None:
    nested = root / "nested"
    nested.mkdir()

    for path in ("new.txt", "nested/new.txt"):
        with pytest.raises((ValueError, OSError, KeyError, TypeError)):
            checked_path(root, path)

        result = checked_path(root, path, create=True)

        assert isinstance(result, Path)
        assert result == root / path
        assert not result.exists()

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        checked_path(root, "missing/new.txt", create=True)

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        checked_path(root, "missing", directory=True)

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        checked_path(root, "missing", directory=True, create=True)

    assert not (root / "missing").exists()


def test_missing_file_and_directory_errors(root: Path) -> None:
    _, handle = workspace_tools(root, writable=True)

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        handle("workspace_read", {"path": "missing.txt"})

    _assert_directory_rejected(root, "missing")
    _assert_file_rejected(root, "missing/new.txt")

    assert list(root.iterdir()) == []


def test_file_cannot_be_used_as_directory(root: Path) -> None:
    existing = root / "file.txt"
    existing.write_bytes(b"original")

    _assert_directory_rejected(root, "file.txt")
    _assert_file_rejected(root, "file.txt/child.txt")

    assert existing.read_bytes() == b"original"


@pytest.mark.parametrize("path", [".", "nested"])
def test_directory_cannot_be_read_or_overwritten(root: Path, path: str) -> None:
    nested = root / "nested"
    nested.mkdir()

    _assert_file_rejected(root, path)

    assert root.is_dir()
    assert nested.is_dir()


def test_missing_root_rejected(root: Path) -> None:
    missing = root.parent / "missing"

    _assert_root_rejected(missing)

    assert not missing.exists()


def test_file_root_rejected(root: Path) -> None:
    file_root = root / "file.txt"
    file_root.write_bytes(b"original")

    _assert_root_rejected(file_root)

    assert file_root.read_bytes() == b"original"


def test_parent_traversal_rejected(root: Path) -> None:
    outside = root.parent / "outside.txt"
    outside.write_bytes(b"original")
    (root / "nested").mkdir()

    _assert_file_rejected(root, "../outside.txt")
    _assert_file_rejected(root, "nested/../../outside.txt")
    _assert_file_rejected(root, "../new.txt")
    _assert_directory_rejected(root, "..")
    _assert_directory_rejected(root, "nested/../..")

    assert outside.read_bytes() == b"original"
    assert not (root.parent / "new.txt").exists()


def test_sibling_with_common_prefix_rejected(root: Path) -> None:
    sibling = root.parent / "workspace-other"
    sibling.mkdir()
    outside = sibling / "file.txt"
    outside.write_bytes(b"original")

    _assert_directory_rejected(root, "../workspace-other")
    _assert_file_rejected(root, "../workspace-other/file.txt")
    _assert_file_rejected(root, "../workspace-other/new.txt")

    assert outside.read_bytes() == b"original"
    assert not (sibling / "new.txt").exists()


def test_absolute_paths_rejected(root: Path) -> None:
    inside = root / "inside.txt"
    outside = root.parent / "outside.txt"
    inside.write_bytes(b"inside")
    outside.write_bytes(b"outside")

    _assert_file_rejected(root, str(inside))
    _assert_file_rejected(root, str(outside))
    _assert_file_rejected(root, str(root.parent / "new.txt"))
    _assert_directory_rejected(root, str(root))
    _assert_directory_rejected(root, str(root.parent))

    assert inside.read_bytes() == b"inside"
    assert outside.read_bytes() == b"outside"
    assert not (root.parent / "new.txt").exists()


def test_nul_in_path_rejected(root: Path) -> None:
    _assert_file_rejected(root, "bad\x00name.txt")
    _assert_directory_rejected(root, "bad\x00name")

    assert list(root.iterdir()) == []


@pytest.mark.parametrize("outside", [False, True], ids=["inside", "outside"])
def test_file_symlink_rejected(root: Path, outside: bool) -> None:
    target = (root.parent if outside else root) / "target.txt"
    target.write_bytes(b"original")
    link = root / "link.txt"
    _symlink(link, target)

    _assert_file_rejected(root, "link.txt")

    assert link.is_symlink()
    assert target.read_bytes() == b"original"


@pytest.mark.parametrize("outside", [False, True], ids=["inside", "outside"])
def test_directory_symlink_rejected(root: Path, outside: bool) -> None:
    target = (root.parent if outside else root) / "target"
    target.mkdir()
    existing = target / "file.txt"
    existing.write_bytes(b"original")
    link = root / "linked"
    _symlink(link, target, directory=True)

    _assert_directory_rejected(root, "linked")
    _assert_file_rejected(root, "linked/file.txt")
    _assert_file_rejected(root, "linked/new.txt")

    assert link.is_symlink()
    assert existing.read_bytes() == b"original"
    assert not (target / "new.txt").exists()


def test_dangling_symlink_rejected_for_creation(root: Path) -> None:
    target = root.parent / "missing.txt"
    link = root / "dangling.txt"
    _symlink(link, target)

    _assert_file_rejected(root, "dangling.txt")

    assert link.is_symlink()
    assert not target.exists()


def test_symlink_root_rejected(root: Path) -> None:
    existing = root / "existing.txt"
    existing.write_bytes(b"original")
    linked_root = root.parent / "linked-root"
    _symlink(linked_root, root, directory=True)

    _assert_root_rejected(linked_root)

    assert linked_root.is_symlink()
    assert existing.read_bytes() == b"original"
    assert not (root / "new.txt").exists()


def test_hard_link_rejected(root: Path) -> None:
    outside = root.parent / "outside.txt"
    outside.write_bytes(b"original")
    link = root / "linked.txt"

    try:
        link.hardlink_to(outside)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Hard links unavailable on this filesystem: {exc}")

    _assert_file_rejected(root, "linked.txt")

    assert link.samefile(outside)
    assert outside.read_bytes() == b"original"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs unavailable")
def test_checked_path_rejects_non_regular_files(root: Path) -> None:
    fifo = root / "pipe"

    try:
        os.mkfifo(fifo)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"FIFOs unavailable on this filesystem: {exc}")

    # Check validation directly to avoid a potentially blocking FIFO open.
    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        checked_path(root, "pipe")

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        checked_path(root, "pipe", create=True)

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        checked_path(root, "pipe", directory=True)


@pytest.fixture(params=["a", "\u00e9", "\U0001f30d"], ids=["ascii", "two-byte", "four-byte"])
def exact_limit_text(request) -> str:
    character = request.param
    text = character * (MAX_BYTES // len(character.encode("utf-8")))
    assert len(text.encode("utf-8")) == MAX_BYTES
    return text


@pytest.mark.parametrize("writable", [False, True])
def test_read_accepts_exact_byte_limit(root: Path, writable: bool, exact_limit_text: str) -> None:
    source = root / "limit.txt"
    source.write_bytes(exact_limit_text.encode("utf-8"))
    _, handle = workspace_tools(root, writable=writable)

    assert handle("workspace_read", {"path": "limit.txt"}) == {"text": exact_limit_text}


@pytest.mark.parametrize("writable", [False, True])
def test_read_rejects_one_byte_over_limit(root: Path, writable: bool, exact_limit_text: str) -> None:
    source = root / "large.txt"
    content = (exact_limit_text + "!").encode("utf-8")
    assert len(content) == MAX_BYTES + 1
    source.write_bytes(content)
    _, handle = workspace_tools(root, writable=writable)

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        handle("workspace_read", {"path": "large.txt"})

    assert source.read_bytes() == content


def test_write_accepts_exact_byte_limit(root: Path, exact_limit_text: str) -> None:
    _, handle = workspace_tools(root, writable=True)

    result = handle(
        "workspace_write",
        {"path": "limit.txt", "text": exact_limit_text},
    )

    assert result == {"ok": True}
    assert result["ok"] is True
    assert (root / "limit.txt").read_bytes() == exact_limit_text.encode("utf-8")


@pytest.mark.parametrize("existing", [False, True], ids=["new", "existing"])
def test_write_rejects_one_byte_over_limit_without_side_effects(
    root: Path, exact_limit_text: str, existing: bool
) -> None:
    destination = root / "large.txt"
    if existing:
        destination.write_bytes(b"original")

    oversized = exact_limit_text + "!"
    assert len(oversized.encode("utf-8")) == MAX_BYTES + 1
    _, handle = workspace_tools(root, writable=True)

    with pytest.raises((ValueError, OSError, KeyError, TypeError)):
        handle("workspace_write", {"path": "large.txt", "text": oversized})

    if existing:
        assert destination.read_bytes() == b"original"
    else:
        assert not destination.exists()
