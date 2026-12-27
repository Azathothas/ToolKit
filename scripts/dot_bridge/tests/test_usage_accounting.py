# SPDX-License-Identifier: 0BSD
"""Response metering and isolation at the public gateway and ledger boundaries."""

import json
import os

import pytest
from provider_harness import Harness, fixture, sse_events
from test_provider_bridge import codex_turn_script, completed, follow_up
from test_worker_plane import notif

from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.asb import TurnUsage
from dot_bridge.errors import BridgeError
from dot_bridge.responses import ResponseHistory, Turn
from dot_bridge.worker_plane import map_tools, tools_fingerprint


def test_wire_usage_keeps_required_counts_and_omits_unknown_details():
    from dot_bridge.anthropic import _usage
    from dot_bridge.provider_bridge import responses_usage

    missing = dict(input_tokens=None, output_tokens=None, cached_input_tokens=None, reasoning_tokens=None)
    assert responses_usage(missing) == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    assert _usage(missing, 7, 3) == {"input_tokens": 7, "output_tokens": 3, "estimated": True}

    measured = dict.fromkeys(missing, 0)
    assert responses_usage(measured) == {
        "input_tokens": 0,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 0,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 0,
    }
    assert _usage(measured, 7, 3) == {"input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0}


def test_cumulative_replay_unknown_base_and_reset():
    meter = TurnUsage({})

    def event(n):
        return {"tokenUsage": {"total": {"inputTokens": n}}}

    assert meter.update(event(1000))["input_tokens"] == 1000
    assert not meter.update(event(1000))
    assert meter.update(event(2200))["input_tokens"] == 1200
    assert not meter.update(event(1000), replay=True)
    assert meter.report()["input_tokens"] == 2200
    assert not meter.update(event(50))
    assert meter.update(event(60))["input_tokens"] == 10
    resumed = TurnUsage()
    assert not resumed.update(event(8000))
    assert resumed.update(event(8120))["input_tokens"] == 120
    assert resumed.report()["usage_partial"]
    signal = {"eventId": "one", "tokenUsage": {"last": {"inputTokens": 50}}}
    assert resumed.update(signal)
    assert not resumed.update(signal)
    assert resumed.update({**signal, "eventId": "two"})
    assert resumed.report()["input_tokens"] == 220


def test_exchange_sums_signals_once_and_ignores_stale_terminal(tmp_path):
    h = Harness(tmp_path)
    try:
        ledger = h.bundle.ledger = AnalyticsLedger(h.home)
        codex_turn_script(h.asb)
        original = h.asb.script

        def events(thread, turn, text):
            signals = [
                notif(
                    "threadTokenUsageUpdated",
                    threadId=thread,
                    turnId=turn,
                    tokenUsage={"last": {"inputTokens": n}, "durationMs": 20},
                )
                for n in (1000, 1200)
            ]
            return signals + original(thread, turn, text)

        h.asb.script = events
        finish = h.asb.on_tool
        h.asb.on_tool = lambda *args: finish(*args)[1:]
        cap = fixture("codex_turn_request.json")
        reply = h.post("/v1/responses", cap["body"], cap["headers"])
        progress = [e["response"].get("usage") for e in sse_events(reply.text) if e["type"] == "response.in_progress"]
        assert [u["input_tokens"] for u in progress if u] == [1000, 2200]
        first = completed(reply)
        assert first["usage"]["input_tokens"] == 2200
        body = follow_up(cap["body"], first["output"][-1], "done")
        completed(h.post("/v1/responses", body, cap["headers"]))
        records = ledger.read_records()
        assert len(records) == 2
        assert records[-1]["total_tokens"] is None
        assert first["id"] not in ledger.ledger_path.read_text()
        bucket = ledger.summarize()["totals"]
        assert bucket["total_tokens"] == 2200
        assert bucket["statuses"] == {"tool_pause": 1, "completed": 1}
        assert (bucket["turns"], bucket["http_exchanges"], bucket["model_calls"]) == (1, 2, 2)
        assert bucket["latency"]["model"]["samples"] == 2
        assert bucket["latency"]["turn"]["samples"] == 1
    finally:
        h.stop()


def test_orphan_start_refusal_limits_and_estimate(tmp_path):
    ledger = AnalyticsLedger(tmp_path)

    def record(status, **fields):
        ledger.record_turn(profile="local", plane="room", status=status, **fields)

    record("started", response_id="orphan")
    record("refused")
    record("cancelled")
    record("interrupted")
    record("completed", estimated_tokens=True, usage={"input_tokens": 8})
    totals = ledger.summarize()["totals"]
    assert totals["turns"] == 3 and totals["refused"] == 1
    assert totals["statuses"]["started"] == 1
    assert totals["cache_hit_rate_pct"] is None and totals["cached_input_tokens"] is None
    scope = {}
    assert len(ledger.read_records(scope=scope, max_records=2)) == 2 and scope["truncated_rows"]
    ledger.read_records(scope=scope, max_bytes=100)
    assert scope["truncated_bytes"]


def test_room_estimate_header_when_delegate_supplies_usage(tmp_path):
    h = Harness(tmp_path, force_plane="room")
    try:
        h.bundle.delegates.delegate.return_value = {
            "status": "completed",
            "dot": "Dot",
            "text": "answer",
            "usage": {"input_tokens": 3, "output_tokens": 2},
        }
        r = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hello"})
        assert r.headers["x-dot-bridge-usage"] == "estimated"
        assert r.json()["usage"]["estimated"]
        assert "input_tokens_details" not in r.json()["usage"]
    finally:
        h.stop()


def test_explicit_continuation_survives_restart_only_in_its_assignment(tmp_path):
    h = Harness(tmp_path)
    try:
        body = {"model": "gpt-6.2-sol", "input": "one"}
        headers = {"thread-id": "same"}
        previous = h.post("/v1/responses", body, headers).json()["id"]
        h.restart()
        more = {**body, "previous_response_id": previous, "input": "two"}
        assert h.post("/v1/responses", more, {"thread-id": "other"}).status_code == 400
        other = {**headers, "x-codex-turn-metadata": json.dumps({"agent_name": "other"})}
        assert h.post("/v1/responses", more, other).status_code == 400
        assert h.post("/v1/responses", more, headers).status_code == 200
        assert len(h.asb.forks) == 1
        for text in ("one", "one"):
            h.post("/v1/responses", {**body, "input": text, "prompt_cache_key": "shared"})
        assert len(h.asb.forks) == 3
    finally:
        h.stop()


def test_stable_prefix_and_stale_nonce():
    tools = [
        dict(type="function", name=n, description="x" * size, parameters={"type": "object", "properties": {}})
        for n, size in [("beta", 4888), ("alpha", 4887)]
    ]

    def prepare(t):
        return Turn.prepare({"input": "hello", "tools": t}, ResponseHistory(), ("a", "b"), {})

    a, b = prepare(tools), prepare(tools[::-1])
    assert a.request != b.request
    assert a.prompt.replace(a.request, "") == b.prompt.replace(b.request, "")
    nested = [dict(type="namespace", name="actions", tools=tools)]
    reversed_nested = [dict(type="namespace", name="actions", tools=tools[::-1])]
    assert map_tools(nested)[0] == map_tools(reversed_nested)[0]
    schema = {"properties": {"z": {}, "a": {}}, "required": ["z", "a"]}
    prompt = prepare([{**tools[0], "parameters": schema}]).prompt
    declaration = json.loads(prompt.splitlines()[-1])["tools"]["beta"]["parameters"]
    assert list(declaration["properties"]) == declaration["required"] == ["z", "a"]
    assert len(os.path.commonprefix([a.prompt, b.prompt])) > 11000
    assert tools_fingerprint(map_tools(tools)[0], "policy") == tools_fingerprint(map_tools(tools[::-1])[0], "policy")
    with pytest.raises(BridgeError):
        a.output(json.dumps({"request": b.request, "tool": "alpha", "arguments": {}}), "item")


def test_replay_keeps_new_signals_and_identical_independent_calls():
    meter = TurnUsage()
    a = {"last": {"inputTokens": 11}}
    b = {"last": {"inputTokens": 12}}
    meter.update(a)
    meter.update(b)
    meter.begin_replay()
    assert not meter.update(a)
    assert not meter.update(b)
    assert meter.update(b)
    assert meter.report()["input_tokens"] == 35


def test_missing_quota_is_unknown_and_private_fields_stay_local(tmp_path):
    from unittest.mock import Mock

    from dot_bridge.analytics import QuotaInspector

    backend, asb = Mock(), Mock()
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    backend.get_usage.return_value = {"unknown": "sensitive", "rate_limit": {"allowed": None}}
    backend.get_rate_limit_reset_credits.return_value = {"available_count": 0, "account": "sensitive"}
    asb.read_account_rate_limits.return_value = {"rateLimits": {"primary": {"private": "sensitive"}}}
    snap = QuotaInspector(backend, asb, AnalyticsLedger(tmp_path)).snapshot()
    assert snap["preflight"]["allowed"] is None and snap["preflight"]["limit_reached"] is None
    assert snap["reset_credits"] == {"available_count": 0}
    assert "sensitive" not in json.dumps(snap)


def test_new_fork_rejects_even_one_previous_assignment(tmp_path):
    from test_worker_plane import FakeAsb, FakeBackend, make_pool

    asb = FakeAsb()
    asb.turns["fork-1"] = 1
    pool = make_pool(tmp_path, FakeBackend(), asb)
    try:
        session = pool.acquire(
            "first", model="m", effort=None, context_window=None, tools=[], developer_instructions=None
        )
        assert asb.archived == ["fork-1"] and session.thread_id == "fork-2"
        with pytest.raises(BridgeError):
            pool.acquire(
                "second",
                model="m",
                effort=None,
                context_window=None,
                tools=[],
                developer_instructions=None,
                binding=session.binding(),
            )
    finally:
        pool.close()


def test_previous_response_cannot_cross_principals(tmp_path):
    from types import SimpleNamespace

    from dot_bridge.provider_bridge import BindingStore, RequestDefaults, WorkerBridge, parse_request

    bridge = WorkerBridge(lambda *_: None, janitor=False)
    st = SimpleNamespace(store=BindingStore(tmp_path))
    request = parse_request({"input": "hello"}, {"thread-id": "shared"}, wire="responses", defaults=RequestDefaults())
    binding, _ = bridge._resolve_binding(st, request, "owner-a", [])
    binding.last_response_id = "prior"
    st.store.note_response("prior", binding)
    request.previous_response_id = "prior"
    with pytest.raises(BridgeError):
        bridge._resolve_binding(st, request, "owner-b", [])
    assert bridge._resolve_binding(st, request, "owner-a", [])[0] is binding


def test_response_scope_owner_profile_and_evicted_index(tmp_path, monkeypatch):
    from dataclasses import replace

    from dot_bridge import provider_bridge

    h = Harness(tmp_path)
    try:
        monkeypatch.setattr(provider_bridge, "MAX_RESPONSE_ROWS", 0)
        body = {"model": "gpt-6.2-sol", "input": "one"}
        headers = {"thread-id": "t"}
        previous = h.post("/v1/responses", body, headers).json()["id"]
        more = {**body, "previous_response_id": previous, "input": "two"}
        original = h.dispatcher.profile_ctx
        h.dispatcher.profile_ctx = replace(original, name="another")
        assert h.post("/v1/responses", more, headers).status_code == 400
        h.dispatcher.profile_ctx = original
        assert h.post("/v1/responses", more, headers).status_code == 200
        assert len(h.asb.forks) == 1
    finally:
        h.stop()


def test_cumulative_replay_and_clean_base(tmp_path):
    from test_worker_plane import FakeAsb, FakeBackend, done, make_pool

    asb = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), asb)

    def script(thread, turn, text):
        return [
            notif("threadTokenUsageUpdated", threadId=thread, turnId=turn, tokenUsage={"total": {"inputTokens": n}})
            for n in ([1000, 2200] if text == "first" else [2200, 2600])
        ] + [done(thread, turn)]

    asb.script = script
    try:
        session = pool.acquire(
            "one", model="m", effort=None, context_window=None, tools=[], developer_instructions=None
        )
        for text, expected in [("first", 2200), ("second", 400)]:
            handle = session.start_turn(text, model="m", effort=None)
            handle.wait(5)
            assert session.confirmed["context"]["cumulative"]["input_tokens"] == expected
    finally:
        pool.close()
    meter = TurnUsage({})
    for _ in range(2):
        meter.begin_replay()
        for n in [1000, 2200]:
            meter.update({"total": {"inputTokens": n}})
    assert meter.report()["input_tokens"] == 2200


