# SPDX-License-Identifier: 0BSD
"""Which release serves a home, and what a second start finds."""

import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager

import httpx
import pytest
from provider_harness import Harness

from dot_bridge import __version__, gateway
from dot_bridge.errors import BridgeError


@contextmanager
def serve(home, port, *extra):
    """`dot_bridge serve` that never outlives its test."""
    argv = [sys.executable, "-m", "dot_bridge", "--codex-home", str(home), "--json", "serve", "--port", str(port)]
    url = "http://127.0.0.1:9"
    env = {**os.environ, "DOT_BRIDGE_BASE_URL": url, "DOT_BRIDGE_ASB_URL": url}
    pipe = subprocess.PIPE
    proc = subprocess.Popen([*argv, "--token", "test", *extra], stdout=pipe, stderr=pipe, text=True, env=env)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()


def health(port):
    try:
        return httpx.get(f"http://127.0.0.1:{port}/healthz", trust_env=False, timeout=2).json()
    except httpx.HTTPError:
        return None


def until(check, seconds=20):
    end = time.monotonic() + seconds
    while not (found := check()):
        assert time.monotonic() < end
        time.sleep(0.05)
    return found


@pytest.fixture
def port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_an_older_release_needs_a_word_to_take_over_a_home(tmp_path, port):
    record = tmp_path / ".dot_bridge" / "gateway-release.json"
    record.parent.mkdir()
    newer = {"version": "99.0.0", "started_at": "2030-01-01T00:00:00+00:00"}
    record.write_text(json.dumps(newer))
    with serve(tmp_path, port) as refused:
        text = "".join(refused.communicate(timeout=30))
    assert refused.returncode == 1 and "older_release" in text
    assert "99.0.0" in text and "--allow-older-release" in text
    # It changed nothing, and the port is free again.
    assert json.loads(record.read_text()) == newer and gateway._port_free(port)
    with serve(tmp_path, port, "--allow-older-release"):
        answer = until(lambda: health(port))
        assert answer["version"] == __version__ and answer["started_at"][:2] == "20"
        assert json.loads(record.read_text())["version"] == __version__


def test_a_managed_start_and_a_token_call_respect_the_newer_release(tmp_path):
    root = tmp_path / ".dot_bridge"
    root.mkdir()
    assert gateway.newer_release(tmp_path) is None
    for version, newer in (("0.0.1", False), (__version__, False), ("99.0.0", True), ("odd", False), (3, False)):
        (root / "gateway-release.json").write_text(json.dumps({"version": version}))
        assert bool(gateway.newer_release(tmp_path)) == newer
    (root / "gateway-release.json").write_text(json.dumps({"version": "99.0.0"}))
    with pytest.raises(BridgeError) as refused:
        gateway.claim_release(tmp_path)
    assert refused.value.code == "older_release"
    gateway.claim_release(tmp_path, allow_older=True)
    gateway.claim_release(tmp_path)  # Once is enough.


def test_a_second_start_names_the_living_gateway(tmp_path, port):
    with serve(tmp_path, port) as first:
        until(lambda: health(port))
        with serve(tmp_path, port) as second:
            text = "".join(second.communicate(timeout=30))
        assert second.returncode == 1 and "gateway_port_in_use" in text
        assert "already runs" in text and __version__ in text and "Nothing was started or changed" in text
        assert first.poll() is None and health(port)


def test_many_waiting_connections_do_not_make_a_gateway_look_dead(tmp_path):
    gate = Harness(tmp_path)
    try:
        assert gate.server.request_queue_size >= 100
    finally:
        gate.stop()


def test_a_refused_connection_of_a_living_listener_is_busy(monkeypatch):
    def refuse(self, *args, **kwargs):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx.Client, "get", refuse)
    monkeypatch.setattr(gateway.time, "sleep", lambda seconds: None)
    for pid, answer in ((4711, None), (None, False)):
        monkeypatch.setattr(gateway, "_listener_pid", lambda port, pid=pid: pid)
        assert gateway._probe(1, "token") is answer
