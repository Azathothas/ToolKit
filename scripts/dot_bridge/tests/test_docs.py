# SPDX-License-Identifier: 0BSD
"""Drift mutations use real readers and isolated client homes."""

import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dot_bridge import agent_spec, cli, doc_spec, docs, documentation, reference
from dot_bridge.doc_audit import audit, python_references, script_references
from dot_bridge.doc_examples import bind_profiles, citations, examples, validate_call
from dot_bridge.errors import ValidationError
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import ProfileContext

# doc_contract.json has digests of the text of ast.dump, and each Python version prints that in its own way. The
# check is for developers. CI and the installers use this version.
recorded_with = (3, 13)
same_syntax = pytest.mark.skipif(
    sys.version_info[:2] != recorded_with, reason="The digests of doc_contract.json are of Python 3.13."
)


@pytest.fixture(scope="module")
def spec():
    return doc_spec.extract()


@same_syntax
def test_reference_bytes_and_coverage(monkeypatch):
    from dot_bridge import asb

    monkeypatch.setattr(asb, "_catalog_max_window", 1200000)
    assert docs.run().startswith("Bridge coverage 100%")


def test_compute_only_recipe(spec):
    outputs = dict(docs.outputs(spec))
    for path in (docs.BRIDGE / "README.md", docs.SKILLS / "dot-bridge-compute/SKILL.md"):
        recipe = outputs[path].split("## Compute only with native subagents", 1)[1].split("\n## ", 1)[0]
        for term in (
            "Claude Code",
            "Codex CLI",
            "DOT_BRIDGE_TS_CREDENTIAL_FILE",
            "timer tick",
            "detail",
            "compute list --json",
            "next_argv",
            "compute ssh-config",
            "ssh dev.dbr",
            "compute ssh LEASE --",
            "compute extend",
            "expires_at",
            "compute down",
            "--tool-set compute",
            "compute_exec(",
            "compute_down(",
        ):
            assert term in recipe, path
        assert examples(recipe, spec, set()) >= 16
    with pytest.raises(ValidationError):
        examples('`compute_exec(lease="HANDLE")`', spec, set())


def test_powershell_lease_walkthrough_uses_the_uploaded_file(spec):
    for path, text in docs.outputs(spec):
        if path in (docs.BRIDGE / "README.md", docs.SKILLS / "dot-bridge-compute/SKILL.md"):
            section = text.split("### Try a lease from PowerShell", 1)[1].split("### ", 1)[0]
            steps = [
                "compute up dev",
                "Set-Content",
                "compute copy",
                "compute job start",
                "compute job wait",
                "compute job log",
                "compute each --this-profile",
                "compute save",
                "restore_argv",
                "compute down",
                "compute list",
            ]
            pos = 0
            for step in steps:
                pos = section.index(step, pos) + len(step)
            assert "ConvertFrom-Json" in section and "$LASTEXITCODE" in section


def test_compute_only_delayed_cleanup(spec):
    for path, text in docs.outputs(spec):
        if path in (docs.BRIDGE / "README.md", docs.SKILLS / "dot-bridge-compute/SKILL.md"):
            recipe = text.split("## Compute only with native subagents", 1)[1].split("\n## ", 1)[0]
            assert "retirement.lease_absent" in recipe
            assert "state=released" in recipe
            assert "--profile PROFILE compute list --json" in recipe


def test_local_work_and_replay_guidance(spec):
    outputs = dict(docs.outputs(spec))
    guide = outputs[docs.BRIDGE / "README.md"].split("## Retry identity and local titles", 1)[1].split("\n## ", 1)[0]
    assert (
        "If the service no longer shows a turn that the bridge asked it to stop, this conversation stays closed. "
        "Start a new conversation."
    ) in guide
    for path in (
        docs.BRIDGE / "README.md",
        docs.SKILLS / "dot-bridge-compute/SKILL.md",
        docs.SKILLS / "dot-bridge-operator/SKILL.md",
    ):
        text = outputs[path]
        computer = text.split("### local-work\n")[1].split("### ")[0]
        for term in ("opt-in", "codex login", "bwrap", "Windows", "--replace", "ChatGPT UI", "--allow-unsandboxed"):
            assert term in computer, path
        replay = text.split("### replay\n")[1].split("### ")[0]
        for term in (
            "replay status",
            "replay resolve REF",
            "--confirm-not-admitted",
            "admitted",
            "reconcile_after",
            "gateway crashes",
            "hour of silence",
            "replay stop REF",
            "--yes",
        ):
            assert term in replay, path


