# SPDX-License-Identifier: 0BSD
"""Cold TCP connections, credential-free health and persisted diagnostics."""

import json
import logging
import re
import selectors
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from test_fix20_g2b import call
from test_fix_f import wait_ready
from test_round3_core import dispatcher as dispatcher
from test_worker_plane import done, notif
from test_worker_plane import fakes as fakes

from dot_bridge import analytics, asb, contract, drift, network, network_health, rpc_log
from dot_bridge.runtime_env import make_httpx_client
from dot_bridge.worker_plane import workers_command


@pytest.fixture
def dual_stack(monkeypatch):
    """IPv6 stays pending until closed. IPv4 traverses a real loopback TCP connection."""
    host = "h9.invalid"
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("DOT_BRIDGE_ADDRESS_FAMILY", "auto")
    calls = []
    resolved = []
    native_resolver = socket.getaddrinfo
    native_selector = selectors.DefaultSelector

    class Socket(socket.socket):
        def connect_ex(self, address):
            calls.append((self.family, time.monotonic()))
            if self.family == socket.AF_INET6:
                return network.errno.EINPROGRESS
            return super().connect_ex(address)

    class Selector(native_selector):
        silent = None

        def register(self, sock, events):
            if sock.family == socket.AF_INET6:
                self.silent = sock
                return None
            return super().register(sock, events)

        def select(self, timeout=None):
            if not self.get_map():
                time.sleep(timeout)
                return []
            return super().select(timeout)

    def resolve(name, port, family=0, *args):
        if name != host:
            return native_resolver(name, port, family, *args)
        resolved.append(family)
        return [
            row
            for row in [
                (socket.AF_INET6, 1, 6, "", ("::1", port, 0, 0)),
                (socket.AF_INET, 1, 6, "", ("127.0.0.1", port)),
            ]
            if family in (0, row[0])
        ]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.do_GET()

        def do_GET(self):
            body = b"{}\n"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    module = SimpleNamespace(**{k: getattr(socket, k) for k in dir(socket) if not k.startswith("__")})
    module.socket, module.getaddrinfo = Socket, resolve
    monkeypatch.setattr(network, "socket", module)
    monkeypatch.setattr(
        network, "selectors", SimpleNamespace(DefaultSelector=Selector, EVENT_WRITE=selectors.EVENT_WRITE)
    )
    monkeypatch.setattr(network, "_preferred", {})
    try:
        yield SimpleNamespace(url=f"http://{host}:{server.server_port}", calls=calls, resolved=resolved)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def check_race(calls):
    assert [family for family, _ in calls[:2]] == [socket.AF_INET6, socket.AF_INET]
    assert 0.20 <= calls[1][1] - calls[0][1] < 0.8


def test_contract_cold_and_cached_family(dual_stack, tmp_path, monkeypatch):
    def get(_):
        with make_httpx_client(timeout=2) as client:
            return client.get(dual_stack.url).json()

    result = contract.run_checks(None, tmp_path, checks=[contract.Check("net", "asb", get)])
    check_race(dual_stack.calls)
    row = result["checks"][0]
    assert result["ok"] and 200 <= row["connect_ms"] < 800 and row["server_ms"] is not None
    cached = network._preferred["h9.invalid"]
    get(None)
    assert network._preferred["h9.invalid"] == cached
    assert len(dual_stack.calls) == 3 and dual_stack.calls[-1][0] == socket.AF_INET
    monkeypatch.setenv("DOT_BRIDGE_ADDRESS_FAMILY", "4")
    get(None)
    assert dual_stack.resolved[-1] == socket.AF_INET


def use_cold_attach(fake, dual_stack, monkeypatch):
    client = asb.AsbClient(SimpleNamespace(), asb_url=dual_stack.url)
    monkeypatch.setattr(client, "_headers", lambda **kw: ({}, ""))
    original = fake.attach

    def attach(thread, **kwargs):
        # Exercise the real dedicated Attach transport and header callback, then deliver fixture events.
        list(client.attach(thread, **kwargs))
        yield from original(thread, **dict(kwargs, on_connected=None))

    monkeypatch.setattr(fake, "attach", attach)
    return client


def test_probe_attach(dual_stack, fakes, monkeypatch):
    pool, fake, _ = fakes

    def echo(thread, turn, text):
        marker = "".join(re.findall("'([^']+)'", text))
        return [
            notif("threadTokenUsageUpdated", threadId=thread, turnId=turn, tokenUsage={"modelContextWindow": 272000}),
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=marker),
            done(thread, turn),
        ]

    fake.script = echo
    with use_cold_attach(fake, dual_stack, monkeypatch):
        result = workers_command(pool, "probe", model="m")
    assert result["ok"], (result["checks"], result["confirmed"], result["error"])
    check_race(dual_stack.calls)


