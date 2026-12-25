# SPDX-License-Identifier: 0BSD
"""Regression tests for the findings of the live test of 0.1.18."""

import threading
import time

import pytest
from provider_harness import CATALOG, TOKEN, Harness
from test_receipt_locks import held
from test_r17_p6 import base as base
from test_r17_p6 import config as config
from test_r17_p6 import gateway as pooled  # noqa: F401

from dot_bridge import replay

RESPONSES = "/v1/responses"


@pytest.fixture
def h(tmp_path):
    server = Harness(tmp_path, confirm_wait_seconds=0)
    try:
        yield server
    finally:
        server.stop()


def send(h, answers, *, stream=False):
    body = dict(model=CATALOG[0]["slug"], input="hello", stream=stream)
    thread = threading.Thread(target=lambda: answers.append(h.post(RESPONSES, body, {"idempotency-key": "one"})))
    thread.start()
    return thread


# --- C1: a repeat of a request that still runs ---


@pytest.mark.parametrize("server", ["h", "pooled"])
def test_repeat_without_stream_waits_for_the_same_answer(request, monkeypatch, server):
    gateway = request.getfixturevalue(server)
    monkeypatch.setattr(replay, "OWNER_WAIT_S", 0.2)
    owned = replay.owned
    # The pool waits 30 seconds for the same request.
    monkeypatch.setattr(replay, "owned", lambda root, key, wait=0, **kw: owned(root, key, min(wait, 0.2), **kw))
    first, second, runs = [], [], []
    up, go = threading.Event(), threading.Event()
    script = gateway.asb.script

    def slow(*args):
        runs.append(args)
        up.set()
        assert go.wait(20)
        return script(*args)

    gateway.asb.script = slow
    threads = [send(gateway, first)]
    assert up.wait(10)
    threads.append(send(gateway, second))
    time.sleep(1)
    assert not second, second[0].text
    go.set()
    for thread in threads:
        thread.join(20)
    assert first[0].status_code == second[0].status_code == 200
    assert first[0].json() == second[0].json()
    assert second[0].headers["x-dot-bridge-replayed"] == "true"
    assert len(runs) == 1


@pytest.mark.parametrize("stream", [True, False])
def test_wait_for_the_same_request_ends_retryable(h, monkeypatch, stream):
    monkeypatch.setattr(replay, "OWNER_WAIT_S", 0.1)
    monkeypatch.setattr(replay, "JOIN_IDLE_S", 0.3)
    if not stream:
        h.server.state.config.worker_turn_timeout_s = 0.3
    body = dict(model=CATALOG[0]["slug"], input="hello", stream=stream)
    monkeypatch.setattr(replay, "fingerprint", lambda *a, **kw: "abc" + "1" * 61)
    with held(h.home, "abc" + "1" * 61):
        reply = h.post(RESPONSES, body, {"idempotency-key": "one"})
    assert reply.status_code == 503 and reply.headers["Retry-After"] == "2"
    assert "X-Should-Retry" not in reply.headers
    assert reply.json()["error"]["code"] == "server_busy" and "still runs" in reply.json()["error"]["message"]
    assert h.log(1)[-1]["reason"] == "same_request_running"
    assert h.asb.added == []


def test_repeat_whose_client_left_stops_waiting(h, monkeypatch):
    import httpx

    monkeypatch.setattr(replay, "OWNER_WAIT_S", 0.1)
    monkeypatch.setattr(replay, "fingerprint", lambda *a, **kw: "abc" + "1" * 61)
    body = dict(model=CATALOG[0]["slug"], input="hello")
    headers = {"Authorization": "Bearer " + TOKEN, "idempotency-key": "one"}
    with held(h.home, "abc" + "1" * 61):
        with pytest.raises(httpx.ReadTimeout):
            httpx.post(h.base + RESPONSES, json=body, headers=headers, timeout=0.5)
        assert h.log(1)[-1]["status"] == 499
    assert h.asb.added == []
