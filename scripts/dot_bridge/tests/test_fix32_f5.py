# SPDX-License-Identifier: 0BSD
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from provider_harness import Harness, sse_events
from test_fix_f import server, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_w3_c import managed as managed
from test_worker_plane import done, notif

from dot_bridge import agent_spec, asb, gateway, hedge, model_health, recovery

MODEL = agent_spec.DEFAULT_MODEL
ALT = "gpt-6.2-sol"
ERROR = {
    "codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_OTHER"},
    "additionalDetails": "Original Codex error code: modelNotFound",
    "message": f"The '{MODEL}' model is not supported when using Codex with a ChatGPT account.",
}


def error_for(model):
    return dict(ERROR, message=ERROR["message"].replace(MODEL, model))


@pytest.mark.parametrize("method", ["ATTACH", "LIST_TURNS"])
def test_turn_error_uses_code_only(method):
    def unwrap(data):
        return asb._unwrap_asb_error(asb.RPC_METHODS[method], None, data)

    refusal = unwrap(dict(ERROR, message="private"))
    assert refusal.code == "model_unavailable" and refusal.retryable is False
    assert "private" not in str(unwrap(dict(ERROR, message="private")))
    assert unwrap(dict(ERROR, additionalDetails="")).code == "asb_rpc_error"
    assert unwrap({"message": str(ERROR)}).code == "asb_rpc_error"


@pytest.mark.parametrize("late", ["attach", "history", "after_output"])
def test_gateway_and_observations(tmp_path, monkeypatch, late):
    h = Harness(tmp_path, sse_keepalive_seconds=10)
    h.bundle.backend.get_wham_models.return_value = {"models": CATALOG}
    try:
        write_auth_json(h.home)

        def post(model, stream=False):
            return h.post(
                "/v1/responses",
                dict(model=model, input="check", stream=stream),
                headers={"x-dot-bridge-preferred-model": model} if stream and late == "after_output" else None,
            )

        if late != "attach":
            monkeypatch.setattr(hedge._Race, "early_failure", lambda self: None)
            assert post(ALT).status_code == 200

        def refuse(thread, turn, text):
            failed = dict(id=turn, status="TURN_STATUS_FAILED", error=ERROR)
            if late != "attach":
                h.asb.listed_turns[thread] = [failed]
                before = [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="partial")]
                return (before if late == "after_output" else []) + [None]
            return [notif("turnCompleted", threadId=thread, turn=failed)]

        h.asb.script = refuse
        response = post(MODEL, stream=True)
        if late == "after_output":
            terminal = sse_events(response.text)[-1]
            assert terminal["type"] == "response.failed"
            error = terminal["response"]["error"]
        else:
            assert response.status_code == 400, response.text
            assert response.headers["x-should-retry"] == "false"
            error = response.json()["error"]
        assert error["code"] == "model_unavailable"
        assert MODEL in error["message"] and ALT in error["message"]
        assert ("accepted recently" if late != "attach" else "not yet observed") in error["message"]
        state = recovery.status(h.home)["refused_models"][MODEL]
        assert state["age_s"] >= 0 and state["refused_since"]
        write_auth_json(h.home, user_id="another")
        assert not recovery.status(h.home).get("refused_models")
        write_auth_json(h.home)
        h.asb.script = lambda thread, turn, text: [done(thread, turn)]
        assert post(MODEL).status_code == 200
        assert not recovery.status(h.home).get("refused_models")
    finally:
        h.stop()


