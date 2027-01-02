# SPDX-License-Identifier: 0BSD
"""Managed loopback gateway: settings, the exact serve argv, environment scrub and lifecycle."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from conftest import write_auth_json
from ports import free_port as _free_port
from provider_harness import TOKEN, Harness

from dot_bridge import gateway as gw
from dot_bridge.cli import main
from dot_bridge.errors import BridgeError, ValidationError
from dot_bridge.http_server import HttpGatewayConfig, create_http_server, parse_token_specs
from dot_bridge.install_mcp import update_codex_provider_config


def _wired_home(tmp_path: Path, port: int) -> Path:
    home = tmp_path / "home"
    write_auth_json(home)
    update_codex_provider_config(home, base_url=f"http://127.0.0.1:{port}/v1", set_default=True)
    return home


def test_default_save_is_readable_by_016(tmp_path):
    root = tmp_path / ".dot_bridge"
    root.mkdir()
    settings, _ = gw.gateway_settings(None, _free_port(), environ={})
    assert gw._save_settings(root, settings)
    saved = json.loads((root / "gateway-settings.json").read_text())
    known_016 = {
        "mode",
        "port",
        "fallback",
        "max_body_mib",
        "rate_limit_per_minute",
        "default_model",
        "default_effort",
        "default_context_window",
        "codex_bin",
        "worker_strategy",
        "worker_max",
        "worker_environment",
        "expose_cloud_models",
        "codex_cli_version",
        "desktop_version",
        "client_version",
        "base_url",
        "asb_url",
        "worker_spares",
        "worker_subagents",
        "allow_codex_credits",
        "usage_passthrough",
        "expose_max_models",
        "idle_refresh_days",
        "confirm_wait_seconds",
        "worker_turn_timeout_s",
    }
    assert saved.keys() <= known_016
    assert gw.gateway_settings(**gw._saved_settings(tmp_path), environ={})[0] == settings
    assert not gw._save_settings(root, settings)
    custom, _ = gw.gateway_settings(None, settings.port, log_model_names=["test-model"], environ={})
    assert gw._save_settings(root, custom)
    assert gw.gateway_settings(**gw._saved_settings(tmp_path), environ={})[0] == custom


def test_status_names_ignored_settings_without_showing_values(tmp_path):
    root = tmp_path / ".dot_bridge"
    root.mkdir()
    port = _free_port()
    saved = dict(mode="worker", port=port, worker_max=3, z_future="opaque-value", a_future={"opt": True})
    path = root / "gateway-settings.json"
    path.write_text(json.dumps(saved))
    assert gw._saved_settings(tmp_path) == dict(mode="worker", port=port, worker_max=3)
    for explicit in (None, port):
        status = gw.manage(tmp_path, "status", port=explicit, environ={})
        assert status["ignored_settings"] == ["a_future", "z_future"]
        assert "opaque-value" not in json.dumps(status)
        if explicit is None:
            assert status["settings"]["worker_max"] == 3
    assert json.loads(path.read_text()) == saved
    path.write_text(json.dumps(dict(saved, worker_max=-1)))
    with pytest.raises(ValidationError):
        gw.manage(tmp_path, "status", environ={})


def test_serve_argv_is_exact_with_every_setting(tmp_path):
    settings, notes = gw.gateway_settings(
        "worker",
        18426,
        fallback="room",
        max_body_mib=96,
        rate_limit_per_minute=900,
        default_model="gpt-6.3-astra",
        default_effort="xhigh",
        default_context_window=828000,
        environ={},
    )
    root = tmp_path / ".dot_bridge"
    assert notes == []
    assert gw.serve_argv(settings, root) == [
        "--host",
        "127.0.0.1",
        "--port",
        "18426",
        "--token-file",
        str(root / "managed-token.txt"),
        "--log-file",
        str(root / "gateway-access.jsonl"),
        "--force-plane",
        "worker",
        "--fallback-plane",
        "room",
        "--max-body-mib",
        "96",
        "--rate-limit-per-minute",
        "900",
        "--default-model",
        "gpt-6.3-astra",
        "--default-effort",
        "xhigh",
        "--default-context-window",
        "828000",
    ]


def test_serve_argv_defaults_and_child_argv(tmp_path):
    # No mode: the default is worker (Dot credits).
    settings, _ = gw.gateway_settings(None, 18426, environ={})
    root = tmp_path / ".dot_bridge"
    assert gw.serve_argv(settings, root)[8:] == [
        "--force-plane",
        "worker",
        "--fallback-plane",
        "none",
        "--max-body-mib",
        "64",
        "--rate-limit-per-minute",
        "600",
    ]
    argv = gw.child_argv(tmp_path, "a" * 32, settings)
    assert argv[:9] == [
        sys.executable,
        "-P",
        "-m",
        "dot_bridge.gateway",
        "--codex-home",
        str(tmp_path),
        "--instance",
    ] + [
        "a" * 32,
        "--",
    ]
    assert argv[9:] == gw.serve_argv(settings, root)


def test_supported_environment_becomes_flags_and_the_rest_is_scrubbed(tmp_path):
    codex = tmp_path / "codex.exe"
    codex.write_bytes(b"")
    environ = {
        "DOT_BRIDGE_MODEL": "gpt-6.3-luna",
        "DOT_BRIDGE_CONTEXT_WINDOW": "400000",
        "DOT_BRIDGE_CODEX_BIN": str(codex),
        "DOT_BRIDGE_HTTP_TOKEN": "inherited-secret",
        "DOT_BRIDGE_ROOM_PREPARE": "1",
        "dot_bridge_asb_url": "http://evil.invalid",
        "PATH": "C:\\bin",
    }
    settings, _ = gw.gateway_settings("worker", 18426, environ=environ)
    assert (settings.default_model, settings.default_context_window, settings.codex_bin) == (
        "gpt-6.3-luna",
        400000,
        str(codex),
    )
    explicit, _ = gw.gateway_settings("worker", 18426, default_model="gpt-6.3-astra", environ=environ)
    assert explicit.default_model == "gpt-6.3-astra"
    argv = gw.serve_argv(settings, tmp_path)
    assert argv[argv.index("--default-model") + 1] == "gpt-6.3-luna"
    env = gw.child_env(tmp_path, str(codex), environ)
    essentials = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP"}
    essentials |= {"USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA"} if os.name == "nt" else {"HOME"}
    core = {k: v for k, v in env.items() if k.upper() not in essentials}
    assert core == {"PATH": "C:\\bin", "CODEX_HOME": str(tmp_path), "DOT_BRIDGE_CODEX_BIN": str(codex)}
    if os.name == "nt":
        # Without SystemRoot a Windows child cannot start, even from a scrubbed caller environment.
        assert any(k.upper() == "SYSTEMROOT" for k in env)
    assert "inherited-secret" not in " ".join(argv)


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(mode="auto"),
        dict(port=80),
        dict(port=True),
        dict(fallback="worker"),
        dict(mode="room", fallback="room"),
        dict(max_body_mib=0),
        dict(max_body_mib=257),
        dict(max_body_mib=True),
        dict(rate_limit_per_minute=0),
        dict(rate_limit_per_minute="many"),
        dict(default_model="bad model"),
        dict(default_effort="turbo"),
        dict(default_context_window=1000),
        dict(codex_bin=" "),
        dict(worker_strategy="clone"),
        dict(worker_strategy=[]),
        dict(worker_strategy=["fork", "fork"]),
        dict(worker_max=0),
        dict(worker_max=65),
        dict(worker_environment="dot_workspace"),
        dict(expose_cloud_models="yes"),
        dict(worker_spares=5),
        dict(worker_spares="-1"),
        dict(worker_subagents="both"),
        dict(codex_cli_version="latest"),
        dict(desktop_version="26.1209\r\nX: 1"),
        dict(client_version="1.2"),
        dict(base_url="http://evil.invalid/backend-api"),
        dict(base_url="https://user:pw@example.com/backend-api"),
        dict(base_url="https://chatgpt.com/backend-api?x=1"),
        dict(asb_url="ftp://codex-cloud-backend.chatgpt.com/grpc"),
        dict(asb_url="https:///grpc"),
    ],
)
def test_bad_settings_are_refused(kwargs):
    args = dict(mode="worker", port=18426)
    args.update(kwargs)
    with pytest.raises(ValidationError):
        gw.gateway_settings(args.pop("mode"), args.pop("port"), environ={}, **args)


def test_dots_only_is_a_deprecated_room_alias():
    settings, notes = gw.gateway_settings("dots-only", 18426, environ={})
    assert settings.mode == "room" and notes and "deprecated" in notes[0]


def test_a_version_1_record_reads_as_room_defaults(tmp_path):
    path = tmp_path / "managed.json"
    path.write_text(json.dumps({"instance": "b" * 32, "port": 18426, "mode": "dots-only"}))
    record = gw._read_record(path)
    assert record["mode"] == "room"
    assert record["settings"] == gw.gateway_settings("room", 18426, environ={})[0].serve_settings()


def test_a_port_in_use_is_refused_before_any_child_starts(tmp_path):
    port = _free_port()
    home = _wired_home(tmp_path, port)
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", port))
        holder.listen()
        with pytest.raises(BridgeError) as info:
            gw.manage(home, "start", "worker", port, environ={})
    assert info.value.code == "port_in_use"
    assert "in use" in str(info.value)
    assert not (home / ".dot_bridge" / "managed.json").exists()
    assert not (home / ".dot_bridge" / "gateway-child.log").exists()


def test_gateway_commands_default_to_saved_profile(tmp_path, capsys, monkeypatch):
    port = _free_port()
    home = _wired_home(tmp_path, port)
    gw.manage(home, "configure", "room", port, worker_max=3, expose_max_models=False, environ={})
    monkeypatch.setenv("DOT_BRIDGE_MODEL", "inherited-model")

    def command(action, *flags):
        assert main(["--codex-home", str(home), "gateway", action, "--json", *flags]) == 0
        return json.loads(capsys.readouterr().out)

    try:
        idle = command("status")
        assert not idle["running"] and (idle["mode"], idle["port"]) == ("room", port)
        assert idle["settings"]["worker_max"] == 3 and idle["settings"]["expose_max_models"] is False
        assert idle["settings"]["default_model"] is None
        started = command("start")
        assert started["healthy"] and started["settings"] == idle["settings"]
        assert command("status")["settings_match"]
        assert not command("status", "--mode", "worker")["settings_match"]
        assert not command("stop")["running"]
        assert command("status")["settings"] == idle["settings"]
    finally:
        gw.manage(home, "stop", "room", port)


def _wait_activity(port, token, instance, count, idle=0):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        stats = gw._probe(port, token, instance)
        if isinstance(stats, dict) and stats["in_flight"] == count and stats["idle_seconds"] >= idle:
            return stats
        time.sleep(0.1)
    pytest.fail(f"Gateway did not reach {count} requests and {idle}s idle")


@pytest.mark.parametrize("reason", ["unhealthy", "outdated", "legacy"])
def test_token_repairs_once_and_reuses_healthy_gateway(tmp_path, monkeypatch, capsys, reason):
    version = gw._code_version()
    monkeypatch.setattr(gw, "_code_version", lambda: version)
    port = _free_port()
    home = _wired_home(tmp_path, port)
    root = home / ".dot_bridge"
    lease = root / "managed.json"
    try:
        gw.manage(home, "start", "worker", port, worker_max=3, expose_max_models=False, environ=os.environ)
        token = (root / "managed-token.txt").read_text()
        original = json.loads(lease.read_text())
        assert original["code_version"] == gw._code_version()
        if reason == "unhealthy":
            probe = gw._probe

            def challenge(port, token, instance):
                return instance != original["instance"] and probe(port, token, instance)

            monkeypatch.setattr(gw, "_probe", challenge)
        else:
            if reason == "legacy":
                del original["code_version"]
                lease.write_text(json.dumps(original))
            else:
                version = "new-build"
            _wait_activity(port, token, original["instance"], 0, gw.UPDATE_IDLE_SECONDS)

        stop = MagicMock(wraps=gw._stop_managed)
        monkeypatch.setattr(gw, "_stop_managed", stop)
        spawn = MagicMock(wraps=gw._spawn_child)
        monkeypatch.setattr(gw, "_spawn_child", spawn)
        with ThreadPoolExecutor(3) as pool:
            results = list(pool.map(lambda _: gw.manage(home, "token"), range(3)))
        assert results == [{"token": token}] * 3
        repaired = json.loads(lease.read_text())
        assert repaired["instance"] != original["instance"]
        assert repaired["code_version"] == gw._code_version()
        assert repaired["settings"] == original["settings"]
        assert gw._probe(port, token, repaired["instance"])
        assert (root / "managed-token.txt").read_text() == token
        assert main(["--codex-home", str(home), "gateway", "token"]) == 0
        assert capsys.readouterr().out == token + "\n"
        assert json.loads(lease.read_text()) == repaired
        spawn.assert_called_once()
        assert stop.call_count == int(reason == "unhealthy")
        assert not list(root.glob("gateway-update-*"))
    finally:
        gw.manage(home, "stop", "worker", port)


@pytest.mark.skipif(os.name != "nt", reason="Windows pending lease deletion")
def test_wait_inactive_retries_pending_lease_deletion(tmp_path, monkeypatch):
    probe = MagicMock(side_effect=[PermissionError(), True, False])
    monkeypatch.setattr(gw, "_active", probe)
    assert gw._wait_inactive(tmp_path, 5)
    assert probe.call_count == 3

    probe.side_effect = PermissionError()
    with pytest.raises(PermissionError):
        gw._wait_inactive(tmp_path, 0)


def test_busy_update_preserves_mcp_and_exits_only_after_idle(tmp_path, monkeypatch):
    port = _free_port()
    home = _wired_home(tmp_path, port)
    root = home / ".dot_bridge"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        gw.manage(home, "start", "worker", port)
        token = (root / "managed-token.txt").read_text()
        record = gw._read_record(root / "managed.json")
        instance = record["instance"]
        body = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
        conn.putrequest("POST", "/mcp")
        conn.putheader("Authorization", f"Bearer {token}")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body[:-1])
        stats = _wait_activity(port, token, instance, 1)
        assert stats["idle_seconds"] == 0
        assert stats["code_version"] == record["code_version"]
        monkeypatch.setattr(gw, "_code_version", lambda: "new-build")
        for _ in range(2):
            assert gw.manage(home, "token") == {"token": token}
            assert gw._read_record(root / "managed.json")["instance"] == instance
        status = gw.manage(home, "status")
        assert status["update_pending"] and status["running_version"] == record["code_version"]
        assert status["checkout_version"] == "new-build"
        assert (root / f"gateway-update-{instance}").exists()
        assert not gw._wait_inactive(root, gw.UPDATE_IDLE_SECONDS)
        conn.send(body[-1:])
        response = conn.getresponse()
        assert response.status == 200 and json.loads(response.read())["id"] == 1
        _wait_activity(port, token, instance, 0)
        assert not gw._wait_inactive(root, 2)
        assert gw._wait_inactive(root, 10)
        assert gw.manage(home, "token") == {"token": token}
        assert gw._read_record(root / "managed.json")["instance"] != instance
        assert not gw.manage(home, "status")["update_pending"]
    finally:
        conn.close()
        gw.manage(home, "stop", "worker", port)


@pytest.mark.parametrize("stream", [True, False])
def test_activity_covers_both_generation_routes(tmp_path, monkeypatch, stream):
    instance = "c" * 32
    harness = Harness(tmp_path, instance=instance)
    handler = harness.server.RequestHandlerClass
    generate = handler._serve_generation
    release = threading.Event()
    entered = threading.Barrier(3, timeout=10)

    def hold(self, principal, body, *, wire):
        entered.wait()
        assert release.wait(10)
        generate(self, principal, body, wire=wire)

    monkeypatch.setattr(handler, "_serve_generation", hold)
    try:
        port = harness.server.server_port
        assert "activity" not in harness.get("/healthz", auth=False).json()
        with ThreadPoolExecutor(2) as pool:
            options = {"model": "gpt-6.3-astra", "stream": stream}
            chat = dict(options, messages=[{"role": "user", "content": "hello"}])
            first = pool.submit(harness.post, "/v1/chat/completions", chat)
            second = pool.submit(harness.post, "/v1/responses", dict(options, input="hello"))
            try:
                entered.wait()
                assert gw._probe(port, TOKEN, instance)["in_flight"] == 2
            finally:
                release.set()
            assert first.result().status_code == second.result().status_code == 200
        _wait_activity(port, TOKEN, instance, 0)
    finally:
        harness.stop()


def test_request_wins_race_with_idle_probe(tmp_path, monkeypatch):
    instance = "d" * 32
    record = {"instance": instance, "mode": "worker", "port": 18426, "code_version": "old"}
    (tmp_path / "managed.json").write_text(json.dumps(record))
    activity = gw.GatewayActivity(instance, tmp_path)
    pending = tmp_path / f"gateway-update-{instance}"
    pending.write_text("0")
    monkeypatch.setattr(gw, "UPDATE_IDLE_SECONDS", 0)
    assert activity.snapshot()["in_flight"] == 0
    with activity.request() as admitted:
        assert admitted and not activity.begin_drain()
    assert activity.begin_drain()
    assert pending.with_suffix(".draining").is_file()
    with activity.request() as admitted:
        assert not admitted


def test_recent_token_and_legacy_proof_defer_updates(tmp_path, monkeypatch):
    instance = "b" * 32
    record = {"instance": instance, "mode": "worker", "port": 18426, "code_version": "old"}
    (tmp_path / "managed.json").write_text(json.dumps(record))
    pending = tmp_path / f"gateway-update-{instance}"
    now = 0.0
    monkeypatch.setattr(gw, "time", MagicMock(monotonic=lambda: now))
    activity = gw.GatewayActivity(instance, tmp_path)
    now = 4.9
    assert not gw._request_update(pending, activity.snapshot())
    now = 5.1
    assert not activity.begin_drain()
    assert not gw._request_update(pending, True)
    assert not activity.begin_drain()
    now = 11.0
    assert activity.begin_drain()


def test_token_refuses_foreign_listener_even_with_stale_record(tmp_path, monkeypatch, capsys):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        home = _wired_home(tmp_path, port)
        gw.manage(home, "configure", "worker", port)
        root = home / ".dot_bridge"
        stale = {"mode": "worker", "port": port, "instance": "d" * 32, "pid": 12345}
        (root / "managed.json").write_text(json.dumps(stale))
        (root / "managed-token.txt").write_text("a" * 64)
        kill = MagicMock()
        spawn = MagicMock()
        monkeypatch.setattr(gw, "terminate_process_tree", kill)
        monkeypatch.setattr(gw, "_spawn_child", spawn)
        with pytest.raises(BridgeError) as error:
            gw.manage(home, "token")
        assert error.value.code == "port_in_use"
        assert capsys.readouterr().out == ""
        assert (root / "managed-token.txt").read_text() == "a" * 64
        kill.assert_not_called()
        spawn.assert_not_called()


def test_a_dead_owner_leaves_nothing_behind(tmp_path):
    port = _free_port()
    home = _wired_home(tmp_path, port)
    root = home / ".dot_bridge"
    root.mkdir(parents=True, exist_ok=True)
    (root / "managed.json").write_text(json.dumps({"instance": "c" * 32, "port": port, "mode": "worker"}))
    (root / f"stop-{'c' * 32}").touch()
    status = gw.manage(home, "status", "worker", port, environ={})
    assert status["stale_cleaned"] and not status["running"] and not status["healthy"]
    assert not (root / "managed.json").exists() and not list(root.glob("stop-*"))
    assert gw.manage(home, "stop", "worker", port, environ={})["running"] is False


def test_probe_accepts_only_the_managed_token():
    token = "managed-token-for-probe-0123456789"
    server = create_http_server(
        MagicMock(), HttpGatewayConfig(host="127.0.0.1", port=0, principals=parse_token_specs([token]))
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        assert gw._probe(port, token)
        assert not gw._probe(port, "another-token-0123456789")
        assert not gw._probe(port, None)
    finally:
        server.shutdown()
        server.server_close()


def test_cli_gateway_flags_reach_manage(tmp_path, monkeypatch):
    from dot_bridge.cli import _build_parser

    seen = {}
    monkeypatch.setattr(gw, "manage", lambda home, action, mode, port, **kw: seen.update(kw, action=action) or {})
    args = _build_parser().parse_args(
        [
            "--base-url",
            "https://chatgpt.com/backend-api",
            "gateway",
            "start",
            "--mode",
            "worker",
            "--port",
            "18426",
            "--fallback",
            "room",
            "--max-body-mib",
            "80",
            "--rate-limit-per-minute",
            "700",
            "--default-model",
            "m",
            "--default-effort",
            "high",
            "--default-context-window",
            "500000",
            "--codex-bin",
            "c",
            "--rotate-token",
            "--worker-strategy",
            "fork",
            "--worker-strategy",
            "fork_full",
            "--worker-max",
            "8",
            "--worker-environment",
            "managed",
            "--expose-cloud-models",
            "--usage-passthrough",
            "--no-max-models",
            "--worker-spares",
            "2",
            "--worker-subagents",
            "client",
            "--codex-cli-version",
            "0.177.4",
            "--desktop-version",
            "26.1209.5187.0",
            "--client-version",
            "0.177.4",
        ]
    )
    gw.run_gateway_command(tmp_path, args)
    assert seen == dict(
        action="start",
        fallback="room",
        max_body_mib=80,
        rate_limit_per_minute=700,
        default_model="m",
        default_effort="high",
        default_context_window=500000,
        codex_bin="c",
        rotate_token=True,
        worker_strategy=["fork", "fork_full"],
        worker_max=8,
        worker_environment="managed",
        expose_cloud_models=True,
        usage_passthrough=True,
        expose_max_models=False,
        worker_spares=2,
        worker_subagents="client",
        allow_codex_credits=None,
        codex_cli_version="0.177.4",
        desktop_version="26.1209.5187.0",
        client_version="0.177.4",
        base_url="https://chatgpt.com/backend-api",
        asb_url=None,
    )
    plain = _build_parser().parse_args(["gateway", "status", "--mode", "worker", "--port", "18426"])
    gw.run_gateway_command(tmp_path, plain)
    assert seen["expose_cloud_models"] is None and seen["rotate_token"] is False


def test_managed_gateway_lifecycle(tmp_path, monkeypatch):
    version = gw._code_version()
    monkeypatch.setattr(gw, "_code_version", lambda: version)
    port = _free_port()
    # The child needs the OS environment (Windows sockets fail without SystemRoot); only the
    # DOT_BRIDGE_* translations are kept out, as in production.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("DOT_BRIDGE_")}
    home = _wired_home(tmp_path, port)
    try:
        info = gw.manage(home, "start", "worker", port, fallback="room", environ=env)
        assert info["running"] and info["healthy"] and info["wired"] and info["settings_match"]
        assert gw.manage(home, "start", "worker", port, fallback="room", environ=env) == info
        status = gw.manage(home, "status", "worker", port, fallback="room", environ=env)
        assert status.pop("in_flight") == 0
        assert status.pop("idle_seconds") >= 0
        assert status == info
        changed = gw.manage(home, "status", "worker", port, environ=env)
        assert changed["settings_match"] is False and changed["fallback"] == "room"
        with pytest.raises(BridgeError) as info_changed:
            gw.manage(home, "start", "worker", port, environ=env)
        assert info_changed.value.code == "gateway_settings_changed"
        stopped = gw.manage(home, "stop", "room", port, environ=env)
        assert not stopped["running"] and not stopped["settings_match"]
        assert (stopped["mode"], stopped["port"]) == ("worker", port)
        assert not gw._active(home / ".dot_bridge")
    finally:
        gw.manage(home, "stop", "worker", port, environ=env)
    from dot_bridge.events import read

    assert [r["kind"] for r in read(home, None) if r["kind"].startswith("gateway.")] == [
        "gateway.started",
        "gateway.stopped",
    ]
    after = gw.manage(home, "status", "worker", port, environ=env)
    assert not after["running"] and not after["healthy"]
    assert not (home / ".dot_bridge" / "managed.json").exists()


def test_restart_keeps_the_token_rotation_is_explicit_and_the_log_is_rotated(tmp_path):
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("DOT_BRIDGE_")}
    home = _wired_home(tmp_path, port)
    root = home / ".dot_bridge"
    token_path = root / "managed-token.txt"
    try:
        first = gw.manage(home, "start", "worker", port, environ=env)
        assert first["token_private"] is True and "token_rotated" not in first
        if os.name == "nt":
            assert first["job_breakaway"] in (True, False)
            acl = subprocess.run(["icacls", str(token_path)], capture_output=True, text=True).stdout
            aces = [line for line in acl.splitlines()[:-2] if ":(" in line]
            assert len(aces) == 1 and "(I)" not in aces[0], acl
        token = token_path.read_text(encoding="ascii")
        with pytest.raises(BridgeError) as running:
            gw.manage(home, "start", "worker", port, environ=env, rotate_token=True)
        assert running.value.code == "gateway_running"
        gw.manage(home, "stop", "worker", port, environ=env)
        again = gw.manage(home, "start", "worker", port, environ=env)
        assert token_path.read_text(encoding="ascii") == token and again["healthy"]
        gw.manage(home, "stop", "worker", port, environ=env)
        rotated = gw.manage(home, "start", "worker", port, environ=env, rotate_token=True)
        assert rotated["token_rotated"] is True and token_path.read_text(encoding="ascii") != token
    finally:
        gw.manage(home, "stop", "worker", port, environ=env)
    logs = sorted(p.name for p in root.glob("gateway-child.log*"))
    assert logs == ["gateway-child.log", "gateway-child.log.1", "gateway-child.log.2"]
    with pytest.raises(ValidationError):
        gw.manage(home, "status", "worker", port, environ=env, rotate_token=True)


def test_the_child_log_keeps_the_last_three_and_never_truncates(tmp_path):
    log = tmp_path / "gateway-child.log"
    for n in range(5):
        log.write_text(f"run {n}\n", encoding="utf-8")
        assert gw._rotate_child_log(log)
    assert not log.exists()
    assert [(tmp_path / f"gateway-child.log.{n}").read_text(encoding="utf-8") for n in (1, 2, 3)] == [
        "run 4\n",
        "run 3\n",
        "run 2\n",
    ]
    assert not (tmp_path / "gateway-child.log.4").exists()
    assert gw._rotate_child_log(tmp_path / "absent.log")


@pytest.mark.skipif(os.name != "nt", reason="job objects are Windows-only")
def test_the_child_leaves_the_callers_job_or_says_it_could_not(monkeypatch):
    calls: list[int] = []

    def fake_popen(argv, *, creationflags, **kwargs):
        calls.append(creationflags)
        if creationflags & subprocess.CREATE_BREAKAWAY_FROM_JOB:
            err = OSError("denied")
            err.winerror = 5
            raise err
        return MagicMock(pid=1)

    monkeypatch.setattr(gw.subprocess, "Popen", fake_popen)
    _proc, breakaway = gw._spawn_child(["x"], None, {})
    assert breakaway is False and len(calls) == 2
    assert calls[1] & subprocess.CREATE_NEW_PROCESS_GROUP and calls[1] & subprocess.CREATE_NO_WINDOW
    monkeypatch.setattr(gw.subprocess, "Popen", lambda argv, *, creationflags, **kw: calls.append(creationflags))
    assert gw._spawn_child(["x"], None, {})[1] is True
    assert calls[-1] & subprocess.CREATE_BREAKAWAY_FROM_JOB


def test_worker_settings_become_serve_flags_and_env_overrides_reach_the_child_only_validated(tmp_path):
    environ = {
        "DOT_BRIDGE_CODEX_CLI_VERSION": "0.177.4",
        "DOT_BRIDGE_BASE_URL": "https://chatgpt.com/backend-api/",
        "DOT_BRIDGE_WORKER_SPARES": "2",
        "DOT_BRIDGE_HTTP_TOKEN": "inherited-secret",
    }
    settings, _ = gw.gateway_settings(
        "worker",
        18426,
        worker_strategy=["fork", "prewarm_orbit"],
        worker_max=12,
        worker_environment="managed",
        expose_cloud_models=True,
        worker_subagents="worker",
        asb_url="http://127.0.0.1:9/grpc",
        environ=environ,
    )
    argv = gw.serve_argv(settings, tmp_path)
    assert argv[argv.index("--rate-limit-per-minute") + 2 :] == [
        "--worker-strategy",
        "fork",
        "--worker-strategy",
        "prewarm_orbit",
        "--worker-max",
        "12",
        "--worker-environment",
        "managed",
        "--expose-cloud-models",
    ]
    assert settings.overrides() == {
        "DOT_BRIDGE_CODEX_CLI_VERSION": "0.177.4",
        "DOT_BRIDGE_BASE_URL": "https://chatgpt.com/backend-api",
        "DOT_BRIDGE_ASB_URL": "http://127.0.0.1:9/grpc",
        "DOT_BRIDGE_WORKER_SPARES": "2",
        "DOT_BRIDGE_WORKER_SUBAGENTS": "worker",
    }
    env = gw.child_env(tmp_path, None, environ, settings.overrides())
    assert {k: v for k, v in env.items() if k.startswith("DOT_BRIDGE_")} == settings.overrides()
    with pytest.raises(ValidationError):
        gw.child_env(tmp_path, None, environ, {"DOT_BRIDGE_HTTP_TOKEN": "x"})
    # The settings record what the child runs with, so an override change is a settings change.
    assert settings.serve_settings()["worker_strategy"] == ["fork", "prewarm_orbit"]
    plain, _ = gw.gateway_settings("worker", 18426, environ={})
    assert plain.serve_settings() != settings.serve_settings()


def test_the_gateway_choices_match_serve_and_the_worker_plane():
    import argparse

    from dot_bridge import worker_plane
    from dot_bridge.cli import _build_parser

    sub = next(a for a in _build_parser()._actions if isinstance(a, argparse._SubParsersAction))
    serve = {a.dest: a for a in sub.choices["serve"]._actions}
    assert tuple(serve["worker_strategy"].choices) == gw.WORKER_STRATEGIES
    assert tuple(serve["worker_environment"].choices) == gw.WORKER_ENVIRONMENTS
    assert gw.WORKER_SUBAGENT_POLICIES == worker_plane.SUBAGENT_POLICIES
    assert gw.WORKER_SPARES_LIMITS == (0, worker_plane.MAX_SPARES)
    assert gw.ENV_OVERRIDES["worker_spares"] == worker_plane.SPARES_ENV
    assert gw.ENV_OVERRIDES["worker_subagents"] == worker_plane.SUBAGENTS_ENV


def test_a_record_from_before_a_setting_existed_still_matches(tmp_path):
    settings, _ = gw.gateway_settings("worker", 18426, fallback="room", environ={})
    old = {k: v for k, v in settings.serve_settings().items() if k in ("mode", "port", "fallback", "max_body_mib")}
    path = tmp_path / "managed.json"
    path.write_text(json.dumps({"instance": "d" * 32, "port": 18426, "mode": "worker", "settings": old}))
    assert gw._read_record(path)["settings"] == settings.serve_settings()


def test_status_names_every_fallback_and_override_in_force(tmp_path, monkeypatch):
    monkeypatch.setattr(gw, "version_advisories", lambda: ["built-in CLI version"])
    port = _free_port()
    home = _wired_home(tmp_path, port)
    status = gw.manage(
        home, "status", "worker", port, fallback="room", environ={"DOT_BRIDGE_CODEX_DESKTOP_VERSION": "26.1.2.3"}
    )
    text = " | ".join(status["advisories"])
    assert "built-in CLI version" in text and "Fallback plane room" in text
    assert "DOT_BRIDGE_CODEX_DESKTOP_VERSION=26.1.2.3" in text
    assert status["overrides"] == {"DOT_BRIDGE_CODEX_DESKTOP_VERSION": "26.1.2.3"}
    (home / ".dot_bridge" / "refresh-last.json").write_text(json.dumps({"status": "failed", "at": "t"}))
    assert "last token refresh failed" in " ".join(gw.manage(home, "status", "worker", port, environ={})["advisories"])


def test_restart_reuses_the_managed_token_so_a_running_app_keeps_working(tmp_path):
    # The desktop app gets the token only at launch; a gateway restart must not invalidate it.
    token_path = tmp_path / "managed-token.txt"
    token_path.write_text("a" * 64, encoding="utf-8")
    assert gw._reusable_token(token_path) == "a" * 64
    token_path.write_text("not-a-token", encoding="utf-8")
    assert gw._reusable_token(token_path) is None
    assert gw._reusable_token(tmp_path / "missing.txt") is None


# On Windows the serving process itself finds a listener on all addresses (listener.checked_bind).
@pytest.mark.parametrize("host", ["127.0.0.1", *(["0.0.0.0"] if os.name == "posix" else [])])
def test_port_is_free_once_its_listener_is_gone(host):
    with socket.socket() as server:
        if os.name == "posix":
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # As the gateway does.
        server.bind((host, 0))
        server.listen()
        port = server.getsockname()[1]
        assert not gw._port_free(port)
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            conn, _ = server.accept()
            conn.close()  # The side that closes first keeps the connection in TIME_WAIT.
            assert client.recv(1) == b""
        assert not gw._port_free(port)
    assert gw._port_free(port)


def test_machine_gateway_cold_start_keeps_the_local_provider(tmp_path, monkeypatch):
    from dot_bridge import machines

    config = tmp_path / "config.toml"
    config.write_text('model_provider = "openai"\n')
    started = []

    def start(argv, log, env):
        started.append(argv)
        return MagicMock(pid=123, poll=lambda: None), None

    monkeypatch.setattr(gw, "_spawn_child", start)
    monkeypatch.setattr(gw, "_active", lambda root: bool(started))
    monkeypatch.setattr(gw, "_probe", lambda *args: bool(started))
    machines.require_gateway(tmp_path)
    first = gw._saved_settings(tmp_path)
    assert first["mode"] == "worker"
    assert machines.require_gateway(tmp_path)["port"] == first["port"]
    assert len(started) == 1 and config.read_text() == 'model_provider = "openai"\n'


@pytest.mark.parametrize("listened", [True, False])
def test_supervisor_records_abrupt_listener_exit(tmp_path, monkeypatch, listened):
    from dot_bridge import events

    root = tmp_path / ".dot_bridge"
    root.mkdir()
    child = MagicMock()

    def exits():
        if listened:
            gw.listener_started(tmp_path, 8111, managed=True)
            events._flush(5)  # The simulated child lived long enough to record its start.
        (root / "stop-instance").touch()
        return -9

    child.__enter__.return_value.wait.side_effect = exits
    monkeypatch.setattr(gw.subprocess, "Popen", lambda *a, **kw: child)
    assert gw._supervise(root, "instance", []) == -9
    assert gw._supervise(root, "instance", []) == 0
    expected = ["gateway.started", "gateway.stopped"] if listened else []
    assert [r["kind"] for r in events.read(tmp_path, None)] == expected


def test_managed_listener_starts_while_event_marker_disk_stalls(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from dot_bridge import events

    root = tmp_path / ".dot_bridge"
    root.mkdir()
    release = threading.Event()
    entered = threading.Event()
    write = gw.atomic_write_text

    def stall(path, *args, **kwargs):
        if path.name == "gateway-listening.port":
            entered.set()
            release.wait()
        return write(path, *args, **kwargs)

    monkeypatch.setattr(gw, "atomic_write_text", stall)
    with ThreadPoolExecutor(max_workers=1) as caller:
        started = caller.submit(gw.listener_started, tmp_path, 8000, managed=True)
        try:
            assert entered.wait(30), "Marker write never started"
            started.result(timeout=30)  # The listener must return while the disk is still blocked.
        finally:
            release.set()
    events._flush(30)
    gw._listener_ended(root)
    assert [r["kind"] for r in events.read(tmp_path, None)] == ["gateway.started", "gateway.stopped"]


def test_second_install_can_read_status_and_token_without_queuing_a_restart(tmp_path, monkeypatch):
    port = _free_port()
    home = _wired_home(tmp_path, port)
    root = home / ".dot_bridge"
    from dot_bridge import distribution, status

    try:
        gw.manage(home, "start", "worker", port)
        record = gw._read_record(root / "managed.json")
        with monkeypatch.context() as other:
            other.setattr(distribution, "installed_command", lambda: tmp_path / "second" / "dot_bridge")
            other.setattr(gw, "_code_version", lambda: "0.2.1+second")
            report = gw.manage(home, "status")
            assert report["different_install"] and not report["update_pending"]
            assert status.status_screen(home)["gateway"]["running_version"] == record["code_version"]
            assert gw.manage(home, "token") == {"token": (root / "managed-token.txt").read_text()}
            assert not list(root.glob("gateway-update-*"))
    finally:
        gw.manage(home, "stop", "worker", port)


def test_managed_restart_watcher_memory(tmp_path):
    import psutil

    port = _free_port()
    home = _wired_home(tmp_path, port)
    try:
        gw.manage(home, "start", "worker", port)
        marker = home / ".dot_bridge" / f"restart-{port}.json"
        for _ in range(100):
            if marker.exists():
                break
            time.sleep(0.05)
        watcher = psutil.Process(json.loads(marker.read_text())["pid"])
        mib = watcher.memory_info().rss / (1024**2)
        print(f"Managed restart watcher RSS {mib:.1f} MiB")
        assert mib < 32, f"Managed restart watcher RSS {mib:.1f} MiB"
    finally:
        gw.manage(home, "stop", "worker", port)


def test_status_keeps_pauses_placement_and_wait_deadline_together(tmp_path, monkeypatch, capsys):
    from dot_bridge.gateway_share import Shares

    port = _free_port()
    home = _wired_home(tmp_path, port)
    settings, _ = gw.gateway_settings("worker", port, environ={})
    record = dict(instance="a" * 32, mode="worker", port=port, settings=settings.serve_settings())
    waiting = dict(waiting=1, next_try="2027-01-01T00:00:00+00:00", reasons={"limit": 1})
    proof = dict(in_flight=1, idle_seconds=0, last_placement="assigned to b", limit_wait=waiting)
    monkeypatch.setattr(gw, "_active", lambda root: True)
    monkeypatch.setattr(gw, "_read_record", lambda path: record)
    monkeypatch.setattr(gw, "_probe", lambda *args: proof)
    Shares(home).pause("a", None, "codex")
    assert main(["--codex-home", str(home), "gateway", "status", "--port", str(port), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["gateway_pauses"][0]["account"] == "a"
    assert report["last_placement"] == proof["last_placement"]
    assert report["limit_wait"] == waiting
    assert report["in_flight"] == 1


def test_stopped_event_is_visible_when_supervisor_releases_ownership(tmp_path, monkeypatch):
    from dot_bridge import events

    root = tmp_path / ".dot_bridge"
    root.mkdir()
    marker = root / "gateway-listening.port"
    marker.write_text("8111")
    queued = []
    monkeypatch.setattr(events, "_enqueue", lambda *args: queued.append(args))
    gw._listener_ended(root)
    assert [r["kind"] for r in events.read(tmp_path, None)] == ["gateway.stopped"]
    assert not marker.exists()


def test_stopped_listener_marker_can_be_retried_after_append(tmp_path, monkeypatch):
    from dot_bridge import events

    root = tmp_path / ".dot_bridge"
    root.mkdir()
    marker = root / "gateway-listening.port"
    marker.write_text("8111")
    unlink = Path.unlink

    def busy(path, *args, **kwargs):
        if path == marker:
            raise PermissionError("in use")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as blocked:
        blocked.setattr(Path, "unlink", busy)
        gw._listener_ended(root)
    assert marker.exists()
    gw._listener_ended(root)
    assert not marker.exists()
    assert [r["kind"] for r in events.read(tmp_path, None)] == ["gateway.stopped"]
