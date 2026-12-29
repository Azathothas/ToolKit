# SPDX-License-Identifier: 0BSD
"""A key that the service revoked: one sentence with the next step, at once, from every command.

The service and the program that renews a key are stand-ins. The service answers on a loopback port, so the real
clients read a real HTTP answer."""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import httpx
import pytest
from conftest import make_test_jwt, write_auth_json
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import auth, cli, diagnostic_state, http_server
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_machine as machine
from dot_bridge import compute_maintenance as maintenance
from dot_bridge.auth import AuthManager
from dot_bridge.diagnostic_state import revoked_sign_in
from dot_bridge.doctor import readiness
from dot_bridge.errors import GATEWAY_SIGN_IN, AuthError, SignInRevoked
from dot_bridge.http_server import HttpGatewayConfig, create_http_server, parse_token_specs
from dot_bridge.idle_refresh import IdleRefresh
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import resolve_profile
from dot_bridge.runtime_env import CodexCandidate

ANSWERED = {1: {"id": 1, "result": {}}, 2: {"id": 2, "result": {"account": {"type": "chatgpt"}}}}
REVOKED = (401, {"error": {"message": "Encountered invalidated oauth token", "code": "token_revoked"}}, {})
TAKEN = (200, {"models": [], "data": []}, {})
CLIENT_TOKEN = "gateway-token-of-a-colleague"
SENTENCE = "The sign-in of demo was revoked. Sign in again: "
# On Windows the profile tool signs in, with the old key in place until the end. It does not run elsewhere.
COMMAND = "cg_profile login demo" if os.name == "nt" else "codex login"


class Service(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Answer)
        self.answer, self.seen = REVOKED, []

    @property
    def flags(self):
        url = f"http://127.0.0.1:{self.server_port}"
        return ["--base-url", url, "--asb-url", url + "/asb"]


class Answer(BaseHTTPRequestHandler):
    def reply(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.path, self.headers.get("Authorization")))
        answer = self.server.answer
        status, body, headers = answer(self) if callable(answer) else answer
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        for key, value in {"Content-Type": "application/json", **headers}.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_DELETE = do_PATCH = do_PUT = reply

    def log_message(self, *args):
        pass


@pytest.fixture
def service():
    server = Service()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "demo" / ".codex"
    write_auth_json(root)
    config = tmp_path / "profiles.json"
    config.write_text(json.dumps({"root": str(tmp_path), "profiles": {"demo": {}}}))
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(config))
    return root


@pytest.fixture
def renewals(monkeypatch):
    """Two installed programs. Neither can renew the key, and a wait for the desktop app is noted, not made."""
    calls = []
    monkeypatch.setattr(
        auth, "codex_candidates", lambda *a: [CodexCandidate("one", "package"), CodexCandidate("two", "path")]
    )
    monkeypatch.setattr(auth, "run_app_server_rpc", lambda argv, **kw: calls.append(argv[0]) or ANSWERED)
    monkeypatch.setattr(AuthManager, "_wait_for_external_rotation", lambda *a, **kw: calls.append("wait"))
    return calls


@pytest.fixture
def run(home, service, capsys):
    def call(*argv, code=1):
        got = cli.main(["--codex-home", str(home), *service.flags, *argv])
        out = capsys.readouterr()
        assert got == code, (got, out.out[-600:], out.err[-600:])
        return out.out + out.err

    return call


def test_every_command_says_it_at_once_and_with_the_command(run, home, service, renewals):
    for argv in (
        ("quota",),
        ("quota", "--json"),
        ("dot", "computers"),
        ("models",),
        ("contract",),
        ("doctor", "--live"),
        ("compute", "list"),
        ("compute", "up", "dev", "--plain", "--no-autostart"),
        ("configuration", "list"),
    ):
        said = run(*argv)
        assert SENTENCE in said and COMMAND in said, (argv, said[-600:])
        assert "Incomplete computer inventory" not in said
    from dot_bridge.events import read

    assert [r["kind"] for r in read(home, None)].count("signin.ended") == 1
    # One request and one try to renew the key for all of them. No wait for the desktop app.
    assert len(service.seen) == 1 and renewals == ["one"]