@pytest.mark.parametrize(
    "asb_row,wham_row",
    [
        ({}, {"hidden": True}),
        ({"hidden": True}, {"visibility": "list"}),
        ({"visibility": "hide"}, {"visibility": "list"}),
        ({"visibility": "list"}, {"hidden": True}),
        ({"hidden": True}, {}),
    ],
)
def test_u03_hidden_models_remain_restricted(tmp_path, asb_row, wham_row):
    from unittest.mock import Mock

    from dot_bridge.analytics import ModelCapabilityResolver, discover_unified_models
    from dot_bridge.arguments import codex_settings
    from dot_bridge.asb import DEFAULT_ASB_MODEL
    from dot_bridge.model_aliases import project_aliases

    backend, asb = Mock(), Mock()
    backend.get_wham_models.return_value = {"models": [dict(slug=DEFAULT_ASB_MODEL, **wham_row)] if wham_row else []}
    asb.list_models.return_value = {
        "data": {"values": [{"id": "public"}] + ([dict(id=DEFAULT_ASB_MODEL, **asb_row)] if asb_row else [])}
    }
    config = tmp_path / ".dot_bridge" / "model-aliases.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"private-alias": DEFAULT_ASB_MODEL}))
    visible = discover_unified_models(backend, asb)
    assert [r["id"] for r in visible["models"]] == ["public"]
    full = discover_unified_models(backend, asb, include_hidden=True)["models"]
    private = next(r for r in full if r["id"] == DEFAULT_ASB_MODEL)
    assert private["hidden"] and private["visibility"] == "hide"
    assert "private-alias" not in {r["id"] for r in project_aliases(tmp_path, full, key="id")[0]}
    resolver = ModelCapabilityResolver(backend, asb)
    assert resolver.resolve()[0] == "public"
    for name in ("private-alias", DEFAULT_ASB_MODEL):
        with pytest.raises(BridgeError):
            codex_settings(resolver, {"model": name, "name": "worker"}, tmp_path)


