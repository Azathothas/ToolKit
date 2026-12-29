# SPDX-License-Identifier: 0BSD
"""What a client reads at a usage limit: a Codex limit and a Dot worker limit, on each protocol."""

import json
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import httpx
import pytest
from conftest import write_auth_json
from provider_harness import TOKEN, Harness, sse_events
from test_worker_plane import notif

from dot_bridge import dot_limits, machine_rules
from dot_bridge.agent_spec import ERROR_CODES
from dot_bridge.analytics import AnalyticsLedger, QuotaInspector
from dot_bridge.asb import RPC_METHODS, _unwrap_asb_error
from dot_bridge.errors import BackendError
from dot_bridge.machine_supervisor import Supervisor
from dot_bridge.quota_cache import codex_limit, full_windows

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


def code_of(error):
    """A failed Responses stream has the one code that ends the coding client with the text. `reason` has ours."""
    return error["reason"] if error["code"] == "invalid_prompt" else error["code"]


def check_429(reply, wire):
    error = reply.json()["error"]
    assert reply.status_code == 429 and reply.headers["x-should-retry"] == "false"
    if wire == "responses":
        # Measured with the coding client: any other type hides the text, and Retry-After then puts it to sleep.
        assert error["type"] == "usage_limit_reached"
        assert reply.headers["x-codex-promo-message"] == error["message"].rstrip(".")
    else:
        assert error["type"] == "rate_limit_error" and "x-codex-promo-message" not in reply.headers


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
    assert code_of(error) == code, reply.text
    assert "Dot" not in error["message"] and dot_limits.WORKER not in json.dumps(error)
    if reply.status_code != 200:
        check_429(reply, wire)
    else:
        assert stream and (error["code"] == "invalid_prompt") == (wire == "responses")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("wire", WIRES)
def test_a_dot_worker_limit_keeps_400_and_one_code(gateway, wire, stream):
    h = gateway("worker")
    refuse(h, "usage_limit_exceeded", "turn")
    reply = ask(h, wire, stream=stream)
    error = error_of(reply)
    assert error["code"] == dot_limits.WORKER and "no reset time" in error["message"], reply.text
    assert reply.status_code == (200 if stream and reply.headers["content-type"].startswith("text/event") else 400)


def window(used, length, reset):
    return {"used_percent": used, "limit_window_seconds": length, "reset_at": reset}


@pytest.fixture
def now():
    """The time of this test. A whole run comes here many minutes after it loaded this file."""
    return time.time()


@pytest.fixture
def measured(now):
    """The measured case: the service named the workspace credits, and only the short window was full."""
    return {
        "primary_window": window(100, 18000, now + 7200),
        "secondary_window": window(16, 604800, now + 300000),
    }


def windows(h, limits):
    """Give the gateway a real quota reader over a stand-in for the usage service."""
    backend, asb = Mock(), Mock()
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    if isinstance(limits, Exception):
        backend.get_usage.side_effect = asb.read_account_rate_limits.side_effect = limits
    else:
        backend.get_usage.return_value = {"rate_limit": limits}
    h.bundle.quota = QuotaInspector(backend, asb, AnalyticsLedger(h.home))
    return backend


def stamp(seconds):
    return datetime.fromtimestamp(int(seconds), UTC)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("when", ["submission", "turn"])
@pytest.mark.parametrize("code", CODES)
def test_a_full_window_has_one_form_whatever_the_service_calls_it(gateway, now, measured, code, when, wire, stream):
    h = gateway("subagent")
    windows(h, measured)
    refuse(h, code, when)
    reply = ask(h, wire, stream=stream)
    error = error_of(reply)
    reset = stamp(now + 7200)
    assert code_of(error) == "usage_limit_exceeded" and error["service_code"] == code, reply.text
    assert error["full_windows"] == ["five_hour"]
    assert error["windows"]["weekly"]["used_percent"] == 16
    assert abs(datetime.fromisoformat(error["reset_at"]) - reset) <= timedelta(seconds=1)
    assert error["retry_after"] == error["reset_at"]
    assert "Full: 5-hour window (used: 5-hour 100%, weekly 16%)" in error["message"]
    assert f"{datetime.fromisoformat(error['reset_at']):%Y-%m-%d %H:%M} UTC" in error["message"]
    assert "out of credits" not in error["message"] and "Upstream" not in error["message"]
    if reply.status_code != 200:
        check_429(reply, wire)
        assert 7000 < int(reply.headers["retry-after"]) <= 7200
        if wire == "responses":
            assert error["resets_at"] == int(reset.timestamp())


@pytest.mark.parametrize("code", CODES)
def test_unreadable_windows_are_named_and_never_guessed(gateway, code):
    h = gateway("subagent")
    windows(h, BackendError("down", status_code=503))
    refuse(h, code, "submission")
    reply = ask(h, "responses")
    error = reply.json()["error"]
    assert reply.status_code == 429 and error["code"] == code
    assert "could not be read" in error["message"] and "dot_bridge quota" in error["message"]
    assert error["full_windows"] == [] and error["windows"] is error["reset_at"] is error["retry_after"] is None
    assert "retry-after" not in reply.headers


