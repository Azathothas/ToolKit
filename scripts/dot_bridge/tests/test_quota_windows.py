# SPDX-License-Identifier: 0BSD
import json
import time

import pytest
from conftest import write_auth_json
from test_fix29_m4b import typed
from test_fix34_h3b import invoke
from test_fix34_h3b import services as services

from dot_bridge import status
from dot_bridge.cli import main


def test_windows_and_cached_display(tmp_path, capsys, services):
    backend, asb = services
    backend.get_rate_limit_reset_credits.return_value = {}
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    backend.get_usage.return_value = {
        "rate_limit": {
            "limit_reached": True,
            "primary_window": {"used_percent": 100, "reset_at": 2051222400, "limit_window_seconds": 604800},
            "secondary_window": {"used_percent": 0, "reset_at": 2051136000, "limit_window_seconds": 18000},
        }
    }
    asb.read_account_rate_limits.return_value = {
        "rateLimits": {"primary": {"usedPercent": None, "windowDurationMins": None}}
    }
    code, snap = invoke(tmp_path, capsys, "quota")
    assert code == 0
    summary = snap["codex"]
    assert summary["window_5h"] == dict(
        used_percent=0, resets_at="2034-12-31T00:00:00Z", limit_reached=False, source="wham_usage"
    )
    assert summary["window_week"] == dict(
        used_percent=100, resets_at="2035-01-01T00:00:00Z", limit_reached=True, source="wham_usage"
    )
    assert summary["limit_reached"] and summary["asb_nulls"]
    assert status._codex_summary(tmp_path)["limit_reached"]
    for command in ("quota", "doctor", "status"):
        main(["--codex-home", str(tmp_path), command])
        output = capsys.readouterr().out
        assert "5h 0%" in output and "weekly 100%" in output
        assert "limit reached" in output and "ASB" in output and "null" in output
    main(["--codex-home", str(tmp_path), "doctor", "--json"])
    assert json.loads(capsys.readouterr().out)["codex"]["window_week"]["limit_reached"]


