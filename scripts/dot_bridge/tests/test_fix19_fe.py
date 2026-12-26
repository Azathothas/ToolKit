# SPDX-License-Identifier: 0BSD
"""Offline checks for generated guides, worker instructions and MCP receipts."""

import io
import json
import locale
import platform
import re
from types import SimpleNamespace

import pytest
from PIL import Image
from test_fix_f import tool, wait_ready
from test_round2_core import PAIR
from test_round3_core import dispatcher as dispatcher

from dot_bridge import agent_spec as spec
from dot_bridge import agents, cli, doc_examples, doc_spec, docs, input_files, media, worker_plane
from dot_bridge.errors import ValidationError
from dot_bridge.install_mcp import DEFAULT_TOOL_TIMEOUT_SEC


@pytest.fixture(scope="module")
def catalog():
    return SimpleNamespace(tools=doc_spec.tools())


@pytest.fixture(scope="module")
def known(catalog):
    return docs.facts(catalog)


@pytest.fixture(scope="module")
def guide(known):
    return docs.fill_facts(spec.render_skill((docs.HERE / "delegation.md.in").read_text("utf8")), known)


def test_transport_permissions(known):
    parser = cli._build_parser()
    for command, flag in (("mcp", "disable"), ("serve", "enable")):
        attr = f"{flag}_destructive_tools"
        option = "--" + attr.replace("_", "-")
        assert not getattr(parser.parse_args([command]), attr)
        assert getattr(parser.parse_args([command, option]), attr)
        for text in (docs.toolgroups_text(known), docs.GUIDES["dot-bridge-compute"], docs.COMPUTE):
            assert option in text and "stdio" in text and "HTTP" in text


@pytest.mark.parametrize("args", [{}, {"prompt": "x"}, {"name": "x"}])
def test_solo_spawn_requires_both(catalog, args):
    with pytest.raises(ValidationError, match="name.*prompt"):
        doc_examples.validate_call(f"worker_spawn({json.dumps(args)})", catalog)


def test_batch_name_and_forms(catalog, guide):
    args = {"assignments": [{"name": "a" * 64, "prompt": "go"}]}
    doc_examples.validate_call(f"worker_spawn({json.dumps(args)})", catalog)
    doc_examples.validate_call('worker_spawn(name="abc",prompt="go")', catalog)
    assert agents.batch_name(args) == "a" * 58 + "-batch"
    for text in (docs.mcp_text(catalog).split("### worker_spawn\n")[1].split("### ")[0], guide):
        assert "58 characters" in text and "-batch" in text
        assert "Required inputs are `none`" not in text


def test_timeout_distinguishes_polling(guide):
    row = next(x for x in guide.splitlines() if x.startswith("| Host timeout"))
    assert str(DEFAULT_TOOL_TIMEOUT_SEC) in row
    assert "worker_wait" in row and "env_exec" in row and "raise" in row
    assert "Every tool returns" not in row


def test_install_branches(known):
    for text in (docs.requirements_text(known), docs.setup_text(known)):
        for term in (
            "DOT_RECORDER_CODEX",
            "DOT_BRIDGE_CODEX_BIN",
            "XDG_DATA_HOME",
            "without asking",
            "stops",
            "compatible",
            "GitHub",
            known["codex.minimum"],
        ):
            assert term in text
        assert "version first" not in text


def test_window_threshold(guide):
    assert "below 90%" in guide and "exactly 90%" in guide and "unconfirmed" in guide
    for actual in (None, 89999, 90000, 95000):
        mismatch = worker_plane.settings_mismatch({"context_window": 100000}, {"context_window": actual})
        assert bool(mismatch) == (actual == 89999)


def test_recorded_turn(guide):
    evidence = spec.limits(max_wait=30, page_chars=6000)["overhead_input_tokens"]
    assert evidence["estimate"] and evidence["fork_input_tokens"] == 33821
    assert "33821" in guide and "first turn" in guide and "33842" not in guide


def test_media_is_separate(guide):
    stream = io.BytesIO()
    Image.new("RGB", (320, 320)).save(stream, "PNG", compress_level=0)
    data = stream.getvalue()
    assert len(data) > spec.MAX_INLINE_TOTAL_BYTES
    input_files.prepare_inputs([input_files.InputFile("test.png", data, "image/png")], False)
    with pytest.raises(input_files.InputFileError):
        input_files.prepare_inputs([input_files.InputFile("test.txt", b"a" * len(data))], False)
    rows = dict(x.split("|")[1:3] for x in guide.splitlines() if x.startswith("| "))
    assert f"{spec.MAX_INLINE_TOTAL_BYTES // 1024} KiB" in rows[" Inline text "]
    for size in (media.MAX_FILE_BYTES, media.MAX_TOTAL_BYTES):
        assert f"{size // docs.MIB} MiB" in rows[" Media "]


def manuals(line):
    return {docs.BRIDGE / "README.md": line, docs.PROFILE / "README.md": ""}


@pytest.mark.parametrize(
    "line",
    [
        "Codex CLI 0.177.4.",
        "Codex CLI 0.177.3.",
        "The limit is 160.",
        "Preview up to 161 characters.",
        "The server offers eight tools.",
        "The limit is 161.",
        "The inline text cap is 257 KiB.",
        "Install Codex CLI >= 0.177.3.",
        "The full set includes thirteen tools.",
        "The first line contains up to 77 chars.",
    ],
)
def test_unmarked_facts(catalog, known, line):
    with pytest.raises(ValueError, match="README.md:1"):
        docs.check_facts(catalog, known, manuals(line))


