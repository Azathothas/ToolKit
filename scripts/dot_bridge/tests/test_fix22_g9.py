# SPDX-License-Identifier: 0BSD
"""G9. Exercise the command with the real parser, ledger and offline prices."""

import datetime as dt
import io
import json
import re
import shutil

import pytest

from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.cli import _build_parser
from dot_bridge.profiles import ProfileContext
from dot_bridge.usage_report import run_usage

NOW = dt.datetime(2026, 12, 16, 15, tzinfo=dt.UTC)
PARSER = _build_parser()
VIEWS = ("", "--by model", "--view activity", "--view health")
COUNTERS = dict(input_tokens=12000, cached_input_tokens=8000, cache_write_tokens=1000, output_tokens=600)


def add(home, **fields):
    defaults = dict(
        profile="test",
        plane="dot_worker",
        thread_id="example",
        status="completed",
        ts="2026-12-16T10:00:00Z",
        usage=COUNTERS,
        model="gpt-6-sol",
        effort="high",
        pool="sample",
        account="private",
        client="codex",
        first_output_ms=320,
        model_calls=1,
    )
    AnalyticsLedger(home).record_turn(**(defaults | fields))


def populate(home, case="mixed"):
    if case == "empty":
        return
    if case == "failed":
        add(home, status="failed", usage=None, error_code="server_busy", first_output_ms=None)
        return
    if case == "unpriced":
        add(home, model="new-model")
        return
    add(home)
    if case == "one":
        return
    add(home, first_output_ms=1800, reason="failover", ts="2026-12-15T11:00:00Z")
    add(
        home,
        thread_id="other",
        model="gpt-6-luna",
        first_output_ms=0,
        effort="low",
        plane="subagent",
        pool=None,
        client="claude",
        ts="2026-12-14T14:02:00Z",
    )
    add(home, status="timeout", error_code="deadline", usage=None, first_output_ms=None)
    add(
        home,
        status="failed",
        error_code="server_busy",
        usage=None,
        first_output_ms=None,
        ts="2026-12-09T09:20:00Z",
        is_throttled=True,
    )
    add(
        home,
        status="failed",
        error_code="server_busy",
        usage=None,
        first_output_ms=None,
        ts="2026-12-15T09:10:00Z",
        is_throttled=True,
    )
    add(home, reason="hedge", winner=False, status="cancelled", first_output_ms=99999, usage=COUNTERS)
    add(home, status="failed", error_code="probe_only", probe=True)


class Output(io.StringIO):
    def __init__(self, encoding):
        super().__init__()
        self.codec = encoding

    def isatty(self):
        return bool(self.codec)

    @property
    def encoding(self):
        return self.codec or "utf-8"


def report(home, flags="", *, codec=None, tz=dt.UTC):
    args = PARSER.parse_args(["usage", "--offline", "--source", "bridge", *flags.split()])
    out = Output(codec)
    assert run_usage(args, ProfileContext("test", home, "test"), out=out, now=NOW, tz=tz) == 0
    return out.getvalue()


def document(home, flags="", **kwargs):
    return json.loads(report(home, flags + " --json", **kwargs))


@pytest.mark.parametrize("case", ["mixed", "empty", "one", "failed", "unpriced"])
@pytest.mark.parametrize("flags", VIEWS)
def test_view_snapshots(tmp_path, case, flags):
    populate(tmp_path, case)
    output = report(tmp_path, flags)
    assert output == SNAPSHOTS[case, flags]
    assert "Dot Account 1" in output and "Dot publishes no balance" not in output
    if not flags:
        assert len(output.splitlines()) <= 28


@pytest.mark.parametrize("columns", [80, 100, 140])
@pytest.mark.parametrize("codec", ["utf-8", "cp1252", None])
def test_terminal_modes(tmp_path, monkeypatch, columns, codec):
    monkeypatch.setattr(shutil, "get_terminal_size", lambda *a, **kw: shutil.os.terminal_size((columns, 30)))
    monkeypatch.delenv("NO_COLOR", raising=False)
    populate(tmp_path)
    add(tmp_path, model="wide\u754c" * 30 + "\x1b[2J")
    for flags in VIEWS:
        text = report(tmp_path, flags, codec=codec)
        plain = report(tmp_path, flags + " --no-color", codec=codec)
        assert plain == re.sub(r"\x1b\[[0-9;]+m", "", text)
        assert ("\x1b" in text) == bool(codec)
        assert "\x1b" not in plain
        assert max(len(line) + line.count("\u754c") for line in plain.splitlines()) <= (columns if codec else 100)
        if codec == "utf-8":
            if not flags or flags.startswith("--view"):
                assert "\u2588" in plain
        else:
            assert plain.isascii()
    monkeypatch.setenv("NO_COLOR", "1")
    assert "\x1b" not in report(tmp_path, codec=codec)


