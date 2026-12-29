# SPDX-License-Identifier: 0BSD
"""What a new user of Windows meets in the first minutes, found by a walk by hand in three shells."""

import ast
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from dot_bridge import model_cli, runtime_env
from dot_bridge.post_install import _shell_path, sign_in_step, windows_login

windows = pytest.mark.skipif(os.name != "nt", reason="Windows shells")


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
@pytest.mark.parametrize("name", ["plain", "Jane Doe", "Pat O'Neil & Co", "Jürgen Müller"])
def test_the_printed_sign_in_runs_in_every_shell(tmp_path, monkeypatch, name):
    """`& { $oldHome=...` was printed also in Command Prompt, which cannot run it."""
    user = tmp_path / name
    home, client = user / ".codex", user / "tools/codex.cmd"
    home.mkdir(parents=True)
    client.parent.mkdir()
    client.write_text("@python -c \"import os,sys; print(ascii([os.environ['CODEX_HOME'], *sys.argv[1:]]))\" %*\n")
    monkeypatch.setattr(runtime_env, "find_codex_binary", lambda **_: str(client))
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


def test_the_sign_in_step_does_not_ask_the_store_for_packages(tmp_path, monkeypatch):
    """That starts a PowerShell for two seconds, at each command of a person who is not signed in yet."""

    def asked():
        raise AssertionError("asked")

    monkeypatch.setattr(runtime_env, "_appx_install_locations", asked)
    monkeypatch.setattr(runtime_env, "_scan_hkcu_codex_packages", lambda: [])
    monkeypatch.setitem(runtime_env._VERSION_CACHE, "appx", None)
    monkeypatch.delitem(runtime_env._VERSION_CACHE, "appx")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert "post-install" in sign_in_step(tmp_path).command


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