def test_spawn_attach(dual_stack, dispatcher, monkeypatch):
    server, bundle = dispatcher
    with use_cold_attach(bundle.asb, dual_stack, monkeypatch):
        call(server, "spawn", name="h9", prompt="hello")
        result = wait_ready(server, ["h9"])[0]
    assert result["status"] == "completed", result
    check_race(dual_stack.calls)


def test_logging_redacts_rpc_and_libraries(dual_stack, tmp_path):
    path = tmp_path / "bridge.log"
    restore = rpc_log.configure("trace", path)
    secrets = ["sk-secretkey12345678901234567890", "private cookie", "private message", "private-account"]
    try:
        with make_httpx_client() as client, rpc_log.rpc("ListModels", 2, "timeout", "abc123"):
            client.post(
                dual_stack.url + "/private-path?secret=value",
                headers={
                    "Authorization": "Bearer " + secrets[0],
                    "cookie": secrets[1],
                    "chatgpt-account-id": secrets[3],
                },
                content=secrets[2],
            )
        logging.getLogger("httpcore").debug("headers %s", secrets)
    finally:
        restore()
    text = path.read_text()
    assert all(value not in text for value in [*secrets, "private-path", "secret=value"])
    lines = [json.loads(line.split(" rpc ", 1)[1]) for line in text.splitlines() if " rpc " in line]
    (row,) = lines
    assert row["method"] == "ListModels" and row["status"] == 200 and row["address_family"] == "4"
    assert row["attempt"] == 2 and row["retry_reason"] == "timeout" and row["correlation_id"] == "abc123"
    assert len(row["account"]) == 12 and row["http_version"] == "HTTP/1.0"
    for key in ("dns_ms", "connect_ms", "headers_ms", "first_byte_ms", "total_ms"):
        assert row[key] is not None
    assert [a["family"] for a in row["addresses"]] == ["6", "4"]
    assert "peer_address" not in row and all("address" not in attempt for attempt in row["addresses"])
    assert rpc_log.log_summary(path, None)["levels"]["DEBUG"] >= 1


def test_contract_slow(tmp_path):
    clock = iter([0, 11, 20, 31, 40, 51])
    report = contract.run_checks(
        None,
        tmp_path,
        checks=[contract.Check(str(i), "asb", lambda _: {}) for i in range(3)],
        clock=lambda: next(clock),
    )
    assert report["counts"] == {"slow": 3} and not report["ok"]


def test_health_failures_and_expiry(tmp_path, monkeypatch):
    def probe(host, port, af, end, row):
        row.update(reachable=af == socket.AF_INET, connect_ms=2, phase="complete" if af == socket.AF_INET else "tls")
        if not row["reachable"]:
            row.update(error="TimeoutError", timed_out=True)

    monkeypatch.setattr(network_health, "_probe", probe)
    sample = network_health.sample({("a", 443), ("b", 443)})
    assert sample["upstream_reachable"] and len(sample["advisories"]) == 2
    folder = tmp_path / ".dot_bridge"
    folder.mkdir()
    path = folder / "network-health.json"
    path.write_text(json.dumps(sample))
    assert network_health.last_sample(tmp_path)["connect_ms"] == sample["connect_ms"]
    path.write_text(json.dumps(dict(sample, sampled_at=0)))
    assert network_health.last_sample(tmp_path)["upstream_reachable"] is None


def test_drift_names_dates_and_legacy(tmp_path, caplog, monkeypatch):
    root = tmp_path / "workers"
    for name in ("New/event.v2", "New/event.v2", "Bearer private", "sk-secretkey12345678901234567890"):
        asb.note_drift("notification", [name], home=tmp_path)
    asb.note_drift("serverRequest", ["new-request_2"], home=tmp_path)
    drift.add_drift(root, asb.take_drift(tmp_path))
    rows = drift.drift_details(root)
    row = rows["notification:New/event.v2"]
    assert row["count"] == 2 and row["first_seen"] <= row["last_seen"] and row["age_s"] >= 0 and row["version"]
    assert rows["notification:unknown"]["count"] == 2 and rows["serverRequest:new-request_2"]["count"] == 1
    assert caplog.text.count("New/event.v2") == 1 and "private" not in caplog.text
    monkeypatch.setattr(asb, "NOTIFICATION_HANDLERS", {"New/event.v2": "handled"})
    assert "notification:New/event.v2" not in drift.read_drift(root)


