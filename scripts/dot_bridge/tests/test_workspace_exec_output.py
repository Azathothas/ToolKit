# SPDX-License-Identifier: 0BSD
from io import BytesIO
from itertools import cycle

import pytest

from dot_bridge.workspace_exec import _MAX_OUTPUT, _read_output


class ShortReads(BytesIO):
    def __init__(self, data: bytes):
        super().__init__(data)
        self.sizes = cycle((2, 1, 7, 1024, 31))
        self.saw_eof = False

    def read(self, size=-1):
        assert 0 < size <= 64 * 1024
        chunk = super().read(min(size, next(self.sizes)))
        self.saw_eof = not chunk
        return chunk


def test_irregular_reads_split_utf8_character():
    text = "a\u20ac followed by more output"
    assert _read_output(ShortReads(text.encode())) == text


def test_oversized_output_drained_through_eof():
    prefix = b"abcd" * (_MAX_OUTPUT // 4)
    stream = ShortReads(prefix + b"z" * (256 * 1024))
    assert _read_output(stream) == prefix.decode()
    assert stream.saw_eof


def test_four_byte_character_fits_exactly():
    text = "a" * (_MAX_OUTPUT - 4) + "\U0001f600"
    assert _read_output(ShortReads(text.encode())) == text


@pytest.mark.parametrize("available", [1, 2, 3])
def test_four_byte_character_crosses_limit(available):
    prefix = "a" * (_MAX_OUTPUT - available)
    assert _read_output(ShortReads((prefix + "\U0001f600tail").encode())) == prefix


def test_malformed_and_incomplete_utf8():
    assert _read_output(ShortReads(b"a\xffb\xe2\x82")) == "a\ufffdb\ufffd"


@pytest.mark.parametrize("suffix", [b"", b"!"])
def test_incomplete_or_invalid_character_at_limit(suffix):
    prefix = b"x" * (_MAX_OUTPUT - 3)
    stream = BytesIO(prefix + b"\xf0\x9f\x98" + suffix)
    assert _read_output(stream) == prefix.decode() + "\ufffd"


def test_replacements_respect_encoded_limit():
    stream = BytesIO(b"x" + b"\xff" * _MAX_OUTPUT)
    assert _read_output(stream) == "x" + "\ufffd" * ((_MAX_OUTPUT - 1) // 3)
