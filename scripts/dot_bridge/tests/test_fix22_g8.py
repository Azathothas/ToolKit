# SPDX-License-Identifier: 0BSD
"""Offline contracts for worker discovery, guidance and package recipes."""

import json
import shlex
import shutil
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from test_fix20_g2a import _failure
from test_fix21_k1 import SEND, interrupted, terminal
from test_fix_f import server, tool, wait_ready
from test_qa_blind_fixes import write_catalog
from test_round3_core import dispatcher as dispatcher
from test_w3_c import managed as managed

from dot_bridge import agent_spec as spec
from dot_bridge import capability_cache, doc_spec, docs, documentation
from dot_bridge.result_files import extract_files


@pytest.fixture(scope="module")
def guides():
    files = dict(docs.outputs(docs.extract()))
    return (
        files[docs.BRIDGE / "README.md"],
        files[docs.SKILLS / "dot-bridge/SKILL.md"],
        files[docs.SKILLS / "dot-bridge-compute/SKILL.md"],
    )


def test_result_switches_and_budget():
    for mode, tools in doc_spec.listings():
        if "/workers" not in mode:
            continue
        assert len(json.dumps({"tools": tools}).encode()) < 8192, mode
        result = next(t for t in tools if t["name"] == "worker_result")
        description, fields = result["description"], result["inputSchema"]["properties"]
        for word in ("turn", "member", "batch", "pages", "eof"):
            assert word in description, mode
        assert "finished" in fields["last_completed"]["description"] and "last_successful" in fields
        assert "read" in fields["ack"]["description"] and "next_offset" in fields["offset"]["description"]
        if "save_to" in fields:
            assert "page" in fields["save_to"]["description"]
        caps = next(t for t in tools if t["name"] == "bridge_capabilities")
        assert "refresh=true" in caps["description"]


def test_worker_file_instructions(dispatcher):
    server, bundle = dispatcher
    tool(server, "spawn", name="files", prompt="Return a file named report.txt")
    wait_ready(server, ["files"])
    preamble = bundle.asb.updates[0]["developer_instructions"]
    assert "one complete block per relative path" in preamble
    assert "=== FILE: path (base64) ===" in preamble
    assert "=== END FILE ===" in preamble
    assert ("b.bin", b"\x00") in extract_files(preamble)


def test_summary_and_full_details(dispatcher, tmp_path, monkeypatch):
    server, _ = dispatcher
    names = [spec.DEFAULT_MODEL, *(f"model-{i}" for i in range(9))]
    rows = [
        dict(
            slug=name,
            supported_reasoning_levels=["low", "medium", "high", "xhigh"],
            default_reasoning_level="low",
            context_window=272000,
            max_context_window=872000,
        )
        for name in names
    ]
    write_catalog(tmp_path / "home", rows)
    monkeypatch.setattr(dispatcher[1].backend, "get_wham_models", lambda **kw: {"models": rows}, raising=False)
    monkeypatch.setattr(server.team, "_skill_advisories", lambda: {})
    monkeypatch.setattr(
        capability_cache,
        "capability_snapshot",
        lambda *a, **kw: dict(
            quota=dict(allowed=True),
            fork_sources=1,
            cloud_configs=dict(managed=True, offline=False),
            cache=dict(refreshing=False, age_s=1, cloud_config_last_known=dict(offline=dict(state="ready", age_s=120))),
            cloud_config_last_known=dict(offline=dict(state="ready", age_s=120)),
        ),
    )
    summary = tool(server, "capabilities")["structuredContent"]
    assert "freshness" not in summary
    raw = json.dumps({k: v for k, v in summary.items() if k != "freshness"})
    extra_models = [m for m in summary["models"] if m["model"] != spec.DEFAULT_MODEL]
    assert len(raw) - sum(len(json.dumps(m)) + 2 for m in extra_models) < 4000
    assert "`" not in raw and "| Policy |" not in raw
    assert "cloud_config_last_known" not in raw
    assert not any(k.startswith(("cloud_", "managed_")) for k in summary)
    assert summary["defaults"]["context_window"]["omit"] == "max"
    assert summary["defaults"]["context_window"]["default"] == "max"
    assert summary["defaults"]["context_window"]["explicit_default"] == "standard"
    assert "refresh=true" in summary["details"]
    assert names == summary.get("model_names", [m["model"] for m in summary["models"]])
    full = tool(server, "capabilities", refresh=True)["structuredContent"]
    assert [m["model"] for m in full["models"]] == names
    assert len(json.dumps(full["freshness"])) <= 550
    assert full["models"] == summary["models"]
    assert full["defaults"] == summary["defaults"]
    for k in (
        "managed_slot",
        "managed_guidance",
        "cloud_configs",
        "cloud_config_state",
        "cloud_config_help",
        "cloud_config_last_known",
        "result_options",
        "return_formats",
    ):
        assert k in full
    assert full["gpu"] == dict(selection="unsupported", measured_base="none", current="unknown")
    monkeypatch.setattr(server.team._models, "cache_age", lambda home: 36000)
    stale = tool(server, "capabilities")["structuredContent"]
    assert stale["status"] == "ready" and "models" in stale["stale"] and not stale.get("next_call")
    monkeypatch.setattr(server.team._models, "cache_age", lambda home: None)
    unknown = tool(server, "capabilities")["structuredContent"]
    assert unknown["status"] == "ready" and "models_age_s" in unknown["unknown"]
    retry = tool(server, "capabilities", refresh=True)["structuredContent"]
    assert retry["next_call"] is None and not retry["retryable"]


