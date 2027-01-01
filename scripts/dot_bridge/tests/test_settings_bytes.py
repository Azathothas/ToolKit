# SPDX-License-Identifier: 0BSD
import json
import os
import subprocess
import sys
import tomllib

import pytest

from dot_bridge import client_entries, install_mcp
from dot_bridge.fileio import SettingsFile

BOM = b"\xef\xbb\xbf"


@pytest.fixture(autouse=True)
def plain_environment(monkeypatch):
    """An installer that finds one of these passes it on in the entry, which is one line more."""
    for name in install_mcp._UV_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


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
        "env": {"x": "\u00e9"},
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
        "env": {"extra": "\u00e9"},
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


# A process says itself who owns the files that it makes: the user, or the group of the administrators.
OWNERS = """
import ctypes, json, os, pathlib, sys
from dot_bridge import copy_windows, owner_only
pointer, ref = ctypes.c_void_p, ctypes.byref
advapi = ctypes.WinDLL("advapi32")
token, me, group = pointer(), ctypes.create_string_buffer(256), ctypes.create_string_buffer(68)
assert advapi.OpenProcessToken(pointer(-1), 0x88, ref(token))  # TOKEN_QUERY | TOKEN_ADJUST_DEFAULT
assert advapi.GetTokenInformation(token, 1, me, len(me), ref(ctypes.c_ulong()))
assert advapi.CreateWellKnownSid(26, None, group, ref(ctypes.c_ulong(len(group))))
makers = {"user": ctypes.cast(me, ctypes.POINTER(pointer))[0], "group": ctypes.addressof(group)}
def become(name):
    sid = pointer(makers[name])
    return advapi.SetTokenInformation(token, 4, ref(sid), ctypes.sizeof(sid))  # TokenOwner
if not become("group"):
    sys.exit(print("null"))
home = pathlib.Path(sys.argv[1])
files = {"user": home / "user", "group": home / "group", "system": pathlib.Path(os.environ["SYSTEMROOT"], "System32", "ntdll.dll")}
for name in makers:
    assert become(name)
    files[name].write_bytes(b"")
seen = {}
for name in makers:
    assert become(name)
    for what, path in files.items():
        with path.open("rb") as held:
            seen[f"{name} sees {what}"] = [owner_only.owned_by_user(path), copy_windows.owned_by_user(held.fileno())]
print(json.dumps(seen))
"""


