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


def report(home, *flags, command="usage", human=False, factory=None, now=NOW):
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
        now=now,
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
    assert {row["key"]: row["total"] for row in doc["rows"]} == {"dot": 330, "codex": 220, "unknown": 110, "claude": 10}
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
    doc = report(a, "--all-profiles", "--by", "profile")
    assert [r["total"] for r in doc["rows"]] == [220, 220]
    assert all("profile" not in r and "calls" not in r for r in doc["rows"])
    doc = report(a, "--all-profiles", "--by", "profile", "--then-by", "payer")
    assert {r["profile"] for r in doc["rows"]} == {"alpha", "beta"}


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


@pytest.mark.parametrize(
    ("plane", "billing", "payer"),
    [
        ("gateway", "codex_credits", "codex"),
        ("gateway", None, "unknown"),
        ("dot_worker", None, "dot"),
        ("subagent", None, "codex"),
        ("dot_worker", "codex_credits", "unknown"),
    ],
)
def test_matched_gateway_uses_one_payer(tmp_path, plane, billing, payer):
    counts = _u(500, 75, 100, 10)
    write_rollout(tmp_path, "bridge", rollout(meta(provider="dot_bridge"), rec("id", counts, MODEL)))
    ledger = AnalyticsLedger(tmp_path)
    event = ledger.record_turn(
        profile="alpha",
        plane=plane,
        status="completed",
        response_id="id",
        client_home=tmp_path,
        ts="2026-12-10T10:00:02Z",
        model=MODEL,
        usage=dict(counts, reasoning_tokens=10),
    )
    if billing:
        ledger.ledger_path.write_text(json.dumps(dict(event, billing_basis=billing)) + "\n")
    flags = ("--by", "window", "--align", "quota")
    doc = report(tmp_path, *flags)
    (row,) = doc["rows"]
    assert (row["total"], row["payer"]) == (600, payer)
    assert row["window"]["seconds"] == (18000 if payer == "codex" else 43200)
    assert doc["views"]["rollout_payers"] == [
        dict(provider="dot_bridge", payer=payer.title(), tokens=600, basis="ledger")
    ]
    if payer != "unknown":
        assert doc["views"]["pools"][0]["label"] == payer.title()
        assert not doc["views"]["gateway_reasons"]
    for selected in ("dot", "codex"):
        assert report(tmp_path, *flags, "--payer", selected)["totals"]["total"] == (600 if payer == selected else 0)


@pytest.mark.parametrize("shared", [True, False])
def test_account_is_recorded_identity_across_homes(two_profiles_env, shared):
    home = two_profiles_env["alpha"]
    for name, count in (("alpha", 160), ("beta", 90)):
        member = two_profiles_env[name]
        AnalyticsLedger(member).record_turn(
            profile=name,
            account="same" if shared else f"private-{name}",
            plane="room",
            status="completed",
            usage=_u(5, 0, 1),
            model=MODEL,
            ts="2026-12-10T10:00:02Z",
        )
        if not shared:
            write_rollout(member, name, rollout(meta(sid=name), rec(name, _u(count), MODEL)))
    doc = report(home, "--all-profiles", "--by", "account")
    rows = doc["rows"]
    assert sorted(r["total"] for r in rows) == ([12] if shared else [6, 6, 250])
    assert [r["total"] for r in rows if r["key"] == "unknown"] == ([] if shared else [250])
    assert len({r["key"] for r in rows}) == len(rows)
    assert "group_levels" not in doc and "member_totals" not in doc
    assert "calls" not in doc["conventions"]
    # The released 0.1.17 report always carries last_recovery_bounds in its Dot planes (released golden fixtures).
    assert "last_recovery_bounds" in json.dumps(doc)
    assert all(len(r) == 18 and not {"calls", "estimated_calls", "account", "profile"}.intersection(r) for r in rows)
    if shared:
        assert rows[0]["key"] == report(home, "--by", "account")["rows"][0]["key"]
    prof = report(home, "--all-profiles", "--by", "profile", "--then-by", "payer")
    assert [r["total"] for r in prof["member_totals"]] == ([6, 6] if shared else [166, 96])


