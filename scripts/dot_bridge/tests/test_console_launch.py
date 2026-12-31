# SPDX-License-Identifier: 0BSD
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

from dot_bridge import user_scheduler


def test_gateway_task_uses_windowless_interpreter(monkeypatch):
    # Simulate settings selection without making pathlib construct Windows paths on Linux.
    monkeypatch.setattr(user_scheduler, "os", SimpleNamespace(name="nt", fsencode=os.fsencode, path=os.path))
    spec = user_scheduler.settings(Path("/home/user"), Path("dot_bridge.exe"))
    assert Path(user_scheduler.arguments(spec)[0]).name == "pythonw.exe"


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


def test_desktop_entry_keeps_public_install_and_client_options(tmp_path, monkeypatch):
    from dot_bridge import install_mcp

    public = str(tmp_path / "dot_bridge.exe")
    reads = []

    def installed():
        reads.append(public)
        return public

    monkeypatch.setattr(install_mcp, "launcher_command", installed)
    monkeypatch.setattr(install_mcp, "sys", SimpleNamespace(platform="win32", executable=str(tmp_path / "python.exe")))
    old_args = ["--codex-home", str(tmp_path), "mcp", "--allow-codex-credits"]
    desired = install_mcp.build_mcp_server_entry(tmp_path)
    assert reads == [public]
    assert Path(desired["command"]).name == "pythonw.exe"
    assert Path(desired["args"][1]).is_file()
    assert install_mcp.public_command(desired) == (public, old_args[:-1])
    merged = install_mcp._merge_mcp_entry({"command": public, "args": old_args}, desired)
    assert install_mcp.public_command(merged) == (public, old_args)
    assert install_mcp._bridge_arguments(merged) == (old_args, 2)
    assert install_mcp._merge_mcp_entry(merged, desired) == merged

    prior_auth = {"command": public, "args": ["--codex-home", str(tmp_path), "gateway", "token"]}
    auth = install_mcp._repinned_auth({"auth": prior_auth}, tmp_path)
    assert Path(auth["command"]).name == "pythonw.exe"
    assert install_mcp.public_command(auth) == (public, prior_auth["args"])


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
    assert options == {"creationflags": 0x08000004}
    options = {"creationflags": 0x200}
    ssh_family._command(["ssh"], options)
    assert options == {"creationflags": 0x08000204}


def test_update_repairs_only_the_owned_scheduled_action(tmp_path, monkeypatch):
    import json

    helper = tmp_path / "check.py"
    spec = {
        "python": str(tmp_path / "pythonw.exe"),
        "helper": str(helper),
        "name": "gateway",
        "home": str(tmp_path),
        "launcher": str(tmp_path / "dot_bridge.exe"),
    }
    helper.write_text("# local check\n")
    old = dict(spec, python=str(tmp_path / "python.exe"))
    receipt = tmp_path / "receipt.json"
    receipt.write_text(json.dumps(old))
    current = dict(old)
    calls = []

    def change(argv):
        calls.append(argv)
        current.update(spec)

    monkeypatch.setattr(user_scheduler, "settings", lambda *_: spec)
    monkeypatch.setattr(user_scheduler, "inspect", lambda candidate: (True, current != candidate))
    monkeypatch.setattr(user_scheduler, "run", change)
    args = tmp_path, Path(spec["launcher"])
    assert user_scheduler.upgrade_gateway_task(*args, preview=True) and not calls
    current["name"] = "foreign"
    assert not user_scheduler.upgrade_gateway_task(*args) and not calls
    current.update(old)
    assert user_scheduler.upgrade_gateway_task(*args)
    assert len(calls) == 1 and calls[0][1:3] == ["/Change", "/TN"] and "/ENABLE" not in calls[0]
    assert json.loads(receipt.read_bytes()) == spec
    assert helper.read_text() == "# local check\n"
    assert not user_scheduler.upgrade_gateway_task(*args)


def test_installer_preserves_piped_source_and_windows_arguments(tmp_path):
    import json
    import shutil
    import sys

    import pytest

    shell = shutil.which("powershell.exe") if os.name == "nt" else shutil.which("pwsh")
    if not shell:
        pytest.skip("needs PowerShell")
    installer = (Path(__file__).resolve().parents[1] / "install.ps1").read_text(encoding="utf-8")
    start = installer.index("function Invoke-BridgeProgram")
    helper = installer[start : installer.index("function Confirm-BridgeAction", start)]
    script = tmp_path / "capture.ps1"
    script.write_text(
        helper
        + "\n$program = $args[0]\n"
        + "$source = 'import json,sys; print(json.dumps(sys.argv[1:])); sys.exit(17)'\n"
        + """Invoke-BridgeProgram $program @('-IB','-','','two words','a"b','space at end\\') -InputText $source -Capture\n"""
        + "exit $LASTEXITCODE\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", script, sys.executable], capture_output=True, timeout=30
    )
    assert proc.returncode == 17
    assert json.loads(proc.stdout) == ["", "two words", 'a"b', "space at end\\"]
