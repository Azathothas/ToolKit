# SPDX-License-Identifier: 0BSD
"""Worker turns keep their answers, producer delays and cleanup when something beside them fails."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import test_bridge_qa as bridge_qa
from test_agent_tools import call as agent_call
from test_agent_tools import client as agent_client
from test_ephemeral_history import wire_client as wire_client

from dot_bridge import asb
from dot_bridge.errors import BridgeError

clients = bridge_qa.clients


def ready(server, name, tries=5):
    for _ in range(tries):
        page = agent_call(server, "wait", names=[name], timeout=2)["structuredContent"]
        if page.get("ready"):
            return page["ready"][0]
    raise AssertionError(page)


# --- credit workers with file access use verifiable history ---


@pytest.mark.parametrize("workspace", ["read", "write"])
@pytest.mark.parametrize("ephemeral", [None, False, True])
def test_workspace_worker_history(clients, wire_client, tmp_path, workspace, ephemeral):
    client, _ = wire_client
    bundle = Mock(asb=client)
    bundle.sessions.model_resolver = clients.delegates.model_resolver
    work = tmp_path / "work"
    work.mkdir()
    server = agent_client(clients.backend.auth.codex_home, "test", bundle)
    server.team.allow_write = True
    options = {} if ephemeral is None else {"ephemeral": ephemeral}
    try:
        spawned = agent_call(
            server, "spawn", name="unit", prompt="work", workspace=workspace, workspace_root=str(work), **options
        )
        assert not spawned["isError"], spawned
        page = ready(server, "unit")
        if ephemeral:
            # An explicit choice keeps failing closed. The answer is never accepted without history.
            assert page["error_code"] == "stream_lost" and not page.get("text")
        else:
            assert page["status"] == "completed", page
        assert client.prewarm.call_args.kwargs["ephemeral"] is bool(ephemeral)
        client.archive_thread.assert_not_called()
        assert not agent_call(server, "close", name="unit", discard_unread=True)["isError"]
    finally:
        server.close()
    client.add_user_message.assert_called_once()
    client.archive_thread.assert_called_once_with("worker")


def test_stream_lost_text_fits_every_route(clients, wire_client):
    client, _ = wire_client
    client.list_items = Mock(side_effect=PermissionError())
    images = SimpleNamespace(history_verified=False, incomplete=True, pending=False, history=True)
    with pytest.raises(BridgeError) as failure:
        asb._verified_history(client, "worker", "turn", images)
    # Dot workers raise this text too, and they refuse ephemeral=false.
    assert failure.value.code == "stream_lost" and "ephemeral" not in str(failure.value)
    result = clients.delegates.delegate("work", mode="subagent", ephemeral=True)
    assert result["error_code"] == "stream_lost"
    assert "Do not submit it again" in result["error"] and "Omit ephemeral" in result["error"]