def test_incomplete_checks(dispatcher, monkeypatch):
    server, _ = dispatcher
    snapshot = dict(
        quota=None, fork_sources=None, cloud_configs=dict(managed=None, offline=None), cache=dict(refreshing=True)
    )
    monkeypatch.setattr(capability_cache, "capability_snapshot", lambda *a, **kw: snapshot)
    summary = tool(server, "capabilities")["structuredContent"]
    assert summary["status"] == "pending"
    assert summary["fork_seed"]["state"] == "unknown"
    assert summary["next_call"] == {"tool": "bridge_capabilities", "arguments": {"refresh": True}}
    snapshot["cache"]["refreshing"] = False
    snapshot["cloud_configs"] = {"managed": "unknown"}
    full = follow(server, summary)
    assert full["next_call"] is None and not full["retryable"]
    assert "doctor" in full["suggested_action"]
    assert full["status"] == "partial" and "cloud_configs" in full["unknown"]
    assert full["cloud_config_state"] == {"managed": "unknown", "offline": "unknown"}


def follow(client, receipt, **extra):
    step = receipt["next_call"]
    return tool(client, step["tool"].partition("_")[2], **(step["arguments"] | extra))["structuredContent"]


@pytest.mark.parametrize("fallback", [True, False])
def test_refresh_resolution(dispatcher, tmp_path, monkeypatch, fallback):
    client, bundle = dispatcher
    rows = [dict(slug=spec.DEFAULT_MODEL, default_reasoning_level="low")]
    write_catalog(tmp_path / "home", rows)
    monkeypatch.setattr(
        bundle.backend, "get_wham_models", lambda **kw: {"models": [] if fallback else rows}, raising=False
    )

    def probe(*args, refresh):
        return dict(
            quota={"allowed": True},
            fork_sources=1,
            cloud_configs={"managed": True, "offline": False},
            cache={"age_s": 1, "refreshing": not refresh},
        )

    monkeypatch.setattr(capability_cache, "capability_snapshot", probe)
    summary = tool(client, "capabilities")["structuredContent"]
    assert summary["status"] == "ready" and not summary.get("next_call")
    detailed = tool(client, "capabilities", refresh=True)["structuredContent"]
    assert not detailed.get("next_call")
    if fallback:
        assert detailed["models_source"] == "local_cache"
        assert detailed["status"] == "partial" and "live_catalog" in detailed["unknown"]
        assert not detailed["retryable"] and "doctor" in detailed["suggested_action"]
    else:
        assert detailed["models_source"] == "live"
        assert "unknown" not in detailed and "suggested_action" not in detailed


def test_fork_sample():
    overhead = spec.limits(max_wait=30, page_chars=6000)["overhead_input_tokens"]
    assert overhead["estimate"] and overhead["fork_input_tokens"] == 33821
    assert all(term in overhead["measured"] for term in ("first turn", "fork", "inherited", "2026-12-14"))
    assert "context.first_input_tokens" in overhead["check"]


