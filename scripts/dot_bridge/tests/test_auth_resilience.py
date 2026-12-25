# SPDX-License-Identifier: 0BSD
"""Token refresh resilience: single flight, proactive window, the reported ladder, server clock.

Fake clock only; `run_app_server_rpc` is the seam for codex app-server, except where a real
scripted child proves the stdio handshake itself."""

from __future__ import annotations

import email.utils
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import make_test_jwt, write_auth_json

from dot_bridge import auth as auth_mod
from dot_bridge import runtime_env
from dot_bridge.auth import AuthManager, load_auth_file, load_refresh_report, run_app_server_rpc
from dot_bridge.errors import AuthError, BackendError
from dot_bridge.runtime_env import CodexCandidate, codex_candidates, locate_refresh_codex

T0 = 2_000_000_000.0
OK_REPLIES = {1: {"id": 1, "result": {}}, 2: {"id": 2, "result": {"account": {"type": "chatgpt"}}}}


class FakeClock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _codex_rotates(home: Path, calls: list[str], *, exp: int, gate: threading.Event | None = None, iat=None):
    def fake_rpc(argv: list[str], *, env: dict[str, str], requests: list[dict[str, Any]], timeout: float, **_: Any):
        calls.append(argv[0])
        assert argv[1:] == ["app-server"] and env["CODEX_HOME"] == str(home)
        assert requests[-1] == {"id": 2, "method": "account/read", "params": {"refreshToken": True}}
        if gate is not None:
            gate.wait(5)
        token = make_test_jwt(exp=exp)
        if iat is not None:
            token = _with_iat(exp, iat)
        write_auth_json(home, access_token=token)
        return OK_REPLIES

    return fake_rpc


def _with_iat(exp: int, iat: int) -> str:
    import base64

    header, _payload, sig = make_test_jwt(exp=exp).split(".")
    body = {"exp": exp, "iat": iat, "https://api.openai.com/auth": {"chatgpt_account_id": "acct-test-001"}}
    payload = base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.{sig}"


def test_concurrent_401s_share_one_refresh(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, exp=int(T0 + 3600))
    rejected = load_auth_file(home).access_token
    calls: list[str] = []
    gate = threading.Event()
    monkeypatch.setattr(auth_mod, "run_app_server_rpc", _codex_rotates(home, calls, exp=int(T0 + 7200), gate=gate))
    managers = [AuthManager(home, codex_bin="fake-codex", clock=FakeClock()) for _ in range(6)]
    results: list[str] = []
    errors: list[BaseException] = []

    def worker(mgr: AuthManager) -> None:
        try:
            results.append(mgr.refresh(previous_access_token=rejected).access_token)
        except BaseException as exc:  # collected for the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(m,)) for m in managers]
    for t in threads:
        t.start()
    while not calls:
        threading.Event().wait(0.01)
    gate.set()
    for t in threads:
        t.join(10)
    assert not errors
    assert calls == ["fake-codex"]
    assert len(set(results)) == 1 and results[0] != rejected and len(results) == 6


def test_waiters_reuse_the_leaders_error(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, exp=int(T0 - 10))
    rejected = load_auth_file(home).access_token
    gate = threading.Event()
    calls: list[str] = []

    def failing(argv, **kwargs):
        calls.append(argv[0])
        gate.wait(30)
        raise AuthError("exited", code="refresh_app_server_exited")

    monkeypatch.setattr(auth_mod, "run_app_server_rpc", failing)
    errors: list[str] = []

    def worker() -> None:
        try:
            AuthManager(home, codex_bin="fake-codex", clock=FakeClock()).refresh(previous_access_token=rejected)
        except AuthError as exc:
            errors.append(exc.code)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    threads[0].start()
    while not calls:
        threading.Event().wait(0.01)
    (flight,) = auth_mod._FLIGHTS.values()
    wait, waiting = flight.done.wait, set()
    monkeypatch.setattr(flight.done, "wait", lambda *a: (waiting.add(threading.get_ident()), wait(*a))[1])
    for t in threads[1:]:
        t.start()
    while len(waiting) < 3:  # Whoever asks after the failure starts a new refresh.
        threading.Event().wait(0.01)
    gate.set()
    for t in threads:
        t.join(10)
    assert calls == ["fake-codex"]
    assert errors == ["refresh_failed"] * 4


