# SPDX-License-Identifier: 0BSD
"""A turn runs once even when its ephemeral item history cannot be read."""

import json
from unittest.mock import Mock

import pytest
import test_bridge_qa as bridge_qa
from test_agent_tools import long_waits
from test_agent_tools import call as agent_call
from test_agent_tools import client as agent_client

from dot_bridge import asb, cli

clients = bridge_qa.clients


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
            raise asb.ThreadNotFoundError(
                "Thread not found", method=asb.RPC_METHODS["LIST_ITEMS"], status_code=404, rpc_code=5
            )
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
            with long_waits(server):
                ready = agent_call(server, "wait", names=["unit"], timeout=30)["structuredContent"]["ready"][0]
            assert ready["status"] == "completed", str(ready)
            assert not agent_call(server, "close", name="unit")["isError"]
        finally:
            server.close()
    elif route == "cli":
        monkeypatch.setattr(cli, "AsbClient", lambda *a, **kw: client)
        monkeypatch.setattr(cli, "DotsBackendClient", lambda *a, **kw: clients.backend)
        cli.main(
            ["--codex-home", str(home), "--json", "delegate", "work", "--mode", "subagent", "--allow-codex-credits"]
        )
        result = json.loads(capsys.readouterr().out)
        assert result.get("text") == "answer", str(result)
    else:
        server = bridge_qa.dispatcher(clients, tool_set="full")
        try:
            result = bridge_qa.call(server, "dot_delegate", mode="subagent", task="work")["result"]["structuredContent"]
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
    server = bridge_qa.dispatcher(clients, tool_set="full")
    try:
        result = bridge_qa.call(server, "dot_delegate", mode="subagent", task="work", ephemeral=ephemeral)["result"]
        assert not result["isError"], result
        data = result["structuredContent"]
        if ephemeral:
            assert data["status"] == "failed" and data["error_code"] == "stream_lost"
            assert "text" not in data
        else:
            assert data["text"] == "answer"
    finally:
        server.close()
    assert client.prewarm.call_args.kwargs["ephemeral"] is ephemeral
    client.archive_thread.assert_called_once_with("worker")
    client.add_user_message.assert_called_once()


@pytest.mark.parametrize(
    "problem",
    [
        "no_terminal_scope",
        "no_message_scope",
        "foreign_message",
        "only_deltas",
        "commentary",
        "open_item",
        "blank",
        "mismatch",
        "late_draft",
        "partial_snapshot",
        "permission",
        "page_two",
        "persistent",
    ],
)
def test_history_unavailable_fails_closed(wire_client, problem):
    client, events = wire_client
    message, terminal = events
    delta = {**message, "type": "textDelta", "delta": "draft"}
    if problem == "no_terminal_scope":
        terminal.pop("threadId")
    elif problem == "no_message_scope":
        message.pop("turnId")
    elif problem == "foreign_message":
        message["threadId"] = "other"
    elif problem == "only_deltas":
        events[0] = delta
    elif problem == "commentary":
        message["item"]["phase"] = "commentary"
    elif problem == "open_item":
        message["item"]["status"] = "in_progress"
    elif problem == "blank":
        message["item"]["text"] = " "
    elif problem == "mismatch":
        events.insert(0, delta)
    elif problem == "late_draft":
        events.insert(1, delta)
    elif problem == "partial_snapshot":
        terminal["items"] = [{"type": "agentMessage", "text": "partial"}]
    elif problem == "permission":
        client.list_items.side_effect = PermissionError()
    else:
        failure = asb.ThreadNotFoundError("gone", method=asb.RPC_METHODS["LIST_ITEMS"], rpc_code=5)
        client.list_items.side_effect = (
            [{"items": [message["item"]], "nextCursor": "next"}, failure] if problem == "page_two" else failure
        )
    with pytest.raises(asb.BridgeError, match="unverified") as error:
        client.run_turn("work", ephemeral=problem != "persistent", archive_after=True)
    assert error.value.code == "stream_lost"
    client.add_user_message.assert_called_once()
    client.archive_thread.assert_called_once_with("worker")


