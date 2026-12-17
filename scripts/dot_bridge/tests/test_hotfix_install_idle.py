# SPDX-License-Identifier: 0BSD
"""uv removes half of a tool that is in use on Windows. The installer must refuse before that."""

from pathlib import Path

TEXT = (Path(__file__).parents[1] / "install.ps1").read_text(encoding="utf-8")


def test_the_installer_checks_for_running_processes_before_it_replaces_or_removes():
    main = TEXT.split("function Assert-BridgeIdle", 1)[1].split("\n}\n", 1)[1]
    assert main.count("Assert-BridgeIdle") == 2
    for change in ("& $uv tool uninstall", "& $uv tool install --python 3.13 @flags"):
        assert "Assert-BridgeIdle" in main[: main.index(change)]


def test_the_refusal_says_what_to_close_and_that_nothing_changed():
    check = TEXT.split("function Assert-BridgeIdle", 1)[1].split("\n}\n", 1)[0]
    for word in ("Nothing changed", "gateway stop", "Codex", "Claude Code", "exit 12", "OrdinalIgnoreCase"):
        assert word in check
