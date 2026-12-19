# SPDX-License-Identifier: 0BSD
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import CATALOG, Harness, sse_events
from test_fix_f import server, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_w3_c import managed as managed
from test_worker_plane import done, notif

from dot_bridge import asb, gateway, hedge, model_health, recovery

MODEL = "gpt-6.3-astra"
ALT = "gpt-6.2-sol"
ERROR = {
    "codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_OTHER"},
    "additionalDetails": "Original Codex error code: modelNotFound",
    "message": f"The '{MODEL}' model is not supported when using Codex with a ChatGPT account.",
}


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
    try:
        write_auth_json(h.home)

        def post(model, stream=False):
            return h.post("/v1/responses", dict(model=model, input="check", stream=stream))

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

    from dot_bridge.dots_workers import refused_empty_turn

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
