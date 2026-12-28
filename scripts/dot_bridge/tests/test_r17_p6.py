# SPDX-License-Identifier: 0BSD
"""R17 pool ownership, hedge delivery and usage regressions. Offline only."""

import time
from dataclasses import replace

import pytest
import test_w3_f as pool_cases
import test_w3_g as hedge_cases
from test_w3_f import ANSWER, dispatch, refuse, request, run
from test_w3_g import END

from dot_bridge import hedge
from dot_bridge.errors import BackendError
from dot_bridge.pool import DotPool, PoolError
from dot_bridge.provider_bridge import Out

base = pool_cases.base
config = pool_cases.config
setup = hedge_cases.setup


def unexpected(*args):
    pytest.fail("unexpected dispatch")


def test_p01_detached_receipt_survives_lru_and_restart(config):
    p = DotPool(config)
    req = request(None, submission_key="detached")
    first = run(p, req, response="A")
    run(p, request("b"), response="B")
    for router in (p, DotPool(config)):
        found = run(router, req, submit=unexpected, compatible=unexpected, reattach=lambda a: a)
        assert found.member == first.member
        assert found.attempt.receipt_key == first.attempt.receipt_key
        assert found.attempt.completed


@pytest.mark.parametrize("header", ["x-codex-turn-id", "turn-id", "x-client-request-id", "x-request-id"])
def test_p02_aliases(config, header):
    from dot_bridge import replay

    req = request(None)
    key = replay.request_identity(req, {header: "unique"})
    assert key
    p = DotPool(config)
    first = run(p, req, identity=key, payload_digest="payload")
    assert first.attempt.keyed
    second = run(p, req, identity=key, payload_digest="payload", reattach=lambda a: a, submit=unexpected)
    assert second.attempt.receipt_key == first.attempt.receipt_key
    assert run(p, req, identity=key, payload_digest="different").attempt.receipt_key != first.attempt.receipt_key


