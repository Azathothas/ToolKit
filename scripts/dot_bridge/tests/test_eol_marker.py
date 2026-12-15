# SPDX-License-Identifier: 0BSD
"""Byte fidelity for files without a final newline: `=== END FILE (no final newline) ===`."""

import pytest

from dot_bridge import agent_spec
from dot_bridge.input_files import InputFile, inline_block
from dot_bridge.result_files import ResultFileError, end_marker, extract_files, file_blocks


@pytest.mark.parametrize(
    "end",
    [
        "=== END FILE (no final newline) ===",
        "=== END FILE: a.txt (no final newline) ===",
        "=== end file  (No  Final   NEWLINE ) ===",
        "===  END FILE:  a.txt   ( no final newline )  ===",
        "=== END FILE: 'a.txt' (no final newline) ===",
    ],
)
def test_no_final_newline_parses_to_exact_bytes(end):
    text = f"=== FILE: a.txt ===\nline one\nline two\n{end}\n"
    assert end_marker(end)
    assert extract_files(text) == [("a.txt", "line one\nline two")]
    (block,) = file_blocks(text)
    assert text[block.start : block.end] == block.content


def test_plain_end_keeps_its_lf():
    text = "=== FILE: a.txt ===\nabc\n=== END FILE ===\n=== FILE: b.txt ===\nabc\n=== END FILE: b.txt ===\n"
    assert extract_files(text) == [("a.txt", "abc\n"), ("b.txt", "abc\n")]


def test_no_final_newline_removes_only_one_lf():
    end = "=== END FILE (no final newline) ==="
    text = f"=== FILE: a.txt ===\nabc\n\n{end}\n=== FILE: e.txt ===\n{end}"
    assert extract_files(text) == [("a.txt", "abc\n"), ("e.txt", "")]


def test_path_ending_with_the_suffix_keeps_plain_meaning():
    name = "a (no final newline)"
    text = f"=== FILE: {name} ===\nabc\n=== END FILE: {name} ===\n"
    assert extract_files(text) == [(name, "abc\n")]
    text = f"=== FILE: {name} ===\nabc\n=== END FILE: {name} (no final newline) ===\n"
    assert extract_files(text) == [(name, "abc")]


@pytest.mark.parametrize(
    "end",
    [
        "=== END FILE (no newline) ===",
        "=== END FILE (no final newline) junk ===",
        "=== END FILE (no final newline)",
        "=== END FILE (no final newline ===",
        "=== END FILE no final newline ===",
        "=== END FILE (no final newline) (x) ===",
        "=== END  FILE (no final newline) ===",
    ],
)
def test_malformed_no_final_newline_markers_raise(end):
    with pytest.raises(ResultFileError, match="Malformed"):
        extract_files(f"=== FILE: a.txt ===\nabc\n{end}\n")


@pytest.mark.parametrize(
    "end",
    ["=== END FILE: b.txt (no final newline) ===", "=== END FILE: (no final newline) ==="],
)
def test_no_final_newline_path_mismatch_raises(end):
    with pytest.raises(ResultFileError, match="does not match"):
        extract_files(f"=== FILE: a.txt ===\nabc\n{end}\n")


def test_no_final_newline_without_file_marker_raises():
    with pytest.raises(ResultFileError, match="without a FILE marker"):
        extract_files("abc\n=== END FILE (no final newline) ===\n")


@pytest.mark.parametrize(
    "data",
    [b"34 bytes of text, no final newline", b"with newline\n", b"", b"a\r\nb\r\n", b"a\r\nb", b"cr only\r", b"\n"],
)
def test_inline_block_round_trips_exact_bytes(data):
    block = inline_block([InputFile("dir/f.txt", data)])
    assert agent_spec.NO_FINAL_NEWLINE_NOTE in block
    assert ("(no final newline)" in block.splitlines()[-1]) == (bool(data) and not data.endswith(b"\n"))
    assert extract_files(block) == [("dir/f.txt", data.decode())]


def test_lf_noeol_file_is_34_bytes_both_ways():
    data = b"0123456789abcdefghijklmnopqrstuvwx"
    assert len(data) == 34
    ((_, content),) = extract_files(inline_block([InputFile("lf-noeol.txt", data)]))
    assert content.encode() == data


def test_worker_instructions_name_the_marker():
    sentence = "To end a file without a final newline, close it with === END FILE (no final newline) ===."
    assert sentence == agent_spec.NO_FINAL_NEWLINE_NOTE
    short = "No final newline: === END FILE (no final newline) ==="
    assert agent_spec.FILE_EXAMPLE.endswith(short)
    assert short in agent_spec.RESULT_DESCRIPTION
    assert short in agent_spec.REMOTE_RESULT_DESCRIPTION
