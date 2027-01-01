# SPDX-License-Identifier: 0BSD
"""Every saved client entry that starts this command starts again after an update, whatever its name and home."""

import json
import subprocess
import sys
import tomllib

import pytest
import tomli_w

from dot_bridge import cli, client_entries, hosts, install_mcp, update_clients
from dot_bridge.profiles import ProfileContext

NAMES = ("dot_bridge", "dot_bridge_second", "dot_bridge_third", "work")


@pytest.fixture
def accounts(isolated_env, monkeypatch):
    """Four homes and one launcher, as a user with four accounts has them."""
    monkeypatch.setattr(install_mcp, "installed_command", install_mcp.installed_command)
    monkeypatch.setattr(hosts, "find_claude_cli", lambda *_: None)
    launcher = isolated_env / "bin/dot_bridge.exe"
    launcher.parent.mkdir()
    launcher.touch(mode=0o755)
    homes = {name: isolated_env / "homes" / name for name in NAMES}
    for home in homes.values():
        home.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(homes["dot_bridge"]))
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(isolated_env / "profiles.json"))
    monkeypatch.setattr(install_mcp, "launcher_command", lambda **_: str(launcher))
    return launcher, homes


def saved(launcher, homes, release):
    """0.1.20 wrote the default tool set into each entry. 0.2.0 repaired only the entry with its own name."""
    out = {}
    for name, home in homes.items():
        args = ["--codex-home", str(home), "mcp", "--tool-set", "agents"]
        if release == "0.2.0" and name == "dot_bridge":
            args = args[:3]
        if name == "work":
            args += ["--default-effort", "high", "--allow-codex-credits"]
        out[name] = {"type": "stdio", "command": str(launcher), "args": args, "env": {"KEEP": name}}
    return out


def write(path, entries, **more):
    other = {"command": "another", "args": ["--tool-set", "agents"]}
    path.write_text(json.dumps({"theme": "dark", "mcpServers": {**entries, "foreign": other}, **more}, indent=2))
    return other


def check(path, entries, other):
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["theme"] == "dark" and doc["mcpServers"]["foreign"] == other
    assert set(doc["mcpServers"]) == {*entries, "foreign"}
    for name, entry in entries.items():
        kept = [a for a in entry["args"] if a not in ("--tool-set", "agents")]
        assert doc["mcpServers"][name] == {**entry, "args": kept}


@pytest.mark.parametrize("release", ["0.1.20", "0.2.0"])
def test_update_repairs_every_entry_and_previews_it(accounts, isolated_env, release):
    launcher, homes = accounts
    path = isolated_env / ".claude.json"
    entries = saved(launcher, homes, release)
    other = write(path, entries)
    before = path.read_bytes()
    managed = [str(homes["dot_bridge"])]  # The other homes are known only from their entries.
    row = update_clients.repair(managed, str(launcher), False, False, False)[str(isolated_env / ".claude")]
    assert path.read_bytes() == before
    assert {r["name"]: r["action"] for r in row["other_entries"]} == dict.fromkeys(NAMES[1:], "repair")
    assert {r["codex_home"] for r in row["other_entries"]} == {str(homes[n]) for n in NAMES[1:]}
    row = update_clients.repair(managed, str(launcher), True, False, False)[str(isolated_env / ".claude")]
    assert {r["action"] for r in row["other_entries"]} == {"repaired"}
    check(path, entries, other)
    again = update_clients.repair(managed, str(launcher), True, False, False)[str(isolated_env / ".claude")]
    assert not again["mcp_changed"] and {r["action"] for r in again["other_entries"]} == {"none"}


def test_the_repair_of_a_broken_client_file_stays_at_the_chosen_release(accounts, isolated_env):
    launcher, homes = accounts
    (isolated_env / ".claude.json").write_text("{")
    tag = "dot-bridge-v0.2.4"
    row = update_clients.repair([str(homes["dot_bridge"])], str(launcher), False, False, True, to=tag)
    assert row[str(isolated_env / ".claude")]["repair"].replace("'", "").endswith(f"update --to {tag} --unattended")

def test_the_update_program_of_020_repairs_them_too(accounts, isolated_env):
    """Its update calls this function of the new release and knows nothing of other entries."""
    launcher, homes = accounts
    path = isolated_env / ".claude.json"
    entries = saved(launcher, homes, "0.2.0")
    other = write(path, entries)
    ctx = ProfileContext("home", homes["dot_bridge"], "update")

    def install(dry_run):
        call = dict(existing_only=True, command=str(launcher))
        return hosts.install_claude(ctx, "claude-code", isolated_env / ".claude", "user", None, False, dry_run, **call)

    assert install(True)["changed"] and install(False)["changed"]
    check(path, entries, other)
    assert not install(True)["changed"]


