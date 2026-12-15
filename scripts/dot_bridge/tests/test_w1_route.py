# SPDX-License-Identifier: 0BSD
"""Offline routing, picker and retry contract."""

from unittest.mock import Mock

import pytest
from provider_harness import CATALOG, Harness
from test_round10_review import configure

from dot_bridge.provider_bridge import RequestDefaults, parse_request, room_idempotency_key
from dot_bridge.sessions import ProjectSessionManager

A, B = [row["slug"] for row in CATALOG]
PATH = "/v1/responses"


@pytest.fixture
def gateway(tmp_path):
    h = Harness(tmp_path)
    try:
        yield h
    finally:
        h.stop()


def test_m01_project_validates_resolved_target_once(gateway):
    h = gateway
    configure(
        h.home, {"short": {"model": A, "effort": "high", "context_window": 300000}, A: {"model": B, "effort": "low"}}
    )
    resolver = Mock()
    resolver.backend.auth.codex_home = h.home
    resolver.get_catalog.return_value = [
        dict(id=m, supported_efforts=["high", "low"], max_context_window=872000) for m in [A, B]
    ]
    resolver.resolve.side_effect = lambda model, effort, context_window: (model, effort, context_window)
    h.bundle.backend.auth.codex_home = h.home
    sessions = ProjectSessionManager(h.bundle.backend, Mock(), model_resolver=resolver)
    h.bundle.sessions = sessions
    sessions._run_room_turn = Mock(return_value={"plane": "room", "status": "completed", "text": "done"})
    res = h.post(PATH, dict(input="hello", project_id="test", model="short"))
    assert res.status_code == 200
    assert res.headers["x-dot-bridge-model-alias"] == "short->" + A
    resolver.resolve.assert_called_once_with(model=A, effort="high", context_window=300000)
    sessions.run("test", "direct", model=A)
    assert resolver.resolve.call_args.kwargs["model"] == B


@pytest.mark.parametrize("base", [A, "absent"])
@pytest.mark.parametrize("suffix", ["-cloud", "-max"])
def test_m02_advertised_name_beats_synthetic_suffix(gateway, base, suffix):
    h = gateway
    name = base + suffix
    configure(h.home, {name: {"model": B, "effort": "high"}})
    rows = h.get("/v1/codex/models").json()["models"]
    assert next(r for r in rows if r["slug"] == name)["alias_of"] == B
    res = h.post(PATH, dict(input="hello", model=name + "@low"))
    assert res.status_code == 200
    assert res.headers["x-dot-bridge-model-alias"] == name + "->" + B
    assert res.json()["model"] == B
    assert h.log(1)[-1]["effort"] == "high"


def retry_key(headers, **extra):
    body = dict(input="same", prompt_cache_key="shared", **extra)
    req = parse_request(body, headers, wire="responses", defaults=RequestDefaults())
    return room_idempotency_key(req, "owner")


def test_m04_conversation_and_cache_are_not_submission_ids(gateway):
    h = gateway
    for headers in ({}, {"thread-id": "conversation"}):
        assert retry_key(headers) is None
        for _ in range(2):
            res = h.post(PATH, dict(input="same", prompt_cache_key="shared"), {**headers, "x-dot-bridge-plane": "room"})
            assert res.status_code == 200
            assert h.bundle.delegates.delegate.call_args.kwargs["idempotency_key"] is None
    assert retry_key({"Idempotency-Key": "one"}) != retry_key({"Idempotency-Key": "two"})


def test_m05_equivalent_validated_tools_use_same_nonce(gateway):
    h = gateway
    headers = {"thread-id": "conversation", "Idempotency-Key": "one", "x-dot-bridge-plane": "room"}
    one = dict(type="function", name="one", parameters={"type": "object", "properties": {"x": {}, "y": {}}})
    two = dict(type="function", name="two")
    prompts = []
    for tools in ([one, two], [two, one]):
        res = h.post(PATH, dict(input="same", tools=tools), headers)
        assert res.status_code == 200
        prompts.append(h.bundle.delegates.delegate.call_args.args[0])
    assert prompts[0] == prompts[1]
    key = retry_key(headers, tools=[one, two])
    assert key and key == retry_key(headers, tools=[two, one])
    assert key != retry_key(headers, tools=[one, two], tool_choice="required")
    changed = dict(one, parameters={"type": "object", "properties": {"y": {}, "x": {}}})
    assert key != retry_key(headers, tools=[changed, two])


