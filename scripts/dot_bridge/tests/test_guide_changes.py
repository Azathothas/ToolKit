# SPDX-License-Identifier: 0BSD
"""Regression checks for operator decisions that option tables alone cannot explain."""

import os
import re
import shlex
import shutil
import subprocess
import textwrap
from types import SimpleNamespace

import pytest

from dot_bridge import doc_spec, docs, reference


def command_text(name):
    commands = docs.cli_text(SimpleNamespace(cli=doc_spec.commands()))
    return commands.split(f"### {name}\n", 1)[1].split("### ", 1)[0]


def test_save_recovery_order():
    from dot_bridge.guest_kit.save_collect import UNREACHED_BYTES, UNREACHED_COUNT

    guide = command_text("compute save")
    assert "patches/REPOSITORY/.saved" in guide
    assert f"{UNREACHED_COUNT:,}" in guide and f"{UNREACHED_BYTES // 2**20} MiB" in guide
    assert "before blobs" in guide and "git fsck --lost-found" in reference.COMPUTE


def test_retirement_scan_scope():
    from dot_bridge.compute_fleet_end import QUICK_S
    from dot_bridge.compute_unsaved import LOOK_S

    guide = command_text("compute down")
    assert f"{LOOK_S} seconds" in guide and f"{QUICK_S} seconds" in guide
    assert "unmarked" in guide and "dependency" in guide and "`.git`" in guide
    assert "This skips\nthe unsaved-work check" not in reference.COMPUTE


def test_pool_charge_and_refusal():
    from dot_bridge import gateway_share

    guide = command_text("serve")
    assert "--codex-model" in guide and "gateway share remove --codex" in guide
    assert "gateway_share_limit" in guide and f"{gateway_share.REST} seconds" in guide
    assert "codex_limit.json" in reference.CLIENTS and "billing: none" in guide
    assert "No caller routing overrides, Codex" not in reference.CLIENTS


def test_share_queue_and_handoff():
    from dot_bridge import gateway, gateway_restart, gateway_share

    guide = reference.GATEWAY_RUN
    assert f"{gateway_share.SILENT} seconds" in guide and "--limit-wait" in guide
    assert f"{gateway.MAX_LIMIT_WAIT:g}" in guide.split("--limit-wait")[1]
    assert f"{gateway_restart.CLOSE_SECONDS} seconds for cleanup" in guide
    assert "did not confirm draining" in guide


def test_reader_deadline_and_repeat():
    from dot_bridge.replay import READER_TIMEOUT_S

    guide = command_text("replay")
    assert f"{READER_TIMEOUT_S // 60} minutes" in guide
    assert "HTTP 410" in guide and "reader_timeout" in guide and "new message" in guide
    assert "reader_timeout" in docs.state_text(SimpleNamespace(errors={}))


def test_pool_window_recovery():
    guide = reference.CLIENTS
    assert "keeps the context window that it began with" in guide
    assert "x-dot-bridge-context-window-reduced" in guide
    assert "whole history" in guide and "tool results" in guide


def test_windows_publication_and_retirement():
    from dot_bridge.upgrade_install import GRACE_SECONDS

    text = docs.release_install({"bridge.tag": "TAG"})
    assert "publication_deferred" in text and "open programs" in text
    assert "0.2.2 guard refuses" in text and "install.ps1 -Ref dot-bridge-v0.2.7" in text and "update --dry-run" in text
    assert f"{GRACE_SECONDS // 3600} hours" in text and "uv tool install --force" in text


def test_machine_and_lease_diagnosis():
    from dot_bridge.machines import CATALOG_S

    check = command_text("machine check")
    assert f"{CATALOG_S} seconds" in check and "doctor --network" in check
    assert "gateway_busy" in check and "dot_bridge serve" in check
    assert "lease list" in command_text("compute list") and "`busy`" in command_text("compute list")


def test_group_and_private_state():
    from dot_bridge import registry

    assert "ssh-files" in registry.FILES["{remote-home}/.local/state/dot-bridge-group/"].purpose
    assert "dot-bridge-group.conf" in reference.COMPUTE
    assert "codex_limit.json.lock" in docs.state_text(SimpleNamespace(errors={}))


