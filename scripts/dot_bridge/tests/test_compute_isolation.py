"""Behavioural guard: the tools compute runs never write into the platform's dot directories.

Runs the real local Go toolchain through compute's isolation (cloud_worker/isolate.sh, used by the bake, the
manifest's version commands and R4/R5) and through the relay build script, under a temporary HOME whose
user config directory is HOME/.config. A control run without isolation proves the probe detects Go's
telemetry writes. The text guards in test_compute_config.py stay beside this test.
"""

import os
import re
import shutil
import subprocess

import pytest

from dot_bridge import cloud_worker_env as cwe

SH = shutil.which("sh") or shutil.which("bash")
pytestmark = pytest.mark.skipif(not SH, reason="needs a POSIX shell")
PLATFORM_DIRS = (".config", ".codex", ".docker")


def posix(path):
    return str(path).replace("\\", "/")


def environment(home):
    """A HOME whose user directories map to HOME/.config and HOME/.cache on Linux and on Windows alike."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("XDG_", "GO", "CODEX_", "DOCKER_", "CLAUDE"))}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        APPDATA=str(home / ".config"),
        LOCALAPPDATA=str(home / ".cache"),
        GOTOOLCHAIN="local",
        GOFLAGS="",
    )
    return env


def platform_entries(home):
    found = [p for d in PLATFORM_DIRS for p in (home / d).rglob("*")] if home.exists() else []
    found += [home / d for d in PLATFORM_DIRS if (home / d).exists()]
    return sorted(str(p) for p in found)


def require_go(home):
    go = shutil.which("go")
    if go:
        result = subprocess.run([go, "env", "GOVERSION"], capture_output=True, text=True, env=environment(home))
        if result.returncode == 0 and re.fullmatch(r"go\d+\.\d+[^\s]*", result.stdout.strip()):
            return go, result.stdout.strip()
    pytest.skip("needs the Go compiler toolchain on PATH (go env GOVERSION)")


def test_control_unisolated_go_writes_the_user_config_directory(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    go, _ = require_go(tmp_path / "version-probe")
    subprocess.run([go, "version"], env=environment(home), capture_output=True, check=True)
    if not (home / ".config").exists():
        pytest.skip("Go telemetry is off for this toolchain; the probe has nothing to detect here")
    assert any("telemetry" in p for p in platform_entries(home))


def test_isolated_go_and_version_commands_leave_platform_directories_untouched(tmp_path):
    home, base = tmp_path / "home", tmp_path / "lease" / "xdg"
    home.mkdir()
    isolate = posix(cwe.SOURCE_DIR / "isolate.sh")
    go, _ = require_go(tmp_path / "version-probe")
    for argv in ([go, "version"], [go, "env", "GOVERSION"], [go, "env", "GOCACHE"]):
        result = subprocess.run(
            [SH, isolate, posix(base), posix(argv[0]), *argv[1:]], env=environment(home), capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
    assert platform_entries(home) == []
    assert (base / "config").is_dir()  # Go's per-user state went to the isolated base instead
    if (base / "config" / "go").exists():
        assert any("telemetry" in str(p) for p in (base / "config").rglob("*"))


def test_relay_build_keeps_go_state_in_its_build_directory(tmp_path):
    home, build = tmp_path / "home", tmp_path / "build"
    home.mkdir()
    shutil.copytree(cwe.SOURCE_DIR / "relay", build)
    _, version = require_go(tmp_path / "version-probe")
    major = re.match(r"go(\d+\.\d+(?:\.\d+)?)", version)
    if not major:
        pytest.skip("unrecognised local Go version")
    mod = (build / "go.mod").read_text()
    (build / "go.mod").write_text(re.sub(r"(?m)^go .*$", "go " + major[1], mod), newline="\n")
    script = build / "build.sh"
    original = script.read_text()
    assert '"go1.27.5"' in original and "CW_GO_VERSION" not in original
    script.write_text(original.replace('"go1.27.5"', f'"{version}"'), newline="\n")
    result = subprocess.run([SH, "build.sh"], cwd=build, env=environment(home), capture_output=True, timeout=300)
    assert (build / "dbrelay").stat().st_size > 0, result.stderr
    assert platform_entries(home) == []
    assert (build / ".isolate").is_dir()


@pytest.mark.parametrize("explicit_xdg", [True, False])
@pytest.mark.parametrize("system_preference", [True, False])
def test_git_defaults_preserve_existing_xdg_preference(tmp_path, explicit_xdg, system_preference):
    home = tmp_path / "home"
    home.mkdir()
    xdg = tmp_path / "account-config" if explicit_xdg else home / ".config"
    config = xdg / "git/config"
    config.parent.mkdir(parents=True)
    config.write_bytes(b"[init]\n\tdefaultBranch = stable\n")
    before = config.read_bytes()
    source = (cwe.SOURCE_DIR / "userland.sh").read_text()
    head = source[source.index("# Every tool this setup") : source.index("# Marks the start")]
    defaults = source[source.index("git_defaults()") : source.index("compute_tools()")]
    env = {
        **environment(home),
        "XDG_CONFIG_HOME": posix(xdg),
        "CW_DIR": posix(cwe.SOURCE_DIR),
        "STATE": posix(tmp_path / "state"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    if system_preference:
        system = tmp_path / "system.config"
        system.write_text("[pull]\n    ff = false\n")
        env.pop("GIT_CONFIG_NOSYSTEM")
        env["GIT_CONFIG_SYSTEM"] = posix(system)
    if not explicit_xdg:
        env.pop("XDG_CONFIG_HOME")
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", repo], env=env, check=True)
    subprocess.run(["git", "config", "--local", "pull.ff", "false"], env=env, cwd=repo, check=True)
    subprocess.run([SH, "-ec", head + defaults + "\ngit_defaults"], env=env, cwd=repo, check=True)
    effective = subprocess.check_output(["git", "config", "--get", "pull.ff"], env=env, cwd=home, text=True)
    assert effective.strip() == ("false" if system_preference else "only")
    pref = subprocess.check_output(["git", "config", "--get", "init.defaultBranch"], env=env, cwd=home, text=True)
    assert pref.strip() == "stable" and config.read_bytes() == before


def test_inherited_go_version_cannot_open_compiler_gate(tmp_path):
    build = tmp_path / "build"
    build.mkdir()
    fake = tmp_path / "go"
    fake.write_text('#!/bin/sh\ncase "$1" in env) echo go9.9.9;; build) touch compiled;; esac\n', newline="\n")
    fake.chmod(0o755)
    env = {
        **environment(tmp_path / "home"),
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "CW_GO_VERSION": "go9.9.9",
    }
    result = subprocess.run([SH, posix(cwe.SOURCE_DIR / "relay/build.sh")], cwd=build, env=env, capture_output=True)
    assert result.returncode != 0 and not (build / "compiled").exists()


def test_two_members_share_draft_claim_but_have_independent_managed_slots(tmp_path):
    from types import SimpleNamespace

    from dot_bridge.container_lock import ContainerLock, compute_root, workspace_root

    credentials = SimpleNamespace(account_id="workspace", claims=SimpleNamespace(chatgpt_user_id="one"))
    asb = SimpleNamespace(auth=SimpleNamespace(read=lambda **kw: credentials))
    first = compute_root(tmp_path, asb)
    credentials.claims.chatgpt_user_id = "two"
    second = compute_root(tmp_path, asb)
    assert ContainerLock.compute(first).dir != ContainerLock.compute(second).dir
    assert ContainerLock.compute(first, "config").dir == ContainerLock.compute(second, "config").dir
    legacy = ContainerLock.compute(workspace_root(first))
    legacy.dir.mkdir(parents=True)
    legacy.path.touch()
    assert ContainerLock.compute(first).dir == ContainerLock.compute(second).dir == legacy.dir
    legacy.path.unlink()
    one = ContainerLock.compute(first)
    two = ContainerLock.compute(second)
    one.acquire(client="fixture", session="one", worker="one")
    two.acquire(client="fixture", session="two", worker="two")
    assert one.owns("one") and two.owns("two")
