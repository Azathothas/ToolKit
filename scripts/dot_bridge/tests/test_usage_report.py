# SPDX-License-Identifier: 0BSD
"""Usage reporting: rollout/ledger/Claude readers, index cache, pricing, tables, redaction, JSON.

Fixtures only: every transcript here is synthetic and lives under tmp_path.
"""

from __future__ import annotations

import datetime as dt
import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from dot_bridge import pricing as pricing_mod
from dot_bridge import usage_sources as us
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.cli import _build_parser
from dot_bridge.cli import main as cli_main
from dot_bridge.errors import BridgeError, ValidationError
from dot_bridge.pricing import PriceBook, PriceSource, load_pricebook, normalize_model, reduce_litellm
from dot_bridge.profiles import resolve_profile
from dot_bridge.usage_report import (
    USAGE_SCHEMA_VERSION,
    aggregate,
    assert_no_identifiers,
    collect,
    redact_server_payload,
    render_breakdown,
    render_period,
    run_usage,
)
from dot_bridge.usage_sources import UsageIndex, UsageRecord, discover_rollouts, parse_rollout, read_codex
from dot_bridge.usage_table import Column, Style, bar, format_usd, humanize_count, render_table

NOW = dt.datetime(2026, 12, 14, 12, 0, tzinfo=dt.UTC)
EMAIL = "secret.person@example.com"
ACCOUNT_ID = "11111111-2222-4333-8444-555555555555"
USER_ID = "user-AbCdEf1234567890"


# ----------------------------------------------------------------------------- fixture builders


def _u(inp: int, cached: int = 0, out: int = 0, reasoning: int = 0) -> dict[str, int]:
    return {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": 0,
        "output_tokens": out,
        "reasoning_output_tokens": reasoning,
        "total_tokens": inp + out,
    }


def _line(ts: str, typ: str, payload: dict[str, Any]) -> str:
    return json.dumps({"timestamp": ts, "type": typ, "payload": payload})


def meta(ts: str = "2026-12-10T10:00:00Z", sid: str = "sess-1", provider: str = "openai", src: str = "user") -> str:
    return _line(ts, "session_meta", {"id": sid, "model_provider": provider, "thread_source": src, "email": EMAIL})


def ctx(model: str, turn: str, ts: str = "2026-12-10T10:00:01Z", effort: str = "high") -> str:
    return _line(ts, "turn_context", {"turn_id": turn, "model": model, "effort": effort})


def rec(rid: str, usage: dict[str, int], model: str | None, turn: str = "t1", ts: str = "2026-12-10T10:00:02Z") -> str:
    payload: dict[str, Any] = {"response_id": rid, "turn_id": turn, "usage": usage}
    if model:
        payload["model"] = model
    return _line(ts, "token_usage_record", payload)


def tc(total: dict[str, int], last: dict[str, int] | None = None, ts: str = "2026-12-10T10:00:03Z") -> str:
    info = {"total_token_usage": total, "last_token_usage": last or total, "model_context_window": 900000}
    return _line(ts, "event_msg", {"type": "token_count", "info": info})


def rollout(*lines: str) -> bytes:
    return ("\n".join(lines) + "\n").encode("utf-8")


def totals(parsed: dict[str, Any]) -> dict[str, Any]:
    by_model: dict[str, int] = {}
    agg = {"requests": 0, "input": 0, "cached": 0, "output": 0, "total": 0}
    for row in parsed["rows"]:
        _epoch, _tk, model, _eff, _tier, reqs, inp, cached, cw, out, _r = row
        agg["requests"] += reqs
        agg["input"] += inp
        agg["cached"] += cached
        agg["output"] += out
        agg["total"] += inp + cached + cw + out
        by_model[model] = by_model.get(model, 0) + inp + cached + cw + out
    agg["by_model"] = by_model
    return agg


def write_rollout(home: Path, name: str, data: bytes, sub: str = "sessions/2026/12/10") -> Path:
    path = home / sub / f"rollout-{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def make_record(model: str, ts: str, *, inp: int = 0, cached: int = 0, cw: int = 0, out: int = 0, **kw: Any):
    return UsageRecord(
        ts=ts,
        source=kw.pop("source", "codex"),
        profile=kw.pop("profile", "p"),
        model=model,
        effort=None,
        route=kw.pop("route", "codex"),
        input=inp,
        cached_input=cached,
        cache_write=cw,
        output=out,
        reasoning=0,
        total=inp + cached + cw + out,
        session_key=kw.pop("session_key", "s1"),
        turn_key=kw.pop("turn_key", ""),
        **kw,
    )


BOOK = PriceBook(
    tables=[
        (
            PriceSource("bundled", "test", "2026-12-14"),
            {
                "model-a": {"input": 2.0, "cache_read": 0.5, "cache_write": 2.5, "output": 10.0},
                "model-b": {"input": 1.0, "output": 4.0, "tiers": {"272000": {"input": 2.0, "output": 8.0}}},
            },
        )
    ]
)


# ----------------------------------------------------------------------------- rollout parsing


def test_records_with_repeated_token_counts_and_duplicate_response_count_once() -> None:
    data = rollout(
        meta(),
        ctx("gpt-x", "t1"),
        rec("r1", _u(100, 40, 10), "gpt-x"),
        tc(_u(100, 40, 10)),
        tc(_u(100, 40, 10)),  # repeated cumulative total
        rec("r2", _u(200, 150, 20), "gpt-x"),
        tc(_u(300, 190, 30), _u(200, 150, 20)),
        rec("r2", _u(200, 150, 20), "gpt-x"),  # same response id again
    )
    t = totals(parse_rollout(data))
    assert t["requests"] == 2
    assert t["total"] == 330
    assert t["input"] == (100 - 40) + (200 - 150)
    assert t["cached"] == 190
    assert t["output"] == 30


def test_token_count_only_rollout_counts_deltas_and_follows_model_switch() -> None:
    data = rollout(
        meta(),
        ctx("model-a", "t1"),
        tc(_u(100, 0, 10)),
        tc(_u(100, 0, 10)),  # repeat: delta 0
        ctx("model-b", "t2", ts="2026-12-10T11:00:00Z"),
        tc(_u(300, 50, 30), _u(200, 50, 20), ts="2026-12-10T11:00:05Z"),
    )
    parsed = parse_rollout(data)
    t = totals(parsed)
    assert t["by_model"] == {"model-a": 110, "model-b": 220}
    assert t["requests"] == 2
    assert len(parsed["turn_keys"]) == 2
    assert all(len(k) == 16 for k in parsed["turn_keys"])  # hashed, never raw ids


def test_first_token_count_of_a_resumed_thread_counts_only_its_last_usage() -> None:
    carried = _u(5_000_000, 0, 50_000)
    data = rollout(
        meta(),
        ctx("model-a", "t1"),
        tc(carried, _u(50, 0, 5)),
        tc({k: v + (100 if k in ("input_tokens", "total_tokens") else 0) for k, v in carried.items()}),
    )
    assert totals(parse_rollout(data))["total"] == 55 + 100


def test_carried_total_with_all_zero_last_usage_counts_nothing() -> None:
    zero_last = dict(_u(0), total_tokens=76887)
    data = rollout(meta(), ctx("model-a", "t1"), tc(_u(3_000_000, 0, 1), zero_last))
    parsed = parse_rollout(data)
    assert parsed["rows"] == []


def test_backwards_cumulative_total_is_a_reset_counted_from_last_usage() -> None:
    data = rollout(meta(), ctx("model-a", "t1"), tc(_u(1000, 0, 10)), tc(_u(40, 0, 2), _u(40, 0, 2)))
    assert totals(parse_rollout(data))["total"] == 1010 + 42


def test_usage_before_first_turn_context_goes_to_the_first_turn_model() -> None:
    data = rollout(
        meta(src="guardian_review"),
        rec("r0", _u(250, 0, 9), None),
        tc(_u(9_999, 0, 0), dict(_u(0), total_tokens=5)),
        ctx("review-model", "t1"),
        rec("r1", _u(10, 0, 1), None),
    )
    parsed = parse_rollout(data)
    assert totals(parsed)["by_model"] == {"review-model": 259 + 11}
    assert parsed["route"] == "codex-review"