def test_remote_settings_follow_credential_choice():
    assert "SSH usernames" in reference.COMPUTE
    assert "HTTP" in reference.COMPUTE.split("SSH usernames")[1][:180]
    assert "withheld setting values as routine exclusions" in reference.COMPUTE
    assert "Excluded settings make the save partial" not in reference.COMPUTE


def test_live_join_is_shorter_than_turn_recovery():
    from dot_bridge.replay import READER_GRACE_S

    guide = reference.CLIENTS
    assert f"{READER_GRACE_S} seconds" in guide
    assert "It then interrupts the turn" not in guide
    assert "live stream" in guide.split("After the last reader leaves")[1][:150]


def test_scheduled_and_released_records():
    from dot_bridge.registry import FILES

    assert "failures.json" in FILES["~/.local/state/dot_bridge/autostart/"].purpose
    assert "released/" in FILES["D/env/leases.json"].purpose


def test_indefinite_share_wait_needs_an_operator():
    for guide in (reference.GATEWAY_RUN, reference.CLIENTS, command_text("serve")):
        assert "no Retry-After" in guide and "gateway operator" in guide


def test_save_step_recovery_in_command_guide():
    guide = command_text("compute save")
    for code in ("save_step_timeout", "save_step_failed"):
        assert f"`{code}`" in guide
    assert "next_argv" in guide


def test_setup_recovery_with_an_older_fleet_list():
    guide = reference.COMPUTE.split("When the lease is ready, the bridge runs the script", 1)[1].split("**HTTPS", 1)[0]
    assert "older fleet list" in guide and "exit code" in guide and "--continue LIST" in guide
    assert "An end by a signal is a confirmed failure too." in guide


def test_copy_receipt_with_an_unreadable_directory():
    guide = reference.COMPUTE.split("### Copy a file or directory", 1)[1]
    assert "extra_files_error" in guide


def test_access_log_permissions_and_interrupted_stream():
    guide = reference.GATEWAY_RUN
    assert "0600" in guide and "existing" in guide
    assert "listener_exited" in guide and "prior turn result" in guide


def test_settings_repair_after_permissions_change():
    guide = command_text("update")
    assert "permissions change" in guide and "retry" in guide


def test_pool_history_without_assistant_replies():
    guide = reference.CLIENTS.split("## Pool consent and cost", 1)[1]
    assert "omits the assistant replies" in guide and "previous_response_id" in guide


def test_managed_pool_requires_both_consent_flags():
    guide = command_text("pool create")
    for flag in ("--same-workspace", "--share-history"):
        assert f"| `{flag}` | `required`" in guide


def test_job_start_requires_a_command():
    assert "| `ARG ...` | `required`" in command_text("compute job start")


def test_compute_skill_explains_uncertain_setup_and_extra_files():
    spec = SimpleNamespace(cli=doc_spec.commands())
    guide = docs.cli_text(spec, owner="dot-bridge-compute")
    setup = guide.split("### compute up\n", 1)[1].split("\n### ", 1)[0]
    copy = guide.split("### compute copy\n", 1)[1].split("\n### ", 1)[0]
    assert "request ID" in setup and "inspect the lease" in setup
    assert "extra_files_error" in copy


def test_save_retry_keeps_the_selected_outputs():
    guide = command_text("compute save").split("next_argv", 1)[1].split("\n\n", 1)[0]
    assert all(option in guide for option in ("--include-credentials", "--include-outputs", "--skip-copy", "--yes"))
    assert "restore" not in guide  # The command has them now. Nobody has to add one.


def test_pool_creation_guide_explains_account_bound_replies():
    guide = command_text("pool create")
    assert "assistant replies" in guide and "previous_response_id" in guide


def test_gateway_guide_distinguishes_recent_requests_from_log_review():
    guide = reference.GATEWAY_RUN
    assert "256 KiB" in guide and "2 MiB" in guide and "10" in guide.split("256 KiB")[1][:120]


