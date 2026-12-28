# SPDX-License-Identifier: 0BSD
"""Scripted faults, always scoped to a temporary profile and loopback."""

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
from provider_harness import Harness
from test_worker_plane import done, notif


class Burst:
    def __init__(self, *faults):
        self.calls = 0
        self.faults = iter(faults)

    def __call__(self, request):
        self.calls += 1
        fault = next(self.faults, 200)
        if isinstance(fault, float):
            time.sleep(fault)
            fault = 200
        if isinstance(fault, Exception):
            raise fault
        return httpx.Response(fault, json={"ok": True}, headers={"Retry-After": "0"})


def gateway(root):
    target = Path(root)
    bridge = Harness(target)

    def partial(thread, turn, text):
        with (target / "submissions").open("a") as f:
            f.write("accepted\n")
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="first")]

    bridge.asb.script = partial
    handler = bridge.server.RequestHandlerClass
    send = handler._write_sse

    def die(self, data, *, event=None):
        send(self, data, event=event)
        if event == "response.output_text.delta":
            # The end of this process resets the connection, and Windows then drops what the client has not read yet.
            # The subject is a client that has the first words, so it says when it has them.
            end = time.monotonic() + 60
            while not (target / "delta-seen").exists() and time.monotonic() < end:
                time.sleep(0.01)
            os._exit(42)

    handler._write_sse = die
    print(bridge.base, flush=True)
    time.sleep(120)


def client(home, bundle):
    from dot_bridge.mcp_stdio import McpDispatcher
    from dot_bridge.profiles import resolve_profile

    return McpDispatcher(
        resolve_profile(codex_home=home),
        client_factory=lambda ctx: bundle,
        tool_set="workers",
        allow_codex_credits=True,
        max_wait_seconds=3,
    )


def stdio(root):
    from unittest.mock import Mock

    from test_agent_tools import call

    bundle = Mock()
    bundle.sessions.model_resolver.resolve.return_value = ("gpt-6.3-astra", "medium", 872000)
    bundle.sessions.model_resolver.get_catalog.return_value = []

    def run(prompt, **kwargs):
        kwargs["on_thread_ready"]("test-thread")
        return SimpleNamespace(status="completed", text="durable", usage={}, turn_id="t")

    bundle.asb.run_turn.side_effect = run
    server = client(Path(root), bundle)
    initialize(server, "session-a")
    assert not call(server, "spawn", name="worker", prompt="test", ephemeral=True)["isError"]
    assert call(server, "wait", names=["worker"], timeout=3)["content"][0]["text"] == "durable"
    os._exit(42)


def initialize(server, session):
    server.handle_message(
        {
            "id": 4,
            "method": "initialize",
            "params": {"clientInfo": {"name": "fault-client", "version": "1"}, "_meta": {"sessionId": session}},
        }
    )


def recover(bridge, completed):
    bridge.asb.meta["fork-1"] = {"originator": "orbit_cca", "threadSource": "aeon_child"}
    if completed:
        bridge.asb.listed_turns["fork-1"] = [{"id": "turn-1", "status": "TURN_STATUS_COMPLETED"}]
        bridge.asb.list_items = lambda thread, **kw: {"data": {"values": [{"agentMessage": {"text": "first second"}}]}}
    else:
        for event in [
            notif("itemAgentMessageDelta", threadId="fork-1", turnId="turn-1", delta="first second"),
            done("fork-1", "turn-1"),
        ]:
            bridge.asb.feed("fork-1").put(event)


if __name__ == "__main__":
    {"gateway": gateway, "stdio": stdio}[sys.argv[1]](sys.argv[2])
