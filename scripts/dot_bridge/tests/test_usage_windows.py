# SPDX-License-Identifier: 0BSD
"""Offline local accounting with synthetic homes, rollouts and quota observations."""

import datetime as dt
import io
import json
from types import SimpleNamespace

import pytest
from test_usage_report import _u, ctx, meta, rec, rollout, tc, write_rollout

from dot_bridge import dot_limits
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.cli import _build_parser
from dot_bridge.errors import ValidationError
from dot_bridge.profiles import ProfileContext
from dot_bridge.quota_cache import store_preflight
from dot_bridge.usage_report import run_usage

PARSER = _build_parser()
NOW = dt.datetime(2026, 12, 10, 12, 30, tzinfo=dt.UTC)
LOCAL = dt.timezone(dt.timedelta(hours=5, minutes=45))
MODEL = "gpt-6-sol"
COUNTS = _u(100, 70, 10, 3)


def report(home, *flags, command="usage", human=False, factory=None):
    options = [command, *flags]
    if factory is None:
        options.append("--offline")
    if not human:
        options.append("--json")
    out = io.StringIO()
    run_usage(
        PARSER.parse_args(options),
        ProfileContext("alpha", home, "test"),
        out=out,
        backend_factory=factory,
        http_get=lambda url: b"{}",
        now=NOW,
        tz=LOCAL,
    )
    return out.getvalue() if human else json.loads(out.getvalue())


def write(home, provider, rid):
    write_rollout(home, rid, rollout(meta(sid=rid, provider=provider), rec(rid, COUNTS, MODEL)))


@pytest.mark.parametrize("command", ["usage", "stats", "analytics"])
def test_payers_join_before_filtering(tmp_path, command):
    write(tmp_path, "dot_bridge", "gateway")
    write(tmp_path, "dot_bridge", "served")
    write(tmp_path, "openai", "native")
    write(tmp_path, "other", "builtin")
    ledger = AnalyticsLedger(tmp_path)
    for plane, rid in [("room", "room"), ("dot_worker", "worker"), ("subagent", "served")]:
        ledger.record_turn(
            profile="alpha",
            plane=plane,
            status="completed",
            ts="2026-12-10T10:00:02Z",
            response_id=rid,
            model=MODEL,
            usage=dict(COUNTS, reasoning_tokens=3),
            model_calls=2,
        )
    projects = tmp_path / ".claude" / "projects"
    projects.mkdir(parents=True)
    message = dict(
        type="assistant",
        timestamp="2026-12-10T11:00:00Z",
        requestId="request",
        message=dict(model="opus", usage=_u(8, 0, 2), id="m1"),
    )
    (projects / "a.jsonl").write_text(json.dumps(message))
    doc = report(tmp_path, "--by", "payer", "--source", "all", command=command)
    assert {row["key"]: row["total"] for row in doc["rows"]} == {"dot": 330, "codex": 330, "claude": 10}
    assert doc["totals"]["total"] == 670
    filtered = report(tmp_path, "--by", "payer", "--payer", "dot", command=command)
    (row,) = filtered["rows"]
    assert (row["input"], row["cached_input"], row["output"], row["reasoning"]) == (90, 210, 30, 9)
    assert (row["calls"], row["requests"]) == (5, 3)
    assert row["cost_usd"] > 0
    assert filtered["views"]["health"]["ledger_attempts"] == 2
    if command != "usage":
        assert filtered["ledger_totals"]["total_tokens"] == 220


def test_half_open_subhour_boundaries_and_repeat_index(tmp_path):
    write_rollout(
        tmp_path,
        "a",
        rollout(
            meta(),
            ctx(MODEL, "turn"),
            tc(_u(3), ts="2026-12-10T10:29:59.999Z"),
            tc(_u(5), ts="2026-12-10T10:30:00Z"),
            tc(_u(9), ts="2026-12-10T10:59:59Z"),
            tc(_u(20), ts="2026-12-10T11:30:00Z"),
        ),
    )
    flags = (
        "--source",
        "codex",
        "--by",
        "window",
        "--window",
        "1h",
        "--then-by",
        "payer",
        "--then-by",
        "model",
        "--until",
        "2026-12-10T11:30:00Z",
        "--since",
        "2h",
    )
    doc = report(tmp_path, *flags)
    assert report(tmp_path, *flags)["rows"] == doc["rows"]
    assert [r["total"] for r in doc["rows"]] == [3, 6]
    first, second = doc["rows"]
    assert first["window"]["end"] == second["window"]["start"] == "2026-12-10T10:30:00Z"
    assert first["window"]["alignment"] == "fixed"
    assert second["calls"] == 2
    text = report(tmp_path, *flags, human=True)
    for value in ("UTC", "Local", "2026-12-10T16:15:00+05:45", "Input", "Cached", "Output", "Calls", "USD", MODEL):
        assert value in text