def test_local_work_dependencies():
    from dot_bridge import headless, wire

    for endpoint in (wire.default_value("backend.paths")["flora_executor"], headless._REMOTE):
        assert endpoint in python_references(repr(endpoint))["routes"]
        assert any(row[1] == endpoint for row in docs.OUTBOUND)


@same_syntax
def test_unregistered_flag(monkeypatch, spec):
    from dataclasses import replace

    original = cli._build_parser

    def changed(**kwargs):
        parser = original(**kwargs)
        branches = dict((name, child) for name, child, _ in doc_spec.walk(parser))
        branches["tailnet ssh"].add_argument("--undocumented")
        return parser

    monkeypatch.setattr(cli, "_build_parser", changed)
    with pytest.raises(ValueError, match="tailnet ssh.*undocumented"):
        audit(replace(spec, cli=doc_spec.commands()))


def test_new_mcp_tool(monkeypatch):
    original = doc_spec.listings

    def changed():
        mode, ads = next(original())
        yield mode, [*ads, {"name": "agent_undocumented"}]

    monkeypatch.setattr(doc_spec, "listings", changed)
    with pytest.raises(ValueError, match="missing skill for agent_undocumented"):
        doc_spec.tools()


@pytest.mark.parametrize(
    "code",
    [
        "import os as o; o.getenv('NEW')",
        "from os import environ as foo; foo['NEW']",
        "values=os.environ; values.pop('NEW')",
        "'NEW' in os.environ",
        "bridge_env.get('UNLISTED_DOCS_INPUT')",
    ],
)
def test_environment_bypass(code):
    with pytest.raises((ValueError, KeyError), match="nregistered environment"):
        python_references(code)


@pytest.mark.parametrize(
    ("suffix", "code"), [(".sh", "echo $NEW_KEY"), (".ps1", "$env:NEW_KEY"), (".cmd", "echo %NEW_KEY%")]
)
def test_script_input_changes_surface(suffix, code):
    assert "NEW_KEY" in script_references(code, suffix)


@pytest.mark.parametrize("change", ["duplicate", "orphan", "nested", "missing", "unknown"])
def test_marker_structure(change):
    a = "<!-- bridge-docs:begin mcp -->\n"
    z = "<!-- bridge-docs:end mcp -->\n"
    damaged = {
        "duplicate": (a + z) * 2,
        "orphan": z,
        "nested": a + a + z + z,
        "missing": a,
        "unknown": (a + z).replace("mcp", "new"),
    }
    with pytest.raises(ValueError, match="marker"):
        docs.sections(damaged[change], {"mcp": "body"})


def test_manual_edit_and_deleted_skill_line(tmp_path, spec):
    path = tmp_path / "README.md"
    damaged = "<!-- bridge-docs:begin mcp -->\nhand edit\n<!-- bridge-docs:end mcp -->\n"
    path.write_bytes(damaged.encode())
    with pytest.raises(ValueError, match="Stale generated"):
        docs.compare(path, docs.sections(damaged, {"mcp": "actual"}))
    skill = dict(docs.skills(spec))[docs.SKILLS / "dot-bridge-compute/SKILL.md"]
    copy = tmp_path / "SKILL.md"
    copy.write_bytes(skill.replace("dot_bridge tailnet ssh --worker NAME -- hostname\n", "").encode())
    with pytest.raises(ValueError, match="SKILL.md"):
        docs.compare(copy, skill)


@pytest.mark.parametrize("text", ["[missing](absent.py)", "`scripts/dot_bridge/absent.py`", "`absent.ps1`"])
def test_missing_citation(text):
    with pytest.raises(ValueError, match="Missing path"):
        citations(docs.BRIDGE / "README.md", text)


@pytest.mark.parametrize(
    "argv",
    [
        "tailnet scp --worker test -- a b",
        "gateway start --owner-only",
        "project run x review --plane subagent --workspace read --allow-codex-credits --workspace-root /work",
        "dot-worker close",
        "tailnet ssh --worker test --bad-flag",
    ],
)
def test_bad_examples(spec, argv):
    with pytest.raises(ValueError):
        examples(f"```sh\ndot_bridge {argv}\n```\n", spec, set())