@pytest.mark.parametrize("old_tip", ["cx", "usage"])
def test_rebuild_incompatible_v5_indexes(tmp_path, old_tip):
    from dot_bridge.usage_sources import CODEX_INDEX_FILENAME, state_dir

    if old_tip == "cx":
        data = rollout(
            meta(), ctx(MODEL, "turn"), tc(_u(10), ts="2026-12-10T10:29:59Z"), tc(_u(35), ts="2026-12-10T10:30:00Z")
        )
    else:
        data = rollout(meta(), rec("native", _u(314), MODEL))
    file = write_rollout(tmp_path, "v5", data)
    flags = ("--by", "window", "--window", "1h")
    report(tmp_path, *flags)
    index = state_dir(tmp_path) / CODEX_INDEX_FILENAME
    raw = json.loads(index.read_text())
    raw["parser_version"] = 5
    entry = raw["files"][str(file)]
    if old_tip == "cx":
        # Old reader coalesced the two deltas into the first interval.
        entry["rows"] = entry["rows"][:1]
        entry["rows"][0][5:7] = [2, 35]
        for key in ("cache_known", "response_keys"):
            entry[key] = entry[key][:1]
    else:
        del entry["provider"]
    index.write_text(json.dumps(raw))
    doc = report(tmp_path, *flags)
    assert json.loads(index.read_text())["parser_version"] > 5
    assert [r["total"] for r in doc["rows"]] == ([10, 25] if old_tip == "cx" else [314])
    assert doc["views"]["rollout_payers"] == [
        dict(provider="openai", payer="Codex", basis="provider", tokens=35 if old_tip == "cx" else 314)
    ]
    assert report(tmp_path, *flags)["rows"] == doc["rows"]


def test_reconcile_two_members_and_both_quota_grids(two_profiles_env):
    """Eight independent expected intervals around four boundaries, plus an excluded event."""
    alpha, beta = two_profiles_env["alpha"], two_profiles_env["beta"]

    def at(hm):
        return dt.datetime.fromisoformat(f"2026-12-10T{hm}:00+00:00")

    def z(when):
        return when.isoformat().replace("+00:00", "Z")

    def factory(ctx, args):
        windows = {"secondary_window": dict(reset_at=int(at("22:00").timestamp()), limit_window_seconds=604800)}
        if ctx.name == "alpha":
            windows["primary_window"] = dict(reset_at=int(at("19:40").timestamp()), limit_window_seconds=18000)
        return SimpleNamespace(get_usage=lambda: dict(rate_limit=windows))

    store_preflight(beta, dict(source="wham_usage", five_hour_window=dict(reset_at=z(at("21:50")))))
    scope = dot_limits.scope(alpha)
    dot_limits._record(alpha, dot_limits.WORKER, scope, at("17:16").timestamp())
    for success in ("17:18", "18:00"):
        dot_limits.remember_success(alpha, scope, observed=at(success).timestamp())
    prices = {"A": dict(input=2, cache_read=0.5, output=10), "B": dict(input=1, cache_read=1, output=4)}
    (alpha / ".dot_bridge").mkdir(exist_ok=True)
    (alpha / ".dot_bridge" / "pricing.json").write_text(json.dumps(dict(schema_version=1, models=prices)))
    grids = [
        ("alpha", "codex", "wham", 5, "14:40", "19:40", "AB"),
        ("alpha", "dot", "dot-recovery", 12, "05:17", "17:17", "BA"),
        ("beta", "codex", "wham-cache", 5, "16:50", "21:50", "AB"),
        ("beta", "dot", "fixed-fallback", 12, "06:30", "18:30", "BA"),
    ]
    expected = {}
    for i, (name, payer, alignment, hours, boundary, anchor, models) in enumerate(grids):
        home = two_profiles_env[name]
        for j, model in enumerate(models):
            n = 2 * i + j + 1
            rid = f"response-{n}"
            stamp = z(at(boundary) - dt.timedelta(milliseconds=1 - j))
            counters = _u(100 * n, 20 * n, 10 * n, 4 * n)
            if j == 0 or n == 4:
                provider = "dot_bridge" if payer == "dot" else "openai"
                write_rollout(home, rid, rollout(meta(sid=rid, provider=provider), rec(rid, counters, model, ts=stamp)))
            if j == 1:
                AnalyticsLedger(home).record_turn(
                    profile=name,
                    plane="dot_worker" if payer == "dot" else "subagent",
                    status="completed",
                    response_id=rid,
                    client_home=home,
                    ts=stamp,
                    model=model,
                    model_calls=3,
                    usage=dict(counters, reasoning_tokens=4 * n),
                )
            start = at(boundary) - dt.timedelta(hours=hours * (1 - j))
            end = start + dt.timedelta(hours=hours)
            expected[name, payer, model] = (
                n,
                dict(
                    start=z(start),
                    end=z(end),
                    start_local=start.astimezone(LOCAL).isoformat(),
                    end_local=end.astimezone(LOCAL).isoformat(),
                    seconds=hours * 3600,
                    alignment=alignment,
                    anchor=z(at(anchor)),
                ),
            )
    cutoff = at("18:30")
    write_rollout(beta, "excluded", rollout(meta(), rec("excluded", _u(99999), "A", ts=z(cutoff))))
    flags = (
        "--all-profiles",
        "--by",
        "window",
        "--align",
        "quota",
        "--then-by",
        "payer",
        "--then-by",
        "model",
        "--until",
        z(cutoff),
        "--no-color",
    )

    def run(*extra, **kwargs):
        return report(alpha, *flags, *extra, factory=factory, now=cutoff, **kwargs)

    doc = run()
    text = run(human=True)
    assert len(doc["rows"]) == len(expected) == 8
    for row in doc["rows"]:
        n, window = expected.pop((row["profile"], row["payer"], row["model"]))
        assert row["window"] == window
        for label in ("start", "end", "start_local", "end_local"):
            assert window[label] in text
        assert [row[k] for k in ("input", "cached_input", "cache_write", "output", "reasoning", "total")] == [
            80 * n,
            20 * n,
            0,
            10 * n,
            4 * n,
            110 * n,
        ]
        assert (row["requests"], row["calls"], row["estimated_calls"]) == (1, 1 if n % 2 else 3, bool(n % 2))
        cost = (270 if row["model"] == "A" else 140) * n / 1_000_000
        assert (row["cost_usd"], row["share_basis"], row["share"]) == (cost, "cost", round(cost / 0.00738, 6))
    totals = doc["totals"]
    assert [
        totals[k]
        for k in (
            "input",
            "cached_input",
            "cache_write",
            "output",
            "reasoning",
            "total",
            "requests",
            "calls",
            "cost_usd",
        )
    ] == [2880, 720, 0, 360, 144, 3960, 8, 16, 0.00738]
    assert {r["model"]: (r["total"], r["cost_usd"]) for r in totals["models"]} == {
        "A": (1980, 0.00486),
        "B": (1980, 0.00252),
    }
    assert {r["key"]: (r["total"], r["cost_usd"]) for r in doc["member_totals"]} == {
        "alpha": (1100, 0.00205),
        "beta": (2860, 0.00533),
    }
    for command in ("usage", "stats", "analytics"):
        for payer, total in (("dot", 2420), ("codex", 1540)):
            filtered = run("--payer", payer, command=command)
            assert filtered["totals"]["total"] == total
            assert len(filtered["rows"]) == 4
            assert all(r["payer"] == payer for r in filtered["rows"])


