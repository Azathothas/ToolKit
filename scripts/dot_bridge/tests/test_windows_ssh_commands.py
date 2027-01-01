# SPDX-License-Identifier: 0BSD
"""The native client and Git's sh must start the same helper with the same arguments."""

import os
import subprocess
from pathlib import PureWindowsPath
from types import SimpleNamespace


from dot_bridge import compute_session as session, install_mcp


class Home(PureWindowsPath):
    def resolve(self):
        return self


def test_openssh_starts_known_hosts_from_a_percent_path(tmp_path, monkeypatch):
    import json
    import venv

    # The proxy only exchanges banners. This is enough for the client to ask KnownHostsCommand
    # which host key algorithms to offer, before it needs a server or any credentials.
    script = tmp_path / "argv standin.py"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "Path(sys.argv[-2] + '.json').write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        "if sys.argv[-2] == 'proxy':\n"
        "    print('SSH-2.0-standin\\r', flush=True)\n"
        "    sys.stdin.buffer.readline()\n"
        "    sys.stdin.buffer.read(1)\n"
    )
    worker = "env-" + "1" * 32
    profile = Home("\\\\server\\share\\space %n & $HOME's [\u00e9t\u00e9]")
    tools = tmp_path / "tools %n & [$] d'\u00e9t\u00e9"
    venv.EnvBuilder().create(tools)
    program = tools / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    base = [program.as_posix(), "-I", script.as_posix(), "--codex-home", profile.as_posix()]
    ssh = os.environ.get("DOT_BRIDGE_TEST_SSH") or session.compute_keys.binary("ssh")
    monkeypatch.setattr(session, "os", SimpleNamespace(name="nt", path=os.path))
    monkeypatch.setattr(session, "installed_argv", lambda _: base)
    config = session.ssh_config(profile, host="box", worker=worker)
    commands = [line for line in config.splitlines() if "Command " in line]
    saved = tmp_path / "ssh_config"
    saved.write_text(
        "\n".join(
            [
                "Host box.dbr",
                "    HostName 127.0.0.1",
                "    UserKnownHostsFile none",
                "    GlobalKnownHostsFile none",
                "    IdentityFile none",
                "    IdentityAgent none",
                *commands,
                "",
            ]
        ),
        encoding="utf-8",
    )
    env = session.compute_keys.own_pipes()
    done = subprocess.run(
        [ssh, "-F", str(saved), "box.dbr"], input=b"", capture_output=True, timeout=15, cwd=tmp_path, env=env
    )
    receipt = tmp_path / "known-host.json"
    assert receipt.exists(), done.stderr
    assert json.loads(receipt.read_text(encoding="utf-8")) == [*base[3:], "compute", "known-host", "box.dbr"]


def test_normal_rewrite_replaces_legacy_commands_only(tmp_path, monkeypatch):
    from dot_bridge import compute_ssh_profiles as profiles

    home = Home(r"C:\profile folder")
    program = r"C:\old tools\bridge.exe"
    before = b"Host personal\r\n    User local\r\n"
    after = b"Host other\n    Port 22"
    path = tmp_path / "config"
    old = f'{profiles.BEGIN.decode()}\nHost box.dbr\n    ProxyCommand "{program}" --codex-home "{home}" compute proxy %n\n{profiles.END.decode()}\n'
    original = before + old.encode() + after
    path.write_bytes(original)

    monkeypatch.setattr(session, "os", SimpleNamespace(name="nt", path=os.path))
    monkeypatch.setattr(install_mcp, "CHECKOUT", False)
    monkeypatch.setattr(install_mcp, "launcher_command", lambda: program)
    monkeypatch.setattr(os.path, "isfile", lambda p: True)
    block = session.ssh_config(home, host="box", worker="env-" + "1" * 32)
    assert path.read_bytes() == original
    new = f"{profiles.BEGIN.decode()}\n{block}{profiles.END.decode()}\n"
    profiles.update(path, new)
    assert path.read_bytes() == before + new.encode() + after
    assert b'"C:/old tools/bridge.exe"' in path.read_bytes()


def test_doctor_reports_git_ssh_profile_path_limit_only_on_windows(monkeypatch):
    from dot_bridge import doctor

    for platform in ("win32", "linux"):
        monkeypatch.setattr(doctor, "sys", SimpleNamespace(platform=platform))
        for path in ("plain", "space name", "cash$", "a&b"):
            advice = doctor.ssh_path_advisory(path)
            if platform == "win32" and path in ("cash$", "a&b"):
                assert "Windows OpenSSH" in advice and "Git" in advice
            else:
                assert advice is None