@pytest.mark.parametrize(
    "call",
    [
        "worker_result(extract_files=true)",
        "dot_delegate(wait=false)",
        "worker_send(name='x',message='test',partial=true)",
    ],
)
def test_mcp_example_schema(spec, call):
    with pytest.raises(ValidationError):
        validate_call(call, spec)


def test_profile_binds_without_dispatch():
    bind_profiles({"cg_profile demo -DryRun", "cg_profile install -Profile alpha,beta -WhatIf"})
    with pytest.raises(ValueError, match="Profile example"):
        bind_profiles({"cg_profile list -Profile demo"})


@pytest.mark.parametrize("wait", [1, 30, 31, 120, 121])
def test_effective_wait(tmp_path, wait):
    ctx = ProfileContext("docs", tmp_path, "docs")
    if wait == 121:
        with pytest.raises(ValidationError):
            McpDispatcher(ctx, max_wait_seconds=wait)
        return
    server = McpDispatcher(ctx, max_wait_seconds=wait)
    assert server.team.max_wait == min(wait, 30)
    assert docs.INDEX not in agent_spec.server_instructions(allow_codex_credits=False, max_wait=wait, page_chars=6000)
    server.close()


def test_legacy_conflicts_and_idempotence(tmp_path, monkeypatch):
    home = tmp_path / "home"
    documentation.refresh(home, preview=True)
    assert not home.exists()
    home.mkdir()
    hint = home / "AGENTS.md"
    prefix = b"\xef\xbb\xbfuser\r\n"
    hint.write_bytes(prefix + documentation.LEGACY_HINT.replace("\n", "\r\n").encode() + b"end\r\n")
    documentation.refresh(home)
    assert hint.read_bytes().startswith(prefix) and hint.read_bytes().endswith(b"end\r\n")
    key = "skills/dot-bridge/SKILL.md"
    path = home / key
    before = path.stat().st_mtime_ns
    assert all(row["action"] == "none" for row in documentation.refresh(home).values())
    assert path.stat().st_mtime_ns == before
    newer = documentation.bundle()
    newer[key] = documentation.stamped("---\nname: dot-bridge\n---\nNew body\n")
    monkeypatch.setattr(documentation, "bundle", lambda target: newer)
    assert documentation.inspect_docs(home)[key]["status"] == "stale"
    documentation.refresh(home)
    assert path.read_text() == newer[key]
    path.write_text(path.read_text() + "mine")
    assert documentation.refresh(home)[key]["status"] == "modified"
    assert path.read_text().endswith("mine")
    hint.write_text("<!-- dot_bridge:begin -->\n")
    assert "malformed" in documentation.refresh(home)["AGENTS.md"]["problem"]


def test_retry_interrupted_install(tmp_path, monkeypatch):
    original = Path.replace

    def fail(self, target):
        if target.name == "docs.json":
            raise OSError("interruption")
        return original(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail)
        with pytest.raises(ValidationError, match="interruption"):
            documentation.refresh(tmp_path)
    assert (tmp_path / ".dot_bridge/docs.pending").exists()
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(documentation.refresh, [tmp_path] * 3))
    assert not (tmp_path / ".dot_bridge/docs.pending").exists()
    assert len(json.loads((tmp_path / ".dot_bridge/docs.json").read_bytes())) == 6
    assert all(r["status"] == "current" for r in documentation.inspect_docs(tmp_path).values())


@pytest.mark.parametrize("target", ["codex", "agents", "claude-code"])
def test_legacy_targets_upgrade_without_touching_other_homes(tmp_path, target, monkeypatch):
    import hashlib

    root = tmp_path / target
    key = "skills/dot-bridge/SKILL.md"
    dest = root / key
    dest.parent.mkdir(parents=True)
    old = "recognized legacy version\n"
    dest.write_bytes(old.replace("\n", "\r\n").encode())
    monkeypatch.setattr(documentation, "LEGACY", (hashlib.sha256(old.encode()).hexdigest(),))
    assert documentation.inspect_docs(root, target)[key]["status"] == "stale"
    assert documentation.refresh(root, target, preview=True)[key]["action"] == "replace"
    assert dest.read_text() == old
    documentation.refresh(root, target)
    assert all(v["status"] == "current" for v in documentation.inspect_docs(root, target).values())
    assert len(list(root.glob("skills/*/SKILL.md"))) == 5
    assert list(tmp_path.iterdir()) == [root]