def test_a_file_without_the_entry_of_this_home(accounts, isolated_env):
    launcher, homes = accounts
    path = isolated_env / ".claude.json"
    entries = saved(launcher, homes, "0.1.20")
    project = {"/work": {"mcpServers": {"local": entries.pop("dot_bridge")}, "history": [1]}}
    other = write(path, entries, projects=project)
    update_clients.repair([str(homes["dot_bridge"])], str(launcher), True, False, False)
    check(path, entries, other)
    saved_project = json.loads(path.read_text(encoding="utf-8"))["projects"]["/work"]
    assert saved_project["history"] == [1] and "--tool-set" not in saved_project["mcpServers"]["local"]["args"]


@pytest.mark.parametrize("command", ["post-install", "install-mcp", "claude"])
def test_setup_commands_repair_every_known_file(accounts, isolated_env, monkeypatch, capsys, command):
    from dot_bridge import post_install

    launcher, homes = accounts
    monkeypatch.setattr(post_install, "plan_codex", lambda yes: dict(action="keep", error=None, confirm=False))
    monkeypatch.setattr(post_install, "_apply_codex", lambda *a, **kw: launcher)
    monkeypatch.setattr(post_install, "_check_sign_in", lambda *a: 0)
    monkeypatch.setattr(post_install, "_offer_cloud_update", lambda *a, **kw: 0)
    entries = saved(launcher, homes, "0.1.20")
    path = isolated_env / ".claude.json"
    other = write(path, entries)
    config = homes["dot_bridge"] / "config.toml"
    text = '# mine\nmodel = "x"\n\n' + tomli_w.dumps({"mcp_servers": {"work": entries["work"]}})
    config.write_text(text, encoding="utf-8")
    argv = ["post-install"] if command == "post-install" else ["install-mcp"]
    if command == "claude":
        argv += ["--target", "claude-code"]
    argv = ["--codex-home", str(homes["dot_bridge"]), "--json", *argv]
    before = path.read_bytes()
    cli.main([*argv, "--dry-run"])
    preview = capsys.readouterr().out
    assert path.read_bytes() == before and config.read_text(encoding="utf-8") == text
    assert all(name in preview for name in NAMES[1:]) and '"repair"' in preview
    cli.main(argv)
    json.loads(capsys.readouterr().out)
    if command == "claude":  # An explicit install writes its own entry anew, here with the launcher of the checkout.
        entries["dot_bridge"] = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["dot_bridge"]
    check(path, entries, other)
    done = config.read_text(encoding="utf-8")
    assert done.startswith("# mine\n") and tomllib.loads(done)["model"] == "x"
    args = entries["work"]["args"]
    assert tomllib.loads(done)["mcp_servers"]["work"] == {**entries["work"], "args": [*args[:3], *args[5:]]}


def test_entries_that_stay_are_named_with_the_reason(accounts, isolated_env):
    launcher, homes = accounts
    elsewhere = isolated_env / "elsewhere/dot_bridge.exe"
    elsewhere.parent.mkdir()
    elsewhere.touch()
    home = ["--codex-home", str(homes["work"])]
    entries = {
        "future": {"command": str(launcher), "args": [*home, "mcp", "--tool-set", "agents", "--future-option"]},
        "command": {"command": str(launcher), "args": [*home, "version"]},
        "gone": {"command": str(isolated_env / "gone/dot_bridge.exe"), "args": [*home, "mcp", "--tool-set", "agents"]},
        "neighbor": {"command": str(elsewhere), "args": [*home, "mcp", "--tool-set", "agents"]},
        "homeless": {"command": str(launcher), "args": ["--codex-home", str(isolated_env / "none"), "mcp"]},
        "good": {"command": str(launcher), "args": [*home, "mcp", "--tool-set=full"]},
    }
    path = isolated_env / ".claude.json"
    write(path, entries)
    before = path.read_bytes()
    found = client_entries.repair_known([], str(launcher), apply=True)
    assert path.read_bytes() == before
    rows = {row["name"]: row for row in found[str(path)]}
    assert set(rows) == set(entries) and {row["action"] for row in rows.values()} == {"none"}
    assert "--future-option" in rows["future"]["problem"] and "version" in rows["command"]["problem"]
    assert "does not exist" in rows["gone"]["problem"] and "does not exist" in rows["homeless"]["problem"]
    assert rows["neighbor"]["skipped"] == "other_installation" and rows["good"]["problem"] is None
    lines = client_entries.advice(found)
    assert len(lines) == 4 and all(str(path) in line for line in lines)


def test_doctor_names_an_entry_with_an_old_word(accounts, isolated_env, capsys):
    launcher, homes = accounts
    entries = saved(launcher, homes, "0.2.0")
    write(isolated_env / ".claude.json", entries)
    cli.main(["--codex-home", str(homes["dot_bridge"]), "--json", "doctor", "--local-only"])
    notes = [n for n in json.loads(capsys.readouterr().out)["advisories"] if n and "It still starts." in n]
    assert len(notes) == 3 and all("dot_bridge update" in n and "--tool-set workers" in n for n in notes)