def test_setup_guide_distinguishes_missing_receipts_from_missing_results():
    guide = reference.COMPUTE
    for fact in ("setup_request_missing", "/workspace/.dot-bridge-lease", "/etc/machine-id", "setup_disk_changed"):
        assert fact in guide
    assert "receipt" in guide.split("setup_result_missing", 1)[1][:160]


def test_docker_storage_decision_points_to_the_guest_commands():
    from pathlib import Path

    guide = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf8")
    row = next(line for line in guide.splitlines() if line.startswith("| Inspect Docker or choose its storage"))
    assert "env docker start" not in row and "env docker configure" in row
    assert "dot_bridge compute up NAME" in row
    assert "env docker start" not in reference.MANAGED_PACKAGES
    assert "no managed overlay switch" not in row


def test_registry_guide_names_the_transport_and_storage_boundaries():
    guide = reference.MANAGED_PACKAGES
    assert "guest process environment" in guide
    assert "credential helper" in guide and "Docker configuration file" in guide


def test_storage_guide_distinguishes_the_directory_from_its_lifetime():
    guide = command_text("env docker start")
    assert "To keep layers after the container ends" in guide
    assert "mount persistent storage" in guide


def test_pool_guide_explains_how_to_check_a_family_without_a_gateway_list():
    guide = reference.CLAUDE_GUIDE
    assert "gateway profile has no model list" in guide
    assert "count_tokens" in guide and "x-dot-bridge-effective-model" in guide


def test_managed_storage_guide_explains_the_failed_build():
    guide = reference.MANAGED_PACKAGES
    for fact in ("subordinate IDs", "Podman", "BuildKit", "group 42", "dot_bridge compute up NAME"):
        assert fact in guide


def test_file_inventory_names_the_refusal_store_and_its_separate_schedule():
    inventory = docs.state_text(SimpleNamespace(errors={}))
    paragraph = next(p for p in inventory.split("\n\n") if "codex_limit.json.lock" in p)
    assert "codex_checks.json" in paragraph and "usage check" in paragraph
    assert "refusals and recheck times" not in paragraph


def test_verified_windows_script_uses_process_policy():
    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf-8")
    setup = manual.split("For one-step setup", 1)[1].split("\n\n", 1)[0]
    assert setup.index("SHA-256") < setup.index(
        "powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/dot_bridge/install.ps1"
    )


def test_copy_and_retirement_guidance_fit_in_short_paragraphs():
    import re

    for phrase in (
        "omitted_state",
        "expanded_sparse_files",
        "links_requiring_privilege",
        "overlap an earlier verified",
        "Existing destination directories",
    ):
        (block,) = [p for p in reference.COMPUTE.split("\n\n") if phrase in p]
        sentences = re.split(r"(?<=[.?!])\s+", block)
        assert len(sentences) <= 6, phrase
        assert max(len(s.split()) for s in sentences) <= 25, phrase


def test_install_skill_and_manual_have_distinct_release_instructions():
    import re

    known = {"bridge.tag": "TAG"}
    manual = docs.release_install(known)
    skill = docs.release_install(known, skill=True)
    assert "0.2.2" in skill and "user PATH" in skill and "-Ref TAG" in skill
    sentences = lambda text: set(re.split(r"(?<=[.!?])\s+", text))
    assert not sentences(manual).intersection(sentences(skill))


def test_installation_exit_codes_have_their_own_paragraph():
    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf-8")
    (block,) = [p for p in manual.split("\n\n") if "Exit code 15 means dot_bridge is installed" in p]
    assert block.startswith("Exit code 13")


def test_pool_and_lease_guides_keep_decisions_in_short_paragraphs():
    import re

    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf-8")
    for phrase in (
        "earliest eligible retry",
        "codex_pending/",
        "For several profiles, run",
        "The fleet records rejected hosts",
        "without further commands",
        "A missed check leaves",
    ):
        blocks = [p for p in manual.split("\n\n") if phrase in p and not p.startswith("|")]
        assert blocks, phrase
        for block in blocks:
            sentences = re.split(r"(?<=[.?!])\s+", block.strip())
            assert len(sentences) <= 6, phrase
            assert max(len(s.split()) for s in sentences) <= 25, phrase