@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
def test_delegate_cleanup_on_terminal_failure(clients, wire_client, outcome):
    client, events = wire_client
    events[-1]["status"] = "TURN_STATUS_FAILED" if outcome == "failed" else "TURN_STATUS_INTERRUPTED"
    result = clients.delegates.delegate("work", mode="subagent")
    assert result["status"] == outcome
    assert result["remote_archive"] == "confirmed"
    client.add_user_message.assert_called_once()
    client.archive_thread.assert_called_once_with("worker")


def test_contract_checks_existing_ephemeral_turn_only(wire_client):
    from types import SimpleNamespace

    from dot_bridge.contract import _ephemeral_items

    client, _ = wire_client
    client.list_threads = Mock(return_value={"data": {"values": [{"id": "worker", "ephemeral": True}]}})
    client.list_turns = Mock(return_value={"data": {"values": [{"id": "turn", "status": "TURN_STATUS_COMPLETED"}]}})
    client.list_items.side_effect = None
    client.list_items.return_value = {"data": {"values": []}}
    assert _ephemeral_items(SimpleNamespace(asb=client)) == client.list_items.return_value
    client.list_items.assert_called_once_with("worker", turn_id="turn", limit=1)
    client.add_user_message.assert_not_called()
    client.prewarm.assert_not_called()


def test_delegate_recovers_history_after_eof_once(clients, wire_client):
    client, events = wire_client
    events.pop()
    client.list_turns = Mock(return_value={"data": {"values": [{"id": "turn", "status": "TURN_STATUS_COMPLETED"}]}})
    result = clients.delegates.delegate("work", mode="subagent")
    assert result["text"] == "answer"
    assert result["remote_archive"] == "confirmed"
    assert "verified" not in result
    client.list_items.assert_called_once()
    client.archive_thread.assert_called_once_with("worker")
    client.add_user_message.assert_called_once()


def test_delegate_reports_unconfirmed_archive_without_resubmitting(clients, wire_client):
    client, _ = wire_client
    client.archive_thread.side_effect = OSError("lost acknowledgement")
    result = clients.delegates.delegate("work", mode="subagent")
    assert result["text"] == "answer"
    assert result["remote_archive"] == "unconfirmed"
    client.archive_thread.assert_called_once_with("worker")
    client.add_user_message.assert_called_once()


def test_cancelling_running_delegate_archives_once(clients, wire_client):
    from threading import Event

    client, _ = wire_client
    submitted, interrupted = Event(), Event()

    def submit(*args, **kwargs):
        submitted.set()
        return {"turnId": "turn"}

    def attach(thread_id, *, on_connected, **kwargs):
        on_connected()
        assert interrupted.wait(4)
        yield {"type": "turnInterrupted", "threadId": thread_id, "turnId": "turn"}

    client.attach = attach
    client.add_user_message.side_effect = submit
    client.interrupt_turn = Mock(side_effect=lambda *args, **kwargs: interrupted.set())
    manager = clients.delegates
    record = manager.delegate("work", mode="subagent", wait=False)
    assert submitted.wait(3)
    result = manager.cancel(record["id"])
    assert result["status"] == "cancelled"
    assert result["remote_archive"] == "confirmed"
    manager.cancel(record["id"])
    client.archive_thread.assert_called_once_with("worker")
    client.add_user_message.assert_called_once()


def test_worker_history_loss_yields_no_answer(clients, wire_client):
    client, _ = wire_client
    bundle = Mock(asb=client)
    bundle.sessions.model_resolver = clients.delegates.model_resolver
    server = agent_client(clients.backend.auth.codex_home, "test", bundle)
    try:
        assert not agent_call(server, "spawn", name="unit", prompt="work", ephemeral=True)["isError"]
        with long_waits(server):
            wait = agent_call(server, "wait", names=["unit"], timeout=30)["structuredContent"]["ready"][0]
        for view in (wait, agent_call(server, "result", name="unit")["structuredContent"]):
            assert view["status"] == "failed"
            assert not view.get("text")
        agent_call(server, "close", name="unit", discard_unread=True)
    finally:
        server.close()
    client.add_user_message.assert_called_once()