def test_pre_admission_advisory(tmp_path, monkeypatch):
    records = [
        dict(plane="agent", ts=str(i), remote_turn_created=False, upstream="network", phase="tls") for i in range(3)
    ]
    monkeypatch.setattr(analytics.AnalyticsLedger, "read_records", lambda *a, **kw: records)
    assert analytics.start_failure_advisory(tmp_path) == dict(count=3, phase="tls", first_seen="0")
    records.append(dict(plane="agent", remote_turn_created=True))
    assert analytics.start_failure_advisory(tmp_path) is None


def test_probe_and_spawn_share_pre_admission_fault(fakes, dispatcher, monkeypatch):
    import httpx

    def failed_attach(*args, **kwargs):
        network.progress("tls", address_family="6", connect_ms=12)
        raise httpx.ConnectError("fixture handshake failure")

    pool, fake, _ = fakes
    monkeypatch.setattr(fake, "attach", failed_attach)
    probe = workers_command(pool, "probe", model="m")
    server, bundle = dispatcher
    monkeypatch.setattr(bundle.asb, "attach", failed_attach)
    monkeypatch.setattr(asb, "backoff", lambda *args: 0)
    call(server, "spawn", name="blocked", prompt="hello")
    wait_ready(server, ["blocked"])
    result = call(server, "result", name="blocked", verbose=True)
    assert probe["error_code"] == "turn_failed"
    assert result["error_code"] == result["error_detail"] == "worker_failed"
    assert result["legacy_upstream"] == "local"
    for row in (probe, result):
        assert row.get("fault_code") == "upstream_unreachable", list(row)
        assert row["upstream"] == "network" and row["phase"] == "tls"
        assert row["address_family"] == "6" and row["connect_ms"] == 12
        assert row["remote_turn_created"] is False
        assert "draft" not in str(row.get("suggested_action", "")).lower()
    assert not fake.added and not bundle.asb.added


def test_websocket_cold_socket(dual_stack, monkeypatch):
    from urllib.parse import urlsplit

    from websockets.sync import client

    target = urlsplit(dual_stack.url)

    def handshake(url, sock, proxy, open_timeout):
        assert sock.getpeername() == ("127.0.0.1", target.port)
        assert proxy is None and 0 < open_timeout < 2
        sock.close()
        return "connected"

    monkeypatch.setattr(client, "connect", handshake)
    assert network.websocket(f"ws://{target.netloc}", proxy=None, open_timeout=2) == "connected"
    check_race(dual_stack.calls)


def test_legacy_drift_counts(tmp_path):
    from dot_bridge.worker_plane import REGISTRY_SCHEMA_VERSION

    (tmp_path / "drift.json").write_text(
        json.dumps(
            {
                "schema_version": REGISTRY_SCHEMA_VERSION,
                "counts": {"notification:unknown": 7, "notification:turnCompleted": 4},
            }
        )
    )
    assert drift.drift_details(tmp_path) == {"notification:unknown": {"count": 7, "age_s": None}}
    drift.add_drift(tmp_path, {"notification:unknown": 2})
    assert drift.read_drift(tmp_path) == {"notification:unknown": 9}


def test_health_performs_verified_tls_without_http(tmp_path, monkeypatch):
    import shutil
    import ssl

    from dot_bridge.remote_mcp import _prepare_tls

    if not shutil.which("openssl"):
        pytest.skip("certificate fixture requires openssl")
    tls_root = tmp_path / "tls"
    _prepare_tls(tls_root)
    client = ssl.create_default_context(cafile=tls_root / "ca.pem")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.num_tickets = 0  # The sampler closes immediately after the TLS handshake.
    context.load_cert_chain(tls_root / "server.pem", tls_root / "server.key")
    monkeypatch.setattr(network_health.ssl, "create_default_context", lambda: client)
    received = []
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(4)

        def serve():
            raw, _ = listener.accept()
            with context.wrap_socket(raw, server_side=True) as peer:
                received.append(peer.recv(100))

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        name = f"127.0.0.1:{listener.getsockname()[1]}"
        sample = network_health.sample({listener.getsockname()}, timeout=3)
        thread.join(4)
    assert received == [b""], sample
    row = sample["hosts"][name]["4"]
    assert row["reachable"] and all(row[k] is not None for k in ("dns_ms", "connect_ms", "tls_ms"))
    assert not sample["hosts"][name]["6"]["reachable"]


def test_shared_log_rotation(tmp_path):
    path = tmp_path / "bridge.log"
    first, second = (rpc_log.SharedRotatingHandler(path) for _ in range(2))
    try:
        for handler in (first, second):
            handler.maxBytes = 40
            handler.setFormatter(rpc_log.SafeFormatter())
        record = logging.LogRecord("dot_bridge", logging.WARNING, "", 0, "synthetic", (), None)
        for i in range(12):
            (first if i % 2 else second).handle(record)
        assert path.exists() and (tmp_path / "bridge.log.4").exists() and not (tmp_path / "bridge.log.5").exists()
    finally:
        first.close()
        second.close()


