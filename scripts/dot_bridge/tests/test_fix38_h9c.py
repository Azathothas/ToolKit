# SPDX-License-Identifier: 0BSD
"""Compatibility at the operator and room-client entry points."""

import json
import logging
import os
import select
import socket
import ssl
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from websockets.sync.server import serve

from dot_bridge import analytics, cli, network_health, rpc_log, ws
from dot_bridge.errors import BackendError
from dot_bridge.remote_mcp import _prepare_tls


@pytest.fixture
def tls(tmp_path, monkeypatch):
    import shutil

    if not shutil.which("openssl"):
        pytest.skip("TLS fixture requires openssl")
    folder = tmp_path / "tls"
    _prepare_tls(folder)
    monkeypatch.setenv("SSL_CERT_FILE", str(folder / "ca.pem"))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.num_tickets = 0
    ctx.load_cert_chain(folder / "server.pem", folder / "server.key")
    return ctx


@pytest.fixture(params=["environment", "all", "windows"])
def proxy(request, monkeypatch):
    if request.param == "windows" and os.name != "nt":
        pytest.skip("Windows system proxy lookup")
    targets = []

    class Tunnel(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_CONNECT(self):
            targets.append(self.path)
            with socket.create_connection(("127.0.0.1", self.server.origin), timeout=3) as peer:
                self.send_response_only(200)
                self.end_headers()
                sockets = [self.connection, peer]
                while ready := select.select(sockets, [], [], 4)[0]:
                    for source in ready:
                        chunk = source.recv(65536)
                        if not chunk:
                            return
                        (peer if source is self.connection else self.connection).sendall(chunk)

    with ThreadingHTTPServer(("127.0.0.1", 0), Tunnel) as listener:
        url = f"http://127.0.0.1:{listener.server_port}"
        for key in list(os.environ):
            if key.lower().endswith("_proxy"):
                monkeypatch.delenv(key)
        if request.param != "windows":
            monkeypatch.setenv("ALL_PROXY" if request.param == "all" else "HTTPS_PROXY", url)
        else:
            monkeypatch.setattr(urllib.request, "getproxies_registry", lambda: {"https": url})
            monkeypatch.setattr(urllib.request, "proxy_bypass_registry", lambda host: False)
        thread = threading.Thread(target=listener.serve_forever, daemon=True)
        thread.start()
        try:
            yield listener, targets
        finally:
            listener.shutdown()
            thread.join()


@pytest.mark.parametrize("scheme", ["ws", "wss"])
def test_room_subscription_through_proxy(proxy, tls, scheme):
    listener, targets = proxy
    batches = []

    def receive(connection):
        batches.append(json.loads(connection.recv(timeout=3)))

    with serve(receive, "127.0.0.1", 0, ssl=tls if scheme == "wss" else None) as server:
        listener.origin = server.socket.getsockname()[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            backend = Mock(user_agent="fixture")
            backend.get_ws_url.return_value = f"{scheme}://127.0.0.1:443/events"
            backend.auth.read.return_value = SimpleNamespace(account_id="fixture", access_token="fixture")
            list(ws.DotsWsClient(backend, activate_room_live=False).stream_events(room_id="room", timeout_seconds=2))
        finally:
            server.shutdown()
            thread.join()
    assert targets == ["127.0.0.1:443"] and batches[0]


def test_health_tls_through_proxy(proxy, tls):
    listener, targets = proxy
    received = []
    with socket.create_server(("127.0.0.1", 0)) as origin:
        listener.origin = origin.getsockname()[1]
        origin.settimeout(4)

        def handshake():
            try:
                raw, _ = origin.accept()
            except TimeoutError:
                return
            with tls.wrap_socket(raw, server_side=True) as peer:
                received.append(peer.recv(100))

        thread = threading.Thread(target=handshake, daemon=True)
        thread.start()
        sample = network_health.sample({("127.0.0.1", 443)}, timeout=3)
        thread.join(5)
    assert targets == ["127.0.0.1:443"] and received == [b""]
    assert sample["upstream_reachable"] and sample["connect_ms"]["127.0.0.1"]["4"] is not None


def test_log_mirrors_worker_failure_and_traceback(tmp_path, capsys):
    path = tmp_path / "logs" / "bridge.log"
    restore = rpc_log.configure(None, path)
    try:
        assert not path.parent.exists()
        analytics._ledger_diagnostic(
            dict(
                error_stage="start",
                error_code="worker_failed",
                correlation_id="abc123",
                upstream="local",
                error_detail="worker_failed",
            )
        )
        try:
            raise ValueError("fixture error")
        except ValueError:
            logging.getLogger("dot_bridge.contract").warning("Could not save %s", "state", exc_info=True)
    finally:
        restore()
    for text in (capsys.readouterr().err, path.read_text()):
        assert "worker failure correlation_id=abc123 stage=start code=worker_failed upstream=local" in text
        assert "Could not save state" in text and "Traceback (most recent call last)" in text
        assert "ValueError: fixture error" in text


def test_live_doctor_error_and_sample(tmp_path, monkeypatch, capsys):
    snapshot = dict(upstream_reachable=False, connect_ms={}, issues=["Short TLS sample failed."], advisories=[])
    monkeypatch.setattr(network_health, "sample", lambda *a, **kw: snapshot)

    def refused(*a, **kw):
        raise BackendError("fixture refusal", status_code=403)

    monkeypatch.setattr(cli.DotsBackendClient, "list_dots", refused)
    assert cli.main(["--codex-home", str(tmp_path), "doctor", "--live", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["code"] == "forbidden" and report["error"] != "fixture refusal"
    assert report["network"] == snapshot
    assert snapshot["issues"][0] in report["advisories"] and snapshot["issues"][0] not in report["issues"]


def test_fault_keeps_retry_metadata():
    from dot_bridge.errors import AsbRpcError

    exc = AsbRpcError("Attach failed", method="Attach", details={"fault_code": "upstream_unreachable"})
    result = analytics.diagnosis(exc, "start", exc.code, retry_after=0.25)
    assert result["legacy_upstream"] == "asb" and result["retry_after_ms"] == 250
    assert result["error_detail"] and result["upstream"] == "network"


def test_slow_limit_can_be_disabled(tmp_path):
    from dot_bridge.contract import Check, run_checks

    args = cli._build_parser().parse_args(["contract", "--slow-limit", "0"])
    ticks = iter([0, 11, 20, 31, 40, 51])
    result = run_checks(
        None,
        tmp_path,
        slow_limit=args.slow_limit,
        checks=[Check(str(i), "asb", lambda _: {}) for i in range(3)],
        clock=lambda: next(ticks),
    )
    assert result["functional_ok"] and result["ok"] and result["counts"] == {"slow": 3}
    assert run_checks(None, tmp_path, checks=[])["functional_ok"]


def test_drift_overflow_keeps_observations(tmp_path):
    from dot_bridge import asb, drift

    for i in range(140):
        asb.note_drift("notification", [f"newEvent{i}"], home=tmp_path)
    batch = asb.take_drift(tmp_path)
    assert len(batch) <= 129 and sum(batch.values()) == 140
    drift.add_drift(tmp_path, batch)
    drift.add_drift(tmp_path, {"notification:anotherNewEvent": 3})
    counts = drift.read_drift(tmp_path)
    assert sum(counts.values()) == 143 and counts["notification:other"] == 15


def test_healthy_credentials_keep_ready(tmp_path, monkeypatch):
    from dot_bridge import doctor

    auth = SimpleNamespace(claims=SimpleNamespace(is_expired=lambda **kw: False))
    monkeypatch.setattr("dot_bridge.auth.load_auth_file", lambda _: auth)
    monkeypatch.setattr(network_health, "last_sample", lambda _: {"upstream_reachable": False, "connect_ms": {}})
    result = doctor.readiness(tmp_path, catalog_age=None, dot_limited=False, codex_credits=False)
    assert result["ready"] and result["reasons"] == [] and result["upstream_reasons"] == ["upstream_unreachable"]


def test_gateway_cli_reports_snapshot(tmp_path, monkeypatch):
    from dot_bridge import gateway

    snapshot = {"upstream_reachable": True, "connect_ms": {"example.invalid": {"4": 3, "6": None}}}
    monkeypatch.setattr(network_health, "last_sample", lambda _: snapshot)
    monkeypatch.setattr(gateway, "manage", lambda *a, **kw: {"healthy": True})
    args = cli._build_parser().parse_args(["gateway", "status"])
    assert gateway.run_gateway_command(tmp_path, args) == dict(snapshot, healthy=True)


def test_secondary_attach_keeps_transport_exception(monkeypatch):
    import httpx

    from dot_bridge import asb, network

    expected = httpx.ConnectError("fixture connect failure")

    def fail(*a, **kw):
        network.progress("tls", address_family="4", connect_ms=12)
        raise expected

    with asb.AsbClient(SimpleNamespace()) as client:
        monkeypatch.setattr(client, "attach", fail)
        with pytest.raises(httpx.ConnectError) as caught:
            client.run_turn("fixture", thread_id="fixture", timeout=1)
    assert caught.value is expected
    assert expected.details == dict(
        upstream="network",
        fault_code="upstream_unreachable",
        phase="tls",
        address_family="4",
        connect_ms=12,
        remote_turn_created=False,
    )


def test_address_family_and_logging_env_defaults(monkeypatch, tmp_path):
    from dot_bridge import network

    for value, expected in ((" System ", "system"), ("", "auto"), ("bad", "auto")):
        monkeypatch.setenv("DOT_BRIDGE_ADDRESS_FAMILY", value)
        assert network.address_family() == expected
    monkeypatch.setenv("DOT_BRIDGE_LOG_LEVEL", " DEBUG ")
    restore = rpc_log.configure(None, tmp_path / "log")
    try:
        assert logging.getLogger("dot_bridge").level == logging.DEBUG
    finally:
        restore()


def test_gateway_normalizes_environment_controls():
    from dot_bridge import gateway

    env = {"DOT_BRIDGE_ADDRESS_FAMILY": "  invalid  ", "DOT_BRIDGE_LOG_LEVEL": " DEBUG "}
    settings, _ = gateway.gateway_settings(None, 9111, environ=env)
    assert settings.log_level == "debug" and settings.address_family == "auto"


def test_endpoints_preserve_pairs_and_proxy_scheme():
    urls = ("http://fixture.invalid:8443", "https://fixture.invalid:8443")
    assert network_health.endpoints(*urls) == {("fixture.invalid", 8443)}
    assert network_health.endpoints(*urls, include_scheme=True) == {
        ("fixture.invalid", 8443),
        ("fixture.invalid", 8443, "http"),
    }


def test_credentials_skip_sample_before_connect(monkeypatch):
    import httpx

    from dot_bridge import network

    target = "https://fixture.invalid"
    monkeypatch.setenv("HTTPS_PROXY", "http://fixture:dummy@127.0.0.1:19999")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setattr(network, "connect", lambda *a, **kw: pytest.fail("Unexpected socket"))
    result = network_health.sample({(httpx.URL(target).host, 443)})
    assert result["upstream_reachable"] is None and not result["issues"]
    assert result["advisories"] and all(
        r["skipped"] == "proxy_credentials" for r in result["hosts"]["fixture.invalid"].values()
    )
    assert "19999" not in str(result)


@pytest.mark.parametrize(
    ("error", "warn"),
    [(ssl.SSLCertVerificationError(), False), (socket.gaierror(), False), (TimeoutError(), True)],
)
def test_single_family_advisory_requires_timeout(monkeypatch, error, warn):
    from dot_bridge import network

    monkeypatch.setattr(network_health, "_proxy_for", lambda url: "http://proxy.invalid")

    def handshake(url, proxy, af, deadline, row):
        if af == socket.AF_INET6:
            raise error
        row.update(reachable=True, phase="complete", connect_ms=1)

    monkeypatch.setattr(network_health, "_proxy_tls", handshake)
    monkeypatch.setattr(network, "address_family", lambda: "auto")
    result = network_health.sample({("origin.invalid", 443)})
    assert result["upstream_reachable"]
    assert result["hosts"]["origin.invalid"]["6"]["error"] == type(error).__name__
    assert bool(result["advisories"]) == warn


def test_secondary_attach_timeout_keeps_asb_code(monkeypatch):
    from dot_bridge import asb
    from dot_bridge.errors import AsbRpcError

    with asb.AsbClient(SimpleNamespace()) as client:
        monkeypatch.setattr(client, "attach", lambda *a, **kw: iter(()))
        monkeypatch.setattr(asb, "_wait_reader", lambda *a: None)
        with pytest.raises(AsbRpcError) as caught:
            client.run_turn("fixture", thread_id="fixture", timeout=1)
    assert caught.value.code == "asb_rpc_error"
    assert caught.value.details["fault_code"] == "upstream_unreachable"
