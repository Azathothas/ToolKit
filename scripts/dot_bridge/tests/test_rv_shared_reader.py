# SPDX-License-Identifier: 0BSD
"""fileio.read_shared beside Path.read_text: the same text, the same failures, and no lost time."""

import os
import sys
import time
from pathlib import Path

import pytest

from dot_bridge import fileio

WINDOWS = os.name == "nt"


def outcome(read):
    try:
        return read()
    except Exception as exc:
        return type(exc)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "ascii"])
@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"a\r\nb\rc\nd",
        b"\r\r\n\n",
        b"\r",
        b"a\r",
        b"\xef\xbb\xbf{}\r\n",
        b"\xff\xfe",
        b"\xc3",
        b"a\x1ab\x00c",
        "\u00e4\u2028b\x85c".encode(),
    ],
    ids=repr,
)
def test_the_text_is_that_of_read_text(tmp_path, data, encoding):
    path = tmp_path / "a.json"
    path.write_bytes(data)
    assert outcome(lambda: fileio.read_shared(path, encoding)) == outcome(lambda: path.read_text(encoding=encoding))


def test_a_folder_in_its_place(tmp_path):
    folder = tmp_path / "a.json"
    folder.mkdir()
    assert outcome(lambda: fileio.read_shared(folder)) is outcome(lambda: folder.read_text())


@pytest.mark.skipif(not Path("/proc/self/fd").exists(), reason="Counts descriptors in /proc")
def test_a_folder_in_its_place_costs_no_descriptor(tmp_path):
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(20):
        assert outcome(lambda: fileio.read_shared(tmp_path)) is IsADirectoryError
    assert len(os.listdir("/proc/self/fd")) == before


def test_no_right_to_read(tmp_path):
    import subprocess

    path = tmp_path / "a.json"
    path.write_text("{}")
    if WINDOWS:
        subprocess.run(["icacls", str(path), "/deny", "*S-1-1-0:(RD)"], check=True, capture_output=True)
    else:
        path.chmod(0)
        if os.geteuid() == 0:
            pytest.skip("root reads everything")
    try:
        assert outcome(lambda: fileio.read_shared(path)) is PermissionError is outcome(path.read_text)
    finally:
        if WINDOWS:
            subprocess.run(["icacls", str(path), "/remove:d", "*S-1-1-0"], check=True, capture_output=True)


def names(tmp_path):
    yield tmp_path / "a[1]{x} \u00e4%TEMP%'&.json"
    yield tmp_path / ".hidden"
    long = tmp_path
    for _ in range(4):
        long = long / ("n" * 70)
    yield long / "a.json"
    if WINDOWS:
        drive, rest = os.path.splitdrive(str(tmp_path))
        yield Path(f"\\\\localhost\\{drive[0]}$") / rest.lstrip("\\") / "net.json"
        yield Path("\\\\?\\" + str(long)) / "b.json"


@pytest.mark.parametrize("n", range(5 if WINDOWS else 3))
def test_unusual_names(tmp_path, n, monkeypatch):
    path = list(names(tmp_path))[n]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("text")
    except OSError as exc:
        pytest.skip(f"this host has no such path: {exc}")
    assert fileio.read_shared(path) == "text"
    path.unlink()
    with monkeypatch.context() as check:
        check.setattr(fileio.time, "sleep", lambda delay: pytest.fail(f"Unexpected retry after unlink: {delay}"))
        assert outcome(lambda: fileio.read_shared(path)) is FileNotFoundError
    if WINDOWS:
        assert fileio._being_replaced(path) is False
        new = path.with_name(f".{path.name}.x1.tmp")
        new.write_text("new")
        assert fileio._being_replaced(path) is True


def test_a_missing_folder(tmp_path):
    assert outcome(lambda: fileio.read_shared(tmp_path / "no" / "a.json")) is FileNotFoundError


@pytest.mark.parametrize("beside", [0, 5000])
def test_ten_thousand_missing_files(tmp_path, monkeypatch, beside, record_property):
    """A missing file is no reason to wait."""
    for n in range(beside):
        (tmp_path / f"{n}.json").touch()
    missing = tmp_path / "absent.json"
    monkeypatch.setattr(fileio.time, "sleep", lambda delay: pytest.fail(f"waited {delay} s for a missing file"))
    took = {}
    for name, read in (
        ("read_text", lambda: missing.read_text()),
        ("read_shared", lambda: fileio.read_shared(missing)),
    ):
        begun = time.monotonic()
        for _ in range(10_000):
            outcome(read)
        took[name] = round(time.monotonic() - begun, 2)
    record_property("seconds", took)
    sys.stderr.write(f"SECONDS {beside} {took}\n")
    assert took["read_shared"] < 60, (
        took
    )  # 16 s on a server at full load with a virus scanner, 1 to 2 s on a quiet one.