@pytest.mark.parametrize(
    "by", ["model", "day", "hour", "session", "client", "effort", "status", "account", "pool", "month"]
)
def test_detail_measures(tmp_path, by):
    populate(tmp_path)
    flags = "--by " + by
    doc = document(tmp_path, flags)
    v = doc["views"]
    assert doc["group_by"] == by and doc["schema_version"] == 1
    assert doc["totals"]["requests"] == 3
    assert doc["totals"]["total"] == 50400
    assert sum(r["turns"] for r in v["details"]) == 6
    assert sum(r["failures"] for r in v["details"]) == 3
    assert sum(r["tokens"] or 0 for r in v["details"]) == 50400
    assert sum(r["token_share"] or 0 for r in v["details"]) == pytest.approx(1)
    assert v["summary"]["first_samples"] == 3
    assert v["summary"]["first_p50_ms"] == 320
    assert v["summary"]["first_p95_ms"] == 1800
    assert v["summary"]["cache_hit"] == pytest.approx(2 / 3)
    assert v["summary"]["success_rate"] == 0.5
    assert v["summary"]["tokens_per_turn"] == 12600 and v["summary"]["partial_average"]
    assert v["summary"]["partial_tokens"]
    assert v["summary"]["sessions"] == 2
    assert v["summary"]["active_days"] == 4
    assert {r["label"]: r["tokens"] for r in v["pools"]} == {"Dot": 37800, "Codex": 12600}
    text = report(tmp_path, flags)
    assert "private" not in text and "Dot and Codex together" in text
    assert all(label in text for label in ("Turns", "Share", "Cache", "p50", "p95", "Fail", "Tok/turn"))
    if by == "account":
        assert "Account 1" in text and doc["rows"][0]["key"] not in text
    if by == "pool":
        assert "Dot" in text and "Codex" in text
    if by == "status":
        assert "timeout" in text and "failed" in text


def test_activity_local_window(tmp_path):
    populate(tmp_path)
    a = document(tmp_path, "--view activity")["views"]["activity"]
    assert a["peak_day"] == "2026-12-15" and a["longest_streak"] == 3
    assert a["hours"][9:12] == [2, 2, 1] and a["busiest_hour"] == 9
    assert len(a["recent"]) == 14 and a["recent"][-3:] == [1, 2, 2]
    offset = dt.timezone(dt.timedelta(hours=-11))
    v = document(tmp_path, "--by hour --since 2026-12-14 --until 2026-12-15", tz=offset)["views"]
    assert v["activity"]["recent"] == [None] * 12 + [2, 3]
    assert v["details"][-1]["label"] == "2026-12-15 23:00"
    assert v["activity"]["hours"][23] == 2


def test_health_selected_only(tmp_path):
    populate(tmp_path)
    doc = document(tmp_path, "--view health")
    assert doc["status"] == "partial"
    health = doc["views"]["health"]
    assert health["throttled"] == 2 and health["failovers"] == health["hedges"] == health["losers"] == 1
    assert health["loser_tokens"] == 12600
    assert [(r["code"], r["count"]) for r in health["errors"]] == [("server_busy", 2), ("deadline", 1)]
    err = health["errors"][0]
    assert err["share"] == pytest.approx(2 / 3)
    assert err["last_seen"] == "2026-12-15T09:10:00+00:00" and sum(err["recent"]) == 2
    assert [m["first_p95_ms"] for m in health["slowest"]] == [1800, 0]


def test_partial_prices_and_notes(tmp_path):
    populate(tmp_path, "one")
    assert document(tmp_path)["status"] == "complete"
    add(tmp_path, model="unlisted")
    doc = document(tmp_path)
    assert doc["status"] == "partial" and doc["totals"]["partial_cost"]
    assert doc["views"]["summary"]["tokens_per_turn"] == 12600
    assert doc["views"]["summary"]["cost_usd"] > 0
    assert len(doc["views"]["notes"]) == doc["views"]["note_count"]
    compact = report(tmp_path)
    assert "Unpriced" in compact and "$0.02+" in compact
    assert "within limits" not in compact and "data notes (--notes)" in compact
    expanded = report(tmp_path, "--notes")
    assert "within limits" in expanded and "unlisted" in expanded and "Legacy rows" in expanded


