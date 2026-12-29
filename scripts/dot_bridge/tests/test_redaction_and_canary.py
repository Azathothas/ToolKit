# SPDX-License-Identifier: 0BSD
"""M7 redaction coverage and the judged contract-canary checks (liveness, gating, value sets)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from dot_bridge.asb import RPC_METHODS, AsbInvalidArgumentError
from dot_bridge.contract import (
    REQUIRED_RPCS,
    UNPROBED_RPCS,
    Check,
    _judge_gating,
    _judge_values,
    liveness_checks,
    run_checks,
)
from dot_bridge.errors import AsbRpcError, RpcUnavailableError, redact_mapping, redact_text

AWS_EXAMPLE = "AKIA" + "A1" * 8
SLACK_EXAMPLE = "xoxb-" + "1234567890-" * 2 + "example"
URL_PASSWORD = "example-password"
URL_USERINFO = f"user:{URL_PASSWORD}"
UUID = "7f3c1d2e-1111-2222-3333-444455556666"


@pytest.mark.parametrize(
    ("text", "leak"),
    [
        (f'{{"chatgpt_account_id": "{UUID}"}}', UUID),
        (f"chatgpt-account-id={UUID}", UUID),
        (f"Account {UUID} is not a member of this workspace", UUID),
        (f"user id: {UUID}", UUID),
        (f"org=({UUID})", UUID),
        ("owner user-AbCdEfGhIjKlMnOpQrStUvWx", "user-AbCdEfGhIjKlMnOpQrStUvWx"),
        ("in org-AbCdEfGhIjKlMnOpQrSt", "org-AbCdEfGhIjKlMnOpQrSt"),
        ("session sess-AbCdEfGhIjKlMnOpQrStUvWx", "sess-AbCdEfGhIjKlMnOpQrStUvWx"),
        (f"key {AWS_EXAMPLE}", AWS_EXAMPLE),
        (f"slack {SLACK_EXAMPLE}", SLACK_EXAMPLE),
        ("https://h.example/cb?code=abc123secret&state=1", "abc123secret"),
        ("https://s3/x?X-Amz-Signature=deadbeefcafe", "deadbeefcafe"),
        (f"https://{URL_USERINFO}@example.com/repo.git", URL_PASSWORD),
        ("aws_secret_access_key=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMIK7MDENG"),
        ("account_id=acc_123 user_id=u_9", "acc_123"),
    ],
)
def test_identity_and_third_party_secrets_are_redacted(text, leak):
    assert leak not in redact_text(text)


@pytest.mark.parametrize(
    "text",
    [
        f"thread {UUID} not found",
        f'{{"thread_id": "{UUID}", "turn_id": "t-1"}}',
        "user-agent header and org-wide policy",
        "max_tokens=5 input_tokens: 100 output_tokens=7",
        "see https://chatgpt.com/backend-api/wham/usage?limit=5",
    ],
)
def test_ordinary_ids_and_counts_stay_readable(text):
    assert redact_text(text) == text


def test_mapping_redacts_identity_keys():
    out = redact_mapping({"chatgpt_account_id": "x", "account_id": "y", "user_id": "u", "thread_id": "t"})
    assert out == {
        "chatgpt_account_id": "<redacted>",
        "account_id": "<redacted>",
        "user_id": "<redacted>",
        "thread_id": "t",
    }


# --- contract canary: judged checks ---------------------------------------------------------------


class _Asb:
    def __init__(self, missing=(), unavailable=()):
        self.missing, self.unavailable, self.sent = set(missing), set(unavailable), []

    def unary(self, method, request, *, timeout=None):
        self.sent.append((method, request))
        name = method.rsplit("/", 1)[-1]
        if name in self.unavailable or name == "DotBridgeCanaryNoSuchMethod":
            raise RpcUnavailableError(f"ASB method {method} is not available", method=method, status_code=404)
        if name in ("ListThreads", "ReadAccountRateLimits"):
            return {"data": {"values": []}}
        raise AsbInvalidArgumentError("threadId is required", method=method, status_code=400)


def test_liveness_probes_send_empty_requests_and_never_prewarm_or_attach(tmp_path):
    asb = _Asb()
    report = run_checks(SimpleNamespace(asb=asb), tmp_path, checks=liveness_checks(), persist=False)
    assert report["ok"] is True
    assert all(req == {} for _, req in asb.sent)
    probed = {m.rsplit("/", 1)[-1] for m, _ in asb.sent}
    assert not probed & {"Prewarm", "Attach", "ListModels"}
    assert len(asb.sent) == len(RPC_METHODS) - len(UNPROBED_RPCS) + 1  # plus the control probe
    verdicts = {c["name"]: c["detail"]["verdict"] for c in report["checks"]}
    assert verdicts["rpc.fork"] == "invalid_argument" and verdicts["rpc.list_threads"] == "served"


def test_a_renamed_required_method_is_drift_and_an_unused_one_a_warning(tmp_path):
    assert "FORK" in REQUIRED_RPCS and "UPDATE_THREAD_SETTINGS" not in REQUIRED_RPCS
    asb = _Asb(unavailable={"Fork", "UpdateThreadSettings"})
    report = run_checks(SimpleNamespace(asb=asb), tmp_path, checks=liveness_checks(), persist=False)
    rows = {c["name"]: c for c in report["checks"]}
    assert rows["rpc.fork"]["status"] == "drift" and rows["rpc.fork"]["detail"]["verdict"] == "unavailable"
    assert rows["rpc.update_thread_settings"]["status"] == "warn"
    assert report["ok"] is False


def test_a_server_error_is_inconclusive_not_alive(tmp_path):
    def boom(_):
        raise AsbRpcError("upstream 503", status_code=503)

    check = Check("rpc.x", "asb", boom, judge=liveness_checks()[0].judge)
    report = run_checks(SimpleNamespace(), tmp_path, checks=[check], persist=False)
    assert report["checks"][0]["status"] == "error" and report["checks"][0]["detail"]["verdict"] == "inconclusive"


def test_gating_reports_models_only_some_client_versions_see():
    status, detail, _ = _judge_gating({"0.177.0": ["a"], "0.177.4": ["a", "b"]}, None, None)
    assert status == "warn" and detail["gated"] == {"b": {"missing_for": ["0.177.0"]}}
    status, detail, _ = _judge_gating({"0.177.4": ["a", "b"]}, None, None)
    assert status == "ok" and "gated" not in detail


def test_value_sets_warn_on_unseen_values_once_and_persist_them(tmp_path):
    seen = {"originator": ["orbit_cca", "orbit_brand_new"], "thread_status": ["idle"]}
    status, detail, keep = _judge_values(seen, None, None)
    assert status == "warn" and detail["unseen"] == {"originator": ["orbit_brand_new"]}
    status, detail, _ = _judge_values(seen, None, keep)
    assert status == "ok", "a value warned about once is remembered"


def test_value_collection_never_records_identifier_shaped_values(tmp_path):
    from dot_bridge.contract import _collect_values

    class Backend:
        def list_threads(self, *, limit, include_hidden):
            return {"items": [{"thread_id": "t1"}]}

        def list_computers(self, *, include_cloud):
            return {"items": [{"kind": "user", "status": "connected", "environment_id": "env_1234567"}]}

    class Asb:
        def read_thread(self, tid):
            return {"thread": {"originator": UUID, "threadSource": "aeon_child", "status": {"idle": {}}}}

        def list_turns(self, tid, *, limit):
            return {"data": {"values": [{"status": "TURN_STATUS_COMPLETED"}]}}

    values = _collect_values(SimpleNamespace(backend=Backend(), asb=Asb()))
    assert values["originator"] == [] and values["thread_source"] == ["aeon_child"]
    assert values["thread_status"] == ["idle"] and values["turn_status"] == ["TURN_STATUS_COMPLETED"]
    assert UUID not in json.dumps(values)


def test_the_control_probe_catches_an_unrecognised_unknown_method_reply(tmp_path):
    # If the server rewords its unknown-method reply, every renamed method would pass as "alive".
    class Reworded(_Asb):
        def unary(self, method, request, *, timeout=None):
            raise AsbInvalidArgumentError("no such route", method=method, status_code=400)

    report = run_checks(SimpleNamespace(asb=Reworded()), tmp_path, checks=liveness_checks(), persist=False)
    control = next(c for c in report["checks"] if c["name"] == "rpc.control_unknown_method")
    assert control["status"] == "drift" and report["ok"] is False


@pytest.mark.parametrize("login", ["sample-login-marker", "reader:" + "x" * 300 + "sample-login-marker"])
def test_error_hides_url_login_and_preserves_the_destination(login):
    from dot_bridge.errors import BridgeError

    message = str(BridgeError(f"Failed to reach https://{login}@localhost/repository"))
    assert message == "Failed to reach https://<redacted>@localhost/repository"


@pytest.mark.parametrize(
    "address,shown",
    [
        ("ssh://builder@build-host:2222/work", "ssh://builder@build-host:2222/work"),
        ("git+ssh://git@192.0.2.7/repository", "git+ssh://git@192.0.2.7/repository"),
        ("ssh://builder" + ":sample-login-marker@host.example/work", "ssh://<redacted>@host.example/work"),
        ("ssh://builder@sample-login-marker@host.example/work", "ssh://<redacted>@host.example/work"),
        ("https://builder@host.example/work", "https://<redacted>@host.example/work"),
    ],
)
def test_a_name_for_ssh_stays_and_every_other_login_goes(address, shown):
    from dot_bridge.errors import BridgeError

    assert str(BridgeError(f"Repeat with {address} please")) == f"Repeat with {shown} please"
