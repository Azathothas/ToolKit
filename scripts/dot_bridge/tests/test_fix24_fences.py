# SPDX-License-Identifier: 0BSD
"""Live workers answered with ```file:a.txt and ```file name="b.txt".

The bridge then said that they supplied no files.
"""

import pytest

from dot_bridge.result_files import ResultFileError, extract_files


@pytest.mark.parametrize(
    "label",
    ["file:a.txt", "path:a.txt", "filename: a.txt", "File:a.txt", "text file:a.txt", 'file:"a.txt"', "file: 'a.txt'"],
)
def test_colon_label(label):
    assert extract_files(f"```{label}\nA1\n```\n") == [("a.txt", "A1\n")]


@pytest.mark.parametrize(
    "info", ['file name="b.txt"', "file name=b.txt", 'text file name="b.txt"', "File Name = 'b.txt'"]
)
def test_file_name_label(info):
    assert extract_files(f"```{info}\nB2\n```\n") == [("b.txt", "B2\n")]


def test_colon_label_base64():
    assert extract_files("```base64 file:c.bin\nAA==\n```\n") == [("c.bin", b"\0")]


@pytest.mark.parametrize("malformed", ["file:my notes.txt", "diff file:a.txt b.txt"])
def test_colon_path_with_spaces_needs_quotes(malformed):
    assert extract_files('```file:"my notes.txt"\nx\n```\n') == [("my notes.txt", "x\n")]
    with pytest.raises(ResultFileError, match="path label"):
        extract_files(f"```{malformed}\nx\n```\n")


@pytest.mark.parametrize(
    "info",
    ["yaml", "http://file:80", "python # file:a.py", "profile:a", 'python name="b.py"', ""],
)
def test_other_fences_stay_plain(info):
    assert extract_files(f"```{info}\nfile:a.txt\n```\n") == []


def test_colon_label_inside_a_file_is_content():
    text = "=== FILE: doc.md ===\n```file:a.txt\nA1\n```\n=== END FILE ===\n"
    assert extract_files(text) == [("doc.md", "```file:a.txt\nA1\n```\n")]