@pytest.mark.skipif(os.name != "nt", reason="Windows owners")
def test_the_group_of_administrators_is_the_owner_only_where_it_owns_new_files(tmp_path):
    """Windows gives the new files of the built-in Administrator to that group, so a linked settings file was refused.

    Another administrator is a member too, but owns what he makes himself. For him a file of the group is not his."""
    done = subprocess.run([sys.executable, "-c", OWNERS, tmp_path], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    if (seen := json.loads(done.stdout)) is None:
        pytest.skip("only an administrator can give a file to the group")
    assert seen == {
        "user sees user": [True, True],
        "user sees group": [False, False],
        "user sees system": [False, False],
        "group sees user": [True, True],
        "group sees group": [True, True],
        "group sees system": [False, False],
    }


@pytest.mark.skipif(os.name != "nt", reason="Windows owners")
def test_a_linked_settings_file_that_this_account_made_is_accepted(tmp_path):
    target = tmp_path / "target"
    target.write_bytes(b"# keep")
    link(tmp_path / "config.toml", target)
    assert SettingsFile(tmp_path / "config.toml").target == target.resolve()


@pytest.mark.parametrize("json_file", [False, True])
def test_generated_round_trip(tmp_path, json_file, monkeypatch):
    import random
    from dot_bridge import cli

    # Reuse the same parser for 300 independent argument lists.
    parser = cli._build_parser(json_errors=True)
    monkeypatch.setattr(cli, "_build_parser", lambda **_: parser)

    rng = random.Random(94123 if json_file else 84371)
    for case in range(300):
        home = tmp_path / str(case)
        home.mkdir()
        launcher = str(home / "dot_bridge.exe")
        nl = rng.choice(["\r\n", "\n"])
        indent = rng.choice([" ", "  ", "\t", "    "])
        bom = rng.choice([BOM, b""])
        tail = rng.choice(["", nl, nl * 2])
        if json_file:
            path = home / "claude_desktop_config.json"
            doc = {"escaped": "\u00e9\\", "nested": [case, {"k": True}]}
            if rng.randrange(3):
                doc["mcpServers"] = rng.choice([{}, {"other": {"args": ["x"]}}])
            body = json.dumps(
                doc,
                indent=rng.choice([indent, None]),
                ensure_ascii=rng.choice([True, False]),
                separators=(",", indent + ":" + indent),
            ).replace("\n", nl)
        else:
            path = home / "config.toml"
            body = nl.join(
                [
                    f"# {case}",
                    f"theme{indent}= '\u00e9' # keep",
                    rng.choice(
                        [
                            "mcp_servers = {  }",
                            "mcp_servers = { 'other' = { a = 0xF } }",
                            "[mcp_servers] # keep",
                            "[mcp_servers.'a.b']" + nl + "x = 1",
                            "mcp_servers.other.a = 4",
                            "x = '''" + nl + "[mcp_servers.dot_bridge]" + nl + "'''",
                            "# last",
                        ]
                    ),
                ]
            )
        original = bom + (body + tail).encode()
        path.write_bytes(original)
        if json_file:
            desktop(home)
        else:
            install_mcp.update_codex_config(home, command=launcher)
        installed = path.read_bytes()
        assert b'"mcp"' in installed
        path.write_bytes(installed.replace(b'"mcp"', b'"mcp","--tool-set=agents"'))
        if json_file:
            client_entries.repair_claude_file(path, launcher, apply=True)
        else:
            client_entries.repair_codex_file(home, launcher, apply=True)
        # TOML permits the comma after the last argument.
        assert path.read_bytes() in (installed, installed.replace(b'"mcp"', b'"mcp",')), case
        if json_file:
            desktop(home, uninstall=True)
        else:
            install_mcp.update_codex_config(home, uninstall=True)
        assert path.read_bytes() == original, case


def test_uninstall_keeps_format_only_edits(tmp_path):
    path = tmp_path / "claude_desktop_config.json"
    path.write_bytes(b'{"x":1}')
    desktop(tmp_path)
    path.write_bytes(BOM + path.read_bytes().replace(b'"x":1', b'"x" : 1') + b"\r\n")
    desktop(tmp_path, uninstall=True)
    assert path.read_bytes() == BOM + b'{"x" : 1}\r\n'


@pytest.mark.parametrize(
    "body",
    [
        "[mcp_servers.dot_bridge]\ncommand = 'dot_bridge'\n",
        "mcp_servers.dot_bridge.command = 'dot_bridge'\n",
        "mcp_servers.dot_bridge = { command = 'dot_bridge' }\n",
    ],
)
def test_remove_only_server(tmp_path, body):
    path = tmp_path / "config.toml"
    path.write_bytes(("# top\n" + body + "# bottom\n[other]\nx=0xF").encode())
    install_mcp.update_codex_config(tmp_path, uninstall=True)
    assert path.read_bytes() == b"# top\n# bottom\n[other]\nx=0xF"


def test_local_project_cycle(tmp_path, monkeypatch):
    from dot_bridge import hosts
    from dot_bridge.profiles import ProfileContext

    monkeypatch.chdir(tmp_path)
    path = tmp_path / ".claude.json"
    raw = b'{\r\n\t"letter": "\\u00ef"\r\n}'
    path.write_bytes(raw)

    def run(command, **kwargs):
        doc = json.loads(path.read_bytes())
        servers = doc.setdefault("projects", {}).setdefault(tmp_path.as_posix(), {}).setdefault("mcpServers", {})
        if command[2] == "add-json":
            servers["dot_bridge"] = json.loads(command[-1])
        else:
            servers.pop("dot_bridge")
        path.write_bytes(json.dumps(doc).encode())

    monkeypatch.setattr(hosts, "find_claude_cli", lambda *_: {"path": "stub"})
    monkeypatch.setattr(hosts.subprocess, "run", run)
    for uninstall in [False, True]:
        hosts.install_claude(
            ProfileContext("work", tmp_path, "test"),
            "claude-code",
            tmp_path,
            "local",
            None,
            uninstall,
            False,
            command=str(tmp_path / "dot_bridge.exe"),
        )
    assert path.read_bytes() == raw


def test_remove_inline_dotted_members(tmp_path):
    path = tmp_path / "config.toml"
    original = b"# keep\r\nmcp_servers = { other.x=0xA }"
    path.write_bytes(original.replace(b"0xA", b"0xA,dot_bridge.command='dot_bridge',dot_bridge.args=['mcp']"))
    install_mcp.update_codex_config(tmp_path, uninstall=True)
    assert path.read_bytes() == original


def test_reinstall_preserves_extra_json_fields(tmp_path):
    path = tmp_path / "claude_desktop_config.json"
    desktop(tmp_path)
    raw = path.read_bytes().replace(b'"type":', b'"extra": "\\u00ef", "type":')
    assert b'"extra"' in raw
    path.write_bytes(raw)
    desktop(tmp_path)
    assert path.read_bytes() == raw


def test_retire_generated_environment_keeps_comments(tmp_path, monkeypatch):
    for key in install_mcp._UV_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / "config.toml"
    original = b"[mcp_servers.'dot_bridge'] # entry\r\nenv_vars=['CODEX_HOME'] # obsolete\r\nrequired=false # keep"
    path.write_bytes(original)
    install_mcp.update_codex_config(tmp_path, command="dot_bridge", preserve_settings=True)
    data = path.read_bytes()
    assert data.startswith(original.split(b"\r\n")[0]) and data.endswith(b" # obsolete\r\nrequired=false # keep")
    assert "env_vars" not in tomllib.loads(data.decode())["mcp_servers"]["dot_bridge"]


def test_updater_relays_rewrite_warning(monkeypatch, capsys, tmp_path):
    from types import SimpleNamespace
    from dot_bridge import updater
    from subprocess import CompletedProcess

    install_mcp._warn_rewrite(["section"], tmp_path / "backup")
    warning = capsys.readouterr().err
    result = CompletedProcess([], 0, "{}", "unrelated diagnostic\n" + warning)
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **kw: result)
    updater.clients("python", [], "launcher", SimpleNamespace(force=False, unattended=False), apply=True)
    assert capsys.readouterr().err == warning
