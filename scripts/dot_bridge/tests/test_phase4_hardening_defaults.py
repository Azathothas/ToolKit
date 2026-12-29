# SPDX-License-Identifier: 0BSD
"""Offline tests for Phase 4B security hardening, ban-risk hygiene, dynamic defaults, and SPOF elimination."""

from __future__ import annotations

import datetime as dt
import http.client
import json
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from conftest import make_test_jwt, write_auth_json

from dot_bridge.analytics import (
    AnalyticsLedger,
    ModelCapabilityResolver,
    QuotaInspector,
    parse_codex_rate_limit_headers,
)
from dot_bridge.asb import AsbClient
from dot_bridge.auth import AuthManager, extract_claims
from dot_bridge.backend import DotsBackendClient
from dot_bridge.cli import main as cli_main
from dot_bridge.errors import (
    AuthError,
    BackendError,
    ThreadNotFoundError,
    UsageLimitExceededError,
    redact_text,
)
from dot_bridge.http_server import (
    HttpGatewayConfig,
    TokenPrincipal,
    create_http_server,
    hash_token,
)
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import resolve_profile
from dot_bridge.runtime_env import (
    detect_codex_desktop_version,
    find_codex_binary,
    make_httpx_client,
    resolve_iana_timezone,
)
from dot_bridge.sessions import ProjectSessionManager, parse_context_window_arg
from dot_bridge.ws import wait_for_dot_reply


def test_expanded_secret_and_pii_redactor() -> None:
    sk_proj = "sk-proj-" + "B" * 44
    sk_plain = "sk-" + "C" * 44
    ghp = "ghp_" + "D" * 38
    gh_pat = "github_pat_" + "E" * 30
    sample = (
        f"Authorization: Bearer tok1234567890 key={sk_proj} alt={sk_plain} "
        f"gh={ghp} pat={gh_pat} email=dev.user@example.com "
        "chatgpt-account-id: acct-999 x-openai-actor-authorization: secret-actor "
        "proxy-authorization: Basic Zm9vOmJhcg== disk-space sk-short"
    )
    redacted = redact_text(sample)
    for leak in (sk_proj, sk_plain, ghp, gh_pat, "dev.user@example.com", "acct-999", "secret-actor", "Zm9vOmJhcg=="):
        assert leak not in redacted
    # Benign tokens must remain intact.
    assert "disk-space" in redacted
    assert "sk-short" in redacted


def test_oauth_refresh_skew_codex_body_terminal_vs_transient_and_plan_expiry(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    soon_exp = int(time.time()) + 200  # Inside 300s proactive refresh skew!
    active_until = (dt.datetime.now(dt.UTC) + dt.timedelta(days=4)).isoformat()
    jwt_soon = make_test_jwt(
        exp=soon_exp,
        extra_auth={"chatgpt_subscription_active_until": active_until, "chatgpt_residency_requirement": "us"},
    )
    write_auth_json(home, access_token=jwt_soon, refresh_token="rt-initial-secret")

    claims = extract_claims(jwt_soon)
    days = claims.plan_days_remaining()
    assert days is not None and 2.5 <= days <= 4.5
    assert claims.chatgpt_residency_requirement == "us"

    captured_requests: list[tuple[dict[str, str], dict[str, Any]]] = []
    fresh_jwt = make_test_jwt(exp=int(time.time()) + 3600)

    def ok_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append((dict(request.headers), json.loads(request.content.decode())))
        # Intentionally omit refresh_token to verify old refresh_token is preserved!
        return httpx.Response(200, json={"access_token": fresh_jwt})

    provider = AuthManager(
        home,
        allow_direct_refresh=True,
        codex_bin="__nonexistent__",
        http_client=httpx.Client(transport=httpx.MockTransport(ok_handler)),
    )
    snap = provider.read()
    assert snap.access_token == fresh_jwt
    assert snap.refresh_token == "rt-initial-secret"
    assert len(captured_requests) == 1
    hdrs, body = captured_requests[0]
    assert body["refresh_reason"] == "proactive_expiry"
    assert body["grant_type"] == "refresh_token"
    assert hdrs.get("originator") == "codex_cli_rs"
    assert "codex_cli_rs/" in hdrs.get("user-agent", "")
    assert "python-httpx" not in hdrs.get("user-agent", "").lower()

    # Terminal OAuth error (`refresh_token_reused`) -> AuthError(code="reauth_required").
    write_auth_json(home, access_token=jwt_soon, refresh_token="rt-bad")
    term_provider = AuthManager(
        home,
        allow_direct_refresh=True,
        codex_bin="__nonexistent__",
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(401, json={"error": {"code": "refresh_token_reused"}})
            )
        ),
    )
    with pytest.raises(AuthError) as exc_info:
        term_provider.read()
    assert exc_info.value.code == "reauth_required"

    # Transient 503 OAuth error -> BackendError (not permanent AuthError!) once the token is expired.
    # Inside the proactive window a transient failure keeps the still-valid token (test_auth_resilience.py).
    write_auth_json(home, access_token=make_test_jwt(exp=int(time.time()) - 10), refresh_token="rt-bad")
    trans_provider = AuthManager(
        home,
        allow_direct_refresh=True,
        codex_bin="__nonexistent__",
        http_client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(503, text="Service Unavailable"))
        ),
    )
    with pytest.raises(BackendError):
        trans_provider.read()