@pytest.mark.parametrize("target,filename", [("codex", "AGENTS.md"), ("claude-code", "CLAUDE.md")])
def test_conditional_upgrade(tmp_path, target, filename):
    hint = documentation.bundle(target)[filename]
    assert "ordinary local work" in hint and len(hint.splitlines()) <= 7
    assert hint.index("Before delegation") < hint.index("bridge_capabilities")
    for mode in ("workers", "full"):
        guide = spec.server_instructions(allow_codex_credits=False, max_wait=30, page_chars=6000, tool_set=mode)
        assert guide.index("delegation") < guide.index("bridge_capabilities")
    path = tmp_path / filename
    old = documentation.stamped(
        "<!-- dot_bridge:begin -->\nRead this index before choosing a tool.\n<!-- dot_bridge:end -->\n"
    )
    documentation.reconcile(tmp_path, {filename: old}, documentation.LEGACY, documentation.LEGACY_HINT)
    path.write_text("Local guidance\n" + old + "Footer\n", encoding="utf8", newline="\n")
    documentation.reconcile(tmp_path, {filename: hint}, documentation.LEGACY, documentation.LEGACY_HINT)
    assert path.read_text("utf8") == "Local guidance\n" + hint + "Footer\n"


def test_claude_conflict_guidance(guides, capsys):
    from dot_bridge import cli

    with pytest.raises(SystemExit) as exit_info:
        cli._build_parser().parse_args(["use", "--help"])
    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "dot_bridge use --help" in guides[0]
    from dot_bridge import claude, registry

    for name in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_FOUNDRY",
    ):
        assert name in help_text and name in registry.ENVIRONMENT and claude._competing(name)


def test_unattended_decisions(dispatcher, tmp_path, guides):
    owner, bundle = dispatcher
    tool(owner, "spawn", name="job", prompt="Review")
    result = wait_ready(owner, ["job"])[0]
    other = server(tmp_path, bundle, allow_codex=False)
    try:
        pin = result["completion_id"]
        assert wait_ready(other, ["job"])[0]["delivery"] == "redelivered"
        claims = [
            tool(client, "result", name="job", ack=True, expected_completion_id=pin)["structuredContent"]
            for client in (other, owner)
        ]
        assert all(page["acknowledged"] for page in claims)
        assert [page["claimed"] for page in claims] == [True, False]
    finally:
        other.close()
    for text in guides[:2]:
        table = text.split("**Unattended decisions**", 1)[1].split("### ", 1)[0]
        for action in ("Wait", "Recover", "Retry", "Deliver", "Close"):
            assert f"| {action} |" in table
        assert "Another session can collect and claim" in table
        assert "drop queued sends" in table and "workspace" in table and "claimed=true" in table
        assert "request_key_reusable=true" in table and "retry_safe=true" in table
        assert "Export" in table and "each completed turn" in table


def test_dropped_send_after_owner_exit(dispatcher, monkeypatch, guides):
    # QA7 calls 176-206. Recover an admitted turn beside an unsent follow-up.
    client, bundle = dispatcher
    _, _, req = interrupted(dispatcher, monkeypatch, queued=True)
    bundle.asb.listed_turns[req["thread"]] = [terminal(req["turn"])]
    adoption = tool(client, "adopt", name="team")["structuredContent"]
    assert adoption["recovery_summary"]["dropped"] == [2]
    ready = wait_ready(client, ["team"], n=2)
    dropped = next(row for row in ready if row["turn"] == 2)
    assert dropped["retry_safe"] and dropped["retryable"] and dropped["request_key_reusable"]
    follow(client, dropped, **SEND)
    assert wait_ready(client, ["team"])[0]["status"] == "completed"
    old = tool(client, "result", name="team", turn=2)["structuredContent"]
    assert old["superseded_by"] == 3 and not old["retryable"]
    assert not old["retry_safe"] and old["next_call"] == dict(
        tool="worker_result", arguments=dict(name="team", turn=3, expected_generation_id=old["generation_id"])
    )
    assert follow(client, old)["status"] == "completed"
    assert "Never replay unknown or superseded work" in guides[1]


def test_terminal_wait(dispatcher, guides):
    # QA7 calls 350-361. A delivered timeout cannot send a supervisor back to wait.
    client = _failure(dispatcher, "turn_timeout", "admitted", "")
    receipt = tool(client, "result", name="team", turn=1)["structuredContent"]
    assert receipt["terminal_state"] == "timeout_empty" and receipt["next_call"] is None
    assert not receipt["retryable"]
    assert "terminal result with null `next_call`" in guides[1]