def test_m03_reprojection_retains_raw_self_pin_and_options(tmp_path):
    from dot_bridge.catalog import ModelCatalog

    row = dict(CATALOG[0], supported_reasoning_levels=[{"effort": "max"}, {"effort": "high"}, {"effort": "low"}])
    configure(tmp_path, {A: {"model": A, "effort": "high"}, "dependent": {"model": A, "effort": "low"}})
    first = ModelCatalog.advertise([row], plane="worker", home=tmp_path, max_aliases=False)
    assert {r["slug"] for r in first} == {A, "dependent"}
    import json

    second = ModelCatalog.advertise(
        json.loads(json.dumps(first)), plane="worker", home=tmp_path, max_aliases=True, cloud_aliases=True
    )
    assert {r["slug"] for r in second} == {A, "dependent", A + "-max", A + "-cloud", A + "-max-cloud"}
    assert next(r for r in second if r["slug"] == "dependent")["default_reasoning_level"] == "low"


@pytest.mark.parametrize(
    "plane,project,chat,stream,tier",
    [
        ("worker", False, False, True, "priority"),
        ("worker", False, True, False, "fast"),
        ("room", False, False, False, "flex"),
        ("room", False, True, True, 123),
        ("worker", True, False, True, "priority"),
    ],
)
def test_f15_dot_tier_refused_before_work(gateway, plane, project, chat, stream, tier):
    h = gateway
    h.bundle.sessions.run.return_value = dict(status="completed", plane="room", text="done")
    body = dict(model=A, service_tier=tier, stream=stream)
    if project:
        body.update(project_id="example")
    if chat:
        body.update(messages=[dict(role="user", content="hi")])
    else:
        body.update(input="hi")
    res = h.post("/v1/chat/completions" if chat else PATH, body, {"x-dot-bridge-plane": plane})
    assert res.status_code == 400 and res.json()["error"]["code"] == "unsupported_service_tier"
    assert not h.asb.forks and not h.bundle.delegates.delegate.called and not h.bundle.sessions.run.called


def test_f15_catalog_strips_fast_for_dot_only(tmp_path):
    from dot_bridge.catalog import ModelCatalog

    row = dict(
        CATALOG[0],
        service_tiers=["default", "fast", {"id": "priority"}],
        additional_speed_tiers=["fast", "priority"],
        supported_reasoning_levels=[{"effort": "max"}],
    )
    configure(tmp_path, {"short": A})
    for plane in ("worker", "room", "subagent"):
        rows = ModelCatalog.advertise([row], plane=plane, home=tmp_path, cloud_aliases=True)
        assert len(rows) == 5
        for entry in rows:
            if plane == "subagent" and not entry["slug"].endswith("-cloud"):
                assert entry["service_tiers"] == row["service_tiers"] and len(entry["additional_speed_tiers"]) == 2
            else:
                assert entry["service_tiers"] == ["default"] and entry["additional_speed_tiers"] == []


def test_f15_unified_dot_models_strip_fast(gateway, monkeypatch):
    from dot_bridge import http_server

    data = [dict(id=A, service_tiers=["default", "priority", "fast"])]
    monkeypatch.setattr(http_server, "discover_unified_models", lambda *a, **kw: {"models": data})
    configure(gateway.home, {"short": A})
    rows = gateway.get("/v1/models").json()["data"]
    assert len(rows) == 2 and all(r["service_tiers"] == ["default"] for r in rows)


@pytest.mark.parametrize("status,code", [("failed", "unsupported_effort"), ("refused", "validation_error")])
def test_f15_invalid_effort_is_only_a_refusal(tmp_path, status, code):
    from dot_bridge.analytics import AnalyticsLedger, _aggregate_bucket

    ledger = AnalyticsLedger(tmp_path)
    ledger.record_turn(profile="test", plane="worker", effort="qa-invalid", status=status, error_code=code)
    rows = ledger.read_records()
    assert all(not row.get("effort") for row in rows)
    assert "qa-invalid" not in ledger.ledger_path.read_text()
    summary = _aggregate_bucket(rows)
    assert summary["refused"] == 1 and summary["turns"] == 0


