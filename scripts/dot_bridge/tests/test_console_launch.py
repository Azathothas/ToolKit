# SPDX-License-Identifier: 0BSD
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest


def test_console_options_keep_the_users_terminal(monkeypatch):
    from dot_bridge import windows_console

    monkeypatch.setattr(windows_console, "BACKGROUND", {"creationflags": 0x08000000})
    import ctypes

    for attached in (0, 65001):
        monkeypatch.setattr(
            ctypes, "windll", SimpleNamespace(kernel32=SimpleNamespace(GetConsoleCP=lambda: attached)), raising=False
        )
        assert windows_console.terminal_options() == ({} if attached else {"creationflags": 0x08000000})


def test_native_background_options():
    from dot_bridge.windows_console import BACKGROUND

    expected = {"creationflags": subprocess.CREATE_NO_WINDOW} if hasattr(subprocess, "CREATE_NO_WINDOW") else {}
    assert BACKGROUND == expected


def test_ssh_creation_keeps_job_flags_and_terminal(monkeypatch):
    from dot_bridge import ssh_family, windows_console

    monkeypatch.setattr(ssh_family, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(windows_console, "terminal_options", lambda: {})
    options = {}
    assert ssh_family._command(["ssh"], options) == ["ssh"]
    assert options == {"creationflags": 4}
    monkeypatch.setattr(windows_console, "terminal_options", lambda: {"creationflags": 0x08000000})
    options = {}
    ssh_family._command(["ssh"], options)
    # A hidden program gets our input and output by name (shared_streams). Only Windows has hidden programs.
    named = windows_console.shared_streams() if windows_console.NO_WINDOW else {}
    assert options == {"creationflags": 0x08000004, **named}
    options = {"creationflags": 0x200}
    ssh_family._command(["ssh"], options)
    assert options == {"creationflags": 0x08000204, **named}


def test_windows_entry_uses_the_public_launcher(tmp_path, monkeypatch):
    from dot_bridge import install_mcp

    public = str(tmp_path / "dot_bridge.exe")
    monkeypatch.setattr(install_mcp, "launcher_command", lambda: public)
    monkeypatch.setattr(
        install_mcp, "sys", SimpleNamespace(platform="win32", executable=str(tmp_path / "python.exe")), raising=False
    )
    desired = install_mcp.build_mcp_server_entry(tmp_path)
    assert desired["command"] == public
    assert desired["args"] == ["--codex-home", str(tmp_path), "mcp"]


def test_refused_ssh_job_closes_suspended_child_and_pipes(monkeypatch):
    from unittest.mock import MagicMock, Mock

    import pytest
    from dot_bridge import exec_wrapper, ssh_family

    child = MagicMock()
    child.poll.return_value = 1
    spawn = Mock(return_value=child)
    monkeypatch.setattr(ssh_family, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ssh_family, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(exec_wrapper, "_Win32JobGuard", lambda: SimpleNamespace(_handle=0, close=lambda: None))
    with pytest.raises(OSError, match="Cannot own the SSH process tree"):
        with ssh_family.open_ssh(["ssh"], launch=SimpleNamespace(Popen=spawn)):
            pytest.fail("entered a refused job")
    child.kill.assert_called_once_with()
    child.wait.assert_called()
    child._handle.Close.assert_called_once_with()
    for stream in (child.stdin, child.stdout, child.stderr):
        stream.close.assert_called_once_with()


@pytest.mark.skipif(os.name != "nt", reason="Windows decides who gets the pipes.")
@pytest.mark.parametrize("start", ["claude", "exec_wrapper", "ssh_family"])
def test_a_program_that_speaks_for_us_gets_our_pipes_without_a_console(start):
    """A desktop app has no console. The base interpreter is started, because the one of an environment is only a
    starter, and its child gets a console again."""
    echo = "import sys; print('heard', sys.stdin.readline().strip())"
    python = sys._base_executable
    code = {
        "claude": "subprocess.run(argv, **takeover_options()).returncode",
        "exec_wrapper": "exec_wrapper.passthrough_exec(argv[0], argv[1:], dict(os.environ))",
        "ssh_family": "ssh_family.run(argv).returncode",
    }[start]
    code = f"""if True:
        import os, subprocess, sys
        from dot_bridge import exec_wrapper, ssh_family
        from dot_bridge.windows_console import takeover_options
        argv = {[python, "-c", echo]!r}
        sys.exit({code})
    """
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(path for path in sys.path if path))
    options = dict(capture_output=True, text=True, timeout=60, env=env, creationflags=subprocess.DETACHED_PROCESS)
    done = subprocess.run([python, "-c", code], input="word\n", **options)
    assert (done.returncode, done.stdout.strip()) == (0, "heard word"), done.stderr
