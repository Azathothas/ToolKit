# SPDX-License-Identifier: 0BSD
"""Exercise named workers against a deterministic ephemeral transport.

These are backend=codex workers (Codex credits), so every server here opts in explicitly; the credit
policy itself is covered in test_credit_policy.py."""

import json
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from dot_bridge.agent_spec import worker_tool
from dot_bridge.errors import BackendError
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import resolve_profile


def client(home, name, bundle):
    server = McpDispatcher(
        resolve_profile(codex_home=home),
        client_factory=lambda ctx: bundle,
        tool_set="workers",
        max_wait_seconds=2,
        max_result_chars=3000,
        allow_codex_credits=True,
    )
    init = server.handle_message(
        {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": name, "version": "1"}}}
    )
    listing = server.handle_message({"id": 2, "method": "tools/list"})["result"]
    assert len(json.dumps(listing).encode()) < 8192
    assert len(listing["tools"]) == 8
    assert "dot_send" not in init["result"]["instructions"]
    return server


def call(d, action, **args):
    if action == "spawn":
        args.setdefault("backend", "codex")
    msg = {"id": 3, "method": "tools/call", "params": {"name": worker_tool(action), "arguments": args}}
    return d.handle_message(msg)["result"]


@contextmanager
def long_waits(d):
    """Allow worker_wait(all=true) 30 seconds instead of two. At its limit it hands out what is ready by then."""
    with patch.dict(d._tools["worker_wait"].properties["timeout"], maximum=30), patch.object(d.team, "max_wait", 30):
        yield


@pytest.fixture
def bundle():
    b = Mock()
    b.sessions.model_resolver.resolve.return_value = ("gpt-6.3-astra", "medium", 872000)
    b.sessions.model_resolver.get_catalog.return_value = []

    def run(prompt, **kw):
        assert not kw["archive_after"]
        kw["on_thread_ready"]("worker-thread")
        return SimpleNamespace(
            status="completed", text="A" * 100000 if prompt == "one" else "two", usage={}, turn_id="t"
        )

    b.asb.run_turn.side_effect = run
    return b


def test_shared_inbox_archive_retry_and_restart(tmp_path, bundle):
    a = client(tmp_path, "first", bundle)
    b = client(tmp_path, "second", bundle)
    args = dict(name="alpha", prompt="one", ephemeral=True, request_key="once")
    assert not call(a, "spawn", **args)["isError"]
    assert not call(a, "spawn", **args)["isError"]
    assert call(b, "spawn", name="alpha", prompt="other")["structuredContent"]["code"] == "name_in_use"
    assert call(b, "close", name="alpha")["structuredContent"]["code"] == "not_owner"
    for server in [a, b]:
        result = call(server, "wait", names=["alpha"], timeout=2)
        assert result["content"][0]["text"] == "A" * 3000
        assert not call(server, "wait", names=["alpha"], timeout=0)["structuredContent"]["ready"]
    assert bundle.asb.run_turn.call_count == 1
    assert bundle.asb.run_turn.call_args.kwargs["ephemeral"] is True
    a.close()
    assert not call(b, "adopt", name="alpha")["isError"]
    assert call(b, "result", name="alpha", offset=99000)["content"][0]["text"] == "A" * 1000
    assert not call(b, "send", name="alpha", message="next")["isError"]
    assert call(b, "wait", timeout=2)["content"][0]["text"] == "two"
    assert bundle.asb.run_turn.call_args.kwargs["thread_id"] == "worker-thread"
    # Seeing the last page did not deliver the gap after the first page.
    page = call(b, "close", name="alpha")["structuredContent"]
    assert page["status"] == "unread_results"
    for offset in range(3000, 100000, 3000):
        step = page["next_call"]
        assert step["tool"] == "worker_result" and step["arguments"]["offset"] == offset
        page = call(b, "result", **step["arguments"])["structuredContent"]
        assert page["text"] == "A" * min(3000, 100000 - offset)
    assert page["eof"]
    bundle.asb.archive_thread.side_effect = BackendError("offline")
    assert call(b, "close", name="alpha")["isError"]
    assert call(b, "list")["structuredContent"]["agents"]
    bundle.asb.archive_thread.side_effect = None
    assert not call(b, "close", name="alpha")["isError"]
    assert not call(b, "list")["structuredContent"]["agents"]
    b.close()


def test_queued_follow_up_uses_original_thread_once(tmp_path, bundle):
    a = client(tmp_path, "first", bundle)
    started, finish = threading.Event(), threading.Event()
    orig = bundle.asb.run_turn.side_effect

    def run(prompt, **kwargs):
        if prompt == "first":
            started.set()
            assert finish.wait(3)
        return orig(prompt, **kwargs)

    bundle.asb.run_turn.side_effect = run
    call(a, "spawn", name="alpha", prompt="first", ephemeral=True)
    assert started.wait(1)
    args = dict(name="alpha", message="next", request_key="second")
    assert call(a, "send", **args)["structuredContent"]["status"] == "queued"
    call(a, "send", **args)
    finish.set()
    result = call(a, "wait", timeout=2, all=True)["structuredContent"]
    assert [r["turn"] for r in result["ready"]] == [1, 2]
    assert bundle.asb.run_turn.call_count == 2
    assert bundle.asb.run_turn.call_args.kwargs["thread_id"] == "worker-thread"
    call(a, "close", name="alpha")
    a.close()


def test_archive_does_not_block_reads(tmp_path, bundle):
    a = client(tmp_path, "first", bundle)
    b = client(tmp_path, "second", bundle)
    call(a, "spawn", name="alpha", prompt="first", ephemeral=True)
    call(a, "wait", timeout=2)
    entered, release = threading.Event(), threading.Event()

    def archive(thread):
        entered.set()
        assert release.wait(3)

    bundle.asb.archive_thread.side_effect = archive
    t = threading.Thread(target=call, args=(a, "close"), kwargs={"name": "alpha"})
    t.start()
    try:
        assert entered.wait(1)
        assert call(b, "list")["structuredContent"]["agents"][0]["status"] == "archiving"
    finally:
        release.set()
        t.join(4)
        a.close()
        b.close()


def test_cancel_wait_only_and_validate(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    started, finish = threading.Event(), threading.Event()
    orig = bundle.asb.run_turn.side_effect

    def run(prompt, **kwargs):
        started.set()
        assert finish.wait(5)
        assert not kwargs["cancel_event"].is_set()
        return orig(prompt, **kwargs)

    bundle.asb.run_turn.side_effect = run
    for invalid in (dict(workspace="write"), dict(profile="other"), dict(effort="bogus")):
        assert call(a, "spawn", name="alpha", prompt="one", **invalid)["isError"]
    call(a, "spawn", name="alpha", prompt="one", ephemeral=False)
    assert started.wait(2)
    assert bundle.asb.run_turn.call_args.kwargs["ephemeral"] is False
    notified = threading.Event()
    result = []

    def wait():
        result.append(
            a.handle_message(
                {
                    "id": "wait",
                    "method": "tools/call",
                    "params": {"name": "worker_wait", "_meta": {"progressToken": 1}, "arguments": {"timeout": 2}},
                },
                emit_notification=lambda msg: notified.set(),
            )
        )

    thread = threading.Thread(target=wait)
    thread.start()
    assert notified.wait(1)
    a.cancel_request("wait")
    thread.join(2)
    finish.set()
    assert result[0]["error"]["code"] == -32800
    with long_waits(a):
        assert call(a, "wait", timeout=30)["structuredContent"]["ready"][0]["status"] == "completed"
    call(a, "close", name="alpha")
    a.close()