@pytest.mark.parametrize("flags", [(), ("--by", "account"), ("--by", "window", "--align", "quota")])
def test_subsecond_event_extrema(tmp_path, flags):
    write_rollout(
        tmp_path,
        "pair",
        rollout(
            meta(),
            rec("a", _u(20), MODEL, ts="2026-12-10T10:00:02Z"),
            rec("b", _u(30), MODEL, ts="2026-12-10T10:00:02.500Z"),
        ),
    )
    (row,) = report(tmp_path, *flags)["rows"]
    assert row["total"] == 50
    assert row["first_ts"] == "2026-12-10T10:00:02Z"
    assert row["last_ts"] == "2026-12-10T10:00:02.500000Z"


@pytest.mark.parametrize("provider,label", [("custom-api", "custom"), (None, "unknown")])
def test_unmatched_provider_has_unknown_payer(tmp_path, provider, label):
    write_rollout(tmp_path, "pair", rollout(meta(provider=provider), rec("a", _u(20), MODEL), rec("b", _u(30), MODEL)))
    flags = ("--by", "window", "--align", "quota")
    doc = report(tmp_path, *flags)
    assert doc["views"]["rollout_payers"] == [
        dict(provider=label, payer="Unknown", basis="unknown provider", tokens=50)
    ]
    assert doc["rows"][0]["payer"] == "unknown"
    assert report(tmp_path, *flags, "--payer", "codex")["rows"] == []
    assert report(tmp_path, "--by", "route")["rows"][0]["key"] == "codex"