def test_corrupt_and_partial_lines_are_skipped_and_counted() -> None:
    good = rollout(meta(), ctx("model-a", "t1"), rec("r1", _u(10, 0, 1), "model-a"))
    data = (
        good
        + b'{"type":"event_msg","payload":{"type":"token_count","info":{"total_tok\n'
        + b'["token_usage_record"]\n'
        + b'\xff\xfe "token_count" garbage\n'
    )
    parsed = parse_rollout(data)
    assert totals(parsed)["total"] == 11
    assert parsed["bad_lines"] == 3


def test_rollout_session_metadata_never_reaches_the_index(tmp_path: Path) -> None:
    home = tmp_path / ".codex"
    write_rollout(home, "a", rollout(meta(), ctx("model-a", "turn-secret"), rec("r1", _u(10, 0, 1), "model-a")))
    index = UsageIndex(tmp_path / "idx.json", kind="t", parser_version=1)
    read_codex([us.CodexHome("p", home)], index)
    index.save()
    raw = (tmp_path / "idx.json").read_text(encoding="utf-8")
    for leaked in (EMAIL, "sess-1", "turn-secret", "r1"):
        assert f'"{leaked}"' not in raw


# ----------------------------------------------------------------------------- index cache and files


def test_index_reuses_unchanged_files_and_reparses_a_grown_one(tmp_path: Path) -> None:
    home = tmp_path / ".codex"
    a = write_rollout(home, "a", rollout(meta(), ctx("model-a", "t1"), rec("r1", _u(10, 0, 1), "model-a")))
    write_rollout(home, "b", rollout(meta(sid="s2"), ctx("model-a", "t9"), rec("r9", _u(20, 0, 2), "model-a")))
    idx_path = tmp_path / "state" / "usage-index.json"
    homes = [us.CodexHome("p", home)]

    def scan() -> us.CodexScan:
        index = UsageIndex(idx_path, kind="k", parser_version=us.CODEX_PARSER_VERSION)
        result = read_codex(homes, index)
        index.save()
        return result

    first = scan()
    assert (first.stats.files_parsed, first.stats.files_cached) == (2, 0)
    second = scan()
    assert (second.stats.files_parsed, second.stats.files_cached) == (0, 2)
    assert sum(r.total for r in second.records) == 33

    with a.open("ab") as fh:
        fh.write(rollout(rec("r2", _u(100, 0, 5), "model-a", ts="2026-12-10T12:00:00Z")))
    third = scan()
    assert (third.stats.files_parsed, third.stats.files_cached) == (1, 1)
    assert sum(r.total for r in third.records) == 33 + 105

    stored = json.loads(idx_path.read_text(encoding="utf-8"))
    assert stored["schema_version"] == us.INDEX_SCHEMA_VERSION
    assert stored["parser_version"] == us.CODEX_PARSER_VERSION

    a.unlink()
    fourth = scan()
    assert fourth.stats.files_total == 1
    assert str(a) not in json.loads(idx_path.read_text(encoding="utf-8"))["files"]


def test_index_written_by_another_parser_version_is_ignored(tmp_path: Path) -> None:
    home = tmp_path / ".codex"
    write_rollout(home, "a", rollout(meta(), ctx("model-a", "t1"), rec("r1", _u(10, 0, 1), "model-a")))
    idx_path = tmp_path / "usage-index.json"
    index = UsageIndex(idx_path, kind="k", parser_version=1)
    read_codex([us.CodexHome("p", home)], index)
    index.save()
    newer = UsageIndex(idx_path, kind="k", parser_version=2)
    assert newer.files == {}
    assert read_codex([us.CodexHome("p", home)], newer).stats.files_parsed == 1


def test_discovery_prefers_the_uncompressed_copy_of_a_rollout(tmp_path: Path) -> None:
    home = tmp_path / ".codex"
    plain = write_rollout(home, "x", b"{}\n")
    zst = home / "archived_sessions" / "rollout-x.jsonl.zst"
    zst.parent.mkdir(parents=True)
    zst.write_bytes(b"\x28\xb5\x2f\xfd")
    write_rollout(home, "y", b"{}\n", sub="archived_sessions")
    assert discover_rollouts(home) == sorted([plain, home / "archived_sessions" / "rollout-y.jsonl"])


def test_compressed_rollout_without_a_decoder_is_reported_and_not_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / ".codex"
    path = home / "sessions" / "rollout-z.jsonl.zst"
    path.parent.mkdir(parents=True)
    path.write_bytes(rollout(meta(), ctx("model-a", "t1"), rec("r1", _u(10, 0, 1), "model-a")))
    monkeypatch.setattr(us, "_ZSTD_DECODER", [None])
    index = UsageIndex(tmp_path / "i.json", kind="k", parser_version=1)
    scan = read_codex([us.CodexHome("p", home)], index)
    assert scan.stats.files_undecodable == 1
    assert scan.records == []
    assert index.files == {}
    assert any("zstd decoder" in w for w in scan.stats.warnings)

    monkeypatch.setattr(us, "_ZSTD_DECODER", [lambda p: p.read_bytes()])
    scan2 = read_codex([us.CodexHome("p", home)], index)
    assert sum(r.total for r in scan2.records) == 11


def test_default_zstd_decoder_falls_back_to_7zip_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(us, "_ZSTD_DECODER", [])
    monkeypatch.setattr(us, "_decoder_stdlib", lambda: None)
    monkeypatch.setattr(us, "_decoder_zstandard", lambda: None)
    monkeypatch.setattr(us.shutil, "which", lambda name: "C:/bin/7z.exe" if name == "7z" else None)
    seen: list[list[str]] = []

    class Done:
        returncode = 0
        stdout = b"decoded"

    def fake_run(argv: list[str], **_kw: Any) -> Done:
        seen.append(argv)
        return Done()

    monkeypatch.setattr(us.subprocess, "run", fake_run)
    dec = us.zstd_decoder()
    assert dec is not None
    target = tmp_path / "f.jsonl.zst"
    assert dec(target) == b"decoded"
    assert seen[0][1:] == ["e", "-so", "-bd", "-tzstd", "--", str(target)]

    monkeypatch.setattr(us, "_ZSTD_DECODER", [])
    monkeypatch.setattr(us.shutil, "which", lambda name: None)
    assert us.zstd_decoder() is None


# ----------------------------------------------------------------------------- Claude transcripts


def _claude(mid: str | None, rid: str | None, model: str = "claude-x", **usage: int) -> str:
    u = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    u.update(usage)
    msg: dict[str, Any] = {"model": model, "usage": u, "content": [{"type": "text", "text": "hi"}]}
    if mid:
        msg["id"] = mid
    line: dict[str, Any] = {"type": "assistant", "timestamp": "2026-12-10T10:00:00Z", "message": msg}
    if rid:
        line["requestId"] = rid
    return json.dumps(line)


