# SPDX-License-Identifier: 0BSD
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dot_bridge import codex_limits as limits
from dot_bridge.backend import DotsBackendClient


@pytest.fixture
def closed(tmp_path, monkeypatch):
    monkeypatch.setattr(limits, "_path", lambda: tmp_path / "codex_limit.json")
    monkeypatch.setattr(limits, "scope", lambda home: home.name)
    clock = SimpleNamespace(time=Mock(return_value=1800000000), monotonic=Mock(return_value=1000))
    monkeypatch.setattr(limits, "time", clock)
    home = Path("/home/user")
    limits.remember(home)
    return home, clock


def usage(percent):
    window = dict(used_percent=percent)
    return dict(
        rate_limit=dict(
            allowed=percent < 100, limit_reached=percent >= 100, primary_window=window, secondary_window=window
        )
    )


def read(home, fetch):
    client = SimpleNamespace(auth=SimpleNamespace(codex_home=home), request_json=fetch)
    return DotsBackendClient.get_usage(client)


def test_rolling_reset(closed):
    home, clock = closed
    for percent in [100, 100, 0, 100, 100, 100, 0, 100, 100, 100, 100, 0]:
        clock.monotonic.return_value += 60
        read(home, Mock(return_value=usage(percent)))
        assert limits.blocked(limits.health(home))
    read(home, Mock(return_value=usage(0)))
    assert limits.blocked(limits.health(home))
    clock.monotonic.return_value += 10
    read(home, Mock(return_value=usage(0)))
    assert limits.health(home)["state"] == "unknown"


def test_shared_probe_budget(closed):
    home, clock = closed
    other = home / "other"
    limits.remember(other)
    assert limits.reserve([home, other]) == home
    for _ in range(10):
        assert limits.reserve([other]) is None
    clock.monotonic.return_value += 300
    assert limits.reserve([home, other]) == other


def test_refusal_wins_even_at_same_wall_time(closed):
    home, clock = closed
    read(home, Mock(return_value=usage(0)))
    before = limits.ticket(home)
    clock.monotonic.return_value += 10
    limits.remember(home)
    limits.observe(before, usage(0))
    limits.served(before)
    assert limits.blocked(limits.health(home))
    read(home, Mock(return_value=usage(0)))
    assert limits.blocked(limits.health(home))


def test_wall_jumps_do_not_expire_or_extend_cooldowns(closed):
    home, clock = closed
    assert limits.reserve([home]) == home
    clock.time.return_value += 86400
    assert limits.blocked(limits.health(home))
    assert limits.reserve([home]) is None
    clock.time.return_value -= 172800
    clock.monotonic.return_value += limits.UNKNOWN_S
    assert not limits.blocked(limits.health(home))


def test_incomplete_or_denied_usage_breaks_confirmation(closed):
    home, clock = closed
    incomplete = usage(0)
    del incomplete["rate_limit"]["secondary_window"]
    for denied in [incomplete, dict(usage(0), spend_control={"reached": True})]:
        read(home, Mock(return_value=usage(0)))
        clock.monotonic.return_value += 10
        read(home, Mock(return_value=denied))
        clock.monotonic.return_value += 10
        read(home, Mock(return_value=usage(0)))
        assert limits.blocked(limits.health(home))


def test_unreadable_schedule_never_grants_an_extra_probe(closed, monkeypatch):
    home, _ = closed
    assert limits.reserve([home]) == home
    original = limits.read_shared

    def read_schedule(path):
        if path.name == "codex_checks.json":
            raise PermissionError()
        return original(path)

    monkeypatch.setattr(limits, "read_shared", read_schedule)
    assert limits.reserve([home]) is None


def test_recreated_refusal_rejects_old_preview_and_turn(closed, monkeypatch):
    home, _ = closed
    monkeypatch.setattr(limits, "scope", lambda home: "a" * 64)
    limits.remember(home)
    before = limits.ticket(home)
    ref = limits.refusals()[0]["ref"]
    assert limits.clear(ref, True)["status"] == "cleared"
    limits.remember(home)
    assert limits.clear(ref, True)["status"] == "stale"
    limits.served(before)
    assert limits.blocked(limits.health(home))


def test_failed_usage_interrupts_confirmation(closed):
    home, clock = closed
    read(home, Mock(return_value=usage(0)))
    clock.monotonic.return_value += 10
    with pytest.raises(PermissionError):
        read(home, Mock(side_effect=PermissionError))
    read(home, Mock(return_value=usage(0)))
    assert limits.blocked(limits.health(home))


def test_overlapping_requests_cannot_confirm_each_other(closed):
    home, clock = closed

    def delayed(*args):
        read(home, Mock(return_value=usage(0)))
        clock.monotonic.return_value += 10
        return usage(0)

    read(home, delayed)
    assert limits.blocked(limits.health(home))


def test_fifty_waiters_share_one_early_retry(closed):
    from concurrent.futures import ThreadPoolExecutor

    home, clock = closed
    for _ in range(2):
        read(home, Mock(return_value=usage(0)))
        clock.monotonic.return_value += 10

    def dispatch(_):
        try:
            return limits.admit(home)
        except limits.RecordedLimit:
            return None

    with ThreadPoolExecutor(50) as pool:
        tickets = list(filter(None, pool.map(dispatch, range(50))))
    assert len(tickets) == 1
    limits.served(tickets[0])
    assert not limits.ticket(home)


