# SPDX-License-Identifier: 0BSD
"""Offline discovery, receipts and in-memory manuals for the worker tools."""

import json
import threading

import pytest
from test_agent_tools import long_waits
from test_fix_f import tool, wait_ready
from test_round3_core import dispatcher as dispatcher

from dot_bridge import agent_spec as spec
from dot_bridge import agents, cli, doc_spec, docs, mcp_stdio


@pytest.fixture(scope="module")
def guides():
    files = dict(docs.outputs(docs.extract()))
    return files[docs.SKILLS / "dot-bridge/SKILL.md"], files[docs.BRIDGE / "README.md"]


def test_rendered_skill_contract(guides):
    skill, _ = guides
    assert spec.render_skill(skill) == skill
    assert f"Tool spec `{agents.spec_hash()}`" in skill
    for code in spec.ERROR_CODES:
        assert f"`{code}`" in skill


def test_spawn_limits():
    for mode, listing in doc_spec.listings():
        if "/workers" in mode:
            ad = next(t for t in listing if t["name"] == "worker_spawn")
            assert "4 per spawn, 8 running per session, 2 starting per profile" in ad["description"]
            assert len(json.dumps({"tools": listing}).encode()) < 8192, mode
    guide = spec.server_instructions(allow_codex_credits=False, max_wait=30, page_chars=6000)
    assert "starts up to 8 workers" not in guide


def test_computer_recipes(guides):
    manual = guides[1]
    for cmd in ("register", "serve", "attach", "detach", "status"):
        assert f"### local-work {cmd}\n" in manual
        assert f"dot_bridge local-work {cmd}" in manual


def test_receipt_fields(dispatcher, guides):
    server, _ = dispatcher
    cap = tool(server, "capabilities")["structuredContent"]
    assert cap["confirmation_fields"] == {
        "compact": "confirmed",
        "batch": "assignments[].confirmed",
        "verbose": "settings.confirmed[<name>]",
    }
    for text in guides:
        assert "assignments[].confirmed" in text and "confirmation_fields" in text
    pair = [{"name": name, "prompt": "Review"} for name in ("edge", "copy")]
    tool(server, "spawn", name="pair", assignments=pair)
    wait_ready(server, ["pair"], all=True)
    # On a busy host the first member can be ready before the second one.
    for _ in range(40):
        page = tool(server, "result", name="pair", verbose=True)["structuredContent"]
        if page["status"] != "running":
            break
        tool(server, "wait", names=["pair"], timeout=1, all=True)
    assert page["confirmed"]
    for member in page["assignments"]:
        assert member["confirmed"] and page["settings"]["confirmed"][member["name"]]


def test_two_helper_example(guides):
    for text in guides:
        section = text.split("### worker_send\n")[1].split("### ")[0]
        for helper, turn in (("edge", 2), ("copy", 3)):
            assert f'worker_send(name="{helper}"' in section
            assert f'worker_result(name="{helper}", turn={turn})' in section
        assert "turn_scope=batch" in section


def test_interrupt_outcome(dispatcher):
    server, bundle = dispatcher
    entered, release = threading.Event(), threading.Event()
    fork = bundle.asb.fork_thread

    def hold(*args, **kwargs):
        entered.set()
        assert release.wait(8)
        return fork(*args, **kwargs)

    bundle.asb.fork_thread = hold
    try:
        tool(server, "spawn", name="slow", prompt="Review", request_key="first")
        assert entered.wait(5)
        queued = tool(server, "send", name="slow", message="Later")["structuredContent"]
        assert not tool(server, "send", name="slow", message="Replace", interrupt=True)["isError"]
    finally:
        release.set()
    with long_waits(server):
        wait = tool(server, "wait", names=["slow"], timeout=30)["structuredContent"]
    page = next(p for p in wait["ready"] if p["turn"] == 1)
    assert page["status"] == "cancelled"
    assert page["outcome"] == wait["outcome"] == "cancelled_by_request"
    result = tool(server, "result", name="slow", turn=1)
    assert not result["isError"]
    assert result["structuredContent"]["outcome"] == "cancelled_by_request"
    replay = tool(server, "spawn", name="slow", prompt="Review", request_key="first")
    assert replay["structuredContent"]["outcome"] == "cancelled_by_request"
    replaced = tool(server, "result", name="slow", turn=queued["turn"])["structuredContent"]
    assert replaced["follow_up"] == "dropped" and replaced["outcome"] == "cancelled_by_request"


def test_all_members_cancelled():
    parts = {"edge": "", "copy": ""}
    settings = {"confirmed": {name: dict(status="cancelled", error_code="cancelled") for name in parts}}
    page = agents._batch_failure({"id": "pair"}, 1, parts, settings)
    assert not mcp_stdio._reports_failure("worker_result", page)
    assert page["outcome"] == "cancelled_by_request"
    assert "failed" not in page["error"]


