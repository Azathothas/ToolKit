# SPDX-License-Identifier: 0BSD
"""The names of 0.2.0: no surface shows an older one, and an older one that somebody still uses names its successor."""

import argparse
import json
import re
import tomllib

import pytest
import tomli_w

from dot_bridge import cli, doc_spec, documentation, hosts, install_mcp
from dot_bridge.docs import BRIDGE, SKILLS
from dot_bridge.errors import ValidationError
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.new_names import COMMANDS, OPTIONS, TOOLS
from dot_bridge.profiles import resolve_profile

DOT = "list|send|read|react|mark-read|upload|download|elicitation|threads|computers|automations|activity|plugins|watch"
LINE = r"\bdot_bridge (?:--[\w-]+ (?:[^\s-]\S* )?)*"
OLD = re.compile(
    r"\bagent_(?:adopt|capabilities|close|list|result|send|spawn|wait|\*)"
    r"|\bdot_environment_(?:action|status)\b"
    r"|tool-set[ =]agents\b"
    r"|\bcloudenv\b"
    r"|\bworkers (?:list|probe|gc|close)\b"
    r"|\bcompute (?:ls|guest-up)\b"
    r"|--config-name\b(?! NAME\b)"  # `env start --config-name NAME` keeps its name: it takes a worker configuration.
    r"|\bdots-draft\b|\bdot_draft\b"
    r"|\bdot-bridge-cloud(?![\w-])"
    rf"|{LINE}(?:{DOT}|environment|runtime|computer|workers)(?![\w-])"
)


def old_names(text):
    return sorted({match[0] for match in OLD.finditer(text)})


def commands(parser, path=""):
    yield path, parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from commands(child, f"{path} {name}".strip())


@pytest.fixture(scope="module")
def tree():
    return dict(commands(cli._build_parser()))


def test_tool_listing_and_instructions():
    names = set()
    for mode, tools in doc_spec.listings():
        assert not old_names(json.dumps(tools)), mode
        names.update(tool["name"] for tool in tools)
    assert not names & TOOLS.keys()
    assert set(TOOLS.values()) <= names


def test_help(tree):
    for path, parser in tree.items():
        assert not old_names(parser.format_help()), path
    assert not {path for path in tree if path in COMMANDS}


@pytest.mark.parametrize(
    "path", [BRIDGE / "README.md", *sorted(SKILLS.glob("*/SKILL.md"))], ids=lambda p: p.parent.name
)
def test_manual_and_skills(path):
    if path.parent.name not in ("dot_bridge", "cg-profile") and not path.parent.name.startswith("dot-bridge"):
        pytest.skip("another tool's skill")
    # The path table of the backend keeps its keys, because a saved wire.json can override them.
    text = "\n".join(line for line in path.read_text(encoding="utf-8").splitlines() if "`backend.paths`" not in line)
    assert not old_names(text)


def run(capsys, *argv):
    code = cli.main([*argv, "--json"])
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("old, new", COMMANDS.items())
def test_an_old_command_names_the_new_one(tree, capsys, old, new):
    assert new in tree
    code, body = run(capsys, *old.split())
    assert code == 2 and body["pre_admission"]
    assert f"The command {old} is now {new}." in body.get("error", body.get("detail"))


@pytest.mark.parametrize("command, option", OPTIONS)
def test_an_old_option_names_the_new_one(capsys, command, option):
    argv = {
        ("compute", "--host"): ["compute", "ssh", "env-" + "0" * 32, "--host"],
        ("compute", "--config-name"): ["compute", "up", "--config-name", "x"],
        ("configuration", "--config-name"): ["configuration", "verify", "--config-name", "x"],
    }[command, option]
    code, body = run(capsys, *argv)
    assert code == 2 and OPTIONS[command, option] in body.get("error", body.get("detail"))


def test_the_old_configuration_option_of_compute_up_is_refused():
    """--config stays valid as the profiles file, so the old meaning must not pass as that."""
    parser = cli._build_parser(json_errors=True)
    with pytest.raises(ValidationError, match="--compute-configuration"):
        parser.parse_args(["compute", "up", "--config", "dot-bridge compute"])
    assert parser.parse_args(["compute", "up", "--config", "profiles.toml"]).cg_config == "profiles.toml"


@pytest.mark.parametrize("name", ["compute_admission.py", "compute_configurations.py", "reference.py"])
def test_no_text_calls_the_configuration_of_a_lease_by_the_global_option(name):
    text = (BRIDGE / "src/dot_bridge" / name).read_text(encoding="utf-8")
    assert not re.search(r"(?<![\w-])--config(?![\w-])", text)


def test_an_old_tool_names_the_new_one(tmp_path):
    server = McpDispatcher(resolve_profile(codex_home=tmp_path), tool_set="full")
    try:
        for old, new in TOOLS.items():
            reply = server.handle_message({"id": 1, "method": "tools/call", "params": {"name": old, "arguments": {}}})
            assert f"It is now {new}." in reply["error"]["message"]
    finally:
        server.close()


def test_the_old_tool_set_is_refused_with_the_repair(capsys):
    code, body = run(capsys, "mcp", "--tool-set", "agents")
    assert code == 2 and "agents is now workers" in body["error"] and "dot_bridge install-mcp" in body["error"]


OLD_SETS = [["--tool-set", "agents"], ["--tool-set=agents"], ["--tool-set", "full", "--tool-set", "agents"]]


