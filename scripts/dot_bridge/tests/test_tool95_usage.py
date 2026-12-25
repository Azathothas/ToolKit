# SPDX-License-Identifier: 0BSD
"""Cross-home billing evidence must neither import activity nor count a response twice."""

import datetime as dt
import io
import json
from dataclasses import replace

import pytest
from test_usage_report import _u, meta, rec, rollout, write_rollout

from dot_bridge import usage_report
from dot_bridge.analytics import AnalyticsLedger, response_digest
from dot_bridge.cli import _build_parser
from dot_bridge.profiles import ProfileContext, ProfileInfo

MODEL = "gpt-6-sol"
COUNTS = _u(103, 50, 17, 3)
TS = "2026-12-10T10:00:02Z"
PARSER = _build_parser()


@pytest.fixture
def client(tmp_path, monkeypatch):
    local = tmp_path / "client"
    write_rollout(local, "a", rollout(meta(provider="dot_bridge"), rec("one", COUNTS, MODEL)))
    profiles = (ProfileInfo("local", local), ProfileInfo("remote", tmp_path / "remote"))
    monkeypatch.setattr(usage_report, "discover_profiles", lambda _: profiles)
    return ProfileContext("local", local, "test", discovered=profiles)


def add(client, **changes):
    remote = client.discovered[1]
    fields = dict(
        profile=remote.name,
        plane="dot_worker",
        model=MODEL,
        response_id="one",
        client_home=remote.codex_home,
        ts=TS,
        status="tool_pause",
        usage=dict(COUNTS, reasoning_tokens=3),
    )
    AnalyticsLedger(remote.codex_home).record_turn(**(fields | changes))


def report(client, *flags, plain=False):
    args = PARSER.parse_args(["usage", "--offline", "--no-color", *flags, *([] if plain else ["--json"])])
    out = io.StringIO()
    usage_report.run_usage(args, client, out=out, now=dt.datetime(2026, 12, 11, tzinfo=dt.UTC), tz=dt.UTC)
    return out.getvalue() if plain else json.loads(out.getvalue())


def pools(doc):
    return {row["label"]: row["tokens"] for row in doc["views"]["pools"]}


@pytest.mark.parametrize("plane,pool", [("dot_worker", "Dot"), ("subagent", "Codex")])
def test_lookup_only_borrows_route(client, plane, pool):
    add(client, plane=plane)
    add(client, response_id="unrelated")
    doc = report(client, "--by", "profile")
    assert pools(doc) == {pool: 120}
    assert doc["sources"]["bridge"]["cross_home_tokens"] == 120
    assert doc["views"]["health"]["ledger_attempts"] == 0
    assert "remote" not in json.dumps(doc)
    assert "other profile" in report(client, plain=True)


def test_older_digest_without_scope_or_winner(client):
    ledger = AnalyticsLedger(client.discovered[1].codex_home)
    ledger.state_dir.mkdir(parents=True)
    row = dict(
        COUNTS,
        profile="remote",
        ts="2026-12-10T09:59:58Z",
        plane="dot_worker",
        model=MODEL,
        response_digest=response_digest("one"),
        status="completed",
        reasoning_tokens=3,
    )
    ledger.ledger_path.write_text(json.dumps(row) + "\n", encoding="utf8")
    assert pools(report(client)) == {"Dot": 120}


def test_all_profiles_counts_serving_ledger_once(client):
    add(client)
    add(client, response_id="unrelated")
    doc = report(client, "--all-profiles")
    assert pools(doc) == {"Dot": 240}
    assert doc["sources"]["bridge"]["duplicates_dropped"] == 1
    assert doc["views"]["health"]["ledger_attempts"] == 2


def test_gateway_separate_from_other_unknowns(client):
    AnalyticsLedger(client.codex_home).record_turn(
        profile="local", plane="unknown", status="completed", usage=COUNTS, ts=TS
    )
    assert pools(report(client)) == {"Gateway unassigned": 120, "Unknown": 120}
    text = report(client, plain=True)
    assert "Gateway unassigned" in text and "Not recorded" in text


def test_unmetered_rows_do_not_look_like_another_token_balance(client):
    add(client)
    AnalyticsLedger(client.codex_home).record_turn(profile="local", plane="unknown", status="failed", ts=TS)
    assert pools(report(client)) == {"Dot": 120, "Unknown": None}
    assert "No token counts" in report(client, plain=True)


def test_unrelated_scope_and_direct_rollout_are_excluded(client):
    add(client, client_home=client.codex_home.parent / "third")
    add(client, response_id="direct")
    write_rollout(client.codex_home, "b", rollout(meta(sid="b"), rec("direct", COUNTS, MODEL)))
    assert pools(report(client)) == {"Codex": 120, "Gateway unassigned": 120}


def test_digest_present_in_two_rollout_homes_is_not_reused(client):
    add(client)
    remote = client.discovered[1].codex_home
    write_rollout(remote, "duplicate", rollout(meta(provider="dot_bridge"), rec("one", COUNTS, MODEL)))
    assert pools(report(client, "--all-profiles")) == {"Dot": 120, "Gateway unassigned": 120}


def test_no_foreign_lookups_for_out_of_window_rollouts(client, monkeypatch):
    add(client)
    read = usage_report.read_bridge

    def local_only(home, profile):
        assert home == client.codex_home
        return read(home, profile)

    monkeypatch.setattr(usage_report, "read_bridge", local_only)
    assert report(client, "--since", "1h")["totals"]["total"] == 0


@pytest.mark.parametrize(
    "changes",
    [
        dict(winner=False),
        dict(model="other"),
        dict(ts="2026-12-10T09:59:56Z"),
        dict(probe=True),
        dict(status="failed"),
        dict(surface="messages"),
        dict(plane="unknown"),
        dict(response_id="different"),
        dict(usage=dict(COUNTS, cached_input_tokens=49, reasoning_tokens=3)),
    ],
)
def test_digest_or_time_alone_is_insufficient(client, changes):
    add(client, **changes)
    assert report(client)["views"]["gateway_tokens"] == 120


def test_duplicate_claims_stay_ambiguous(client):
    add(client)
    extra = ProfileInfo("second", client.codex_home.parent / "second")
    add(replace(client, discovered=(client.discovered[0], extra)), plane="subagent")
    doc = report(replace(client, discovered=(*client.discovered, extra)))
    assert doc["views"]["gateway_reasons"] == {"ambiguous matches": 120}
    assert doc["views"]["rollout_payers"] == [dict(provider="dot_bridge", payer="Unknown", tokens=120, basis="ledger")]


def test_locked_or_single_source_never_reads_other_ledger(client, monkeypatch):
    add(client)
    read = usage_report.read_bridge

    def local_only(home, profile):
        assert home == client.codex_home
        return read(home, profile)

    monkeypatch.setattr(usage_report, "read_bridge", local_only)
    assert report(replace(client, locked_codex_home=client.codex_home))["views"]["gateway_tokens"] == 120
    assert report(client, "--source", "codex")["views"]["gateway_tokens"] == 120
    assert report(client, "--source", "bridge")["totals"]["total"] == 0