def test_proactive_window_refreshes_before_expiry(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, exp=int(T0 + 600))
    calls: list[str] = []
    monkeypatch.setattr(auth_mod, "run_app_server_rpc", _codex_rotates(home, calls, exp=int(T0 + 7200)))
    clock = FakeClock()
    mgr = AuthManager(home, codex_bin="fake-codex", clock=clock, proactive_window=300)
    first = mgr.read()
    assert calls == [] and first.claims.exp == int(T0 + 600)
    clock.now = T0 + 400  # 200 s before expiry, inside the window
    assert mgr.read().claims.exp == int(T0 + 7200)
    assert calls == ["fake-codex"]
    assert mgr.last_refresh["strategy"] == "app_server" and mgr.last_refresh["binary_source"] == "explicit"
    assert mgr.last_refresh["fallback_used"] is False


def test_transient_failure_in_window_keeps_valid_token_and_backs_off(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, exp=int(T0 + 100))
    current = load_auth_file(home).access_token
    attempts: list[int] = []

    def transient(self, latest, *, refresh_reason):
        attempts.append(1)
        raise BackendError("Transient OAuth token refresh failure (HTTP 503); retry later.", status_code=503)

    monkeypatch.setattr(AuthManager, "_refresh_direct_oauth", transient)
    clock = FakeClock()
    mgr = AuthManager(home, codex_bin="", allow_direct_refresh=True, clock=clock)
    assert mgr.read().access_token == current
    assert mgr.read().access_token == current
    assert len(attempts) == 1, "a failed proactive refresh must back off"
    clock.now += auth_mod.FAILED_REFRESH_COOLDOWN_SECONDS + 1
    assert mgr.read().access_token == current
    assert len(attempts) == 2
    clock.now = T0 + 200  # now expired: the failure must surface
    with pytest.raises(BackendError):
        mgr.read()


def test_a_non_terminal_refresh_failure_keeps_a_valid_token_and_backs_off_on_the_monotonic_clock(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, exp=int(T0 + 100))
    current = load_auth_file(home).access_token
    calls: list[str] = []

    def protocol_changed(argv, **kwargs):
        calls.append(argv[0])
        return {1: {"id": 1, "result": {}}, 2: {"id": 2, "error": {"code": -32601, "message": "no such method"}}}

    monkeypatch.setattr(auth_mod, "run_app_server_rpc", protocol_changed)
    wall, mono = FakeClock(), FakeClock(0.0)
    mgr = AuthManager(home, codex_bin="fake-codex", clock=wall, monotonic=mono)
    assert mgr.read().access_token == current
    assert mgr.last_refresh["status"] == "failed"
    assert mgr.last_refresh["attempts"][0]["outcome"] == "refresh_protocol_changed"
    wall.now = T0 + 70  # the wall clock moving does not end the back-off; only elapsed monotonic time does
    assert mgr.read().access_token == current and calls == ["fake-codex"]
    mono.now += auth_mod.FAILED_REFRESH_COOLDOWN_SECONDS + 1
    assert mgr.read().access_token == current and calls == ["fake-codex"] * 2


def test_terminal_failure_in_window_raises(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, exp=int(T0 + 100))

    def terminal(self, latest, *, refresh_reason):
        raise AuthError("rejected", code="reauth_required")

    monkeypatch.setattr(AuthManager, "_refresh_direct_oauth", terminal)
    with pytest.raises(AuthError) as info:
        AuthManager(home, codex_bin="", allow_direct_refresh=True, clock=FakeClock()).read()
    assert info.value.code == "reauth_required"


