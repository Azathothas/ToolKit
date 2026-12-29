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