@pytest.mark.parametrize("hidden", [{"hidden": True}, {"visibility": "hide"}])
def test_u03_dot_admission_checks_direct_and_aliased_hidden_models(tmp_path, hidden):
    from dot_bridge.dots_workers import validate_dots

    config = tmp_path / ".dot_bridge" / "model-aliases.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"private-alias": "private"}))
    rows = [{"slug": "public"}, dict(slug="private", **hidden)]
    for name in ("private-alias", "private"):
        with pytest.raises(BridgeError):
            validate_dots({"model": name, "name": "worker"}, tmp_path, lambda: rows)
    assert validate_dots({"model": "public", "name": "worker"}, tmp_path, lambda: rows)[0] == "public"


def test_u03_raw_asb_listing_respects_both_visibility_flags():
    from dot_bridge.asb import extract_models_from_response

    rows = [{"id": "public"}, {"id": "other", "visibility": "hide"}, {"id": "private", "hidden": True}]
    payload = {"data": {"values": rows}}
    assert extract_models_from_response(payload) == rows[:1]
    assert extract_models_from_response(payload, include_hidden=True) == rows


def test_u03_inspection_cannot_enable_cached_hidden_model(tmp_path):
    from dot_bridge.catalog import ModelCatalog
    from dot_bridge.dots_workers import validate_dots

    raw = [{"slug": "public"}, {"slug": "private", "visibility": "hide"}]
    inspection = ModelCatalog.advertise(raw, plane="worker", expose_hidden=True)
    assert inspection[1]["visibility"] == "list"
    cached = json.loads(json.dumps(inspection))
    with pytest.raises(BridgeError):
        validate_dots({"model": "private", "name": "worker"}, tmp_path, lambda: cached)
    assert ModelCatalog.advertise(cached, plane="worker")[1]["visibility"] == "hide"
    assert raw[1] == {"slug": "private", "visibility": "hide"}


