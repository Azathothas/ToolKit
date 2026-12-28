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


@pytest.mark.parametrize(
    ("text", "reset"),
    [
        ("Try again at 7:17 AM.", "2026-12-19T07:17"),
        ("Try again at Dec 20th, 2026 3:36 AM.", "2026-12-20T03:36"),
        ("Try again at Dec 20, 2026 3:36 PM", "2026-12-20T15:36"),
        ("Try again at December 20th, 2026, 3:36 AM.", "2026-12-20T03:36"),
        ("Try again at Jan 2, 2027 11:05 PM.", "2027-01-02T23:05"),
        ("Try again at Dec 19th, 2026 6:00 AM.", "2026-12-19T06:00"),
        # Over, impossible or unknown: no time is better than a wrong one.
        ("Try again at Dec 18th, 2026 3:36 AM.", None),
        ("Try again at Feb 30th, 2027 3:36 AM.", None),
        ("Try again at Dez 20th, 2026 3:36 AM.", None),
        ("Try again at Dec 20th, 2026.", None),
        ("Try again at the end of the day.", None),
    ],
)
def test_named_day(tmp_path, monkeypatch, text, reset):
    monkeypatch.setattr(limits, "time", Mock(time=Mock(return_value=OBSERVED)))
    error = worker_error(tmp_path, "ListTurns", "You've hit the preview limit. " + text, None)
    limits.remember_worker(tmp_path, error, turn="refused")
    data = limits.health(tmp_path)
    if not reset:
        assert not data.get("reset_at") and "gave no reset time" in limits.refusal_text(data)
        return
    assert limits.retry_fields(error)["reset_at"] == data["reset_at"] == reset + ":00+00:00"
    # The clock names no zone, so the account is tested again within the hour.
    assert error.retry_after == min(3600, datetime.fromisoformat(data["reset_at"]).timestamp() - OBSERVED)
    day = "" if "2026" not in text and "2027" not in text else reset[:10] + " "
    assert f"is read as {day}{reset[11:]} UTC" in limits.refusal_text(data)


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


def refused_at(tmp_path, monkeypatch, day, clock_text):
    """The evidence of an account after one refusal at this moment, and the clock of this PC."""
    at = datetime.fromisoformat(day + "+00:00").timestamp()
    clock = Mock(return_value=at)
    monkeypatch.setattr(limits, "time", Mock(time=clock))
    error = worker_error(tmp_path, "ListTurns", f"You've hit your limit. Try again at {clock_text}.", None)
    limits.remember_worker(tmp_path, error, turn="refused")
    return at, clock, error


@pytest.mark.parametrize(
    ("seen", "text", "reset"),
    [
        ("2026-12-28T02:25:04", "2:25 AM", "2026-12-28T02:25"),  # The measured case: 24 h were stored.
        ("2026-12-28T02:25:00", "2:25 AM", "2026-12-28T02:25"),
        ("2026-12-28T02:25:59", "02:25", "2026-12-28T02:25"),
        ("2026-12-28T00:00:04", "12:00 AM", "2026-12-28T00:00"),
        ("2026-12-28T00:01:04", "11:58 PM", "2026-12-27T23:58"),  # Over midnight.
        ("2026-12-28T02:30:59", "2:25 AM", "2026-12-28T02:25"),  # The clock of this PC is five minutes fast.
        ("2026-12-28T02:25:04", "Dec 28th, 2026 2:25 AM", "2026-12-28T02:25"),
    ],
)
def test_a_clock_of_this_minute_means_now(tmp_path, monkeypatch, seen, text, reset):
    at, clock, error = refused_at(tmp_path, monkeypatch, seen, text)
    data = limits.health(tmp_path)
    assert data["reset_at"] == reset + ":00+00:00"
    due = datetime.fromisoformat(data["retry_after"]).timestamp()
    assert 30 <= due - at <= 60 and 30 <= error.retry_after <= 60
    assert limits.blocked(data)
    clock.return_value = due
    assert limits.health(tmp_path)["probe_due"] and not limits.blocked(limits.health(tmp_path))
    limits.admit(tmp_path)  # Without force.


@pytest.mark.parametrize(
    ("seen", "text", "reset", "wait"),
    [
        ("2026-12-28T02:22:04", "2:25 AM", "2026-12-28T02:25", 176),  # The clock of this PC is three minutes slow.
        ("2026-12-28T23:58:30", "12:01 AM", "2026-12-29T00:01", 150),
        ("2026-12-28T02:31:00", "2:25 AM", "2026-12-29T02:25", 3600),  # Six minutes back is tomorrow.
        ("2026-12-28T00:03:30", "11:57 PM", "2026-12-28T23:57", 3600),
        ("2026-12-28T12:00:00", "3:00 AM", "2026-12-29T03:00", 3600),
    ],
)
def test_another_clock_keeps_its_day_and_a_bounded_wait(tmp_path, monkeypatch, seen, text, reset, wait):
    at, clock, error = refused_at(tmp_path, monkeypatch, seen, text)
    data = limits.health(tmp_path)
    assert data["reset_at"] == reset + ":00+00:00" and error.retry_after == wait
    assert datetime.fromisoformat(data["retry_after"]).timestamp() == at + wait
    # Never blocked for a day: a try without force is due within the hour.
    clock.return_value = at + wait
    limits.admit(tmp_path)


def test_a_second_refusal_of_the_same_minute_waits_again_and_a_success_ends_it(tmp_path, monkeypatch):
    at, clock, _ = refused_at(tmp_path, monkeypatch, "2026-12-28T02:25:04", "2:25 AM")
    clock.return_value = at + 50
    error = worker_error(tmp_path, "ListTurns", "Try again at 2:25 AM.", None)
    limits.remember_worker(tmp_path, error, turn="second")
    data = limits.health(tmp_path)
    assert data["count"] == 2 and 30 <= error.retry_after <= 60 and limits.blocked(data)
    clock.return_value = at + 100
    limits.remember_success(tmp_path, limits.scope(tmp_path), turn="third")
    assert limits.health(tmp_path)["state"] == "served"
