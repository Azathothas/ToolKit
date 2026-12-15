# SPDX-License-Identifier: 0BSD
"""Standalone Codex launches cannot inherit the Desktop Core process registration."""

import os

from dot_bridge.runtime_env import codex_child_env


def test_scope_desktop_registration_to_packaged_process(monkeypatch):
    monkeypatch.setenv("CODEX_WINDOWS_REGISTERED_CORE", "1")
    monkeypatch.setenv("CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY", "example")
    monkeypatch.setenv("CODEX_PERMISSION_PROFILE", "read-only")
    child = codex_child_env(windows=True)
    assert "CODEX_WINDOWS_REGISTERED_CORE" not in child
    assert "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY" not in child
    assert child["CODEX_PERMISSION_PROFILE"] == "read-only"
    assert os.environ["CODEX_WINDOWS_REGISTERED_CORE"] == "1"
    assert codex_child_env(windows=False)["CODEX_WINDOWS_REGISTERED_CORE"] == "1"