def test_two_members_live_and_cached_resets(two_profiles_env):
    a, b = two_profiles_env["alpha"], two_profiles_env["beta"]
    for home in (a, b):
        write(home, "openai", "native")
        write(home, "dot_bridge", "gateway")
    seen = []

    def factory(ctx, args):
        seen.append(ctx.name)
        reset = NOW + dt.timedelta(hours=int(ctx.name == "beta"))
        return SimpleNamespace(
            get_usage=lambda: dict(
                rate_limit=dict(
                    allowed=True,
                    limit_reached=False,
                    primary_window=dict(reset_at=int(reset.timestamp()), limit_window_seconds=18000),
                    secondary_window=dict(reset_at=99, limit_window_seconds=604800),
                )
            )
        )

    flags = ("--all-profiles", "--by", "window", "--align", "quota", "--then-by", "model")
    doc = report(a, *flags, factory=factory)
    assert seen == ["alpha", "beta"]
    assert [r["total"] for r in doc["member_totals"]] == [220, 220]
    rows = {(r["profile"], r["payer"]): r["window"] for r in doc["rows"]}
    assert rows["alpha", "codex"]["start"] == "2026-12-10T07:30:00Z"
    assert rows["beta", "codex"]["start"] == "2026-12-10T08:30:00Z"
    assert rows["alpha", "codex"]["alignment"] == "wham"
    assert rows["beta", "dot"]["alignment"] == "fixed-fallback"
    assert rows["beta", "dot"]["seconds"] == 43200
    store_preflight(b, dict(source="wham_usage", five_hour_window=dict(reset_at="2026-12-11T00:00:00Z")))
    cached = report(a, *flags, "--payer", "codex")
    assert {r["window"]["alignment"] for r in cached["rows"]} == {"wham-cache", "fixed-fallback"}
    for key in ("account", "profile"):
        doc = report(a, "--all-profiles", "--by", key)
        assert [r["total"] for r in doc["rows"]] == [220, 220]
        assert len({r[key] for r in doc["rows"]}) == 2


def test_scoped_worker_recovery_survives_later_events(two_profiles_env):
    home = two_profiles_env["alpha"]
    write(home, "dot_bridge", "gateway")
    key = dot_limits.scope(home)
    at = NOW.timestamp() - 7200
    dot_limits._record(home, dot_limits.WORKER, key, at - 60)
    dot_limits.remember_success(home, key, observed=at + 60)
    dot_limits.remember_success(home, key, observed=at + 90)
    dot_limits._record(home, dot_limits.WORKER, key, at + 100)
    flags = ("--by", "window", "--window", "12h", "--align", "quota")
    doc = report(home, *flags)
    (row,) = doc["rows"]
    assert row["window"]["alignment"] == "dot-recovery"
    assert row["window"]["end"] == "2026-12-10T10:30:00Z"
    assert key not in json.dumps(doc)
    assert "dot-recovery" in report(home, *flags, human=True, command="stats")


@pytest.mark.parametrize(
    "flags",
    [
        ("--by", "window", "--window", "0h"),
        ("--by", "window", "--window=-1h"),
        ("--by", "day", "--align", "quota"),
        ("--by", "payer", "--then-by", "payer"),
    ],
)
def test_invalid_grouping(tmp_path, flags):
    with pytest.raises(ValidationError):
        report(tmp_path, *flags)


def test_separate_ledger_accounts_and_no_identifiers(tmp_path):
    ledger = AnalyticsLedger(tmp_path)
    for account in ("alpha-private", "beta-private"):
        ledger.record_turn(
            profile="alpha",
            account=account,
            plane="room",
            status="completed",
            usage=COUNTS,
            model=MODEL,
            ts="2026-12-10T10:00:02Z",
        )
    flags = ("--all-profiles", "--source", "bridge", "--by", "account", "--then-by", "window", "--window", "24h")
    doc = report(tmp_path, *flags)
    assert len({row["account"] for row in doc["rows"]}) == 2
    assert "private" not in json.dumps(doc)
    assert doc["member_totals"][0]["total"] == 220
    text = report(tmp_path, *flags, command="analytics", human=True)
    assert "Reasoning" in text and "Member totals" in text


def test_cross_home_join_uses_serving_member(two_profiles_env):
    a, b = two_profiles_env["alpha"], two_profiles_env["beta"]
    write(a, "dot_bridge", "matched")
    AnalyticsLedger(b).record_turn(
        profile="beta",
        plane="dot_worker",
        status="completed",
        usage=dict(COUNTS, reasoning_tokens=3),
        model=MODEL,
        response_id="matched",
        ts="2026-12-10T10:00:02Z",
        client_home=a,
    )
    flags = ("--all-profiles", "--by", "window", "--align", "quota", "--then-by", "model")
    doc = report(a, *flags)
    (row,) = doc["rows"]
    assert (row["total"], row["profile"], row["payer"]) == (110, "beta", "dot")
    assert [m["total"] for m in doc["member_totals"]] == [0, 110]


def test_ignore_weekly_and_timers_and_step_back(tmp_path):
    write(tmp_path, "openai", "native")

    def factory(ctx, args):
        return SimpleNamespace(
            get_usage=lambda: dict(
                rate_limit=dict(
                    allowed=True,
                    limit_reached=False,
                    primary_window=dict(reset_after_seconds=60, limit_window_seconds=18000),
                    secondary_window=dict(reset_at=99, limit_window_seconds=604800),
                )
            )
        )

    flags = ("--source", "codex", "--by", "window", "--align", "quota")
    (row,) = report(tmp_path, *flags, factory=factory)["rows"]
    assert row["window"]["alignment"] == "fixed-fallback"
    assert row["window"]["start"] == "2026-12-10T07:30:00Z"
    store_preflight(tmp_path, dict(source="wham_usage", five_hour_window=dict(reset_at="2026-12-11T04:00:00Z")))
    (row,) = report(tmp_path, *flags, factory=factory)["rows"]
    assert row["window"]["alignment"] == "wham-cache"
    assert row["window"]["start"] == "2026-12-10T08:00:00Z"