def test_u03_catalog_source_outcomes_and_safe_warnings():
    from unittest.mock import Mock

    from dot_bridge.analytics import discover_unified_models
    from dot_bridge.errors import BackendError

    backend, asb = Mock(), Mock()
    backend.get_wham_models.side_effect = BackendError("private contact detail", status_code=403)
    asb.list_models.return_value = {"data": {"values": []}}
    result = discover_unified_models(backend, asb)
    assert "private contact detail" not in json.dumps(result)
    assert result["sources"]["asb"] == {"ok": True, "count": 0}
    failed = result["sources"]["wham"]
    assert not failed["ok"] and failed["code"] == "backend_error" and failed["status_code"] == 403
    asb.list_models.side_effect = BridgeError("private contact detail")
    result = discover_unified_models(backend, asb)
    assert not any(r["ok"] for r in result["sources"].values())
    assert "private contact detail" not in json.dumps(result)


@pytest.mark.parametrize("projected", [False, True])
def test_u03_worker_capabilities_omit_restricted_catalog_rows(tmp_path, projected):
    from test_fix_f import server, tool
    from test_qa_blind_fixes import make_bundle, write_catalog
    from test_worker_plane import FakeAsb

    from dot_bridge.catalog import ModelCatalog

    rows = [{"slug": "public"}, {"slug": "private", "hidden": True}, {"slug": "other", "visibility": "hide"}]
    if projected:
        rows = ModelCatalog.advertise(rows, plane="worker", expose_hidden=True, cloud_aliases=True)
    dispatcher = server(tmp_path, make_bundle(FakeAsb()))
    try:
        write_catalog(tmp_path / "home", rows)
        result = tool(dispatcher, "capabilities")["structuredContent"]
        assert [row["model"] for row in result["models"]] == ["public"]
    finally:
        dispatcher.close()


