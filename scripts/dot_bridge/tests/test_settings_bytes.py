# SPDX-License-Identifier: 0BSD
import json
import tomllib

import pytest

from dot_bridge import client_entries, install_mcp

BOM = b"\xef\xbb\xbf"


@pytest.mark.parametrize("layout", ["section", "inline", "dotted"])
def test_repair_tokens(tmp_path, layout):
    launcher = str(tmp_path / "dot_bridge.exe")
    path = tmp_path / "config.toml"
    name = """mcp_servers . 'a.b'"""
    fields = [
        f"command = '{launcher}'",
        f"""'args' = ['--codex-home', {json.dumps(str(tmp_path))}, 'mcp', # keep
  "--tool-set", 'agents', # also keep
 ]""",
        """env = { A = '\\literal' }""",
    ]
    body = {
        "section": f"[{name}] # label\n" + "\n".join(fields),
        "inline": name + " = { " + ", ".join(fields) + " }",
        "dotted": "\n".join(name + " . " + f for f in fields),
    }[layout]
    raw = BOM + ("# intro\n" + body + " # last").replace("\n", "\r\n").encode()
    path.write_bytes(raw)
    assert client_entries.repair_codex_file(tmp_path, launcher, apply=True)[0]["action"] == "repaired"
    assert path.read_bytes() == raw.replace(b'"--tool-set",', b"").replace(b"'agents',", b"")


def test_refresh_launcher(tmp_path):
    path = tmp_path / "config.toml"
    old = str(tmp_path / "old" / "dot_bridge")
    new = str(tmp_path / "new" / "dot_bridge")
    raw = f"""[mcp_servers."dot_bridge"] # mine
command  = '{old}'  # keep
args = ["--codex-home",{json.dumps(str(tmp_path))},'mcp','--tool-set=agents']
required=true
startup_timeout_sec=30
tool_timeout_sec=300
custom.a = 0xA""".encode()
    path.write_bytes(raw)
    install_mcp.update_codex_config(tmp_path, command=new, preserve_settings=True)
    result = path.read_bytes()
    assert tomllib.loads(result.decode())["mcp_servers"]["dot_bridge"]["command"] == new
    assert raw.replace(old.encode(), new.encode()).replace(b"'--tool-set=agents'", b"") in result


def test_fallback_names_backup_and_checks_values(tmp_path, monkeypatch, capsys):
    path = tmp_path / "config.toml"
    path.write_bytes(b"[mcp_servers.dot_bridge]\nrequired = true\n")
    monkeypatch.setattr(install_mcp.Toml, "update", lambda *args: "required=1")
    out = install_mcp.update_codex_config(tmp_path, command=str(tmp_path / "dot_bridge"))
    message = capsys.readouterr().err
    assert "format" in message and "section" in message and out["backup_path"] in message
    assert tomllib.loads(path.read_bytes().decode())["mcp_servers"]["dot_bridge"]["required"] is True
    assert install_mcp._verified_splice("a=1", {"a": True}, "") == "a = true\n"


def desktop(folder, **kwargs):
    from dot_bridge.hosts import install_claude
    from dot_bridge.profiles import ProfileContext

    return install_claude(
        ProfileContext("work", folder, "test"),
        "claude-desktop",
        folder,
        "user",
        None,
        kwargs.pop("uninstall", False),
        False,
        command=str(folder / "dot_bridge.exe"),
        **kwargs,
    )


def test_insert_json(tmp_path):
    path = tmp_path / "claude_desktop_config.json"
    prefix = BOM + b'{\r\n\t"theme" : "\\u00ef",\r\n\t"mcpServers": {\r\n\t\t"x": {}'
    suffix = b"\r\n\t}\r\n}"
    path.write_bytes(prefix + suffix)
    desktop(tmp_path)
    result = path.read_bytes()
    assert result.startswith(prefix + b',\r\n\t\t"dot_bridge": {\r\n\t\t\t"type"')
    assert result.endswith(suffix)
    assert b"\n" not in result.replace(b"\r\n", b"")