def test_profile_quota_estimates(tmp_path, capsys, services, monkeypatch):
    monkeypatch.setattr("dot_bridge.dot_limits.FEW_TOKENS", 1)
    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.dot_limits import WORKER

    config = tmp_path / "profiles.json"
    homes = {name: tmp_path / name for name in ("default", "second")}
    config.write_text(json.dumps({"profiles": {n: {"codexHomeDir": str(h)} for n, h in homes.items()}}))
    for home in homes.values():
        home.mkdir()
        write_auth_json(home)
    ledger = AnalyticsLedger(homes["second"])
    for n, count in enumerate((100, None, None, 80)):
        ledger.record_turn(
            profile="second",
            plane="worker",
            model="model",
            status="completed" if count else "failed",
            usage={"input_tokens": count} if count else None,
            response_id=str(n),
            error_code=None if count else WORKER,
        )
    backend, asb = services
    backend.get_usage.return_value = backend.get_rate_limit_reset_credits.return_value = {}
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    asb.read_account_rate_limits.return_value = {}
    cmd = ["--config", str(config), "--profile", "second", "quota", "--all-profiles"]
    assert main([*cmd, "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["profiles"]
    assert [r["profile"] for r in rows] == ["default", "second"]
    assert rows[0]["dot"]["worker_usage"]["estimated_percent"] is None
    usage = rows[1]["dot"]["worker_usage"]
    assert (usage["tokens"], usage["tokens_at_refusals"], usage["estimated_percent"]) == (80, [100], 80)
    assert usage["requests"] == 1 and usage["warning"]
    assert main(cmd) == 0
    text = capsys.readouterr().out
    assert "Estimated level 80%" in text and "WARNING" not in text
    assert usage["new_warnings"] == [80]


def test_worker_usage_keeps_named_reset_after_success(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from unittest.mock import Mock
    from dot_bridge import dot_limits

    start = datetime(2026, 12, 20, 10, tzinfo=UTC).timestamp()
    clock = Mock(return_value=start)
    monkeypatch.setattr(dot_limits, "time", Mock(time=clock))
    write_auth_json(tmp_path)
    dot_limits.remember_worker(tmp_path, typed("Try again at 10:15 AM."))
    clock.return_value += 1000
    dot_limits.remember_success(tmp_path, dot_limits.scope(tmp_path))
    records = [
        dict(ts=dot_limits._stamp(start + n), plane="worker", status="completed", usage_known=True, total_tokens=n)
        for n in (1, 1001)
    ]
    usage = dot_limits.snapshot(tmp_path, now=start + 1002, records=records)["worker_usage"]
    assert (usage["tokens"], usage["basis"], usage["since"]) == (
        1001,
        "first observed turn",
        dot_limits._stamp(start + 1001),
    )


def test_missing_windows_are_not_zero():
    from dot_bridge.analytics import codex_summary

    summary = codex_summary({}, {"rateLimits": {"primary": {"usedPercent": 0}}})
    assert summary["window_week"]["used_percent"] is None
    assert summary["window_5h"]["limit_reached"] is None
    assert not summary["asb_nulls"]


@pytest.mark.parametrize(
    ("position", "seconds", "five", "week"),
    [
        ("primary", 604800, None, 69),
        ("secondary", 18000, 69, None),
    ],
)
def test_one_classified_window_and_alternate_asb(tmp_path, capsys, services, position, seconds, five, week):
    backend, asb = services
    backend.get_rate_limit_reset_credits.return_value = {}
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    backend.get_usage.return_value = {
        "rate_limit": {position + "_window": dict(used_percent=69, limit_window_seconds=seconds)}
    }
    primary = {"usedPercent": None, "windowDurationMins": None}
    asb.read_account_rate_limits.return_value = {
        "rateLimitsByLimitId": {
            "values": {
                "codex": {"primary": primary, "account_id": "private"},
                "private": {"primary": {"usedPercent": 99}},
            }
        }
    }
    _, quota = invoke(tmp_path, capsys, "quota")
    assert quota["asb_rate_limits"] == {"rateLimits": {"primary": primary}}
    _, doctor = invoke(tmp_path, capsys, "doctor")
    for doc in (quota, doctor):
        assert doc["codex"]["asb_nulls"]
        assert doc["codex"]["window_5h"]["used_percent"] == five
        assert doc["codex"]["window_week"]["used_percent"] == week
    _, screen = invoke(tmp_path, capsys, "status")
    cached = screen["quota"]["Codex"]
    assert cached["asb_nulls"]
    assert cached["five_hour"]["used_percent"] == five
    assert cached["weekly"]["used_percent"] == week


def test_positional_cache_still_works(tmp_path):
    from dot_bridge.analytics import codex_summary
    from dot_bridge.quota_cache import store_preflight

    # Older caches can mix header counters into a WHAM preflight without per-window provenance.
    old = dict(source="wham_usage", primary_used_percent=0, secondary_used_percent=69)
    store_preflight(tmp_path, old)
    assert codex_summary(old)["window_5h"]["used_percent"] == 0
    assert status._codex_summary(tmp_path)["weekly"]["used_percent"] == 69
    assert codex_summary(old)["window_5h"]["source"] is None
    assert status._codex_summary(tmp_path)["weekly"]["source"] is None


def test_retry_evidence_survives_expiry(tmp_path, capsys, services, monkeypatch):
    from unittest.mock import Mock

    from dot_bridge import dot_limits

    write_auth_json(tmp_path)
    clock = Mock(return_value=1800000000)
    monkeypatch.setattr(dot_limits, "time", Mock(time=clock))
    backend, asb = services
    backend.get_usage.return_value = backend.get_rate_limit_reset_credits.return_value = {}
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    asb.read_account_rate_limits.return_value = {}
    dot_limits.remember_worker(tmp_path, typed("limit"))
    for elapsed in (90, 3600):
        clock.return_value = 1800000000 + elapsed
        for command, key in (("quota", "dot"), ("doctor", "dot_quota")):
            _, doc = invoke(tmp_path, capsys, command)
            row = doc[key]["planes"]["worker"]
            assert row["retry_after"] == dot_limits._stamp(1800000600)
            assert row["retry_after_source"] == "bridge backoff"
            if elapsed == 3600:
                assert row["probe_due"] and row["probe_command"] == "dot_bridge dot-worker probe"


@pytest.mark.parametrize("header_age", [0, 3600])
def test_header_beside_weekly_wham(tmp_path, services, header_age):
    import time

    from dot_bridge.analytics import AnalyticsLedger, QuotaInspector

    backend, asb = services
    backend.get_usage.return_value = {
        "rate_limit": {"primary_window": {"used_percent": 94, "limit_window_seconds": 604800}}
    }
    backend.get_last_codex_rate_limit_headers.return_value = (
        {"x-codex-primary-used-percent": "27", "x-codex-primary-window-minutes": "300"},
        time.monotonic() - header_age,
    )
    backend.get_rate_limit_reset_credits.return_value = asb.read_account_rate_limits.return_value = {}
    report = QuotaInspector(backend, asb, AnalyticsLedger(tmp_path)).snapshot()["codex"]
    cached = status._codex_summary(tmp_path)
    for short, week in ((report["window_5h"], report["window_week"]), (cached["five_hour"], cached["weekly"])):
        assert (short["used_percent"], short["source"]) == ((None, None) if header_age else (27, "x_codex_headers"))
        assert (week["used_percent"], week["source"]) == (94, "wham_usage")


@pytest.mark.parametrize("by_id", [True, False])
def test_asb_admission_matches_original_envelope(tmp_path, services, by_id):
    from dot_bridge.agents import require_quota
    from dot_bridge.analytics import AnalyticsLedger, QuotaInspector
    from dot_bridge.errors import BridgeError

    backend, asb = services
    backend.get_usage.side_effect = BridgeError("synthetic failure")
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    backend.get_rate_limit_reset_credits.return_value = {}
    limits = {"primary": {"usedPercent": 100, "windowDurationMins": 300}}
    asb.read_account_rate_limits.return_value = (
        {"rateLimitsByLimitId": {"values": {"codex": limits}}} if by_id else {"rateLimits": limits}
    )
    inspector = QuotaInspector(backend, asb, AnalyticsLedger(tmp_path))
    assert inspector.snapshot()["codex"]["window_5h"]["used_percent"] == 100
    preflight = inspector.preflight()
    if by_id:
        assert preflight["allowed"] is preflight["limit_reached"] is preflight["primary_used_percent"] is None
        require_quota(preflight)
    else:
        assert preflight["allowed"] is False and preflight["primary_used_percent"] == 100
        with pytest.raises(BridgeError) as error:
            require_quota(preflight)
        assert error.value.code == "out_of_credits"


def test_quota_counts_legacy_utc_timestamps_in_local_timezone(tmp_path, monkeypatch):
    import time
    from datetime import UTC, datetime, timedelta
    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.dot_limits import snapshot

    if not hasattr(time, "tzset"):
        pytest.skip("requires POSIX timezone selection")
    now = datetime.now(UTC)
    stamp = (now - timedelta(minutes=1)).replace(tzinfo=None).isoformat()
    AnalyticsLedger(tmp_path).record_turn(
        profile="default", plane="worker", status="completed", usage={"input_tokens": 12}, ts=stamp
    )
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "UTC+8")
            time.tzset()
            assert snapshot(tmp_path, now=now.timestamp())["worker_usage"]["tokens"] == 12
    finally:
        time.tzset()


def test_future_refusal_does_not_become_a_quota_sample(tmp_path, monkeypatch):
    from unittest.mock import Mock
    import time
    from dot_bridge import dot_limits

    now = time.time()
    write_auth_json(tmp_path)
    monkeypatch.setattr(dot_limits, "time", Mock(time=lambda: now + 3600))
    dot_limits.remember_worker(tmp_path, typed("limit"))
    rows = [dict(ts=dot_limits._stamp(now - 60), plane="worker", status="completed", usage_known=True, total_tokens=10)]
    usage = dot_limits.snapshot(tmp_path, now=now, records=rows)["worker_usage"]
    assert usage["tokens"] == 10 and usage["estimated_limit_tokens"] == 500000000 and not usage["warning"]


def test_first_turn_window_idle_gap_and_pace():
    from dot_bridge import dot_limits as limits

    now = 1800000000

    def turn(at, count):
        return (at, dict(plane="worker", status="completed", total_tokens=count, usage_known=True))

    rows = [turn(now - 91000, 499000000), turn(now - 4000, 300000000), turn(now - 60, 100000000)]
    usage = limits._worker_usage(rows, {}, now)
    assert usage["since"] == limits._stamp(now - 4000)
    assert usage["estimated_end_at"] == limits._stamp(now - 4000 + 86400)
    assert usage["tokens"] == 400000000
    assert usage["estimated_empty_at"] == limits._stamp(now + 3600)
    assert usage["limit_basis"] == "500M fallback"
    assert usage["warning_threshold"] == 80
    expired = limits._worker_usage(rows, {}, now - 4000 + 86400)
    assert expired["since"] is expired["estimated_empty_at"] is None
    assert expired["tokens"] == 0


def test_an_outlier_and_a_refusal_after_a_few_tokens_are_no_measure():
    """The real sizes of one account. By the largest window it was at 47 % when the service refused."""
    from dot_bridge import dot_limits as limits

    rows, at = [], 1800000000
    assert limits.FALLBACK_TOKENS // limits.FEW_TOKENS == 100
    few = [
        (at, dict(plane="worker", status="completed", total_tokens=10_000, usage_known=True)),
        (at + 10, dict(plane="worker", status="failed", error_code=limits.WORKER)),
        (at + 90000, dict(plane="worker", status="completed", total_tokens=10_000, usage_known=True)),
    ]
    usage = limits._worker_usage(few, {}, at + 90001)
    assert usage["estimated_limit_tokens"] == limits.FALLBACK_TOKENS and usage["estimated_percent"] < 1
    assert usage["tokens_at_refusals"] and usage["limit_basis"] == limits.FALLBACK_BASIS
    for size in (940.7, 0.01, 520.6, 463.7, 485.8, 485.5, 584.9, 0.5, 437.2):
        rows.append((at, dict(plane="worker", status="completed", total_tokens=int(size * 1e6), usage_known=True)))
        rows.append((at + 10, dict(plane="worker", status="failed", error_code=limits.WORKER)))
        at += 90000
    assert limits._worker_usage(rows, {}, at)["estimated_limit_tokens"] == 485_800_000


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="Windows sets no zone for one process.")
@pytest.mark.parametrize(
    ("zone", "text"),
    [
        ("UTC0", "20:02 UTC on 2027-01-15"),
        ("IST-5:30", "20:02 UTC on 2027-01-15 (01:32 here on 2027-01-16)"),
        ("EST5", "20:02 UTC on 2027-01-15 (15:02 here)"),
    ],
)
def test_an_estimate_names_the_local_time_too(monkeypatch, zone, text):
    from dot_bridge.dot_limits import clock_text

    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        assert clock_text(1800043320) == text
    finally:
        monkeypatch.undo()
        time.tzset()


def test_thresholds_once_per_window_and_surface(tmp_path):
    from dot_bridge import dot_limits, events
    from dot_bridge.analytics import AnalyticsLedger

    ledger = AnalyticsLedger(tmp_path)
    calls = []
    for count in (400000000, 75000000, 1):
        ledger.record_turn(
            profile="default", plane="worker", status="completed", usage={"total_tokens": count}, quota_log=calls.append
        )
    assert [r["estimated_threshold"] for r in calls] == [80, 95]
    assert [r["kind"] for r in events.read(tmp_path, None)] == ["quota.estimate80", "quota.estimate95"]
    usage = dot_limits.snapshot(tmp_path)["worker_usage"]
    assert dot_limits.new_warnings(tmp_path, usage, "quota") == [80, 95]
    assert dot_limits.new_warnings(tmp_path, usage, "quota") == []


def test_paired_start_and_usual_window(tmp_path, monkeypatch):
    monkeypatch.setattr("dot_bridge.dot_limits.FEW_TOKENS", 1)
    from dot_bridge import dot_limits
    from dot_bridge.analytics import AnalyticsLedger

    ledger = AnalyticsLedger(tmp_path)
    now = 1800000000

    def write(seconds, status, tokens=None, key=None, error=None):
        ledger.record_turn(
            profile="default",
            plane="worker",
            status=status,
            usage={"total_tokens": tokens} if tokens else None,
            response_id=key,
            error_code=error,
            ts=dot_limits._stamp(now + seconds),
        )

    write(-200000, "completed", 400)
    write(-199900, "failed", error=dot_limits.WORKER)
    write(-100000, "completed", 600)
    write(-99900, "failed", error=dot_limits.WORKER)
    write(-7200, "started", key="same")
    write(-60, "completed", 475, key="same")
    usage = dot_limits.snapshot(tmp_path, now=now)["worker_usage"]
    assert usage["estimated_limit_tokens"] == 500 and usage["limit_basis"] == "median of full windows"
    assert usage["warning_threshold"] == 95
    assert usage["since"] == dot_limits._stamp(now - 7200)
    assert usage["last_hour_tokens"] == 475
    assert dot_limits.pace_text(usage).startswith("Estimate: at the pace of the last hour full at 08:03 UTC")
    # More than ever before: nobody can tell the end. Then the service refuses, and that is no estimate any more.
    write(-50, "completed", 50)
    usage = dot_limits.snapshot(tmp_path, now=now)["worker_usage"]
    assert usage["beyond_usual_window"] and usage["estimated_percent"] == 100 and not usage["estimated_empty_at"]
    assert "No estimate" in dot_limits.pace_text(usage)
    write(-40, "failed", error=dot_limits.WORKER)
    usage = dot_limits.snapshot(tmp_path, now=now)["worker_usage"]
    assert usage["limit_met"] and usage["estimated_percent"] == 100 and not usage["estimated_empty_at"]
    assert dot_limits.pace_text(usage) == "The service refused, so this window is full."


def test_gateway_logs_estimate_on_the_turn_that_crosses(tmp_path):
    from provider_harness import Harness
    from test_worker_plane import done, notif
    from dot_bridge.analytics import AnalyticsLedger

    gateway = Harness(tmp_path)
    try:
        gateway.bundle.ledger = AnalyticsLedger(gateway.home)
        gateway.bundle.ledger.record_turn(
            profile="default", plane="worker", status="completed", usage={"total_tokens": 399999999}
        )
        gateway.asb.script = lambda thread, turn, text: [
            notif("threadTokenUsageUpdated", threadId=thread, turnId=turn, tokenUsage={"last": {"inputTokens": 10}}),
            done(thread, turn),
        ]
        for _ in range(2):
            assert gateway.post("/v1/responses", dict(model="gpt-6.3-astra", input="test")).status_code == 200
    finally:
        gateway.stop()
    rows = [json.loads(line) for line in gateway.log_path.read_text().splitlines()]
    assert [r["estimated_threshold"] for r in rows if r.get("event") == "dot_quota_estimate"] == [80]


def test_late_completion_revises_opening_without_repeating_warning(tmp_path):
    from datetime import UTC, datetime
    from dot_bridge import dot_limits, events
    from dot_bridge.analytics import AnalyticsLedger

    ledger = AnalyticsLedger(tmp_path)
    now = datetime.now(UTC).timestamp()
    calls = []
    for start, count in ((now - 10, 400000000), (now - 20, 75000000)):
        ledger.record_turn(
            profile="default", plane="worker", status="started", response_id=str(count), ts=dot_limits._stamp(start)
        )
        ledger.record_turn(
            profile="default",
            plane="worker",
            status="completed",
            response_id=str(count),
            usage={"total_tokens": count},
            quota_log=calls.append,
        )
    assert [r["estimated_threshold"] for r in calls] == [80, 95]
    assert [r["kind"] for r in events.read(tmp_path, None)] == ["quota.estimate80", "quota.estimate95"]
    assert dot_limits.snapshot(tmp_path)["worker_usage"]["since"] == dot_limits._stamp(now - 20)


def test_policy_refusals_in_quota_and_doctor(tmp_path, capsys, services):
    from datetime import UTC, datetime, timedelta
    from dot_bridge.analytics import AnalyticsLedger

    backend, asb = services
    backend.get_usage.return_value = backend.get_rate_limit_reset_credits.return_value = {}
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    asb.read_account_rate_limits.return_value = {}
    ledger = AnalyticsLedger(tmp_path)
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=1)
    latest = now.isoformat()
    for key, days, code in (
        ("expired", 8, "cyber_policy"),
        ("first", 1, "cyber_policy"),
        ("first", 1, "cyber_policy"),
        ("other", 0, "worker_failed"),
    ):
        ledger.record_turn(
            profile="default",
            plane="worker",
            status="failed",
            response_id=key,
            error_code=code,
            ts=(now - timedelta(days=days)).isoformat(),
        )
    ledger.record_turn(
        profile="default",
        plane="worker",
        status="failed",
        response_id="batch",
        error_code="partial_failure",
        ts=latest,
        member_usage=[
            {"error_code": "cyber_policy"},
            {"error_code": "cyber_policy"},
            {"error_code": "unrelated service text"},
        ],
    )
    ledger.record_turn(
        profile="default", plane="worker", status="failed", error_code="cyber_policy", probe=True, ts=latest
    )
    for command, key in (("quota", "dot"), ("doctor", "dot_quota")):
        _, report = invoke(tmp_path, capsys, command)
        assert report[key]["policy_refusals"] == dict(count=4, last_at=latest, window="7d")
        main(["--codex-home", str(tmp_path), command])
        shown = capsys.readouterr().out
        assert f"Refused by policy 4 times in the last 7 days, last at {latest}" in shown
        assert "unrelated service text" not in shown


