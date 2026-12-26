# SPDX-License-Identifier: 0BSD
import pytest

from dot_bridge import asb
from dot_bridge.errors import BridgeError


@pytest.mark.parametrize(
    "error",
    [
        {"code": "cyber_policy"},
        {"codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_CYBER_POLICY"}},
        {"code": "UNKNOWN", "codex_error_info": "cyberpolicy"},
        {"code": "content_policy_violation"},
    ],
)
def test_service_refusal_stops_rpc_retries(error):
    calls = []

    def service():
        calls.append(1)
        raise asb._unwrap_asb_error("AddUserMessage", 503, {"error": {**error, "message": "service reason"}})

    with pytest.raises(BridgeError) as caught:
        asb.retry_rpc(service)
    assert len(calls) == 1
    assert caught.value.code == "cyber_policy"
    assert "service reason" in str(caught.value)


@pytest.mark.parametrize("keyed", [False, True])
def test_refused_history_is_never_rebuilt(tmp_path, keyed):
    from provider_harness import Harness
    from test_worker_plane import notif

    h = Harness(tmp_path)
    h.asb.script = lambda t, u, _: [
        notif("error", threadId=t, turnId=u, willRetry=False, error={"code": "cyber_policy"})
    ]
    headers = {"thread-id": "same", **({"idempotency-key": "same"} if keyed else {})}
    try:
        for _ in range(4):
            h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "question"}, headers)
        assert len(h.asb.added) == 1
    finally:
        h.stop()
