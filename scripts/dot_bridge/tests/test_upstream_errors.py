# SPDX-License-Identifier: 0BSD
"""GitHub issues 54, 55 and 56 (dot_bridge 0.1.1): one upstream status classifier for every dot_* and env_*
tool; every dot_* route is a pinned constant; a failed draft lease never masks the error that ended it and
never stays behind once nothing was created."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_w3_c import Compute, FakeBackend

from dot_bridge import backend as backend_mod
from dot_bridge import env_access as env
from dot_bridge import errors as errors_mod
from dot_bridge import wire
from dot_bridge.auth import AuthManager
from dot_bridge.backend import DotsBackendClient
from dot_bridge.errors import AsbRpcError, BackendError, BridgeError
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import resolve_profile

DOT = {"id": "dot-1", "display_name": "Main", "is_primary": True}


def _auth_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    (home / "auth.json").write_text(
        json.dumps({"tokens": {"access_token": "a.b.c", "account_id": "acct"}, "last_refresh": "2099-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    return home


# --- issue 55: every dot_* route is a pinned constant, and dot_plugins uses the working one ---

# Measured 2026-12-15 on a personal account: the per-Dot plugins route answered 404 and the account-wide
# plugin service answered 200 {"plugins": [...], "pagination": {...}}. The other routes are the ones the
# dot_* read tools used successfully in the reporter's session.
PINNED_PATHS = {
    "dots": "/tbo",
    "primary_dot": "/tbo/primary",
    "dot": "/tbo/{dot}",
    "dot_room": "/tbo/{dot}/messaging-room",
    "dot_threads": "/tbo/{dot}/threads",
    "dot_by_thread": "/tbo/by-thread/{thread}",
    "dot_root_thread": "/tbo/{dot}/root-thread",
    "start_dot_thread": "/tbo/start_dot_thread/{dot}",
    "flora_executor": "/flora/cca/executor",
    "dot_computers": "/tbo/{dot}/computers",
    "dot_computer_action": "/tbo/{dot}/computers/{environment}/{action}",
    "dot_environment_status": "/tbo/{dot}/environment/status",
    "dot_environment_action": "/tbo/{dot}/environment/{action}",
    "dot_runtime_action": "/tbo/{dot}/runtime/{action}",
    "dot_automations": "/tbo/{dot}/automations",
    "dot_automation_action": "/tbo/{dot}/automations/{action}",
    "dot_activity_topics": "/tbo/{dot}/activity/topics",
    "dot_activity_items": "/tbo/{dot}/activity/topics/{topic}/items",
    "installed_plugins": "/ps/plugins/installed",
    "usage": "/wham/usage",
    "models": "/wham/models",
    "plan_limit_history": "/wham/usage/plan_limit_history",
    "daily_token_usage": "/wham/usage/daily-token-usage-breakdown",
    "daily_workspace_usage": "/wham/usage/daily-workspace-user-token-usage-breakdown",
    "reset_credits": "/wham/rate-limit-reset-credits",
    "thread_usage": "/wham/usage/thread_usage/query_v2",
    "accounts_check": "/accounts/check/v5",
}


def test_every_backend_route_is_a_pinned_constant():
    assert wire.default_value("backend.paths") == PINNED_PATHS
    source = Path(backend_mod.__file__).read_text(encoding="utf-8")
    # No dot_* route is built inline any more: each one goes through BACKEND_PATHS.
    assert 'f"/tbo/' not in source and "f'/tbo/" not in source


@pytest.fixture
def recorded(tmp_path):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/backend-api")
        calls.append((request.method, path, dict(request.url.params)))
        if path == "/tbo":
            return httpx.Response(200, json={"items": [DOT]})
        if path == "/tbo/dot-1/messaging-room":
            return httpx.Response(200, json={"id": "room-1"})
        if path == "/ps/plugins/installed":
            token = request.url.params.get("pageToken")
            plugins = [{"name": "second" if token else "first", "enabled": True, "release": {"version": "1"}}]
            return httpx.Response(
                200, json={"plugins": plugins, "pagination": {"next_page_token": None if token else "p2"}}
            )
        return httpx.Response(200, json={"items": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    backend = DotsBackendClient(
        AuthManager(_auth_home(tmp_path)), base_url="https://chatgpt.example.com/backend-api", http_client=client
    )
    yield backend, calls
    client.close()


def test_every_dot_tool_method_calls_its_pinned_route(recorded):
    backend, calls = recorded
    shapes = [
        (lambda: backend.list_threads(), "GET", "/tbo/dot-1/threads"),
        (lambda: backend.list_computers(), "GET", "/tbo/dot-1/computers"),
        (
            lambda: backend.computer_action("ccarenv_x", "disconnect"),
            "POST",
            "/tbo/dot-1/computers/ccarenv_x/disconnect",
        ),
        (lambda: backend.environment_status(), "GET", "/tbo/dot-1/environment/status"),
        (lambda: backend.environment_action("wake"), "POST", "/tbo/dot-1/environment/wake"),
        (lambda: backend.runtime_action("pause"), "POST", "/tbo/dot-1/runtime/pause"),
        (lambda: backend.list_automations(), "GET", "/tbo/dot-1/automations"),
        (lambda: backend.automation_action("remove", {"id": "a"}), "POST", "/tbo/dot-1/automations/remove"),
        (lambda: backend.list_activity_topics(), "GET", "/tbo/dot-1/activity/topics"),
        (lambda: backend.list_activity_items("t1"), "GET", "/tbo/dot-1/activity/topics/t1/items"),
        (lambda: backend.get_root_thread(), "GET", "/tbo/dot-1/root-thread"),
        (lambda: backend.get_dot_by_thread("th"), "GET", "/tbo/by-thread/th"),
    ]
    for call, method, path in shapes:
        calls.clear()
        call()
        assert (calls[-1][0], calls[-1][1]) == (method, path)


def test_dot_plugins_reads_the_account_plugin_service_with_paging(recorded):
    backend, calls = recorded
    out = backend.list_plugins()
    assert out["scope"] == "account" and out["count"] == 2
    assert [p["name"] for p in out["plugins"]] == ["first", "second"]
    pages = [c for c in calls if c[1] == "/ps/plugins/installed"]
    assert len(pages) == 2 and pages[1][2]["pageToken"] == "p2"
    assert not any("/plugins" in c[1] and c[1].startswith("/tbo") for c in calls)


# --- issue 56: one status classifier ---


def _backend_error(status, detail=None):
    return BackendError(f"GET /x returned HTTP {status}.", status_code=status, details=detail)


@pytest.mark.parametrize(
    ("status", "args", "code", "retryable"),
    [
        (404, {"thread_id": "nope"}, "unknown_id", False),
        (404, {}, "not_found", False),
        (400, {}, "validation_error", False),
        (422, {}, "validation_error", False),
        (409, {"environment_id": "e"}, "conflict", False),
        (429, {}, "backend_error", True),
        (500, {}, "backend_error", True),
        (503, {"thread_id": "x"}, "backend_error", True),
    ],
)
def test_the_classifier_types_permanent_client_errors(status, args, code, retryable):
    out = errors_mod.classify_upstream(_backend_error(status), args)
    assert out.code == code and errors_mod.upstream_retryable(out) is retryable
    if code == "unknown_id":
        assert "thread_id='nope'" in str(out) and "matching list tool" in str(out)
    # The same mapping for an ASB RPC error carrying a gRPC status name.
    rpc = AsbRpcError("rpc", rpc_code={404: "NOT_FOUND", 400: "INVALID_ARGUMENT"}.get(status, "UNAVAILABLE"))
    if status in (404, 400):
        assert errors_mod.classify_upstream(rpc, args).code == code
    # A transport failure (no status) stays retryable.
    assert errors_mod.upstream_retryable(BackendError("transport")) is True


def test_a_422_carries_the_server_field_detail():
    body = {"detail": [{"loc": ["body", "automation_id"], "msg": "field required", "type": "missing"}]}
    assert backend_mod.server_detail(body) == "automation_id: field required"
    out = errors_mod.classify_upstream(_backend_error(422, {"server_detail": "automation_id: field required"}))
    assert out.code == "validation_error" and "automation_id: field required" in str(out)


class _Upstream:
    """A backend whose routes fail like the reporter's: 404 for unknown ids, 422 for a bad payload, and an
    offline Dot workspace whose environment RPC answers HTTP 500."""

    def __init__(self):
        self.status = "offline"

    def resolve_dot(self, name=None, use_cache=True):
        if name not in (None, "Main"):
            raise backend_mod.UpstreamClientError(
                f"No Dot matching dot={name!r}. Known Dots: 'Main'. Check dot_list.",
                code="unknown_id",
                status_code=None,
            )
        return DOT, "room-1"

    def get_dot_by_thread(self, thread_id):
        raise BackendError("GET /tbo/by-thread/{id} returned HTTP 404.", status_code=404)

    def computer_action(self, environment_id, action, dot_name=None):
        raise BackendError("POST returned HTTP 404.", status_code=404)

    def automation_action(self, action, payload, dot_name=None):
        raise BackendError(
            "POST returned HTTP 422.", status_code=422, details={"server_detail": "automation_id: field required"}
        )

    def read_messages_page(self, dot=None, **kw):
        self.resolve_dot(dot)
        return {"messages": []}

    def close(self):
        pass

    def list_threads(self, dot_name=None, **kw):
        self.resolve_dot(dot_name)
        return {"items": []}

    def environment_status(self, dot_name=None):
        return {"status": self.status}

    def list_computers(self, **kw):
        return {"items": [{"kind": "openai_cloud", "environment_id": "ccarenv_dotworkspace", "status": "connected"}]}


@pytest.fixture
def full(tmp_path, monkeypatch):
    upstream = _Upstream()
    asb = Mock()
    asb.unary.side_effect = AsbRpcError("internal", status_code=500)
    bundle = SimpleNamespace(backend=upstream, asb=asb, ledger=Mock(), quota=Mock(), sessions=Mock(), delegates=Mock())
    d = McpDispatcher(
        resolve_profile(codex_home=tmp_path), client_factory=lambda ctx: bundle, tool_set="full", max_wait_seconds=2
    )
    d.handle_message({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "t", "version": "1"}}})

    def call(name, **args):
        msg = {"id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}}
        return d.handle_message(msg)["result"]

    yield call, upstream
    d.close()


def test_full_tool_set_reports_the_reporters_cases_as_typed_errors(full):
    # The reporter's table: each was a generic retryable backend_error or asb_rpc_error before 0.1.2.
    call, upstream = full
    out = call("dot_read", dot="no-such-dot", limit=1)["structuredContent"]
    assert out["error_code"] == "unknown_id" and "no-such-dot" in out["error"] and "Retry once" not in out["error"]
    out = call("dot_threads", thread_id="nope")["structuredContent"]
    assert out["error_code"] == "unknown_id" and "thread_id='nope'" in out["error"]
    assert out["retryable"] is False and out["status_code"] == 404
    out = call("dot_computer_action", environment_id="nope", action="disconnect")["structuredContent"]
    assert out["error_code"] == "unknown_id" and "environment_id='nope'" in out["error"]
    out = call("dot_automation_action", action="remove", payload={})["structuredContent"]
    assert out["error_code"] == "validation_error" and "automation_id: field required" in out["error"]
    assert out["retryable"] is False
    for tool, extra in (("env_status", {}), ("env_read", {"path": "/etc/hostname"})):
        out = call(tool, target="dot-workspace", **extra)["structuredContent"]
        assert out["error_code"] == "workspace_offline", out
        assert "dot_cloud_computer_action(action='wake')" in out["error"] and out["retryable"] is False
    upstream.status = "connecting"
    out = call("env_read", target="dot-workspace", path="/etc/hostname")["structuredContent"]
    assert out["error_code"] == "cloud_env_connecting" and out["retry_after_s"] == 5


def test_unknown_project_and_delegation_ids_share_unknown_id():
    # dot_project_archive answered validation_error and dot_delegate_cancel delegation_error for the same
    # mistake that dot_project_status and dot_delegate_status call unknown_id.
    from contextlib import nullcontext

    from dot_bridge.delegate import DelegationManager
    from dot_bridge.sessions import ProjectSessionManager

    sessions = ProjectSessionManager.__new__(ProjectSessionManager)
    sessions._get_project_lock = lambda pid: nullcontext()
    sessions.registry = {}
    sessions.list_hint = "Check dot_project_list."
    with pytest.raises(BridgeError) as archived:
        sessions.archive("nope")
    assert archived.value.code == "unknown_id"
    manager = DelegationManager.__new__(DelegationManager)
    manager._lock = threading.Lock()
    manager._records = {}
    with pytest.raises(BridgeError) as cancelled:
        manager.cancel("nope")
    assert cancelled.value.code == "unknown_id"


# --- issue 54: draft leases ---


@pytest.fixture
def leases(tmp_path):
    return env.Environments(tmp_path, FakeBackend(), Compute())


def _no_receipt(leases, monkeypatch, *, draft_on_config):
    real = leases.asb.unary

    def unary(method, request=None, **kw):
        if method.endswith("CreateOnboardingDraft"):
            return {}  # the create answered without a draft or environment id
        if method.endswith("ReadConfig"):
            cfg = {"id": request["environment_config_id"], "is_owner": True}
            if draft_on_config:
                cfg["draft"] = {"revision": 3}
            return {"config": cfg}
        return real(method, request, **kw)

    monkeypatch.setattr(leases.asb, "unary", unary)


@pytest.mark.parametrize("draft_on_config", [False, True])
def test_a_draft_lease_without_a_receipt_keeps_its_error_and_is_released_once_settled(
    leases, monkeypatch, draft_on_config
):
    # The reporter's lease: {"mode": "draft", "state": "cleanup_pending", "create_intent": true} with no draft
    # or environment id. env gc printed it as pending forever and doctor stayed ok:false.
    _no_receipt(leases, monkeypatch, draft_on_config=draft_on_config)
    with pytest.raises(BridgeError) as failure:
        leases.start(draft=True)
    # The start's own error, not the cleanup code that talks about an archive.
    assert failure.value.code == "environment_unverified"
    (worker,) = leases.records()
    cleanup = failure.value.details["cleanup"]
    assert (cleanup["worker"], cleanup["state"], cleanup["error_code"]) == (
        worker,
        "cleanup_pending",
        "cleanup_pending",
    )
    assert cleanup["outcome"] == "unknown" and cleanup["next_call"] == f"dot_bridge env gc --recheck {worker}"
    # A create that timed out could still land, so the lease is judged only after the settle window.
    assert leases.gc()["pending"] == [worker]
    rows = leases.records()
    rows[worker]["create_at"] = rows[worker]["created"] = rows[worker]["created"] - env.DRAFT_SETTLE_S - 1
    leases._save(rows)
    slot = leases._reservation(rows[worker])
    assert slot.holder()
    out = leases.gc()
    if draft_on_config:
        # A draft exists that this lease cannot prove it owns: it stays for the operator.
        assert out["pending"] == [worker] and not leases.asb.discards
    else:
        assert out["released"] == [worker] and not leases.records() and not slot.holder()
        slot.acquire(client="env", session=worker, worker=worker)
        assert slot.release(session=worker, worker=worker, stopped=True, provisioned=False) == "released"
        assert not leases.asb.discards


def test_doctor_recovers_once_the_orphaned_draft_lease_is_released(tmp_path, monkeypatch):
    leases = env.Environments(tmp_path, FakeBackend(), Compute())
    _no_receipt(leases, monkeypatch, draft_on_config=False)
    with pytest.raises(BridgeError):
        leases.start(draft=True)
    rows = leases.records()
    (worker,) = rows
    rows[worker]["create_at"] = rows[worker]["created"] = rows[worker]["created"] - env.DRAFT_SETTLE_S - 1
    leases._save(rows)
    assert env.doctor_environments(tmp_path, leases.backend, leases.asb) == {
        "released": [worker],
        "pending": [],
        "active": [],
    }


def test_managed_first_use_setup_failure_is_a_config_error_with_its_cause(tmp_path, monkeypatch):
    from dot_bridge import cloud_worker_env as cloud
    from dot_bridge.worker_plane import WorkerPool

    pool = WorkerPool.__new__(WorkerPool)
    pool.asb, pool.home = Mock(), tmp_path
    pool._managed_resolution = lambda: cloud.Resolution(
        cloud.BASE_CONFIG_ID, cloud.WORKSPACE_CWD, "fallback:base", "no owned config", needs_setup=True
    )
    failure = BridgeError("Incomplete draft receipt.", code="environment_unverified")
    failure.details = {"cleanup": {"worker": "env-" + "a" * 32, "state": "cleanup_pending"}}
    monkeypatch.setattr(cloud, "ensure_config", Mock(side_effect=failure))
    with pytest.raises(cloud.CloudEnvConfigError) as refused:
        WorkerPool.prepare_managed(pool, offline=False)
    assert refused.value.code == "cloud_env_config_error"
    assert "environment_unverified" in str(refused.value) and "env gc" in str(refused.value)
    assert refused.value.details["cause"] == "environment_unverified"


def test_cloudenv_verify_lists_the_pending_publication_as_a_check_with_its_action(tmp_path):
    # The reporter: ok:false although every listed check was true; publication_pending was unexplained.
    from test_cloud_worker_env import FakeAsb as ConfigAsb
    from test_cloud_worker_env import ready_config

    from dot_bridge import cloud_worker_env as cloud

    service = ConfigAsb([ready_config()])
    pending = cloud._snapshot_pending(tmp_path)
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text("{}", encoding="utf-8")
    report, code = cloud.cloudenv_command(service, tmp_path, "verify")
    assert code == 1 and report["ok"] is False
    assert report["checks"]["snapshot_published"] is False
    assert [k for k, v in report["checks"].items() if not v] == ["snapshot_published"]
    assert "configuration update" in report["action"]
