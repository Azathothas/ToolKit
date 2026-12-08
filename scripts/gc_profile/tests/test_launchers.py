"""The launchers for real (C3, B7, B11), with a stand-in `uv` first on PATH.

The fake uv fails `sync` (as when a running gc_profile holds files) and runs
`python -m gcprofile ...` for `run`, so these tests never touch .venv or the
network. Each launcher is tested with every shell found on this machine.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NOTE = "café 中文"  # survives neither cp437/cp1252 decoding nor 5.1's ASCII $OutputEncoding

FAKE_UV = r'''
import os, subprocess, sys
args = sys.argv[1:]
if args[:1] == ["sync"]:
    sys.exit(1)
rest = args[args.index("-m") + 2:]
if os.environ.get("FAKE_UV_STDIN"):  # record what the launcher piped in, byte for byte
    with open(os.environ["FAKE_UV_STDIN"], "wb") as f:
        f.write(sys.stdin.buffer.read())
    sys.exit(0)
sys.exit(subprocess.call([sys.executable, "-m", "gcprofile", *rest]))
'''

POWERSHELLS = [shell for shell in ("pwsh", "powershell") if shutil.which(shell)
               and (shell == "pwsh" or sys.platform == "win32")]


@pytest.fixture
def fake_uv(tmp_path, isolated, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "fake_uv.py").write_text(FAKE_UV, encoding="utf-8")
    if sys.platform == "win32":
        (bin_dir / "uv.cmd").write_bytes(f'@"{sys.executable}" "%~dp0fake_uv.py" %*\r\n'.encode())
    else:
        script = bin_dir / "uv"
        script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/fake_uv.py" "$@"\n')
        script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "src"))
    isolated.write_text(json.dumps({"version": 1, "default": "p1", "settings": {},
                                    "profiles": {"p1": {"email": "p1@example.com", "notes": NOTE}}}),
                        encoding="utf-8")
    return tmp_path


def launch(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL, timeout=120, **kwargs)


def launchers() -> list[list[str]]:
    found = [[shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "gc_profile.ps1")]
             for shell in POWERSHELLS]
    if sys.platform == "win32":
        found.append(["cmd.exe", "/d", "/c", str(ROOT / "gc_profile.cmd")])
    else:
        found.append(["sh", str(ROOT / "gc_profile")])
    return found


@pytest.mark.parametrize("launcher", launchers(), ids=lambda argv: Path(argv[0]).stem + "-" + Path(argv[-1]).name)
def test_a_failed_sync_is_reported_and_the_installed_version_runs(fake_uv, launcher):  # B7, B11
    result = launch([*launcher, "version", "--json"])
    assert result.returncode == 0 and json.loads(result.stdout)["ok"] is True
    assert json.loads(result.stderr.decode().strip().splitlines()[0])["event"] == "env_sync_failed"
    result = launch([*launcher, "-q", "version"])
    assert result.returncode == 0 and b"gc_profile: warning: could not update" in result.stderr


@pytest.mark.parametrize("shell", POWERSHELLS)
def test_powershell_keeps_non_ascii_in_what_it_captures_and_pipes(fake_uv, shell):  # C3
    driver = fake_uv / "drive.ps1"
    driver.write_text(r'''param($launcher, $note, $stdinFile)
$before = [Console]::OutputEncoding.WebName
$j = & $launcher show p1 --json 2>$null | ConvertFrom-Json
$human = (& $launcher show p1 2>$null) -join "`n"
$env:FAKE_UV_STDIN = $stdinFile
$note | & $launcher exec -f - 2>$null
Remove-Item Env:FAKE_UV_STDIN
[Console]::Out.Write("json=$($j.notes -eq $note) human=$($human.Contains($note)) restored=$($before -eq [Console]::OutputEncoding.WebName)")
''', encoding="ascii")
    note = "".join(f"$([char]0x{ord(c):x})" for c in NOTE)
    stdin_file = fake_uv / "stdin.bin"
    result = launch([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                     f'& "{driver}" "{ROOT / "gc_profile.ps1"}" "{note}" "{stdin_file}"'])
    assert result.stdout.decode().strip() == "json=True human=True restored=True", result.stderr.decode()
    assert stdin_file.read_bytes().rstrip(b"\r\n") == NOTE.encode("utf-8")
