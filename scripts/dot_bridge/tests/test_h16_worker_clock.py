# SPDX-License-Identifier: 0BSD
"""Worker clock conversion and release compatibility at the HTTP boundary."""

from datetime import UTC, datetime
from unittest.mock import Mock

import httpx
import pytest
from conftest import write_auth_json
from test_fix29_m4b import ERROR
from test_room_transport import ROOM, _backend

from dot_bridge import asb
from dot_bridge import dot_limits as limits
from dot_bridge.auth import AuthManager
from dot_bridge.errors import UsageLimitExceededError

OBSERVED = datetime(2026, 12, 19, 5, 12, 31, tzinfo=UTC).timestamp()
HINT = "Try again at 7:17 AM"


def worker_error(home, method, message, delay):
    write_auth_json(home)
    headers = {} if delay is None else {"Retry-After": str(delay)}
    response = httpx.Response(429, json={"error": dict(ERROR, message=message)}, headers=headers)
    with httpx.Client(transport=httpx.MockTransport(lambda _: response)) as transport:
        client = asb.AsbClient(AuthManager(home), http_client=transport)
        with pytest.raises(UsageLimitExceededError) as caught:
            if method == "ListTurns":
                client.list_turns("thread")
            else:
                client.add_user_message("thread", "message")
    return caught.value


def test_worker_clock_uses_utc(tmp_path, monkeypatch):
    clock = Mock(return_value=OBSERVED)
    monkeypatch.setattr(limits, "time", Mock(time=clock))
    error = worker_error(tmp_path, "ListTurns", HINT, None)
    assert error.retry_after == 3600
    fields = limits.retry_fields(error)
    assert fields["reset_at"] == "2026-12-19T07:17:00+00:00"
    assert fields["retry_after"] == "2026-12-19T06:12:31+00:00"
    clock.return_value += 120
    limits.remember_worker(tmp_path, error, turn="refused")
    assert error.retry_after == 3480
    assert limits.health(tmp_path)["reset_at"] == fields["reset_at"]


@pytest.mark.parametrize("delay", [0, 37, 900, 4260])
@pytest.mark.parametrize("method", ["AddUserMessage", "ListTurns"])
def test_worker_explicit_retry_after(tmp_path, method, delay):
    error = worker_error(tmp_path, method, HINT, delay)
    assert error.retry_after == delay


@pytest.mark.parametrize("method", ["AddUserMessage", "ListTurns"])
def test_recording_worker_refusal_preserves_retry_after(tmp_path, method):
    error = worker_error(tmp_path, method, HINT, 4260)
    limits.remember_worker(tmp_path, error, turn="refused")
    assert error.retry_after == 4260


@pytest.mark.parametrize("delay", [None, 37, 900, 4260])
def test_room_clock_keeps_release_behavior(tmp_path, delay):
    headers = {} if delay is None else {"Retry-After": str(delay)}
    response = httpx.Response(429, json={"error": {"code": "usage_limit_exceeded", "message": HINT}}, headers=headers)
    with pytest.raises(UsageLimitExceededError) as caught:
        _backend(tmp_path, lambda _: response).read_messages_raw(ROOM, limit=1)
    assert caught.value.retry_after == delay
    assert limits.retry_fields(caught.value) == {}