def test_capabilities_and_expiry(dispatcher, tmp_path, monkeypatch):
    d, bundle = dispatcher
    home = tmp_path / "home"
    write_auth_json(home)
    bundle.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    clock = Mock(return_value=1700000000)
    monkeypatch.setattr(model_health, "time", Mock(time=clock))
    bundle.asb.script = lambda t, turn, _: [notif("error", threadId=t, turnId=turn, willRetry=False, error=ERROR)]
    tool(d, "spawn", name="probe", prompt="check", model=MODEL)
    ready = wait_ready(d, ["probe"])[0]
    assert ready["error_code"] == "model_unavailable"
    assert MODEL in ready["error"] and ALT in ready["error"]
    assert not ready.get("retryable")
    clock.return_value += 10
    for refresh in (True, False):
        caps = tool(d, "capabilities", refresh=refresh)["structuredContent"]
        row = next(m for m in caps["models"] if m["model"] == MODEL)
        assert caps["defaults"]["model"] == MODEL and row["age_s"] == 10
        assert row["refused_since"] == caps["refused_models"][MODEL]["refused_since"]
    assert gateway.manage(home, "status", port=48765)["refused_models"][MODEL]["age_s"] == 10
    clock.return_value += model_health.TTL_S
    assert MODEL in model_health.refused_models(home)
    clock.return_value += model_health.DEFAULT_REPROBE_S - model_health.TTL_S
    assert not model_health.refused_models(home)


@pytest.mark.parametrize(
    "items,safe", [([], True), ([{"item": {"userMessage": {}}}], True), ([{"item": {"commandExecution": {}}}], False)]
)
def test_managed_first_refusal_checks_turn_scoped_items(items, safe):
    from types import SimpleNamespace

    from dot_bridge.model_health import refused_empty_turn

    client = Mock()
    client.list_items.return_value = {"items": items}
    refusal = asb._unwrap_asb_error(asb.RPC_METHODS["LIST_TURNS"], None, ERROR)
    handle = SimpleNamespace(
        status="failed", upstream_error=refusal, first_output_ms=None, partial_text="", turn_id="t"
    )
    assert refused_empty_turn(client, SimpleNamespace(thread_id="thread"), handle) is safe
    handle.first_output_ms = 0
    assert not refused_empty_turn(client, SimpleNamespace(thread_id="thread"), handle)


@pytest.mark.parametrize("explicit", [False, True])
def test_managed_spawn_terminal_model_refusal(tmp_path, managed, explicit):
    from test_w3_c import answer_script

    write_auth_json(tmp_path / "home")
    managed.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    managed.asb.list_items = Mock(return_value={"items": []})
    answer_script(managed.asb)
    success = managed.asb.script

    def script(thread, turn, text):
        if managed.asb.added[-1]["model"] == MODEL:
            failed = dict(id=turn, status="TURN_STATUS_FAILED", error=ERROR)
            return [notif("turnCompleted", threadId=thread, turn=failed)]
        return success(thread, turn, text)

    managed.asb.script = script
    d = server(tmp_path, managed, result_root=tmp_path)
    try:
        options = {"model": MODEL, "outputs": ["never.txt"], "allow_writes": True} if explicit else {}
        result = tool(d, "spawn", name="test", environment="managed", effort="high", prompt="check", **options)
        assert not result["isError"]
        page = wait_ready(d, ["test"])[0]
        if explicit:
            assert page["error_code"] == "model_unavailable"
            closed = tool(d, "close", name="test")["structuredContent"]
            assert closed["status"] == "closed", closed
        else:
            assert page["status"] == "completed", page
            assert len(managed.asb.added) == 2
    finally:
        d.close()


@pytest.mark.parametrize("readable", [True, False])
def test_managed_worker_moves_on_again_only_with_a_readable_history(tmp_path, managed, readable):
    """Two proofs of an empty refused turn: the history of the thread allows every model once, typed facts one move."""
    from test_w3_c import answer_script

    write_auth_json(tmp_path / "home")
    third = dict(CATALOG[1], slug="gpt-6.2-terra")
    managed.backend.get_wham_models = Mock(return_value={"models": [*CATALOG, third]})
    history = {"return_value": {"items": []}} if readable else {"side_effect": OSError("offline")}
    managed.asb.list_items = Mock(**history)
    answer_script(managed.asb)
    success = managed.asb.script

    def script(thread, turn, text):
        if len(managed.asb.added) <= 2:
            failed = dict(id=turn, status="TURN_STATUS_FAILED", error=error_for(managed.asb.added[-1]["model"]))
            return [notif("turnCompleted", threadId=thread, turn=failed)]
        return success(thread, turn, text)

    managed.asb.script = script
    d = server(tmp_path, managed, result_root=tmp_path)
    try:
        assert not tool(d, "spawn", name="test", environment="managed", prompt="check")["isError"]
        page = wait_ready(d, ["test"])[0]
        models = [turn["model"] for turn in managed.asb.added]
        assert models[0] == MODEL and len(set(models)) == len(models) == (3 if readable else 2), models
        assert page["status"] == ("completed" if readable else "failed"), page
        assert readable or page["error_code"] == "model_unavailable"
    finally:
        d.close()


