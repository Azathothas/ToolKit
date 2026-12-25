# SPDX-License-Identifier: 0BSD
"""Diagnostics never change what a call does: real HTTP/2 round trips on a shared connection, at each log level."""

import json
import logging
import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import h2.config
import h2.connection
import h2.events
import httpx
import pytest

from dot_bridge import network, rpc_log

CALLS = 48


def _serve(sock):
    conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False))
    conn.initiate_connection()
    with sock:
        sock.sendall(conn.data_to_send())
        while data := sock.recv(65536):
            for event in conn.receive_data(data):
                if isinstance(event, h2.events.DataReceived):
                    conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                elif isinstance(event, h2.events.StreamEnded):
                    conn.send_headers(event.stream_id, [(":status", "200")])
                    conn.send_data(event.stream_id, b"ok", end_stream=True)
            sock.sendall(conn.data_to_send())


@pytest.fixture
def client():
    """One HTTP/2 connection of the bridge to a local server. The server answers out of the box, without TLS."""

    def accept():
        while True:
            try:
                sock, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=quiet, args=(sock,), daemon=True).start()

    def quiet(sock):
        try:
            _serve(sock)
        except (OSError, h2.exceptions.ProtocolError):
            pass

    with socket.create_server(("127.0.0.1", 0)) as listener:
        threading.Thread(target=accept, daemon=True).start()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        with httpx.Client(http1=False, http2=True, base_url=url, timeout=5, trust_env=False) as plain:
            yield rpc_log.configure_client(plain)


def outcomes(client, calls=CALLS):
    def one(number):
        try:
            response = client.post(f"/{number}", content=b"x", headers={"x-number": str(number)})
            return response.http_version, response.text
        except Exception as exc:  # noqa: BLE001 - the test names each failure
            return type(exc).__name__

    one("first")  # The connection learns how many streams the server takes.
    with ThreadPoolExecutor(12) as executor:
        return set(executor.map(one, range(calls)))


@pytest.fixture
def configured():
    restore = []
    yield lambda level, path=None: restore.append(rpc_log.configure(level, path))
    for undo in restore:
        undo()


@pytest.mark.parametrize("source", ["option", "environment", "file"])
@pytest.mark.parametrize("level", rpc_log.LEVELS)
def test_parallel_calls_work_at_each_level(client, configured, monkeypatch, tmp_path, level, source):
    if source == "environment":
        monkeypatch.setenv("DOT_BRIDGE_LOG_LEVEL", level)
    log = tmp_path / "logs" / "bridge.log"
    configured(None if source == "environment" else level, log if source == "file" else None)
    # The HTTP library shares its connection between threads without a lock, at every level. Without any
    # logging that hit one of some hundred runs of this test. A level that causes the fault fails each time.
    tries = []
    while len(tries) < 3 and tries[-1:] != [{("HTTP/2", "ok")}]:
        log.unlink(missing_ok=True)
        tries.append(outcomes(client))
    assert tries[-1] == {("HTTP/2", "ok")}, tries
    if source == "file":
        lines = log.read_text().splitlines() if log.exists() else []
        rows = [json.loads(line.split(" rpc ", 1)[1]) for line in lines if " dot_bridge.rpc rpc " in line]
        assert len(rows) == (CALLS + 1 if level in ("debug", "trace") else 0)
        assert all(row["status"] == 200 and ("steps" in row) == (level == "trace") for row in rows)
        if level == "trace":
            assert "http2.send_request_headers.started" in [name for name, _ in rows[-1]["steps"]]


@pytest.mark.parametrize("fault", ["record", "step", "socket", "value", "file"])
def test_a_fault_in_a_diagnostic_step_never_fails_a_call(client, configured, monkeypatch, tmp_path, fault):
    broken = Mock(side_effect=RuntimeError("diagnostics"))
    if fault == "record":
        monkeypatch.setattr(rpc_log, "request_record", broken)
    elif fault == "step":
        monkeypatch.setattr(network, "progress", broken)
    elif fault == "socket":
        # The library asks the stream for other facts. Only the bridge asks for the socket.
        real = network.SyncStream.get_extra_info
        monkeypatch.setattr(
            network.SyncStream, "get_extra_info", lambda self, name: broken() if name == "socket" else real(self, name)
        )
    elif fault == "value":
        record = rpc_log.request_record
        monkeypatch.setattr(rpc_log, "request_record", lambda *a: record(*a) | {"unwritable": object()})
    configured("debug", tmp_path if fault == "file" else None)  # A folder is no log file.
    if fault == "file":
        monkeypatch.setattr(sys, "stderr", None)
    if fault == "step":
        # The connection itself reports its progress too. Only the hooks of the HTTP library are tested.
        monkeypatch.setattr(network, "connect", lambda host, port, timeout, **_: socket.create_connection((host, port)))
    assert outcomes(client, 6) == {("HTTP/2", "ok")}


def test_the_level_of_the_libraries_comes_back(configured):
    names = [*rpc_log.SHARED_STATE, "httpx"]
    before = [logging.getLogger(name).level for name in names]
    restore = rpc_log.configure("trace")
    assert [logging.getLogger(name).isEnabledFor(logging.DEBUG) for name in names] == [False, False, False, True]
    restore()
    assert [logging.getLogger(name).level for name in names] == before and rpc_log._steps is False
