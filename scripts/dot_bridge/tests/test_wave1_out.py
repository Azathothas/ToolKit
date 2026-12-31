# SPDX-License-Identifier: 0BSD
"""Wave 1 OUT. All custody tests use disposable local fixtures."""

import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from dot_bridge.input_files import InputFileError, read_inputs
from dot_bridge.result_files import ResultFileError, ResultWriter, extract_files
from dot_bridge.result_recovery import recover_result


def test_o01_parent_change_at_publication_preserves_replacement(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from dot_bridge import result_files

    root = tmp_path / "work"
    parent = root / "out"
    parent.mkdir(parents=True)
    alternate = tmp_path / "alternate"
    alternate.mkdir()
    (alternate / "dest").write_bytes(b"existing")
    real_fdopen = os.fdopen
    attempted = []

    class AtClose:
        def __init__(self, fd, *args, **kwargs):
            self.stream = real_fdopen(fd, *args, **kwargs)
            # An unrelated close while the temporary file exists must not run the swap.
            if kwargs.get("closefd") is False:
                with os.fdopen(os.dup(fd), "wb"):
                    pass

        def __enter__(self):
            return self.stream

        def __exit__(self, *args):
            self.stream.close()
            attempted.append(True)
            # Use an ordinary directory rename. Windows pins can deny the rename.
            try:
                parent.rename(tmp_path / "moved")
            except PermissionError:
                return
            alternate.rename(parent)
            for temp in (tmp_path / "moved").glob(".dot-bridge-*"):
                (parent / temp.name).write_bytes(b"unrelated")

    local_os = SimpleNamespace(**vars(os))
    local_os.fdopen = AtClose
    monkeypatch.setattr(result_files, "os", local_os)
    try:
        ResultWriter(root).write("out/dest", b"result", overwrite=True)
    except ResultFileError:
        pass
    assert attempted
    if alternate.exists():
        assert (parent / "dest").read_bytes() == b"result"
        assert (alternate / "dest").read_bytes() == b"existing"
    else:
        assert (parent / "dest").read_bytes() == b"existing"
        assert [f.read_bytes() for f in parent.glob(".dot-bridge-*")] == [b"unrelated"]


def test_o01_writer_rechecks_original_root_identity(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    writer = ResultWriter(root)
    root.rename(tmp_path / "old")
    root.mkdir()
    with pytest.raises(ResultFileError):
        writer.write("file", b"new")
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("substitution", ["replace", "wrong_handle"])
def test_o02_verify_the_open_file_before_dispatch(tmp_path, monkeypatch, substitution):
    from dot_bridge.result_files import _PinnedParent

    source = tmp_path / "in.txt"
    source.write_bytes(b"selected")
    other = tmp_path / "replacement"
    other.write_bytes(b"new")
    lstat = Path.lstat
    changed = []

    def swap_after_inspection(path):
        snapshot = lstat(path)
        if path == source and not changed:
            try:
                other.replace(source)
            except PermissionError:
                # Windows can prevent the replacement before the leaf opens.
                changed.append("blocked")
                raise
            changed.append("replace")
        return snapshot

    open_file = _PinnedParent.open_file

    def substitute_handle(parent, leaf):
        assert leaf == source.name
        changed.append("wrong_handle")
        return open_file(parent, other.name)

    opened = []
    fdopen = os.fdopen

    def watch_reads(fd, *args, **kwargs):
        stream = fdopen(fd, *args, **kwargs)
        stream.read = Mock(wraps=stream.read)
        opened.append(stream)
        return stream

    if substitution == "replace":
        monkeypatch.setattr(Path, "lstat", swap_after_inspection)
    else:
        monkeypatch.setattr(_PinnedParent, "open_file", substitute_handle)
    monkeypatch.setattr(os, "fdopen", watch_reads)
    with pytest.raises(InputFileError):
        read_inputs(tmp_path, ["in.txt"])
    if changed == ["blocked"]:
        assert os.name == "nt" and not opened
        assert source.read_bytes() == b"selected"
    else:
        assert changed == [substitution] and len(opened) == 1
    for stream in opened:
        stream.read.assert_not_called()
        assert stream.closed


@pytest.mark.parametrize("label", ["path='abc'junk", "path=good file=", "path='' file=next", "path='abc", 'file="a"x'])
def test_o03_invalid_label_refuses_entire_manifest(tmp_path, label):
    (tmp_path / "abc").write_text("old")
    text = "=== FILE: first ===\n1\n=== END FILE ===\n~~~py " + label + "\n2\n~~~"
    with pytest.raises(ResultFileError):
        ResultWriter(tmp_path).write_many(extract_files(text), overwrite=True)
    assert (tmp_path / "abc").read_text() == "old"
    assert not (tmp_path / "first").exists()


def test_o04_statusless_capture_keeps_draft_incomplete():
    lines = [
        json.dumps({"type": "agentMessage", "text": "draft"}),
        json.dumps({"type": "turnCompleted", "turn": {"id": "u"}}),
    ]
    assert recover_result(lines) == {"status": "incomplete", "text": "draft"}


@pytest.mark.parametrize("label", ["path= file=next", "file=abc extra", "filename=abc path=", "path='abc'junk'"])
def test_o03_reject_remaining_label_tokens(label):
    with pytest.raises(ResultFileError):
        extract_files("~~~py " + label + "\nx\n~~~")


def test_o03_quoted_path_can_contain_label_text():
    assert extract_files("~~~txt path='space file=abc'\nx\n~~~") == [("space file=abc", "x\n")]


def test_o04_salvage_snapshot_and_require_confirmation():
    capture = json.dumps({"type": "turnCompleted", "turn": {"items": [{"type": "agentMessage", "text": "fragment"}]}})
    success = json.dumps({"type": "turnCompleted", "turn": {"status": "completed"}})
    assert recover_result([capture]) == {"status": "incomplete", "text": "fragment"}
    assert recover_result([capture, success]) == {"status": "completed", "text": "fragment"}
    assert recover_result([success]) == {"status": "completed", "text": ""}


def test_o01_no_cleanup_by_reused_name_on_write_failure(tmp_path, monkeypatch):
    real_fdopen = os.fdopen
    displaced = []

    class BrokenWrite:
        def __init__(self, fd, *args, **kwargs):
            self.stream = real_fdopen(fd, *args, **kwargs)

        def __enter__(self):
            return self

        def write(self, data):
            self.stream.write(data)
            self.stream.close()
            (temp,) = tmp_path.glob(".dot-bridge-*")
            try:
                temp.rename(tmp_path / "displaced")
            except PermissionError:
                pass
            else:
                temp.write_bytes(b"unrelated")
                displaced.append(temp)
            raise OSError("interrupted")

        def __exit__(self, *args):
            self.stream.close()

    monkeypatch.setattr(os, "fdopen", BrokenWrite)
    with pytest.raises(OSError, match="interrupted"):
        ResultWriter(tmp_path).write("dest", b"test")
    assert not (tmp_path / "dest").exists()
    if displaced:
        assert displaced[0].read_bytes() == b"unrelated"
    else:
        assert list(tmp_path.iterdir()) == []


def test_o02_snapshot_is_the_verified_binary_input(tmp_path):
    target = tmp_path / "sub" / "file"
    target.parent.mkdir()
    target.write_bytes(b"\x00data")
    (item,) = read_inputs(tmp_path, ["sub/file"])
    target.write_bytes(b"later")
    assert item.data == b"\x00data"
    assert item.path == "sub/file"


@pytest.mark.skipif(os.name != "nt", reason="Windows directory sharing contract")
@pytest.mark.parametrize("operation", ["input", "export"])
def test_o01_o02_windows_parent_is_pinned_before_leaf_open(tmp_path, monkeypatch, operation):
    from dot_bridge import result_files

    parent = tmp_path / "sub"
    parent.mkdir()
    (parent / "item").write_bytes(b"selected")
    original = result_files._windows_open
    checked = []

    def check_pin(path, *, directory=False, create=False):
        if not directory:
            # An attribute-only handle does not enforce the sharing mask.
            # Exercise the interval after verification, before any leaf handle exists.
            with pytest.raises(PermissionError):
                parent.rename(tmp_path / "moved")
            checked.append(path)
        return original(path, directory=directory, create=create)

    monkeypatch.setattr(result_files, "_windows_open", check_pin)
    if operation == "input":
        assert read_inputs(tmp_path, ["sub/item"])[0].data == b"selected"
    else:
        ResultWriter(tmp_path).write("sub/item", b"result", overwrite=True)
        assert (parent / "item").read_bytes() == b"result"
    assert checked
    parent.rename(tmp_path / "released")