def test_missing_refresh_path_is_a_typed_error(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, exp=int(T0 - 1))
    monkeypatch.delenv("DOT_BRIDGE_CODEX_BIN", raising=False)
    with pytest.raises(AuthError) as info:
        AuthManager(home, clock=FakeClock()).read()
    assert info.value.code == "refresh_unavailable"
    assert "allow-direct-refresh" in str(info.value)


def _package_and_path(tmp_path: Path) -> tuple[Path, Path, Path]:
    explicit = tmp_path / "explicit" / "codex.exe"
    package = tmp_path / "OpenAI.Codex_1.0.0.0_x64__x"
    on_path = tmp_path / "bin" / "codex.exe"
    for p in (explicit, package / "app" / "resources" / "codex.exe", on_path):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"")
    return explicit, package, on_path


def test_one_lookup_order_explicit_package_path_everywhere(tmp_path, monkeypatch):
    monkeypatch.delenv("DOT_BRIDGE_CODEX_BIN", raising=False)
    monkeypatch.delenv("DOT_RECORDER_CODEX", raising=False)
    monkeypatch.delenv("CODEX_ELECTRON_RESOURCES_PATH", raising=False)
    explicit, package, on_path = _package_and_path(tmp_path)
    packaged = str(package / "app" / "resources" / "codex.exe")

    def roots():
        return [package]

    def which(name):
        return str(on_path)

    found = codex_candidates(str(explicit), which=which, package_roots=roots)
    assert [(c.path, c.source) for c in found] == [
        (str(explicit), "explicit"),
        (packaged, "package"),
        (str(on_path), "path"),
    ]
    assert locate_refresh_codex(str(explicit), which=which, package_roots=roots) == (str(explicit), "explicit")
    monkeypatch.setenv("DOT_BRIDGE_CODEX_BIN", str(explicit))
    assert locate_refresh_codex(which=which, package_roots=roots)[1] == "explicit"
    monkeypatch.delenv("DOT_BRIDGE_CODEX_BIN")
    assert locate_refresh_codex(which=which, package_roots=roots) == (packaged, "package")
    assert locate_refresh_codex(which=which, package_roots=lambda: []) == (str(on_path), "path")
    # The same file reached two ways is one candidate; the wrapper never finds itself.
    assert len(codex_candidates(packaged, which=lambda n: packaged, package_roots=roots)) == 1
    monkeypatch.setenv("CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH", packaged)
    assert [c.source for c in codex_candidates(which=which, package_roots=roots)] == ["path"]
    with pytest.raises(AuthError) as info:
        locate_refresh_codex(str(tmp_path / "missing.exe"), which=which, package_roots=roots)
    assert info.value.code == "refresh_unavailable"


def test_the_catalog_version_is_the_highest_installed_and_says_which(tmp_path, monkeypatch):
    monkeypatch.delenv("DOT_BRIDGE_CODEX_CLI_VERSION", raising=False)
    runtime_env.reset_runtime_caches()
    found = [CodexCandidate("C:/pkg/codex.exe", "package"), CodexCandidate("C:/bin/codex.exe", "path")]
    versions = {"C:/pkg/codex.exe": "0.177.4", "C:/bin/codex.exe": "0.177.0"}
    monkeypatch.setattr(runtime_env, "codex_candidates", lambda *a, **k: found)
    monkeypatch.setattr(runtime_env, "codex_binary_version", lambda path: versions[path])
    info = runtime_env.codex_cli_version_info()
    assert (info["version"], info["source"], info["binary_source"]) == ("0.177.4", "detected", "package")
    assert [c["version"] for c in info["candidates"]] == ["0.177.4", "0.177.0"]
    assert runtime_env.version_advisories() == [] or "Desktop" in " ".join(runtime_env.version_advisories())
    runtime_env.reset_runtime_caches()
    monkeypatch.setattr(runtime_env, "codex_binary_version", lambda path: None)
    info = runtime_env.codex_cli_version_info()
    assert info["source"] == "default" and info["version"] == runtime_env.DEFAULT_CODEX_CLI_VERSION
    assert any("built-in CLI version" in line for line in runtime_env.version_advisories())
    runtime_env.reset_runtime_caches()