@same_syntax
@pytest.mark.parametrize(
    "change",
    [
        'class Refusal:\n    code="new_code"',
        'return {"nested":{"error_code":"unlisted" if wrong else "invalid_argument"}}',
        'Path("another-state.json").write_text(data)',
    ],
)
def test_unregistered_emission_or_path(monkeypatch, spec, change):
    from dot_bridge import doc_audit

    original = Path.read_text

    def mutated(path, *args, **kwargs):
        text = original(path, *args, **kwargs)
        if path == doc_audit.HERE / "profiles.py":
            return text + "\n" + change + "\n"
        return text

    monkeypatch.setattr(Path, "read_text", mutated)
    with pytest.raises(ValueError, match="profiles.py"):
        audit(spec)


def test_env_decision_table():
    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    guide = manual.split("### Direct `env` commands\n", 1)[1].split("\n### ", 1)[0]
    rows = {
        "117": 'environment="machine"',
        "116": "--size",
        "118": "compute checkpoint",
        "120": "compute attach",
        "121": "rsync",
        "122": "compute ssh",
        "126": "env info --worker HANDLE --docker",
    }
    table = guide.partition("| I want to | Use this |")[2].split("\n\n", 1)[0]
    for issue, command in rows.items():
        assert any(f"#{issue}" in line and command in line for line in table.splitlines())


def test_copy_guide_covers_all_three_routes(spec):
    manual = dict(docs.outputs(spec))[docs.BRIDGE / "README.md"]
    guide = manual.split("### Copy a file or directory\n", 1)[1].split("For a bulk transfer", 1)[0]
    for destination in ("./data", "other.dbr:/workspace/data", "ssh://host/data"):
        assert f"`dot_bridge compute copy dev.dbr:/workspace/data {destination}`" in guide
    assert examples(guide, spec, set()) == 7

    table, fallback = guide.split("A PC copy uses", 1)
    assert examples(table, spec, set()) == 5  # Four routes, and one source for several places.
    for operands in ("dev.dbr:/workspace/data ./staged-data", "./staged-data other.dbr:/workspace/data"):
        assert f"`dot_bridge compute copy {operands}`" in fallback
    assert examples(fallback, spec, set()) == 2


def test_machine_quickstarts_cover_a_new_profile():
    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    quick = manual.split("### Run workers on your Linux machine\n", 1)[1].split("\n### ", 1)[0]
    assert quick.index("Create prompt.md") < quick.index("dot_bridge machine run")
    lease = manual.split("### Parallel workers on a leased machine\n", 1)[1].split("\n5. ", 1)[0]
    assert "PowerShell" in lease and lease.index("compute copy") < lease.index("worker_spawn(")
    import ast
    import re

    call = ast.parse(re.search(r"`(worker_spawn\([^\n`]+\))`", lease)[1], mode="eval").body
    assignments = ast.literal_eval(next(arg.value for arg in call.keywords if arg.arg == "assignments"))
    for assignment in assignments:
        assert "/workspace/project" in assignment["prompt"]
        assert "/workspace/outputs/" + assignment["name"] in assignment["prompt"]
    assert "dot_bridge use dots" not in lease
    assert "machine add dev --lease dev --install-client --json" in lease


def test_worker_adoption_guide_covers_a_live_http_owner():
    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    guide = manual.split("### worker_adopt\n", 1)[1].split("\n### ", 1)[0]
    assert "same bearer" in guide and "`worker_close`" in guide


def test_guide_task_table_and_section_openings(spec):
    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    table = manual.split("| I want to ... | Type this |\n", 1)[1].split("\n\n", 1)[0]
    rows = table.splitlines()[1:]
    assert 1 <= len(rows) <= 25
    for command in (
        "events",
        "compute save",
        "compute down dev --save",
        "compute assign",
        "compute copy",
        "compute each",
        "compute job start",
        "machine add",
        "machine run",
        "machine status",
        "machine answer",
        "machine send",
        "machine kill",
    ):
        assert f"`dot_bridge {command}" in table
    for row in rows:
        assert examples(row, spec, set()) == 1
    for heading, commands in {
        "## Standalone compute and checkpoints": ("compute copy", "compute each"),
        "### Run workers on your Linux machine": ("machine run",),
        "## Usage and quota": ("quota --all-profiles",),
    }.items():
        opening = manual.split(f"\n{heading}\n", 1)[1].splitlines()[:12]
        assert all(any(command in line for line in opening) for command in commands)


