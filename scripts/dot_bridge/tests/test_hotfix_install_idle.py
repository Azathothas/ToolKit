# SPDX-License-Identifier: 0BSD
"""uv removes half of a tool that is in use on Windows. The installer must refuse before that."""

import json
import os
import subprocess
from pathlib import Path

import pytest

TEXT = (Path(__file__).parents[1] / "install.ps1").read_text(encoding="utf-8")


def test_uninstall_checks_running_processes_and_replacement_stages_separately():
    main = TEXT.split("function Assert-BridgeIdle", 1)[1].split("\n}\n", 1)[1]
    removal = main.split("if ($Uninstall) {", 1)[1].split("& $uv tool uninstall", 1)[0]
    assert removal.index("Stop-BridgeHelper") < removal.index("Assert-BridgeIdle")
    assert "check_handles(active / " in main
    assert "install(candidate, private_bin)" in main


def test_the_refusal_says_what_to_close_and_that_nothing_changed():
    check = TEXT.split("function Assert-BridgeIdle", 1)[1].split("\n}\n", 1)[0]
    for word in ("Nothing changed", "gateway stop", "Codex", "Claude Code", "exit 12", "OrdinalIgnoreCase"):
        assert word in check
    # Nobody renews the machines without their timer, so it is named and not ended.
    for word in ("is the lease timer", "compute ls", "compute down NAME"):
        assert word in check
    assert "Stop-Process" not in check


ROOT = r"C:\tool"
MOCKS = r"""
$script:all = @(ConvertFrom-Json 'ROWS' | ForEach-Object { $_ })
function Get-BridgeRoot { 'C:\tool' }
function Get-CimInstance { $script:all }
function Stop-Process {
    [CmdletBinding()] param($Id, [switch]$Force)
    Write-Output "ended $Id" | Out-Host
    $script:all = @($script:all | Where-Object ProcessId -ne $Id)
}
FUNCTIONS
}
Stop-BridgeHelper
Assert-BridgeIdle
'idle'
"""
HELPER = r"pythonw.exe -I -m dot_bridge.compute_spare C:\home env-1"


@pytest.mark.skipif(os.name != "nt", reason="install.ps1 is for Windows.")
@pytest.mark.parametrize(
    "commands, ended, idle",
    [
        ([], [], True),
        ([HELPER, HELPER + " --by-windows"], ["0", "1"], True),
        ([HELPER, "python.exe -I -m dot_bridge compute proxy dev.dbr"], [], False),  # It carries that login.
        (["python.exe -I -m dot_bridge.compute_maintenance"], [], False),
    ],
    ids=["nothing", "only the helper", "a login", "the lease timer"],
)
def test_the_helper_that_waits_for_a_login_stops_no_uninstall(commands, ended, idle):
    """Nobody can close it, and it lives for 10 minutes after the last login."""
    begin = TEXT.index("function Stop-BridgeHelper")
    functions = TEXT[begin : TEXT.index("\n}\n", TEXT.index("function Assert-BridgeIdle"))]
    names = ("ProcessId", "ExecutablePath", "CommandLine")
    rows = [dict(zip(names, (n, ROOT + r"\Scripts\x.exe", line), strict=True)) for n, line in enumerate(commands)]
    script = MOCKS.replace("ROWS", json.dumps(rows)).replace("FUNCTIONS", functions)
    shell = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    call = [shell, "-NoProfile", "-NonInteractive", "-Command", script]
    done = subprocess.run(call, capture_output=True, text=True, timeout=60)
    lines = done.stdout.splitlines()
    assert [line.split()[1] for line in lines if line.startswith("ended")] == ended, done.stderr
    assert (done.returncode, "idle" in lines) == ((0, True) if idle else (12, False)), done.stderr
