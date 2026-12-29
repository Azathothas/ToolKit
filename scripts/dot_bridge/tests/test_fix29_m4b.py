# SPDX-License-Identifier: 0BSD
"""DET 2026-12-17 sanitized wire shapes. Offline only."""

import json
import subprocess
import sys
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import Harness
from test_round3_core import dispatcher as dispatcher
from test_w3_f import configure, request, run
from test_worker_plane import done, notif

from dot_bridge import asb, cli, doc_spec, hedge
from dot_bridge import dot_limits as limits
from dot_bridge.errors import ProfileIsolationError
from dot_bridge.pool import AdmissionError, DotPool
from dot_bridge.profiles import ProfileContext, ProfileInfo
from dot_bridge.worker_plane import DotWorkerLimitError

ERROR = {
    "codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"},
    "message": "You\u2019ve hit the preview limit. Try again at 10:00 AM.",
}


def typed(message=ERROR["message"], method="ATTACH"):
    return asb._unwrap_asb_error(asb.RPC_METHODS[method], None, dict(ERROR, message=message))


@pytest.fixture
def clock(monkeypatch):
    now = Mock(return_value=datetime(2026, 12, 17, 6, 27, 41, tzinfo=UTC).timestamp())
    monkeypatch.setattr(limits, "time", Mock(time=now))
    return now


def refusal(h, form):
    def script(thread, turn, text):
        failed = dict(id=turn, status="TURN_STATUS_FAILED", error=ERROR)
        if form == "history":
            h.asb.listed_turns[thread] = [failed]
            return [None]
        if form == "completed":
            return [notif("turnCompleted", threadId=thread, turn=failed)]
        h.asb.listed_turns[thread] = [dict(id=turn, status="TURN_STATUS_IN_PROGRESS")]
        return [notif("error", threadId=thread, turnId=turn, willRetry=False, error=ERROR)]

    h.asb.script = script


@pytest.mark.parametrize("form", ["error", "completed", "history"])
@pytest.mark.parametrize("wire", ["responses", "messages"])
@pytest.mark.parametrize("late", [False, True])
def test_gateway(tmp_path, clock, form, wire, late, monkeypatch):
    if late:
        monkeypatch.setattr(hedge._Race, "early_failure", lambda self: None)
    h = Harness(tmp_path)
    try:
        write_auth_json(h.home)
        refusal(h, form)
        body = {"model": "gpt-6.2-sol"}
        if wire == "messages":
            body.update(messages=[dict(role="user", content="fixture")], max_tokens=32)
        else:
            body.update(input="fixture")

        def send(**headers):
            return h.post("/v1/" + wire, body, {"anthropic-version": "2023-06-01", **headers})

        response = send()
        assert response.status_code == 400, response.text
        assert response.headers["x-should-retry"] == "false"
        # The bridge rechecks within an hour instead of trusting the zone-less service clock (0.1.13).
        assert response.headers["retry-after"] == "3600"
        error = response.json()["error"]
        assert error["service_code"] == "USAGE_LIMIT_EXCEEDED"
        assert error["rpc_method"] == error["reset_source"] == ("ListTurns" if form == "history" else "Attach")
        assert "10:00 UTC" in error["message"] and "x-dot-bridge-force: 1" in error["message"]
        assert "dot_bridge" not in error["message"] and "pooling" in error["message"]
        assert send().status_code == 400 and len(h.asb.added) == 1
        clock.return_value += 1
        assert send(**{"x-dot-bridge-force": "1"}).status_code == 400
        assert len(h.asb.added) == 2 and limits.health(h.home)["count"] == 2
        h.asb.script = lambda thread, turn, text: [done(thread, turn)]
        clock.return_value += 12738
        assert send().status_code == 200
        assert limits.health(h.home)["state"] == "served"
    finally:
        h.stop()


def test_correlation_and_scope(tmp_path, clock):
    write_auth_json(tmp_path)
    key = limits.scope(tmp_path)
    limits.remember_worker(tmp_path, typed("refusal"), turn="first")
    limits.remember_worker(tmp_path, typed("Try again at 12:01 AM.", "LIST_TURNS"), turn="first")
    data = limits.health(tmp_path)
    assert data["count"] == 1 and data["reset_at"] == "2026-12-18T00:01:00+00:00"
    assert not data["daily"]
    assert limits.daily_notice({"message_metadata": {"server_notice": limits.DAILY}})
    limits.remember(tmp_path, limits.DAILY, "private")
    assert limits.quota(tmp_path)["limits"]["worker"]["daily"]
    write_auth_json(tmp_path, user_id="different")
    assert not limits.health(tmp_path)
    write_auth_json(tmp_path)
    clock.return_value += 1
    limits.remember_success(tmp_path, key, turn="second")
    limits.remember_worker(tmp_path, typed(), turn="first")
    assert limits.health(tmp_path)["state"] == "served"
    assert limits.quota(tmp_path)["limits"]["room"]["state"] == "refused"