def test_new_clock_for_same_refused_turn_replaces_old_clock(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from unittest.mock import Mock
    from dot_bridge import dot_limits

    write_auth_json(tmp_path)
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC).timestamp()
    clock = Mock(return_value=now)
    monkeypatch.setattr(dot_limits, "time", Mock(time=clock))
    first = typed("Try again at 3:00 PM.")
    dot_limits.remember_worker(tmp_path, first, turn="same")
    clock.return_value += 30
    dot_limits.remember_worker(tmp_path, typed("Try again at 12:10 PM."), turn="same")
    dot_limits.remember_worker(tmp_path, first, turn="same")
    health = dot_limits.health(tmp_path)
    assert health["count"] == 1 and health["reset_at"] == health["retry_after"] == dot_limits._stamp(now + 600)


def test_latest_codex_windows_reach_local_status_and_admission(tmp_path, services):
    from dot_bridge.analytics import AnalyticsLedger, QuotaInspector

    backend, asb = services

    def reading(full, reset):
        return {
            "rate_limit": {
                "allowed": not full,
                "limit_reached": full,
                "primary_window": {"used_percent": 100 if full else 3, "reset_at": reset},
                "secondary_window": {"used_percent": 100 if full else 8, "reset_at": reset + 86400},
            }
        }

    backend.get_usage.side_effect = [reading(True, 2100000000), reading(False, 2099990000)]
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    backend.get_rate_limit_reset_credits.return_value = asb.read_account_rate_limits.return_value = {}
    inspector = QuotaInspector(backend, asb, AnalyticsLedger(tmp_path))
    assert inspector.preflight()["limit_reached"]
    live = inspector.snapshot()["codex"]
    cached = status._codex_summary(tmp_path)
    assert inspector.preflight()["allowed"] and not cached["limit_reached"]
    assert backend.get_usage.call_count == 2
    for slot, label, pct in (("five_hour", "window_5h", 3), ("weekly", "window_week", 8)):
        assert cached[slot]["used_percent"] == live[label]["used_percent"] == pct
        assert cached[slot]["reset_at"] == live[label]["resets_at"].replace("Z", "+00:00")


