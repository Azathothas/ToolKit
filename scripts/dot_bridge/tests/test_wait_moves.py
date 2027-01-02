# SPDX-License-Identifier: 0BSD
"""Only a profitable, fully replayable next turn may voluntarily leave an open worker."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest

from dot_bridge import analytics, codex_limits, dot_limits, placement, quota_cache
from dot_bridge.gateway_share import ShareLimit
from dot_bridge.pool import AdmissionError, DotPool, Windows
from test_w3_f import ANSWER, CALL, RESULT, base, configure, request, run  # noqa: F401


@pytest.fixture
def scenario(base, monkeypatch):  # noqa: F811
    return make_scenario(base, monkeypatch)


def make_scenario(base, monkeypatch, extra=()):  # noqa: F811
    from dot_bridge.profiles import ProfileInfo

    for name in extra:
        home = base.codex_home / name
        home.mkdir()
        base = replace(base, discovered=(*base.discovered, ProfileInfo(name, home)))
    config = configure(base, members=[p.name for p in base.discovered])
    pool = DotPool(config)
    a, b = config.members[:2]
    state = dict(open=False, due=False, sampled=True, measured=True, used=0.95, end=2_000_000_000)

    def evidence(home):
        if home != a.profile.codex_home and not state["open"]:
            return dict(state="refused", count=1, retry_after="2040-01-01T00:00:00+00:00")
        return dict(state="served", count=0, probe_due=home == b.profile.codex_home and state["due"])

    monkeypatch.setattr(dot_limits, "health", evidence)
    monkeypatch.setattr(dot_limits, "member_evidence", evidence)

    def observe(m, limits, model, client_home):
        return [placement.Window(state["end"], state["used"] if m == a else 0, 10_000, state["measured"])], (
            [1000] if state["sampled"] else []
        )

    monkeypatch.setattr(placement.Observations, "read", lambda self, *args: observe(*args))
    window = Windows(lambda attempt: 872000, lambda m, req: 872000, lambda req, size: True)

    def start(name="initial", *, pending=(), waited=True, environment="none"):
        req = request(name)
        output = (ANSWER, CALL) if pending else (ANSWER,)
        assert run(pool, req, waited=waited, pending=pending, output=output, environment=environment).member == a
        req.items = [
            *req.items,
            *output,
            RESULT if pending else {"type": "message", "role": "user", "content": "continue"},
        ]
        return req

    return pool, a, b, state, start, window


@pytest.mark.parametrize(
    "guard",
    [
        "unmarked",
        "pending",
        "delta",
        "edited",
        "incomplete",
        "environment",
        "artifact",
        "attachment",
        "small window",
        "unknown window",
        "cannot fit",
        "reset",
        "no sample",
        "uncalibrated",
        "under budget",
        "probe due",
        "cost exceeds relief",
        "restart",
        "signed out",
        "quarantined",
    ],
)
def test_move_guards_keep_the_owner(scenario, guard):
    pool, a, b, state, start, window = scenario
    env = "managed" if guard == "environment" else "none"
    req = start(waited=guard != "unmarked", pending=("c1",) if guard == "pending" else (), environment=env)
    state.update(open=True, sampled=guard != "no sample", measured=guard != "uncalibrated")
    options = dict(windows=window, full_history=guard != "incomplete", environment=env)
    if guard == "delta":
        req.previous_response_id = "resp"
        req.items = req.items[-1:]
    if guard == "edited":
        req.items[0] = {"type": "message", "role": "user", "content": "edited task"}
    if guard == "artifact":
        options["artifact_account"] = a.account
    if guard == "attachment":
        req.has_attachments = True
    if guard in ("small window", "unknown window"):
        options["windows"] = replace(window, largest=lambda m, req: 20 if guard == "small window" else None)
    if guard == "cannot fit":
        options["windows"] = replace(window, fits=lambda req, size: False)
    if guard == "reset":
        state["end"] = 1
    if guard == "under budget":
        state["used"] = 0.9
    if guard == "probe due":
        state["due"] = True
        pool._test_limit = lambda *args: pytest.fail("a balancing move started a probe")
    if guard == "cost exceeds relief":
        req.tools = [{"name": "large", "description": "x" * 4096}]
    if guard == "restart":
        pool = DotPool(pool.config)
    if guard == "signed out":
        options["compatible"] = lambda m, r: m == a
    if guard == "quarantined":
        pool._store.note(b.account, code="auth_error")
    assert run(pool, req, **options).member == a


def test_simultaneous_moves_recompute_the_source(scenario):
    pool, a, b, state, start, window = scenario
    first, second = start("first"), start("second")
    state.update(open=True, used=0.85)
    reserved, finish = Event(), Event()

    def hold(member, conversation):
        assert member == b
        reserved.set()
        assert finish.wait(10)

    with ThreadPoolExecutor(2) as executor:
        moved = executor.submit(run, pool, first, windows=window, admit_member=hold)
        try:
            assert reserved.wait(10)
            assert run(pool, second, windows=window).member == a
        finally:
            finish.set()
        turn = moved.result(10)
        assert turn.member == b and turn.attempt.failover and turn.attempt.request.untrimmed


@pytest.mark.parametrize("when", ["share", "submission"])
def test_declined_move_restores_the_owner_and_its_forecast(scenario, when):
    pool, a, b, state, start, window = scenario
    req = start()
    state.update(open=True)
    tried = []

    def admit(member, conversation):
        tried.append(member)
        if when == "share" and member == b:
            raise ShareLimit("account", b.profile.name, 1, None, 10, 0)

    def submit(attempt):
        if when == "submission" and attempt.member == b:
            raise AdmissionError(dot_limits.WORKER, submission="rejected", retry_after=5)
        return attempt

    assert run(pool, req, windows=window, admit_member=admit, submit=submit).member == a
    assert tried == [b, a]
    with pool._store.transaction() as db:
        assert db.execute("SELECT account, work, replay, tentative FROM active_work").fetchall() == [
            (a.account, 1000, 0, 0)
        ]


def test_capped_cost_uses_only_measured_tokens_between_window_readings(base):  # noqa: F811
    config = configure(base)
    member = config.members[0]
    home = member.profile.codex_home
    ledger = analytics.AnalyticsLedger(home)
    observe = placement.Observations()
    now = datetime.now(UTC)
    end = (now + timedelta(hours=1)).isoformat()
    model = "capped"

    def read(seconds, used):
        quota_cache.store_preflight(
            home, dict(five_hour_window=dict(used_percent=used, reset_at=end)), now=now - timedelta(seconds=seconds)
        )
        windows, samples = observe.read(member, codex_limits, model, home)
        return windows[0], samples

    assert read(120, 10)[0].capacity is None
    for plane, count in [("subagent", 200), ("worker", 40000)]:
        ledger.record_turn(
            profile="first",
            plane=plane,
            model=model,
            status="completed",
            client_home=home,
            ts=(now - timedelta(seconds=90)).isoformat(),
            usage=dict(total_tokens=count),
        )
    window, samples = read(60, 12)
    assert window.capacity == pytest.approx(10000) and samples == [200]
    ledger.record_turn(
        profile="first",
        plane="subagent",
        model="different",
        status="completed",
        client_home=home,
        ts=(now - timedelta(seconds=30)).isoformat(),
        usage=dict(total_tokens=100),
    )
    assert read(10, 13)[0].capacity is None


def test_ordinary_conversations_count_toward_destination_use(scenario):
    pool, a, b, state, start, window = scenario
    req = start()
    state.update(open=True)
    # This ordinary conversation has no wait marker. Its expected work still occupies the destination.
    for i in range(10):
        assert run(pool, request(f"ordinary-{i}"), compatible=lambda m, r: m == b).member == b
    assert run(pool, req, windows=window).member == a


@pytest.mark.parametrize("cost,move", [(1000, False), (999, True)])
def test_reduction_must_exceed_replay_by_a_positive_amount(scenario, cost, move):
    pool, a, b, state, start, window = scenario
    req = start()
    state.update(open=True)
    req.tools = [{"name": "tool", "description": ""}]
    req.tools[0]["description"] = "x" * (4 * (cost - placement.input_tokens(req)))
    assert placement.input_tokens(req) == cost
    assert run(pool, req, windows=window).member == (b if move else a)


def test_waited_transcript_without_thread_id_can_move(scenario):
    pool, a, b, state, start, window = scenario
    req = start(None)
    state.update(open=True)
    moved = run(pool, req, windows=window)
    assert moved.member == b
    assert moved.attempt.request.items == req.items


@pytest.mark.parametrize("code", ["reauth_required", "model_unavailable"])
def test_destination_becomes_ineligible_before_start(scenario, code):
    from dot_bridge.errors import BridgeError

    pool, a, b, state, start, window = scenario
    req = start()
    state.update(open=True)
    attempts = []

    def submit(attempt):
        attempts.append(attempt.member)
        if attempt.member == b:
            refused = BridgeError("Destination refused before dispatch", code=code)
            refused.turn_closed = "unsent"
            raise refused
        return attempt

    turn = run(pool, req, windows=window, submit=submit)
    assert attempts == [b, a]
    assert turn.member == a and not turn.headers and not turn.attempt.fresh


def test_destination_signout_without_receipt_proof_keeps_intent(scenario):
    from dot_bridge.errors import AuthError

    pool, _, b, state, start, window = scenario
    req = start()
    state.update(open=True)
    attempts = []

    def submit(attempt):
        attempts.append(attempt.member)
        raise AuthError("Sign-in expired during submission")

    with pytest.raises(AuthError):
        run(pool, req, windows=window, submit=submit)
    assert attempts == [b]
    with pool._store.transaction() as db:
        assert db.execute("SELECT json_extract(data, '$.intent.account') FROM routes").fetchone() == (b.account,)


@pytest.mark.parametrize("gap", ["none", "unmeasured", "malformed"])
def test_move_requires_observed_destination_usage(base, monkeypatch, gap):  # noqa: F811
    import json

    pool = DotPool(configure(base))
    a, b = pool.config.members
    now = datetime.now(UTC)
    req = request()
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="served", count=0))
    monkeypatch.setattr(dot_limits, "member_evidence", dot_limits.health)
    for m in (a, b):
        ledger = analytics.AnalyticsLedger(m.profile.codex_home)
        ledger.state_dir.mkdir(exist_ok=True)

        def row(seconds, tokens, status="completed"):
            return json.dumps(
                dict(
                    ts=(now - timedelta(seconds=seconds)).isoformat(),
                    client=analytics.current_client(),
                    model=req.model,
                    plane="worker",
                    status=status,
                    total_tokens=tokens,
                    usage_known=tokens is not None,
                    error_code=dot_limits.WORKER if status == "refused" else None,
                )
            )

        # A window counts as full from 5 million tokens on (dot_limits.FEW_TOKENS).
        lines = [row(90000, 10_000_000), row(89999, 0, "refused"), row(4000, 8_500_000 if m == a else 10_000)]
        if m == a:
            lines.append(row(100, 1_000_000))
        elif gap != "none":
            lines.append(row(80, None) if gap == "unmeasured" else "{")
        ledger.ledger_path.write_text("\n".join(lines) + "\n")

    assert run(pool, req, waited=True, compatible=lambda member, r: member == a).member == a
    req.items = [*req.items, ANSWER, *request(text="continue").items]
    window = Windows(lambda attempt: 872000, lambda m, r: 872000, lambda r, n: True)
    assert run(pool, req, windows=window).member == (b if gap == "none" else a)


def test_running_pool_can_move_new_work_after_clock_rollback(scenario, monkeypatch):
    import time

    pool, a, b, state, start, window = scenario
    prior = start("prior")
    before = time.time()
    # A correction crosses this gateway's startup time; it keeps serving.
    monkeypatch.setattr(time, "time", lambda: before - 86400)
    req = start()
    state.update(open=True)
    assert run(pool, req, windows=window).member == b
    # The former clock returns. Its old forecast cannot justify a replay.
    monkeypatch.setattr(time, "time", lambda: before + 1)
    assert run(pool, prior, windows=window).member == a


@pytest.mark.parametrize("tool", [False, True])
def test_advancing_a_finished_intent_keeps_its_healthy_owner(base, monkeypatch, tool):  # noqa: F811
    scenario = make_scenario(base, monkeypatch, ("three", "four"))

    pool, owner, _, state, start, window = scenario
    req = start(pending=("c1",) if tool else ())
    state["open"] = tool
    assert len(pool.config.members) == 4

    # The service finished this input, but the gateway did not publish the route.
    class Crash(BaseException):
        pass

    def submit(attempt):
        assert attempt.member == owner
        raise Crash

    with pytest.raises(Crash):
        run(pool, req, windows=window, submit=submit)
    state["open"] = True
    req.items.extend([ANSWER, {"type": "message", "role": "user", "content": "more"}])
    settled = []

    def settle(attempt, waited):
        settled.append(attempt.member)
        return "ended"

    assert run(pool, req, windows=window, settle=settle).member == owner
    assert settled == [owner]