def test_operator_can_find_changed_files_and_recoveries(spec):
    from dot_bridge import registry

    files = "\n".join(f"{path} {row}" for path, row in registry.FILES.items())
    for name in (
        "objects/",
        "recipes/",
        ".save.lock",
        ".includes-credentials",
        "submission.lock",
        "install.lock",
        "stop.json",
        "cloud-readiness.json.lock",
        "quota-{quota,gateway}.json",
        "quota.estimate",
        "gateway-listening.port",
    ):
        assert name in files
    guide = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    assert "service policy refusal ends the turn with `cyber_policy`" in guide
    for code in ("lease_busy", "compute_slot_held", "gateway_busy", "cyber_policy"):
        assert code in spec.errors


def test_guide_examples_use_runnable_copy_and_save_operands():
    from dot_bridge.compute_copy import endpoint
    import re
    import shlex

    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    for command in re.findall(r"(?:^|`)dot_bridge (compute (?:copy|save|down) [^\n`]+)", manual, re.M):
        args = shlex.split(command)
        if args[1] == "copy":
            # PowerShell expands the first returned fleet name before invoking the CLI.
            operands = [value.replace("${first}", "work-7") for value in args[2:]]
            assert any(endpoint(value).kind == "lease" for value in operands)
        if args[1] == "save" or "--save" in args:
            assert "[DIR]" not in args


def test_feed_guide_names_every_wait_condition():
    from dot_bridge.events import MESSAGES

    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    section = manual.split("## Follow changes\n", 1)[1].split("\n## ", 1)[0]
    for kind in filter(docs.printed, MESSAGES):
        assert f"`{kind}`" in section


def test_multi_profile_guide_covers_install_and_rollback():
    guide = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    section = guide.split("### Move existing worker entries", 1)[-1].split("\n#", 1)[0]
    for required in ("config.toml", "mcpServers", "--target claude-code", "--uninstall", "restore", "reconnect"):
        assert required in section


def test_multi_profile_guide_explains_replaying_a_lease_start():
    guide = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    section = guide.split("With `--tool-set compute` or `--tool-set full`", 1)[1].split(
        "### Move existing worker entries", 1
    )[0]
    assert "`request_key` on a new lease" in section
    assert "original outcome" in section and "Inspect the named profile" in section


def test_job_guide_documents_the_persisted_cursor_and_setup_path():
    from dot_bridge import registry

    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    assert "job-cursors.lock" in registry.FILES["D/job-cursors.json"].purpose
    assert "/workspace/.dot-bridge-setup/{sha256}/{filename}" in manual
    assert "running leases" in manual.split("`dot_bridge compute job list` shows", 1)[1].split(".", 1)[0]


def test_windows_reinstall_selects_one_timer():
    guide = (docs.BRIDGE / "README.md").read_text(encoding="utf8").split("## Install", 1)[1].split("## Profiles", 1)[0]
    assert "Format-List ProcessId, CommandLine" in guide
    assert "Stop-Process -Id $timerProcessId -Confirm" in guide
    assert " | Stop-Process" not in guide


def test_lease_recipes_start_with_the_builtin_command():
    guide = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    for issue, command in (("120", "compute job start"), ("121", "compute copy")):
        row = next(line for line in guide.splitlines() if f"(#{issue})" in line)
        assert row.split("|")[2].split("`")[1].startswith("dot_bridge " + command)


def test_retirement_explains_a_clean_scan_and_how_to_keep_work():
    guide = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    section = guide.split("If work would be lost,", 1)[1].split("If the request for a machine", 1)[0]
    assert "compute down dev --save" in section
    assert "clean scan" in section
    assert section.index("--save") < section.index("--yes")


def prose(path):
    """The sentences of a guide, without its tables, code blocks and headings."""
    text = re.sub(r"(?ms)^```.*?^```", "", path.read_text(encoding="utf8"))
    return "\n".join(line for line in text.splitlines() if not line.startswith(("|", "#", "<!--")))


