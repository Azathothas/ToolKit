# SPDX-License-Identifier: 0BSD
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from provider_harness import Harness, sse_events
from test_fix_f import tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_worker_plane import done, notif

from dot_bridge import agent_spec, asb, gateway, hedge, model_health, recovery

MODEL = agent_spec.DEFAULT_MODEL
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
    h.bundle.backend.get_wham_models.return_value = {"models": CATALOG}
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