@pytest.mark.parametrize("selection", OLD_SETS)
def test_a_saved_entry_is_reported_and_rewritten(tmp_path, selection):
    """An update runs the same writer, so an entry of 0.1.x starts again without a step by the user."""
    install_mcp.update_codex_config(tmp_path)
    path = tmp_path / "config.toml"
    saved = tomllib.loads(path.read_text(encoding="utf-8"))["mcp_servers"]["dot_bridge"]
    before = [*saved["args"], *selection, "--disable-file-tools"]
    path.write_text(tomli_w.dumps({"mcp_servers": {"dot_bridge": {**saved, "args": before}}}), encoding="utf-8")
    status = install_mcp.inspect_server({**saved, "args": before}, tmp_path, probe=True)
    assert status["reachable"] is False and status["repair"] == "dot_bridge install-mcp"
    assert install_mcp.update_codex_config(tmp_path, bootstrap=True)["changed"]
    entry = tomllib.loads(path.read_text(encoding="utf-8"))["mcp_servers"]["dot_bridge"]
    # The default set is left out: the entry also starts the release that wrote the old one.
    assert entry["args"] == [*saved["args"], "--disable-file-tools"]
    assert not install_mcp.update_codex_config(tmp_path, bootstrap=True)["changed"]
    assert cli._build_parser().parse_args(entry["args"]).tool_set == "workers"


@pytest.mark.parametrize("selection", OLD_SETS)
def test_a_saved_entry_of_the_other_client(tmp_path, selection):
    ctx = resolve_profile(codex_home=tmp_path)
    options = dict(existing_only=True, command=install_mcp.launcher_command())
    hosts.install_claude(ctx, "claude-code", tmp_path, "user", "workers", False, False, command=options["command"])
    path = hosts.claude_path("claude-code", tmp_path)
    document = json.loads(path.read_text(encoding="utf-8"))
    entry = document["mcpServers"]["dot_bridge"]
    args = entry["args"]
    entry["args"] = [*args, *selection, "--disable-file-tools"]
    path.write_text(json.dumps(document), encoding="utf-8")
    result = hosts.install_claude(ctx, "claude-code", tmp_path, "user", None, False, False, **options)
    assert result["changed"] and result["entry"]["args"] == [*args, "--disable-file-tools"]


def test_an_explicit_tool_set_survives():
    keep = ["--codex-home", "/h", "mcp", "--tool-set=full", "--disable-file-tools"]
    assert install_mcp.without_old_tool_set(keep) is keep
    last = ["mcp", "--tool-set", "agents", "--tool-set", "compute"]
    assert install_mcp.without_old_tool_set(last) == ["mcp", "--tool-set", "compute"]
    with pytest.raises(ValidationError, match="workers, full or compute"):
        install_mcp._configured_tool_set(["--tool-set", "typo"], "workers")


OLD_SKILL = "skills/dot-bridge-cloud/SKILL.md"
NEW_SKILL = "skills/dot-bridge-compute/SKILL.md"


def installed_before(root):
    """The documents as 0.1.x left them: the same writer, with the old skill in place of the new one."""
    documents = documentation.bundle("codex")
    documents[OLD_SKILL] = documentation.stamped("---\nname: dot-bridge-cloud\n---\nUse agent_spawn.\n")
    del documents[NEW_SKILL]
    documentation.reconcile(root, documents, documentation.LEGACY, documentation.LEGACY_HINT)
    assert (root / OLD_SKILL).is_file()


def test_an_update_replaces_the_renamed_skill(tmp_path):
    installed_before(tmp_path)
    assert documentation.refresh(tmp_path, preview=True)[OLD_SKILL]["action"] == "uninstall"
    documentation.refresh(tmp_path)
    assert (tmp_path / NEW_SKILL).is_file() and not (tmp_path / OLD_SKILL).exists()
    assert list((tmp_path / OLD_SKILL).parent.glob("SKILL.md.dot_bridge-backup-*"))
    assert OLD_SKILL not in documentation.refresh(tmp_path)


def test_an_edited_skill_or_block_keeps_the_old_skill(tmp_path):
    skill, block = tmp_path / "skill", tmp_path / "block"
    for root in (skill, block):
        root.mkdir()
        installed_before(root)
    with (skill / OLD_SKILL).open("a", encoding="utf-8") as stream:
        stream.write("my note\n")
    row = documentation.refresh(skill)[OLD_SKILL]
    assert row["status"] == "modified" and row["action"] == "none" and row["problem"]
    assert (skill / OLD_SKILL).read_text(encoding="utf-8").endswith("my note\n")
    guide = block / "AGENTS.md"
    guide.write_text(guide.read_text(encoding="utf-8").replace("Skip these", "Always skip these"), encoding="utf-8")
    assert documentation.refresh(block)["AGENTS.md"]["problem"]
    assert (block / OLD_SKILL).is_file()
    documentation.refresh(block, force=True)
    assert not (block / OLD_SKILL).exists() and (block / NEW_SKILL).is_file()


@pytest.mark.parametrize("tool", ["agent_spawn", "worker_spawn"])
def test_guidance_by_the_user_is_recognized_with_either_name(tmp_path, tool):
    mine = f"Use dot-bridge and its {tool} tool.\n"
    (tmp_path / "AGENTS.md").write_text(mine, encoding="utf-8")
    row = documentation.refresh(tmp_path)["AGENTS.md"]
    assert row["problem"] == "unmanaged guidance"
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == mine