def test_monitor_publishes_to_ready_and_status(tmp_path, monkeypatch):
    from dot_bridge import doctor, status
    from dot_bridge.sessions import _atomic_write_json

    saved = threading.Event()

    def save(path, data):
        _atomic_write_json(path, data)
        saved.set()

    snapshot = dict(upstream_reachable=False, connect_ms={"mock.local": {"4": 100, "6": None}}, sampled_at=time.time())
    monkeypatch.setattr("dot_bridge.sessions._atomic_write_json", save)
    monkeypatch.setattr(network_health, "sample", lambda _: snapshot)
    stop = network_health.monitor([tmp_path], {("mock.local", 443)})
    try:
        assert saved.wait(3)
        ready = doctor.readiness(tmp_path, catalog_age=None, dot_limited=False, codex_credits=False)
        assert ready["upstream_reasons"] == ["upstream_unreachable"]
        assert ready["reasons"] == ["auth_unavailable"] and not ready["ready"]
        for view in (ready, status.status_screen(tmp_path)):
            assert view["upstream_reachable"] is False and view["connect_ms"] == snapshot["connect_ms"]
    finally:
        stop()


def test_gateway_forwards_global_controls(tmp_path):
    from dot_bridge import cli, gateway

    args = cli._build_parser().parse_args(
        ["--log-level", "debug", "--address-family", "6", "--log-file", "-", "gateway", "configure", "--port", "9050"]
    )
    gateway.run_gateway_command(tmp_path, args)
    settings = gateway._saved_settings(tmp_path)
    saved, _ = gateway.gateway_settings(**settings, environ={})
    child = gateway.child_env(tmp_path, None, {}, saved.overrides())
    assert child["DOT_BRIDGE_ADDRESS_FAMILY"] == "6"
    assert child["DOT_BRIDGE_LOG_LEVEL"] == "debug" and child["DOT_BRIDGE_LOG_FILE"] == "-"


def test_async_app_server_cold_connection(dual_stack):
    import asyncio
    from urllib.parse import urlsplit

    target = urlsplit(dual_stack.url)

    async def handshake(url, sock, proxy, open_timeout):
        assert not sock.getblocking()
        assert sock.getpeername() == ("127.0.0.1", target.port)
        sock.close()
        return "connected"

    assert (
        asyncio.run(network.async_websocket(handshake, "ws://" + target.netloc, proxy=None, open_timeout=2))
        == "connected"
    )
    check_race(dual_stack.calls)


def test_doctor_network_reports_sample_and_log(tmp_path, monkeypatch, capsys):
    from dot_bridge import cli

    seen = []
    snapshot = dict(upstream_reachable=False, connect_ms={}, hosts={}, issues=["TLS sample failed."], advisories=[])

    def sample(targets, timeout):
        seen.append((targets, timeout))
        return snapshot

    monkeypatch.setattr(network_health, "sample", sample)
    folder = tmp_path / ".dot_bridge"
    folder.mkdir()
    path = str(tmp_path / "custom.log")
    (folder / "gateway-settings.json").write_text(json.dumps({"diagnostic_log_file": path}))
    args = ["--codex-home", str(tmp_path), "doctor", "--network", "--json"]
    assert cli.main(args) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["network"] == snapshot and "TLS sample failed." in report["issues"] and report["log_file"] == path
    assert len(seen) == 1 and seen[0][0] == network_health.endpoints()


def test_desktop_wham_relay_cold_connection(dual_stack, tmp_path):
    from email.message import Message
    from io import BytesIO
    from unittest.mock import Mock

    from dot_bridge import desktop_proxy

    handler = Mock(command="GET", request_version="HTTP/1.1", client_address=("127.0.0.1", 12345))
    handler.headers = Message()
    handler.headers["Cookie"] = "private-session"
    handler.path = desktop_proxy.PREFIX + "wham/models?account=private-id"
    handler.wfile = BytesIO()
    path = tmp_path / "desktop.log"
    restore = rpc_log.configure("debug", path)
    try:
        desktop_proxy.forward(handler, dual_stack.url, lambda: {}, lambda _: None)
    finally:
        restore()
    check_race(dual_stack.calls)
    assert handler.wfile.getvalue() == b"{}\n"
    text = path.read_text()
    assert "private-" not in text
    row = json.loads(text.split(" rpc ", 1)[1])
    assert row["method"] == "/wham/models" and row["status"] == 200
    assert row["address_family"] == "4" and row["first_byte_ms"] >= row["connect_ms"]