def test_versions_are_redetected_after_the_ttl_without_blocking(monkeypatch):
    runtime_env.reset_runtime_caches()
    calls: list[int] = []
    release = threading.Event()

    def compute():
        calls.append(1)
        if len(calls) > 1:
            release.wait(5)
        return {"n": len(calls)}

    now = [1000.0]
    monkeypatch.setattr(runtime_env.time, "monotonic", lambda: now[0])
    assert runtime_env._ttl_cached("t", compute) == {"n": 1}
    assert runtime_env._ttl_cached("t", compute) == {"n": 1} and len(calls) == 1
    now[0] += runtime_env.VERSION_TTL_SECONDS + 1
    assert runtime_env._ttl_cached("t", compute) == {"n": 1}, "a stale value is served while re-detecting"
    release.set()
    deadline = time.time() + 5
    while runtime_env._ttl_cached("t", compute) != {"n": 2} and time.time() < deadline:
        time.sleep(0.01)
    assert runtime_env._ttl_cached("t", compute) == {"n": 2}
    runtime_env.reset_runtime_caches()


def test_a_refresh_that_returns_the_rejected_token_is_refused(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, access_token=make_test_jwt(exp=int(T0 + 3600)))
    rejected = load_auth_file(home).access_token
    monkeypatch.setattr(auth_mod, "run_app_server_rpc", lambda argv, **kw: OK_REPLIES)
    with pytest.raises(AuthError) as info:
        AuthManager(home, codex_bin="fake-codex", clock=FakeClock()).refresh(previous_access_token=rejected)
    assert info.value.code == "refresh_failed"
    assert info.value.details["attempts"] == [
        {"strategy": "app_server", "binary_source": "explicit", "outcome": "not_rotated"}
    ]
    assert not auth_mod._FLIGHTS


@pytest.mark.parametrize(
    ("replies", "outcome"),
    [
        ({1: {"id": 1, "error": {"code": -32601}}}, "refresh_protocol_changed"),
        ({1: {"id": 1, "result": {}}, 2: {"id": 2, "error": {"code": -32601}}}, "refresh_protocol_changed"),
        ({1: {"id": 1, "result": {}}, 2: {"id": 2, "error": {"code": -32000}}}, "refresh_rpc_error"),
        ({1: {"id": 1, "result": {}}, 2: {"id": 2, "result": {"user": {}}}}, "refresh_protocol_changed"),
        ({1: {"id": 1, "result": {}}, 2: {"id": 2, "result": "ok"}}, "refresh_protocol_changed"),
        ({1: {"id": 1, "result": {}}}, "refresh_protocol_changed"),
        (OK_REPLIES, "ok"),
    ],
)
def test_the_account_read_reply_is_parsed(replies, outcome):
    assert auth_mod._account_reply_outcome(replies) == outcome


def test_no_signed_in_account_is_a_reauth(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, exp=int(T0 - 1))
    replies = {1: {"id": 1, "result": {}}, 2: {"id": 2, "result": {"account": None, "requiresOpenaiAuth": True}}}
    monkeypatch.setattr(auth_mod, "run_app_server_rpc", lambda argv, **kw: replies)
    with pytest.raises(AuthError) as info:
        AuthManager(home, codex_bin="fake-codex", clock=FakeClock()).read()
    assert info.value.code == "reauth_required"


