# SPDX-License-Identifier: 0BSD
"""One set of local counters across commands, windows, formats and attribution paths."""

import datetime as dt
import io
import json

import pytest
from test_usage_report import _u, meta, rec, rollout, write_rollout

from dot_bridge import analytics, dot_limits
from dot_bridge.agent_spec import ERROR_CODES
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.cli import _build_parser
from dot_bridge.profiles import ProfileContext
from dot_bridge.usage_report import run_usage

PARSER = _build_parser()
NOW = dt.datetime(2026, 12, 10, 11, tzinfo=dt.UTC)
TS = "2026-12-10T10:00:02Z"
COUNTS = _u(103, 50, 17, 3)


def report(home, command="usage", options="", *, document=False):
    argv = [command, "--offline", "--no-color", "--since", "24h", *options.split()]
    if document:
        argv.append("--json")
    stream = io.StringIO()
    assert run_usage(PARSER.parse_args(argv), ProfileContext("test", home, "test"), out=stream, now=NOW, tz=dt.UTC) == 0
    return json.loads(stream.getvalue()) if document else stream.getvalue()


def add(home, **changes):
    values = dict(
        profile="test", plane="dot_worker", model="gpt-6-sol", status="completed", ts=TS, usage=COUNTS, model_calls=2
    )
    return AnalyticsLedger(home).record_turn(**(values | changes))


def test_same_window_all_commands_and_views(tmp_path):
    add(tmp_path, response_id="matched")
    add(tmp_path, status="refused", error_code="validation_error", usage=None, model_calls=None, plane="agent")
    add(tmp_path, status="failed", error_code="dot_worker_limit", usage=None, model_calls=None)
    add(tmp_path, ts="2026-12-08T11:00:00Z")
    write_rollout(tmp_path, "a", rollout(meta(provider="dot_bridge"), rec("matched", COUNTS, "gpt-6-sol")))
    write_rollout(tmp_path, "b", rollout(meta(), rec("direct", _u(17, 3, 3), "gpt-6-sol")))
    views = ["", "--view activity", "--view health", "--by route", "--by day", "--by session", "--by client"]
    for flags in views:
        expected = report(tmp_path, options=flags)
        assert "140+" in expected and "2 model calls" not in expected and "2+ model calls" in expected
        for cmd in ("usage", "stats", "analytics"):
            assert report(tmp_path, cmd, flags) == expected
            doc = report(tmp_path, cmd, flags, document=True)
            v = doc["views"]
            assert doc["totals"]["total"] == v["summary"]["tokens"] == 140
            assert v["activity"]["refused"] == v["health"]["refused"] == v["summary"]["refused"] == 1
            assert sum(r["tokens"] or 0 for r in v["details"]) == 140
            assert sum(r["refused"] for r in v["details"]) == 1
            assert v["summary"]["partial_tokens"] and doc["totals"]["partial_model_calls"]
            if cmd != "usage":
                assert doc["totals"]["total_tokens"] == 140 and doc["ledger_totals"]["total_tokens"] == 120
                assert {"ledger_path", "filters", "scope", "failures", "probes"} <= doc.keys()
                failure = next(r for r in doc["failures"]["top_causes"] if r["error_code"] == "dot_worker_limit")
                assert failure["suggested_action"] == ERROR_CODES["dot_worker_limit"]
                assert failure["stage"] == "limit" and failure["upstream"] == "Dot"
    plain = report(tmp_path, "stats", "--table")
    assert "140+" in plain and "Refused" in plain and "agent" in plain and "all time" not in plain
    assert "Daily models" in report(tmp_path, options="--by day")
    assert "Inspect worker_result before" not in report(tmp_path, options="--view health")
    assert "groups" in report(tmp_path, "analytics", "--group-by plane", document=True)


def test_rotation_complete_history_and_explicit_caps(tmp_path, monkeypatch):
    ledger = AnalyticsLedger(tmp_path)
    monkeypatch.setattr(analytics, "LEDGER_ROTATE_BYTES", 1)
    add(tmp_path, response_id="first")
    add(tmp_path, response_id="first")
    add(tmp_path, response_id="last", ts="2026-12-10T10:30:00Z")
    scope = {}
    assert len(ledger.read_records(scope=scope)) == 2
    assert scope["segments"] == 3 and scope["duplicate_terminals"] == 1
    assert not scope["truncated_bytes"] and not scope["truncated_rows"]
    assert ledger.summarize()["totals"]["total_tokens"] == 240
    assert report(tmp_path, "stats", "--until 2026-12-10T10:20:00Z", document=True)["totals"]["total"] == 120
    assert len(ledger.read_records(scope=scope, max_records=1)) == 1 and scope["truncated_rows"]
    ledger.read_records(scope=scope, max_bytes=10)
    assert scope["truncated_bytes"]
    ledger.ledger_path.unlink()
    assert ledger.summarize()["totals"]["total_tokens"] == 120


