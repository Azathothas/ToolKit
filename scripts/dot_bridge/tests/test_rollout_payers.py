# SPDX-License-Identifier: 0BSD
import datetime as dt
import io
import json

import pytest
from test_usage_report import _u, meta, rec, rollout, write_rollout

from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.cli import _build_parser
from dot_bridge.profiles import ProfileContext
from dot_bridge.usage_report import run_usage


@pytest.mark.parametrize("command", ["usage", "stats", "analytics"])
def test_mixed_providers_in_one_home(tmp_path, command):
    for provider, count in (("openai", 110), ("dot_bridge", 220)):
        write_rollout(
            tmp_path,
            provider,
            rollout(meta(sid=provider, provider=provider), rec(provider, _u(count, 0, 1, 0), "gpt-6-sol")),
        )

    def report(*opts):
        args = _build_parser().parse_args([command, "--offline", "--no-color", *opts])
        out = io.StringIO()
        run_usage(
            args,
            ProfileContext("local", tmp_path, "test"),
            out=out,
            now=dt.datetime(2026, 12, 11, tzinfo=dt.UTC),
            tz=dt.UTC,
        )
        return out.getvalue()

    doc = json.loads(report("--json"))
    assert doc["views"]["rollout_payers"] == [
        dict(provider="dot_bridge", payer="Dot", tokens=221, basis="provider default"),
        dict(provider="openai", payer="Codex", tokens=111, basis="provider"),
    ]
    text = report()
    assert "openai" in text and "Codex" in text and "dot_bridge" in text and "Dot" in text
    AnalyticsLedger(tmp_path).record_turn(
        profile="local",
        plane="subagent",
        model="gpt-6-sol",
        response_id="dot_bridge",
        client_home=tmp_path,
        ts="2026-12-10T10:00:02Z",
        status="completed",
        usage=_u(220, 0, 1, 0),
    )
    rows = json.loads(report("--json"))["views"]["rollout_payers"]
    assert rows[0] == dict(provider="dot_bridge", payer="Codex", tokens=221, basis="ledger")
    assert sum(row["tokens"] for row in rows) == 332
