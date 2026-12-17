# SPDX-License-Identifier: 0BSD
"""Regression cases for observer safety, project integrity and host setup."""

import json
from concurrent.futures import CancelledError, ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

import pytest
from test_phase3_sessions_analytics import _FakeBroadcastAsbState, _make_auth_home, _make_mock_backend

from dot_bridge.auth import AuthManager
from dot_bridge.cli import main
from dot_bridge.delegate import DelegationManager, DelegationRecord
from dot_bridge.errors import BackendError, BridgeError
from dot_bridge.mcp_stdio import McpDispatcher, _ProfileClients
from dot_bridge.profiles import resolve_profile
from dot_bridge.sessions import ProjectSessionManager


@pytest.fixture
def clients(tmp_path):
    auth = AuthManager(_make_auth_home(tmp_path))
    backend = _make_mock_backend(auth)
    asb = _FakeBroadcastAsbState().make_client(auth)
    return _ProfileClients(backend, asb, Mock(), DelegationManager(backend, asb, allow_codex_credits=True))


def dispatcher(c, **kwargs):
    # These cases exercise the subagent plane (Codex credits), so the server opts in explicitly.
    kwargs.setdefault("allow_codex_credits", True)
    return McpDispatcher(resolve_profile(codex_home=c.backend.auth.codex_home), client_factory=lambda _: c, **kwargs)


def call(d, tool, **args):
    return d.handle_message({"id": 7, "method": "tools/call", "params": {"name": tool, "arguments": args}})


