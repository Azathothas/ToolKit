# SPDX-License-Identifier: 0BSD
"""A turn runs once even when its ephemeral item history cannot be read."""
import json
from unittest.mock import Mock

import pytest
from test_agent_tools import call as agent_call, client as agent_client
from test_bridge_qa import call, clients, dispatcher  # noqa: F401

from dot_bridge import asb, cli


@pytest.fixture
def wire_client(clients):
    client = clients.asb
    item = {"type": "agentMessage", "id": "message", "text": "answer"}
    scope = {"threadId": "worker", "turnId": "turn"}
    events = [
        {"type": "itemCompleted", **scope, "item": item},
        {"type": "turnCompleted", **scope, "status": "TURN_STATUS_COMPLETED", "itemsView": "NOT_LOADED"},
    ]
    client.prewarm = Mock(return_value={"threadId": "worker"})
    client.add_user_message = Mock(return_value={"turnId": "turn"})
    client.archive_thread = Mock()

    def attach(thread_id, *, on_connected, **kwargs):
        on_connected()
        yield from events

    def history(thread_id, **kwargs):
        if client.prewarm.call_args.kwargs["ephemeral"]:
            raise asb.ThreadNotFoundError("Thread not found", method=asb.RPC_METHODS["LIST_ITEMS"],
                                          status_code=404, rpc_code=5)
        return {"data": {"values": [item]}}

    client.attach = attach
    client.list_items = Mock(side_effect=history)
    return client, events


@pytest.mark.parametrize("route", ["worker", "cli", "mcp"])
def test_default_codex_history(route, tmp_path, clients, wire_client, monkeypatch, capsys):
    client, _ = wire_client
    home = clients.backend.auth.codex_home
    if route == "worker":
        bundle = Mock()
        bundle.asb = client
        bundle.sessions.model_resolver = clients.delegates.model_resolver
        server = agent_client(home, "test", bundle)
        try:
            assert not agent_call(server, "spawn", name="unit", prompt="work")["isError"]
            ready = agent_call(server, "wait", names=["unit"], timeout=2)["structuredContent"]["ready"][0]
            assert ready["status"] == "completed", str(ready)
            assert not agent_call(server, "close", name="unit")["isError"]
        finally:
            server.close()
    elif route == "cli":
        monkeypatch.setattr(cli, "AsbClient", lambda *a, **kw: client)
        monkeypatch.setattr(cli, "DotsBackendClient", lambda *a, **kw: clients.backend)
        cli.main(["--codex-home", str(home), "--json", "delegate", "work", "--mode", "subagent",
                  "--allow-codex-credits"])
        result = json.loads(capsys.readouterr().out)
        assert result.get("text") == "answer", str(result)
    else:
        server = dispatcher(clients, tool_set="full")
        try:
            result = call(server, "dot_delegate", mode="subagent", task="work")["result"]["structuredContent"]
            assert result.get("text") == "answer", str(result)
        finally:
            server.close()
    assert client.prewarm.call_args.kwargs["ephemeral"] is False
    client.list_items.assert_called_once_with("worker", turn_id="turn", limit=200)
    client.add_user_message.assert_called_once()
    client.archive_thread.assert_called_once_with("worker")


@pytest.mark.parametrize("ephemeral", [False, True])
def test_one_shot_mode_selection(clients, wire_client, ephemeral):
    client, _ = wire_client
    server = dispatcher(clients, tool_set="full")
    try:
        result = call(server, "dot_delegate", mode="subagent", task="work", ephemeral=ephemeral)["result"]
        assert not result["isError"], result
        data = result["structuredContent"]
        assert data["text"] == "answer"
        assert data.get("verified") == ("stream_only" if ephemeral else None)
    finally:
        server.close()
    assert client.prewarm.call_args.kwargs["ephemeral"] is ephemeral
    client.archive_thread.assert_called_once_with("worker")
    client.add_user_message.assert_called_once()
