"""Tests for multi-profile discovery, strict isolation, auth.json reading, and safe refresh.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import json
import socket
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import make_test_jwt, write_auth_json

from dot_bridge.auth import AuthManager, load_auth_file
from dot_bridge.errors import AuthError, ProfileIsolationError, redact_text
from dot_bridge.profiles import discover_profiles, resolve_profile


def test_offline_guard_blocks_external_network() -> None:
    with pytest.raises(socket.gaierror, match="offline"):
        socket.getaddrinfo("chatgpt.com", 443)


def test_discover_profiles_parses_cg_profiles_json(two_profiles_env: dict[str, Path]) -> None:
    profiles = discover_profiles(two_profiles_env["config"])
    by_name = {p.name: p for p in profiles}
    assert "default" in by_name
    assert by_name["alpha"].codex_home == two_profiles_env["alpha"].resolve()
    assert by_name["alpha"].email == "alpha@example.com"
    assert by_name["alpha"].aliases == ("a",)
    assert by_name["beta"].codex_home == two_profiles_env["beta"].resolve()


def test_explicit_missing_codex_home_never_falls_back_to_default(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    with pytest.raises(ProfileIsolationError, match="Refusing to fall back"):
        resolve_profile(codex_home=missing)


def test_missing_env_codex_home_never_falls_back(tmp_path: Path) -> None:
    missing = tmp_path / "missing-env-codex"
    with pytest.raises(ProfileIsolationError, match="CODEX_HOME"):
        resolve_profile(env={"CODEX_HOME": str(missing)})


def test_strict_cross_profile_isolation_blocks_other_profile(two_profiles_env: dict[str, Path]) -> None:
    ctx = resolve_profile(
        codex_home=two_profiles_env["alpha"],
        allow_cross_profile=False,
        strict_profile_mode=True,
        config_path=two_profiles_env["config"],
    )
    assert ctx.name == "alpha"
    # Targeting same profile via alias succeeds.
    same = ctx.resolve_target("a")
    assert same.codex_home == two_profiles_env["alpha"].resolve()

    # Targeting beta without --allow-cross-profile fails loudly.
    with pytest.raises(ProfileIsolationError, match="Cross-profile access"):
        ctx.resolve_target("beta")


def test_cross_profile_opt_in_allows_named_profile(two_profiles_env: dict[str, Path]) -> None:
    ctx = resolve_profile(
        codex_home=two_profiles_env["alpha"],
        allow_cross_profile=True,
        strict_profile_mode=True,
        config_path=two_profiles_env["config"],
    )
    target = ctx.resolve_target("b")
    assert target.name == "beta"
    assert target.codex_home == two_profiles_env["beta"].resolve()


def test_auth_reads_fresh_on_every_call_and_decodes_jwt_claims(tmp_path: Path) -> None:
    home = tmp_path / "fresh"
    write_auth_json(home, email="first@example.com", account_id="acct-1", user_id="u-1", plan_type="pro")
    mgr = AuthManager(home)
    c1 = mgr.read()
    assert c1.account_id == "acct-1"
    assert c1.claims.email == "first@example.com"
    assert c1.claims.chatgpt_plan_type == "pro"
    assert c1.claims.chatgpt_user_id == "u-1"

    # Simulate external Codex CLI rotation on disk.
    write_auth_json(home, email="rotated@example.com", account_id="acct-2", user_id="u-2")
    c2 = mgr.read()
    assert c2.account_id == "acct-2"
    assert c2.claims.email == "rotated@example.com"
    assert c2.access_token != c1.access_token


def test_auth_prefers_codex_app_server_refresh_before_direct_oauth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "codex_refresh"
    expired_exp = int(time.time() - 300)
    write_auth_json(home, account_id="acct-exp", exp=expired_exp)

    calls: list[list[str]] = []

    def fake_rpc(argv: list[str], *, env: dict[str, str], requests: list[dict[str, Any]], timeout: float, **_: Any):
        calls.append(argv)
        assert env["CODEX_HOME"] == str(home)
        assert [r.get("method") for r in requests] == ["initialize", "initialized", "account/read"]
        # Simulate codex app-server updating auth.json with fresh JWT.
        write_auth_json(home, account_id="acct-exp", exp=int(time.time() + 3600))
        return {1: {"id": 1, "result": {}}, 2: {"id": 2, "result": {"account": {"type": "chatgpt"}}}}

    monkeypatch.setattr("dot_bridge.auth.run_app_server_rpc", fake_rpc)
    mgr = AuthManager(home, codex_bin="fake-codex", allow_direct_refresh=False)
    refreshed = mgr.read(refresh_if_expired=True)
    assert len(calls) == 1
    assert not refreshed.claims.is_expired()


def test_auth_refuses_direct_oauth_when_codex_present_without_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "codex_no_direct"
    write_auth_json(home, account_id="acct-exp", exp=int(time.time() - 300))

    def fake_rpc(argv: list[str], **kwargs: Any) -> dict[Any, Any]:
        raise AuthError("codex app-server exited before answering account/read.", code="refresh_app_server_exited")

    monkeypatch.setattr("dot_bridge.auth.run_app_server_rpc", fake_rpc)
    mgr = AuthManager(home, codex_bin="fake-codex", allow_direct_refresh=False)
    with pytest.raises(AuthError, match="allow-direct-refresh"):
        mgr.read(refresh_if_expired=True)


def test_auth_direct_oauth_refresh_atomic_update_under_lock(tmp_path: Path) -> None:
    home = tmp_path / "direct_oauth"
    write_auth_json(home, account_id="acct-direct", exp=int(time.time() - 300), refresh_token="rt_old_1234567890")
    new_jwt = make_test_jwt(email="new@example.com", account_id="acct-direct", exp=int(time.time() + 7200))

    seen_bodies: list[dict[str, Any]] = []
    lock_held_during_request = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal lock_held_during_request
        lock_held_during_request = (home / "auth.lock").exists()
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "access_token": new_jwt,
                "refresh_token": "rt_rotated_9876543210",
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    mgr = AuthManager(home, codex_bin="", allow_direct_refresh=True, http_client=client)
    creds = mgr.read(refresh_if_expired=True)
    assert creds.access_token == new_jwt
    assert creds.refresh_token == "rt_rotated_9876543210"
    assert len(seen_bodies) == 1
    assert seen_bodies[0]["grant_type"] == "refresh_token"
    assert lock_held_during_request is True
    # Verify disk persisted cleanly.
    reloaded = load_auth_file(home)
    assert reloaded.access_token == new_jwt
    client.close()


def test_secret_redaction_scrubs_jwts_and_bearer_tokens() -> None:
    jwt = make_test_jwt()
    raw = f"Authorization: Bearer {jwt} refresh_token=rt_secret_abcdef12345"
    scrubbed = redact_text(raw)
    assert jwt not in scrubbed
    assert "rt_secret_abcdef12345" not in scrubbed
    assert "<redacted>" in scrubbed