def test_untrusted_and_retry(tmp_path):
    item = {
        "dynamicToolCall": {"contentItems": {"values": [{"inputText": {"text": json.dumps(ERROR) + limits.DAILY}}]}}
    }
    assert not limits.daily_notice(item)
    exc = asb._unwrap_asb_error(asb.RPC_METHODS["ATTACH"], None, dict(item, message=json.dumps(ERROR)))
    assert not limits.retry_fields(exc)
    assert not isinstance(exc, asb.UsageLimitExceededError)
    from dot_bridge.ws import _extract_server_notice

    assert _extract_server_notice({"server_notice": limits.DAILY}) is None
    assert _extract_server_notice({"message_metadata": {"server_notice": limits.DAILY}}) == limits.DAILY
    driver = Mock(signals={})
    asb.AsbTurnDriver._on_error(driver, dict(willRetry=True, error=ERROR))
    driver._finish.assert_not_called()


def test_brake(tmp_path, clock):
    write_auth_json(tmp_path)
    for i, delay in enumerate([600, 1200, 2400, 3600, 3600]):
        limits.remember_worker(tmp_path, typed("No clock"), turn=str(i))
        data = limits.health(tmp_path)
        assert data["reset_at"] is None and data["retry_after_source"] == "bridge backoff"
        clock.return_value += delay - 1
        with pytest.raises(DotWorkerLimitError):
            limits.admit(tmp_path)
        clock.return_value += 1
        with limits.request():
            limits.admit(tmp_path, claim=True)
            limits.admit(tmp_path)
            with limits.request(), pytest.raises(DotWorkerLimitError):
                limits.admit(tmp_path, claim=True)


def test_refusals_recorded_out_of_order(tmp_path):
    def record(at, turn, **fields):
        return limits._record(tmp_path, limits.WORKER, "member", at, turn=turn, **fields)

    record(10, "success", success=True)
    latest = record(30, "later", hint="Try again at 10:00 AM", source="Attach")
    both = record(20, "earlier")
    assert (both["count"], both["first"], both["at"]) == (2, 20, 30)
    assert both["turn"] == latest["turn"] and both["hint"] == latest["hint"]
    assert record(20, "earlier") == both
    assert record(5, "before-success") == both


def test_processes(tmp_path):
    write_auth_json(tmp_path)
    script = f"""from pathlib import Path
import sys
from dot_bridge import dot_limits,asb
err=asb._unwrap_asb_error(asb.RPC_METHODS['ATTACH'],None,{ERROR!r})
dot_limits.remember_worker(Path(sys.argv[1]),err,turn=sys.argv[2])
"""
    children = [subprocess.Popen([sys.executable, "-c", script, str(tmp_path), str(i)]) for i in range(2)]
    assert [c.wait(timeout=20) for c in children] == [0, 0]
    assert limits.health(tmp_path)["count"] == 2
    with pytest.raises(DotWorkerLimitError):
        limits.admit(tmp_path)


@pytest.fixture
def base(tmp_path):
    profiles = tuple(ProfileInfo(name, tmp_path / name) for name in ("one", "two"))
    for p in profiles:
        write_auth_json(p.codex_home, user_id=p.name)
    (tmp_path / ".dot_bridge").mkdir()
    return ProfileContext("gateway", tmp_path, "test", discovered=profiles)


def test_workspace_users(base):
    with pytest.raises(ProfileIsolationError):
        configure(base)
    one, two = configure(base, member_key="workspace_user").members
    assert one.account != two.account
    from dot_bridge.auth import load_auth_file

    with pytest.raises(ProfileIsolationError):
        one.verify_account(limits.identity(load_auth_file(two.profile.codex_home)))
    write_auth_json(two.profile.codex_home, user_id="one")
    with pytest.raises(ProfileIsolationError):
        configure(base, member_key="workspace_user")
    write_auth_json(two.profile.codex_home, account_id="other")
    with pytest.raises(ProfileIsolationError):
        configure(base, member_key="workspace_user")


def test_skip(base, clock):
    config = configure(base, member_key="workspace_user")
    a, b = config.members
    limits.remember_worker(a.profile.codex_home, typed(), turn="t")
    checked = []
    turn = run(DotPool(config), request(), compatible=lambda m, r: checked.append(m) is None)
    assert checked == [b] and turn.member == b
    limits.remember_worker(b.profile.codex_home, typed(), turn="t")
    with pytest.raises(DotWorkerLimitError):
        run(DotPool(config), request("second"))
    with limits.request(force=True):
        assert run(DotPool(config), request("forced")).member == a


@pytest.mark.parametrize("started", [True, False])
def test_failover(base, started):
    config = configure(base, member_key="workspace_user")
    attempts = []

    def submit(a):
        attempts.append(a.member)
        if len(attempts) == 1:
            err = AdmissionError(limits.WORKER, submission="rejected")
            if started:
                err.details["admission"] = asb.ADMISSION_STARTED
            raise err
        return a

    if started:
        with pytest.raises(AdmissionError):
            run(DotPool(config), request(), submit=submit)
        assert attempts == [config.members[0]]
    else:
        assert run(DotPool(config), request(), submit=submit).attempt.failover
        assert attempts == list(config.members)