def test_the_quota_answers_although_every_program_is_slow(run, home, service, monkeypatch):
    """One program is asked. It keeps its own time, because a new key could be under way. The command does not wait."""
    limits, end = [], threading.Event()
    monkeypatch.setattr(
        auth, "codex_candidates", lambda *a: [CodexCandidate(n, "path") for n in ("one", "two", "three")]
    )
    monkeypatch.setattr(auth, "DESKTOP_ROTATION_WAIT_SECONDS", 20.0)
    monkeypatch.setattr(auth, "REVOKED_WAIT_SECONDS", 1.0)

    def slow(argv, *, timeout, **kw):
        limits.append(timeout)
        end.wait(30)
        write_auth_json(home, access_token=make_test_jwt(exp=int(time.time()) + 7200))
        return ANSWERED

    monkeypatch.setattr(auth, "run_app_server_rpc", slow)
    started = time.monotonic()
    assert SENTENCE in run("quota") and time.monotonic() - started < 10
    assert limits == [auth.APP_SERVER_TIMEOUT_SECONDS] and revoked_sign_in(home)
    # The new key comes after all. It ends the record without a new sign-in.
    end.set()
    until = time.monotonic() + 10
    while revoked_sign_in(home) and time.monotonic() < until:
        time.sleep(0.05)
    service.answer = TAKEN
    assert SENTENCE not in run("models", code=0) and len(limits) == 1


def test_offline_commands_know_it_afterwards(run, home, service, renewals):
    assert SENTENCE not in run("status", code=0) + run("doctor", code=0)
    run("quota")
    asked = len(service.seen)
    said = run("status", code=0)
    assert SENTENCE in said and "(since 20" in said
    assert json.loads(run("status", "--json", code=0))["sign_in"]["state"] == "revoked"
    assert json.loads(run("doctor", "--json"))["issues"][0].startswith(SENTENCE)
    assert SENTENCE in run("usage", code=0)
    ready = readiness(home, catalog_age=None, dot_limited=False, codex_credits=False)
    assert not ready["ready"] and ready["auth"] == "revoked" and ready["reasons"] == ["auth_revoked"]
    assert len(service.seen) == asked


def test_a_new_sign_in_works_at_once(run, home, service, renewals):
    run("dot", "computers")
    write_auth_json(home, access_token=make_test_jwt(exp=int(time.time()) + 7200), refresh_token="rt_test_new_sign_in")
    service.answer = TAKEN
    assert SENTENCE not in run("models", code=0) + run("status", code=0)
    assert revoked_sign_in(home) is None and renewals == ["one"]


def test_the_refusal_is_asked_again_after_a_while_and_keeps_its_start(run, home, service, renewals, monkeypatch):
    run("dot", "computers")
    first = revoked_sign_in(home)
    monkeypatch.setattr(auth, "REVOKED_RECHECK_SECONDS", 0.0)
    monkeypatch.setattr(auth.time, "strftime", lambda *a: "2099-01-01T00:00:00Z")
    run("dot", "computers")
    assert len(service.seen) == 2 and renewals == ["one"] * 2
    assert revoked_sign_in(home) == {**first, "checked_at": "2099-01-01T00:00:00Z"}
    service.answer = TAKEN  # The service takes the same key again.
    assert SENTENCE not in run("models", code=0) + run("status", code=0)
    assert revoked_sign_in(home) is None


@pytest.mark.parametrize("code", ["token_revoked", "token_invalidated", "refresh_token_invalidated"])
@pytest.mark.parametrize("field", ["error", "detail"])
def test_the_typed_code_decides(code, field, run, home, service, renewals):
    service.answer = (401, {field: {"message": "Any words.", "code": code}}, {})
    assert SENTENCE in run("dot", "computers") and revoked_sign_in(home)["code"] == code


def test_a_revoked_key_that_can_be_renewed_is_renewed(run, home, service, monkeypatch):
    def renew(argv, **kw):
        write_auth_json(home, access_token=make_test_jwt(exp=int(time.time()) + 7200))
        service.answer = TAKEN
        return ANSWERED

    monkeypatch.setattr(auth, "codex_candidates", lambda *a: [CodexCandidate("one", "path")])
    monkeypatch.setattr(auth, "run_app_server_rpc", renew)
    assert SENTENCE not in run("models", code=0) and revoked_sign_in(home) is None


