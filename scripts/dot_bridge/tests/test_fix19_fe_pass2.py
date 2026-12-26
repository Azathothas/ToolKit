# SPDX-License-Identifier: 0BSD
"""Offline pass-two checks for the published MCP interface and the manuals."""

import base64
import re
from unittest.mock import Mock

import pytest
from test_fix_f import tool
from test_round3_core import dispatcher as dispatcher

from dot_bridge import agent_spec as spec
from dot_bridge import docs, input_files, media
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import ProfileContext


@pytest.fixture(scope="module")
def rendered():
    return dict(docs.outputs(docs.extract()))


@pytest.fixture
def server(tmp_path):
    factory = Mock(side_effect=AssertionError("Validation must finish before client setup"))
    dispatcher = McpDispatcher(ProfileContext("docs", tmp_path, "docs"), client_factory=factory, result_root=tmp_path)
    try:
        yield dispatcher
    finally:
        dispatcher.close()
        factory.assert_not_called()


def spawn(server, **args):
    result = server.handle_message(
        {
            "id": 1,
            "method": "tools/call",
            "params": {"name": "worker_spawn", "arguments": {"name": "example", "prompt": "go", **args}},
        }
    )["result"]
    assert result["isError"]
    assert result["structuredContent"]["error"] in result["content"][0]["text"]
    return result["structuredContent"]


@pytest.mark.parametrize("mode", ["workers", "full", "legacy"])
@pytest.mark.parametrize("remote", [False, True])
def test_instructions_match_connection(tmp_path, mode, remote):
    d = McpDispatcher(
        ProfileContext("docs", tmp_path, "docs"),
        tool_set=mode,
        max_wait_seconds=7,
        max_result_chars=4321,
        allow_codex_credits=remote,
    )
    try:
        scope = "test" if remote else ""
        text = d.handle_message({"id": 1, "method": "initialize"}, scope=scope)["result"]["instructions"]
        listing = d.handle_message({"id": 2, "method": "tools/list"}, scope=scope)["result"]["tools"]
        tools = {entry["name"] for entry in listing}
        mentioned = set(re.findall(r"\b(?:worker|bridge|dot|env)_\w+", text))
        if remote and mode != "legacy":
            assert "write locally" in text
        if mode == "workers":
            assert spec.INDEX not in text and "Read this index" not in text
            assert mentioned == tools
            assert "7" in text and "4321" in text and len(text) < 950
            assert ("--mcp-result-root" in text) == remote
            assert ("--allow-codex-credits" in text) != remote
        elif mode == "full":
            assert text.count(spec.INDEX) == 1
            assert ("was started with --allow-codex-credits" in text) == remote
        else:
            assert "dot_delegate" in mentioned and mentioned <= tools
            assert spec.INDEX not in text
    finally:
        d.close()


def test_window_policy_and_number(rendered):
    for path in (docs.BRIDGE / "README.md", docs.SKILLS / "dot-bridge/SKILL.md"):
        text = rendered[path]
        assert "requested policy" in text
        assert "`window_policy`" in text and "`resolved_context_window`" in text
        assert "`max`" in text and "`standard`" in text
        assert "`windows`" in text and "`mixed`" in text
        assert "`settings.confirmed`" in text
        assert all(label in spec.WINDOW_POLICY for label in ("`explicit`", "`unknown`"))


def test_capabilities_describe_resolution(dispatcher):
    page = tool(dispatcher[0], "capabilities")["structuredContent"]
    help_text = page["defaults"]["context_window"]
    for name in ("dots_default_context_window", "window_policy", "resolved_context_window", "settings.confirmed"):
        assert name in help_text
    assert "Receipts report the effective window" not in help_text


def test_effort_refusals(rendered):
    for value in spec.WORKER_UNSUPPORTED_EFFORTS.values():
        assert "refuse" in value and "bridge_capabilities" in value
        assert "xhigh" not in value and "disabled" not in value
    assert "Dot workers do not support `ultra` or `persistent`" in rendered[docs.SKILLS / "dot-bridge/SKILL.md"]