def test_paused_member_deadlines_in_pool_guide():
    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf-8")
    paragraph = next(p for p in manual.split("\n\n") if "earliest eligible retry" in p)
    assert "indefinite pause" in paragraph and "both the pause and the credit window" in paragraph
    assert "gateway.limit_wait" in paragraph


def test_release_verification_and_preview_fit_in_short_paragraphs():
    import re

    text = reference.manual_prose(
        "Use `--ref REF` or `-Ref REF` for a published revision. Preview with `--dry-run`. Rerun to replace the tool."
    )
    assert "--sha256" in text and "--dry-run" in text
    for paragraph in text.split("\n\n"):
        sentences = re.split(r"(?<=[.?!])\s+", paragraph)
        assert len(sentences) <= 6
        assert max(len(s.split()) for s in sentences) <= 25


def test_windows_release_updates_do_not_require_stopping_clients():
    from dot_bridge.recipes import GUIDES

    skill = GUIDES["cg-profile"]
    assert "Before removal" in skill and "Before an upgrade or removal" not in skill
    manual = reference.manual_prose(
        "On Windows, finish open work before upgrading or removing the tool. Run `dot_bridge gateway stop`"
    )
    assert "Release updates can run beside open clients." in manual
    assert "Before removal, run `dot_bridge gateway stop`" in manual


def test_windows_release_command_runs_from_the_verified_script_folder(tmp_path):
    import os
    import re
    import subprocess

    tag = "dot-bridge-v0.2.7"
    (tmp_path / "install.ps1").write_text("param([string]$Ref)\nWrite-Output $Ref\n", encoding="utf-8")
    for skill in (False, True):
        guide = docs.release_install({"bridge.tag": tag}, skill=skill)
        command = re.search(r"`([^`]*install\.ps1 -Ref [^`]+)`", guide)[1]
        assert command.startswith("powershell.exe -NoProfile -ExecutionPolicy Bypass -File ")
        prefix = "" if os.name == "nt" else "Set-Alias powershell.exe pwsh\n"
        result = subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", prefix + command],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0 and result.stdout.strip() == tag, result.stderr


def test_optional_client_download_has_a_recovery_row_in_the_exit_table():
    from dot_bridge.post_install import CODEX_DOWNLOAD_FAILED

    rows = docs.exit_codes_text().splitlines()
    row = next((line for line in rows if line.startswith(f"| `{CODEX_DOWNLOAD_FAILED}` |")), "")
    assert "dot_bridge post-install" in row and "download" in row


def move_blocks():
    guide = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    section = guide.split("**Move your work to another machine**", 1)[1].split("During measurement", 1)[0]
    return [textwrap.dedent(block) for block in re.findall(r"```powershell\n(.*?)\n *```", section, re.S)]


def test_moving_work_ends_the_old_machine_in_its_own_block():
    *moving, ending = move_blocks()
    assert ending.split() == ["dot_bridge", "compute", "down", "dev"]
    assert not any("compute down" in block for block in moving)
    steps = "\n".join(moving)
    assert "sha256sum -c" in steps and "diff /tmp/dot-bridge-move-dev.old.list" in steps