def test_a_renewed_key_that_is_refused_too_is_on_record(run, home, service, monkeypatch):
    def renew(argv, **kw):
        write_auth_json(home, access_token=make_test_jwt(exp=int(time.time()) + 7200))
        return ANSWERED

    monkeypatch.setattr(auth, "codex_candidates", lambda *a: [CodexCandidate("one", "path")])
    monkeypatch.setattr(auth, "run_app_server_rpc", renew)
    assert SENTENCE in run("dot", "computers") and SENTENCE in run("dot", "computers")
    assert len(service.seen) == 2 and revoked_sign_in(home)["code"] == "token_revoked"


def renewed_key(home, service):
    def renew(argv, **kw):
        write_auth_json(home, access_token=make_test_jwt(exp=int(time.time()) + 7200))
        service.answer = TAKEN
        return ANSWERED

    return renew


@pytest.mark.parametrize("clock", ["right", "fast"])
def test_an_expired_key_is_renewed_and_never_called_revoked(clock, run, home, service, renewals, monkeypatch):
    """The service calls it expired, or a fast clock of this PC does. Both are repaired without a person."""
    service.answer = (401, {"error": {"message": "Provided token is expired.", "code": "token_expired"}}, {})
    if clock == "fast":
        write_auth_json(home, exp=int(time.time()) + 3600)
        monkeypatch.setattr(auth, "server_clock_offset", lambda: 86400.0)
    monkeypatch.setattr(auth, "run_app_server_rpc", renewed_key(home, service))
    monkeypatch.setattr(
        auth.JwtClaims, "is_expired", lambda self, **kw: clock == "fast" and self.exp < time.time() + 7000
    )
    assert "revoked" not in run("models", code=0) and revoked_sign_in(home) is None


@pytest.mark.parametrize(
    ("answer", "words"),
    [
        ((401, "<html>Sign in to the guest network. token_revoked</html>", {"Content-Type": "text/html"}), "proxy"),
        ((401, {"message": "Your token was revoked."}, {"WWW-Authenticate": "Negotiate"}), "proxy"),
        ((403, {"error": {"code": "workspace_forbidden", "message": "Your token was revoked."}}, {}), "access"),
    ],
)
def test_a_proxy_and_a_workspace_are_not_a_revoked_key(answer, words, run, home, service, renewals):
    service.answer = answer
    said = run("dot", "computers")
    assert words in said and SENTENCE not in said and revoked_sign_in(home) is None
    assert SENTENCE not in run("status", code=0) + run("doctor", code=0)


def test_no_network_is_not_a_revoked_key(run, home, service, renewals):
    service.shutdown()
    service.server_close()
    said = run("dot", "computers")
    assert "Could not reach" in said and SENTENCE not in said
    assert revoked_sign_in(home) is None and not renewals


@pytest.fixture
def gateway(home, service, renewals):
    dispatcher = McpDispatcher(
        resolve_profile(codex_home=home), base_url=service.flags[1], asb_url=service.flags[3], tool_set="full"
    )
    config = HttpGatewayConfig(port=0, principals=parse_token_specs([CLIENT_TOKEN]))
    server = create_http_server(dispatcher, config)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield httpx.Client(
        base_url=f"http://127.0.0.1:{server.server_address[1]}",
        headers={"Authorization": f"Bearer {CLIENT_TOKEN}"},
        timeout=30,
    )
    server.shutdown()
    server.server_close()
    dispatcher.close()


def test_the_client_of_a_gateway_gets_the_state_and_whom_to_ask(gateway, home, service, renewals):
    question = [{"role": "user", "content": "hello"}]
    answers = {
        path: gateway.post(path, json={"model": "gpt-6.3-astra", "max_tokens": 64, **body}, headers=headers)
        for path, body, headers in (
            ("/v1/responses", {"input": "hello"}, {}),
            ("/v1/responses?stream", {"input": "hello", "stream": True}, {}),
            ("/v1/chat/completions", {"messages": question}, {}),
            ("/v1/messages", {"messages": question}, {"anthropic-version": "2023-06-01"}),
        )
    }
    answers["models"] = gateway.get("/v1/models")
    for path, answer in answers.items():
        assert answer.status_code == 401, (path, answer.text)
        assert "revoked" in answer.text and "Ask the person who runs it" in answer.text, (path, answer.text)
        assert " login" not in answer.text and str(home.parent.name) not in answer.text, (path, answer.text)
        assert answer.headers.get("x-should-retry") == "false", path
    ready = gateway.get("/readyz")
    assert ready.status_code == 503 and ready.json()["auth"] == "revoked"
    # The owner's tools name the command. A caller through the gateway gets the text for a client.
    packet = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "dot_list", "arguments": {}}}
    remote = gateway.post("/mcp", json=packet).json()["result"]
    assert remote["isError"] and remote["structuredContent"]["error"] == GATEWAY_SIGN_IN
    assert len(service.seen) <= 2 and len(renewals) <= 2


