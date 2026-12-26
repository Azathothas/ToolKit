# SPDX-License-Identifier: 0BSD
"""Offline checks for 0.1.4 worker discovery, prompts and generated guidance."""

import json

import pytest
from test_fix_f import tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_worker_plane import notif

from dot_bridge import agent_spec as spec
from dot_bridge import agents, doc_spec, docs
from dot_bridge.result_files import extract_files, file_blocks


@pytest.fixture(scope="module")
def rendered():
    files = dict(docs.outputs(docs.extract()))
    return files[docs.SKILLS / "dot-bridge/SKILL.md"], files[docs.BRIDGE / "README.md"]


def test_batch_default():
    description = spec.spawn_description()
    assert "<first assignment>-batch" in description
    assert agents.batch_name({"assignments": [{"name": "docs"}]}) == "docs-batch"


def test_discovery_once():
    for mode, listing in doc_spec.listings():
        if "/workers" not in mode:
            continue
        assert len(json.dumps({"tools": listing}).encode()) < 8192, mode
        guide = spec.server_instructions(
            allow_codex_credits="+credits" in mode, max_wait=30, page_chars=6000, remote_files=mode.startswith("http")
        )
        assert guide.count("Dot credits are the default") == 1
        assert guide.count("Check bridge_capabilities") == 1
        assert len(guide) < 540  # Some clients prepend this to every description.
        for ad in listing:
            assert "Dot credits are the default" not in ad["description"]
            assert "bridge_capabilities for" not in ad["description"]


def test_worker_options(rendered):
    skill, manual = rendered
    assert "32000" not in skill
    assert skill.index("## Negotiated MCP tools") < skill.index("## Gateway commands")
    for text in (skill, manual):
        assert f'"context_window": {spec.DOTS_CONTEXT_WINDOW_MIN}' in text
        assert "gateway host" in text and "client" in text


@pytest.mark.parametrize("surface", ["FILE_EXAMPLE", "QUESTION_RULE"])
def test_file_examples(surface):
    text = getattr(spec, surface)
    assert "=== END FILE (no final newline) ===" in text
    assert "```" not in text and "(base64) ===" in text
    assert extract_files(text) == [("hello.py", "print(1)\n"), ("b.bin", b"\0")]


def test_advertised_base64_labels(dispatcher):
    server, _ = dispatcher
    examples = tool(server, "capabilities", refresh=True)["structuredContent"]["return_formats"]["base64"]
    for label in ("path", "file", "filename"):
        header = f"```base64 {label}="
        example = next(block for block in examples if block.startswith(header))
        assert isinstance(extract_files(example)[0][1], bytes)
        assert f"`{label}=`" in docs.worker_help("worker_result")


def test_rendered_file_examples(rendered):
    for text in rendered:
        section = text.split("### worker_result\n")[1].split("### ")[0]
        assert "=== FILE: hello.py ===" in section and "=== FILE: b.bin (base64) ===" in section
        assert "literal FILE" in text and "base64" in text


def test_one_line_examples(rendered):
    skill, _ = rendered
    examples = skill.split("below represents a line break.\n\n")[1].split("\n\n")[0]
    assert "- Attached image - " in examples
    blocks = []
    for line in examples.splitlines():
        code = line.split(" - ", 1)[1].split("` copies the original bytes")[0]
        if line.startswith("- Attached image"):
            original = b"\x89PNG\r\n\x1a\n"
            image = file_blocks(code[1:].replace("\\n", "\n"), input_image={"photo.png": original}.__getitem__)
            assert image[0].path == "copy.png" and image[0].content == original
            continue
        block = code[5:-5] if code.startswith("```` ") else code[1:-1]
        blocks.append(block.replace("\\n", "\n"))
    assert [extract_files(block)[0][1] for block in blocks] == ["hi\n", "hi\n", b"\0", b"\0", "hi"]


def test_turn_clock(rendered):
    for name, _, fields, *_ in agents.specs(lambda *args: args, None):
        if name in ("worker_spawn", "worker_send"):
            assert "admission" in fields["timeout_s"]["description"]
    for text in (*rendered, spec.error_text("turn_timeout")):
        assert "starts at admission" in text


def test_timeout_receipt(dispatcher):
    server, bundle = dispatcher
    bundle.asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="draft")
    ]
    tool(server, "spawn", name="slow", prompt="hello", timeout_s=1)
    page = wait_ready(server, ["slow"])[0]
    assert page["error_code"] == "turn_timeout"
    assert "starts at admission" in page["error"] and "worker_result" not in page["error"]


def test_draft_recovery(rendered):
    for text in (*rendered, spec.error_text("stream_lost"), spec.error_text("turn_timeout")):
        assert "allow_partial=true" in text and "save_to" in text


def test_admission_guidance(rendered):
    for text in (*rendered, spec.error_text("backend_error"), spec.error_text("timeout_error")):
        assert "submission=unknown" in text and "worker_wait" in text
    for code in ("backend_error", "timeout_error", "asb_rpc_error"):
        assert "Retry once" not in spec.error_text(code)


def test_result_guidance(rendered):
    for text in rendered:
        for phrase in ("isError", "rpc_failure", "worker_failure", "usable_draft", "page only", "expected_files"):
            assert phrase in text


def test_new_errors():
    for code, action in (("closed_generation", "worker_spawn"), ("file_type_mismatch", "worker_send")):
        assert action in spec.error_text(code)
    assert "seven days" in spec.error_text("closed_generation")


def test_recovery_and_file_guidance(rendered):
    for text in rendered:
        section = text.split("### worker_result\n")[1].split("### ")[0]
        for phrase in ("later_turns", "next_call", "total_chars", "filter", "filename=", "base64", "source_span"):
            assert phrase in section
        assert "UTF-16" in text and "UTF-32" in text and "UTF-8" in text
        assert "key_expires_at" in text and "interrupt=true" in text
        assert "total_chars - 1" in section and "distinct from every extracted path" in section
        assert "base64 text in `content`" in text and "raw answer" in section


def test_worker_guidance(rendered):
    for text in rendered:
        for phrase in (
            "catalog_effort_hint",
            "ack=true",
            "undelivered",
            "last_successful=true",
            "save_scope",
            "extract_scope",
            "unread_results",
            "queue_estimate_s",
            "valid_names",
            "first_line",
            "total_bytes",
            "running_now",
            "acquiring_now",
            "queued_now",
            "cloud_config_last_known",
            "Collect outstanding results",
            "timing_scope",
            "separate startup budget",
        ):
            assert phrase in text
        assert "catalog_default_effort" not in text