@pytest.mark.skipif(os.name == "nt" or not shutil.which("sha256sum"), reason="The lines run on a Linux machine.")
def test_moving_work_commands_tell_a_good_copy_from_a_bad_one(tmp_path):
    def local(word, machine):
        return re.sub("/workspace|/tmp", lambda found: str(tmp_path / machine) + found[0], word)

    def run(line):
        words = shlex.split(line)
        if words[2] == "copy":
            source, target = (operand.split(".dbr:") for operand in words[3:5])
            shutil.copy(local(source[1], source[0]), local(target[1], target[0]))
        if words[2] != "ssh":
            return ""
        argv = [local(word, words[3]) for word in words[5:]]
        return subprocess.run(argv, capture_output=True, text=True, check=True).stdout

    for name in ("dev", "dev-2"):
        (tmp_path / name / "workspace").mkdir(parents=True)
        (tmp_path / name / "tmp").mkdir()
        (tmp_path / name / "workspace/.dot-bridge-lease").write_text(name)
    (tmp_path / "dev/workspace/src").mkdir()
    (tmp_path / "dev/workspace/src/a file").write_text("work")
    (tmp_path / "dev/workspace/link").symlink_to("src/a file")
    *moving, _ = move_blocks()
    lines = "\n".join(moving).splitlines()
    said = "".join(run(line) for line in lines if "ls -la" not in line)
    assert said.count("SAME") == 2 and "NOT SAME" not in said
    copied = tmp_path / "dev-2/workspace/src/a file"
    copied.write_text("lost")
    assert "NOT SAME" in run(lines[-1])
    copied.write_text("work")
    (tmp_path / "dev-2/workspace/empty").mkdir()
    assert "NOT SAME" in run(lines[-1])
    copied.write_text("something else")
    assert "NOT SAME" in run(lines[-1])


def test_manual_move_single_folder_requires_two_lease_endpoints():
    from dot_bridge.compute_copy import endpoint

    example = re.search(r"For one folder, `dot_bridge compute copy ([^`]+)`", reference.COMPUTE)[1]
    no_leases = SimpleNamespace(records=lambda **_: {})
    ends = [endpoint(word, no_leases) for word in shlex.split(example)]
    assert [(end.kind, end.host) for end in ends] == [("lease", "dev.dbr"), ("lease", "dev-2.dbr")]


def test_lease_copy_examples_stay_on_leases_when_an_alias_disappears():
    from dot_bridge.compute_copy import endpoint

    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf8")
    operands = []
    for line in manual.splitlines():
        if "dot_bridge compute copy " in line:
            operands.extend(
                re.findall(r"(?:dev|other|build|\$\{first\}|\$\{name\})(?:\.dbr)?:/workspace/[\w.-]+", line)
            )
    assert operands
    no_leases = SimpleNamespace(records=lambda **_: {})
    for operand in operands:
        expanded = re.sub(r"\$\{\w+\}", "work-1", operand)
        assert endpoint(expanded, no_leases).kind == "lease", operand


def test_retirement_commands_use_the_source_handle_after_an_alias_collision():
    from dot_bridge import compute_replace_old, compute_session

    rows = {"env-" + "b" * 32: {"compute": {"alias": "dev-old"}}}
    original = "env-" + "a" * 32
    alias = compute_replace_old.old_name(rows, {"alias": "dev", "handle": original})
    rows[original] = {"compute": {"alias": alias}}
    manager = SimpleNamespace(records=lambda **_: rows, record=lambda handle: rows.get(handle))
    guide = (docs.BRIDGE / "compute-replace.md").read_text(encoding="utf8")
    targets = re.findall(r"`compute down (\S+) --yes`", guide.split("**What stays on NAME-old**")[1])
    assert targets
    for target in targets:
        if target == "CANDIDATE":
            continue
        lease = target.replace("SOURCE_HANDLE", original).replace("NAME", "dev")
        assert compute_session.resolve_handle(manager, lease) == original


def test_following_claude_document_removal_keeps_the_other_clients_files(isolated_env):
    from dot_bridge import cli

    home = isolated_env / ".codex"
    home.mkdir()
    for target in ["codex", "claude-code"]:
        assert cli.main(["install-skill", "--target", target]) == 0
    skill = "skills/dot-bridge/SKILL.md"
    codex = home / skill
    claude = isolated_env / ".claude" / skill
    assert codex.is_file() and claude.is_file()
    guide = docs.cli_text(SimpleNamespace(cli=doc_spec.commands())).split("4. To go back,", 1)[1].split("\n\n", 1)[0]
    command = re.findall(r"`dot_bridge ([^`]*--uninstall)`", guide)[-1]
    assert cli.main(shlex.split(command)) == 0
    assert codex.is_file() and not claude.exists()
