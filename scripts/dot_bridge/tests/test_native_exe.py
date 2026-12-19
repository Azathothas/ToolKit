# SPDX-License-Identifier: 0BSD
"""A candidate that Windows cannot load is rejected from its header and never run.

Running a text file named claude.exe made Windows show a modal "Unsupported 16-Bit
Application" dialog on the operator's desktop during every Windows test run (2026-12-19).
"""

import os
import subprocess

import pytest

from dot_bridge import hosts, native_exe
from dot_bridge.errors import ValidationError

windows = pytest.mark.skipif(os.name != "nt", reason="the image loader check is Windows-only")


def _pe(machine: int) -> bytes:
    dos = bytearray(64)
    dos[:2] = b"MZ"
    dos[60:64] = (64).to_bytes(4, "little")
    return bytes(dos) + b"PE\0\0" + machine.to_bytes(2, "little") + bytes(64)


@windows
@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        (b"plain text without an executable header", "no executable header"),
        (b"MZ" + bytes(62), "DOS or 16-bit"),
        (bytes(_pe(0x8664)[:64]) + b"NE\0\0" + bytes(64), "DOS or 16-bit"),
        (_pe(0x01C4), "another machine type"),
    ],
)
def test_unloadable_images_are_named(tmp_path, body, fragment):
    path = tmp_path / "tool.exe"
    path.write_bytes(body)
    assert fragment in native_exe.windows_image_problem(path)


@windows
@pytest.mark.parametrize("machine", [0x014C, 0x8664, 0xAA64])
def test_loadable_images_pass(tmp_path, machine):
    path = tmp_path / "tool.exe"
    path.write_bytes(_pe(machine))
    assert native_exe.windows_image_problem(path) is None


@windows
@pytest.mark.parametrize("name", ["tool.cmd", "tool.bat"])
def test_scripts_are_left_to_their_interpreter(tmp_path, name):
    path = tmp_path / name
    path.write_text("@echo off\n")
    assert native_exe.windows_image_problem(path) is None


def test_off_windows_nothing_is_checked(tmp_path, monkeypatch):
    monkeypatch.setattr(native_exe.os, "name", "posix")
    path = tmp_path / "anything"
    path.write_text("text")
    assert native_exe.windows_image_problem(path) is None


@windows
def test_claude_cli_with_a_text_image_is_never_started(tmp_path, monkeypatch):
    fake = tmp_path / "CLI folder" / "claude.exe"
    fake.parent.mkdir()
    fake.write_text("plain text without an executable header")
    started = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: started.append(a) or pytest.fail("ran the candidate"))
    with pytest.raises(ValidationError) as caught:
        hosts.find_claude_cli(str(fake))
    assert "cannot run" in str(caught.value) and "no executable header" in str(caught.value)
    assert started == []