def test_file_kinds_and_decoded_limits(rendered):
    limits = spec.limits(max_wait=7, page_chars=4321)["files"]
    assert limits["input_file_bytes"] == spec.MAX_INPUT_FILE_BYTES
    assert limits["input_total_bytes"] == spec.MAX_INPUT_TOTAL_BYTES
    for word in ("path", "inline", "base64", "decoded", "media", "managed"):
        assert word in limits["delivery"].lower()
    for path in (docs.BRIDGE / "README.md", docs.SKILLS / "dot-bridge/SKILL.md"):
        text = rendered[path]
        for row in ("Path text", "Inline text", "Base64", "Media"):
            line = next(line for line in text.splitlines() if line.startswith(f"| {row} |"))
            assert ("KiB" if row.endswith("text") else "MiB") in line


@pytest.mark.parametrize(
    "field,blob",
    [
        ("data_base64", {"path": "file.bin", "data_base64": "bad!"}),
        ("data", {"type": "image", "mimeType": "image/png", "data": "bad!"}),
        ("data", {"type": "audio", "mimeType": "audio/wav", "data": "bad!"}),
        ("resource.blob", {"type": "resource", "resource": {"blob": "bad!"}}),
    ],
)
def test_base64_location_and_recovery(server, field, blob):
    error = spawn(server, files=[{"path": "ok", "content": "a"}, blob])
    assert error["code"] == "invalid_media"
    assert f"files[1].{field}" in error["error"]
    assert "canonical base64" in error["error"] and "bad!" not in error["error"]
    assert "retry" in error["error"].lower()


def test_large_base64_keeps_status(monkeypatch):
    monkeypatch.setattr(media, "MAX_FILE_BYTES", 2)
    with pytest.raises(media.MediaError) as caught:
        input_files.read_inputs(None, [{"path": "file", "data_base64": "YWJj"}])
    assert caught.value.code == "media_too_large" and caught.value.status_code == 413
    assert "files[0].data_base64" in str(caught.value)


@pytest.mark.parametrize("source", ["path", "content", "base64"])
def test_direct_text_budget_includes_every_source(server, tmp_path, monkeypatch, source):
    monkeypatch.setattr(spec, "MAX_INLINE_TOTAL_BYTES", 3)
    data = "\xe9\xe9".encode()
    (tmp_path / "file").write_bytes(data)
    item = {"path": "file", "content": data.decode()} if source == "content" else "file"
    if source == "base64":
        item = {"path": "file", "data_base64": base64.b64encode(data).decode(), "mimeType": "text/plain"}
    error = spawn(server, files=[item])
    assert error["code"] == "input_file_refused"
    assert "UTF-8" in error["error"] and "3" in error["error"] and "4" in error["error"]
    assert "managed" in error["error"]


@pytest.mark.parametrize(
    "key,items",
    [
        ("files", [{"path": "a/x", "content": "ok"}, {"path": "A\\x", "data_base64": "YQ=="}]),
        ("files", [{"path": "attachment-2", "content": "ok"}, {"type": "resource", "resource": {"blob": "YQ=="}}]),
        ("outputs", ["a/x", "A\\x"]),
    ],
)
def test_duplicate_before_clients(server, key, items):
    error = spawn(server, environment="managed", **{key: items})
    assert error["code"] == "input_file_refused"
    assert f"{key}[0]" in error["error"] and f"{key}[1]" in error["error"]
    assert "duplicate" in error["error"].lower()


def test_monthly_usage_explained(rendered):
    for path in [docs.BRIDGE / "README.md", *(docs.SKILLS / name / "SKILL.md" for name in docs.OWNERS)]:
        text = rendered[path]
        assert 'provider display name is "Dot Bridge"' in text
        assert "API list price for the same tokens" in text
        assert "display only" in text and "Dot credits" in text and "The estimate gives no remaining balance." in text
        assert "Dot Bridge (estimated USD)" not in text