def test_superseded_codex_read_cannot_restore_old_disk_refusal(tmp_path, services):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from dot_bridge.analytics import AnalyticsLedger, QuotaInspector
    from dot_bridge.errors import BridgeError

    backend, asb = services
    started, release = threading.Event(), threading.Event()

    def read():
        stale = not started.is_set()
        if stale:
            started.set()
            assert release.wait(5)
        return {"rate_limit": {"allowed": not stale, "limit_reached": stale}}

    backend.get_usage.side_effect = read
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    inspector = QuotaInspector(backend, asb, AnalyticsLedger(tmp_path))
    with ThreadPoolExecutor(max_workers=1) as pool:
        older = pool.submit(inspector.preflight)
        try:
            assert started.wait(5)
            inspector.invalidate()
            assert inspector.preflight()["allowed"]
        finally:
            release.set()
        with pytest.raises(BridgeError, match="superseded"):
            older.result()
    assert status._codex_summary(tmp_path)["limit_reached"] is False


def test_pool_deadline_in_quota_and_recovery(tmp_path, capsys, services, monkeypatch):
    from unittest.mock import Mock
    from dot_bridge import codex_limits as limits

    backend, asb = services
    backend.get_usage.return_value = backend.get_rate_limit_reset_credits.return_value = {}
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    asb.read_account_rate_limits.return_value = {}
    monkeypatch.setattr(limits, "_path", lambda: tmp_path / "codex_limit.json")
    monkeypatch.setattr(limits, "scope", lambda home: "a" * 64)
    clock = Mock()
    clock.time.return_value, clock.monotonic.return_value = 1800000000, 300
    monkeypatch.setattr(limits, "time", clock)
    limits.remember(tmp_path)
    clock.time.return_value += 3600
    row = invoke(tmp_path, capsys, "quota")[1]["codex"]["recorded_limit"]
    assert row["until"] == limits.health(tmp_path)["retry_after"]
    assert limits.refusals() == [row]
    clock.monotonic.return_value += limits.UNKNOWN_S
    assert "recorded_limit" not in invoke(tmp_path, capsys, "quota")[1]["codex"]
    assert not limits.refusals()
