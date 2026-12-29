# SPDX-License-Identifier: 0BSD
import pytest

from dot_bridge import hosts, install_mcp
from dot_bridge.errors import ValidationError
from dot_bridge.profiles import ProfileContext


def install_json(home, **options):
    return hosts.install_claude(
        ProfileContext("work", home, "test"),
        "claude-desktop",
        home,
        "user",
        None,
        False,
        False,
        command=str(home / "dot_bridge.exe"),
        **options,
    )


def test_refuse_null_server(tmp_path):
    path = tmp_path / "claude_desktop_config.json"
    original = b'{"mcpServers":{"dot_bridge":null}}'
    path.write_bytes(original)
    with pytest.raises(ValidationError, match="launcher"):
        install_json(tmp_path)
    assert path.read_bytes() == original


def test_fill_empty_arguments_preserves_comments(tmp_path):
    path = tmp_path / "config.toml"
    trivia = b"\r\n # reserved for extra flags\n  "
    path.write_bytes(b"[mcp_servers.dot_bridge]\nargs = [" + trivia + b"] # end")
    install_mcp.update_codex_config(tmp_path, command="dot_bridge")
    assert trivia in path.read_bytes()


@pytest.mark.parametrize("inline", [False, True])
def test_dotted_policy_retains_layout(tmp_path, inline):
    path = tmp_path / "config.toml"
    field = b"'dot_bridge' . required=false"
    body = b"mcp_servers = { " + field + b" }" if inline else b"mcp_servers . " + field
    original = b"# keep\r\n" + body + b" # policy"
    path.write_bytes(original)
    install_mcp.update_codex_config(tmp_path, command="dot_bridge")
    result = path.read_bytes()
    assert result.startswith(b"# keep\r\n") and result.endswith(b" # policy")
    assert field in result


@pytest.mark.parametrize("toml", [True, False])
@pytest.mark.parametrize("depth", [700, 1500])
def test_deep_settings_refusal(tmp_path, toml, depth):
    path = tmp_path / ("config.toml" if toml else "claude_desktop_config.json")
    nested = b"[" * depth + b"]" * depth
    raw = b"x=" + nested if toml else b'{"x":' + nested + b"}"
    path.write_bytes(raw)
    with pytest.raises(ValidationError, match="nesting"):
        if toml:
            install_mcp.update_codex_config(tmp_path, command="dot_bridge")
        else:
            install_json(tmp_path)
    assert path.read_bytes() == raw


def test_settings_denied_names_destination(tmp_path, monkeypatch):
    from dot_bridge import fileio

    path = tmp_path / "config.toml"
    path.write_bytes(b"# original")

    def denied(*args, **kwargs):
        raise PermissionError(13, "Permission denied", "random.tmp")

    monkeypatch.setattr(fileio.tempfile, "mkstemp", denied)
    with pytest.raises(ValidationError, match=r"config.toml.*write access"):
        fileio.SettingsFile(path).write(b"# changed", b"# original")
    assert path.read_bytes() == b"# original"


def test_mode_change_before_rename(tmp_path, monkeypatch):
    import os
    from dot_bridge import fileio

    if os.name == "nt":
        pytest.skip("POSIX permissions")
    path = tmp_path / "config.toml"
    path.write_bytes(b"# original")
    path.chmod(0o640)
    replace = fileio.atomic_replace

    def restrict(*args, **kwargs):
        path.chmod(0o600)
        return replace(*args, **kwargs)

    monkeypatch.setattr(fileio, "atomic_replace", restrict)
    with pytest.raises(ValidationError, match="changed"):
        fileio.SettingsFile(path).write(b"# changed", b"# original")
    assert path.read_bytes() == b"# original"
    assert path.stat().st_mode & 0o777 == 0o600
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("number", [b"1e400", b"9007199254740993", b"-0"])
def test_refuse_lossy_cli_numbers(tmp_path, monkeypatch, number):
    import json

    path = tmp_path / ".claude.json"
    original = b'{"limit":' + number + b"}"
    path.write_bytes(original)
    monkeypatch.setattr(hosts, "find_claude_cli", lambda *_: {"path": "stub"})

    def save(command, **kwargs):
        # A JSON writer with binary64 numbers rounds integers and emits null for overflow.
        doc = json.loads(original)
        doc["limit"] = None if number == b"1e400" else int(float(doc["limit"]))
        doc["mcpServers"] = {"dot_bridge": json.loads(command[-1])}
        path.write_bytes(json.dumps(doc).encode())

    monkeypatch.setattr(hosts.subprocess, "run", save)
    with pytest.raises(ValidationError, match="number"):
        hosts.install_claude(
            ProfileContext("work", tmp_path, "test"),
            "claude-code",
            tmp_path,
            "user",
            None,
            False,
            False,
            command=str(tmp_path / "dot_bridge.exe"),
        )
    assert path.read_bytes() == original


@pytest.mark.parametrize("existing_only", [False, True])
def test_null_diagnostic(tmp_path, existing_only):
    path = tmp_path / "claude_desktop_config.json"
    path.write_bytes(b'{"mcpServers":{"dot_bridge":null}}')
    with pytest.raises(ValidationError, match="null.*Review"):
        install_json(tmp_path, existing_only=existing_only)


