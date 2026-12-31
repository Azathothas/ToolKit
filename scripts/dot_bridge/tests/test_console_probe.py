# SPDX-License-Identifier: 0BSD
import importlib.util
import os
from pathlib import Path

import pytest

path = Path(__file__).resolve().parents[1] / "tools/windows_console_probe.py"
spec = importlib.util.spec_from_file_location("windows_console_probe", path)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class Desktop:
    def __init__(self):
        self.shown = set()
        self.windows = {(1, 1, "ConsoleWindowClass")}

    def interactive(self):
        return True

    def visible(self):
        return set(self.windows)

    def pump(self):
        pass


@pytest.mark.parametrize("cls", sorted(probe.CLASSES))
def test_observer_reports_a_brief_window_even_after_it_has_closed(cls):
    desktop = Desktop()

    def start():
        desktop.shown.add((2, os.getpid(), cls))

    assert probe.observe(start, desktop, seconds=0) == "BAD " + cls


def test_unrelated_existing_console_is_allowed_and_broker_window_requires_review():
    desktop = Desktop()
    assert probe.observe(lambda: None, desktop, seconds=0) == "ok"
    assert probe.observe(lambda: desktop.windows.add((3, 0, "ConsoleWindowClass")), desktop, seconds=0).startswith(
        "BAD"
    )


def test_failed_command_never_passes_or_discloses_its_output():
    def fail():
        raise RuntimeError("private command data")

    assert probe.observe(fail, Desktop(), seconds=0) == "BAD RuntimeError"
    assert probe.SECONDS == 60


@pytest.mark.skipif(os.name != "nt", reason="Windows OpenSSH and console host")
def test_ssh_proxy_command_opens_no_console(tmp_path, record_property):
    import json
    import subprocess
    import sys

    from dot_bridge import ssh_family
    from dot_bridge.windows_console import BACKGROUND

    # The ssh of Git can stand first in PATH. It gives the command to a shell, which drops each backslash.
    ssh = Path(os.environ["SystemRoot"], "System32/OpenSSH/ssh.exe")
    if not ssh.is_file():
        pytest.skip("Windows OpenSSH client is not installed")
    script = tmp_path / "proxy.py"
    receipt = tmp_path / "console.json"
    script.write_text(
        "import ctypes, json, sys\n"
        "from pathlib import Path\n"
        "k, u = ctypes.windll.kernel32, ctypes.windll.user32\n"
        "k.GetConsoleWindow.restype = ctypes.c_void_p\n"
        "u.IsWindowVisible.argtypes = [ctypes.c_void_p]\n"
        "pids = (ctypes.c_ulong * 64)()\n"
        "count = k.GetConsoleProcessList(pids, len(pids))\n"
        "Path(sys.argv[1]).write_text(json.dumps([bool(u.IsWindowVisible(k.GetConsoleWindow())), list(pids[:count])]))\n"
    )
    command = subprocess.list2cmdline([sys.executable, "-I", str(script), str(receipt)]).replace("%", "%%")
    args = [str(ssh), "-F", "none", "-o", "BatchMode=yes", "-o", "ProxyCommand=" + command, "localhost"]
    desktop = probe.Windows()
    try:
        if not desktop.interactive():
            pytest.skip("Session without an interactive desktop")

        def run():
            with ssh_family.open_ssh(args, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **BACKGROUND) as child:
                child.wait(timeout=20)
                visible, clients = json.loads(receipt.read_bytes())
                assert not visible
                record_property("proxy_shares_ssh_console", child.pid in clients)

        assert probe.observe(run, desktop, seconds=1) == "ok"
    finally:
        desktop.close()


def test_noninteractive_session_cannot_pass_a_desktop_case(monkeypatch):
    desktop = Desktop()
    monkeypatch.setattr(desktop, "interactive", lambda: False)
    assert probe.observe(lambda: pytest.fail("started on a service desktop"), desktop, seconds=0).startswith("BAD")
