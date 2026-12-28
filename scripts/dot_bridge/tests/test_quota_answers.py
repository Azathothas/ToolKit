# SPDX-License-Identifier: 0BSD
"""What a client reads at a usage limit: a Codex limit and a Dot worker limit, on each protocol."""

import json

import httpx
import pytest
from conftest import write_auth_json
from provider_harness import TOKEN, Harness, sse_events

from dot_bridge import dot_limits
from dot_bridge.asb import RPC_METHODS, _unwrap_asb_error

LIMIT = {"codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"}, "message": "Limit."}
CREDITS = {"code": 429, "message": "Your workspace is out of credits. Add credits to continue."}
CODES = {"usage_limit_exceeded": LIMIT, "out_of_workspace_credits": CREDITS}
WIRES = ["responses", "chat/completions", "messages"]


def service_error(code, method="ADD_USER_MESSAGE"):
    return _unwrap_asb_error(RPC_METHODS[method], 429 if method == "ADD_USER_MESSAGE" else None, CODES[code])


def refuse(h, code, when):
    """The service refuses the submission, or it ends the accepted turn."""
    if when == "submission":

        def add(thread, text, **kwargs):
            raise service_error(code)

        h.asb.add_user_message = add
    else:
        h.asb.script = lambda thread, turn, text: [service_error(code, "ATTACH")]


def ask(h, wire, *, stream=False):
    body = {"model": "gpt-6.2-sol", "stream": stream}
    if wire == "responses":
        body["input"] = "check"
    else:
        body.update(messages=[{"role": "user", "content": "check"}], max_tokens=64)
    headers = {"Authorization": f"Bearer {TOKEN}", "anthropic-version": "2023-06-01"}
    return httpx.post(f"{h.base}/v1/{wire}", json=body, headers=headers, timeout=20)


def error_of(reply):
    """The one error of an answer, from its body or from its stream."""
    if not reply.headers["content-type"].startswith("text/event-stream"):
        return reply.json()["error"]
    found = []
    for event in sse_events(reply.text):
        if event.get("type") == "response.failed":
            found.append(event["response"]["error"])
        elif event.get("error"):
            found.append(event["error"])
    [error] = found
    return error


@pytest.fixture
def gateway(tmp_path):
    made = []

    def start(plane, **config):
        if plane == "subagent":
            config = dict(force_plane=None, default_plane="subagent", allow_codex_credits=True) | config
        h = Harness(tmp_path / plane, limit_wait_seconds=0, **config)
        write_auth_json(h.home)
        made.append(h)
        return h

    yield start
    for h in made:
        h.stop()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("when", ["submission", "turn"])
@pytest.mark.parametrize("code", CODES)
def test_a_codex_limit_keeps_429_and_its_own_code(gateway, code, when, wire, stream):
    h = gateway("subagent")
    refuse(h, code, when)
    reply = ask(h, wire, stream=stream)
    error = error_of(reply)
    assert error["code"] == code, reply.text
    assert "Dot" not in error["message"] and dot_limits.WORKER not in json.dumps(error)
    if reply.status_code != 200:
        assert reply.status_code == 429 and reply.headers["x-should-retry"] == "false"
        assert error["type"] == "rate_limit_error"
    else:
        assert stream


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("wire", WIRES)
def test_a_dot_worker_limit_keeps_400_and_one_code(gateway, wire, stream):
    h = gateway("worker")
    refuse(h, "usage_limit_exceeded", "turn")
    reply = ask(h, wire, stream=stream)
    error = error_of(reply)
    assert error["code"] == dot_limits.WORKER and "no reset time" in error["message"], reply.text
    assert reply.status_code == (200 if stream and reply.headers["content-type"].startswith("text/event") else 400)