def test_duration_based_quota_windows_and_passive_codex_headers(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home)

    # Weekly window in primary_window slot (604800s > 21600s) MUST classify as weekly_window, not five_hour_window!
    def wham_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/backend-api/wham/usage":
            return httpx.Response(
                200,
                json={
                    "plan_type": "plus",
                    "rate_limit": {
                        "primary_window": {"used_percent": 42, "limit_window_seconds": 604800},
                        "secondary_window": {"used_percent": 15, "limit_window_seconds": 18000},
                    },
                },
            )
        return httpx.Response(404)

    backend_wham = DotsBackendClient(
        AuthManager(home), http_client=httpx.Client(transport=httpx.MockTransport(wham_handler))
    )
    failing_asb = Mock()
    failing_asb.read_account_rate_limits.side_effect = BackendError("asb down")
    preflight_wham = QuotaInspector(backend_wham, failing_asb, AnalyticsLedger(home)).preflight(use_cache=False)
    assert preflight_wham["weekly_window"]["used_percent"] == 42.0
    assert preflight_wham["five_hour_window"]["used_percent"] == 15.0

    # Passive x-codex-* header parser ignores imagegen* and routes by duration minutes.
    assert (
        parse_codex_rate_limit_headers({"x-codex-active-limit": "imagegen_daily", "x-codex-primary-used-percent": "99"})
        is None
    )
    parsed_hdr = parse_codex_rate_limit_headers(
        {
            "x-codex-active-limit": "codex",
            "x-codex-primary-used-percent": "27",
            "x-codex-primary-window-minutes": "300",
            "x-codex-secondary-used-percent": "61",
            "x-codex-secondary-window-minutes": "10080",
        }
    )
    assert parsed_hdr is not None
    assert parsed_hdr["slots"]["five_hour"]["used_percent"] == 27.0
    assert parsed_hdr["slots"]["weekly"]["used_percent"] == 61.0

    # Passive x-codex-* header capture on backend client enriches QuotaInspector when wham/asb fail.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/backend-api/tbo":
            return httpx.Response(
                200,
                json={"items": []},
                headers={
                    "x-codex-active-limit": "codex",
                    "x-codex-primary-used-percent": "27",
                    "x-codex-primary-window-minutes": "300",
                    "x-codex-secondary-used-percent": "61",
                    "x-codex-secondary-window-minutes": "10080",
                },
            )
        if request.url.path == "/backend-api/tbo/primary":
            return httpx.Response(
                200,
                json={"id": "d1"},
                headers={
                    "x-codex-active-limit": "imagegen_daily",
                    "x-codex-primary-used-percent": "99",
                    "x-codex-primary-window-minutes": "300",
                },
            )
        return httpx.Response(500, text="boom")

    backend = DotsBackendClient(
        AuthManager(home),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    backend.list_dots()
    # imagegen* active-limit must NOT overwrite codex headers!
    backend.get_primary_dot()
    passive = backend.get_last_codex_rate_limit_headers()
    assert passive is not None
    passive_hdrs, _ts = passive
    assert passive_hdrs["x-codex-primary-used-percent"] == "27"

    inspector = QuotaInspector(backend, failing_asb, AnalyticsLedger(home))
    snap = inspector.preflight(use_cache=False)
    assert snap["five_hour_window"]["used_percent"] == 27.0
    assert snap["weekly_window"]["used_percent"] == 61.0
    assert snap["source"] == "x_codex_headers"


def test_backend_and_asb_retry_after_fail_fast_cloudflare_52x_and_sse_content_type(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home)

    # 1. Backend retries Cloudflare 522 then succeeds.
    attempts = {"n": 0}

    def cf_handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(522, text="Origin timed out")
        return httpx.Response(200, json={"items": []})

    b1 = DotsBackendClient(
        AuthManager(home),
        http_client=httpx.Client(transport=httpx.MockTransport(cf_handler)),
        sleep_fn=lambda _: None,
    )
    assert b1.list_dots() == []
    assert attempts["n"] == 2

    # 2. Backend fails fast with UsageLimitExceededError(retry_after=...) on 429 with large Retry-After.
    b2 = DotsBackendClient(
        AuthManager(home),
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(429, headers={"Retry-After": "999999"}, json={"error": "usage_limit_reached"})
            )
        ),
        sleep_fn=lambda _: None,
    )
    with pytest.raises(UsageLimitExceededError) as u_exc:
        b2.list_dots()
    assert u_exc.value.retry_after == 86400.0  # Capped at 24h.

    # 3. Backend accepts missing Content-Type on live SSE, rejects explicit text/html.
    b3 = DotsBackendClient(
        AuthManager(home),
        http_client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b'data: {"ok":true}\n\n'))
        ),
    )
    assert list(b3.iter_room_live_sse("r-1")) == [{"ok": True}]

    b4 = DotsBackendClient(
        AuthManager(home),
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, headers={"content-type": "text/html"}, text="<html>login</html>")
            )
        ),
    )
    with pytest.raises(BackendError, match="unexpected Content-Type"):
        list(b4.iter_room_live_sse("r-1"))

    # 4. ASB 429 with Retry-After raises UsageLimitExceededError with retry_after.
    asb_429 = AsbClient(
        AuthManager(home),
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(429, headers={"Retry-After": "120"}, text="quota exhausted")
            )
        ),
    )
    with pytest.raises(UsageLimitExceededError) as a_exc:
        asb_429.list_models()
    assert a_exc.value.retry_after == 120.0


