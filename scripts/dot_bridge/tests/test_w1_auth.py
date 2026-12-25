# SPDX-License-Identifier: 0BSD
"""Offline refresh ownership and deadline regressions."""

import time

import httpx
import pytest
from conftest import make_test_jwt, write_auth_json
from test_round10_review import direct

from dot_bridge import auth
from dot_bridge.errors import BackendError, BridgeError
from dot_bridge.upstream import request_deadline


def manager(home, handler):
    return auth.AuthManager(
        home,
        codex_bin="",
        desktop_wait_seconds=0,
        allow_direct_refresh=True,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


@pytest.mark.parametrize("when", ["during_request", "before_first_replace", "between_writes", "before_last_replace"])
@pytest.mark.parametrize("new_account", [True, False])
def test_h01_external_login_wins(tmp_path, monkeypatch, when, new_account):
    write_auth_json(tmp_path)
    original = auth.load_auth_file(tmp_path)
    latest = []

    def replace():
        opts = {"account_id": "other", "user_id": "new"} if new_account else {}
        write_auth_json(tmp_path, exp=int(time.time()) + 8000, refresh_token="external", **opts)
        latest.append(auth.load_auth_file(tmp_path))

    def handler(request):
        if when == "during_request":
            replace()
        return httpx.Response(
            200, json={"refresh_token": "rotation", "access_token": make_test_jwt(exp=int(time.time()) + 7200)}
        )

    write = auth._atomic_write_json
    attempts = 0

    def interleave(path, raw):
        nonlocal attempts
        attempts += 1
        if (when == "before_first_replace" and attempts == 1) or (when == "before_last_replace" and attempts == 2):
            replace()
        write(path, raw)
        if when == "between_writes" and attempts == 1:
            replace()

    monkeypatch.setattr(auth, "_atomic_write_json", interleave)
    with pytest.raises(BridgeError):
        manager(tmp_path, handler).refresh(previous_access_token=original.access_token)
    assert len(latest) == 1 and auth.load_auth_file(tmp_path) == latest[0]


@pytest.mark.parametrize("change", ["account", "id_user", "access_user", "expired", "partial_conflict"])
def test_h02_independent_owner_and_expiry(tmp_path, change):
    write_auth_json(tmp_path)
    current = auth.load_auth_file(tmp_path)
    reply = {"refresh_token": "rotation", "access_token": make_test_jwt(exp=int(time.time()) + 7200)}
    if change == "account":
        reply["id_token"] = make_test_jwt(account_id="other")
    if change == "id_user":
        reply["id_token"] = make_test_jwt(user_id="other")
    if change == "access_user":
        reply["access_token"] = make_test_jwt(user_id="other")
    if change == "expired":
        reply["access_token"] = make_test_jwt(exp=1)
    if change == "partial_conflict":
        del reply["access_token"]
        reply["id_token"] = make_test_jwt(user_id="other")
    with pytest.raises(BackendError):
        direct(tmp_path, reply)
    after = auth.load_auth_file(tmp_path)
    assert after.access_token == current.access_token
    assert after.refresh_token == ("rotation" if change == "expired" else current.refresh_token)


@pytest.mark.parametrize("bounded", [True, False])
def test_h03_rejected_access_rotates_once(tmp_path, bounded):
    write_auth_json(tmp_path)
    current = auth.load_auth_file(tmp_path)
    count = 0

    def handler(request):
        nonlocal count
        count += 1
        return httpx.Response(200, json={"access_token": current.access_token, "refresh_token": "rotated"})

    mgr = manager(tmp_path, handler)
    from contextlib import nullcontext

    with request_deadline(time.monotonic() + 5) if bounded else nullcontext(), pytest.raises(BridgeError):
        mgr.refresh(previous_access_token=current.access_token)
    assert count == 1
    assert auth.load_auth_file(tmp_path).refresh_token == "rotated"
    assert auth.load_auth_file(tmp_path).last_refresh_days is None
    assert auth.load_refresh_report(tmp_path)["status"] == "failed"


@pytest.mark.parametrize("elapsed", [0.6, 1.2])
def test_h04_cutoff_limits_rpc_and_desktop_poll(tmp_path, monkeypatch, elapsed):
    from unittest.mock import Mock

    write_auth_json(tmp_path)
    previous = auth.load_auth_file(tmp_path).access_token
    mgr = auth.AuthManager(tmp_path, codex_bin="", app_server_timeout=15, desktop_wait_seconds=5)
    clock = [10.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))
    mgr._codex_candidates = Mock(return_value=([auth.CodexCandidate("mock", "path")] * 2, None))
    waits = []

    def rpc(argv, **kw):
        waits.append(kw["timeout"])
        clock[0] += elapsed
        return {}

    monkeypatch.setattr(auth, "run_app_server_rpc", rpc)
    with request_deadline(11), pytest.raises(BridgeError) as err:
        mgr._refresh_strategies(previous, "unauthorized_recovery")
    # The cut-off starts no further step. A program that was started keeps its own time, or its new key is lost.
    assert waits == [15.0] and clock[0] <= max(11.0, 10.0 + elapsed)
    assert err.value.status_code == 504