def test_credits_without_a_full_window_stay_credits():
    limits = {"five_hour_window": {"used_percent": 94, "reset_at": None}}
    code, message, fields = codex_limit(limits, "out_of_workspace_credits")
    assert code == "out_of_workspace_credits" and "workspace is out of credits" in message
    assert fields["full_windows"] == [] and fields["reset_at"] is None


def test_two_full_windows_end_with_the_later_reset_and_an_old_reset_is_not_full():
    now = datetime(2026, 12, 28, 12, tzinfo=UTC)

    def window(hours, used=100):
        return {"used_percent": used, "reset_at": (now + timedelta(hours=hours)).isoformat()}

    snapshot = {"five_hour_window": window(1), "weekly_window": window(50)}
    _, message, fields = codex_limit(snapshot, "usage_limit_exceeded", now=now)
    assert fields["full_windows"] == ["five_hour", "weekly"] and "2026-12-30 14:00 UTC" in message
    assert fields["reset_in_s"] == 50 * 3600 and "50 h remaining" in message
    snapshot["weekly_window"] = {"used_percent": 100, "reset_at": None}
    _, message, fields = codex_limit(snapshot, "usage_limit_exceeded", now=now, retry_after=60)
    assert fields["reset_at"] is None and "gave no reset time" in message
    assert fields["retry_after"] == "2026-12-28T12:01:00+00:00"
    snapshot = {"five_hour_window": window(-1), "weekly_window": window(50, 16)}
    assert codex_limit(snapshot, "usage_limit_exceeded", now=now)[2]["full_windows"] == []


def test_a_reading_from_before_the_refusal_is_read_again(tmp_path, now, measured):
    open_window = {"primary_window": window(97, 18000, now + 7200)}
    h = Mock(home=tmp_path)
    backend = windows(h, open_window)
    quota = h.bundle.quota
    quota.preflight()
    backend.get_usage.return_value = {"rate_limit": measured}
    assert full_windows(quota.after_refusal())[1] == ["five_hour"] and backend.get_usage.call_count == 2
    # A reading that shows the full window serves the next refusals.
    assert full_windows(quota.after_refusal())[1] == ["five_hour"] and backend.get_usage.call_count == 2


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("plane", ["room", "worker"])
def test_the_daily_limit_is_shown_and_ends_the_client(gateway, plane, wire, stream):
    def script(thread, turn, text):
        ended = {"id": turn, "status": "TURN_STATUS_COMPLETED", "server_notice": dot_limits.DAILY}
        return [notif("turnCompleted", threadId=thread, turn=ended)]

    h = gateway(plane, force_plane=plane)
    h.bundle.delegates.delegate.return_value = {
        "status": "completed",
        "server_notice": dot_limits.DAILY,
        "text": "Private",
    }
    h.asb.script = script
    reply = ask(h, wire, stream=stream)
    error = error_of(reply)
    assert code_of(error) == dot_limits.DAILY and error["source"] == "server_notice", reply.text
    assert "daily limit" in error["message"] and "gave no reset time" in error["message"]
    assert "gateway operator" in error["message"]
    assert "Private" not in reply.text and "retry-after" not in reply.headers and "resets_at" not in error
    if reply.status_code != 200:
        check_429(reply, wire)
    else:
        assert stream and (error["code"] == "invalid_prompt") == (wire == "responses")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("limit", ["daily", "codex"])
def test_a_worker_on_a_machine_keeps_the_code_of_its_limit(gateway, measured, limit, stream):
    """The supervisor of the machines reads the answers on their way to the coding client."""
    if limit == "daily":
        h, code = gateway("room", force_plane="room"), dot_limits.DAILY
        h.bundle.delegates.delegate.return_value = {"status": "completed", "server_notice": code, "text": "x"}
    else:
        h, code = gateway("subagent"), "usage_limit_exceeded"
        windows(h, measured)
        refuse(h, code, "turn")
    reply = ask(h, "responses", stream=stream)
    if reply.status_code == 200:
        [raw] = [line[5:] for line in reply.text.splitlines() if line.startswith("data:") and "response.failed" in line]
        found, error = Supervisor.failure(raw), json.loads(raw)["response"]["error"]
    else:
        found, error = Supervisor.failure(reply.text, whole=True), reply.json()["error"]
    # A window of credits has a time at which it opens. The worker passes it on. The daily limit names none here.
    opens = error.get("retry_after") or error.get("reset_at")
    assert found == (code, None, opens if limit != "daily" else None)
    assert limit == "daily" or opens
    turn = {"state": "done", "exit_code": 1, "error": "You have hit your usage limit"}
    ended = machine_rules.stop(turn, go_on="send", new="new", place="here", refusal={"code": code}, known=ERROR_CODES)
    assert ended[:3] == ("failed", code, "gateway_refused" if limit == "daily" else "credit_limit")


def test_an_invalid_prompt_of_the_service_stays_one():
    failed = {"type": "response.failed", "response": {"error": {"code": "invalid_prompt", "message": "no"}}}
    assert Supervisor.failure(json.dumps(failed)) == ("invalid_prompt", None, None)