def test_legacy_and_incomplete_mix(tmp_path):
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir(parents=True, exist_ok=True)
    event = dict(ts="2026-12-14T14:00:00Z", model="gpt-6-sol", status="completed", total_tokens=50)
    ledger.ledger_path.write_text(json.dumps(event) + "\n", encoding="utf-8")
    doc = document(tmp_path)
    assert doc["status"] == "partial" and doc["views"]["summary"]["tokens"] == 50
    assert doc["views"]["summary"]["input"] is None
    assert doc["views"]["summary"]["cost_usd"] is None
    assert doc["views"]["health"]["hedges"] is None
    assert "Legacy rows" in report(tmp_path, "--notes")
    assert "$0.00" not in report(tmp_path)


def test_truncation_conflict_and_estimates(tmp_path, monkeypatch):
    add(tmp_path, estimated_tokens=True, response_id="repeat")
    add(tmp_path, estimated_tokens=True, response_id="repeat", status="failed")
    original = AnalyticsLedger.read_records

    def tail(self, **kwargs):
        rows = original(self, **kwargs)
        kwargs["scope"]["truncated_bytes"] = True
        return rows

    monkeypatch.setattr(AnalyticsLedger, "read_records", tail)
    doc = document(tmp_path)
    assert doc["status"] == "partial"
    assert doc["views"]["summary"]["cache_hit"] is None
    compact = report(tmp_path)
    assert (
        "~12.6K+" in compact and "Ledger conflicts" in report(tmp_path, "--notes") and "Ledger conflicts" not in compact
    )
    assert "truncated by bytes" in report(tmp_path, "--notes")


def test_unconfigured_pools_stay_separate(tmp_path):
    add(tmp_path, pool=None)
    add(tmp_path, pool=None, plane="subagent")
    add(tmp_path, pool=None, plane="gateway", usage=None, status="timeout", error_code="timeout")
    doc = document(tmp_path, "--by pool")
    assert len(doc["rows"]) == 1  # Original grouping by configured pool.
    rows = doc["views"]["details"]
    assert [(r["label"], r["tokens"]) for r in rows] == [("Codex", 12600), ("Dot", 12600), ("Unknown", None)]
    assert rows[-1]["failures"] == 1


def test_full_overview_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "get_terminal_size", lambda *a, **kw: shutil.os.terminal_size((100, 24)))
    populate(tmp_path)
    for i in range(6):
        add(tmp_path, model="model-" + str(i), plane="gateway", estimated_tokens=True)
    text = report(tmp_path, "--no-color", codec="utf-8")
    assert len(text.splitlines()) <= 30 and max(map(len, text.splitlines())) <= 100
    assert "Dot" in text and "Codex" in text and "Not recorded" in text
    assert "+ partial" in text and "Dot and Codex together" in text
    assert len(document(tmp_path)["views"]["models"]) == 5


def test_daily_token_chart_and_footer(tmp_path):
    populate(tmp_path)
    text = report(tmp_path)
    a = document(tmp_path)["views"]["activity"]
    assert a["token_peak"]["date"] == "2026-12-16"
    assert a["token_peak"]["tokens"] == 25200  # Includes the hedge loser.
    assert len(a["token_days"]) == 14
    assert a["token_days"][-3]["pools"] == {"Codex": 12600}
    assert "Peak 25.2K+ on Wed Dec 16" in text and text.count(" |") >= 7
    footer = text.splitlines()[-1]
    assert "3 usage gaps" in footer and "--notes" in footer and len(footer) < 100
    assert "Legacy rows" not in text and "All pools combined" not in text
    assert text.splitlines()[0] == "Partial bridge report"


def test_whole_dollar_headline_and_tiny_share(tmp_path):
    from dot_bridge.usage_views import Display

    add(tmp_path, usage=dict(input_tokens=123456789, cached_input_tokens=0, output_tokens=180))
    add(tmp_path, model="gpt-6-luna", usage=dict(input_tokens=1, cached_input_tokens=0))
    text = report(tmp_path)
    cost = document(tmp_path)["views"]["summary"]["cost_usd"]
    assert text.splitlines()[1].split()[0] == f"${cost:,.0f}"
    assert re.search(r"\$[0-9,]+\.\d\d", text)
    for codec in (None, "utf-8"):
        display = Display(Output(codec), True)
        assert not display.share_bar(0.0001, 20).strip()
        if codec:
            assert display.share_bar(0.125, 10).strip() == "\u2588\u258e"