@pytest.mark.parametrize("project", [False, True])
def test_saved_json(tmp_path, project):
    path = tmp_path / ".claude.json"
    launcher = str(tmp_path / "dot_bridge.exe")
    entry = {
        "command": launcher,
        "args": ["--codex-home", str(tmp_path), "mcp", "--tool-set", "agents"],
        "env": {"x": "é"},
    }
    doc = {"mcpServers": {"work": entry}}
    if project:
        doc = {"projects": {"a.b": doc}}
    raw = BOM + json.dumps(doc, indent="\t").replace("\n", "\r\n").encode()
    path.write_bytes(raw)
    client_entries.repair_claude_file(path, launcher, apply=True)
    assert path.read_bytes() == raw.replace(b'"mcp",', b'"mcp"').replace(b'"--tool-set",', b"").replace(
        b'"agents"', b""
    )


def test_update_json_launcher(tmp_path):
    path = tmp_path / "claude_desktop_config.json"
    old = str(tmp_path / "old" / "dot_bridge.exe")
    entry = {
        "args": ["--codex-home", str(tmp_path), "mcp", "--tool-set=agents"],
        "command": old,
        "type": "stdio",
        "env": {"extra": "é"},
    }
    raw = BOM + json.dumps({"mcpServers": {"dot_bridge": entry}}, separators=(",", ":")).encode()
    path.write_bytes(raw)
    desktop(tmp_path, existing_only=True)
    assert path.read_bytes() == raw.replace(
        json.dumps(old).encode(), json.dumps(str(tmp_path / "dot_bridge.exe")).encode()
    ).replace(b',"--tool-set=agents"', b"")


def link(path, target):
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip("creating symlinks requires platform support")


@pytest.mark.parametrize("json_file", [False, True])
def test_link_repair_preview_and_apply(tmp_path, json_file):
    import tomli_w
    from dot_bridge.errors import ValidationError

    path = tmp_path / (".claude.json" if json_file else "config.toml")
    target = tmp_path / "other" / "settings"
    target.parent.mkdir()
    link(path, target)
    launcher = str(tmp_path / "dot_bridge.exe")

    def repair(apply):
        if json_file:
            return client_entries.repair_claude_file(path, launcher, apply=apply)
        return client_entries.repair_codex_file(tmp_path, launcher, apply=apply)

    with pytest.raises(ValidationError, match="link"):
        repair(False)
    servers = {"work": {"command": launcher, "args": ["--codex-home", str(tmp_path), "mcp", "--tool-set=agents"]}}
    raw = BOM + (json.dumps({"mcpServers": servers}) if json_file else tomli_w.dumps({"mcp_servers": servers})).encode()
    target.write_bytes(raw)
    target.chmod(0o640)
    mode = target.stat().st_mode
    assert repair(False)[0]["action"] == "repair"
    assert target.read_bytes() == raw
    assert repair(True)[0]["action"] == "repaired"
    assert path.is_symlink() and target.stat().st_mode == mode and b"agents" not in target.read_bytes()


def test_retarget_during_backup(tmp_path, monkeypatch):
    from dot_bridge.errors import ValidationError

    path = tmp_path / "config.toml"
    first, second = tmp_path / "first", tmp_path / "second"
    first.touch()
    second.touch()
    link(path, first)
    backup = install_mcp._tracked_backup

    def swap(*args):
        result = backup(*args)
        path.unlink()
        path.symlink_to(second)
        return result

    monkeypatch.setattr(install_mcp, "_tracked_backup", swap)
    with pytest.raises(ValidationError, match="changed"):
        install_mcp.update_codex_config(tmp_path)
    assert path.is_symlink() and first.read_bytes() == second.read_bytes() == b""


def test_foreign_link(tmp_path, monkeypatch):
    from dot_bridge.errors import ValidationError

    target = tmp_path / "target"
    target.write_bytes(b"# keep")
    link(tmp_path / "config.toml", target)
    monkeypatch.setattr("dot_bridge.owner_only.owned_by_user", lambda path: False)
    with pytest.raises(ValidationError, match="owned by you"):
        install_mcp.update_codex_config(tmp_path)
    assert target.read_bytes() == b"# keep"
