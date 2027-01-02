# SPDX-License-Identifier: 0BSD
"""Use an offline build and a new interpreter with no project imports or editable install."""

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest

from dot_bridge import distribution, install_mcp, post_install, runtime_env
from dot_bridge.build_info import source_commit
from dot_bridge.errors import ValidationError

ROOT = Path(__file__).resolve().parents[1]
# The autouse profile fixture replaces HOME. Keep uv's existing offline cache on POSIX.
BUILD_HOME = Path.home()


def test_public_command_uses_uv_receipt_even_without_bin_on_path(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.setattr(install_mcp, "CHECKOUT", {})
    name = "dot_bridge.exe" if os.name == "nt" else "dot_bridge"
    public = tmp_path / "user bin" / name
    receipt = tmp_path / "uv-receipt.toml"
    receipt.write_text(f"[[tool.entrypoints]]\ninstall-path = {json.dumps(str(public))}\n")
    assert Path(install_mcp.launcher_command()) == public
    assert install_mcp.project_root() == public.parent
    assert install_mcp.managed_auth(tmp_path)["command"] == str(public)


def test_git_source_exposes_only_revision(monkeypatch):
    direct = {"url": "https://example.org/ToolKit", "vcs_info": {"requested_revision": "bridge-test"}}
    monkeypatch.setattr(distribution, "CHECKOUT", {})
    monkeypatch.setattr(distribution.DIST, "read_text", lambda _: json.dumps(direct))
    assert distribution.version_info()["source"] == "bridge-test"


def test_wheel_without_checkout(tmp_path):
    env = dict(os.environ, UV_OFFLINE="1", PYTHONNOUSERSITE="1")
    if os.name == "posix":
        env.setdefault("UV_CACHE_DIR", str(Path(env.get("XDG_CACHE_HOME") or BUILD_HOME / ".cache") / "uv"))
    for name in ("PYTHONPATH", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTHONHOME"):
        env.pop(name, None)
    env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if str(ROOT) not in p)

    def run(*args):
        result = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, encoding="utf-8", timeout=90)
        assert result.returncode == 0, result.stderr
        return result.stdout

    run("uv", "build", str(ROOT), "--out-dir", str(tmp_path), "--python", sys.executable)
    (wheel,) = tmp_path.glob("*.whl")
    vm = Path("dot_bridge/guest_kit/vm")
    source = ROOT / "src" / vm
    files = [f for f in source.rglob("*") if f.is_file()]
    assert {
        "setup.bash",
        "IMAGE-CONTRACT.md",
        "kit.pin",
        "alt.pin",
        "pin.sh",
        "settings.sh",
        "passt-dot-bridge-guest.patch",
    } <= {f.name for f in files}
    (sdist,) = tmp_path.glob("*.tar.gz")
    with zipfile.ZipFile(wheel) as archive, tarfile.open(sdist) as tar:
        keeper = "dot_bridge/data/cloud_worker/keeper/"
        assert [name for name in archive.namelist() if name.startswith(keeper)] == [keeper + "keeper.sha256"]
        (metadata,) = (name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
        needs = [line for line in archive.read(metadata).decode().splitlines() if "cryptography" in line]
        assert not needs  # Only the sealing of a keeper needs it, and no installation can use that yet.
        cert = "dot_bridge/guest_kit/isrg-root-x1.crt"
        assert archive.read(cert) == (ROOT / "src" / cert).read_bytes()
        for file in files:
            member = (vm / file.relative_to(source)).as_posix()
            expected = file.read_bytes()
            assert archive.read(member) == expected
            assert tar.extractfile(f"{sdist.name.removesuffix('.tar.gz')}/src/{member}").read() == expected
    venv = tmp_path / "clean env"
    run("uv", "venv", "--python", sys.executable, venv)
    windows = os.name == "nt"
    scripts = venv / ("Scripts" if windows else "bin")
    python = scripts / ("python.exe" if windows else "python")
    bridge = scripts / ("dot_bridge.exe" if windows else "dot_bridge")
    run("uv", "pip", "install", "--python", python, wheel)
    paths = json.loads(
        run(
            python,
            "-I",
            "-c",
            """
import json, sys
from pathlib import Path
from dot_bridge import agent_spec, cloud_worker_env, compute_checkpoint_guest, distribution, hosts
assert hosts.SKILL == agent_spec.SKILL_PATH
assert agent_spec.main([]) == 0
assert cloud_worker_env.build_spec()
payload = distribution.resource("guest_kit/checkpoint.py")
assert payload.is_relative_to(sys.prefix)
assert payload.read_bytes() == Path(compute_checkpoint_guest.__file__).read_bytes()
print(json.dumps([sys.path, str(hosts.SKILL), str(distribution.resource("cg_profile.ps1"))]))
""",
        ).splitlines()[-1]
    )
    imports, skill, profile = paths
    assert all(not Path(path).is_relative_to(ROOT) for path in imports)
    assert Path(skill).is_relative_to(venv) and Path(profile).is_relative_to(venv)
    assert Path(skill).read_bytes() == (ROOT.parents[1] / "skills/dot-bridge/SKILL.md").read_bytes()
    assert Path(profile).read_bytes() == (ROOT.parent / "cg_profile/cg_profile.ps1").read_bytes()
    version = json.loads(run(bridge, "version", "--json"))
    assert version["install"] == "tool" and Path(version["source"]) == wheel
    # The wheel comes from an sdist, so the commit went through both builds.
    assert version.get("commit") == source_commit(ROOT, version["version"])
    home = tmp_path / "profile"
    home.mkdir()

    def command(*args):
        return json.loads(run(bridge, "--codex-home", home, *args, "--json"))

    assert Path(command("install-mcp", "--dry-run")["results"][0]["entry"]["command"]) == bridge
    claude = ["install-mcp", "--target", "claude-desktop", "--claude-desktop-dir", str(tmp_path)]
    for changed in (True, False):
        row = command(*claude)["results"][0]
        assert row["changed"] == changed and Path(row["entry"]["command"]) == bridge
    assert command(*claude, "--uninstall")["results"][0]["changed"]
    remote = command("remote-mcp", "example.org")
    assert str(bridge) in remote["serve"] and skill in remote["transfer"]
    old = tmp_path / "old checkout"
    config = home / "config.toml"
    config.write_text(
        f"[mcp_servers.dot_bridge]\ncommand = {json.dumps(install_mcp.launcher_command(root=old))}\n"
        f'cwd = {json.dumps(str(old))}\nargs = ["mcp", "--tool-set", "full"]\nrequired = false\n'
    )
    original = config.read_bytes()
    doctor = subprocess.run(
        [bridge, "--codex-home", home, "doctor", "--json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert doctor.returncode == 1
    assert any("different install" in item for item in json.loads(doctor.stdout)["advisories"])
    assert any("Switching MCP" in note for note in command("setup-profile", "--dry-run")["notices"])
    assert config.read_bytes() == original
    assert command("setup-profile")["changed"]
    entry = tomllib.loads(config.read_text())["mcp_servers"]["dot_bridge"]
    assert Path(entry["command"]) == bridge and Path(entry["cwd"]) == scripts
    assert "full" in entry["args"] and not entry["required"]
    assert command("setup-profile")["status"] == "no change"
    assert len(list(home.glob("config.toml.dot_bridge-backup-*"))) == 1
    skill_path = home / "skills/dot-bridge/SKILL.md"
    original = skill_path.read_bytes()
    skill_path.write_bytes(original + b"edited")
    detach = [bridge, "--codex-home", home, "post-install", "--uninstall"]
    for options in (["--dry-run"], []):
        proc = subprocess.run([*detach, *options], env=env, cwd=tmp_path, capture_output=True, timeout=30)
        assert proc.returncode == 6
        assert skill_path.read_bytes() == original + b"edited"
        assert tomllib.loads(config.read_text())["mcp_servers"]["dot_bridge"] == entry
    skill_path.write_bytes(original)
    run(*detach)
    run(*detach)
    assert not skill_path.exists()


def test_k01_crossed_uv_roots(tmp_path):
    env = dict(
        os.environ,
        UV_OFFLINE="1",
        CODEX_HOME=str(tmp_path / "home"),
        UV_TOOL_DIR=str(tmp_path / "tools"),
        UV_TOOL_BIN_DIR=str(tmp_path / "bin A"),
    )
    if os.name == "posix":
        env.setdefault("UV_CACHE_DIR", str(Path(env.get("XDG_CACHE_HOME") or BUILD_HOME / ".cache") / "uv"))
    for name in ("PYTHONPATH", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTHONHOME"):
        env.pop(name, None)
    options = dict(cwd=tmp_path, env=env, capture_output=True, timeout=90)
    subprocess.run(["uv", "tool", "install", "--python", sys.executable, ROOT], check=True, **options)
    env.update(LOCALAPPDATA=str(tmp_path / "local"), APPDATA=str(tmp_path / "roaming"))
    windows = os.name == "nt"
    if windows:
        uninstall = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            ROOT / "install.ps1",
            "-Uninstall",
            "-Yes",
        ]
        dry = ["-DryRun"]
    else:
        uninstall = ["sh", ROOT / "install.sh", "--uninstall", "--yes"]
        dry = ["--dry-run"]
    source = tmp_path / "bin A"
    foreign = tmp_path / "bin B"
    shutil.copytree(source, foreign)
    env["UV_TOOL_BIN_DIR"] = str(foreign)
    assert subprocess.run([*uninstall, *dry], **options).returncode != 0
    assert subprocess.run(uninstall, **options).returncode != 0
    env["UV_TOOL_BIN_DIR"] = str(source)
    bridge = source / ("dot_bridge.exe" if windows else "dot_bridge")
    assert bridge.exists()
    home = Path(env["CODEX_HOME"])
    home.mkdir()
    subprocess.run([bridge, "--codex-home", home, "setup-profile"], check=True, **options)
    config = home / "config.toml"
    original = config.read_bytes()
    hint = home / "AGENTS.md"
    content = hint.read_bytes()
    hint.write_bytes(content.replace(b"Use dot-bridge", b"Edited dot-bridge"))
    assert hint.read_bytes() != content
    assert subprocess.run(uninstall, **options).returncode == 6
    assert config.read_bytes() == original and bridge.exists()
    hint.write_bytes(content)
    subprocess.run([*uninstall, *dry], check=True, **options)
    subprocess.run(uninstall, check=True, **options)
    assert not bridge.exists()


def test_bootstrap_preserves_unrelated_server(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('[mcp_servers.dot_bridge]\ncommand = "unrelated"\nargs = ["mcp"]\n')
    before = config.read_bytes()
    for remove in (False, True):
        with pytest.raises(ValidationError, match="Another command"):
            post_install.post_install(tmp_path, yes=True, dry_run=False, uninstall=remove)
    assert config.read_bytes() == before


def test_codex_upgrade_requires_consent_and_verified_bytes(tmp_path, monkeypatch):
    target = tmp_path / "old-cli"
    target.write_bytes(b"previous")
    monkeypatch.setattr(
        runtime_env, "codex_candidates", lambda *a, **kw: [runtime_env.CodexCandidate(str(target), "path")]
    )
    monkeypatch.setattr(post_install, "private_codex", lambda: target)
    monkeypatch.setattr(
        runtime_env, "codex_binary_version", lambda path: "0.1.0" if Path(path) == target else pytest.fail()
    )
    terminal = io.StringIO("n\n")
    monkeypatch.setattr(terminal, "isatty", lambda: True)
    monkeypatch.setattr(sys, "stdin", terminal)
    with pytest.raises(ValidationError, match="declined"):
        post_install.post_install(tmp_path, yes=False, dry_run=False, uninstall=False)
    monkeypatch.setattr(post_install.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(post_install.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(b"damaged"))
    with pytest.raises(ValidationError, match="checksum"):
        post_install.post_install(tmp_path, yes=True, dry_run=False, uninstall=False)
    assert target.read_bytes() == b"previous"
    assert not (tmp_path / "config.toml").exists()


def test_detach_rejects_another_installation(tmp_path):
    old = install_mcp.launcher_command(root=tmp_path / "old")
    install_mcp.update_codex_config(tmp_path, command=old, default_effort="high")
    config = tmp_path / "config.toml"
    original = config.read_bytes()
    with pytest.raises(ValidationError, match="another installation"):
        post_install.post_install(tmp_path, yes=True, dry_run=False, uninstall=True)
    assert config.read_bytes() == original
    migrated = install_mcp.update_codex_config(tmp_path, bootstrap=True)
    assert migrated["entry"]["args"][-2:] == ["--default-effort", "high"]
    assert not install_mcp.update_codex_config(tmp_path, bootstrap=True)["changed"]


def test_compute_release_install_tag():
    from dot_bridge import __version__

    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf8")
    assert __version__ == "0.2.6"
    assert f"@dot-bridge-v{__version__}" in readme