def test_p03_managed_active_is_not_idle(config, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    p = DotPool(config)
    with dispatch(p, request(), environment="managed") as active:
        now += 1801
        run(DotPool(config), request("unrelated"))
        active.finish(response_id="active", output_items=[ANSWER])
    assert run(p, request(previous_response_id="active"), environment="managed").member == active.member


@pytest.mark.parametrize("signal", ["before_dispatch", "submission"])
def test_p04_preserve_proven_refusal(config, signal):
    pool = DotPool(config)
    initial = run(pool, request())
    error = BackendError("refused", status_code=429, retry_after=7)
    setattr(error, signal, True if signal == "before_dispatch" else "rejected")

    def reject(a):
        raise error

    req = request(text="next", submission_key="key")
    with pytest.raises(BackendError) as info:
        run(pool, req, submit=reject, reattach=unexpected)
    assert info.value is error and error.retry_after == 7
    assert run(pool, req).member == initial.member


def test_p05_replay_never_rewinds(config):
    pool = DotPool(config)
    a = request(submission_key="a")
    b = request(text="delta", previous_response_id="A", submission_key="b")
    run(pool, a, response="A")
    run(pool, b, response="B")
    for req, key in [(b, "B"), (a, "A")]:
        run(pool, req, response=key, submit=unexpected, reattach=lambda x: x, pending=["stale"])
    assert not run(pool, request(previous_response_id="B")).attempt.fresh


def test_p06_missing_primary_diagnostics(setup):
    ledger, _, ex, prepare = setup

    def broken():
        raise AttributeError("_final_effort")

    ex.log_fields = broken
    race = prepare()
    race.prime(0)
    try:
        assert list(race.stream(1))[-1] == END
    finally:
        race.close()
    ledger.record_turn(
        profile="local",
        plane=race.route,
        response_id=race.response_id,
        usage=race.response_usage,
        status=race.final_status,
        **hedge.attempt_fields(race),
    )
    rows = [r for r in ledger.read_records() if r.get("response_digest")]
    assert len(rows) == 2 and sum(r["winner"] for r in rows) == 1
    loser = next(r for r in rows if not r["winner"])
    assert loser["total_tokens"] == 4 and loser["metadata_incomplete"]


@pytest.mark.parametrize("branch", ["healthy", "primary", "spare"])
def test_p07_image_first(setup, branch):
    _, _, ex, prepare = setup
    image = Out(
        "image_generation",
        item={"id": "ig_1", "status": "completed", "artifact": {"purpose": "generated", "id": "file"}},
    )
    events = [image, Out("text", text="after"), END]
    target = ex.spare if branch == "spare" else ex
    target.events = events
    race = prepare(seconds=0 if branch == "healthy" else 0.05)
    try:
        race.prime(0)
        assert not race.early_failure()
        assert list(race.stream(1)) == events
        assert race.selected.ex is target
    finally:
        race.close()


@pytest.mark.parametrize("n", [1, 2])
def test_p08_cross_home_join_only_unique(config, monkeypatch, n):
    from test_usage_report import meta, rec, rollout, write_rollout

    from dot_bridge import usage_report
    from dot_bridge.analytics import AnalyticsLedger

    origin, remote = [m.profile for m in config.members]
    monkeypatch.setattr(usage_report, "discover_profiles", lambda _: [origin, remote])
    write_rollout(
        origin.codex_home,
        "client",
        rollout(meta(provider="dot_bridge"), rec("resp_win", {"input_tokens": 9, "total_tokens": 9}, "m")),
    )
    for ctx in (origin, remote):
        ledger = AnalyticsLedger(ctx.codex_home)
        ledger.record_turn(
            profile=ctx.name,
            account=ctx.name + "-account",
            plane="worker",
            pool="dev",
            status="completed",
            response_id="resp_win",
            client_home=origin.codex_home,
            winner=ctx == remote or n == 2,
            usage={"input_tokens": 9 if ctx == remote else 3},
        )
        assert str(origin.codex_home) not in ledger.ledger_path.read_text()
    report = usage_report.collect(origin, sources={"bridge", "codex"}, all_profiles=True, claude_dirs=None)
    assert sum(r.total for r in report.records) == (12 if n == 1 else 21)
    assert report.sources["bridge"]["duplicates_dropped"] == int(n == 1)
    assert report.sources["bridge"]["ambiguous_overlap"] == int(n == 2)


def test_p09_unverified_account_is_unknown(tmp_path):
    from dot_bridge.analytics import AnalyticsLedger

    ledger = AnalyticsLedger(tmp_path)
    ledger.record_turn(profile="local", plane="worker", status="completed", first_output_ms=5000)
    assert not hedge.degraded(ledger, "local", 1)
    assert set(ledger.summarize(group_by="account")["groups"]) == {"unknown"}
    ledger.record_turn(profile="local", account="verified-A", plane="worker", status="completed", first_output_ms=5000)
    assert hedge.degraded(ledger, "verified-A", 1)
    assert not hedge.degraded(ledger, "verified-B", 1)


def test_p10_same_account_verified_after_restart(config):
    from dot_bridge.errors import AuthError

    config = replace(config, members=config.members[:1])
    with dispatch(DotPool(config), request()) as turn:
        turn.finish(error_code="auth_error")

    def failed(m, settings):
        raise AuthError("failed")

    for verify in (failed, lambda m, s: "two", None):
        with pytest.raises(PoolError):
            run(DotPool(config, verify_login=verify, queue_s=0), request(), submit=unexpected)
    ok = DotPool(config, verify_login=lambda m, s: "one")
    assert run(ok, request()).member == config.members[0]
    assert run(DotPool(config), request()).member == config.members[0]


def test_p11_bad_probe_configuration_not_health(config):
    from dot_bridge.errors import ValidationError
    from dot_bridge.pool import ProbeResult

    config = replace(config, probe=True, members=config.members[:1])

    pool_cases.prior_canary_failure(config)

    def bad(m, settings):
        raise ValidationError("Canaries require environment-free Dot workers.")

    with pytest.raises(ValidationError):
        run(DotPool(config, probe=bad, queue_s=0), request(), submit=unexpected)
    assert run(DotPool(config, probe=lambda m, s: ProbeResult("completed")), request()).member == config.members[0]


@pytest.mark.parametrize("admission", [False, True])
def test_canary_policy_stops_before_another_member(config, admission):
    from dot_bridge.errors import PolicyRefusal
    from dot_bridge.pool import ProbeResult

    calls = []

    def probe(member, settings):
        calls.append(member.account)
        if admission:
            raise PolicyRefusal("service reason")
        return ProbeResult("failed", "cyber_policy")

    for member in config.members:
        pool_cases.prior_canary_failure(replace(config, members=[member]))
    with pytest.raises(PolicyRefusal):
        run(DotPool(replace(config, probe=True), probe=probe, queue_s=0), request(), submit=unexpected)
    assert len(calls) == 1


def test_p12_deadline_and_release(config, monkeypatch):
    import threading
    from types import SimpleNamespace

    from dot_bridge import pool as pool_module
    from dot_bridge.pool import ProbeResult

    config = replace(config, probe=True, members=config.members[:1])
    expired = threading.Event()
    release = threading.Event()
    returned = threading.Event()
    deadline = 100.0
    clock = SimpleNamespace(monotonic=lambda: deadline if expired.is_set() else deadline - 60, time=time.time)
    monkeypatch.setattr(pool_module, "time", clock)
    seen = []

    def slow(member, settings):
        seen.append(settings)
        with pool._condition:
            expired.set()
            pool._condition.notify_all()
        release.wait(30)
        returned.set()
        return ProbeResult("completed")

    pool_cases.prior_canary_failure(config)
    pool = DotPool(config, probe=slow, capacity=1)
    try:
        with pytest.raises(PoolError):
            run(pool, request(), deadline=deadline, submit=unexpected)
        assert not returned.is_set()
        assert seen and seen[0]["deadline"] == deadline and seen[0]["cancel"].is_set()
        assert pool._load[config.members[0].account].running == 0
    finally:
        release.set()
        with pool._condition:
            assert pool._condition.wait_for(lambda: not pool._checks, timeout=30)
    assert not pool._store.health(config.members[0].account).success


def test_p13_private_client_groups(tmp_path):
    import datetime as dt

    from dot_bridge import analytics
    from dot_bridge.profiles import resolve_profile
    from dot_bridge.usage_report import collect, group_key

    ledger = analytics.AnalyticsLedger(tmp_path)
    ledger.host = "raw-client-123"
    ledger.host_version = "private-value"
    for surface, client in [
        ("responses", "codex_cli_rs"),
        ("mcp", "claude-code"),
        ("cli", "dot_bridge"),
        ("mcp", "raw-client-123"),
    ]:
        with analytics.client_context(client):
            ledger.record_turn(
                profile="p", plane="worker", surface=surface, status="completed", usage={"input_tokens": 2}
            )
    expected = {"codex", "claude", "dot_bridge", "unknown"}
    assert set(ledger.summarize(group_by="client")["groups"]) == expected
    assert ledger.summarize(group_by="surface", client="codex")["groups"].keys() == {"responses"}
    assert len(ledger.read_records(surface="mcp")) == 2
    data = ledger.ledger_path.read_text()
    assert "raw-client" not in data and "private-value" not in data
    report = collect(resolve_profile(codex_home=tmp_path), sources={"bridge"}, all_profiles=False, claude_dirs=None)
    assert {group_key(r, "client", dt.UTC)[0] for r in report.records} == expected


def test_p01_replay_after_migration_and_cooldown(config):
    pool = DotPool(config, queue_s=0)
    a = request(submission_key="early")
    first = run(pool, a, response="A")

    def move(attempt):
        if attempt.member == first.member:
            refuse(attempt)
        return attempt

    b = request(items=[*a.items, ANSWER, *request(text="next").items], submission_key="later")
    second = run(pool, b, response="B", submit=move)
    assert second.member != first.member
    restarted = DotPool(config, queue_s=0)
    replay = run(restarted, a, submit=unexpected, compatible=unexpected, reattach=lambda x: x, response="A")
    assert replay.member == first.member and replay.attempt.completed
    assert run(restarted, request(previous_response_id="B")).member == second.member


def test_p02_normalized_key_beats_trace_changes(config):
    pool = DotPool(config)
    original = request(None, turn_id="trace-1", submission_key="stable")
    scope = dict(identity=("idempotency", "stable"), payload_digest="semantic")
    first = run(pool, original, **scope)
    replay = run(pool, replace(original, turn_id="trace-2"), submit=unexpected, reattach=lambda a: a, **scope)
    assert replay.attempt.receipt_key == first.attempt.receipt_key
    assert run(pool, original, principal_id="client", **scope).attempt.receipt_key != first.attempt.receipt_key


def test_p03_abandoned_intent_reconciles_after_expiry(config, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    req = request(submission_key="restart")
    with dispatch(DotPool(config), req, environment="managed") as old:
        pass
    now += 14401
    pool = DotPool(config)
    run(pool, request("other"))
    with pytest.raises(PoolError, match="reattach"):
        run(pool, request(text="changed"), environment="managed", submit=unexpected)
    attached = run(pool, req, environment="managed", submit=unexpected, reattach=lambda a: a)
    assert attached.attempt == old.attempt


def test_p12_close_cancels_inflight_probe(config):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from dot_bridge.pool import ProbeResult

    started = threading.Event()
    stopped = threading.Event()

    def slow(member, settings):
        started.set()
        if settings["cancel"].wait(3):
            stopped.set()
        return ProbeResult("completed")

    pool_cases.prior_canary_failure(config)
    pool = DotPool(replace(config, probe=True), probe=slow)
    with ThreadPoolExecutor(1) as executor:
        pending = executor.submit(run, pool, request(), submit=unexpected)
        assert started.wait(2)
        pool.close()
        with pytest.raises(PoolError):
            pending.result(2)
        assert stopped.wait(2)
    with pytest.raises(PoolError):
        run(pool, request(), submit=unexpected)


def test_p08_same_response_on_independent_client_homes(config):
    from dot_bridge.analytics import AnalyticsLedger

    ledger = AnalyticsLedger(config.members[0].profile.codex_home)
    for m in config.members:
        ledger.record_turn(
            profile="member",
            account="verified",
            plane="worker",
            status="completed",
            response_id="resp_repeat",
            client_home=m.profile.codex_home,
            usage={"input_tokens": 9},
        )
    assert ledger.summarize()["totals"]["total_tokens"] == 18


def test_p05_disconnect_after_published_receipt(config):
    from dot_bridge import replay

    pool = DotPool(config)
    req = request(None, submission_key="complete")
    with dispatch(pool, req) as turn, replay.claim(turn.member.profile.codex_home, turn.attempt.receipt_key) as receipt:
        turn.attempt.request.receipt = receipt
        receipt.response_id = "A"
        receipt.publish({}, {"id": "A", "output": [ANSWER]})
        turn.finish(response_id="A", error_code="client_disconnected", output_items=[ANSWER])
    again = run(pool, req, submit=unexpected, reattach=lambda a: a)
    assert again.attempt.completed and again.member == turn.member


@pytest.fixture
def gateway(tmp_path, config, monkeypatch):
    from unittest.mock import MagicMock

    from provider_harness import Harness
    from test_worker_plane import done, notif

    from dot_bridge import http_server
    from dot_bridge.analytics import AnalyticsLedger

    h = Harness(tmp_path, fallback_plane="none")
    h.stop()
    principal = h.config["principals"][0].principal_id
    cfg = replace(config, principals=frozenset([principal]))
    monkeypatch.setattr(http_server, "load_dot_pool", lambda *_: cfg)
    h.config["dot_pool"] = cfg.id
    h.bundles = {"default": h.bundle}
    for member in cfg.members:
        ctx = member.profile
        bundle = MagicMock()
        bundle.backend.get_wham_models = h.bundle.backend.get_wham_models
        bundle.backend.auth.read.return_value.account_id = ctx.name
        bundle.ledger = AnalyticsLedger(ctx.codex_home)
        h.bundles[ctx.name] = bundle
    h.dispatcher._get_clients.side_effect = lambda ctx: h.bundles[ctx.name]
    h.asb.script = lambda t, u, _: [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="answer"), done(t, u)]
    h.start()
    try:
        yield h
    finally:
        h.stop()


@pytest.mark.parametrize("stream", [False, True])
def test_p02_http_aliases_and_unkeyed_repeats(gateway, stream):
    h = gateway
    path = "/v1/responses"
    for header in ("x-codex-turn-id", "turn-id", "x-client-request-id", "x-request-id"):
        body = dict(model="gpt-6.3-astra", input="repeat " + header, stream=stream)
        before = len(h.asb.added)
        first = h.post(path, body, {header: "unique"})
        assert first.status_code == 200
        again = h.post(path, body, {header: "unique"})
        assert first.content == again.content and again.headers.get("x-dot-bridge-replayed") == "true"
        assert len(h.asb.added) == before + 1
    for _ in range(2):
        assert h.post(path, body, {"session-id": "same", "x-client-request-id": "same"}).status_code == 200
    assert len(h.asb.added) == before + 3


def test_p05_http_replay_after_advance(gateway):
    h = gateway

    def send(text, previous=None):
        body = dict(model="gpt-6.3-astra", input=text)
        if previous:
            body["previous_response_id"] = previous
        res = h.post("/v1/responses", body, {"thread-id": "joined", "Idempotency-Key": text})
        assert res.status_code == 200
        return res.json()["id"]

    first = send("a")
    second = send("b", first)
    assert send("b", first) == second
    assert send("a") == first
    assert send("c", second) != second
    assert len(h.asb.added) == 3


def test_p01_http_retry_after_restart_does_not_use_new_member(gateway):
    h = gateway
    path = "/v1/responses"
    keyed = {"Idempotency-Key": "durable"}
    body = dict(model="gpt-6.3-astra", input="repeat after restart")
    first = h.post(path, body, keyed)
    assert first.status_code == 200
    h.restart()
    assert h.post(path, dict(body, input="different")).status_code == 200
    again = h.post(path, body, keyed)
    assert again.headers.get("x-dot-bridge-replayed") == "true" and again.content == first.content
    assert len(h.asb.added) == 2
    h.bundles["one"].backend.auth.read.return_value.account_id = "changed"
    denied = h.post(path, body, keyed)
    assert denied.status_code in (403, 503) and denied.content != first.content
    assert len(h.asb.added) == 2


def test_p04_http_nonquota_then_retry(gateway, monkeypatch):
    from dot_bridge.errors import AsbRpcError

    h = gateway
    add = h.asb.add_user_message
    calls = []

    def refuse_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise AsbRpcError("refused", status_code=429, retry_after=3)
        return add(*args, **kwargs)

    monkeypatch.setattr(h.asb, "add_user_message", refuse_once)
    body = dict(model="gpt-6.3-astra", input="same")
    headers = {"thread-id": "retry", "Idempotency-Key": "key"}
    first = h.post("/v1/responses", body, headers)
    assert first.status_code != 200 and len(calls) == 1
    second = h.post("/v1/responses", body, headers)
    assert second.status_code == 200 and len(calls) == 2


def test_p10_http_verifies_quarantine_on_next_use(gateway, config):
    h = gateway
    router = h.server.state.dot_pool
    for member in config.members:
        router._store.note(member.account, code="auth_error")
    h.restart()
    body = dict(model="gpt-6.3-astra", input="ok")
    assert h.post("/v1/responses", body).status_code == 200
    h.bundles["one"].backend.list_dots.assert_called_once_with(use_cache=False)
    assert not h.server.state.dot_pool._store.health(config.members[0].account).quarantined


def test_p11_http_incompatible_probe_fails_at_start(gateway, monkeypatch):
    from dot_bridge import http_server
    from dot_bridge.errors import ValidationError

    cfg = replace(gateway.server.state.dot_pool.config, probe=True)
    gateway.stop()
    monkeypatch.setattr(http_server, "load_dot_pool", lambda *_: cfg)
    gateway.config["worker_environment"] = "managed"
    with pytest.raises(ValidationError, match="Canaries"):
        gateway.start()
    assert not gateway.asb.added


def test_p01_active_only_image_retries_on_original_member(config):
    from dot_bridge import replay

    pool = DotPool(config)
    req = request(None, submission_key="image")
    with dispatch(pool, req) as first, replay.claim(first.member.profile.codex_home, first.attempt.receipt_key) as rec:
        first.attempt.request.receipt = rec
        rec.save(state="active", turn_id="verified", response_id="A")
        first.finish(response_id="A")
    run(pool, request("elsewhere"))
    retry = run(DotPool(config), req, submit=unexpected, compatible=unexpected, reattach=lambda a: a)
    assert retry.member == first.member and retry.attempt.receipt_key == first.attempt.receipt_key
    assert not retry.attempt.completed
    assert run(pool, request(None, previous_response_id="A")).member == first.member


def test_p05_disconnect_before_publication_keeps_unresolved_intent(config):
    from dot_bridge import replay

    req = request(previous_response_id="A", submission_key="unfinished")
    pool = DotPool(config)
    run(pool, request(), response="A")
    with dispatch(pool, req) as turn, replay.claim(turn.member.profile.codex_home, turn.attempt.receipt_key) as rec:
        turn.attempt.request.receipt = rec
        rec.save(state="active", turn_id="verified", response_id="B")
        turn.finish(response_id="B", error_code="client_disconnected")
    with pytest.raises(PoolError, match="reattach"):
        run(DotPool(config), request(text="new"), submit=unexpected)
    retry = run(pool, req, response="B", submit=unexpected, reattach=lambda a: a)
    assert retry.member == turn.member and not retry.attempt.completed
    assert run(pool, request(previous_response_id="B")).member == turn.member


def test_p01_http_generated_image_uses_verified_history(gateway, config):
    import base64

    from test_w3_d import png
    from test_worker_plane import done, notif

    h = gateway
    encoded = base64.b64encode(png()).decode()

    def image(thread, turn, text):
        item = {"imageGeneration": {"id": "ig_1", "status": "completed", "result": encoded}}
        h.asb.listed_turns[thread] = [{"id": turn, "status": "completed", "items": [item]}]
        return [notif("itemCompleted", threadId=thread, turnId=turn, item=item), done(thread, turn)]

    h.asb.script = image
    body = dict(model="gpt-6.3-astra", input="draw")
    headers = {"Idempotency-Key": "image"}
    for _ in range(2):
        result = h.post("/v1/responses", body, headers)
        assert result.status_code == 200 and encoded in result.text
        assert len(h.asb.added) == 1
    for member in config.members:
        receipts = member.profile.codex_home / ".dot_bridge" / "replay"
        assert all(encoded not in path.read_text() for path in receipts.glob("*.json"))


def test_p13_http_client_account_and_origin(gateway, config):
    from dot_bridge.analytics import _digest, client_scope

    h = gateway
    body = dict(model="gpt-6.3-astra", input="hello")
    assert h.post("/v1/responses", body, {"User-Agent": "codex_cli_rs/1.2.3 private-name"}).status_code == 200
    h.stop()
    ledger = h.bundles["one"].ledger
    [row] = ledger.read_records(client="codex", surface="responses")
    assert row["status"] == "completed" and row["client_scope"] == client_scope(h.home)
    assert row["account"] == _digest("account", config.members[0].account)
    assert "private-name" not in ledger.ledger_path.read_text()


def test_p01_concurrent_keyed_requests_share_one_receipt(config):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    first = threading.Event()
    second = threading.Event()
    req = request(None, submission_key="concurrent")
    router = DotPool(config)
    restarted = DotPool(config)

    def submit(attempt):
        first.set()
        assert second.wait(3)
        return attempt

    with ThreadPoolExecutor(1) as workers:
        pending = workers.submit(run, router, req, submit=submit)
        assert first.wait(3)
        second.set()
        recovered = run(restarted, req, submit=unexpected, reattach=lambda a: a)
        assert recovered.attempt.completed
        assert pending.result().attempt.receipt_key == recovered.attempt.receipt_key


def test_catalog_refusal_counts_on_the_pool_member(gateway, config):
    from dot_bridge.dot_limits import snapshot
    from dot_bridge.errors import PolicyRefusal

    h = gateway
    member, other = config.members
    catalog = h.bundles[member.profile.name].backend.get_wham_models
    catalog.side_effect = PolicyRefusal("catalog reason")
    for _ in range(2):
        response = h.post("/v1/responses", dict(model="gpt-6.3-astra", input="question"))
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "cyber_policy"
    catalog.assert_called_once()
    assert not h.asb.added
    homes = (member.profile.codex_home, other.profile.codex_home, h.home)
    assert [snapshot(home)["policy_refusals"]["count"] for home in homes] == [1, 0, 0]


def test_policy_during_pool_login_check_ends_request(gateway, config):
    from dot_bridge.errors import PolicyRefusal
    from dot_bridge.dot_limits import snapshot

    h = gateway
    router = h.server.state.dot_pool
    for member in config.members:
        router._store.note(member.account, code="auth_error")
    first, second = config.members
    check = h.bundles[first.profile.name].backend.list_dots
    check.side_effect = PolicyRefusal("verification declined")
    for _ in range(2):
        response = h.post("/v1/responses", dict(model="gpt-6.3-astra", input="question"))
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "cyber_policy"
    check.assert_called_once()
    h.bundles[second.profile.name].backend.list_dots.assert_not_called()
    assert not h.asb.added
    assert snapshot(first.profile.codex_home)["policy_refusals"]["count"] == 1


def test_refused_canary_survives_ledger_write_failure(gateway, monkeypatch):
    from dot_bridge import http_server
    from test_worker_plane import notif

    h = gateway
    cfg = replace(h.server.state.dot_pool.config, probe=True)
    monkeypatch.setattr(http_server, "load_dot_pool", lambda *_: cfg)
    h.restart()
    pool_cases.prior_canary_failure(cfg)
    ledger = h.bundles[cfg.members[0].profile.name].ledger

    def failed_write(**kwargs):
        raise OSError("write failed")

    monkeypatch.setattr(ledger, "record_turn", failed_write)
    h.asb.script = lambda t, u, _: [
        notif("error", threadId=t, turnId=u, willRetry=False, error={"code": "cyber_policy"})
    ]
    for _ in range(2):
        response = h.post("/v1/responses", dict(model="gpt-6.3-astra", input="question"))
        assert response.status_code == 400 and response.json()["error"]["code"] == "cyber_policy"
    assert len(h.asb.added) == 1


def test_pool_reader_waiting_for_refused_catalog(gateway, config, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from dot_bridge.dot_limits import snapshot
    from dot_bridge.errors import PolicyRefusal

    h = gateway
    store = h.server.state.dot_pool._store
    lock = store.lock
    fetching, retry_arrived = Event(), Event()

    def observe_lock(**kwargs):
        if fetching.is_set():
            retry_arrived.set()
        return lock(**kwargs)

    def refuse(**kwargs):
        fetching.set()
        assert retry_arrived.wait(5)
        raise PolicyRefusal()

    monkeypatch.setattr(store, "lock", observe_lock)
    catalog = h.bundle.backend.get_wham_models
    catalog.side_effect = refuse
    args = ("/v1/responses", dict(model="gpt-6.3-astra", input="question"), {"idempotency-key": "original"})
    with ThreadPoolExecutor(2) as clients:
        first = clients.submit(h.post, *args)
        assert fetching.wait(5)
        second = clients.submit(h.post, *args)
        for pending in (first, second):
            response = pending.result(10)
            assert response.status_code == 400 and response.json()["error"]["code"] == "cyber_policy"
    catalog.assert_called_once()
    assert not h.asb.added
    assert snapshot(config.members[0].profile.codex_home)["policy_refusals"]["count"] == 1