def test_partial_health_fields(tmp_path):
    from dot_bridge.analytics import _digest

    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir(parents=True, exist_ok=True)
    common = dict(ts="2026-12-16T08:00:00Z", plane="worker", model="gpt-6-sol", status="completed", input_tokens=1)
    rows = [
        common,
        dict(common, failover_from="worker", winner=True),
        dict(common, winner=False, logical_request_digest="example", attempt_digest=_digest("attempt", "hedge")),
    ]
    ledger.ledger_path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    health = document(tmp_path)["views"]["health"]
    for key in ("hedges", "losers", "failovers"):
        assert health[key] == 1 and health["partial"][key]
    text = report(tmp_path, "--view health")
    assert "Hedges 1+" in text and "Failovers 1+" in text and "Losing attempts 1+" in text
    assert "Throttled ?" in text


def test_rollout_boundaries(tmp_path):
    from test_usage_report import _u, ctx, meta, rec, rollout, write_rollout

    model = "gpt-6-sol"
    write_rollout(
        tmp_path,
        "a",
        rollout(
            meta(provider="dot_bridge"),
            ctx(model, "first"),
            rec("r1", _u(100), model, "first"),
            rec("r2", _u(200), model, "first"),
            ctx(model, "next"),
            rec("r3", _u(300), model, "next"),
        ),
    )
    args = PARSER.parse_args(["usage", "--offline", "--json", "--source", "codex"])
    out = io.StringIO()
    assert run_usage(args, ProfileContext("test", tmp_path, "test"), out=out, now=NOW, tz=dt.UTC) == 0
    data = json.loads(out.getvalue())["views"]
    assert data["summary"]["turns"] == 2
    assert data["summary"]["tokens_per_turn"] == 300
    assert data["summary"]["failure_rate"] is None and data["summary"]["success_rate"] is None
    assert data["gateway_tokens"] == 600


def test_credit_evidence(tmp_path):
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir(parents=True, exist_ok=True)
    common = dict(ts="2026-12-16T08:00:00Z", status="completed", model="gpt-6-sol", input_tokens=10)
    rows = [
        dict(common, route="dot_worker_shared"),
        dict(common, billing_basis="forked_dot_thread"),
        dict(common, provider="codex"),
        dict(common, billing_basis="codex_credits"),
        dict(common, plane="room", route="subagent"),
        dict(common, provider="dot_bridge"),
    ]
    ledger.ledger_path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    pools = document(tmp_path)["views"]["pools"]
    assert {r["label"]: r["tokens"] for r in pools} == {"Dot": 20, "Codex": 20, "Unknown": 20}
    assert "Not recorded" in report(tmp_path)


def test_health_families_and_input_exclusion(tmp_path):
    add(tmp_path)
    for status, code in [
        ("failed", "validation_error"),
        ("failed", "usage_limit_exceeded"),
        ("failed", "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"),
        ("refused", "asb_rpc_error"),
        ("cancelled", None),
    ]:
        add(tmp_path, status=status, error_code=code)
    data = document(tmp_path)["views"]
    assert data["health"]["groups"] == {"Limits": 2, "Refused input": 1, "Upstream faults": 1, "Cancelled": 1}
    assert data["summary"]["failure_rate"] == 0.5 and data["summary"]["success_rate"] == 0.25
    assert data["summary"]["turns"] == 4
    text = report(tmp_path, "--view health")
    assert text.count("usage_limit_exceeded") == 2 and "CODEX_ERROR_INFO" not in text  # row and advice
    assert "exclude refusals for bad caller input" in report(tmp_path, "--notes")


def test_columns_and_exact_labels(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "get_terminal_size", lambda *a, **kw: shutil.os.terminal_size((100, 30)))
    add(tmp_path, model="gpt-6.3-astra@max", first_output_ms=None)
    text = report(tmp_path, "--by model --no-color", codec="utf-8")
    assert "gpt-6.3-astra@max" in text and "p50" not in text and "p95" not in text
    assert "Turns Fail Fail %" in " ".join(text.split())
    assert "? unknown" not in text and "+ partial" not in text


