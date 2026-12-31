# SPDX-License-Identifier: 0BSD
"""uv removes half of a tool that is in use on Windows. The installer must refuse before that."""

from pathlib import Path

TEXT = (Path(__file__).parents[1] / "install.ps1").read_text(encoding="utf-8")


def test_uninstall_checks_running_processes_and_replacement_stages_separately():
    main = TEXT.split("function Assert-BridgeIdle", 1)[1].split("\n}\n", 1)[1]
    removal = main.split("if ($Uninstall) {", 1)[1].split("Invoke-BridgeProgram $uv @('tool','uninstall'", 1)[0]
    assert "Assert-BridgeIdle" in removal
    assert "check_handles(active / " in main
    assert "install(candidate, private_bin)" in main


def test_the_refusal_says_what_to_close_and_that_nothing_changed():
    check = TEXT.split("function Assert-BridgeIdle", 1)[1].split("\n}\n", 1)[0]
    for word in ("Nothing changed", "gateway stop", "Codex", "Claude Code", "exit 12", "OrdinalIgnoreCase"):
        assert word in check
    # Nobody renews the machines without their timer, so it is named and not ended.
    for word in ("is the lease timer", "compute list", "compute down NAME"):
        assert word in check
    assert "Stop-Process" not in check
