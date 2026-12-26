# SPDX-License-Identifier: 0BSD
import json
import socket
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from filelock import FileLock

from dot_bridge import cli, watch
from dot_bridge.container_lock import ContainerLock


@pytest.mark.parametrize(
    ("cleanup", "error_code"),
    [(None, None), (socket.gaierror("offline"), "upstream_unreachable"), (ValueError("cleanup"), "unexpected_error")],
)
def test_watch_delivers_records_before_next_event(tmp_path, monkeypatch, capsys, cleanup, error_code):
    write_auth_json(tmp_path)
    seen = []

    def events(*args, **kwargs):
        for offset in (1, 2):
            seen.append(capsys.readouterr().out)
            yield SimpleNamespace(event_type="notice", room_id=None, topic="test", offset=offset, payload={})

    monkeypatch.setattr(watch.DotsWsClient, "stream_events", events)
    monkeypatch.setattr(cli.AsbClient, "__exit__", Mock(side_effect=cleanup, return_value=None))
    rc = cli.main(["--codex-home", str(tmp_path), "dot", "watch", "--json", "--max-events", "2"])
    assert json.loads(seen[0])["type"] == "watch_started"
    assert json.loads(seen[1])["offset"] == 1
    remaining = capsys.readouterr()
    assert remaining.err == ""
    records = [json.loads(line) for line in remaining.out.splitlines()]
    assert records[0]["offset"] == 2
    assert rc == (2 if cleanup else 0)
    assert [record["code"] for record in records[1:]] == ([error_code] if cleanup else [])


def test_local_lock_timeout_keeps_busy_diagnosis(tmp_path, monkeypatch, capsys):
    write_auth_json(tmp_path)
    lock = ContainerLock(tmp_path)
    lock.dir.mkdir(exist_ok=True)

    def contend(*args, **kwargs):
        lock.acquire(client="local", session="s", worker="w", timeout=0)

    monkeypatch.setattr(cli.DotsBackendClient, "list_dots", contend)
    with FileLock(lock.mutex.lock_file):
        rc = cli.main(["--codex-home", str(tmp_path), "dot", "list", "--json"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert rc == 1 and captured.err == ""
    assert result["code"] == "cloud_env_busy"
    assert {"fault_code", "upstream", "phase"}.isdisjoint(result)


def test_websocket_open_timeout_is_a_network_fault(monkeypatch):
    from websockets.sync import client

    from dot_bridge import network

    monkeypatch.setattr(network, "address_family", lambda: "system")
    monkeypatch.setattr(client, "connect", Mock(side_effect=TimeoutError("opening handshake")))
    with pytest.raises(TimeoutError) as caught:
        network.websocket("ws://example.invalid")
    assert network.failure(caught.value) == dict(fault_code="upstream_unreachable", upstream="network", phase="connect")
    assert network.failure(TimeoutError("local wait")) == {}


@pytest.mark.parametrize("library", ["httpx", "httpcore"])
def test_connection_pool_wait_is_local(library):
    import httpcore
    import httpx

    from dot_bridge import network

    client = httpx if library == "httpx" else httpcore
    assert network.failure(client.PoolTimeout("waiting for an available connection")) == {}
