# SPDX-License-Identifier: 0BSD
"""remote-mcp reaches a machine on another SSH port, from a separate configuration, and that answers slowly."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

from dot_bridge import remote_mcp
from dot_bridge.cli import main
from dot_bridge.errors import ValidationError


@pytest.fixture(autouse=True)
def free(monkeypatch):
    monkeypatch.setattr(remote_mcp, "_port_free", lambda _: True)


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "ssh config"
    path.write_text("Host box\n  HostName 127.0.0.1\n  Port 8022\n  ClearAllForwardings yes\n  ConnectTimeout 5\n")
    return path


def relay_argv(monkeypatch, tmp_path, arguments):
    """Run the generated relay up to its first ssh command."""

    class Started(Exception):
        pass

    async def start(*argv, **_):
        raise Started(argv)

    monkeypatch.setattr(sys, "argv", ["relay.py", *arguments])
    monkeypatch.setattr(remote_mcp, "__file__", str(tmp_path / "relay.py"))
    monkeypatch.setattr("ssl.SSLContext.load_cert_chain", lambda *_: None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    with pytest.raises(Started) as started:
        remote_mcp._relay()
    return list(started.value.args[0])


def effective(argv):
    """The settings that the real ssh takes from these arguments."""
    ssh = shutil.which("ssh")
    if not ssh:
        pytest.skip("OpenSSH is not installed")
    out = subprocess.run([ssh, "-G", *argv[1:]], capture_output=True, text=True, timeout=20, check=True).stdout
    return dict(line.split(" ", 1) for line in out.splitlines() if " " in line)


def test_relay_keeps_its_forward_and_waits_for_a_slow_machine(monkeypatch, tmp_path, config):
    argv = relay_argv(monkeypatch, tmp_path, ["box", "18444", *remote_mcp._ssh_arguments(str(config), None, [])])
    settings = effective(argv)
    assert settings["port"] == "8022" and settings["hostname"] == "127.0.0.1"
    assert settings["clearallforwardings"] == "no" and settings["exitonforwardfailure"] == "yes"
    assert "remoteforward" in settings
    assert settings["connecttimeout"] == "60"


def test_relay_of_an_earlier_plan_form_still_starts(monkeypatch, tmp_path):
    argv = relay_argv(monkeypatch, tmp_path, ["box", "18444"])
    assert argv[:2] == ["ssh", "-N"] and argv[-1] == "box"
    assert "ConnectTimeout=60" in argv and "ClearAllForwardings=no" in argv


@pytest.mark.parametrize("value", ["~/.ssh/k y", '"~/.ssh/k y"', "~/.ssh/ky"])
def test_key_path_with_a_space_reaches_ssh(monkeypatch, tmp_path, value):
    options = remote_mcp._ssh_arguments(None, None, [f"identityfile={value}"])
    settings = effective(relay_argv(monkeypatch, tmp_path, ["box", "18444", *options]))
    assert settings["identityfile"] == value.strip('"')


def test_every_step_of_the_plan_uses_the_options(tmp_path, config, capsys, monkeypatch):
    flags = ["--ssh-config", str(config), "--ssh-option", "identitiesonly=yes", "--connect-timeout", "120"]
    args = ["--codex-home", str(tmp_path), "remote-mcp", "me@box:2222", "--port", "18444", *flags, "--json"]
    assert main(args) == 0
    plan = json.loads(capsys.readouterr().out)
    words = f"-o ConnectTimeout=120 -F {remote_mcp._quote(str(config))} -o Port=2222 -o IdentitiesOnly=yes"
    steps = plan["transfer"].split("&&\n")
    assert len(steps) == 5 and all(words in step for step in [*steps, plan["tunnel"]])
    assert "me@box:.dot-bridge-remote-" in plan["transfer"]
    for flag in ("me@box:2222", "--ssh-config", "--ssh-option", "--connect-timeout 120"):
        assert flag in plan["prepare"]
    assert "--default-plane worker " in plan["serve"]


def test_machines_behind_one_name_do_not_share_a_token(tmp_path, config):
    def token(target, **options):
        serve = remote_mcp.plan(tmp_path, target, 18444, prepare=False, **options)["serve"]
        return re.search(r"remote-mcp-18444-(\w+)\.token", serve)[1]

    assert len({token("box"), token("box:22"), token("box:23"), token("box", ssh_config=str(config))}) == 4
    assert token("box:23") == token("box", ssh_port=23) == token("box:23", connect_timeout=9)


@pytest.mark.parametrize(
    "option",
    [
        "ProxyCommand=calc",
        "proxycommand = calc",
        "LocalCommand=calc",
        "PermitLocalCommand=yes",
        "KnownHostsCommand=calc",
        "PKCS11Provider=evil.dll",
        "SecurityKeyProvider=evil.dll",
        "Include=other",
        "ClearAllForwardings=yes",
        "RemoteForward=1 a:1",
        "HostName=x;calc",
        "HostName=-oProxyCommand=calc",
        "User=a`calc`",
        "ProxyJump=a$(calc)",
        "ProxyJump=-oProxyCommand=calc",
        "Port=22\nProxyCommand calc",
        "Port",
        "Port=",
        "=22",
    ],
)
def test_options_cannot_start_a_local_program(tmp_path, option):
    with pytest.raises(ValidationError):
        remote_mcp.plan(tmp_path, "box", 18444, prepare=False, ssh_options=[option])


@pytest.mark.parametrize(
    "target,options",
    [
        ("box:0", {}),
        ("box:70000", {}),
        ("box:22", {"ssh_port": 23}),
        ("-oProxyCommand=calc", {}),
        ("box;calc", {}),
        ("box", {"ssh_config": "missing"}),
        ("box", {"connect_timeout": 0}),
    ],
)
def test_invalid_machine(tmp_path, target, options):
    with pytest.raises(ValidationError):
        remote_mcp.plan(tmp_path, target, 18444, prepare=False, **options)


SHELL = shutil.which("pwsh") if os.name == "nt" else shutil.which("sh")


@pytest.mark.skipif(not SHELL, reason="needs the shell of the plan")
@pytest.mark.parametrize("failures", [0, 1, 2])
def test_transfer_repeats_only_the_first_connection(tmp_path, failures):
    transfer = remote_mcp.plan(tmp_path, "box", 18444, prepare=False)["transfer"].replace("sleep 5", "sleep 0")
    fake, log = tmp_path / "fake.py", tmp_path / "calls"
    fake.write_text(
        "import pathlib, sys\n"
        f"log = pathlib.Path({str(log)!r})\n"
        "seen = log.read_text().splitlines() if log.exists() else []\n"
        "log.write_text('\\n'.join([*seen, sys.argv[1] + ' ' + sys.argv[-1][:4]]))\n"
        f"raise SystemExit(255 if len(seen) < {failures} else 0)\n"
    )
    program = " ".join(remote_mcp._quote(str(path)) for path in (sys.executable, fake))
    program = ("& " if os.name == "nt" else "") + program
    script = re.sub("(?m)^(ssh|scp) ", lambda found: f"{program} {found[0]}", transfer)
    command = [SHELL, "-NoProfile", "-Command", script] if os.name == "nt" else [SHELL, "-c", script]
    subprocess.run(command, capture_output=True, timeout=60)
    calls = [line.split()[0] for line in log.read_text().splitlines()]
    assert calls == (["ssh", "ssh"] if failures == 2 else ["ssh", "ssh", "scp", "scp", "scp"])


@pytest.mark.parametrize("prepare", [False, True])
def test_terminal_plan_keeps_setup_in_a_file(tmp_path, capsys, prepare):
    args = ["--codex-home", str(tmp_path), "remote-mcp", "box", "--port", "18444"]
    assert main(args + (["--prepare"] if prepare else [])) == 0
    out = capsys.readouterr().out
    assert len(out) < 3000
    script = next(tmp_path.rglob("setup.sh"))
    assert str(script) in out and "_install_remote(" in script.read_text()
    assert list(tmp_path.rglob("*.token")) or not prepare


def test_windows_host_generates_powershell_and_preserves_local_paths(tmp_path, monkeypatch, capsys):
    import base64

    home = tmp_path / "a b'$d"
    home.mkdir()
    config = home / "ssh config"
    config.touch()
    args = ["--codex-home", str(home), "remote-mcp", "box:2222", "--windows-host", "--ssh-config", str(config)]
    assert main(args) == 0
    assert "--windows-host" in capsys.readouterr().out
    connect = next(home.rglob("connect.ps1")).read_text()
    assert "a b''$d" in connect and "Port=2222" in connect
    command = re.search(r"-EncodedCommand ([A-Za-z0-9+/=]+)", connect)[1]
    decoded = base64.b64decode(command).decode("utf-16le")
    assert "Set-Acl" in decoded and "ReparsePoint" in decoded
    setup = next(home.rglob("setup.ps1")).read_text()
    assert "$env:CODEX_HOME" in setup and "$env:DOT_BRIDGE_HTTP_TOKEN" in setup
    shell = shutil.which("pwsh")
    if shell:
        # Parse each script and capture the arguments passed to SSH by the generated connect script.
        for path in home.rglob("*.ps1"):
            check = "$e=$null; [void][Management.Automation.Language.Parser]::ParseFile($args[0],[ref]$null,[ref]$e); if($e){exit 1}"
            subprocess.run(
                [shell, "-NoProfile", "-Command", "& { " + check + " } " + remote_mcp._ps_quote(str(path))], check=True
            )
        capture = (
            "function ssh { [Console]::Write((ConvertTo-Json -Compress -InputObject $args)); throw 'captured' }; "
            "try { & "
            + remote_mcp._ps_quote(str(next(home.rglob("connect.ps1"))))
            + " } catch { if ($_.Exception.Message -ne 'captured') { throw } }; exit 0"
        )
        native = json.loads(subprocess.check_output([shell, "-NoProfile", "-Command", capture]))
        assert native[:5] == ["-F", str(config), "-o", "Port=2222", "box"]
        assert native[-2:] == ["-EncodedCommand", command]


def test_prepare_can_repeat_with_its_verified_gateway_on_the_port(tmp_path, monkeypatch):
    plan = remote_mcp.plan(tmp_path, "box", 18444, prepare=True)
    monkeypatch.setattr(remote_mcp, "_port_free", lambda port: False)
    token = next(tmp_path.rglob("*.token")).read_text()
    monkeypatch.setattr(remote_mcp, "_probe", lambda port, key, instance: key == token)
    assert remote_mcp.plan(tmp_path, "box", 18444, prepare=True)["serve"] == plan["serve"]
    with pytest.raises(ValidationError):
        remote_mcp.plan(tmp_path, "other", 18444, prepare=True)


def test_same_profile_path_on_two_computers_has_separate_remote_homes(tmp_path, monkeypatch):
    from dot_bridge import machine_link

    destinations = []
    for computer in ("first", "second"):
        monkeypatch.setattr(machine_link, "_computer", lambda: computer)
        plan = remote_mcp.plan(tmp_path, "box", 18444, prepare=False, script_files=True)
        destinations.append(plan["activate"].split("/")[1])
    assert destinations[0] != destinations[1]


@pytest.mark.skipif(os.name != "posix", reason="uses a local executable stand-in")
@pytest.mark.parametrize("windows", [False, True])
def test_generated_gateway_script_preserves_model_and_home_arguments(tmp_path, monkeypatch, windows):
    from dot_bridge import model_health

    shell = shutil.which("pwsh" if windows else "sh")
    if not shell:
        pytest.skip("needs the shell of the plan")
    home = tmp_path / "-profile with a 'quote'\nand a space"
    home.mkdir()
    capture = tmp_path / "capture"
    capture.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    capture.chmod(0o700)
    model = "catalog model"
    monkeypatch.setattr(model_health, "selected_default", lambda *_: model)
    monkeypatch.setattr(remote_mcp, "launcher_command", lambda: str(capture))
    remote_mcp.plan(home, "test", 18444, prepare=False, script_files=True, windows_host=windows)
    script = next(home.rglob("serve.ps1" if windows else "serve.sh"))
    argv = json.loads(subprocess.check_output([shell, *(["-NoProfile", "-File"] if windows else []), str(script)]))
    assert argv[argv.index("--codex-home") + 1] == str(home)
    assert argv[argv.index("--default-model") + 1] == model


@pytest.mark.skipif(os.name != "posix", reason="needs a POSIX login shell")
def test_failed_setup_cannot_start_the_client_in_a_previous_home(tmp_path):
    from pathlib import Path

    plan = remote_mcp.plan(tmp_path, "test", 18444, prepare=True, script_files=True)
    command = remote_mcp.instructions(plan).split("start Codex.\n")[-1]
    target = tmp_path / plan["activate"].split(" ", 1)[1]
    target.parent.mkdir()
    shutil.copyfile(Path(plan["setup_file"]), target)
    # Login from a previous installation. The new home's staged credentials are missing.
    shell = "codex() { touch launched; }\n" + command
    subprocess.run(["sh", "-c", shell], cwd=tmp_path, env=dict(os.environ, HOME=str(tmp_path)), capture_output=True)
    assert not (tmp_path / "launched").exists()


@pytest.mark.parametrize("windows_host", [False, True])
def test_prepared_transfer_survives_replacing_the_package(tmp_path, monkeypatch, windows_host):
    source = tmp_path / "installed" / "SKILL.md"
    source.parent.mkdir()
    content = remote_mcp.SKILL_PATH.read_bytes()
    source.write_bytes(content)
    monkeypatch.setattr(remote_mcp, "SKILL_PATH", source)
    first = remote_mcp.plan(tmp_path, "box", 18444, prepare=True, windows_host=windows_host)
    source.write_bytes(content + b"\nUpdated\n")
    second = remote_mcp.plan(tmp_path, "box", 18444, prepare=True, windows_host=windows_host)
    for plan, wanted in [(first, content), (second, source.read_bytes())]:
        copies = [p for p in (tmp_path / ".dot_bridge").rglob("*") if p.is_file() and str(p) in plan["transfer"]]
        assert any(p.read_bytes() == wanted for p in copies)
