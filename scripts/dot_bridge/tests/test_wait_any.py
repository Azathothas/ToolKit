"""Offline wait_any tests. SPDX-License-Identifier: 0BSD"""

from unittest.mock import Mock

import pytest

from dot_bridge.delegate import DelegationManager, DelegationRecord
from dot_bridge.errors import DelegationError
from dot_bridge.wait_any import iter_completed, wait_any


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert 0 < seconds <= 0.1
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr("dot_bridge.wait_any.time", fake)
    return fake


class ScopedManager:
    def __init__(self, clock):
        self.clock = clock
        self.calls = []

    def status(self, delegation_id, *, wait):
        assert wait is False
        self.calls.append(delegation_id)
        states = {"a": "queued", "b": "completed" if self.clock.now >= 0.1 else "running"}
        return {"id": delegation_id, "status": states[delegation_id]}


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled", "timeout"])
def test_ready_in_input_order(clock, state):
    manager = DelegationManager(Mock(), Mock(), ledger=Mock(), profile_name="local")
    for key in ("a", "b"):
        manager._records[key] = DelegationRecord(key, "subagent", "task", None, None, status=state)
    result, rest = wait_any(manager, ["b", "a", "b"], timeout=0)
    assert result == manager.status("b")
    assert rest == ("a",)
    assert clock.now == 0


def test_later_completion(clock):
    manager = ScopedManager(clock)
    result, rest = wait_any(manager, iter(["a", "a", "b"]), timeout=1)
    assert result == {"id": "b", "status": "completed"}
    assert rest == ("a",)
    assert manager.calls == ["a", "b", "a", "b"]
    assert clock.now == 0.1


def test_shared_deadline(clock):
    manager = ScopedManager(clock)
    assert wait_any(manager, ["b", "a", "b"], timeout=0.025) == (None, ("b", "a"))
    assert clock.now == 0.025


def test_short_budget_still_checks_for_completion(clock):
    manager = Mock(spec=DelegationManager)
    manager.status.side_effect = [{"status": "queued"}, {"status": "completed"}]
    assert wait_any(manager, ["a"], timeout=0.04) == ({"status": "completed"}, ())
    assert 0 < clock.now < 0.04


def test_empty(clock):
    manager = ScopedManager(clock)
    assert wait_any(manager, []) == (None, ())
    assert list(iter_completed(manager, [])) == []
    assert not manager.calls and clock.now == 0


def test_unknown_id(clock):
    manager = DelegationManager(Mock(), Mock(), ledger=Mock(), profile_name="local")
    with pytest.raises(DelegationError, match="Unknown delegation id"):
        wait_any(manager, ["missing"])
    assert clock.now == 0


def test_iterator_shares_budget_and_drops_completed_ids(clock):
    manager = ScopedManager(clock)
    results = iter_completed(manager, ["a", "b", "b"], timeout=0.5)
    assert next(results) == ({"id": "b", "status": "completed"}, ("a",))
    clock.now += 0.35  # consumer time counts too
    assert list(results) == [(None, ("a",))]
    assert clock.now == 0.5
    assert manager.calls == ["a", "b", "a", "b"]


def test_iterator_single_scan(clock):
    manager = Mock(spec=DelegationManager)
    manager.status.side_effect = lambda key, *, wait: {"id": key, "status": "failed"}
    assert list(iter_completed(manager, ["b", "a", "b"], timeout=0)) == [
        ({"id": "b", "status": "failed"}, ("a",)),
        ({"id": "a", "status": "failed"}, ()),
    ]
    assert clock.now == 0


def test_deadline_exhausted_during_scan(clock):
    manager = ScopedManager(clock)
    lookup = manager.status

    def slow_status(key, *, wait):
        clock.now += 0.1
        return lookup(key, wait=wait)

    manager.status = slow_status
    assert wait_any(manager, ["a", "b"], timeout=0.1) == (None, ("a", "b"))
    assert manager.calls == ["a"]


def test_fake_lookup_error_propagates(clock):
    manager = ScopedManager(clock)
    with pytest.raises(KeyError, match="missing"):
        wait_any(manager, ["a", "missing"])
    assert manager.calls == ["a", "missing"]
    assert clock.now == 0