# Golden output from a 100-column ASCII pipe.
SNAPSHOTS = {
    ("mixed", ""): """Partial bridge report
Usage   Nov 16 to Dec 16 (UTC+00:00)            Dot and Codex together, at API list prices
<$1+          50.4K+     6         2            4               66.7%            50.0%
API value     Tokens     Turns     Sessions     Active days     Cache/input*     Succeeded
Tokens per day    Peak 25.2K+ on Wed Dec 16    # Dot  = Codex
  25.2K |                                                                               #####
        |                                                                               #####
        |                                                                               #####
  12.6K |                                                                   ===== ##### #####
        |                                                                   ===== ##### #####
        |                                                                   ===== ##### #####
      0 |------------------------------------------------------------------------------------
            03    04    05    06    07    08   09?    10    11    12    13    14   15+   16+

Breakdown by Model           Token share  Tokens    Cost  Turns  Input  Cached  Write  Output
gpt-6-sol           ###############       37.8K+  $0.05+      5   9.0K   24.0K   3.0K    1.8K
gpt-6-luna          #####                  12.6K  <$0.01      1   3.0K    8.0K   1.0K     600

Credit pool                               Tokens    Cost  Turns  Share
Dot                 ###############       37.8K+  $0.05+      5  75.0%
Codex               #####                  12.6K  <$0.01      1  25.0%
More   --view activity   --view health   --by day   --by session   --by client
Bridge   0 recorded HTTP exchanges   7 model calls   0 refused   0 usage estimates
Home 1 ledger   2026-12-09T09:20:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker served (0 limit refusals)   /   room unknown (0 limit refusals)
* Cache share uses measured input only.
+ partial (3 usage gaps)  ? unknown  18 data notes (--notes)
""",
    ("mixed", "--by model"): """Partial bridge report
By model   Nov 16 to Dec 16 (UTC+00:00)            Dot and Codex together, at API list prices
Model              Tokens  Share   Cost Turns Fail Fail % Tok/turn Cache/input*   p50   p95 Input
gpt-6-sol          37.8K+  75.0% $0.05+     5    3  60.0%   12.6K+        66.7% 320ms 1.80s  9.0K
gpt-6-luna          12.6K  25.0% <$0.01     1    0   0.0%    12.6K        66.7%   0ms   0ms  3.0K
Total              50.4K+ 100.0% $0.05+     6    3  50.0%   12.6K+        66.7% 320ms 1.80s 12.0K
Bridge   0 recorded HTTP exchanges   7 model calls   0 refused   0 usage estimates
Home 1 ledger   2026-12-09T09:20:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker served (0 limit refusals)   /   room unknown (0 limit refusals)
* Cache share uses measured input only.
+ partial (3 usage gaps)  18 data notes (--notes)
""",
    ("mixed", "--view activity"): """Partial bridge report
Activity   Nov 16 to Dec 16 (UTC+00:00)
Tokens 50.4K+   Turns 6   Refused 0   API value $0.05+
Peak day 12-15 (2)   Longest streak 3 days   Busiest hour 09:00 (2)

Events by week   2026-11-16 to 2026-12-16   . none   o O % # low to high
     Nov   Dec
Mon  . . . . %
Tue  . . . . #
Wed  . . . % #
Thu  . . . .
Fri  . . . .
Sat  . . . .
Sun  . . . .

Local hour   /   Events
00:00       0                                     12:00       0
01:00       0                                     13:00       0
02:00       0                                     14:00       1  ################
03:00       0                                     15:00       0
04:00       0                                     16:00       0
05:00       0                                     17:00       0
06:00       0                                     18:00       0
07:00       0                                     19:00       0
08:00       0                                     20:00       0
09:00       2  #################################  21:00       0
10:00       2  #################################  22:00       0
11:00       1  ################                   23:00       0
Bridge   0 recorded HTTP exchanges   7 model calls   0 refused   0 usage estimates
Home 1 ledger   2026-12-09T09:20:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker served (0 limit refusals)   /   room unknown (0 limit refusals)
+ partial (3 usage gaps)  18 data notes (--notes)
""",
    ("mixed", "--view health"): """Partial bridge report
Health   Nov 16 to Dec 16 (UTC+00:00)
Tokens 50.4K+   Turns 6   Refused 0   API value $0.05+
Health includes recorded refusals. They do not count as completed or failed turns.
Throttled 2   Refused 0   Failovers 1   Hedges 1   Losing attempts 1

Error code        Count   Share          14 days   Last seen (local)
Limits                0
Refused input         0
Upstream faults       3
  server_busy         2   66.7%   ______#_____#_    2026-12-15 09:10
  deadline            1   33.3%   _____________#    2026-12-16 10:00
Cancelled             0

Slowest models by p95 first output
Model          Samples     p50     p95
gpt-6-sol            2   320ms   1.80s
gpt-6-luna           1     0ms     0ms
Bridge   0 recorded HTTP exchanges   7 model calls   0 refused   0 usage estimates
Home 1 ledger   2026-12-09T09:20:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker served (0 limit refusals)   /   room unknown (0 limit refusals)
+ partial (3 usage gaps)  18 data notes (--notes)
""",
    ("one", ""): """Usage   Nov 16 to Dec 16 (UTC+00:00)            Dot and Codex together, at API list prices
<$1           12.6K      1         1            1               66.7%            100.0%
API value     Tokens     Turns     Sessions     Active days     Cache/input*     Succeeded
Tokens per day    Peak 12.6K on Wed Dec 16    # Dot
  12.6K |                                                                               #####
        |                                                                               #####
        |                                                                               #####
   6.3K |                                                                               #####
        |                                                                               #####
        |                                                                               #####
      0 |------------------------------------------------------------------------------------
            03    04    05    06    07    08    09    10    11    12    13    14    15    16

Breakdown by Model           Token share  Tokens   Cost  Turns  Input  Cached  Write  Output
gpt-6-sol           ####################   12.6K  $0.02      1   3.0K    8.0K   1.0K     600

Credit pool                               Tokens   Cost  Turns   Share
Dot                 ####################   12.6K  $0.02      1  100.0%
More   --view activity   --view health   --by day   --by session   --by client
Bridge   0 recorded HTTP exchanges   1 model call   0 refused   0 usage estimates
Home 1 ledger   2026-12-16T10:00:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker served (0 limit refusals)   /   room unknown (0 limit refusals)
* Cache share uses measured input only.
17 data notes (--notes)
""",
    (
        "one",
        "--by model",
    ): """By model   Nov 16 to Dec 16 (UTC+00:00)            Dot and Codex together, at API list prices
Model              Tokens  Share  Cost Turns Fail Fail % Tok/turn Cache/input*   p50   p95 Input
gpt-6-sol           12.6K 100.0% $0.02     1    0   0.0%    12.6K        66.7% 320ms 320ms  3.0K
Total               12.6K 100.0% $0.02     1    0   0.0%    12.6K        66.7% 320ms 320ms  3.0K
Bridge   0 recorded HTTP exchanges   1 model call   0 refused   0 usage estimates
Home 1 ledger   2026-12-16T10:00:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker served (0 limit refusals)   /   room unknown (0 limit refusals)
* Cache share uses measured input only.
17 data notes (--notes)
""",
    ("one", "--view activity"): """Activity   Nov 16 to Dec 16 (UTC+00:00)
Tokens 12.6K   Turns 1   Refused 0   API value $0.02
Peak day 12-16 (1)   Longest streak 1 day   Busiest hour 10:00 (1)

Events by week   2026-11-16 to 2026-12-16   . none   o O % # low to high
     Nov   Dec
Mon  . . . . .
Tue  . . . . .
Wed  . . . . #
Thu  . . . .
Fri  . . . .
Sat  . . . .
Sun  . . . .

Local hour   /   Events
00:00       0                                     12:00       0
01:00       0                                     13:00       0
02:00       0                                     14:00       0
03:00       0                                     15:00       0
04:00       0                                     16:00       0
05:00       0                                     17:00       0
06:00       0                                     18:00       0
07:00       0                                     19:00       0
08:00       0                                     20:00       0
09:00       0                                     21:00       0
10:00       1  #################################  22:00       0
11:00       0                                     23:00       0
Bridge   0 recorded HTTP exchanges   1 model call   0 refused   0 usage estimates
Home 1 ledger   2026-12-16T10:00:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker served (0 limit refusals)   /   room unknown (0 limit refusals)
17 data notes (--notes)
""",
    ("one", "--view health"): """Health   Nov 16 to Dec 16 (UTC+00:00)
Tokens 12.6K   Turns 1   Refused 0   API value $0.02
Health includes recorded refusals. They do not count as completed or failed turns.
Throttled 0   Refused 0   Failovers 0   Hedges 0   Losing attempts 0

No errors recorded on selected attempts.

Slowest models by p95 first output
Model          Samples     p50     p95
gpt-6-sol            1   320ms   320ms
Bridge   0 recorded HTTP exchanges   1 model call   0 refused   0 usage estimates
Home 1 ledger   2026-12-16T10:00:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker served (0 limit refusals)   /   room unknown (0 limit refusals)
17 data notes (--notes)
""",
    ("failed", ""): """Partial bridge report
Usage   Nov 16 to Dec 16 (UTC+00:00)            Dot and Codex together, at API list prices
?             ?          1         1            1               ?                0.0%
API value     Tokens     Turns     Sessions     Active days     Cache/input*     Succeeded
Tokens per day    No measured tokens in these 14 days.

Breakdown by Model           Token share  Turns
gpt-6-sol                    ?                1

Credit pool                               Turns
Dot                          ?                1
More   --view activity   --view health   --by day   --by session   --by client
Bridge   0 recorded HTTP exchanges   1 model call   0 refused   0 usage estimates
Home 1 ledger   2026-12-16T10:00:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker unknown (0 limit refusals)   /   room unknown (0 limit refusals)
* Cache share uses measured input only.
+ partial (1 usage gaps)  ? unknown  18 data notes (--notes)
""",
    ("failed", "--by model"): """Partial bridge report
By model   Nov 16 to Dec 16 (UTC+00:00)            Dot and Codex together, at API list prices
Model               Turns  Fail  Fail %
gpt-6-sol               1     1  100.0%
Total                   1     1  100.0%
Bridge   0 recorded HTTP exchanges   1 model call   0 refused   0 usage estimates
Home 1 ledger   2026-12-16T10:00:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker unknown (0 limit refusals)   /   room unknown (0 limit refusals)
+ partial  18 data notes (--notes)
""",
    ("failed", "--view activity"): """Partial bridge report
Activity   Nov 16 to Dec 16 (UTC+00:00)
Tokens ?   Turns 1   Refused 0   API value ?
Peak day 12-16 (1)   Longest streak 1 day   Busiest hour 10:00 (1)

Events by week   2026-11-16 to 2026-12-16   . none   o O % # low to high
     Nov   Dec
Mon  . . . . .
Tue  . . . . .
Wed  . . . . #
Thu  . . . .
Fri  . . . .
Sat  . . . .
Sun  . . . .

Local hour   /   Events
00:00       0                                     12:00       0
01:00       0                                     13:00       0
02:00       0                                     14:00       0
03:00       0                                     15:00       0
04:00       0                                     16:00       0
05:00       0                                     17:00       0
06:00       0                                     18:00       0
07:00       0                                     19:00       0
08:00       0                                     20:00       0
09:00       0                                     21:00       0
10:00       1  #################################  22:00       0
11:00       0                                     23:00       0
Bridge   0 recorded HTTP exchanges   1 model call   0 refused   0 usage estimates
Home 1 ledger   2026-12-16T10:00:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker unknown (0 limit refusals)   /   room unknown (0 limit refusals)
+ partial (1 usage gaps)  ? unknown  18 data notes (--notes)
""",
    ("failed", "--view health"): """Partial bridge report
Health   Nov 16 to Dec 16 (UTC+00:00)
Tokens ?   Turns 1   Refused 0   API value ?
Health includes recorded refusals. They do not count as completed or failed turns.
Throttled 0   Refused 0   Failovers 0   Hedges 0   Losing attempts 0

Error code        Count    Share          14 days   Last seen (local)
Limits                0
Refused input         0
Upstream faults       1
  server_busy         1   100.0%   _____________#    2026-12-16 10:00
Cancelled             0

Slowest models by p95 first output
First output unknown. No timing samples.
Bridge   0 recorded HTTP exchanges   1 model call   0 refused   0 usage estimates
Home 1 ledger   2026-12-16T10:00:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker unknown (0 limit refusals)   /   room unknown (0 limit refusals)
+ partial (1 usage gaps)  ? unknown  18 data notes (--notes)
""",
    ("empty", ""): """Partial bridge report  /  Missing or incomplete bridge
Usage   Nov 16 to Dec 16 (UTC+00:00)            Dot and Codex together, at API list prices
?             ?          ?         ?            ?               ?                ?
API value     Tokens     Turns     Sessions     Active days     Cache/input*     Succeeded
No usage recorded in this window.
More   --view activity   --view health   --by day   --by session   --by client
Bridge   0 recorded HTTP exchanges   unknown model calls   0 refused   0 usage estimates
Dot Account 1   worker unknown (0 limit refusals)   /   room unknown (0 limit refusals)
* Cache share uses measured input only.
+ partial  ? unknown  18 data notes (--notes)
""",
    ("empty", "--by model"): """Partial bridge report  /  Missing or incomplete bridge
By model   Nov 16 to Dec 16 (UTC+00:00)            Dot and Codex together, at API list prices
No usage recorded in this window.
Bridge   0 recorded HTTP exchanges   unknown model calls   0 refused   0 usage estimates
Dot Account 1   worker unknown (0 limit refusals)   /   room unknown (0 limit refusals)
+ partial  18 data notes (--notes)
""",
    ("empty", "--view activity"): """Partial bridge report  /  Missing or incomplete bridge
Activity   Nov 16 to Dec 16 (UTC+00:00)
Tokens ?   Turns ?   Refused 0   API value ?
No dated activity recorded in this window.
Bridge   0 recorded HTTP exchanges   unknown model calls   0 refused   0 usage estimates
Dot Account 1   worker unknown (0 limit refusals)   /   room unknown (0 limit refusals)
+ partial  ? unknown  18 data notes (--notes)
""",
    ("empty", "--view health"): """Partial bridge report  /  Missing or incomplete bridge
Health   Nov 16 to Dec 16 (UTC+00:00)
Tokens ?   Turns ?   Refused 0   API value ?
Health includes recorded refusals. They do not count as completed or failed turns.
No bridge attempts in this window. Run dot_bridge usage --source bridge --view health --since 90d.
Bridge   0 recorded HTTP exchanges   unknown model calls   0 refused   0 usage estimates
Dot Account 1   worker unknown (0 limit refusals)   /   room unknown (0 limit refusals)
+ partial  ? unknown  18 data notes (--notes)
""",
    ("unpriced", ""): """Partial bridge report
Usage   Nov 16 to Dec 16 (UTC+00:00)            Dot and Codex together, at API list prices
Unpriced      12.6K      1         1            1               66.7%            100.0%
API value     Tokens     Turns     Sessions     Active days     Cache/input*     Succeeded
Tokens per day    Peak 12.6K on Wed Dec 16    # Dot
  12.6K |                                                                               #####
        |                                                                               #####
        |                                                                               #####
   6.3K |                                                                               #####
        |                                                                               #####
        |                                                                               #####
      0 |------------------------------------------------------------------------------------
            03    04    05    06    07    08    09    10    11    12    13    14    15    16

Breakdown by Model           Token share  Tokens      Cost  Turns  Input  Cached  Write  Output
new-model           ####################   12.6K  Unpriced      1   3.0K    8.0K   1.0K     600

Credit pool                               Tokens      Cost  Turns   Share
Dot                 ####################   12.6K  Unpriced      1  100.0%
More   --view activity   --view health   --by day   --by session   --by client
Bridge   0 recorded HTTP exchanges   1 model call   0 refused   0 usage estimates
Home 1 ledger   2026-12-16T10:00:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker served (0 limit refusals)   /   room unknown (0 limit refusals)
* Cache share uses measured input only.
+ partial  18 data notes (--notes)
""",
    ("unpriced", "--by model"): """Partial bridge report
By model   Nov 16 to Dec 16 (UTC+00:00)            Dot and Codex together, at API list prices
Model              Tokens  Share     Cost Turns Fail Fail % Tok/turn Cache/input*   p50   p95 Input
new-model           12.6K 100.0% Unpriced     1    0   0.0%    12.6K        66.7% 320ms 320ms  3.0K
Total               12.6K 100.0% Unpriced     1    0   0.0%    12.6K        66.7% 320ms 320ms  3.0K
Bridge   0 recorded HTTP exchanges   1 model call   0 refused   0 usage estimates
Home 1 ledger   2026-12-16T10:00:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker served (0 limit refusals)   /   room unknown (0 limit refusals)
* Cache share uses measured input only.
+ partial  18 data notes (--notes)
""",
    ("unpriced", "--view activity"): """Partial bridge report
Activity   Nov 16 to Dec 16 (UTC+00:00)
Tokens 12.6K   Turns 1   Refused 0   API value Unpriced
Peak day 12-16 (1)   Longest streak 1 day   Busiest hour 10:00 (1)

Events by week   2026-11-16 to 2026-12-16   . none   o O % # low to high
     Nov   Dec
Mon  . . . . .
Tue  . . . . .
Wed  . . . . #
Thu  . . . .
Fri  . . . .
Sat  . . . .
Sun  . . . .

Local hour   /   Events
00:00       0                                     12:00       0
01:00       0                                     13:00       0
02:00       0                                     14:00       0
03:00       0                                     15:00       0
04:00       0                                     16:00       0
05:00       0                                     17:00       0
06:00       0                                     18:00       0
07:00       0                                     19:00       0
08:00       0                                     20:00       0
09:00       0                                     21:00       0
10:00       1  #################################  22:00       0
11:00       0                                     23:00       0
Bridge   0 recorded HTTP exchanges   1 model call   0 refused   0 usage estimates
Home 1 ledger   2026-12-16T10:00:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker served (0 limit refusals)   /   room unknown (0 limit refusals)
+ partial  18 data notes (--notes)
""",
    ("unpriced", "--view health"): """Partial bridge report
Health   Nov 16 to Dec 16 (UTC+00:00)
Tokens 12.6K   Turns 1   Refused 0   API value Unpriced
Health includes recorded refusals. They do not count as completed or failed turns.
Throttled 0   Refused 0   Failovers 0   Hedges 0   Losing attempts 0

No errors recorded on selected attempts.

Slowest models by p95 first output
Model          Samples     p50     p95
new-model            1   320ms   320ms
Bridge   0 recorded HTTP exchanges   1 model call   0 refused   0 usage estimates
Home 1 ledger   2026-12-16T10:00:00Z to 2026-12-16T10:00:00Z
Dot Account 1   worker served (0 limit refusals)   /   room unknown (0 limit refusals)
+ partial  18 data notes (--notes)
""",
}