def test_inline_credentials_are_never_copied_into_a_backup(accounts):
    launcher, homes = accounts
    home = homes["work"]
    entry = saved(launcher, homes, "0.1.20")["work"]
    config = home / "config.toml"
    config.write_text(tomli_w.dumps({"api_key": "x", "mcp_servers": {"work": entry}}), encoding="utf-8")
    before = sorted(p.name for p in home.iterdir()), config.read_bytes()
    (row,) = client_entries.repair_codex_file(home, str(launcher), apply=True)
    assert row["action"] == "none" and "credentials" in row["problem"]
    (note,) = client_entries.advice({str(config): [row]})
    assert "still starts" in note and "by hand" in note
    assert (sorted(p.name for p in home.iterdir()), config.read_bytes()) == before


def test_the_saved_entry_and_the_repaired_one_answer(accounts):
    _, homes = accounts
    words = ["--codex-home", str(homes["work"]), "mcp", "--tool-set", "agents"]
    entry = {"command": sys.executable, "args": ["-P", "-m", "dot_bridge", *words]}
    row, new = client_entries.examine(entry, sys.executable)
    assert row["action"] == "repair"
    hello = json.dumps({"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}) + "\n"

    def start(found):
        argv = [found["command"], *found["args"]]
        return subprocess.run(argv, input=hello, capture_output=True, text=True, encoding="utf-8", timeout=60)

    for found in (entry, new):
        assert json.loads(start(found).stdout)["result"]["serverInfo"]


def test_doctor_keeps_json_valid_for_a_help_entry(accounts, isolated_env, capsys):
    launcher, homes = accounts
    write(isolated_env / ".claude.json", {"manual": {"command": str(launcher), "args": ["mcp", "--help"]}})
    cli.main(["--codex-home", str(homes["work"]), "--json", "doctor", "--local-only"])
    notes = json.loads(capsys.readouterr().out)["advisories"]
    assert any("manual" in note and "does not start" in note for note in notes if note)


@pytest.mark.parametrize("client", ["toml", "json"])
def test_install_preserves_linked_client_file(accounts, isolated_env, client):
    launcher, homes = accounts
    home = homes["work"]
    target = isolated_env / "custom-config"
    path = home / "config.toml" if client == "toml" else isolated_env / ".claude.json"
    original = b"# hand written\n" if client == "toml" else b'{"mcpServers":{}}\r\n'
    target.write_bytes(original)
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip("creating symlinks requires platform support")
    from threading import Timer

    target.chmod(0o640)
    mode = target.stat().st_mode
    for remove in (False, True):
        with target.open("rb") as editor:
            # A Windows editor can deny delete sharing until it closes.
            release = Timer(0.2, editor.close)
            release.start()
            if client == "toml":
                install_mcp.update_codex_config(home, command=str(launcher), uninstall=remove)
            else:
                ctx = ProfileContext("work", home, "test")
                hosts.install_claude(ctx, "claude-code", None, "user", None, remove, False, command=str(launcher))
        release.join()
        assert path.is_symlink() and target.stat().st_mode == mode
        assert (b"dot_bridge" in target.read_bytes()) != remove
    assert path.is_symlink() and target.read_bytes() == original


@pytest.mark.parametrize("managed", [True, False])
def test_external_edit_survives_config_backup(accounts, monkeypatch, managed):
    from dot_bridge.errors import ValidationError

    launcher, homes = accounts
    home = homes["work"]
    path = home / "config.toml"
    path.write_text(tomli_w.dumps({"mcp_servers": {"work": saved(launcher, homes, "0.1.20")["work"]}}))
    backup = install_mcp._tracked_backup
    edit = b"# newly saved by editor\r\n"

    def backup_and_edit(*args):
        copy = backup(*args)
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import sys; Path(sys.argv[1]).write_bytes(bytes.fromhex(sys.argv[2]))",
                str(path),
                edit.hex(),
            ],
            check=True,
        )
        return copy

    monkeypatch.setattr(install_mcp, "_tracked_backup", backup_and_edit)
    with pytest.raises(ValidationError, match="changed"):
        if managed:
            install_mcp.update_codex_config(home, command=str(launcher))
        else:
            client_entries.repair_codex_file(home, str(launcher), apply=True)
    assert path.read_bytes() == edit


@pytest.mark.parametrize("uninstall", [False, True])
def test_manual_server_using_reserved_name_survives_setup(accounts, uninstall):
    from dot_bridge.errors import ValidationError

    launcher, homes = accounts
    home = homes["work"]
    path = home / "config.toml"
    before = b'[mcp_servers.dot_bridge]\ncommand = "manual-server"\nargs = ["serve"]\n'
    path.write_bytes(before)
    with pytest.raises(ValidationError, match="Another command"):
        install_mcp.update_codex_config(home, command=str(launcher), uninstall=uninstall)
    assert path.read_bytes() == before


def test_inspection_error_never_recommends_removing_the_file(accounts, isolated_env):
    launcher, _ = accounts
    path = isolated_env / ".claude.json"
    path.write_bytes(b"{")
    rows = client_entries.repair_known([], launcher, apply=False)
    (note,) = client_entries.advice(rows)
    assert "Cannot read" in note and str(path) in note
    assert "remove" not in note and "does not start" not in note