def test_a_tool_of_the_owner_names_the_command(home, service, renewals):
    dispatcher = McpDispatcher(
        resolve_profile(codex_home=home), base_url=service.flags[1], asb_url=service.flags[3], tool_set="full"
    )
    try:
        for name in ("dot_list", "dot_quota", "dot_computers"):
            packet = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}
            got = dispatcher.handle_message(packet)["result"]
            assert got["isError"] and got["structuredContent"]["code"] == "reauth_required", got
            assert got["structuredContent"]["error"].startswith(SENTENCE), got
    finally:
        dispatcher.close()
    assert len(service.seen) == 1


def test_a_worker_turn_that_loses_its_sign_in_is_final_for_a_client():
    assert http_server._failure_status("reauth_required") == 401
    text, fields = http_server._worker_failure(None, "reauth_required", "Sign in again: codex login", {})
    assert text == GATEWAY_SIGN_IN and fields == {"retryable": False}


def test_idle_maintenance_goes_on_after_a_new_sign_in(home, renewals):
    manager = AuthManager(home)
    with IdleRefresh(manager, 1) as task:
        with pytest.raises(SignInRevoked):
            manager.refresh(
                previous_access_token=auth.load_auth_file(home).access_token, refresh_reason="token_revoked"
            )
        assert not task._stop.is_set()


# --- the lease timer ---------------------------------------------------------------------------------------------


def test_the_timer_waits_for_the_sign_in_says_since_when_and_goes_on(lease, monkeypatch):  # noqa: F811
    m = lease.m
    write_auth_json(m.home)
    row = m.record(HANDLE)
    row["compute"]["admission"] = "admitted"
    m._store(HANDLE, row)
    used = auth.load_auth_file(m.home).access_token
    monkeypatch.setattr(lifecycle, "renew", lambda *a: AuthManager(m.home).read())
    checked = Mock(
        side_effect=lambda *a, **kw: AuthManager(m.home).refresh(
            previous_access_token=used, refresh_reason="token_revoked"
        )
    )
    monkeypatch.setattr(m, "_check_lease", checked)
    visits = maintenance.Visits(lambda: m)

    def look():
        visits.look()
        visits.threads[HANDLE].join(20)

    look()
    timer = m.record(HANDLE)["compute"]["timer"]
    since = revoked_sign_in(m.home)["since"]
    assert timer["failed"]["reason"] == "reauth_required" and timer["failed"]["since"] == since
    text = maintenance.problem_text(timer)
    assert text.startswith(f"signed out since {since}") and "was revoked. Sign in again: " in text, text
    assert text.rstrip('"').endswith("codex login") and "Trying again" not in text
    assert "signed out since" in machine.silent_timer(
        {"timer": {**timer, "last_tick": time.time() - 5}} | {"timer": timer}
    )
    # The pause is long, also for a lease that ends soon.
    assert visits.due[HANDLE] - time.time() > maintenance.BACKOFF_S - 30
    look()
    assert checked.call_count == 1
    # The new sign-in is seen at the next look, without a command and without the rest of the pause.
    write_auth_json(m.home, access_token=make_test_jwt(exp=int(time.time()) + 7200))
    checked.side_effect = None
    look()
    assert checked.call_count == 2 and HANDLE not in visits.due and HANDLE not in visits.signed_out


def test_an_expired_key_that_nobody_can_renew_costs_one_wait_and_is_not_called_revoked(run, home, service, renewals):
    """Nobody knows why the renewal failed, so the message names both next steps. A report asks once, not five times."""
    write_auth_json(home, exp=int(time.time()) - 10)
    said = run("quota", code=0) + run("dot", "computers")
    assert renewals == ["one", "wait", "two"] and not service.seen
    assert "did not rotate" in said and "If the network works, sign in again: " in said and SENTENCE not in said
    write_auth_json(home, exp=int(time.time()) + 7200)
    service.answer = TAKEN
    run("models", code=0)


