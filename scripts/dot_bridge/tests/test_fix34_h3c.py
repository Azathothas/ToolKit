# SPDX-License-Identifier: 0BSD
import os

import pytest
from test_fix20_g2b import call
from test_fix_f import finish_batch
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge.input_files import InputFileError, read_inputs


@pytest.mark.parametrize("style", ["forward", "native"])
def test_absolute_input(tmp_path, style):
    root = tmp_path / "root"
    root.mkdir()
    path = root / "Input.md"
    path.write_bytes(b"abc")
    arg = path.as_posix() if style == "forward" else str(path)
    if path.drive:
        arg = arg[0].swapcase() + arg[1:]
    sibling = tmp_path / "other"
    sibling.mkdir()
    (item,) = read_inputs((sibling, root), [arg])
    assert item.summary()["path"] == "Input.md" and item.data == b"abc"


def test_absolute_boundaries(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "other.md"
    outside.write_bytes(b"outside")
    for candidate in (outside, root / ".." / outside.name):
        with pytest.raises(InputFileError):
            read_inputs(root, [str(candidate)])
    link = root / "outside.md"
    try:
        os.symlink(outside, link)
    except OSError:
        if os.name != "nt":
            raise
        import _winapi

        _winapi.CreateJunction(str(tmp_path), str(root / "linked"))
        link = root / "linked" / outside.name
    with pytest.raises(InputFileError):
        read_inputs(root, [str(link)])


def test_absolute_copy(dispatcher, tmp_path):
    d, bundle = dispatcher
    source = tmp_path / "notes" / "source.md"
    source.parent.mkdir()
    source.write_bytes(b"original\r\n")
    bundle.asb.script = respond("=== FILE: copy.md ===\n@input notes/source.md\n=== END FILE ===")
    call(d, "spawn", name="job", prompt="copy", files=[str(source)])
    finish_batch(d, "job")
    result = call(d, "result", name="job", extract_files=True)
    assert result["written"][0]["source_turn"] == 1
    assert (tmp_path / "copy.md").read_bytes() == source.read_bytes()