def test_u03_unknown_model_choices_exclude_hidden_targets(tmp_path):
    from unittest.mock import Mock

    from dot_bridge.analytics import ModelCapabilityResolver
    from dot_bridge.arguments import codex_settings

    backend, asb = Mock(), Mock()
    asb.list_models.return_value = {"models": [], "raw": {"models": [{"id": "private", "hidden": True}]}}
    backend.get_wham_models.return_value = {"models": [{"slug": "public"}, {"slug": "private"}]}
    resolver = ModelCapabilityResolver(backend, asb)
    with pytest.raises(BridgeError) as caught:
        codex_settings(resolver, {"model": "missing", "name": "worker"}, tmp_path)
    assert "public" in str(caught.value)
    assert "private" not in str(caught.value)


def test_u03_403_classification_survives_partial_discovery():
    from unittest.mock import Mock

    from dot_bridge.analytics import discover_unified_models
    from dot_bridge.errors import UpstreamForbidden

    backend, asb = Mock(), Mock()
    backend.get_wham_models.return_value = {"models": [{"slug": "public"}]}
    asb.list_models.side_effect = UpstreamForbidden("edge_blocked")
    result = discover_unified_models(backend, asb)
    assert result["sources"]["asb"]["code"] == "edge_blocked"
    assert result["sources"]["asb"]["status_code"] == 403
    assert [m["id"] for m in result["models"]] == ["public"]


def test_unfinished_tool_pause_contributes_a_labelled_estimate(tmp_path, monkeypatch):
    from dot_bridge import dot_limits
    from dot_bridge.cli import _worker_estimate_text
    from dot_bridge.usage_report import render_analytics
    from dot_bridge.usage_table import Style

    h = Harness(tmp_path)
    try:
        ledger = h.bundle.ledger = AnalyticsLedger(h.home)
        codex_turn_script(h.asb)
        cap = fixture("codex_turn_request.json")
        completed(h.post("/v1/responses", cap["body"], cap["headers"]))
        h.log(1)
        h.stop()
        (row,) = ledger.read_records()
        assert row["estimated_tokens"] and row["total_tokens"] > 0
        usage = dot_limits.worker_estimate(h.home)
        assert usage["tokens"] == usage["estimated_tokens"] == row["total_tokens"]
        for threshold in (80, 95):
            monkeypatch.setattr(dot_limits, "FALLBACK_TOKENS", row["total_tokens"] * 100 // threshold)
            assert dot_limits.worker_estimate(h.home)["warning_threshold"] == threshold
        assert f"Estimated tokens {row['total_tokens']:,}" in render_analytics([row], None, Style())
        assert f"0 observed + {row['total_tokens']:,} estimated tokens" in _worker_estimate_text(usage)
    finally:
        h.stop()


def test_chat_pause_estimate_counts_tool_arguments_without_a_receipt(tmp_path):
    from test_worker_plane import tool_req

    h = Harness(tmp_path)
    try:
        ledger = h.bundle.ledger = AnalyticsLedger(h.home)
        arguments = {"text": "x" * 8000}
        h.asb.script = lambda thread, turn, _: [tool_req(thread, turn, "r1", "lookup", arguments)]
        reply = h.post(
            "/v1/chat/completions",
            {
                "model": fixture("codex_turn_request.json")["body"]["model"],
                "messages": [{"role": "user", "content": "call lookup"}],
                "tools": [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}],
            },
        )
        assert reply.status_code == 200 and reply.json()["choices"][0]["finish_reason"] == "tool_calls"
        h.log(1)
        h.stop()
        (row,) = ledger.read_records()
        assert row["estimated_tokens"] and row["output_tokens"] >= 2000
    finally:
        h.stop()
