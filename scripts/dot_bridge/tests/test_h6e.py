"""0.1.15: the installer's embedded helper must reach Python intact under Windows PowerShell 5.1.

Windows PowerShell 5.1 pipes text to native commands with a byte-order mark by default, so the
first upgrade from 0.1.13 failed with a SyntaxError before changing anything. The test runs the
installer's own pipe block under powershell.exe, with exec replaced by a hash of the received source.
"""

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WINDOWS_POWERSHELL = shutil.which("powershell.exe") if os.name == "nt" else None


def _pipe_block(installer_text):
    lines = installer_text.replace("\r\n", "\n").split("\n")
    start = next(i for i, line in enumerate(lines) if line.lstrip().startswith("# Windows PowerShell 5.1 pipes"))
    end = next(
        i for i in range(start, len(lines)) if lines[i].lstrip().startswith("Invoke-BridgeProgram $externalPython")
    )
    block = lines[start : end + 1]
    pipe = block[-2]
    assert pipe.count("exec(STANDALONE_SOURCE)") == 1, pipe
    # No quote characters: Windows PowerShell 5.1 mangles them in native arguments.
    probe = (
        "import hashlib; "
        "print(hashlib.sha256(str().join(STANDALONE_SOURCE.split(chr(13))).strip().encode()).hexdigest())"
    )
    block[-2] = pipe.replace("exec(STANDALONE_SOURCE)", probe)
    helper = installer_text.split("function Invoke-BridgeProgram", 1)[1].split("function Confirm-BridgeAction", 1)[0]
    return "function Invoke-BridgeProgram" + helper + "\n".join(block)


def _run_under_windows_powershell(block, tmp_path, preset=""):
    script = tmp_path / "pipe_probe.ps1"
    header = "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            preset,
            f"$externalPython = '{sys.executable}'",
            "$uv = 'uv'; $toolDir = 'tools'; $bin = 'bin'; $InstallSource = 'source'",
        ]
    )
    script.write_bytes((header + "\n" + block + "\n").replace("\n", "\r\n").encode("ascii"))
    done = subprocess.run(
        [WINDOWS_POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    return done.returncode, done.stdout.strip(), done.stderr.strip()


# A profile or a UTF-8 console makes Windows PowerShell 5.1 prefix the piped text with a byte-order mark.
PRESETS = ["", "$OutputEncoding = [System.Text.Encoding]::UTF8"]


@pytest.mark.skipif(WINDOWS_POWERSHELL is None, reason="needs Windows PowerShell 5.1")
@pytest.mark.parametrize("preset", PRESETS, ids=["default", "utf8-with-bom"])
def test_embedded_helper_reaches_python_intact_under_windows_powershell(tmp_path, preset):
    installer = (ROOT / "install.ps1").read_text(encoding="utf-8")
    source = (ROOT / "src/dot_bridge/upgrade_install.py").read_text(encoding="utf-8")
    expected = hashlib.sha256(source.replace("\r", "").strip().encode()).hexdigest()
    code, out, err = _run_under_windows_powershell(_pipe_block(installer), tmp_path, preset)
    assert code == 0, (out, err)
    assert out.splitlines()[-1] == expected, (out, err)


def test_installer_sets_bomless_pipe_encoding_before_the_helper():
    installer = (ROOT / "install.ps1").read_text(encoding="utf-8")
    block = _pipe_block(installer)
    assert "$OutputEncoding = New-Object System.Text.UTF8Encoding $false" in block
    assert "decode(''utf-8-sig'')" in installer
