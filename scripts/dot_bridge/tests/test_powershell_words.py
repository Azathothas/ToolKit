# SPDX-License-Identifier: 0BSD
"""The PowerShell launcher of a checkout gives the program the words as typed, with the first `--`, too."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHOW = 'ConvertTo-Json -Compress -InputObject @($passed | ForEach-Object { "$_" })\n'


@pytest.fixture(params=["powershell.exe", "pwsh"])
def shell(request):
    if not shutil.which(request.param):
        pytest.skip(request.param + " is not installed")
    return [
        request.param,
        "-NoProfile",
        "-NonInteractive",
        *(["-ExecutionPolicy", "Bypass"] if os.name == "nt" else []),
    ]


@pytest.fixture
def launcher(tmp_path):
    """The part of the launcher that reads the words. It shows them instead of starting uv."""
    head, found, _ = (ROOT / "dot_bridge.ps1").read_text(encoding="utf-8").partition("\n$found = ")
    assert found
    path = tmp_path / "a folder" / "show.ps1"
    path.parent.mkdir()
    path.write_text(head + "\n" + SHOW, encoding="utf-8")
    return path


def words(shell, *argv, **options):
    done = subprocess.run([*shell, *map(str, argv)], capture_output=True, text=True, timeout=120, **options)
    assert done.returncode == 0 and not done.stderr, done.stderr
    return [json.loads(line) for line in done.stdout.splitlines() if line.strip()]


CALLS = {
    "compute ssh box -- tar -C /workspace": ["compute", "ssh", "box", "--", "tar", "-C", "/workspace"],
    "-- a": ["--", "a"],
    "a --": ["a", "--"],
    "a -- b -- c": ["a", "--", "b", "--", "c"],
    "a '--' b": ["a", "--", "b"],
    "a '--' b -- c": ["a", "--", "b", "--", "c"],
    "a -v --opt=value --json": ["a", "-v", "--opt=value", "--json"],
    "a -v --opt=value -- 'two words' x,y '' -v": ["a", "-v", "--opt=value", "--", "two words", "x,y", "", "-v"],
    "'' x,y -- ''": ["", "x,y", "--", ""],
    "$one -- $two": ["1", "--", "2"],
    "ssh box @list": ["ssh", "box", "--", "ls", "-l"],
    "ssh box -- @plain": ["ssh", "box", "--", "ls", "-l"],
    "@plain -- b": ["ls", "-l", "--", "b"],
    "a `\n  -- b": ["a", "--", "b"],
    "(Write-Output a -- b) -- c": ["a,b", "--", "c"],
}


@pytest.mark.parametrize("way", ["call", "function", "alias", "shim", "block"])
def test_the_words_arrive_as_typed(tmp_path, shell, launcher, way):
    quoted = f"'{launcher}'"
    shim = tmp_path / "shim.ps1"
    shim.write_text(f"& {quoted} @args\nexit $LASTEXITCODE\n")
    start, name = {
        "call": ("", f"& {quoted}"),
        "function": (f"function bridge {{ & {quoted} @args }}", "bridge"),
        "alias": (f"Set-Alias bridge {quoted}", "bridge"),
        "shim": ("", f"& '{shim}'"),
        "block": ("", f"& {{ & {quoted} @args }}"),
    }[way]
    lines = [start, "$one, $two = 1, 2", "$list = '--', 'ls', '-l'", "$plain = 'ls', '-l'"]
    script = tmp_path / "calls.ps1"
    script.write_text("\n".join([*lines, *(f"$x = 1; $y = {name} {call}; $y" for call in CALLS)]) + "\n")
    assert words(shell, "-File", script) == list(CALLS.values())


def test_the_words_of_the_shims_for_local_work_and_of_a_named_option(tmp_path, shell, launcher):
    quoted = f"'{launcher}'"
    shim = tmp_path / "shim.ps1"
    shim.write_text(f"& {quoted} exec wrap -- @args\n")
    script = tmp_path / "calls.ps1"
    script.write_text(f"& '{shim}' git log -- a.txt\n& '{shim}' git log\n& {quoted} -Name:x -- b\n")
    first, second, third = words(shell, "-File", script)
    assert first == ["exec", "wrap", "--", "git", "log", "--", "a.txt"] and second == [
        "exec",
        "wrap",
        "--",
        "git",
        "log",
    ]
    assert third == ["-Name:", "x", "--", "b"]


def test_a_command_line_and_a_file_call_give_the_same_words(shell, launcher):
    want = ["ssh", "box", "--", "ls", "-v", "two words", "--", "--opt=value"]
    assert words(shell, "-File", launcher, *want) == [want]
    assert words(shell, "-Command", f"& '{launcher}' ssh box -- ls -v 'two words' -- --opt=value") == [want]


def test_what_comes_by_pipe_stays_with_the_program(tmp_path, shell):
    """The whole launcher, with a program in the place of uv that shows its words and its input."""
    if os.name == "nt":
        pytest.skip("only uv.exe counts on Windows")
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text('#!/bin/sh\n[ "$1" = sync ] && exit 0\nfor word; do printf "<%s>" "$word"; done\ncat\n')
    uv.chmod(0o755)
    env = {**os.environ, "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}"}
    launcher = ROOT / "dot_bridge.ps1"
    options = dict(capture_output=True, text=True, timeout=120, env=env)
    call = f"'hello' | & '{launcher}' ssh box -- tar -C '/a b' ''"
    piped = subprocess.run([*shell, "-Command", call], **options)
    assert piped.stdout.endswith("<dot_bridge><ssh><box><--><tar><-C></a b><>hello\n"), (piped.stdout, piped.stderr)
    direct = subprocess.run([*shell, "-File", launcher, "ssh", "box", "--", "tar"], input="hello\n", **options)
    assert direct.stdout.endswith("<dot_bridge><ssh><box><--><tar>hello\n"), (direct.stdout, direct.stderr)