@pytest.mark.parametrize("code,expected", [("token_expired", "forbidden"), ("account_suspended", "account_restricted")])
def test_h05_long_structured_reply_precedes_proxy_header(code, expected):
    from dot_bridge.upstream import classify_403

    for length in (50, 8500):
        response = httpx.Response(
            403, json={"error": {"message": "a" * length, "code": code}}, headers={"cf-ray": "example"}
        )
        assert classify_403(response) == expected


def test_h05_oversized_json_does_not_guess_from_proxy_header():
    from dot_bridge.upstream import classify_403

    response = httpx.Response(
        403, json={"error": {"message": "a" * 300000, "code": "token_expired"}}, headers={"cf-ray": "example"}
    )
    assert classify_403(response) == "forbidden"


def test_h05_structured_diagnosis_even_when_message_quotes_html():
    from dot_bridge.upstream import classify_403

    response = httpx.Response(
        403,
        json={"error": {"message": "received <html> elsewhere" + "z" * 8500, "code": "token_expired"}},
        headers={"cf-ray": "example"},
    )
    assert classify_403(response) == "forbidden"


def test_h02_expired_replacement_identity_cannot_replace_working_pair(tmp_path):
    write_auth_json(tmp_path)
    previous = auth.load_auth_file(tmp_path)
    with pytest.raises(BackendError):
        direct(
            tmp_path,
            dict(
                access_token=make_test_jwt(exp=int(time.time()) + 7200),
                id_token=make_test_jwt(exp=1),
                refresh_token="rotation",
            ),
        )
    after = auth.load_auth_file(tmp_path)
    assert after.access_token == previous.access_token
    assert after.refresh_token == "rotation"


def test_h05_streamed_error_limits_bytes(tmp_path):
    from dot_bridge.errors import UpstreamForbidden
    from dot_bridge.upstream import check_status

    def chunks():
        yield b"{" + b" " * 140000
        pytest.fail("read past the diagnosis limit")

    response = httpx.Response(403, headers={"cf-ray": "test", "content-type": "application/json"}, content=chunks())
    with pytest.raises(UpstreamForbidden) as caught:
        check_status(auth.AuthManager(tmp_path), response)
    assert caught.value.code == "forbidden"


def test_h03_only_rotation_is_published_for_rejected_access(tmp_path, monkeypatch):
    from unittest.mock import Mock

    write_auth_json(tmp_path)
    original = auth.load_auth_file(tmp_path)
    save = Mock(wraps=auth._atomic_write_json)
    monkeypatch.setattr(auth, "_atomic_write_json", save)
    with pytest.raises(BridgeError) as caught:
        direct(
            tmp_path,
            dict(
                access_token=original.access_token,
                refresh_token="rotation",
                id_token=make_test_jwt(exp=int(time.time()) + 7200),
            ),
        )
    assert caught.value.code == "refresh_failed"
    assert save.call_count == 1


@pytest.mark.parametrize("expires", ["1", True])
def test_h02_invalid_access_expiry_is_not_treated_as_absent(tmp_path, expires):
    write_auth_json(tmp_path)
    previous = auth.load_auth_file(tmp_path)
    with pytest.raises(BackendError):
        direct(tmp_path, dict(access_token=make_test_jwt(exp=expires), refresh_token="rotation"))
    after = auth.load_auth_file(tmp_path)
    assert previous.access_token == after.access_token and after.refresh_token == "rotation"