def test_the_ladder_waits_for_desktop_then_tries_the_other_binaries_and_reports_each_step(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, exp=int(T0 - 1))
    rejected = load_auth_file(home).access_token
    monkeypatch.setattr(
        auth_mod,
        "codex_candidates",
        lambda *a, **k: [CodexCandidate("pkg-codex", "package"), CodexCandidate("path-codex", "path")],
    )
    seen: list[str] = []

    def rpc(argv, **kwargs):
        seen.append(argv[0])
        if argv[0] == "path-codex":
            write_auth_json(home, exp=int(T0 + 3600))
            return OK_REPLIES
        return {1: {"id": 1, "result": {}}, 2: {"id": 2, "error": {"code": -32601}}}

    monkeypatch.setattr(auth_mod, "run_app_server_rpc", rpc)
    mgr = AuthManager(home, clock=FakeClock(), desktop_wait_seconds=0.2)
    fresh = mgr.refresh(previous_access_token=rejected)
    assert fresh.access_token != rejected and seen == ["pkg-codex", "path-codex"]
    report = load_refresh_report(home)
    assert report == mgr.last_refresh
    assert report["strategy"] == "app_server" and report["binary_source"] == "path" and report["fallback_used"]
    assert [(a["strategy"], a["outcome"]) for a in report["attempts"]] == [
        ("app_server", "refresh_protocol_changed"),
        ("desktop_rotation", "not_rotated"),
        ("app_server", "rotated"),
    ]
    assert rejected not in json.dumps(report) and fresh.access_token not in json.dumps(report)


def test_a_desktop_rotation_during_the_wait_is_taken(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, exp=int(T0 - 1))
    rejected = load_auth_file(home).access_token
    monkeypatch.setattr(
        auth_mod, "run_app_server_rpc", lambda argv, **kw: (_ for _ in ()).throw(AuthError("t", code="refresh_timeout"))
    )
    timer = threading.Timer(0.3, lambda: write_auth_json(home, exp=int(T0 + 3600)))
    timer.start()
    try:
        mgr = AuthManager(home, codex_bin="fake-codex", clock=FakeClock(), desktop_wait_seconds=5)
        fresh = mgr.refresh(previous_access_token=rejected)
    finally:
        timer.cancel()
    assert fresh.access_token != rejected
    assert mgr.last_refresh["strategy"] == "desktop_rotation"
    assert [a["outcome"] for a in mgr.last_refresh["attempts"]] == ["refresh_timeout", "rotated"]


def test_direct_oauth_is_the_last_step_and_only_when_allowed(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, exp=int(T0 - 1))
    rejected = load_auth_file(home).access_token
    monkeypatch.setattr(auth_mod, "run_app_server_rpc", lambda argv, **kw: {})
    order: list[str] = []

    def direct(self, latest, *, refresh_reason):
        order.append("direct")
        write_auth_json(home, exp=int(T0 + 3600))
        return load_auth_file(home)

    monkeypatch.setattr(AuthManager, "_refresh_direct_oauth", direct)
    with pytest.raises(AuthError) as info:
        AuthManager(home, codex_bin="fake-codex", clock=FakeClock()).refresh(previous_access_token=rejected)
    assert info.value.code == "refresh_failed" and order == []
    mgr = AuthManager(home, codex_bin="fake-codex", allow_direct_refresh=True, clock=FakeClock())
    assert mgr.refresh(previous_access_token=rejected).access_token != rejected
    assert order == ["direct"] and mgr.last_refresh["strategy"] == "direct_oauth"


def test_a_fast_local_clock_is_corrected_by_the_servers_date(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, exp=int(T0 + 3600))
    monkeypatch.setattr(auth_mod, "run_app_server_rpc", lambda argv, **kw: pytest.fail("no refresh is due"))
    ahead = FakeClock(T0 + 86400)  # the laptop thinks it is tomorrow
    server_now = email.utils.formatdate(T0, usegmt=True)
    runtime_env.note_server_date(server_now, local_now=ahead())
    assert runtime_env.server_clock_offset() == pytest.approx(-86400, abs=1)
    mgr = AuthManager(home, codex_bin="fake-codex", clock=ahead)
    assert mgr.read().claims.exp == int(T0 + 3600)
    assert runtime_env.clock_skew_report()["source"] == "date_header"


