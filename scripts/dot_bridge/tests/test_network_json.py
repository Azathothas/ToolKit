# SPDX-License-Identifier: 0BSD
"""A blocked connector must still leave one machine-readable result."""

import json
import socket
from unittest.mock import Mock

import pytest
from conftest import write_auth_json

from dot_bridge import cli, network, worker_plane
from dot_bridge.errors import BackendError


@pytest.mark.parametrize("stage", ["setup", "acquire", "turn", "release", "close", "client_close", "list"])
def test_network_failure_json(stage, monkeypatch, tmp_path, capsys):
    write_auth_json(tmp_path)
    blocked = Mock(side_effect=socket.gaierror("offline"))
    monkeypatch.setattr(network, "connect", blocked)

    def fail(*args, **kwargs):
        try:
            network.connect("example.invalid", 443, 1)
        except OSError as exc:
            raise BackendError("Connector failed") from exc

    pool = Mock()
    pool.release.return_value = {"remote_archive": "ok"}
    session = pool.acquire.return_value
    session.source_originator = "test"
    session.confirmed = {}
    handle = session.start_turn.return_value
    handle.events.return_value = []
    handle.status = worker_plane.TURN_COMPLETED
    handle.text = ""
    monkeypatch.setattr(worker_plane, "WorkerPool", Mock(return_value=pool))
    if stage == "setup":
        monkeypatch.setattr(cli, "DotsBackendClient", fail)
    elif stage == "client_close":
        monkeypatch.setattr(cli.AsbClient, "__exit__", fail)
    elif stage == "list":
        monkeypatch.setattr(cli.DotsBackendClient, "list_dots", fail)
    elif stage == "turn":
        handle.events.side_effect = fail
    else:
        getattr(pool, stage).side_effect = fail

    command = ["dot", "list"] if stage == "list" else ["dot-worker", "probe", "--force"]
    cli.main(["--codex-home", str(tmp_path), *command, "--json"])
    blocked.assert_called_once()
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False
    assert result["fault_code"] == "upstream_unreachable"
    assert result["phase"] == "connect"
    assert result["error"]


@pytest.mark.parametrize("command", ["dot list", "usage"])
def test_blocked_http_connector(command, monkeypatch, tmp_path, capsys):
    from dot_bridge import backend

    write_auth_json(tmp_path)
    blocked = Mock(side_effect=OSError("unreachable"))
    monkeypatch.setattr(network, "connect", blocked)
    monkeypatch.setattr(backend.DotsBackendClient, "_backoff_delay", lambda *a, **kw: 0)
    cli.main(["--codex-home", str(tmp_path), "--json", *command.split()])
    result = json.loads(capsys.readouterr().out)
    assert blocked.called
    assert result["fault_code"] == "upstream_unreachable"
    assert result["phase"] == "connect"


def test_probe_with_real_pool_and_blocked_connector(tmp_path, monkeypatch, capsys):
    from dot_bridge import asb, backend

    write_auth_json(tmp_path)
    blocked = Mock(side_effect=OSError("offline"))
    monkeypatch.setattr(network, "connect", blocked)
    monkeypatch.setattr(asb, "backoff", lambda *a, **kw: 0)
    monkeypatch.setattr(backend.DotsBackendClient, "_backoff_delay", lambda *a, **kw: 0)
    cli.main(["--codex-home", str(tmp_path), "dot-worker", "probe", "--force", "--json"])
    result = json.loads(capsys.readouterr().out)
    assert blocked.called
    assert result["ok"] is False
    assert result.get("fault_code") == "upstream_unreachable", str(result)
    assert result["phase"] == "connect"


def test_cli_help_and_gateway_import_without_loading_http_transport():
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from dot_bridge import cli, http_server
assert cli._build_parser().format_help()
assert http_server.create_http_server
assert "httpcore" not in sys.modules
from dot_bridge.network import Backend, OneCall, SyncStream
assert Backend and OneCall and SyncStream
""",
        ],
        check=True,
    )