def test_each_gateway_action_has_words_in_the_generated_guides(spec):
    """An option table is no explanation. Text that stands only in a generated file is gone after the next --write."""
    (about,) = [row[1] for row in spec.cli["gateway"].options if row[0] == "action"]
    actions = set(about.partition("choices ")[2].split(", ")) - {"share"}
    assert {"start", "stop", "restart"} < actions
    actions |= {"restart --graceful", "share set", "share list", "share remove"}
    guides = [docs.BRIDGE / "README.md", docs.SKILLS / "dot-bridge-operator" / "SKILL.md"]
    for guide in guides:
        text = prose(guide)
        assert [action for action in sorted(actions) if f"gateway {action}" not in text] == [], guide
    # The words come from the source of the guides, not from an edit of the result.
    for words in ("gateway restart --graceful", "--drain-seconds", "gateway share set", "gateway share remove"):
        assert words in reference.GATEWAY_RUN


def test_restart_guide_gives_drain_limits():
    from dot_bridge.gateway_restart import DRAIN_LIMITS

    low, high = DRAIN_LIMITS
    assert f"from {low} to {high} seconds" in reference.GATEWAY_RUN


def test_pool_slot_guide_gives_minimum():
    assert "`--pool-slots` accepts integers of 1 or more" in reference.CLIENTS


def test_pool_guide_explains_returned_tool_results():
    assert "the call and its result" in reference.CLIENTS


def test_share_guide_gives_maximum_and_expiry():
    assert str(2**63 - 1) in reference.GATEWAY_RUN
    assert "future ISO 8601" in reference.GATEWAY_RUN


def test_batch_build_guide_counts_attempts():
    from dot_bridge.compute_configurations import BUSY_TRIES

    text = reference.COMPUTE
    assert f"at most {BUSY_TRIES} tries per image" in text
    assert "two consecutive build failures" in text


def test_machine_wait_guide_explains_empty_success():
    assert "exit code 0 and an empty" in reference.COMPUTE


def test_events_guide_explains_partial_duration():
    from types import SimpleNamespace

    spec = SimpleNamespace(cli=doc_spec.commands())
    section = docs.cli_text(spec).split("### events\n")[1].split("### ")[0]
    assert "oldest retained event" in section
    assert "one to ten digits" in section


def test_update_guide_covers_custom_entries():
    from types import SimpleNamespace

    text = docs.cli_text(SimpleNamespace(cli=doc_spec.commands()))
    section = text.split("### update\n")[1].split("### ")[0]
    assert "entries with custom names" in section


def test_gateway_guide_names_worker_and_daily_limits():
    for code in ("dot_worker_limit", "orbit_daily_limit", "usage_limit_exceeded"):
        assert code in reference.GATEWAY_GUIDE


def test_machine_run_guide_explains_local_prompt_and_remote_directory():
    from types import SimpleNamespace

    section = docs.cli_text(SimpleNamespace(cli=doc_spec.commands())).split("### machine run\n")[1].split("### ")[0]
    assert "UTF-8" in section and "~/" in section
    assert "configured worker effort" in section


def test_compute_guide_covers_fleet_inspection():
    for command in ("compute check", "compute measure", "compute unsaved", "compute quiet", "--continue LIST"):
        assert command in reference.COMPUTE


def test_decoder_registry_matches_setting_behavior():
    from dot_bridge import registry

    text = registry.ENVIRONMENT["DOT_BRIDGE_MEDIA_DECODERS"].purpose
    assert "above 32 use 32" in text and "zero" in text


def test_restart_guide_describes_the_accept_queue():
    assert "pending connection queue" in reference.GATEWAY_RUN


def test_doctor_guide_explains_running_gateway_checks():
    from types import SimpleNamespace

    section = docs.cli_text(SimpleNamespace(cli=doc_spec.commands())).split("### doctor\n")[1].split("### ")[0]
    assert "serve_gateways" in section and "--local-only" in section


def test_media_guide_distinguishes_history_from_new_inputs():
    from dot_bridge.media import MAX_PARTS

    assert f"{MAX_PARTS} source attachments" in reference.CLIENTS
    assert "older attachments" in reference.CLIENTS


def test_guide_gives_the_confirmed_thread_failure_threshold():
    from dot_bridge.provider_bridge import BROKEN_THREAD_TURNS

    assert f"{BROKEN_THREAD_TURNS} consecutive confirmed turn failures" in reference.CLIENTS


def test_upload_guide_explains_the_slot_wait():
    from dot_bridge.upload_slots import WAIT_S

    assert f"waits up to {WAIT_S} seconds for a slot" in reference.COMPUTE
    assert "without a slot" in reference.COMPUTE