@pytest.mark.parametrize("number", [7, 160, 161, 422, 6000])
def test_field_bound_is_local(known, number):
    schema = {
        "properties": {
            "timeout": {"maximum": 120, "description": f"Wait up to {number}."},
            "other": {"maximum": number},
        }
    }
    ad = json.dumps({"description": "Wait.", "inputSchema": schema})
    tool = doc_spec.Tool("worker_list", "dot-bridge", {ad: set()}, {})
    with pytest.raises(ValueError, match=f"description number {number}"):
        docs.check_facts(SimpleNamespace(tools={"worker_list": tool}), known, manuals(""))


@pytest.mark.parametrize(
    "marker",
    [
        "{fact:gone2}",
        "{fact:ty-po}",
        "{fact:missing",
        "<!--fact:x-->1",
        "<!--/fact-->",
        "<!--fact:x-->1<!--/fat-->",
        "<!--fact:x-->1<!--fact:x-->",
    ],
)
def test_malformed_marker_location(marker):
    fn = docs.fill_facts if marker.startswith("{") else docs.render_facts
    with pytest.raises(ValueError, match="source.md:2"):
        fn("Title\n" + marker, {"x": 1}, source="source.md")


def test_error_table_and_manual_sources():
    extracted = doc_spec.extract()
    outputs = dict(docs.outputs(extracted))
    facts = docs.facts(extracted)
    docs.check_facts(extracted, facts, outputs)
    docs.coverage(extracted, outputs)
    for path, blocks in docs.manuals(extracted):
        text = outputs[path]
        assert docs.sections(docs.render_facts(docs.manual_prose(text), facts), blocks) == text
    assert set(extracted.profile["GatewayEfforts"]) >= {"ultra", "persistent"}
    manual = outputs[docs.BRIDGE / "README.md"]
    section = manual.split("### Typed errors")[1].split("### ")[0].strip()
    table, note = section.split("\n\n", 1)
    assert all(line.startswith("|") for line in table.splitlines())
    assert "default guidance" in note and "| `registry_unavailable`" in table
    assert "| `unknown_id` |" in table and "persistent" in table
    assert "flags a difference" not in manual and "reports a different window" not in manual
    assert "| `name` | Required." not in manual
    assert "directory creation, each file and the marker" not in manual
    assert "split on commas, while" not in outputs[docs.PROFILE / "README.md"]


def test_guidance(guide):
    for phrase in re.split(r"(?<=[.!?])\s+|[|\n]", guide):
        assert len(phrase.split()) <= 25, phrase
    assert "default guidance" in guide and "the worker supports" in guide
    assert "`catalog_effort_hint`" in guide
    assert "Inspect failed_members and" not in guide and "follow next_call, and" not in guide
    assert "repeat close, or" not in guide and "wait for the turn to finish and repeat" not in guide
    for label in ("Staging connection", "Staging step", "Staging total", "Compaction", "Recap"):
        assert f"| {label} |" in guide


def test_wait_description_and_limits():
    wait = next(fields for name, _, fields, *_ in agents.specs(lambda *args: args, None) if name == "worker_wait")
    assert all(word in wait["include_text"]["description"] for word in ("total_bytes", "UTF-8"))
    assert (
        "capped_at_s"
        not in docs.manual_prose((docs.BRIDGE / "README.md").read_text("utf8")).split("### `worker_spawn`")[0]
    )


def test_listings_and_units(guide):
    assert "total_bytes" in spec.WAIT_TEXT_DESCRIPTION and "UTF-8" in spec.WAIT_TEXT_DESCRIPTION
    assert "file size" in guide and "total_bytes" in guide
    assert "turn 2" in guide and "turn 3" in guide
    for mode, listing in doc_spec.listings():
        if "/workers" not in mode:
            continue
        assert len(json.dumps({"tools": listing}).encode()) < 8192
        descriptions = {ad["name"]: ad["description"] for ad in listing}
        assert "session ended" in descriptions["worker_adopt"]
        for name in ("worker_send", "worker_result"):
            assert "batch" in descriptions[name] and "turn" in descriptions[name].lower()


def test_batch_receipts(dispatcher):
    d, _ = dispatcher
    start = tool(d, "spawn", name="pair", assignments=PAIR)["structuredContent"]
    assert start["turn_scope"] == "batch"
    wait_ready(d, ["pair"], all=True)
    for number, name in enumerate(("a", "b", "pair"), 2):
        args = dict(name=name, message="again", request_key="retry-" + name)
        for _ in range(2):
            receipt = tool(d, "send", **args)["structuredContent"]
            assert receipt["turn_scope"] == "batch" and receipt["turn"] == number
        wait_ready(d, [name], all=True)


@pytest.mark.parametrize(
    ("system", "encoding", "shell", "sep"), [("Windows", "cp1252", "cmd.exe", "\\"), ("Linux", "UTF-8", "sh", "/")]
)
def test_client_platform(monkeypatch, system, encoding, shell, sep):
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale: encoding)
    text = spec.client_platform()
    assert all(word in text for word in (system, encoding, shell, sep, "encoding explicitly"))
    assert len(text) < 180 and text == spec.client_platform()
    assert "encoding explicitly" in spec.QUESTION_RULE