def test_dynamic_model_resolver_context_window_effort_and_zero_spof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Mock ASB client advertising two models with different context windows and reasoning efforts.
    mock_asb = Mock()
    mock_asb.list_models.return_value = {
        "models": [
            {
                "id": "gpt-6.2-sol",
                "isDefault": True,
                "contextWindow": 872000,
                "supportedReasoningEfforts": ["low", "medium", "high"],
            },
            {
                "id": "gpt-mini-fast",
                "contextWindow": 200000,
                "supportedReasoningEfforts": ["low", "high"],  # Intentionally omits "medium"
            },
        ]
    }
    monkeypatch.delenv("DOT_BRIDGE_CONTEXT_WINDOW", raising=False)
    monkeypatch.delenv("DOT_BRIDGE_MODEL", raising=False)
    monkeypatch.delenv("DOT_BRIDGE_EFFORT", raising=False)

    resolver = ModelCapabilityResolver(backend=None, asb=mock_asb, cache_ttl=60.0)

    # Default picks default model + max offered context window (872000) + medium effort!
    m, eff, cw = resolver.resolve()
    assert m == "gpt-6.2-sol"
    assert eff == "medium"
    assert cw == 872000

    # Opt-out via "default" leaves modelContextWindow omitted (None).
    m2, eff2, cw2 = resolver.resolve(context_window="default")
    assert cw2 is None
    assert eff2 == "medium"

    # Opt-out via env var DOT_BRIDGE_CONTEXT_WINDOW=default.
    monkeypatch.setenv("DOT_BRIDGE_CONTEXT_WINDOW", "default")
    _, _, cw3 = resolver.resolve()
    assert cw3 is None
    monkeypatch.delenv("DOT_BRIDGE_CONTEXT_WINDOW", raising=False)

    # Graceful effort degradation when model does not advertise "medium".
    m4, eff4, cw4 = resolver.resolve(model="gpt-mini-fast")
    assert m4 == "gpt-mini-fast"
    assert eff4 == "low"
    assert cw4 == 200000

    # Zero SPOF: when discovery raises, resolver still returns safe defaults without crashing.
    broken_asb = Mock()
    broken_asb.list_models.side_effect = RuntimeError("network offline")
    fallback_resolver = ModelCapabilityResolver(asb=broken_asb, backend=None)
    fm, feff, fcw = fallback_resolver.resolve()
    assert fm and feff == "medium" and fcw is None

    assert parse_context_window_arg("default") == "default"
    assert parse_context_window_arg("872000") == 872000
    assert parse_context_window_arg(None) is None