def test_remote_plan_and_fleet_use_an_observed_alternative(tmp_path, monkeypatch):
    from dot_bridge import cli, fleet, hosts, remote_mcp
    from dot_bridge.dot_limits import scope

    write_auth_json(tmp_path)
    key = scope(tmp_path)
    model_health.remember_catalog(tmp_path, key, [MODEL, ALT])
    model_health.observe(tmp_path, key, ALT, accepted=True)
    model_health.observe(tmp_path, key, MODEL, accepted=False)
    monkeypatch.setattr(remote_mcp, "_port_free", lambda _: True)
    plan = remote_mcp.plan(tmp_path, "fixture", 18444, prepare=False)
    assert f"--default-model {ALT} " in plan["serve"] and f"model={ALT!r}" in plan["remote_setup"]

    brief = tmp_path / "brief.md"
    brief.write_text("fixture")
    folder = tmp_path / "fleet"
    folder.mkdir()
    monkeypatch.setattr(fleet, "provider", lambda _: {})
    monkeypatch.setattr(fleet, "_verify", lambda *a: None)
    monkeypatch.setattr(hosts, "checked_model", lambda home, model, effort, explicit: (model, effort))
    monkeypatch.setattr(fleet, "find_codex_binary", lambda **kw: "fixture")
    monkeypatch.setattr(fleet, "launch", lambda folder, row: row)
    args = cli._build_parser().parse_args(["fleet", "run", "one", "--brief", str(brief)])
    assert fleet.submit(folder, args, tmp_path)["model"] == ALT
    args.model = MODEL
    assert fleet.submit(folder, args, tmp_path)["model"] == MODEL


@pytest.mark.parametrize("keyed", [False, True])
def test_default_provider_retries_empty_refusal_in_same_response(tmp_path, keyed):
    h = Harness(tmp_path, sse_keepalive_seconds=10)
    h.bundle.backend.get_wham_models.return_value = {"models": CATALOG}
    try:
        write_auth_json(h.home)
        h.asb.list_items = Mock(return_value={"items": []})
        h.asb.script = lambda t, n, _: [done(t, n)]
        assert h.post("/v1/responses", dict(model=ALT, input="fixture")).status_code == 200

        def script(thread, turn, text):
            if h.asb.added[-1]["model"] == MODEL:
                failed = dict(id=turn, status="TURN_STATUS_FAILED", error=ERROR)
                return [notif("turnCompleted", threadId=thread, turn=failed)]
            return [done(thread, turn)]

        h.asb.script = script
        response = h.post(
            "/v1/responses",
            dict(model=MODEL, input="fixture", stream=True),
            headers={"x-dot-bridge-preferred-model": MODEL, **({"Idempotency-Key": "fixture-id"} if keyed else {})},
        )
        assert response.status_code == 200
        assert sse_events(response.text)[-1]["type"] == "response.completed"
        if keyed:
            again = h.post(
                "/v1/responses",
                dict(model=MODEL, input="fixture", stream=True),
                headers={"x-dot-bridge-preferred-model": MODEL, "Idempotency-Key": "fixture-id"},
            )
            assert again.status_code == 200 and sse_events(again.text)[-1]["type"] == "response.completed"
        assert [call["model"] for call in h.asb.added] == [ALT, MODEL, ALT]
        # The refused attempt and the answer have their own rows, and only the first one has a reason.
        refused, answered = h.log(3)[1:3]
        assert refused["error_code"] == "model_unavailable" and refused["reason"], refused
        assert answered["status"] == 200 and "reason" not in answered and not answered.get("error_code"), answered
    finally:
        h.stop()