@pytest.mark.parametrize("owner", [None, "dot-bridge-remote"])
def test_update_guide_describes_saved_home_coverage(owner):
    from types import SimpleNamespace

    section = docs.cli_text(SimpleNamespace(cli=doc_spec.commands()), owner).split("### update\n")[1].split("### ")[0]
    assert "oldest is from 0.1.20. The newest is from 0.2.1." in section
    assert "update --to dot-bridge-v0.2.6`" in section


def test_quota_reference_names_recovery_fields():
    from types import SimpleNamespace

    section = docs.cli_text(SimpleNamespace(cli=doc_spec.commands())).split("### quota\n")[1].split("### ")[0]
    for key in ("full_windows", "reset_at", "retry_after", "orbit_daily_limit", "dot_worker_limit"):
        assert key in section


def test_operator_guide_explains_partial_stream_retry():
    assert "Retry with full portable history" in reference.GATEWAY_GUIDE


def test_combined_server_guide_explains_distinct_homes():
    from types import SimpleNamespace

    section = docs.cli_text(SimpleNamespace(cli=doc_spec.commands())).split("### mcp\n")[1].split("### ")[0]
    assert "each name must resolve to a distinct home" in section


def test_guide_explains_lost_parallel_tool_replies():
    assert "parallel tool replies" in reference.CLIENTS and "completed calls" in reference.CLIENTS


def test_compute_guide_mentions_existing_portal_keeper():
    assert "existing portal keeper" in reference.COMPUTE


def test_guide_explains_the_guest_mapped_file_limit():
    assert "many memory areas" in reference.COMPUTE and "incorrect data" in reference.COMPUTE


def test_standalone_pool_guide_requires_two_profiles():
    assert "at least two distinct profile names" in reference.CLIENTS


def test_gateway_share_guide_matches_name_bounds():
    from dot_bridge.gateway_share import valid_name

    assert valid_name("x" * 128) and not valid_name("x" * 129)
    assert "1 to 128 ASCII" in reference.GATEWAY_RUN


def test_machine_run_guide_gives_worker_name_limits():
    from types import SimpleNamespace

    section = docs.cli_text(SimpleNamespace(cli=doc_spec.commands())).split("### machine run\n")[1].split("### ")[0]
    assert "64 ASCII characters" in section


def test_compute_guide_gives_the_group_connection_limit():
    assert "64 connections per lease" in reference.COMPUTE


def test_pool_guide_names_the_member_catalog_source():
    assert "lists models from its members" in reference.CLIENTS


def test_combined_reference_covers_routing_failures():
    from types import SimpleNamespace

    section = docs.cli_text(SimpleNamespace(cli=doc_spec.commands())).split("### mcp\n")[1].split("### ")[0]
    for code in ("submission_unresolved", "compute_name_taken", "missing_home"):
        assert code in section


def test_machine_guide_explains_quiet_lease_recovery():
    assert "`lease_quiet`" in reference.COMPUTE and "after the quiet deadline" in reference.COMPUTE


def test_audited_worker_and_pool_paragraph_lengths():
    from types import SimpleNamespace

    cli_text = docs.cli_text(SimpleNamespace(cli=doc_spec.commands()))
    for text, start in (
        (cli_text, "Use up to 64 ASCII"),
        (cli_text, "Run `dot_bridge mcp --profiles a,b,c`"),
        (reference.CLIENTS, "For a standalone listener"),
        (reference.COMPUTE, "Use positive integers for `--count`"),
        (reference.COMPUTE, "Run `dot_bridge machine status` to list"),
        (reference.COMPUTE, "Before a timed measurement"),
    ):
        paragraph = next(p for p in text.split("\n\n") if p.startswith(start))
        assert len(re.split(r"(?<=[.!?])\s+", paragraph.strip())) <= 6, start


def test_quiet_window_guide_has_a_clean_paragraph_break():
    paragraph = reference.COMPUTE.split("Before a timed measurement,")[1].split("\n\n")[0]
    assert paragraph == paragraph.rstrip()


@pytest.mark.parametrize(
    ("command", "terms"),
    [
        ("serve", ("wait in arrival order", "--limit-wait")),
        ("compute save", ("unnamed blobs", "--include-credentials", "setting values")),
        ("compute down", ("counts ignored files", "rebuildable", "With `--skip-copy`")),
        ("update", ("settings link", "regular file", "owned")),
        ("mcp", ("submission_unresolved", "original sign-in")),
        ("models defaults", ("Windows", "sign-in line")),
    ],
)
def test_reviewed_command_guidance(command, terms):
    from types import SimpleNamespace

    text = docs.cli_text(SimpleNamespace(cli=doc_spec.commands()))
    section = text.split(f"### {command}\n", 1)[1].split("### ", 1)[0]
    for term in terms:
        assert term in section


