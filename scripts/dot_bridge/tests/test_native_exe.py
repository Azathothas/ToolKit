# SPDX-License-Identifier: 0BSD
"""Candidates that fail the Windows header screen must never reach a launcher.

Running a text file named claude.exe made Windows show a modal "Unsupported 16-Bit
Application" dialog on the operator's desktop during every Windows test run (2026-12-19).
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import pe_header

from dot_bridge import acceptance, hosts, native_exe
from dot_bridge.errors import ValidationError

windows = pytest.mark.skipif(os.name != "nt", reason="the image loader check is Windows-only")


@windows
def test_session_suppresses_windows_error_dialogs():
    flags = 0x0001 | 0x0002 | 0x8000
    # Python itself changes the mode for a moment while it loads a library, so another thread of the session can leave
    # it changed. A process of its own shows what the hook sets. Its child skips sitecustomize and inherits the mode.
    child = "import ctypes; print(ctypes.windll.kernel32.GetErrorMode())"
    session = (
        "import subprocess, sys; sys.path.insert(0, sys.argv[1]); import conftest; conftest.pytest_sessionstart(None)\n"
        f"{child}\nprint(subprocess.check_output([sys.executable, '-I', '-S', '-c', {child!r}], text=True))"
    )
    argv = [sys.executable, "-c", session, str(Path(__file__).parent)]
    modes = subprocess.run(argv, capture_output=True, text=True, check=True).stdout.split()
    assert len(modes) == 2 and all(int(mode) & flags == flags for mode in modes), modes


@windows
@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        (b"plain text without an executable header", "no executable header"),
        (b"MZ" + bytes(62), "offset outside"),
        (pe_header()[:64] + b"NE\0\0" + bytes(64), "missing PE signature"),
        (pe_header(0x01C4), "unrecognized PE machine type"),
    ],
)
def test_rejected_headers_are_explained(tmp_path, body, fragment):
    path = tmp_path / "tool.exe"
    path.write_bytes(body)
    assert fragment in native_exe.windows_image_problem(path)


@windows
@pytest.mark.parametrize("machine", [0x014C, 0x8664, 0xAA64])
def test_header_alone_passes_preliminary_screen(tmp_path, machine):
    path = tmp_path / "tool.exe"
    path.write_bytes(pe_header(machine))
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


@windows
@pytest.mark.parametrize("desktop", [True, False])
def test_acceptance_rejects_bad_header_before_any_launch(tmp_path, monkeypatch, desktop):
    binary = tmp_path / "codex.exe"
    binary.write_text("plain text")
    report = acceptance.Report()
    options = dict(model="sample", effort=None, codex_bin=str(binary), timeout=1, token=None)

    def unexpected_launch(*args, **kwargs):
        pytest.fail("attempted to launch the rejected image")

    monkeypatch.setattr(acceptance, "StdioRpc", unexpected_launch)
    monkeypatch.setattr(subprocess, "run", unexpected_launch)
    monkeypatch.setattr(acceptance, "_client_refusal", lambda home: None)
    if desktop:
        acceptance._desktop(report, tmp_path, {}, live=False, **options)
    else:
        acceptance._codex_cli(report, tmp_path, live=True, **options)
    [check] = report.checks
    assert check.check == ("bundled_codex" if desktop else "codex_binary")
    assert check.ok is False and "no executable header" in check.detail


@windows
def test_wire_rejection_skips_only_the_bad_candidate(tmp_path, monkeypatch):
    rejected = tmp_path / "codex.exe"
    rejected.write_text("plain text")
    other = tmp_path / "claude.exe"
    other.write_bytes(pe_header())
    candidates = {"codex-cli": rejected, "claude-code": other}
    monkeypatch.setattr(acceptance, "_wire_binary", lambda client: (candidates[client], "path"))
    started = []

    def probe(argv, **kwargs):
        started.append(argv)
        return subprocess.CompletedProcess(argv, 1, b"")

    monkeypatch.setattr(subprocess, "run", probe)
    checks = {row["client"]: row for row in acceptance.run_wire_test()["checks"]}
    assert checks["codex-cli"]["status"] == "fail"
    assert "no executable header" in checks["codex-cli"]["detail"]
    assert started == [[str(other), "--version"]]
    assert "Version probe failed" in checks["claude-code"]["detail"]


def test_failed_cli_version_preserves_independent_checks(tmp_path, monkeypatch):
    binary = tmp_path / "codex.cmd"
    binary.touch()
    calls = []

    def fail_version(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "synthetic version failure")

    monkeypatch.setattr(subprocess, "run", fail_version)
    monkeypatch.setattr(acceptance, "_client_refusal", lambda home: "synthetic refusal")
    report = acceptance.Report()
    acceptance._codex_cli(
        report, tmp_path, live=True, model="sample", effort=None, codex_bin=str(binary), timeout=1, token=None
    )
    assert [(c.check, c.ok) for c in report.checks] == [
        ("codex_binary", False),
        ("live_exec", False),
        ("gateway_confirms", False),
    ]
    assert "synthetic version failure" in report.checks[0].detail
    assert calls == [[str(binary), "--version"]]
