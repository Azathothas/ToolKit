# SPDX-License-Identifier: 0BSD
"""What a new user of Windows meets in the first minutes, found by a walk by hand in three shells."""

import ast
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from dot_bridge import install_mcp, model_cli, post_install, runtime_env
from dot_bridge.post_install import _shell_path, sign_in_step, windows_login

windows = pytest.mark.skipif(os.name != "nt", reason="Windows shells")


@pytest.fixture(autouse=True, params=[None, "MINGW64"])
def above(request, monkeypatch):
    """A Git Bash somewhere above hands down its variable, for example through an editor. It says nothing about the
    shell in which the person types."""
    if request.param:
        monkeypatch.setenv("MSYSTEM", request.param)
    else:
        monkeypatch.delenv("MSYSTEM", raising=False)


def shells(line, folder):
    """The same line, as a person types it into each shell."""
    script = folder / "typed.cmd"
    script.write_text(f"@chcp 65001 >nul\n@{line}\n", encoding="utf8")
    yield "cmd", ["cmd.exe", "/d", "/c", str(script)]
    for name in ("powershell.exe", "pwsh.exe"):
        if shutil.which(name):
            yield name, [name, "-NoProfile", "-NonInteractive", "-Command", line]
    bash = os.path.join(os.environ.get("ProgramFiles", ""), "Git", "bin", "bash.exe")
    if os.path.isfile(bash):
        yield "bash", [bash, "-c", line]


@windows
@pytest.mark.parametrize("name", ["plain", "Jane Doe", "Pat O'Neil & Co", "T\u00fcr \u00d6ffnung"])
def test_the_printed_sign_in_runs_in_every_shell(tmp_path, monkeypatch, name):
    """`& { $oldHome=...` was printed also in Command Prompt, which cannot run it."""
    user = tmp_path / name
    home, client = user / ".codex", user / "tools/codex.cmd"
    home.mkdir(parents=True)
    client.parent.mkdir()
    client.write_text("@python -c \"import os,sys; print(ascii([os.environ['CODEX_HOME'], *sys.argv[1:]]))\" %*\n")
    monkeypatch.setattr(runtime_env, "find_codex_binary", lambda: str(client))
    monkeypatch.setattr(model_cli, "_windows_profile", lambda _: None)
    monkeypatch.setattr(model_cli, "_own_codex", lambda: str(client))
    lines = {sign_in_step(home).command, model_cli.login_command(home)}
    for line in lines:
        for shell, argv in shells(line, tmp_path):
            done = subprocess.run(argv, capture_output=True, timeout=60)
            assert ascii([str(home), "login"]) in done.stdout.decode("utf8", "replace"), (shell, line, done)
    done = subprocess.run(sign_in_step(home).argv, capture_output=True, timeout=60)
    assert ascii([str(home), "login"]) in done.stdout.decode("utf8", "replace")


@windows
@pytest.mark.parametrize("name", ["plain", "Jane Doe", "Pat O'Neil & Co"])
def test_a_printed_path_is_one_word_in_every_shell(tmp_path, name):
    path = tmp_path / name / ".codex"
    for shell, argv in shells(f'python -c "import sys; print(ascii(sys.argv[1:]))" {_shell_path(path)}', tmp_path):
        if shell == "powershell.exe":
            continue  # It drops the quotes of the Python code itself.
        done = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        assert ascii([str(path)]) in done.stdout, (shell, done)


@windows
def test_a_path_with_a_dollar_keeps_the_way_of_powershell(tmp_path):
    line = windows_login(tmp_path / "a$b", tmp_path / "codex.exe")
    assert line.startswith("& { $oldHome") and "a$b'" in line and _shell_path(tmp_path / "a$b").startswith("'")


