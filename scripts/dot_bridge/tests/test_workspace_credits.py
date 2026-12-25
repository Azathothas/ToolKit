# SPDX-License-Identifier: 0BSD
import json

import httpx
import pytest
from conftest import write_auth_json
from test_fix34_h3b import invoke
from test_fix34_h3b import services as services

from dot_bridge import agents, asb, cli, usage_report
from dot_bridge.analytics import codex_summary
from dot_bridge.auth import AuthManager
from dot_bridge.backend import DotsBackendClient
from dot_bridge.errors import BridgeError, UsageLimitExceededError
from dot_bridge.redaction import redact_output

MESSAGE = "Your workspace is out of credits. Add credits to continue."
CODE = "out_of_workspace_credits"
WINDOW = dict(allowed=True, limit_reached=False, primary_window=dict(used_percent=94, limit_window_seconds=18000))


def check(report):
    state = report["workspace_credits"]
    assert state["code"] == CODE and state["state"] == "exhausted"
    assert state["scope"] == "workspace" and state["shared_by_members"] is True


@pytest.mark.parametrize("status", [402, 429])
def test_rest_workspace_refusal(tmp_path, status):
    write_auth_json(tmp_path)
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json={"error": {"message": MESSAGE}}))
    with httpx.Client(transport=transport) as client:
        backend = DotsBackendClient(AuthManager(tmp_path), http_client=client)
        with pytest.raises(UsageLimitExceededError) as caught:
            backend.get_usage()
    assert caught.value.code == CODE


@pytest.mark.parametrize(
    "message",
    [
        "Workspace routing discovery failed. Check whether your workspace is out of credits.",
        "Your workspace is out of credits?",
        "Your workspace is out of credits if both checks fail.",
    ],
)
def test_possible_workspace_refusal_preserves_backend_error(tmp_path, message):
    write_auth_json(tmp_path)
    raw = {"error": {"message": message}}
    transport = httpx.MockTransport(lambda request: httpx.Response(400, json=raw))
    with httpx.Client(transport=transport) as client:
        backend = DotsBackendClient(AuthManager(tmp_path), http_client=client)
        with pytest.raises(BridgeError) as caught:
            backend.get_usage()
    assert caught.value.code == "backend_error"
    assert codex_summary({}, wham=raw)["workspace_credits"]["state"] == "unknown"


@pytest.mark.parametrize("role", ["owner", "member"])
@pytest.mark.parametrize("reason", ["credits_depleted", "usage_limit_reached"])
def test_scoped_protocol_reason_keeps_member_window(role, reason):
    raw = dict(rate_limit=WINDOW, rate_limit_reached_type={"type": f"workspace_{role}_{reason}"})
    report = codex_summary({}, wham=raw)
    assert report["window_5h"]["used_percent"] == 94
    assert report["workspace_credits"]["state"] == "unknown"


def test_workspace_not_a_dot_or_member_limit():
    exc = asb._unwrap_asb_error("Attach", None, {"message": MESSAGE, "code": "usage_limit_exceeded"})
    assert isinstance(exc, UsageLimitExceededError) and exc.code == CODE
    for other in ("out of credits", "workspace routing discovery failed", "usage_limit_exceeded"):
        assert asb._unwrap_asb_error("Attach", 429, {"message": other}).code != CODE
    raw = dict(credits={"has_credits": False}, rate_limit=WINDOW)
    assert codex_summary({}, wham=raw)["workspace_credits"]["state"] == "unknown"


@pytest.mark.parametrize("source", ["usage", "asb", "type"])
def test_workspace_beside_windows(tmp_path, capsys, services, source):
    backend, rpc = services
    backend.get_rate_limit_reset_credits.return_value = {}
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    backend.get_usage.return_value = raw = dict(rate_limit=WINDOW)
    rpc.read_account_rate_limits.return_value = {}
    if source == "asb":
        rpc.read_account_rate_limits.side_effect = asb._unwrap_asb_error("Read", 429, {"message": MESSAGE})
    elif source == "usage":
        raw["error"] = {"message": MESSAGE + " private@example.test"}
    else:
        raw["rate_limit_reached_type"] = {"type": CODE}
    _, snap = invoke(tmp_path, capsys, "quota")
    assert "private@example.test" not in json.dumps(snap)
    _, doctor = invoke(tmp_path, capsys, "doctor")
    for doc in (snap, doctor):
        check(doc["codex"])
        check(redact_output(doc["codex"]))
        assert doc["codex"]["window_5h"]["used_percent"] == 94
        assert doc["codex"]["limit_reached"] is False
    agents.require_quota(snap["preflight"])
    with pytest.raises(BridgeError) as caught:
        agents.require_quota(dict(snap["preflight"], allowed=False))
    assert caught.value.code == CODE
    for command in ("quota", "doctor"):
        cli.main(["--codex-home", str(tmp_path), command])
        text = capsys.readouterr().out
        assert "94%" in text and "shared by members" in text
    _, report = invoke(tmp_path, capsys, "analytics")
    assert report["quota"] is None
    check(report["cached_quota"])


def test_usage_refusal_and_rollout(tmp_path, monkeypatch, capsys, services):
    backend, _ = services
    monkeypatch.setattr(usage_report, "_default_backend_factory", lambda *a: backend)
    backend.get_usage.side_effect = UsageLimitExceededError(MESSAGE)
    _, report = invoke(tmp_path, capsys, "usage")
    check(report["quota"])
    backend.get_usage.side_effect = None
    backend.get_usage.return_value = dict(error={"message": MESSAGE}, rate_limit=WINDOW)
    _, report = invoke(tmp_path, capsys, "usage")
    check(report["quota"])
    assert report["quota"]["windows"][0]["used_percent"] == 94
    cli.main(["--codex-home", str(tmp_path), "usage"])
    assert "shared by members" in capsys.readouterr().out

    folder = tmp_path / "sessions"
    folder.mkdir(exist_ok=True)
    rows = [
        dict(type="session_meta", payload={"model_provider": "openai"}),
        dict(type="event_msg", payload=dict(type="user_message", message=MESSAGE)),
        dict(type="event_msg", payload=dict(type="error", message=MESSAGE + " private@example.test")),
    ]
    for row in rows:
        row["timestamp"] = "2026-12-19T18:45:00Z"
    (folder / "rollout-example.jsonl").write_text("\n".join(map(json.dumps, rows)))
    _, report = invoke(tmp_path, capsys, "analytics", "--offline", "--since", "2026-12-19")
    observations = report["sources"]["codex"]["workspace_refusals"]
    assert len(observations) == 1 and observations[0]["code"] == CODE
    assert observations[0]["member"] == "Member 1"
    assert "private@example.test" not in json.dumps(report)


def test_recent_refusal_survives_a_member_only_read(tmp_path, services, capsys):
    from dot_bridge.analytics import AnalyticsLedger

    backend, rpc = services
    backend.get_rate_limit_reset_credits.return_value = {}
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    backend.get_usage.return_value = dict(rate_limit=WINDOW)
    rpc.read_account_rate_limits.return_value = {}
    AnalyticsLedger(tmp_path).record_turn(profile="one", plane="subagent", status="failed", error_code=CODE)
    for command in ("quota", "doctor", "analytics"):
        _, report = invoke(tmp_path, capsys, command)
        summary = report["cached_quota" if command == "analytics" else "codex"]
        state = summary["workspace_credits"]
        assert state["last_refusal"]["code"] == CODE
        assert state["last_refusal"]["observed_at"]
        assert state["state"] == "unknown"
        # Only a current explicit refusal affects admission.
        agents.require_quota(summary)