def test_no_default_row_or_byte_tail(tmp_path):
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    with ledger.ledger_path.open("w", encoding="utf8") as out:
        out.write(json.dumps({"ts": TS, "status": "completed", "total_tokens": 42}) + "\n")
        out.write((json.dumps({"ts": "2020-01-01", "padding": "x" * 320}) + "\n") * 50001)
    assert ledger.summarize(since="2026-12-01")["totals"]["total_tokens"] == 42
    assert len(ledger.read_records()) == 50002


@pytest.mark.parametrize("copies,expected", [(1, 120), (2, 360)])
def test_legacy_pair_requires_unique_gateway_evidence(tmp_path, copies, expected):
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    old = dict(
        ts=TS, profile="test", plane="dot_worker", model="gpt-6-sol", status="completed", reasoning_tokens=3, **COUNTS
    )
    ledger.ledger_path.write_text((json.dumps(old) + "\n") * copies, encoding="utf8")
    write_rollout(tmp_path, "g", rollout(meta(provider="dot_bridge"), rec("legacy", COUNTS, "gpt-6-sol")))
    doc = report(tmp_path, document=True)
    assert doc["totals"]["total"] == expected
    assert doc["sources"]["bridge"]["inferred_matches"] == int(copies == 1)
    assert doc["views"]["gateway_tokens"] == (0 if copies == 1 else 120)


def test_live_limit_is_separate_from_window_and_private(tmp_path, monkeypatch):
    add(tmp_path, status="failed", usage=None, error_code=dot_limits.WORKER)
    monkeypatch.setattr(dot_limits, "scope", lambda home: "private-member-not-for-output")
    record = {
        "at": NOW.timestamp() - 60,
        "first": NOW.timestamp() - 600,
        "count": 3,
        "hint": "Try again at 12:34",
        "source": "Attach",
    }
    (tmp_path / ".dot_bridge" / "dot_worker_limit.json").write_text(
        json.dumps({"version": 1, "accounts": {"private-member-not-for-output": record}}), encoding="utf8"
    )
    text = report(tmp_path, "stats")
    assert "worker limited since" in text and "12:34" in text and "Attach" in text and "minute" in text
    doc = report(tmp_path, "analytics", document=True)
    assert "private-member" not in text + json.dumps(doc)
    worker = doc["views"]["dot_limits"][0]["planes"]["worker"]
    assert worker["refusals"] == 1 and worker["count"] == 3 and worker["reset_precision"] == "minute"


def test_two_homes_keep_worker_and_room_evidence_separate(tmp_path, monkeypatch):
    other = tmp_path / "other"
    add(tmp_path, status="failed", error_code=dot_limits.WORKER, usage=None)
    add(other, profile="second", plane="room", status="failed", error_code=dot_limits.DAILY, usage=None)
    monkeypatch.setattr(
        "dot_bridge.usage_report.discover_profiles", lambda _: [ProfileContext("second", other, "second")]
    )
    doc = report(tmp_path, "stats", "--source bridge --all-profiles", document=True)
    a, b = doc["views"]["dot_limits"]
    assert a["account"] != b["account"]
    assert a["planes"]["worker"]["refusals"] == b["planes"]["room"]["refusals"] == 1
    assert a["planes"]["room"]["refusals"] == b["planes"]["worker"]["refusals"] == 0


def test_match_selected_exchange_missing_counters(tmp_path):
    add(tmp_path, response_id="answered", usage=None, model_calls=None)
    write_rollout(tmp_path, "answer", rollout(meta(provider="dot_bridge"), rec("answered", COUNTS, "gpt-6-sol")))
    doc = report(tmp_path, "stats", "--by route", document=True)
    assert doc["views"]["gateway_tokens"] == 0
    assert doc["totals"]["total"] == 120
    assert doc["views"]["pools"][0]["label"] == "Dot"
    assert doc["views"]["summary"]["partial_model_calls"]
