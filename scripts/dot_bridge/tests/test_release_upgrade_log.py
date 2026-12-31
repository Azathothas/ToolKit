# SPDX-License-Identifier: 0BSD
"""A failed rehearsal file prints its tail without changing the summary returned to the runner."""

import shutil
import subprocess
from pathlib import Path

import pytest

SHELL = shutil.which("pwsh") or shutil.which("powershell")
RUNNER = Path(__file__).resolve().parents[1] / "tools/Test-ReleaseUpgrade.ps1"


@pytest.mark.skipif(not SHELL, reason="requires PowerShell")
@pytest.mark.parametrize("code", [0, 1], ids=["unexpected-skip", "failed-test"])
def test_red_file_prints_last_thirty_lines(tmp_path, code):
    probe = tmp_path / "probe.ps1"
    probe.write_text(
        """
param($runner, [int]$code)
$ErrorActionPreference = 'Stop'
$work = $project = $PSScriptRoot
$python = 'Write-TestLog'
function Write-TestLog {
    foreach ($n in 1..35) { "output $n" }
    Set-Content (Join-Path $work 'probe.xml') '<testsuite><testcase><skipped /></testcase></testsuite>'
    $global:LASTEXITCODE = $code
}
$ast = [Management.Automation.Language.Parser]::ParseFile($runner, [ref]$null, [ref]$null)
$function = $ast.Find({param($node) $node.Name -eq 'Invoke-RehearsalFile'}, $true)
. ([scriptblock]::Create($function.Extent.Text))
$result = Invoke-RehearsalFile 'probe' 'example.py' 1
if ($result -isnot [string] -or $result -notlike 'BAD*') { exit 1 }
""",
        encoding="ascii",
    )
    result = subprocess.run(
        [SHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", probe, RUNNER, str(code)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert result.stdout.splitlines() == [f"output {n}" for n in range(6, 36)]