@pytest.mark.parametrize(
    ("guide", "term"),
    [
        (reference.CLIENTS, "x-dot-bridge-history-entries-omitted"),
        (reference.COMPUTE, "waiting_since"),
        (reference.COMPUTE, "local group key"),
        (reference.COMPUTE, "staging lock"),
        (reference.COMPUTE, "start_unconfirmed"),
        (reference.GATEWAY_RUN, "0.2.0 does not check"),
        (reference.COMPUTE, "current measurements"),
        (reference.GATEWAY_GUIDE, "standalone listener on loopback"),
    ],
)
def test_reviewed_recovery_guidance(guide, term):
    assert term in guide


def test_local_permissions_guide_names_linux_modes_and_the_read_only_check():
    guide = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    paragraph = next(line for line in guide.splitlines() if line.startswith("- **Local permissions.**"))
    assert all(term in paragraph for term in ("Linux", "0700", "0600", "dot_bridge doctor"))


def test_existing_compute_configuration_guide_explains_an_occupied_slot(spec):
    manual = dict(docs.outputs(spec))[docs.BRIDGE / "README.md"]
    section = manual.split("### Update an existing guest configuration", 1)[1].split("\n### ", 1)[0]
    assert 'dot_bridge configuration verify --compute-configuration "dot-bridge compute" --json' in section
    assert (
        'dot_bridge configuration update --compute-configuration "dot-bridge compute" --if-release REVISION' in section
    )
    assert all(word in section for word in ("Windows", "Linux", "upgrade_revision", "running lease", "next_call"))


def test_guest_storage_and_downgrade_consent_in_published_guide():
    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    storage = next(line for line in manual.splitlines() if line.startswith("| Inspect Docker or choose its storage"))
    update = manual.split("### update\n", 1)[1].split("### ", 1)[0]
    assert "dot_bridge compute up NAME" in storage
    assert all(term in update for term in ("guest_kits", "--dry-run --json", "--yes"))


def test_gateway_guide_shows_pause_preview_credit_scope_and_undo():
    guide = reference.GATEWAY_RUN
    assert "dot_bridge gateway share pause --account PROFILE --dry-run" in guide
    assert "--credits dot" in guide and "--credits codex" in guide
    assert "--allow-last" in guide and "gateway status" in guide
    assert "dot_bridge gateway share resume --account PROFILE" in guide


def test_editor_save_between_rename_attempts(tmp_path, monkeypatch):
    documentation.refresh(tmp_path)
    path = tmp_path / "skills/dot-bridge/SKILL.md"
    path.write_text("first edit")
    replace = Path.replace

    def busy(source, target):
        if target == path and path.read_text() == "first edit":
            path.write_text("latest edit")
            error = PermissionError()
            error.winerror = 5
            raise error
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", busy)
    with pytest.raises(ValidationError, match="changed while staging"):
        documentation.refresh(tmp_path, force=True)
    assert path.read_text() == "latest edit"


def test_uninstall_preserves_save_after_last_snapshot(tmp_path, monkeypatch):
    documentation.refresh(tmp_path)
    path = tmp_path / "skills/dot-bridge/SKILL.md"
    read = Path.read_bytes
    snapshots = 0

    def editor_save(source):
        nonlocal snapshots
        data = read(source)
        if source == path:
            snapshots += 1
            if snapshots == 2:  # The plan has been checked and uninstall will now take ownership.
                source.write_bytes(b"latest edit")
        return data

    monkeypatch.setattr(Path, "read_bytes", editor_save)
    with pytest.raises(ValidationError, match="changed"):
        documentation.refresh(tmp_path, remove=True)
    backups = path.parent.glob(path.name + ".dot_bridge-backup-*")
    assert any(p.read_bytes() == b"latest edit" for p in (path, *backups) if p.exists())


def test_before_switching_off_explains_the_grant_and_files():
    from dot_bridge.reference import COMPUTE

    section = COMPUTE.split("### Before you switch the PC off\n", 1)[1].split("\n### ", 1)[0]
    for phrase in ("compute extend --all --to-most", "[dot_bridge.compute]", "keep_lead", "--renew-below", "files"):
        assert phrase in section