@pytest.mark.parametrize(
    ("packages", "readable", "asks"),
    [
        ([], True, False),
        ([], False, True),
        ([((1,), "1", None)], True, True),
        ([((1,), "1", Path("here"))], True, False),
    ],
)
def test_the_store_is_asked_only_when_the_registry_cannot_tell(monkeypatch, packages, readable, asks):
    """That starts a PowerShell for two seconds. Every command of a person who is not signed in paid them."""
    asked = []
    monkeypatch.setattr(runtime_env, "_appx_install_locations", lambda: asked.append(1) or [Path("there")])
    monkeypatch.setattr(runtime_env, "_scan_hkcu_codex_packages", lambda: packages)
    monkeypatch.setattr(runtime_env, "_package_repository_readable", lambda: readable)
    monkeypatch.setattr(runtime_env, "_VERSION_CACHE", {})
    roots = runtime_env.codex_package_roots()
    assert bool(asked) == asks and roots == ([Path("there")] if asks else [Path("here")] if packages else [])


@windows
def test_the_registry_names_the_packages_of_this_user():
    import winreg

    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
        if winreg.QueryValueEx(key, "InstallationType")[0] == "Server Core":
            pytest.skip("a Windows without a desktop keeps no app packages")
    assert runtime_env._package_repository_readable()


def test_no_message_has_typographic_signs():
    """Windows PowerShell 5.1 reads a pipe with the code page of the console, and shows three wrong signs for each."""
    found = []
    for path in sorted(Path(runtime_env.__file__).parent.glob("*.py")):
        if path.name in ("reference.py", "docs.py", "doc_audit.py", "doc_examples.py"):
            continue  # They make the README.
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                found += [f"{path.name}:{node.lineno}" for _ in re.findall("[\u2013-\u201d]", node.value)]
    assert not [place for place in found if not place.startswith("registry.py")], found


@pytest.mark.parametrize("own", [True, False])
def test_the_uninstall_names_the_large_file_that_stays(tmp_path, monkeypatch, capsys, own):
    """Nearly 400 MB stayed in a hidden folder, and nothing said so."""
    client, home = tmp_path / "codex.exe", tmp_path / "home"
    home.mkdir()
    if own:
        client.write_bytes(b"x")
    monkeypatch.setattr(post_install, "private_codex", lambda: client)
    options = dict(yes=False, dry_run=False, uninstall=True)
    assert post_install.post_install(home, **options) == 0
    assert (f"stays for other profiles: {client}" in capsys.readouterr().out) == own


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_uninstall_names_every_client_that_still_needs_the_program(tmp_path, monkeypatch, capsys, dry_run):
    """The model provider stayed, its token command was the removed program, and every chat of the client failed."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(post_install, "private_codex", lambda: tmp_path / "none")
    home, claude = tmp_path / ".codex", tmp_path / ".claude.json"
    (tmp_path / ".claude").mkdir()
    home.mkdir()
    launcher = install_mcp.launcher_command()
    entry = {"command": launcher, "args": ["--codex-home", str(home), "mcp"]}
    other = {"command": launcher, "args": ["--codex-home", str(tmp_path / "other"), "mcp"]}
    claude.write_text(json.dumps({"mcpServers": {"dot_bridge": entry, "mine": entry, "of another home": other}}))
    install_mcp.update_codex_config(home, bootstrap=True)
    install_mcp.update_codex_provider_config(home, set_default=True)
    assert post_install.post_install(home, yes=False, dry_run=dry_run, uninstall=True) == 0
    said = capsys.readouterr().out.partition("end what still needs it:\n")[2]
    assert len(said.splitlines()) == 3 and "install-provider --uninstall`" in said and "another home" not in said
    assert "install-mcp --target claude-code --uninstall`" in said and "The client entry mine in" in said
    install_mcp.update_codex_provider_config(home, uninstall=True)
    claude.unlink()
    assert post_install.post_install(home, yes=False, dry_run=dry_run, uninstall=True) == 0
    assert "still needs it" not in capsys.readouterr().out
    assert "dot_bridge" not in (home / "config.toml").read_text() or dry_run