def test_mixed_wait_outcomes():
    cancelled = dict(status="cancelled", error_code="cancelled", partial=True, text="draft")
    failed = dict(status="failed")
    dropped = dict(status="cancelled", follow_up="dropped")
    recovered = dict(status="cancelled", recovered=True)
    wait = dict(ready=[cancelled, failed, dropped, recovered])
    assert not mcp_stdio._reports_failure("worker_wait", wait)
    assert cancelled["outcome"] == "cancelled_by_request"
    assert dropped["outcome"] != "cancelled_by_request"
    assert recovered["outcome"] != "cancelled_by_request"
    assert wait["outcome"] == failed["outcome"] == "worker_failure"


def test_window_table(dispatcher, guides):
    cap = tool(dispatcher[0], "capabilities")["structuredContent"]
    policy = cap["defaults"]["context_window"]
    assert [policy[key] for key in ("omit", "explicit_default", "integer")] == ["max", "standard", "explicit"]
    for text in guides:
        table = text.replace("`", "").split("| Policy | Requested | Effective |", 1)[1].split("\n\n")[0]
        assert "| max |" in table and "omit" in table
        assert '| standard | "default"' in table
        assert "| explicit |" in table and "integer" in table


def test_closed_key(dispatcher, guides):
    server, _ = dispatcher
    tool(server, "spawn", name="task", prompt="Review", request_key="first")
    wait_ready(server, ["task"])
    tool(server, "close", name="task")
    closed = tool(server, "send", name="task", message="again", request_key="first")["structuredContent"]
    assert closed["code"] == "closed_generation"
    assert "cannot reuse" in closed["error"] and closed["key_expires_at"] in closed["error"]
    retry = tool(server, "spawn", name="task", prompt="Review", request_key="first")["structuredContent"]
    assert retry["code"] == "request_key_retired"
    assert "closed" in retry["error"] and "cannot reuse" in retry["error"]
    for text in (*guides, spec.error_text("closed_generation"), spec.error_text("request_key_retired")):
        assert "reserves keys" not in text and "reserves old keys" not in text
        assert "cannot reuse" in text and "seven days" in text


def test_setup_gateway_and_quota_help(capsys):
    parser = cli._build_parser()
    help_text = " ".join(parser.format_help().split())
    assert "Check cloud configurations in the background when due" in help_text
    assert "env start --draft" in help_text and "only when the profile uses the Dot gateway" in help_text
    with pytest.raises(SystemExit) as exit_info:
        parser.parse_args(["gateway", "--help"])
    assert exit_info.value.code == 0
    assert "worker turns per profile" in " ".join(capsys.readouterr().out.split())
    quota = next(ad for _, listing in doc_spec.listings() for ad in listing if ad["name"] == "dot_quota")
    for text in (help_text, quota["description"]):
        assert "Codex credit windows from backend-api usage, ASB or response headers" in text
        assert "locally observed Dot worker and room signals" in text
        assert "Member or workspace scope is not measured" in text


def test_purposes():
    for mode, listing in doc_spec.listings():
        if "/workers" in mode:
            for ad in listing:
                purpose = ad["description"].splitlines()[0].split(".")[0]
                assert purpose.startswith(
                    ("Start", "Send", "List", "Collect", "Read", "Take", "Close", "Check", "Wait", "Archive")
                )


def test_timeout_wording(guides):
    assert "worker_list" in spec.ERROR_CODES["queue_timeout"]
    for text in (*guides, spec.error_text("turn_timeout"), spec.turn_timeout_text(2)):
        assert "approximate" in text and "model time" in text and "starts at admission" in text
    for text in guides:
        assert "timing: buffered" in text and "queue_timeout_s" in text
        assert f"{spec.QUEUE_TIMEOUT_DEFAULT_S} seconds" in text
        assert "requested_timeout_ms" in text and "timeout_overrun_ms" in text


def test_staging_and_delivery(dispatcher, guides):
    cap = tool(dispatcher[0], "capabilities", refresh=True)["structuredContent"]
    for text in (*guides, cap["managed_guidance"]):
        assert "exec_ready" in text and "inputs_ready" in text and "staging" in text
    for text in guides:
        assert "delivery=redelivered" in text and "delivery_pending" in text and "completion_id" in text
        for field in ("first_delivered_at", "first_delivered_by", "claimed_at", "claimed_by", "claimed=true"):
            assert field in text
        assert "cancelled_by_request" in text


def test_run_and_file_success(dispatcher, guides):
    cap = tool(dispatcher[0], "capabilities", refresh=True)["structuredContent"]
    assert cap["result_options"]["last_successful"].count("extract_files=true") == 1
    for text in (*guides, cap["result_options"]["last_successful"]):
        assert "last_successful" in text and "does not validate" in text
    for text in guides:
        section = text.split("### worker_result\n")[1].split("### ")[0]
        assert "last extractable" in section and "artifact_validation" in section
        assert "`last_successful=true` with `extract_files=true`" in section