def test_export_before_close(tmp_path, managed, monkeypatch, guides):
    # QA7 calls 524, 560-566. A prior claim survives owner exit and proves nothing about current bytes.
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    with closing(server(tmp_path, managed, result_root=tmp_path)) as owner:
        tool(
            owner,
            "spawn",
            name="job",
            prompt="prepare",
            environment="managed",
            allow_writes=True,
            files=[dict(path="checkpoint", content="original")],
            outputs=["checkpoint"],
        )
        page = wait_ready(owner, ["job"])[0]
        pin = dict(name="job", ack=True, expected_completion_id=page["completion_id"])
        assert tool(owner, "result", **pin)["structuredContent"]["claimed"]
        row = owner.team._load(owner.team._path("job"))
        item = row["captures"]["1"]["job"]["items"]["checkpoint"]
        blob = owner.team.artifacts._blob(row["id"], 1, item)
        blob.write_bytes(b"corrupt")
        workspace = next(iter(managed.asb.files.values()))
        workspace["/workspace/checkpoint"] = b"later"
    with closing(server(tmp_path, managed, result_root=tmp_path)) as peer:
        adoption = tool(peer, "adopt", name="job")["structuredContent"]
        assert adoption["recovery_summary"]["files_to_rescue"]
        blocked = tool(peer, "close", name="job")["structuredContent"]
        assert blocked["status"] == "outputs_incomplete" and not managed.asb.stopped
        workspace["/workspace/checkpoint"] = b"original"
        exported = follow(peer, blocked)
        assert (tmp_path / exported["written"][0]["path"]).read_bytes() == b"original"
        assert not tool(peer, "result", **pin)["structuredContent"]["claimed"]
        assert tool(peer, "close", name="job")["structuredContent"]["status"] == "closed"
        assert len(managed.asb.added) == 1
    assert "A claim alone cannot prove file delivery" in guides[1]


def test_page_scope(guides):
    for guide in guides[:2]:
        assert "save_scope: page_only" in guide and "save_scope: full_answer" in guide
        assert "eof=false" in guide and "next_offset" in guide and "eof=true" in guide
        assert "extract_files" in guide and "whole answer" in guide


def test_effort_paths(guides):
    manual, skill, _ = guides
    for guide in (manual, skill):
        assert "Fresh `post-install` leaves effort unpinned" in guide
        assert "`setup-profile` and remote setup pin `xhigh`" in guide
        assert "`--default-effort`, then `DOT_BRIDGE_DEFAULT_EFFORT`" in guide
    assert "normally `xhigh`" not in manual
    assert "`low` and `catalog default`" in manual


def test_managed_inventory(guides):
    manual, _, cloud = guides
    for text in (manual, cloud, (docs.BRIDGE / "cloud_worker/README.md").read_text("utf8")):
        for term in (
            "rootless Docker",
            "Compose",
            "/run/codex-docker/docker.sock",
            "guest-local",
            "vfs",
            "docker system df",
            "df -h /workspace",
            "no GPU",
            "--index-url https://download.pytorch.org/whl/cpu",
            "docker run --rm",
            "rootbox --image",
            "playwright test",
        ):
            assert term in text


def test_package_recipe(guides, tmp_path):
    worker = docs.BRIDGE / "cloud_worker"
    skill = (worker / "skills/cloud-worker-ops/SKILL.md").read_text("utf8")
    line = next(line for line in skill.splitlines() if line.startswith("rootbox sh -ec "))
    assert line in guides[0] and line in guides[2]
    assert "rootbox apt-get update" not in skill
    args = shlex.split(line)
    assert args[:3] == ["rootbox", "sh", "-ec"]
    assert args[3].split(" && ") == [
        "apt-get update",
        "apt-get install -y jq",
        "jq --version > /workspace/jq-version.txt",
    ]
    if bash := shutil.which("bash"):
        # A fake, disposable Docker container keeps apt state only inside this subshell.
        docker = tmp_path / "docker"
        docker.write_text(
            """#!/bin/bash
    if [[ $1 == info ]]; then exit 0; fi
    [[ $1 == run && $2 == --rm ]] || exit 1
    apt-get() {
        if [[ $1 == update ]]; then updated=yes; return; fi
        [[ $updated == yes && $3 == jq ]] || return 1
        installed=yes
    }
    jq() { [[ $installed == yes ]] && echo verified; }
    export -f apt-get jq
    bash "${@: -2}"
""",
            newline="\n",
            encoding="utf8",
        )
        docker.chmod(0o755)
        runner = 'PATH="$PWD:$PATH" bash "$1" --image test sh -ec "$2"'
        subprocess.run(
            [bash, "-c", runner, "test", Path(worker / "rootbox").as_posix(), args[3].replace("/workspace/", "./")],
            check=True,
            cwd=tmp_path,
            timeout=10,
        )
        assert (tmp_path / "jq-version.txt").read_text().strip() == "verified"