def test_a_home_that_the_profile_tool_does_not_manage_gets_the_plain_command(tmp_path, home, monkeypatch):
    other = tmp_path / "elsewhere"
    said = str(SignInRevoked(other, "token_revoked"))
    assert said.startswith("The sign-in of this profile was revoked.") and "codex login" in said and "elsewhere" in said
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(tmp_path / "missing.json"))
    assert "codex login" in str(SignInRevoked(home, "token_revoked"))


def test_the_quota_repeats_its_requests_only_once_for_the_whole_report(run, service, renewals, monkeypatch):
    """Without an answer each of five parts repeated all its requests, so an outage took more than a minute."""
    monkeypatch.setattr("dot_bridge.upstream.random.uniform", lambda *a: 0.0)
    service.answer = (503, {}, {})
    run("quota", code=0)
    paths = [path for path, _ in service.seen]
    # One request and its four repetitions. The report uses that reading and does not ask again.
    assert paths.count("/wham/usage") == 1 + 4, paths


def test_the_report_names_both_services_that_failed(home, service, renewals, monkeypatch, capsys):
    """Both parts come from the one reading. Neither may disappear with the request that was saved."""
    monkeypatch.setattr("dot_bridge.upstream.random.uniform", lambda *a: 0.0)
    service.answer = (503, {}, {})
    assert cli.main(["--codex-home", str(home), *service.flags, "quota", "--json"]) == 0
    out = capsys.readouterr()
    report = json.loads(out.out)
    # The log warns beside the report, never inside it.
    assert all(" WARNING dot_bridge." in line for line in out.err.splitlines()), out.err
    assert report["wham_usage_error"] and report["asb_rate_limits_error"], report
    assert {"wham_usage_error", "asb_rate_limits_error"} <= set(report["partial_reasons"])
    assert "wham_usage" not in report and "asb_rate_limits" not in report


@pytest.mark.skipif(os.name != "nt", reason="The profile tool runs on Windows only.")
def test_the_entry_point_hands_over_the_words_of_another_program(monkeypatch):
    """pwsh -File refuses a double dash, and it reads what follows as its own parameters."""
    from dot_bridge import __main__ as entry

    calls = []
    monkeypatch.setattr("subprocess.call", lambda argv, env: calls.append((argv, env)) or 0)
    for words in (["run", "demo", "--", "codex", "-x:1", "--json", ""], ["check", "--json"]):
        monkeypatch.setattr("sys.argv", ["cg_profile", *words])
        assert entry.cg_profile() == 0
    (argv, env), (plain, plain_env) = calls
    assert argv[-2:] == ["run", "demo"] and json.loads(env["CG_PROFILE_RUN"]) == ["codex", "-x:1", "--json", ""]
    assert plain[-2:] == ["check", "--json"] and "CG_PROFILE_RUN" not in plain_env


# --- a refusal that is over, or never was -------------------------------------------------------------------------


def second_program_renews(home, service, calls):
    def renew(argv, **kw):
        calls.append(argv[0])
        if argv[0] == "one":
            raise AuthError("No answer.", code="refresh_timeout")
        write_auth_json(home, access_token=make_test_jwt(exp=int(time.time()) + 9000))
        service.answer = TAKEN
        return ANSWERED

    return renew


def test_a_refusal_that_the_service_did_not_repeat_is_over(run, home, service, renewals, monkeypatch):
    """Days later the same key expires in the normal way. It gets the whole renewal and is not called revoked."""
    run("dot", "computers")
    monkeypatch.setattr(auth, "REVOKED_RECHECK_SECONDS", 0.0)
    service.answer = TAKEN
    run("models", code=0)  # The service takes the key again.
    monkeypatch.setattr(diagnostic_state, "INTERVAL", 0)  # Later than the time to repeat the refusal.
    assert revoked_sign_in(home, asking=True) is None
    old = auth.load_auth_file(home).claims.exp
    monkeypatch.setattr(auth.JwtClaims, "is_expired", lambda self, **kw: self.exp == old)
    renewals.clear()
    monkeypatch.setattr(auth, "run_app_server_rpc", second_program_renews(home, service, renewals))
    assert "revoked" not in run("models", code=0) and renewals == ["one", "wait", "two"]