def test_a_rotated_token_that_looks_expired_teaches_the_clock_from_its_iat(tmp_path, monkeypatch):
    home = tmp_path / "home"
    write_auth_json(home, exp=int(T0 - 1))
    rejected = load_auth_file(home).access_token
    calls: list[str] = []
    monkeypatch.setattr(
        auth_mod, "run_app_server_rpc", _codex_rotates(home, calls, exp=int(T0 + 3600), iat=int(T0 - 5))
    )
    ahead = FakeClock(T0 + 86400)
    mgr = AuthManager(home, codex_bin="fake-codex", clock=ahead)
    fresh = mgr.refresh(previous_access_token=rejected)
    assert fresh.access_token != rejected and calls == ["fake-codex"]
    assert runtime_env.clock_skew_report()["source"] == "token_iat"
    assert mgr.read().access_token == fresh.access_token and calls == ["fake-codex"], "no refresh loop"


def test_every_bridge_client_measures_the_server_clock():
    client = runtime_env.make_httpx_client(timeout=1)
    try:
        assert runtime_env._note_response_date in client.event_hooks["response"]
    finally:
        client.close()
    runtime_env._note_response_date(httpx.Response(200, headers={"date": "Mon, 01 Jan 2001 00:00:00 GMT"}))
    report = runtime_env.clock_skew_report()
    assert report["measured"] and report["clock_skew_s"] < -1e8 and report["applied"]
    runtime_env._note_response_date(httpx.Response(200, headers={"date": "not a date"}))
    assert runtime_env.clock_skew_report()["clock_skew_s"] < -1e8


FAKE_APP_SERVER = r"""
import json, sys, time
mode = sys.argv[1]
for line in sys.stdin:
    msg = json.loads(line)
    if mode == "exit":
        sys.exit(3)
    if mode == "hang":
        time.sleep(30)
    if msg.get("method") == "initialized":
        continue
    print("a log line, not JSON", flush=True)
    print(json.dumps({"method": "account/updated", "params": {}}), flush=True)
    result = {"account": {"type": "chatgpt"}} if msg["method"] == "account/read" else {}
    print(json.dumps({"id": msg["id"], "result": result}), flush=True)
"""


@pytest.mark.parametrize(
    ("mode", "code"),
    [("ok", None), ("exit", "refresh_app_server_exited"), ("hang", "refresh_timeout")],
)
def test_the_stdio_handshake_waits_for_each_reply(tmp_path, mode, code):
    script = tmp_path / "fake_app_server.py"
    script.write_text(FAKE_APP_SERVER, encoding="utf-8")
    requests = [
        {"id": 1, "method": "initialize", "params": {}},
        {"method": "initialized"},
        {"id": 2, "method": "account/read", "params": {"refreshToken": True}},
    ]
    argv = [sys.executable, "-I", str(script), mode]
    started = time.monotonic()
    if code is None:
        replies = run_app_server_rpc(argv, env=dict(os.environ), requests=requests, timeout=20)
        assert set(replies) == {1, 2} and replies[2]["result"]["account"]["type"] == "chatgpt"
        return
    with pytest.raises(AuthError) as info:
        run_app_server_rpc(argv, env=dict(os.environ), requests=requests, timeout=1.5)
    assert info.value.code == code
    assert time.monotonic() - started < 15


def test_a_missing_binary_is_a_typed_spawn_failure(tmp_path):
    with pytest.raises(AuthError) as info:
        run_app_server_rpc([str(tmp_path / "nope.exe"), "app-server"], env={}, requests=[], timeout=1)
    assert info.value.code == "refresh_spawn_failed"
