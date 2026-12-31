# SPDX-License-Identifier: 0BSD
"""The allocator reads its settings before the gateway interpreter starts."""

import os
from unittest.mock import patch

import pytest

from dot_bridge import gateway_restart


@pytest.mark.parametrize(
    "platform,explicit,expected", [("linux", None, "2"), ("linux", "6", "6"), ("win32", None, None)]
)
@pytest.mark.parametrize("managed,replacing", [(False, False), (True, False), (False, True), (True, True)])
def test_gateway_generation_allocator(monkeypatch, platform, explicit, expected, managed, replacing):
    monkeypatch.delenv("MALLOC_ARENA_MAX", raising=False)
    if explicit is not None:
        monkeypatch.setenv("MALLOC_ARENA_MAX", explicit)
    if managed:
        monkeypatch.setenv("DOT_BRIDGE_MANAGED_INSTANCE", "instance")
    monkeypatch.setattr(gateway_restart.sys, "platform", platform)
    with (
        patch.object(gateway_restart, "_python", return_value="python"),
        patch.object(gateway_restart.subprocess, "Popen", side_effect=OSError("launch intercepted")) as launch,
    ):
        with pytest.raises(OSError, match="launch intercepted"):
            gateway_restart.Generation(["serve"], object() if replacing else None)
    env = launch.call_args.kwargs.get("env") or os.environ
    assert env.get("MALLOC_ARENA_MAX") == expected
    assert os.environ.get("MALLOC_ARENA_MAX") == explicit


@pytest.mark.parametrize("attached", [False, True])
def test_gateway_worker_keeps_the_console_for_inherited_output(monkeypatch, attached):
    import ctypes
    from types import SimpleNamespace
    from dot_bridge import windows_console

    flags = 0x08000000
    monkeypatch.setitem(windows_console.BACKGROUND, "creationflags", flags)
    kernel = SimpleNamespace(GetConsoleCP=lambda: 65001 if attached else 0)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    with patch.object(gateway_restart.subprocess, "Popen", side_effect=OSError("intercepted")) as launch:
        with pytest.raises(OSError, match="intercepted"):
            gateway_restart.Generation(["serve"], None)
    assert launch.call_args.kwargs.get("creationflags", 0) == (0 if attached else flags)
    assert launch.call_args.kwargs.get("stdout") is None and launch.call_args.kwargs.get("stderr") is None