def test_http_gateway_error_envelopes_status_mapping_request_id_and_sse_keepalive(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home)
    pctx = resolve_profile(codex_home=home, strict_profile_mode=True)

    sse_started = threading.Event()

    state: dict[str, Any] = {"err": None, "slow": False}

    class _FakeBundle:
        def __init__(self) -> None:
            self.asb = self
            self.backend = self
            self.auth = Mock()
            self.auth.read.return_value.account_id = "phase4-fixture"
            self.ledger = AnalyticsLedger(home)

        def list_models(self) -> dict[str, Any]:
            if state["err"]:
                raise state["err"]
            return {"models": [{"id": "gpt-6.2-sol"}]}

        def get_wham_models(self, **_kwargs: Any) -> dict[str, Any]:
            if state["err"]:
                raise state["err"]
            return {"models": [{"slug": "gpt-6.2-sol", "context_window": 272000, "max_context_window": 872000}]}

    # Generation runs on the subagent plane: a real WorkerPool over the scripted ASB.
    from test_worker_plane import FakeAsb, FakeBackend, make_pool

    fake_asb = FakeAsb()
    original_add = fake_asb.add_user_message

    def add_user_message(tid: str, text: str, **kw: Any) -> Any:
        if state["err"]:
            raise state["err"]
        if state["slow"]:
            sse_started.set()
            fake_asb.script = lambda thread, turn, text: []
        return original_add(tid, text, **kw)

    fake_asb.add_user_message = add_user_message
    dispatcher = McpDispatcher(pctx, client_factory=lambda ctx: _FakeBundle())
    token = "tok-phase4-test"
    cfg = HttpGatewayConfig(
        host="127.0.0.1",
        port=0,
        principals=(TokenPrincipal(principal_id="t", token_sha256=hash_token(token)),),
        sse_keepalive_seconds=0.1,
        confirm_wait_seconds=0.1,
        worker_pool_factory=lambda pctx, bundle: make_pool(
            pctx.codex_home, FakeBackend(), fake_asb, allow_codex_credits=True
        ),
        # The subagent plane (Codex credits) is an explicit opt-in; the default is worker.
        default_plane="subagent",
        allow_codex_credits=True,
    )
    server = create_http_server(dispatcher, cfg)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:

        def _req(
            method: str, path: str, *, body: str | None = None, headers: dict[str, str] | None = None
        ) -> tuple[int, Any, dict[str, Any]]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(method, path, body=body, headers=headers or {})
                resp = conn.getresponse()
                raw = resp.read().decode()
                return resp.status, resp.headers, json.loads(raw)
            finally:
                conn.close()

        # 1. 401 returns standardized OpenAI error envelope + echoed X-Request-Id + X-Should-Retry: false.
        st1, hdr1, body1 = _req("GET", "/v1/models", headers={"X-Request-Id": "req-abc-123"})
        assert st1 == 401
        assert hdr1.get("X-Request-Id") == "req-abc-123"
        assert hdr1.get("X-Should-Retry") == "false"
        assert body1["error"]["code"] == "missing_bearer_token"
        assert body1["error"]["type"] == "authentication_error"

        assert "gateway token" in body1["error"]["message"]
        for path, headers in [
            ("/v1/models", {"Authorization": "Bearer stale"}),
            ("/v1/messages", {"x-api-key": "stale"}),
        ]:
            status, headers_out, payload = _req("POST" if path.endswith("messages") else "GET", path, headers=headers)
            assert status == 401 and headers_out.get("X-Should-Retry") == "false"
            assert "gateway operator" in payload["error"]["message"]

        # 2. Typed BridgeError mapping: UsageLimitExceededError -> 429 + Retry-After.
        chat_body = json.dumps({"model": "gpt-6.2-sol", "messages": [{"role": "user", "content": "hi"}]})
        auth_hdrs = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        state["err"] = UsageLimitExceededError("quota spent", retry_after=75.0)
        st2, hdr2, body2 = _req("POST", "/v1/chat/completions", body=chat_body, headers=auth_hdrs)
        assert st2 == 429
        assert hdr2.get("Retry-After") == "75"
        assert hdr2.get("X-Request-Id")  # Minted when omitted.
        assert body2["error"]["type"] == "rate_limit_error"

        # 3. ThreadNotFoundError -> 404.
        state["err"] = ThreadNotFoundError("no such thread")
        st3, _hdr3, body3 = _req("POST", "/v1/chat/completions", body=chat_body, headers=auth_hdrs)
        assert st3 == 404
        assert body3["error"]["type"] == "not_found_error"

        # 4. SSE keep-alive heartbeat emitted and abrupt client disconnect cancels turn!
        state["err"] = None
        state["slow"] = True
        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        payload = json.dumps({"model": "gpt-6.2-sol", "stream": True, "messages": [{"role": "user", "content": "hi"}]})
        conn2.request(
            "POST",
            "/v1/chat/completions",
            body=payload,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        r4 = conn2.getresponse()
        assert r4.status == 200
        assert sse_started.wait(timeout=2.0)
        chunk = r4.read(14)
        assert b": keep-alive" in chunk
        r4.close()
        conn2.close()
        deadline = time.monotonic() + 2.5
        while not fake_asb.interrupts and time.monotonic() < deadline:
            time.sleep(0.05)
        assert fake_asb.interrupts, "an abrupt client disconnect interrupts the worker turn"
    finally:
        server.shutdown()
        server.server_close()


def test_runtime_env_fanout_jitter_poll_floor_and_doctor_advisories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # HTTP/2 client initializes cleanly.
    c = make_httpx_client(timeout=5.0)
    c.close()

    # Windows TZ -> IANA mapping.
    assert resolve_iana_timezone(windows_tz_name="Nepal Standard Time") == "Asia/Kathmandu"
    assert resolve_iana_timezone(windows_tz_name="Pacific Standard Time") == "America/Los_Angeles"

    # Desktop version detection never crashes and returns dotted version string.
    ver = detect_codex_desktop_version()
    assert isinstance(ver, str) and "." in ver

    # find_codex_binary respects avoid_paths self-recursion guard.
    fake_bin = tmp_path / "codex_shim.exe"
    fake_bin.write_text("shim", encoding="utf-8")
    monkeypatch.setenv("CODEX_BIN", str(fake_bin))
    found = find_codex_binary(avoid_paths=[fake_bin])
    assert found is None or Path(found).resolve() != fake_bin.resolve()
    monkeypatch.delenv("CODEX_BIN", raising=False)

    # 1.5s poll floor in wait_for_dot_reply.
    sleeps: list[float] = []
    home = tmp_path / "codex"
    write_auth_json(home)
    calls = {"n": 0}

    def poll_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/backend-api/celsius/ws/user":
            return httpx.Response(503)
        if request.url.path == "/backend-api/messaging/rooms/r-1/messages":
            calls["n"] += 1
            items = (
                [{"id": "m2", "role": "assistant", "created_at": "2026-01-01T00:00:02Z", "content": {"text": "done"}}]
                if calls["n"] >= 2
                else []
            )
            return httpx.Response(200, json={"items": items})
        return httpx.Response(200, json={})

    backend = DotsBackendClient(
        AuthManager(home), http_client=httpx.Client(transport=httpx.MockTransport(poll_handler))
    )
    replies = wait_for_dot_reply(
        backend,
        dot={"id": "d-1", "display_name": "Demo"},
        room_id="r-1",
        after="m1",
        wait_seconds=30.0,
        names={},
        initial_poll_interval=0.2,  # Below 1.5s floor!
        use_websocket=False,
        sleep_fn=lambda s: sleeps.append(s),
    )
    assert len(replies) == 1
    assert sleeps and sleeps[0] >= 1.2  # 1.5s floor with +/-15% jitter (always >= 1.275s, well above 0.2s)

    # Fanout stagger jitter respects DOT_BRIDGE_FANOUT_JITTER_MS.
    sleep_calls: list[float] = []
    monkeypatch.setenv("DOT_BRIDGE_FANOUT_JITTER_MS", "250")
    monkeypatch.setattr("dot_bridge.sessions.time.sleep", lambda s: sleep_calls.append(s))
    mgr = ProjectSessionManager(backend, asb=Mock())
    mgr.run = Mock(return_value={"project_id": "p", "status": "completed", "text": "ok", "usage": {}})  # type: ignore[method-assign]
    out = mgr.fanout([{"project_id": "p1", "prompt": "a"}, {"project_id": "p2", "prompt": "b"}], max_workers=2)
    assert len(out["results"]) == 2
    assert any(s > 0 for s in sleep_calls)

    # doctor reports runtime capabilities + high-risk flag advisories + expiring plan advisory.
    expiring_until = (dt.datetime.now(dt.UTC) + dt.timedelta(days=3)).isoformat()
    write_auth_json(home, access_token=make_test_jwt(extra_auth={"chatgpt_subscription_active_until": expiring_until}))
    rc = cli_main(["--allow-cross-profile", "--allow-direct-refresh", "doctor", "--json", "--codex-home", str(home)])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert "runtime" in doc and "http2_available" in doc["runtime"]
    assert any("--allow-cross-profile" in a for a in doc.get("advisories", []))
    assert any("--allow-direct-refresh" in a for a in doc.get("advisories", []))
    assert any("expires in" in a for a in doc.get("advisories", []))


def test_review_regressions_pem_id_token_default_cw_acp_and_negative_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dot_bridge.acp import AcpAdapter
    from dot_bridge.asb import RPC_METHODS
    from dot_bridge.delegate import DelegationManager
    from dot_bridge.runtime_env import detect_codex_cli_version

    # 1. PEM private key redaction.
    pem_hdr = "-----BEGIN " + "RSA PRIVATE KEY-----"
    pem_ftr = "-----END " + "RSA PRIVATE KEY-----"
    pem = f"prefix {pem_hdr}\nMIIEpAIBAAKCAQEAtestsecret\n{pem_ftr} suffix"
    redacted_pem = redact_text(pem)
    assert "MIIEpAIBAAKCAQEAtestsecret" not in redacted_pem
    assert "<redacted-private-key>" in redacted_pem

    # 2. extract_claims merges id_token chatgpt_subscription_active_until when access_token has non-empty auth dict.
    active_until = (dt.datetime.now(dt.UTC) + dt.timedelta(days=5)).isoformat()
    acc_tok = make_test_jwt(account_id="acct-acc", plan_type="team")  # Non-empty auth dict, NO active_until.
    id_tok = make_test_jwt(
        account_id="acct-id",
        plan_type="team",
        extra_auth={"chatgpt_subscription_active_until": active_until},
    )
    merged_claims = extract_claims(acc_tok, id_tok)
    assert merged_claims.chatgpt_account_id == "acct-acc"
    assert merged_claims.chatgpt_subscription_active_until == active_until
    days = merged_claims.plan_days_remaining()
    assert days is not None and 4.0 <= days <= 5.5

    # 3. _SEMVER_RE.fullmatch rejects trailing header-injection junk on env overrides.
    monkeypatch.setenv("DOT_BRIDGE_CODEX_CLI_VERSION", "0.177.0\r\nX-Injected: 1")
    assert "\r" not in detect_codex_cli_version() and "X-Injected" not in detect_codex_cli_version()
    monkeypatch.delenv("DOT_BRIDGE_CODEX_CLI_VERSION", raising=False)

    # 4. ModelCapabilityResolver uses short negative TTL for empty catalog and recovers cleanly.
    flaky_asb = Mock()
    flaky_asb.list_models.side_effect = [
        RuntimeError("transient outage"),
        {"models": [{"id": "gpt-6.2-sol", "contextWindow": 872000, "supportedReasoningEfforts": ["medium"]}]},
    ]
    res = ModelCapabilityResolver(backend=None, asb=flaky_asb, cache_ttl=300.0)
    res.empty_cache_ttl = 0.01
    assert res.get_catalog() == []
    time.sleep(0.02)
    _, _, cw_recovered = res.resolve()
    assert cw_recovered == 872000

    # 5. --context-window default opt-out MUST NOT be re-expanded to 872000 in sessions.py or delegate.py!
    home = tmp_path / "codex_optout"
    write_auth_json(home)
    seen_prewarms: list[dict[str, Any]] = []

    def asb_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        method = body["method"]
        if method == RPC_METHODS["LIST_MODELS"]:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "values": [
                            {
                                "id": "gpt-6.2-sol",
                                "contextWindow": 872000,
                                "supportedReasoningEfforts": ["low", "medium", "high"],
                            }
                        ]
                    }
                },
            )
        if method == RPC_METHODS["PREWARM"]:
            seen_prewarms.append(body["request"])
            return httpx.Response(200, json={"thread": {"id": f"thr-{len(seen_prewarms)}"}})
        if method == RPC_METHODS["ADD_USER_MESSAGE"]:
            return httpx.Response(200, json={"turn": {"id": "turn-1"}})
        if method == RPC_METHODS["ATTACH"]:
            lines = [
                json.dumps({"result": {"notification": {"itemAgentMessageDelta": {"params": {"delta": "OK"}}}}}),
                json.dumps(
                    {
                        "result": {
                            "notification": {
                                "turnCompleted": {
                                    "params": {"turn": {"id": "turn-1", "status": "TURN_STATUS_COMPLETED"}}
                                }
                            }
                        }
                    }
                ),
            ]
            return httpx.Response(200, content=("\n".join(lines) + "\n").encode("utf-8"))
        if method == RPC_METHODS["ARCHIVE_THREAD"]:
            return httpx.Response(200, json={})
        return httpx.Response(200, json={})

    backend = DotsBackendClient(
        AuthManager(home),
        http_client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"models": []}))),
    )
    asb_client = AsbClient(AuthManager(home), http_client=httpx.Client(transport=httpx.MockTransport(asb_handler)))
    smgr = ProjectSessionManager(backend, asb_client, allow_codex_credits=True)
    smgr.run("p-optout", "hi", plane="subagent", context_window="default", ephemeral=True)
    assert "modelContextWindow" not in seen_prewarms[-1]

    dmgr = DelegationManager(backend, asb_client, allow_codex_credits=True)
    dmgr.delegate("hi", mode="subagent", model_context_window="default", wait=True)
    assert "modelContextWindow" not in seen_prewarms[-1]

    # 6. AcpAdapter with default_effort=None succeeds on session/new + session/prompt (never "None"!).
    acp = AcpAdapter(backend, asb_client, default_mode="subagent", default_effort=None, allow_codex_credits=True)
    new_resp = acp.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"contextWindow": "default"}}
    )
    assert new_resp is not None and "result" in new_resp
    sid = new_resp["result"]["sessionId"]
    prompt_resp = acp.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "session/prompt", "params": {"sessionId": sid, "prompt": "hello"}}
    )
    assert prompt_resp is not None and prompt_resp["result"]["stopReason"] == "end_turn"
    assert "modelContextWindow" not in seen_prewarms[-1]