def test_f15_project_room_fallback_is_also_guarded(tmp_path):
    from dot_bridge.errors import ValidationError

    backend = Mock()
    backend.auth.codex_home = tmp_path
    resolver = Mock()
    resolver.get_catalog.return_value = []
    resolver.resolve.return_value = (A, "high", None)
    manager = ProjectSessionManager(backend, Mock(), model_resolver=resolver, allow_codex_credits=True)
    manager.quota = Mock()
    manager.quota.preflight.return_value = {"allowed": False}
    manager._run_room_turn = Mock()
    with pytest.raises(ValidationError) as error:
        manager.run("example", "hi", plane="subagent", fallback_plane="room", service_tier="fast")
    assert error.value.code == "unsupported_service_tier"
    manager._run_room_turn.assert_not_called()


@pytest.mark.parametrize("restriction", [{"hidden": True}, {"visibility": "hide"}])
def test_m01_hidden_direct_target_is_unavailable(gateway, restriction):
    h = gateway
    h.bundle.backend.get_wham_models.return_value = {"models": [dict(CATALOG[0], **restriction), CATALOG[1]]}
    res = h.post(PATH, dict(input="hello", model=A))
    assert res.status_code == 400 and res.json()["error"]["code"] == "model_not_found"
    assert not h.asb.forks
    assert B in res.text


def test_f15_codex_tiers_survive_but_room_fallback_refuses(tmp_path):
    from dot_bridge.worker_plane import WorkerUnavailable

    h = Harness(tmp_path, allow_codex_credits=True, force_plane="subagent", fallback_plane="room")
    try:
        h.server.state.bridge.open = Mock(side_effect=WorkerUnavailable("unavailable", []))
        res = h.post(PATH, dict(input="hello", model=A, service_tier="priority", stream=True))
        assert h.server.state.bridge.open.call_count == 1
        assert res.status_code == 400 and res.json()["error"]["code"] == "unsupported_service_tier"
        assert not h.bundle.delegates.delegate.called
    finally:
        h.stop()


def test_f15_defaults_and_invalid_request_log(gateway):
    h = gateway
    for tier in (None, "default", "auto"):
        res = h.post(PATH, dict(model=A, input="hello", service_tier=tier), {"x-dot-bridge-plane": "room"})
        assert res.status_code == 200
    h.bundle.ledger.reset_mock()
    res = h.post(PATH, dict(model=A, input="hello", reasoning_effort="qa-invalid"))
    assert res.status_code == 400 and res.json()["error"]["code"] == "unsupported_effort"
    assert "effort" not in h.log(4)[-1]
    assert not h.bundle.ledger.record_turn.called


def test_m01_opted_in_project_uses_http_pins_at_dispatch(tmp_path):
    from dot_bridge.asb import AsbTurnResult

    h = Harness(tmp_path, force_plane="subagent", allow_codex_credits=True)
    try:
        configure(
            h.home,
            {"short": {"model": A, "effort": "high", "context_window": 300000}, A: {"model": B, "effort": "low"}},
        )
        resolver = Mock()
        resolver.backend.auth.codex_home = h.home
        resolver.get_catalog.return_value = [
            dict(id=m, supported_efforts=["high", "low"], max_context_window=872000) for m in [A, B]
        ]
        resolver.resolve.side_effect = lambda model, effort, context_window: (model, effort, context_window)
        h.bundle.backend.auth.codex_home = h.home
        rpc = Mock()
        rpc.run_turn.return_value = AsbTurnResult("worker", "turn", "ok", "completed", model=A, effort="high")
        h.bundle.sessions = ProjectSessionManager(
            h.bundle.backend, rpc, model_resolver=resolver, allow_codex_credits=True
        )
        res = h.post(PATH, dict(input="hello", project_id="demo", model="short", service_tier="priority"))
        assert res.status_code == 200 and res.headers["x-dot-bridge-model-alias"] == "short->" + A
        sent = rpc.run_turn.call_args.kwargs
        assert (sent["model"], sent["effort"], sent["model_context_window"], sent["service_tier"]) == (
            A,
            "high",
            300000,
            "priority",
        )
    finally:
        h.stop()


def test_m04_bad_turn_metadata_cannot_enable_reuse():
    import json

    for invalid in (True, {"bad": 1}, ["key"]):
        assert retry_key({"x-codex-turn-metadata": json.dumps({"turn_id": invalid})}) is None