def test_subtable_only(tmp_path):
    path = tmp_path / "config.toml"
    original = b"# before\n[mcp_servers.dot_bridge.env] # header\nX='x' # end"
    path.write_bytes(original)
    install_mcp.update_codex_config(tmp_path, command="dot_bridge")
    result = path.read_bytes()
    start = result.index(b"[mcp_servers.dot_bridge]")
    end = result.index(b"[mcp_servers.dot_bridge.env]")
    assert result[:start] + result[end:] == original


def test_cli_install_preserves_integral_json_float(tmp_path, monkeypatch):
    import json

    path = tmp_path / ".claude.json"
    original = b'{\n "limit" : 1.00e+0\n}'
    path.write_bytes(original)
    monkeypatch.setattr(hosts, "find_claude_cli", lambda *_: {"path": "stub"})

    def write_settings(command, **kwargs):
        doc = {"limit": 1, "mcpServers": {"dot_bridge": json.loads(command[-1])}}
        path.write_text(json.dumps(doc), encoding="utf-8")

    monkeypatch.setattr(hosts.subprocess, "run", write_settings)
    result = hosts.install_claude(
        ProfileContext("work", tmp_path, "test"),
        "claude-code",
        tmp_path,
        "user",
        None,
        False,
        False,
        command=str(tmp_path / "dot_bridge.exe"),
    )
    assert result["changed"] and original[:-2] in path.read_bytes()


def test_incomplete_settings_backup_is_removed(tmp_path, monkeypatch):
    import errno

    path = tmp_path / "config.toml"
    original = b"# keep this whole file\n"
    path.write_bytes(original)

    def full(source, destination):
        destination.write(source.read(2))
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(install_mcp.shutil, "copyfileobj", full)
    with pytest.raises(OSError) as caught:
        install_mcp.update_codex_config(tmp_path, command="dot_bridge")
    assert caught.value.errno == errno.ENOSPC
    assert path.read_bytes() == original
    assert not list(tmp_path.glob("config.toml.dot_bridge-backup-*"))


@pytest.mark.parametrize(
    "kind,lock_home",
    [("json", "shared"), ("toml", "shared"), ("config.toml", "shared"), ("toml", "read_only"), ("toml", "separate")],
)
def test_linked_settings_have_one_writer(tmp_path, monkeypatch, kind, lock_home):
    import os
    from pathlib import Path
    import subprocess
    import sys

    first, second = tmp_path / "first", tmp_path / "second"
    filename = "claude_desktop_config.json" if kind == "json" else "config.toml"
    target = tmp_path / kind
    target.write_bytes(b'{"preference":42}' if kind == "json" else b"preference = 42")

    for home in (first, second):
        home.mkdir()
        try:
            (home / filename).symlink_to(target)
        except OSError:
            pytest.skip("creating symlinks requires platform support")

    # Attempt the second install between the first writer's final check and rename.
    # Try each real lock once, so the test can wait for a definite result.
    second_install = """
from pathlib import Path
import sys
from filelock import FileLock, Timeout
sys.path.insert(0, sys.argv[1])
from test_settings_review import install_json
acquire = FileLock.acquire
FileLock.acquire = lambda lock, *a, **kw: acquire(lock, timeout=0)
try:
    if sys.argv[3] == "json":
        install_json(Path(sys.argv[2]))
    else:
        from dot_bridge.install_mcp import set_profile_defaults
        set_profile_defaults(Path(sys.argv[2]), effort="high")
except Timeout:
    print("busy")
else:
    print("installed")
"""
    locks = Path.home() / ".dot_bridge/settings"
    if lock_home == "read_only":
        if os.name == "nt" or os.geteuid() == 0:
            locks.parent.mkdir(exist_ok=True)
            locks.touch()  # No lock can be created here.
        else:
            locks.mkdir(parents=True, mode=0o500)

    outcomes = []
    replace = os.replace

    def publish(source, destination):
        if Path(destination) == target:
            outcomes.append(
                subprocess.check_output(
                    [sys.executable, "-c", second_install, str(Path(__file__).parent), str(second), kind],
                    text=True,
                    env={**os.environ, "HOME": str(second), "USERPROFILE": str(second)}
                    if lock_home == "separate"
                    else None,
                    timeout=20,
                ).strip()
            )
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", publish)
    try:
        if kind == "json":
            assert install_json(first)["changed"]
        else:
            assert install_mcp.update_codex_config(first, command="dot_bridge")["changed"]
    finally:
        if lock_home == "read_only" and locks.is_dir():
            locks.chmod(0o700)
    assert outcomes == ["busy"]
    assert not list(tmp_path.glob("*.lock"))  # The folder of the target can be a repository of the user.


def test_settings_without_a_writable_home_folder(tmp_path, monkeypatch):
    from pathlib import Path

    (tmp_path / "home").write_text("no folder")
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    path = tmp_path / "settings.json"
    settings = hosts.SettingsFile(path)
    with settings.writer():
        settings.write(b"{}", None)
    assert path.read_bytes() == b"{}"


def test_install_keeps_the_link_target_it_locked(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from test_settings_bytes import link

    first, second = tmp_path / "first", tmp_path / "second"
    path = tmp_path / "claude_desktop_config.json"
    for target in (first, second):
        target.write_bytes(b"{}")
    link(path, first)
    writer = hosts.SettingsFile.writer

    @contextmanager
    def switch_profile(settings):
        with writer(settings):
            path.unlink()
            path.symlink_to(second)
            yield

    monkeypatch.setattr(hosts.SettingsFile, "writer", switch_profile)
    with pytest.raises(ValidationError, match="changed"):
        install_json(tmp_path)
    assert first.read_bytes() == second.read_bytes() == b"{}"