@pytest.mark.parametrize("first", ["status", "request_stop"])
@pytest.mark.parametrize("confirmed", [False, True])
def test_dead_owner_archive_claim(clients, wire_client, tmp_path, first, confirmed):
    import os

    from dot_bridge.delegate import DelegationRecord

    client, _ = wire_client
    manager = clients.delegates
    manager.results_root = tmp_path / "results"
    record = DelegationRecord(
        "dlg_0123456789abcdef",
        "subagent",
        "work",
        None,
        None,
        status="running",
        durable=True,
        thread_id="worker",
        owner_pid=os.getpid(),
    )
    manager._checkpoint(record)
    path = manager.results_root / (record.id + ".json")
    os.utime(path, (0, 0))
    assert manager.status(record.id)["status"] == "uncertain"
    client.archive_thread.assert_not_called()

    # Save the review's ownerless record and expire its heartbeat.
    record.owner_pid = 0
    manager._checkpoint(record)
    os.utime(path, (0, 0))
    if not confirmed:
        client.archive_thread.side_effect = OSError("lost acknowledgement")
    result = getattr(manager, first)(record.id)
    assert result["status"] == "uncertain"
    assert result["remote_archive"] == ("confirmed" if confirmed else "unconfirmed")
    assert manager.request_stop(record.id) == manager.status(record.id) == result
    client.archive_thread.assert_called_once_with("worker")
    client.add_user_message.assert_not_called()


def test_concurrent_restart_after_process_exit(clients, wire_client, tmp_path):
    import os
    import subprocess
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from dot_bridge.delegate import DelegationRecord

    client, _ = wire_client
    manager = clients.delegates
    manager.results_root = tmp_path / "results"
    with subprocess.Popen([sys.executable, "-c", "pass"]) as owner:
        assert owner.wait(timeout=10) == 0
        owner_pid = owner.pid
    del owner  # Release the Windows process handle before checking liveness.
    record = DelegationRecord(
        "dlg_0123456789abcdef",
        "subagent",
        "work",
        None,
        None,
        status="running",
        durable=True,
        thread_id="worker",
        owner_pid=owner_pid,
    )
    manager._checkpoint(record)
    os.utime(manager.results_root / (record.id + ".json"), (0, 0))
    entered, release = Event(), Event()

    def archive(tid):
        entered.set()
        assert release.wait(5)

    client.archive_thread.side_effect = archive
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(manager.request_stop, record.id)
        try:
            assert entered.wait(5)
            assert manager.status(record.id)["remote_archive"] == "unconfirmed"
        finally:
            release.set()
        assert request.result()["remote_archive"] == "confirmed"
    client.archive_thread.assert_called_once_with("worker")


def test_stream_lost_advice_matches_the_worker_backend():
    from dot_bridge import agent_spec, agents
    from dot_bridge.errors import BridgeError

    # Dot workers refuse ephemeral=false, so their stream_lost text keeps the backend-neutral advice.
    for text in (
        agent_spec.error_text("stream_lost"),
        agent_spec.error_text("stream_lost", "dots"),
        agents.error_message(BridgeError("lost", code="stream_lost"), "stream_lost", "dots"),
    ):
        assert "ephemeral=false" not in text and "Codex" not in text
        assert text.endswith(agent_spec.DRAFT_RECOVERY)
    driver = object.__new__(asb.AsbTurnDriver)
    driver.signals, driver._history_failures, finished = {}, 0, {}
    driver._finish = lambda status, **fields: finished.update(fields)
    assert driver._history_failure(BridgeError("Completed turn answer unverified.", code="stream_lost"))
    assert finished["code"] == "stream_lost"
    assert "ephemeral=false" not in finished["message"] and "Codex" not in finished["message"]

    # A Codex worker can still take the history-backed route, and its stored failure text names it.
    for text in (
        agent_spec.error_text("stream_lost", "codex"),
        agents.error_message(BridgeError("lost", code="stream_lost"), "stream_lost", "codex"),
    ):
        assert "history-backed default or ephemeral=false." in text
        assert text.endswith(agent_spec.DRAFT_RECOVERY)