def test_typed_retry_is_not_a_reset(closed):
    home, clock = closed
    due = limits._stamp(clock.time() + 120)
    limits.remember(home, retry_at=due)
    evidence = limits.health(home)
    assert evidence["retry_after"] == due and evidence["reset_at"] is None


def test_optional_probe_does_not_wait_for_writer(closed, monkeypatch):
    home, _ = closed
    original = limits.FileLock
    lock = Mock(wraps=original)
    monkeypatch.setattr(limits, "FileLock", lock)
    with original(str(limits._path()) + ".lock"):
        assert limits.reserve([home]) is None
    assert lock.call_args.kwargs["timeout"] == 0
    assert limits.reserve([home]) == home


def test_expired_refusal_does_not_require_readable_schedule(closed):
    home, clock = closed
    clock.time.return_value += limits.UNKNOWN_S
    clock.monotonic.return_value += limits.UNKNOWN_S
    limits._path().with_name("codex_checks.json").write_text("{")
    assert not limits.blocked(limits.health(home))
    limits.admit(home)


def test_consume_current_retry_when_selection_races_replacement(closed, monkeypatch):
    home, clock = closed
    original = limits.ticket

    def replace_before_lock(profile, **kwargs):
        before = original(profile, **kwargs)
        limits.remember(profile)
        for _ in range(2):
            limits.observe(original(profile), usage(0))
            clock.monotonic.return_value += 10
        return before

    monkeypatch.setattr(limits, "ticket", replace_before_lock)
    assert limits.admit(home) == original(home)
    assert limits.blocked(limits.health(home))


def test_short_service_reset_keeps_its_time_after_pool_scheduling(closed):
    home, clock = closed
    reset = limits._stamp(clock.time() + 15)
    retry = limits._stamp(clock.time() + limits.LEAST_S)
    assert limits.remember(home, reset) == retry
    evidence = limits.member_evidence(home)
    assert evidence["retry_after"] == retry
    assert evidence["reset_at"] == reset


def test_a_previous_boot_cannot_extend_a_pool_deadline(closed):
    import json

    home, clock = closed
    path = limits._path().with_name("codex_checks.json")
    data = json.loads(path.read_bytes())
    data["accounts"][home.name]["boot"] = "previous-boot"
    path.write_text(json.dumps(data), encoding="utf-8")
    # The PC was off overnight. Its new uptime happens to exceed the old anchor.
    clock.time.return_value += 86400
    clock.monotonic.return_value += 1
    assert not limits.blocked(limits.health(home))


def test_damaged_readiness_flag_cannot_offer_a_trial(closed, monkeypatch):
    import json

    home, _ = closed
    key = "a" * 64
    monkeypatch.setattr(limits, "scope", lambda _: key)
    limits.remember(home)
    path = limits._path().with_name("codex_checks.json")
    data = json.loads(path.read_bytes())
    data["accounts"][key]["ready"] = "false"
    path.write_text(json.dumps(data), encoding="utf-8")

    assert limits.blocked(limits.health(home))
    assert "early_retry" not in limits.refusals()[0]
    with pytest.raises(limits.RecordedLimit):
        limits.admit(home)


def test_contended_closed_reading_and_completion_have_zero_lock_wait(closed, monkeypatch):
    import subprocess
    import sys

    home, clock = closed
    before = limits.ticket(home)
    for _ in range(2):
        read(home, Mock(return_value=usage(0)))
        clock.monotonic.return_value += 10
    assert not limits.blocked(limits.health(home))
    lock = limits.FileLock
    attempts = Mock(wraps=lock)
    monkeypatch.setattr(limits, "FileLock", attempts)
    path = limits._path()
    with lock(str(path) + ".lock"):
        read(home, Mock(return_value=usage(100)))
        assert [call.kwargs["timeout"] for call in attempts.call_args_list] == [0]
        assert limits.blocked(limits.health(home))
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
import sys
from pathlib import Path
from dot_bridge import codex_limits as limits
limits._path = lambda: Path(sys.argv[1])
limits.scope = lambda home: home.name
limits.time.time = lambda: 1800000000
limits.time.monotonic = lambda: 1020
assert limits.blocked(limits.health(Path('/home/user')))
""",
                str(path),
            ],
            check=True,
            timeout=15,
        )
    with pytest.raises(limits.RecordedLimit):
        limits.admit(home)
    attempts.reset_mock()
    with lock(str(path) + ".lock"):
        limits.served(before)
        assert [call.kwargs["timeout"] for call in attempts.call_args_list] == [0]
        assert not limits.blocked(limits.health(home))
    assert limits.admit(home) is None


def test_deferred_reading_does_not_cancel_the_next_refusal(closed):
    home, clock = closed
    old = limits.ticket(home)
    limits.remember(home)
    for _ in range(2):
        limits.observe(limits.ticket(home), usage(0))
        clock.monotonic.return_value += 10
    with limits.FileLock(str(limits._path()) + ".lock"):
        limits.observe(old, usage(100))
        limits.served(old)
    assert limits.admit(home) == limits.ticket(home) != old