def test_budget_and_flags():
    for mode, listing in doc_spec.listings():
        if "/workers" in mode:
            assert len(json.dumps({"tools": listing}).encode()) < 8192
            for t in listing:
                if t["name"] in ("worker_spawn", "worker_send"):
                    assert t["inputSchema"]["properties"]["force"]["type"] == "boolean"
    for cmd in ("dot-worker probe", "doctor --live --probe-worker"):
        assert cli._build_parser().parse_args([*cmd.split(), "--force"]).force


@pytest.mark.parametrize("phase", ["limited", "acquire", "started"])
def test_live_adapter_with_fake_pool(base, clock, phase, monkeypatch):
    from unittest.mock import MagicMock

    from dot_bridge.auth import load_auth_file
    from dot_bridge.worker_plane import WorkerPool

    h = Harness(base.codex_home / "gateway", default_plane="worker")
    h.stop()
    h.dispatcher.profile_ctx = base
    h.config["dot_pool"] = "dev"
    config = configure(base, member_key="workspace_user", principals=[h.config["principals"][0].principal_id])
    first, second = (m.profile.codex_home for m in config.members)

    def bundle(ctx):
        result = MagicMock()
        result.backend.auth.read.return_value = load_auth_file(ctx.codex_home)
        result.backend.get_wham_models = h.bundle.backend.get_wham_models
        return result

    h.dispatcher._get_clients.side_effect = bundle
    acquired = []
    original = WorkerPool.acquire

    def acquire(pool, *args, **kwargs):
        acquired.append(pool.home)
        if phase == "acquire" and pool.home == first:
            raise DotWorkerLimitError("fixture", method="Fork", codex_error_info=ERROR["codexErrorInfo"]["string"])
        return original(pool, *args, **kwargs)

    monkeypatch.setattr(WorkerPool, "acquire", acquire)
    if phase == "limited":
        limits.remember_worker(first, typed(), turn="prior")
    if phase == "started":
        refusal(h, "error")
    h.start()
    try:

        def send():
            return h.post("/v1/responses", dict(input="check", model="gpt-6.2-sol"), {"idempotency-key": "key"})

        response = send()
        if phase == "started":
            assert response.status_code == 400, response.text
            # Both accepted turns ended in a quota refusal before any output.
            assert acquired == [first, second]
            assert send().status_code == 400
            assert acquired == [first, second]
        else:
            assert response.status_code == 200, response.text
            assert response.headers["x-dot-bridge-profile-failover"] == "1"
            assert "Routed to pool member two." in response.headers["x-dot-bridge-limit"]
            assert limits.health(first)["count"] == 1
            assert acquired == ([second] if phase == "limited" else [first, second])
        assert len(h.asb.added) == (2 if phase == "started" else 1)
    finally:
        h.stop()


def test_force_mcp(dispatcher, tmp_path, clock):
    from test_fix_f import tool

    d, bundle = dispatcher
    home = tmp_path / "home"
    write_auth_json(home)
    limits.remember_worker(home, typed(), turn="before")
    start = tool(d, "spawn", name="blocked", prompt="check")
    assert not start["isError"], start

    def ended(name):
        for _ in range(15):  # One wait takes at most two seconds here.
            wait = tool(d, "wait", names=[name], timeout=2)["structuredContent"]
            assert "ready" in wait, wait
            if wait["ready"]:
                return wait["ready"][0]
        pytest.fail(f"{name} did not end")

    page = ended("blocked")
    assert page["error_code"] == limits.WORKER and not bundle.asb.added
    tool(d, "spawn", name="forced", prompt="check", force=True)
    page = ended("forced")
    assert page["status"] == "completed", page
    assert len(bundle.asb.added) == 1


def test_fleet_pass(tmp_path, clock):
    from pathlib import Path

    from test_f13 import record

    from dot_bridge import fleet

    _, row = record(tmp_path)
    home = Path(row["account"])
    write_auth_json(home)
    limits.remember_worker(home, typed(), turn="prior")
    value = limits.fleet_force(home)
    assert value and any(
        "http_headers.x-dot-bridge-force-once" in a for a in fleet.command(dict(row, force_pass=value))
    )
    assert limits.fleet_force(home, value)
    assert not limits.fleet_force(home, value)
    value = limits.fleet_force(home)
    limits.remember_worker(home, typed(), turn="next")
    assert not limits.fleet_force(home, value)


def test_h8c_untyped_failures_and_local_replays_are_not_refusals(tmp_path, clock):
    error = ConnectionError("USAGE_LIMIT_EXCEEDED")
    limits.remember_worker(tmp_path, error)
    assert not (tmp_path / ".dot_bridge" / "dot_worker_limit.json").exists()
    write_auth_json(tmp_path)
    limits.remember_worker(tmp_path, typed(), turn="original")
    original = limits.health(tmp_path)
    replay = limits.refusal(original)
    clock.return_value += 30
    for failure in (error, replay):
        limits.remember_worker(tmp_path, failure)
        current = limits.health(tmp_path)
        assert current["count"] == 1 and current["observed_at"] == original["observed_at"]