def test_doctor_missing_launcher(tmp_path, capsys):
    home = _make_auth_home(tmp_path)
    (home / "config.toml").write_text('[mcp_servers.dot_bridge]\ncommand="missing-bridge-launcher"\n')
    code = main(["--codex-home", str(home), "doctor", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert code == 1 and not data["ok"]
    assert any("missing-bridge-launcher" in issue and "install-mcp" in issue for issue in data["issues"])
    assert data["mcp_config"]["configured"] and not data["mcp_config"]["reachable"]


@pytest.mark.parametrize("tool", ["dot_delegate_status", "dot_delegate_wait_any"])
def test_cancel_observer_and_distinguish_rpc_ids(clients, tool):
    d = dispatcher(clients, tool_set="full")
    mgr = clients.delegates
    rec = DelegationRecord("d", "subagent", "work", None, None, status="running", request_id="7")
    mgr._records["d"] = rec
    entered = Event()
    original = mgr.status

    def observing(*args, **kwargs):
        entered.set()
        return original(*args, **kwargs)

    mgr.status = observing
    args = {"id": "d", "wait": True} if tool.endswith("status") else {"ids": ["d"]}
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(call, d, tool, timeout=5, **args)
        assert entered.wait(2)
        d.handle_message({"method": "notifications/cancelled", "params": {"requestId": 7}})
        result = future.result(3)
    assert rec.status == "running" and not rec.cancel_event.is_set()
    assert result["error"]["code"] == -32800


def test_status_only_stops_observing(clients):
    mgr = clients.delegates
    rec = DelegationRecord("d", "subagent", "work", None, None, status="running")
    mgr._records["d"] = rec
    stop = Event()
    stop.set()
    with pytest.raises(CancelledError):
        mgr.status("d", wait=True, cancel_event=stop)
    assert not rec.cancel_event.is_set()


@pytest.mark.parametrize(
    ("name", "args", "key"),
    [
        ("dot_project_archive", dict(project_id="a", remove="false"), "remove"),
        ("dot_project_reset", dict(project_id="a", archive_remote=0), "archive_remote"),
        ("dot_project_run", dict(project_id="a", prompt="x", wait=False), "wait"),
        ("dot_project_run", dict(project_id="a", prompt="x", ephemeral="true"), "ephemeral"),
        ("dot_delegate", dict(task="x", wait="false"), "wait"),
        ("dot_delegate", dict(task="x", wait=False, effort=1), "effort"),
        ("dot_delegate", dict(task="x", mode="subagent", wait=False, effort="bogus"), "effort"),
        ("dot_delegate", dict(task="x", mode="subagent", wait=False, model="unknown-model"), "model"),
        ("dot_delegate", dict(task="x", mode="subagent", wait=False, service_tier="bad-tier"), "service_tier"),
        ("dot_delegate", dict(task="x", workspace="read"), "workspace"),
        ("dot_project_fanout", dict(tasks=[dict(project_id="a", prompt="x", waait=False)]), "waait"),
        ("dot_project_fanout", dict(tasks=[dict(project_id="a", prompt="x", workspace="read")]), "workspace"),
        ("dot_project_fanout", dict(tasks=[dict(project_id="a", prompt="x", ephemeral=1)]), "ephemeral"),
    ],
)
def test_refuse_before_dispatch(clients, name, args, key):
    clients.sessions.registry.upsert("a", {"thread_id": "old"})
    r = call(dispatcher(clients, tool_set="full"), name, **args)["result"]
    assert r["isError"] and key in r["structuredContent"]["error"]
    assert not clients.delegates._records
    assert clients.sessions.registry.get("a")["thread_id"] == "old"


def test_registry_damage(clients):
    reg = clients.sessions.registry
    reg.upsert("a", {})
    bad = reg.store_path.read_bytes() + b"!"
    reg.store_path.write_bytes(bad)
    with pytest.raises(BridgeError):
        reg.upsert("b", {})
    assert reg.store_path.read_bytes() == bad


@pytest.mark.parametrize("action", ["archive", "remove", "reset", "gc"])
def test_failed_cleanup_preserves_binding(clients, action):
    s = clients.sessions
    s.registry.upsert("a", {"thread_id": "old", "last_used": "2000-01-01T00:00:00Z"})
    clients.asb.archive_thread = Mock(side_effect=BackendError("offline"))
    if action == "gc":
        assert s.gc()["failed_projects"] == ["a"]
    else:
        with pytest.raises(BridgeError):
            if action == "reset":
                s.reset("a")
            else:
                s.archive("a", remove_record=action == "remove")
    assert s.registry.get("a")["thread_id"] == "old"
    assert s.registry.get("a")["status"] == "active"


def test_unknown_reset(clients):
    with pytest.raises(BridgeError):
        clients.sessions.reset("missing")
    assert not clients.sessions.list_projects()


def test_analytics_failure_and_generation(clients):
    s = clients.sessions
    s.allow_codex_credits = True
    s.ledger.record_turn = Mock(side_effect=OSError("disk"))
    first = s.run("a", "one", plane="subagent", context_window="default")
    assert first["warnings"] and s.registry.get("a")["thread_id"] == first["thread_id"]
    assert s.run("a", "two", plane="subagent")["session"]["context_window"] == "default"
    temp = s.run("a", "three", plane="subagent", ephemeral=True)
    assert temp["session"]["ephemeral"] and temp["session"]["thread_id"] == temp["thread_id"]
    assert s.registry.get("a")["thread_id"] == first["thread_id"]
    s.archive("a")
    fresh = s.run("a", "four", plane="subagent")
    assert fresh["recreated"] and fresh["session"]["turn_count"] == 1


def test_two_managers_serialize_creation(clients):
    s = clients.sessions
    s.allow_codex_credits = True
    other = ProjectSessionManager(s.backend, s.asb, allow_codex_credits=True)
    entered, release = Event(), Event()
    orig = s.asb.run_turn

    def blocked(*args, **kwargs):
        if args[0] == "first":
            entered.set()
            assert release.wait(5)
        return orig(*args, **kwargs)

    s.asb.run_turn = blocked
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(s.run, "alpha", "first", plane="subagent")
        assert entered.wait(2)
        try:
            with pytest.raises(BridgeError) as exc:
                other.run("alpha", "second", plane="subagent")
            assert exc.value.code == "busy"
        finally:
            release.set()
        assert first.result()["thread_id"] == other.run("alpha", "third", plane="subagent")["thread_id"]


def test_profile_fixture_never_discovers_real_home(two_profiles_env, tmp_path):
    from dot_bridge.profiles import discover_profiles

    for profile in discover_profiles(two_profiles_env["config"]):
        assert profile.codex_home.is_relative_to(tmp_path)


def test_socket_cannot_hide_a_reply_already_in_room(monkeypatch):
    from dot_bridge import ws

    backend, socket = Mock(), Mock()
    backend.read_all_after.side_effect = [[], [{"id": "reply"}]]
    monkeypatch.setattr(ws, "is_from_dot", lambda *a: True)
    monkeypatch.setattr(ws, "normalize_message", lambda msg, *a, **kw: msg)
    socket.stream_events.return_value = []
    assert ws.wait_for_dot_reply(
        backend, dot={}, room_id="r", after="m", wait_seconds=240, names={}, ws_client=socket
    ) == [{"id": "reply"}]
    assert socket.stream_events.call_args.kwargs["timeout_seconds"] <= 5


def test_gateway_owned_lifecycle(tmp_path):
    import socket

    from dot_bridge.gateway import manage
    from dot_bridge.install_mcp import update_codex_provider_config

    def check_status():
        status = manage(home, "status", "dots-only", port)
        assert status.pop("in_flight") == 0
        assert status.pop("idle_seconds") >= 0
        assert status == info

    home = _make_auth_home(tmp_path)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with pytest.raises(BridgeError):
        manage(home, "start", "dots-only", port)
    update_codex_provider_config(home, base_url=f"http://127.0.0.1:{port}/v1", set_default=True)
    try:
        info = manage(home, "start", "dots-only", port)
        assert info["healthy"] and info["wired"]
        assert manage(home, "start", "dots-only", port) == info
        check_status()
        with pytest.raises(BridgeError):
            manage(home, "stop", "subagent", port)
        check_status()
    finally:
        manage(home, "stop", "dots-only", port)
    assert not manage(home, "status", "dots-only", port)["healthy"]


def test_cli_json_usage(capsys):
    assert main(["delegate", "test", "--mode", "wrong", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "validation_error"


def test_cli_collects_local_worker_without_a_second_dispatch(clients, capsys):
    home = clients.backend.auth.codex_home
    server = dispatcher(clients, tool_set="full")
    result = call(server, "dot_delegate", task="collect me", mode="subagent", wait=False, ephemeral=True)["result"][
        "structuredContent"
    ]
    server.close()
    for action in ("list", "status", "wait", "cancel"):
        argv = ["--codex-home", str(home), "--json", "delegate", action]
        if action != "list":
            argv.append(result["id"])
        assert main(argv) == 0
        data = json.loads(capsys.readouterr().out)
        if action == "list":
            assert data["workers"][0]["id"] == result["id"]
        else:
            assert data["status"] == "completed" and "collect me" in data["text"]


def test_async_result_survives_a_new_stdio_session(clients):
    a = dispatcher(clients, tool_set="full")
    start = call(a, "dot_delegate", task="one", mode="subagent", wait=False, name="short", ephemeral=True)["result"]
    assert not start["isError"]
    worker = start["structuredContent"]["id"]
    a.close()
    clients.delegates = DelegationManager(clients.backend, clients.asb)
    b = dispatcher(clients, tool_set="full")
    roster = call(b, "dot_delegate_list")["result"]["structuredContent"]
    assert any(r["id"] == worker and r["name"] == "short" for r in roster["workers"])
    page = call(b, "dot_delegate_status", id=worker)["result"]
    assert "one" in page["content"][0]["text"]
    assert page["structuredContent"]["status"] == "completed"
    wait = call(b, "dot_delegate_wait_any", ids=["missing", worker])["result"]
    assert wait["structuredContent"]["unknown"] == ["missing"]
    b.close()