def test_a_key_that_another_program_renews_during_the_try_is_used(run, home, service, renewals, monkeypatch):
    def meanwhile(argv, **kw):
        write_auth_json(home, access_token=make_test_jwt(exp=int(time.time()) + 9000))
        service.answer = TAKEN
        raise AuthError("No answer.", code="refresh_timeout")

    monkeypatch.setattr(auth, "run_app_server_rpc", meanwhile)
    # The first part of this report decides. `models` would go on with its second source and hide it.
    assert SENTENCE not in run("quota", code=0) and revoked_sign_in(home) is None


def test_a_second_refusal_counts_only_for_the_key_on_the_disk(run, home, service, renewals, monkeypatch):
    def newer(offset):
        return write_auth_json(home, access_token=make_test_jwt(exp=int(time.time()) + offset))

    def answer(request):
        if len(service.seen) == 2:  # The renewed key is refused, and somebody signs in at this moment.
            newer(9500)
        return TAKEN if len(service.seen) > 2 else REVOKED

    service.answer = answer
    monkeypatch.setattr(auth, "run_app_server_rpc", lambda argv, **kw: newer(9000) and ANSWERED)
    assert SENTENCE not in run("quota", code=0) and revoked_sign_in(home) is None


@pytest.mark.parametrize("body", [{"error": {"code": "token_expired"}}, {"message": "no"}, "<html></html>"])
def test_a_refusal_without_a_revocation_costs_one_ladder_for_the_whole_report(body, run, service, renewals):
    service.answer = (401, body, {})
    assert "revoked" not in run("quota", code=0)
    assert renewals == ["one", "wait", "two"]


@pytest.mark.parametrize("backoff", [0, 60])
def test_without_a_connection_the_second_service_is_asked_once(home, service, renewals, capsys, monkeypatch, backoff):
    """Its own part of the report uses the same answer. Before, five times for the first of the two."""
    # Exercise both retry exhaustion and a delay beyond the remaining request budget.
    monkeypatch.setattr("dot_bridge.backend.backoff", lambda *a, **kw: backoff)
    closed = Service()
    closed.server_close()
    service.answer = (503, {}, {})
    urls = ["--base-url", closed.flags[1], "--asb-url", service.flags[3]]
    assert cli.main(["--codex-home", str(home), *urls, "quota", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["fault_code"] == "upstream_unreachable"
    assert [path for path, _ in service.seen] == ["/asb"]


# --- what a client of the gateway reads ---------------------------------------------------------------------------


def private(home):
    return ("codex login", "cg_profile", "CODEX_HOME", home.parent.name, str(home))


@pytest.mark.parametrize("fault", ["revoked", "expired"])
def test_compute_tools_over_a_gateway_name_no_path_and_no_profile(fault, home, service, renewals):
    if fault == "expired":
        write_auth_json(home, exp=int(time.time()) - 10)
    dispatcher = McpDispatcher(
        resolve_profile(codex_home=home), base_url=service.flags[1], asb_url=service.flags[3], tool_set="compute"
    )
    try:
        for name, arguments in (("compute_up", {"plain": True}), ("compute_list", {})):
            packet = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
            scope = json.dumps(["client", "session"])
            got = dispatcher.handle_message(packet, http_client=("client", "1"), scope=scope)["result"]
            text = json.dumps(got)
            assert not [word for word in private(home) if json.dumps(word)[1:-1] in text], text
            if name == "compute_up" or fault == "revoked":
                assert "Ask the person who runs it" in text, text
    finally:
        dispatcher.close()


@pytest.mark.parametrize("code", ["reauth_required", "auth_error", "refresh_failed", "refresh_unavailable"])
def test_a_failed_worker_turn_names_no_path_and_no_profile(code):
    text, fields = http_server._worker_failure(None, code, "Sign in again: $env:CODEX_HOME = 'C:/x'; codex login", {})
    assert "Ask the person who runs it" in text and "CODEX_HOME" not in text and fields == {"retryable": False}
    assert "dot_bridge" not in text and "doctor" not in text