def test_claude_dedupes_split_blocks_and_resumed_copies_but_keeps_unkeyed(tmp_path: Path) -> None:
    proj = tmp_path / ".claude" / "projects" / "proj"
    proj.mkdir(parents=True)
    m1 = _claude("m1", "q1", input_tokens=10, output_tokens=5, cache_read_input_tokens=100)
    (proj / "sess-a.jsonl").write_text(
        "\n".join(
            [
                m1,
                m1,  # second content block of the same message
                _claude("m2", "q2", input_tokens=1, output_tokens=1, cache_creation_input_tokens=50),
                _claude("m9", "q9", model="<synthetic>", input_tokens=999),
                '{"type":"assistant","message":{"usage"',  # partial line
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (proj / "sess-b.jsonl").write_text(
        "\n".join(
            [
                m1,  # copied into the resumed session
                _claude("m3", "q3", input_tokens=7, output_tokens=3),
                _claude(None, "q4", input_tokens=2),  # no message id: cannot dedupe, kept
                _claude(None, "q4", input_tokens=2),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    index = UsageIndex(tmp_path / "ci.json", kind="c", parser_version=us.CLAUDE_PARSER_VERSION)
    dirs = us.discover_claude_dirs([str(tmp_path / ".claude")])
    records, stats = us.read_claude(dirs, index)
    assert sum(r.total for r in records) == 115 + 52 + 10 + 2 + 2
    assert sum(r.requests for r in records) == 5
    assert {r.model for r in records} == {"claude-x"}
    assert stats.duplicates_dropped == 1
    assert stats.bad_lines == 1


def test_claude_one_hour_cache_writes_are_kept_apart() -> None:
    line = json.loads(_claude("m1", "q1", cache_creation_input_tokens=300))
    line["message"]["usage"]["cache_creation"] = {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 200}
    parsed = us.parse_claude_transcript((json.dumps(line) + "\n").encode())
    key, _epoch, _model, _side, _tier, inp, cr, cw, cw1h, out = parsed["rows"][0]
    assert (cw, cw1h) == (300, 200)
    assert len(key) == 16


def test_claude_default_discovery_covers_home_and_every_claude_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    (tmp_path / "claude-profiles" / "work" / ".claude" / "projects").mkdir(parents=True)
    (tmp_path / "claude-profiles" / "empty").mkdir(parents=True)
    dirs = us.discover_claude_dirs(None, home=tmp_path)
    assert [d.profile for d in dirs] == ["default", "work"]


# ----------------------------------------------------------------------------- bridge ledger


def test_legacy_turn_and_session_matches_are_ambiguous(tmp_path: Path) -> None:
    home = tmp_path / ".codex"
    write_rollout(home, "a", rollout(meta(), ctx("model-a", "turn-1"), rec("r1", _u(100, 0, 10), "model-a", "turn-1")))
    write_rollout(
        home,
        "g",
        rollout(
            meta(sid="gw-thread", provider="dot_bridge"), ctx("model-a", "turn-g"), rec("rg", _u(5, 0, 1), "model-a")
        ),
    )
    ledger = AnalyticsLedger(home)
    common = {"profile": "p", "status": "completed", "ts": "2026-12-10T10:00:00Z"}
    ledger.record_turn(plane="subagent", turn_id="turn-1", usage={"input_tokens": 100, "output_tokens": 10}, **common)
    ledger.record_turn(plane="subagent", thread_id="gw-thread", usage={"input_tokens": 5, "output_tokens": 1}, **common)
    ledger.record_turn(
        plane="room", turn_id="room-1", usage={"input_tokens": 40, "output_tokens": 4}, estimated_tokens=True, **common
    )
    pctx = resolve_profile(codex_home=home)
    got = collect(pctx, sources={"codex", "bridge"}, all_profiles=False, claude_dirs=None)
    codex = [r for r in got.records if r.source == "codex"]
    bridge = [r for r in got.records if r.source == "bridge"]
    assert sum(r.total for r in codex) == 110 + 6
    assert {r.route for r in codex} == {"codex", "gateway"}
    assert sum(r.total for r in bridge) == 160
    assert got.sources["bridge"]["duplicates_dropped"] == 0
    assert got.sources["bridge"]["ambiguous_overlap"] == 3
    assert "legacy overlap" in got.warnings[0]


@pytest.mark.parametrize("covered", [1, 2])
def test_profile_response_join_keeps_partial_coverage_and_bridge_only(tmp_path, covered):
    ctx_home = resolve_profile(codex_home=tmp_path)
    ledger = AnalyticsLedger(tmp_path)
    lines = [meta(provider="dot_bridge"), ctx("a", "turn")]
    for i, counts in enumerate((_u(1000, 800, 10), _u(1200, 900, 20))):
        ledger.record_turn(
            profile=ctx_home.name, plane="dot_worker", status="completed", response_id=str(i), usage=counts
        )
        if i < covered:
            lines.append(rec(str(i), counts, "a"))
    for name in ("original", "retry"):
        write_rollout(tmp_path, name, rollout(*lines))

    def report(*sources):
        return collect(ctx_home, sources=set(sources), all_profiles=False, claude_dirs=None)

    combined = report("codex", "bridge")
    assert sum(r.total for r in combined.records) == 2230
    assert combined.sources["bridge"]["duplicates_dropped"] == covered
    assert sum(r.total for r in report("bridge").records) == 2230
    assert sum(r.total for r in report("codex").records) == (2230 if covered == 2 else 1010)
    assert ledger.summarize()["totals"]["total_tokens"] == 2230
    ledger.record_turn(
        profile="other", plane="dot_worker", status="completed", response_id="0", usage=_u(1000, 800, 10)
    )
    assert sum(r.total for r in report("codex", "bridge").records) == 3240


# ----------------------------------------------------------------------------- pricing


@pytest.mark.parametrize(
    ("raw", "norm"),
    [
        ("openai/gpt-6.2-sol", "gpt-6.2-sol"),
        ("GPT-6.2-Sol-2026-11-01", "gpt-6.2-sol"),
        ("claude-opus-5-5-20261001", "claude-opus-5-5"),
        ("claude-opus-5-5[1m]", "claude-opus-5-5"),
        ("us.anthropic.claude-sonnet-5-5-v1:0", "claude-sonnet-5-5"),
        ("gpt-6-latest", "gpt-6"),
        ("vertex_ai/claude-opus-5@20261001", "claude-opus-5"),
    ],
)
def test_model_names_normalize_for_price_lookup(raw: str, norm: str) -> None:
    assert normalize_model(raw) == norm


def test_unknown_model_is_unpriced_never_zero() -> None:
    assert BOOK.cost("mystery-model", input_tokens=10, cache_read=0, cache_write=0, cache_write_1h=0, output=1) is None
    assert format_usd(None) == "Unpriced"
    assert BOOK.cost(
        "openai/model-a-latest", input_tokens=1_000_000, cache_read=0, cache_write=0, cache_write_1h=0, output=0
    ) == pytest.approx(2.0)


def test_long_context_tier_and_cache_rates_apply() -> None:
    small = BOOK.cost("model-b", input_tokens=1_000_000, cache_read=0, cache_write=0, cache_write_1h=0, output=0)
    big = BOOK.cost(
        "model-b", input_tokens=1_000_000, cache_read=0, cache_write=0, cache_write_1h=0, output=0, ctx_tier=272_000
    )
    assert (small, big) == (pytest.approx(1.0), pytest.approx(2.0))
    # model-b has no cache rates: reads and writes fall back to the input rate (no discount assumed).
    assert BOOK.cost(
        "model-b", input_tokens=0, cache_read=1_000_000, cache_write=0, cache_write_1h=0, output=0
    ) == pytest.approx(1.0)
    one_hour = PriceBook(
        tables=[(PriceSource("o", "o", None), {"c": {"input": 1, "output": 1, "cache_write": 2, "cache_write_1h": 4}})]
    )
    assert one_hour.cost(
        "c", input_tokens=0, cache_read=0, cache_write=3_000_000, cache_write_1h=1_000_000, output=0
    ) == pytest.approx(2 * 2 + 4)


def _litellm_fixture(n: int = 60) -> bytes:
    body: dict[str, Any] = {"sample_spec": {"input_cost_per_token": 0.0}}
    for i in range(n):
        body[f"filler-{i}"] = {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6, "mode": "chat"}
    body["gpt-y"] = {
        "input_cost_per_token": 2e-06,
        "output_cost_per_token": 1e-05,
        "cache_read_input_token_cost": 1e-07,
        "input_cost_per_token_above_272k_tokens": 4e-06,
        "input_cost_per_token_above_272k_tokens_priority": 9e-06,
    }
    body["azure/gpt-y"] = {"input_cost_per_token": 9e-06, "output_cost_per_token": 9e-05}
    body["chatgpt/gpt-z"] = {"input_cost_per_token": None, "output_cost_per_token": None}
    return json.dumps(body).encode()


PUBLISHED_PRICE_LIST = pricing_mod.LITELLM_PRICES_URL


def price_download(url: str) -> bytes:
    if url != PUBLISHED_PRICE_LIST:
        httpx.Response(404, request=httpx.Request("GET", url)).raise_for_status()
    return _litellm_fixture()


def test_pricebook_priority_override_then_litellm_then_bundled(tmp_path: Path) -> None:
    sd = tmp_path / ".dot_bridge"
    sd.mkdir()
    (sd / "pricing.json").write_text(
        json.dumps({"schema_version": 1, "models": {"gpt-6.2-sol": {"input": 100.0, "output": 100.0}}}),
        encoding="utf-8",
    )
    book = load_pricebook(sd, offline=False, now=NOW, http_get=price_download)
    src, rates = book.lookup("gpt-6.2-sol")
    assert (src.name, rates["input"]) == ("override", 100.0)
    src, rates = book.lookup("openai/gpt-y")
    assert (src.name, rates["input"], rates["tiers"]["272000"]["input"]) == ("litellm", 2.0, 4.0)
    src, _ = book.lookup("claude-opus-5-5")
    assert src.name == "bundled"
    assert book.lookup("gpt-z") is None
    cache = json.loads((sd / "pricing-cache.json").read_text(encoding="utf-8"))
    assert cache["schema_version"] == 1 and cache["kind"] == "dot_bridge.pricing-cache"
    assert "azure/gpt-y" not in cache["models"]


def test_pricing_cache_refreshes_only_when_stale_and_online(tmp_path: Path) -> None:
    sd = tmp_path / ".dot_bridge"
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return price_download(url)

    load_pricebook(sd, offline=False, now=NOW, http_get=fetch)
    load_pricebook(sd, offline=False, now=NOW + dt.timedelta(days=6), http_get=fetch)
    assert len(calls) == 1
    stale = load_pricebook(sd, offline=True, now=NOW + dt.timedelta(days=8), http_get=fetch)
    assert len(calls) == 1
    assert any("older than 7 days" in w for w in stale.warnings)
    load_pricebook(sd, offline=False, now=NOW + dt.timedelta(days=8), http_get=fetch)
    assert len(calls) == 2
    load_pricebook(sd, offline=False, refresh=True, now=NOW + dt.timedelta(days=8), http_get=fetch)
    assert len(calls) == 3
    with pytest.raises(ValidationError):
        load_pricebook(sd, offline=True, refresh=True, now=NOW, http_get=fetch)


def test_failed_refresh_falls_back_and_says_so(tmp_path: Path) -> None:
    def boom(url: str) -> bytes:
        raise OSError("offline")

    book = load_pricebook(tmp_path, offline=False, now=NOW, http_get=boom)
    assert [s.name for s, _ in book.tables] == ["bundled"]
    assert any("pricing refresh failed" in w for w in book.warnings)
    with pytest.raises(BridgeError):
        load_pricebook(tmp_path, offline=False, refresh=True, now=NOW, http_get=boom)


def test_default_fetch_goes_through_httpx(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_get(url: str, **kw: Any) -> httpx.Response:
        seen.append(url)
        return httpx.Response(200, content=price_download(url), request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    models = pricing_mod.fetch_litellm()
    assert seen == [pricing_mod.LITELLM_PRICES_URL]
    assert "gpt-y" in models


def test_a_truncated_price_list_is_refused() -> None:
    with pytest.raises(BridgeError):
        reduce_litellm({"gpt-y": {"input_cost_per_token": 1e-6, "output_cost_per_token": 1e-6}})


@pytest.mark.parametrize(
    "body",
    [
        {"models": {}},
        {"schema_version": 1, "models": {"m": {"input": 1}}},
        {"schema_version": 1, "models": {"m": {"input": -1, "output": 1}}},
        {"schema_version": 1, "models": {"m": {"input": 1, "output": 1, "typo": 2}}},
        {"schema_version": 1, "models": {"m": {"input": 1, "output": 1, "tiers": {"big": {}}}}},
    ],
)
def test_malformed_override_file_fails_loud(tmp_path: Path, body: dict[str, Any]) -> None:
    (tmp_path / "pricing.json").write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_pricebook(tmp_path, offline=True, now=NOW)


def test_bundled_prices_are_a_subset_of_the_reduced_litellm_shape() -> None:
    for name, rates in pricing_mod.BUNDLED_PRICES.items():
        assert normalize_model(name) == name
        assert rates["input"] >= 0 and rates["output"] > 0
        assert set(rates) <= {"input", "cache_read", "cache_write", "cache_write_1h", "output", "tiers"}


# ----------------------------------------------------------------------------- aggregation and tables


def _period_records() -> list[UsageRecord]:
    return [
        make_record("model-a", "2026-11-03T10:00:00Z", inp=1_000, cached=4_000, out=500),
        make_record("model-b", "2026-11-20T10:00:00Z", inp=2_000, out=1_000),
        make_record("model-a", "2026-12-01T00:30:00Z", inp=10, cached=0, cw=100, out=5),
        make_record("mystery", "2026-12-02T00:30:00Z", inp=1_000_000, out=0),
    ]


def test_monthly_aggregation_and_total_row_golden() -> None:
    groups, total, unpriced = aggregate(_period_records(), "month", BOOK, tz=dt.UTC)
    assert [g.key for g in groups] == ["2026-11", "2026-12"]
    assert unpriced == ["mystery"]
    assert total.total == 5_500 + 3_000 + 115 + 1_000_000
    text = render_period(groups, total, "month", Style())
    assert text == (
        "+---------+-----------+-----------+--------+--------------+------------+--------------+------------+\n"
        "| Month   | Models    |     Input | Output | Cache Create | Cache Read | Total Tokens | Cost (USD) |\n"
        "+---------+-----------+-----------+--------+--------------+------------+--------------+------------+\n"
        "| 2026-11 | - model-a |     3,000 |  1,500 |            0 |      4,000 |        8,500 |      $0.01 |\n"
        "|         | - model-b |           |        |              |            |              |            |\n"
        "+---------+-----------+-----------+--------+--------------+------------+--------------+------------+\n"
        "| 2026-12 | - mystery | 1,000,010 |      5 |          100 |          0 |    1,000,115 |    <$0.01+ |\n"
        "|         | - model-a |           |        |              |            |              |            |\n"
        "+---------+-----------+-----------+--------+--------------+------------+--------------+------------+\n"
        "| Total   |           | 1,003,010 |  1,505 |          100 |      4,000 |    1,008,615 |     $0.02+ |\n"
        "+---------+-----------+-----------+--------+--------------+------------+--------------+------------+"
    )


def test_daily_buckets_use_the_local_timezone() -> None:
    plus6 = dt.timezone(dt.timedelta(hours=6))
    groups, _, _ = aggregate(_period_records(), "day", BOOK, tz=plus6)
    assert [g.key for g in groups] == ["2026-11-03", "2026-11-20", "2026-12-01", "2026-12-02"]
    groups_utc, _, _ = aggregate([make_record("model-a", "2026-11-30T20:00:00Z", inp=1)], "day", BOOK, tz=plus6)
    assert groups_utc[0].key == "2026-12-01"


def test_breakdown_by_model_golden_ascii() -> None:
    groups, total, _ = aggregate(_period_records(), "model", BOOK, tz=dt.UTC)
    text = render_breakdown(groups, total, "model", Style())
    assert text == (
        "+---+--------------------------+----------+-----------+--------+\n"
        "| # | Model                    |     Cost |     Share | Tokens |\n"
        "+---+--------------------------+----------+-----------+--------+\n"
        "| 1 | model-a                  |    $0.01 |     60.8% |   5.6K |\n"
        "|   | ###############......... |          |           |        |\n"
        "| 2 | model-b                  |    $0.01 |     39.2% |   3.0K |\n"
        "|   | #########............... |          |           |        |\n"
        "| 3 | mystery                  | Unpriced | 99.1% tok |   1.0M |\n"
        "|   | ######################## |          |           |        |\n"
        "+---+--------------------------+----------+-----------+--------+\n"
        "|   | Total                    |   $0.02+ |    100.0% |   1.0M |\n"
        "+---+--------------------------+----------+-----------+--------+"
    )


def test_breakdown_share_is_cost_share_and_unpriced_shows_token_share() -> None:
    groups, total, _ = aggregate(_period_records(), "model", BOOK, tz=dt.UTC)
    text = render_breakdown(groups, total, "model", Style())
    lines = text.splitlines()
    assert lines[3].split("|")[2].strip() == "model-a"
    assert lines[7].split("|")[3].strip() == "Unpriced"
    assert lines[7].split("|")[4].strip() == "99.1% tok"
    assert lines[-2].split("|")[3].strip() == "$0.02+"
    widths = {len(line) for line in lines}
    assert len(widths) == 1, "every line of a table has the same width"


@pytest.mark.parametrize(
    ("n", "text"),
    [(0, "0"), (999, "999"), (94_700, "94.7K"), (85_200_000, "85.2M"), (69_200_000_000, "69.2B"), (999_950, "1.0M")],
)
def test_humanized_counts(n: int, text: str) -> None:
    assert humanize_count(n) == text


def test_usd_formatting() -> None:
    assert format_usd(22942.857) == "$22,942.86"
    assert format_usd(0.0) == "$0.00"
    assert format_usd(0.001) == "<$0.01"


def test_renderer_ascii_borders_and_bars_on_every_stream() -> None:
    cols = [Column("Name"), Column("N", "right")]
    rows = [["a", "1"], ["bb", "22"]]
    assert render_table(cols, rows, total=["Total", "23"], style=Style()) == (
        "+-------+----+\n"
        "| Name  |  N |\n"
        "+-------+----+\n"
        "| a     |  1 |\n"
        "| bb    | 22 |\n"
        "+-------+----+\n"
        "| Total | 23 |\n"
        "+-------+----+"
    )

    class Cp1252:
        encoding = "cp1252"

        def isatty(self) -> bool:
            return False

    style = Style.for_stream(Cp1252())  # type: ignore[arg-type]
    assert style.color is False and style.width is None
    assert render_table(cols, rows, style=style) == (
        "+------+----+\n| Name |  N |\n+------+----+\n| a    |  1 |\n| bb   | 22 |\n+------+----+"
    )
    assert bar(0.5, 8) == "####...."
    assert bar(0.0, 4) == "...."
    assert bar(0.001, 4) == "#..."


def test_renderer_shrinks_the_flexible_column_to_the_terminal_width() -> None:
    cols = [Column("Model", shrinkable=True), Column("Tokens", "right")]
    text = render_table(cols, [["a-very-long-model-name-indeed", "1"]], style=Style(width=24))
    assert max(len(line) for line in text.splitlines()) <= 24
    assert "~" in text


def test_colour_never_changes_column_widths() -> None:
    cols = [Column("A"), Column("B", "right")]
    plain = render_table(cols, [["x", "1"]], style=Style())
    coloured = render_table(cols, [["x", "1"]], style=Style(color=True))
    import re

    assert re.sub(r"\x1b\[[0-9;]*m", "", coloured) == plain


# ----------------------------------------------------------------------------- command, JSON, redaction


class FakeBackend:
    def __init__(self) -> None:
        self.closed = False

    def get_usage(self) -> dict[str, Any]:
        return {
            "user_id": USER_ID,
            "account_id": ACCOUNT_ID,
            "email": EMAIL,
            "plan_type": "team",
            "rate_limit": {
                "allowed": False,
                "limit_reached": True,
                "primary_window": {"used_percent": 12, "limit_window_seconds": 18000, "reset_after_seconds": 3600},
                "secondary_window": {"used_percent": 100, "limit_window_seconds": 604800, "reset_at": 1797659094},
            },
            "credits": {"has_credits": False, "unlimited": False, "overage_limit_reached": False, "balance": None},
            "rate_limit_reached_type": {"type": "workspace_member_credits_depleted", "details": None},
            "rate_limit_upsell": {"description": f"Ask {EMAIL} for credits"},
            "rate_limit_reset_credits": {"available_count": 0},
        }

    def get_plan_limit_history(self) -> dict[str, Any]:
        return {"history": [{"account_id": ACCOUNT_ID, "note": f"changed by {EMAIL}", "limit": 5}]}

    def get_daily_workspace_user_token_usage_breakdown(self) -> dict[str, Any]:
        return {"data": [{"date": "2026-12-10", "users": [{"email": EMAIL, "user_id": USER_ID, "tokens": 9}]}]}

    def get_rate_limit_reset_credits(self) -> dict[str, Any]:
        return {"available_count": 1, "workspace_id": ACCOUNT_ID}

    def get_daily_token_usage_breakdown(self) -> dict[str, Any]:
        return {
            "units": "percent",
            "group_by": "day",
            "data": [
                {
                    "date": "2026-12-10",
                    "attribution": [{"user_id": USER_ID, "email": EMAIL}],
                    "models": [{"model": "gpt-x", "speed": "standard", "credits": 12.5}],
                }
            ],
        }

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def usage_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    home = tmp_path / ".codex"
    write_rollout(
        home,
        "a",
        rollout(
            meta(),
            ctx("gpt-6.2-sol", "t1"),
            rec("r1", _u(400_000, 300_000, 2_000), "gpt-6.2-sol"),
            ctx("mystery-model", "t2", ts="2026-12-11T09:00:00Z"),
            rec("r2", _u(1_000, 0, 10), "mystery-model", "t2", ts="2026-12-11T09:00:01Z"),
        ),
    )
    return home


def _run(home: Path, argv: list[str], backend: FakeBackend | None = None) -> tuple[int, str]:
    args = _build_parser().parse_args(["--codex-home", str(home), "usage", *argv])
    pctx = resolve_profile(codex_home=args.codex_home)
    out = io.StringIO()
    fb = backend or FakeBackend()
    rc = run_usage(args, pctx, out=out, backend_factory=lambda p, a: fb, now=NOW, tz=dt.UTC, http_get=price_download)
    return rc, out.getvalue()


def test_usage_fixture_refuses_unknown_price_path(usage_home, monkeypatch):
    monkeypatch.setattr(pricing_mod, "LITELLM_PRICES_URL", pricing_mod.LITELLM_PRICES_URL + ".missing")
    with pytest.raises(BridgeError, match="404"):
        _run(usage_home, ["--refresh-pricing", "--json"])


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--json"],
        ["--raw"],
        ["--raw", "--history", "--breakdown", "--credits"],
        ["--json", "--history", "--breakdown", "--credits", "--server"],
        ["--history", "--breakdown", "--credits", "--server", "--by", "day"],
        ["--offline", "--json", "--by", "session"],
    ],
)
def test_usage_output_never_shows_identifiers(usage_home: Path, argv: list[str]) -> None:
    rc, text = _run(usage_home, argv)
    assert rc == 0
    for ident in (EMAIL, ACCOUNT_ID, USER_ID, "sess-1", "@example.com"):
        assert ident not in text


def test_default_view_shows_quota_and_breakdown(usage_home: Path) -> None:
    backend = FakeBackend()
    rc, text = _run(usage_home, ["--no-color"], backend)
    assert rc == 0 and backend.closed
    assert "Codex quota - plan: team - LIMIT REACHED (workspace_member_credits_depleted)" in text
    assert "5-hour" in text and "Weekly" in text and "in 1h 0m" in text
    assert "Breakdown by Model" in text
    assert "gpt-6.2-sol" in text and "Unpriced" in text
    assert "Pricing: LiteLLM price list (cached) 2026-12-14" in text


def test_json_document_schema_is_stable(usage_home: Path) -> None:
    rc, text = _run(usage_home, ["--json", "--offline"])
    assert rc == 0
    doc = json.loads(text)
    assert doc["schema_version"] == USAGE_SCHEMA_VERSION
    assert doc["kind"] == "dot_bridge.usage"
    assert set(doc) == {
        "schema_version",
        "kind",
        "status",
        "views",
        "generated_at",
        "group_by",
        "window",
        "sources",
        "conventions",
        "rows",
        "totals",
        "pricing",
        "quota",
        "warnings",
    }
    assert doc["quota"] is None
    assert set(doc["window"]) == {"since", "until", "timezone"}
    row_keys = {
        "key",
        "label",
        "input",
        "cached_input",
        "cache_write",
        "output",
        "reasoning",
        "total",
        "requests",
        "cost_usd",
        "partial_cost",
        "unpriced_tokens",
        "estimated_tokens",
        "first_ts",
        "last_ts",
        "models",
        "share",
        "share_basis",
    }
    assert all(set(r) == row_keys for r in doc["rows"])
    by_model = {r["key"]: r for r in doc["rows"]}
    assert by_model["mystery-model"]["cost_usd"] is None
    sol = by_model["gpt-6.2-sol"]
    assert (sol["input"], sol["cached_input"], sol["output"]) == (100_000, 300_000, 2_000)
    # 400k-token prompt is above the 272k tier: bundled long-context rates apply.
    assert sol["cost_usd"] == pytest.approx((100_000 * 4.0 + 300_000 * 0.2 + 2_000 * 15.0) / 1e6)
    assert doc["pricing"]["unpriced_models"] == ["mystery-model"]
    assert doc["totals"]["total"] == 402_000 + 1_010


def test_old_flags_attach_redacted_server_data(usage_home: Path) -> None:
    rc, text = _run(usage_home, ["--json", "--history", "--breakdown", "--credits"])
    doc = json.loads(text)
    assert rc == 0
    assert doc["server"]["plan_limit_history"]["history"][0]["limit"] == 5
    assert doc["server"]["reset_credits"]["available_count"] == 1
    assert "users" not in doc["server"]["daily_token_breakdown"]["data"][0]
    rc, raw = _run(usage_home, ["--raw", "--credits"])
    body = json.loads(raw)
    assert body["usage"]["plan_type"] == "team" and body["usage"]["email"] == "<redacted>"


def test_server_flag_renders_daily_percentages_without_attribution(usage_home: Path) -> None:
    rc, text = _run(usage_home, ["--server", "--no-color"])
    assert rc == 0
    assert "Server daily usage from /wham (in percent of the plan limit)" in text
    assert "gpt-x (standard)" in text and "12.50" in text


def test_offline_never_builds_a_backend(usage_home: Path) -> None:
    args = _build_parser().parse_args(["--codex-home", str(usage_home), "usage", "--offline"])

    def no_backend(p: Any, a: Any) -> Any:
        raise AssertionError("offline must not touch the network")

    out = io.StringIO()
    assert (
        run_usage(
            args, resolve_profile(codex_home=args.codex_home), out=out, backend_factory=no_backend, now=NOW, tz=dt.UTC
        )
        == 0
    )
    assert "Breakdown by Model" in out.getvalue()
    with pytest.raises(ValidationError):
        _run(usage_home, ["--offline", "--raw"])


def test_unreachable_server_degrades_to_a_warning(usage_home: Path) -> None:
    class Down(FakeBackend):
        def get_usage(self) -> dict[str, Any]:
            raise BridgeError("network down")

    rc, text = _run(usage_home, ["--no-color"], Down())
    assert rc == 0
    assert "warning: /wham/usage unavailable: BridgeError" in text
    assert "Codex quota" not in text


def test_since_until_and_month_default_window(usage_home: Path) -> None:
    _, text = _run(usage_home, ["--json", "--offline", "--since", "2026-12-11"])
    assert {r["key"] for r in json.loads(text)["rows"]} == {"mystery-model"}
    _, text = _run(usage_home, ["--json", "--offline", "--until", "2026-12-10"])
    assert {r["key"] for r in json.loads(text)["rows"]} == {"gpt-6.2-sol"}
    _, text = _run(usage_home, ["--json", "--offline", "--by", "month"])
    assert json.loads(text)["window"]["since"] is None
    _, text = _run(usage_home, ["--json", "--offline", "--since", "1d"])
    assert json.loads(text)["rows"] == []
    with pytest.raises(ValidationError):
        _run(usage_home, ["--offline", "--since", "2026-12-12", "--until", "2026-12-01"])


def test_include_claude_uses_only_the_given_dirs(usage_home: Path, tmp_path: Path) -> None:
    proj = tmp_path / "cl" / ".claude" / "projects" / "p"
    proj.mkdir(parents=True)
    (proj / "s.jsonl").write_text(_claude("m1", "q1", model="claude-opus-5-5", input_tokens=1_000_000) + "\n")
    _, text = _run(
        usage_home,
        ["--json", "--offline", "--include-claude", "--claude-dir", str(tmp_path / "cl" / ".claude"), "--by", "source"],
    )
    doc = json.loads(text)
    rows = {r["key"]: r for r in doc["rows"]}
    assert rows["claude"]["cost_usd"] == pytest.approx(4.0)
    assert doc["sources"]["claude"]["profiles"] == ["cl"]


def test_redaction_helpers() -> None:
    red = redact_server_payload({"email": EMAIL, "nested": {"workspace_id": "w1", "text": f"x {ACCOUNT_ID} {USER_ID}"}})
    blob = json.dumps(red)
    assert EMAIL not in blob and ACCOUNT_ID not in blob and USER_ID not in blob
    # An opaque identifier matches no value pattern; only the key rule can catch it.
    assert redact_server_payload({"account_id": "opaque987654", "plan_type": "team"}) == {
        "account_id": "<redacted>",
        "plan_type": "team",
    }
    with pytest.raises(BridgeError):
        assert_no_identifiers("plan team acct-xyz-123456", {"acct-xyz-123456"})
    with pytest.raises(BridgeError):
        assert_no_identifiers(f"contact {EMAIL}", set())


def test_cli_usage_offline_json_and_analytics_table(usage_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli_main(["--codex-home", str(usage_home), "usage", "--offline", "--json", "--by", "day"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["group_by"] == "day"

    ledger = AnalyticsLedger(usage_home)
    for wall, status, code in ((100, "completed", None), (300, "completed", None), (900, "failed", "rate_limited")):
        ledger.record_turn(
            profile="p",
            plane="subagent",
            status=status,
            wall_ms=wall,
            error_code=code,
            usage={"input_tokens": 100, "cached_input_tokens": 50, "output_tokens": 5},
        )
    assert cli_main(["--codex-home", str(usage_home), "analytics", "--table", "--no-color"]) == 0
    table = capsys.readouterr().out
    assert "Bridge turns by route" in table
    assert "subagent" in table and "50.0%" in table and "300ms" in table and "900ms" in table
    assert "rate_limited" in table

    # Scripts opt into JSON. Combined and ledger-only counters are both available.
    assert cli_main(["--codex-home", str(usage_home), "stats", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ledger_totals"]["turns"] == 3


def test_u01_duplicate_terminal_counts_once_across_reports(tmp_path):
    profile = resolve_profile(codex_home=tmp_path)
    ledger = AnalyticsLedger(tmp_path)
    counts = _u(100, 80, 10)
    write_rollout(tmp_path, "retry", rollout(meta(provider="dot_bridge"), rec("answer", counts, "model-a")))
    common = dict(profile=profile.name, plane="dot_worker", response_id="answer")
    ledger.record_turn(**common, status="started")
    ledger.record_turn(**common, status="completed", usage=counts, model_calls=1, wall_ms=27, ts="2026-12-10T10:00:02Z")
    with ledger.ledger_path.open("ab") as output:
        output.write(ledger.ledger_path.read_bytes().splitlines(keepends=True)[-1])
    stats = ledger.summarize(group_by="plane")
    reports = [
        collect(profile, sources=sources, all_profiles=False, claude_dirs=None)
        for sources in ({"bridge"}, {"bridge", "codex"})
    ]
    assert [stats["totals"]["total_tokens"], *(sum(r.total for r in report.records) for report in reports)] == [110] * 3
    bucket = stats["groups"]["dot_worker"]
    assert (bucket["turns"], bucket["http_exchanges"], bucket["model_calls"]) == (1, 1, 1)
    assert bucket["latency"]["http"]["samples"] == 1
    assert stats["scope"]["duplicate_terminals"] == 1
    assert reports[1].sources["bridge"]["duplicates_dropped"] == 1
    assert all(report.sources["bridge"]["scope"][0]["duplicate_terminals"] == 1 for report in reports)


def test_u01_scope_kind_and_distinct_calls(tmp_path):
    ledger = AnalyticsLedger(tmp_path)

    def record(status="completed", profile="one", **fields):
        ledger.record_turn(profile=profile, plane="dot_worker", status=status, usage=_u(100, 80, 10), **fields)

    record("started", submission_id="same")
    record(response_id="same")
    record(response_id="same", profile="two")
    record(response_id="retry")
    record()
    record()
    assert len(ledger.read_records()) == 6
    record(submission_id="same")
    record(submission_id="same")
    record(submission_id="second")
    stats = ledger.summarize()["totals"]
    assert stats["turns"] == 7
    assert stats["http_exchanges"] == 3
    assert stats["total_tokens"] == 770


def test_u01_conflict_is_visible_and_counts_once(tmp_path):
    profile = resolve_profile(codex_home=tmp_path)
    ledger = AnalyticsLedger(tmp_path)
    for n in (100, 200):
        ledger.record_turn(
            profile=profile.name, plane="dot_worker", status="completed", response_id="collision", usage=_u(n, 80, 10)
        )
    summary = ledger.summarize()
    assert summary["totals"]["total_tokens"] == 110
    assert summary["scope"]["conflicting_terminals"] == 1
    report = collect(profile, sources={"bridge"}, all_profiles=False, claude_dirs=None)
    assert any("conflict" in warning.lower() for warning in report.warnings)
    assert sum(r.total for r in report.records) == 110


def test_u01_partial_cache_input_coverage(tmp_path):
    profile = resolve_profile(codex_home=tmp_path)
    ledger = AnalyticsLedger(tmp_path)
    ledger.record_turn(
        profile=profile.name,
        plane="dot_worker",
        status="completed",
        usage={**_u(300, 80, 30), "cache_input_tokens": 100, "model_calls": 3, "usage_partial": True},
    )
    result = collect(profile, sources={"bridge"}, all_profiles=False, claude_dirs=None)
    stats = ledger.summarize()["totals"]
    assert (stats["measured_input_tokens"], stats["cache_hit_rate_pct"]) == (100, 80)
    assert result.sources["bridge"]["activity"]["cache_hit_rate_pct"] == 80
    assert aggregate(result.records, "model", BOOK, tz=dt.UTC)[1].measured_input == 100


@pytest.mark.parametrize(
    ("rollout_model", "old_input", "raw_input", "cached", "expected"),
    [
        ("unpriced-alias", 100, 100, 0, 0.00014),
        ("model-b", 100, 300000, 290000, 0.60008),
        ("model-b", 300000, 100, 0, 0.00014),
    ],
)
def test_u02_join_prices_effective_model_and_raw_input(tmp_path, rollout_model, old_input, raw_input, cached, expected):
    profile = resolve_profile(codex_home=tmp_path)
    ledger = AnalyticsLedger(tmp_path)
    write_rollout(
        tmp_path, "cost", rollout(meta(provider="dot_bridge"), rec("answer", _u(old_input, 0, 10), rollout_model))
    )
    ledger.record_turn(
        profile=profile.name,
        plane="dot_worker",
        status="completed",
        model="model-b",
        response_id="answer",
        model_calls=1,
        usage=_u(raw_input, cached, 10),
    )
    prices = []
    for sources in ({"bridge"}, {"codex", "bridge"}):
        report = collect(profile, sources=sources, all_profiles=False, claude_dirs=None)
        groups, total, _ = aggregate(report.records, "model", BOOK, tz=dt.UTC)
        prices.append(total.cost_or_none)
        assert total.total == raw_input + 10
        assert groups[0].key == "model-b"
    assert prices == pytest.approx([expected, expected])


def test_u02_missing_ledger_metadata_retains_rollout_attribution(tmp_path):
    profile = resolve_profile(codex_home=tmp_path)
    write_rollout(tmp_path, "cost", rollout(meta(provider="dot_bridge"), rec("answer", _u(300000, 0, 10), "model-b")))
    ledger = AnalyticsLedger(tmp_path)
    ledger.record_turn(
        profile=profile.name,
        plane="dot_worker",
        status="completed",
        response_id="answer",
        usage={"input_tokens": None, "output_tokens": 12},
    )
    report = collect(profile, sources={"codex", "bridge"}, all_profiles=False, claude_dirs=None)
    (record,) = report.records
    assert record.model == "model-b" and record.ctx_tier >= 272000
    assert record.session_key and record.turn_key
    assert record.source == "codex" and record.route == "dot_worker"


def test_gateway_client_hours_use_retained_finished_requests(usage_home):
    log = usage_home / ".dot_bridge" / "gateway-access.jsonl"
    log.parent.mkdir(exist_ok=True)
    first = dict(
        ts="2026-12-11T09:00:01Z",
        method="POST",
        path="/v1/responses",
        status=200,
        client="alpha",
        input_tokens=7,
        output_tokens=2,
    )
    log.with_suffix(".jsonl.previous").write_text(json.dumps(first) + "\n")
    rows = [
        dict(first, ts="2026-12-11T08:59:59Z"),
        dict(first, ts="2026-12-11T11:00:00Z"),
        dict(first, client="beta", ts="2026-12-11T10:59:59Z"),
        {k: v for k, v in first.items() if k != "client"},
        dict(ts=first["ts"], client="alpha", event="limit_wait"),
        dict(ts=first["ts"], client="alpha", status=200, method="POST", path=first["path"], total_tokens=13),
        dict(ts=first["ts"], method="POST", path=first["path"], status=429, client="alpha"),
    ]
    log.write_text("partial row\n" + "\n".join(map(json.dumps, rows)))
    args = ["--by", "client", "--offline", "--since", "2026-12-11T09:00Z", "--until", "2026-12-11T11:00Z"]
    _, doc = _run(usage_home, [*args, "--json"])
    assert json.loads(doc)["gateway_client_hours"] == [
        dict(
            hour="2026-12-11T09:00:00Z",
            client="alpha",
            requests=3,
            refused=1,
            measured_requests=2,
            input_tokens=7,
            output_tokens=2,
            total_tokens=22,
        ),
        dict(
            hour="2026-12-11T10:00:00Z",
            client="beta",
            requests=1,
            refused=0,
            measured_requests=1,
            input_tokens=7,
            output_tokens=2,
            total_tokens=9,
        ),
    ]
    _, table = _run(usage_home, args)
    assert "Gateway requests" in table and "alpha" in table and "beta" in table


def test_finished_gateway_request_records_authenticated_client_and_measured_usage(tmp_path):
    from provider_harness import Harness, TOKEN
    from test_worker_plane import notif, done
    from dot_bridge.gateway_share import Shares
    from dot_bridge.http_server import load_token_file

    file = tmp_path / "first.token"
    file.write_text(TOKEN)
    h = Harness(tmp_path, principals=load_token_file(file))
    h.asb.script = lambda t, u, _: [
        notif(
            "threadTokenUsageUpdated", threadId=t, turnId=u, tokenUsage={"last": {"inputTokens": 19, "outputTokens": 5}}
        ),
        done(t, u),
    ]
    try:
        body = dict(model="gpt-6.3-astra", input="work")
        assert h.post("/v1/responses", body, {"thread-id": "first", "User-Agent": "spoofed"}).status_code == 200
        Shares(h.home).set("client", "first", 0, None)
        assert h.post("/v1/responses", body, {"thread-id": "second"}).status_code == 429
        success, refused = h.log(2)
        assert (success["client"], refused["client"]) == ("first", "first")
        assert (success["input_tokens"], success["output_tokens"], success["total_tokens"]) == (19, 5, 24)
        assert "input_tokens" not in refused
        assert TOKEN not in h.log_path.read_text()
    finally:
        h.stop()


def test_client_filename_equal_to_a_bearer_is_never_logged(tmp_path):
    from provider_harness import Harness, TOKEN
    from dot_bridge.http_server import load_token_file

    file = tmp_path / (TOKEN + ".token")
    file.write_text(TOKEN)
    h = Harness(tmp_path, principals=load_token_file(file))
    try:
        refusal = h.post("/v1/responses", {"input": []})
        assert refusal.status_code >= 400
        assert "client" not in h.log(1)[0]
        assert TOKEN not in h.log_path.read_text()
    finally:
        h.stop()


def test_mcp_client_hours_follow_authentication_on_a_kept_connection(tmp_path):
    from threading import Thread
    from unittest.mock import Mock
    import httpx
    from dot_bridge import http_server
    from dot_bridge.mcp_stdio import McpDispatcher

    tokens = []
    for name in ("first", "second"):
        token = tmp_path / f"{name}.token"
        token.write_text("synthetic-" + name)
        tokens.extend(http_server.load_token_file(token))
    bundle = Mock()
    bundle.ledger.summarize.side_effect = lambda **kw: {}
    dispatcher = McpDispatcher(resolve_profile(codex_home=tmp_path), client_factory=lambda _: bundle, tool_set="full")
    path = tmp_path / ".dot_bridge" / "gateway-access.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        "".join(
            json.dumps(dict(ts="2026-12-10T12:00:00Z", client=name, method="POST", path="/v1/responses", status=200))
            + "\n"
            for name in ("first", "second")
        )
    )
    cfg = http_server.HttpGatewayConfig(port=0, principals=tuple(tokens))
    message = dict(
        id=1,
        jsonrpc="2.0",
        method="tools/call",
        params=dict(name="dot_analytics", arguments=dict(group_by="client", since="2026-12-09")),
    )
    try:
        tools = dispatcher.handle_message({"id": 2, "method": "tools/list"})["result"]["tools"]
        spec = next(entry for entry in tools if entry["name"] == "dot_analytics")
        assert "client" in spec["inputSchema"]["properties"]["group_by"]["enum"]

        def names(response):
            return {r["client"] for r in response["result"]["structuredContent"]["gateway_client_hours"]}

        assert names(dispatcher.handle_message(message)) == {"first", "second"}
        with http_server.create_http_server(dispatcher, cfg) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
                    for label in ("first", "second", "first"):
                        response = client.post(
                            "/mcp", json=message, headers={"Authorization": "Bearer synthetic-" + label}
                        )
                        assert response.status_code == 200
                        assert names(response.json()) == {label}
            finally:
                server.shutdown()
                thread.join()
    finally:
        dispatcher.close()


def test_remote_client_hours_use_the_ledger_date_boundary(tmp_path, monkeypatch):
    import time
    from dot_bridge.gateway_share import request_client
    from dot_bridge.usage_report import reported_gateway_client_hours

    if not hasattr(time, "tzset"):
        pytest.skip("requires a process-local timezone change")
    path = tmp_path / ".dot_bridge" / "gateway-access.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps(dict(ts="2026-12-11T01:00:00Z", client="batch-1", status=200)) + "\n")
    previous = request_client.set("batch-1")
    try:
        with monkeypatch.context() as context:
            context.setenv("TZ", "EST5")
            time.tzset()
            rows = reported_gateway_client_hours(tmp_path, "2026-12-11", http=True)
            assert [row["hour"] for row in rows] == ["2026-12-11T01:00:00Z"]
    finally:
        request_client.reset(previous)
        time.tzset()


def test_failed_project_stream_counts_measured_usage(tmp_path):
    from unittest.mock import Mock
    from provider_harness import Harness, TOKEN
    from dot_bridge.asb import AsbTurnResult
    from dot_bridge.http_server import load_token_file
    from dot_bridge.sessions import ProjectSessionManager
    from dot_bridge.usage_report import gateway_client_hours

    token = tmp_path / "batch.token"
    token.write_text(TOKEN)
    model = "gpt-6.3-astra"
    log = tmp_path / ".dot_bridge/gateway-access.jsonl"
    log.parent.mkdir()
    h = Harness(
        tmp_path, principals=load_token_file(token), log_file=log, force_plane="subagent", allow_codex_credits=True
    )
    try:
        h.bundle.backend.auth.codex_home = h.home
        rpc, resolver = Mock(), Mock()
        resolver.get_catalog.return_value = [dict(id=model, supported_efforts=["high"], max_context_window=872000)]
        resolver.resolve.side_effect = lambda model, effort, context_window: (model, effort, context_window)
        rpc.run_turn.return_value = AsbTurnResult(
            "session", "turn", "", "failed", model=model, usage=dict(input_tokens=9, output_tokens=2)
        )
        sessions = ProjectSessionManager(h.bundle.backend, rpc, model_resolver=resolver, allow_codex_credits=True)
        h.bundle.sessions = sessions
        reply = h.post("/v1/responses", dict(input="work", project_id="job", model=model, stream=True))
        assert "response.failed" in reply.text
        assert sessions.ledger.summarize()["totals"]["total_tokens"] == 11
        h.log_path = log
        assert h.log(1)[0]["client"] == "batch"
        [row] = gateway_client_hours([tmp_path], None)
        assert (row["requests"], row["measured_requests"], row["total_tokens"]) == (1, 1, 11)
    finally:
        h.stop()


@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": 7},
        {"completion_tokens": 3},
        {"input_tokens": None, "prompt_tokens": 5, "completion_tokens": 2},
    ],
)
def test_access_counters_match_partial_ledger_evidence(tmp_path, usage):
    from dot_bridge.usage_sources import gateway_token_counts

    ledger = AnalyticsLedger(tmp_path)
    record = ledger.record_turn(profile="fixture", plane="subagent", status="completed", usage=usage)
    counts = gateway_token_counts(usage)
    assert bool(counts) == record["usage_known"]
    assert counts.get("total_tokens") == record["total_tokens"]


def test_unknown_usage_is_not_a_measured_zero():
    from dot_bridge.usage_sources import gateway_token_counts

    zeros = dict(input_tokens=0, output_tokens=0, total_tokens=0)
    assert gateway_token_counts(zeros) == zeros
    assert gateway_token_counts(dict(zeros, usage_unknown=True)) == {}


def test_hedged_stream_keeps_usage_before_first_text(tmp_path, monkeypatch):
    from provider_harness import Harness, TOKEN, sse_events
    from test_worker_plane import done, notif
    from dot_bridge import hedge
    from dot_bridge.http_server import load_token_file

    token = tmp_path / "batch.token"
    token.write_text(TOKEN)
    h = Harness(tmp_path, principals=load_token_file(token), hedge_first_output=1)
    monkeypatch.setattr(hedge, "degraded", lambda *_: True)
    h.asb.script = lambda t, u, _: [
        notif(
            "threadTokenUsageUpdated", threadId=t, turnId=u, tokenUsage={"last": {"inputTokens": 12, "outputTokens": 1}}
        ),
        notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="done"),
        done(t, u),
    ]
    try:
        reply = h.post("/v1/responses", dict(model="gpt-6.3-astra", input="work", stream=True), {"thread-id": "work"})
        assert reply.status_code == 200, reply.text
        events = sse_events(reply.text)
        assert events[-1]["type"] == "response.completed"
        assert any(
            event["type"] == "response.in_progress" and (event["response"].get("usage") or {}).get("total_tokens") == 13
            for event in events
        )
        assert h.log(1)[0]["total_tokens"] == 13
    finally:
        h.stop()
