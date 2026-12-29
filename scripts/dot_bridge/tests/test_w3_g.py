# SPDX-License-Identifier: 0BSD
"""Attempt accounting and deterministic, offline same-member races."""

import datetime as dt
import threading
import time
from types import SimpleNamespace

import pytest
from test_usage_report import meta, rec, rollout, write_rollout
from test_worker_plane import FakeAsb, FakeBackend, done, make_pool, notif

from dot_bridge import hedge
from dot_bridge import provider_bridge as provider
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.errors import BridgeError
from dot_bridge.profiles import resolve_profile
from dot_bridge.provider_bridge import Out
from dot_bridge.usage_report import aggregate, collect, render_analytics
from dot_bridge.usage_table import Style

ACCOUNT = "member@example.invalid"
POOL = "private-pool"
REQUEST = "resp_private-request"
NOW = dt.datetime(2026, 12, 15, tzinfo=dt.UTC)


def test_attempt_cost_grouping_and_probe_exclusion(tmp_path):
    ledger = AnalyticsLedger(tmp_path)
    profile = resolve_profile(codex_home=tmp_path)
    shared = dict(
        profile=profile.name,
        plane="dot_worker",
        account=ACCOUNT,
        pool=POOL,
        logical_request_id="logical-private",
        response_id=REQUEST,
        surface="messages",
        model="fixture",
    )
    ledger.record_turn(**shared, status="started", attempt_id="branch-private")
    for _ in range(2):
        ledger.record_turn(
            **shared,
            status="completed",
            attempt_id="branch-private",
            winner=False,
            first_output_ms=40,
            usage={"input_tokens": 21},
            model_calls=1,
        )
    ledger.record_turn(
        **shared,
        status="completed",
        attempt_id="other-private",
        reason="hedge",
        first_output_ms=0,
        usage={"input_tokens": 5, "output_tokens": 4},
        model_calls=1,
    )
    ledger.record_turn(
        **shared, status="failed", attempt_id="other-private", reason="hedge", usage={"input_tokens": 999}
    )
    ledger.record_turn(**shared, status="failed", probe=True, usage={"input_tokens": 111}, error_code="server_busy")
    data = ledger.ledger_path.read_text(encoding="utf-8")
    for value in (ACCOUNT, POOL, REQUEST, "logical-private", "branch-private", "other-private"):
        assert value not in data
    stats = ledger.summarize(group_by="surface")
    assert stats["scope"]["duplicate_terminals"] == stats["scope"]["conflicting_terminals"] == 1
    assert stats["probes"]["total_tokens"] == 111
    assert stats["failures"]["top_causes"] == []
    assert stats["groups"] == {"messages": stats["totals"]}
    totals = stats["totals"]
    assert totals["turns"] == totals["completed"] == totals["http_exchanges"] == 1
    assert totals["model_calls"] == totals["attempts"] == 2
    assert totals["latency"]["first_output"] == {"samples": 2, "p50_ms": 0, "p95_ms": 40}
    assert totals["total_tokens"] == 30 and totals["loser_tokens"] == 21
    table = render_analytics(ledger.read_records(), "surface", Style())
    assert "messages" in table and "server_busy" not in table and "probe" not in table
    report = collect(profile, sources={"bridge"}, all_profiles=False, claude_dirs=None)
    assert report.sources["bridge"]["probe_tokens"] == 111
    loser, winner = report.records
    assert not loser.response_key and winner.response_key
    book = SimpleNamespace(cost=lambda model, **kw: (kw["input_tokens"] + kw["output"]) * 0.01)
    for name in ("account", "pool", "surface"):
        groups, total, _ = aggregate(report.records, name, book, tz=dt.UTC)
        assert len(groups) == 1 and groups[0].key in ledger.summarize(group_by=name)["groups"]
        assert total.cost == pytest.approx(0.30) and total.requests == 1


def test_member_scope_and_timing_privacy(tmp_path):
    ledger = AnalyticsLedger(tmp_path)
    for account in ("one", "two"):
        ledger.record_turn(
            profile="local",
            plane="dot_worker",
            status="completed",
            attempt_id="primary",
            logical_request_id="common",
            account=account,
            surface=ACCOUNT,
            reason=ACCOUNT,
            first_output_ms=ACCOUNT,
            first_event_ms=-1,
            diagnostics={"first_output_ms": ACCOUNT},
        )
    assert len(ledger.summarize(group_by="account")["groups"]) == 2
    assert ACCOUNT not in ledger.ledger_path.read_text()
    assert ledger.summarize()["totals"]["latency"]["first_output"]["samples"] == 0


def test_rollout_join_selects_only_winner_even_after_crashed_primary(tmp_path):
    ledger = AnalyticsLedger(tmp_path)
    profile = resolve_profile(codex_home=tmp_path)
    write_rollout(
        tmp_path,
        "client",
        rollout(
            meta(provider="dot_bridge"),
            rec(REQUEST, {"input_tokens": 300, "output_tokens": 5, "total_tokens": 305}, "client-model"),
        ),
    )
    common = dict(profile=profile.name, plane="dot_worker", response_id=REQUEST)
    ledger.record_turn(**common, status="started", attempt_id="primary")
    ledger.record_turn(
        **common,
        status="failed",
        attempt_id="failover",
        winner=False,
        usage={"input_tokens": 4},
        model="discarded-model",
    )
    ledger.record_turn(
        **common, status="completed", attempt_id="hedge", usage={"input_tokens": 7}, model="actual-model"
    )
    ledger.record_turn(**common, status="completed", attempt_id="late", usage={"input_tokens": 3}, model="late-model")
    summary = ledger.summarize()
    assert summary["scope"]["conflicting_winners"] == 1
    assert summary["totals"]["http_exchanges"] == summary["totals"]["completed"] == 1
    report = collect(profile, sources={"bridge", "codex"}, all_profiles=False, claude_dirs=None)
    assert sum(row.total for row in report.records) == 14
    assert sum(row.requests for row in report.records) == 1
    assert [r.model for r in report.records if r.source == "codex"] == ["actual-model"]


def test_legacy_primary_and_new_attempt_share_identity(tmp_path):
    ledger = AnalyticsLedger(tmp_path)
    common = dict(profile="p", plane="worker", response_id=REQUEST)
    row = ledger.record_turn(**common, status="started")
    import json

    legacy = {k: row[k] for k in ("response_digest", "profile", "status", "ts")}
    ledger.ledger_path.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    ledger.record_turn(**common, status="completed", attempt_id="primary")
    assert [r["status"] for r in ledger.read_records()] == ["completed"]


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"first_output_ms": 999}, False),
        ({"first_output_ms": 1000}, True),
        ({"error_code": "server_overloaded"}, True),
        ({"error_code": "dot_worker_limit"}, False),
        ({"server_notice": "server_overloaded"}, False),
        ({"first_event_ms": 8000}, False),
        ({"first_output_ms": 2000, "status": "started"}, False),
        ({"first_output_ms": 2000, "plane": "subagent"}, False),
        ({"first_output_ms": 2000, "environment": "managed"}, False),
        ({"first_output_ms": 2000, "account": "other"}, False),
        ({"first_output_ms": 2000, "probe": True}, False),
        ({"first_output_ms": 2000, "ts": (NOW - hedge.WINDOW).isoformat()}, False),
        ({"first_output_ms": 2000, "ts": (NOW + dt.timedelta(seconds=1)).isoformat()}, False),
    ],
)
def test_seed_only_recent_typed_member_signals(tmp_path, overrides, expected):
    ledger = AnalyticsLedger(tmp_path)
    fields = dict(profile="local", account=ACCOUNT, plane="dot_worker", status="completed", ts=NOW.isoformat())
    ledger.record_turn(**(fields | overrides))
    assert hedge.degraded(ledger, ACCOUNT, 1, now=NOW) is expected


class Pool:
    def __init__(self):
        self.released = []
        self.failure = None

    def release(self, key, *, binding):
        self.released.append((key, binding))
        if isinstance(self.failure, Exception):
            raise self.failure
        return {"remote_archive": self.failure or "confirmed"}


class Handle:
    def __init__(self):
        self.status = "running"
        self.interrupted = threading.Event()
        self.usage = {"input_tokens": 4}
        self.first_event_ms = 1

    def interrupt(self):
        self.status = "interrupted"
        self.interrupted.set()


class Exchange:
    def __init__(self, pool, events):
        self.req = SimpleNamespace(
            wire="responses",
            tools=[],
            helper=False,
            previous_response_id=None,
            cloud_alias=False,
            submission_key=None,
            model="fixture",
            effort="high",
            items=[{"role": "user", "type": "message"}],
        )
        self.state = SimpleNamespace(pool=pool)
        self.handle = Handle()
        self.session = SimpleNamespace(
            key="gw1:" + "a" * 40,
            isolation="isolated",
            tool_meta={},
            binding=lambda: {"generation": 2, "thread_hash": "c" * 32},
        )
        self.binding = SimpleNamespace(calls={})
        self.environment = SimpleNamespace(mode="none")
        self.mode = "new_turn"
        self.fresh = True
        self.route = "dot_worker"
        self.events = events
        self.response_id = REQUEST
        self.opened = threading.Event()
        self.adopted = None
        self.spare = None
        self.closed = self.primed = 0
        self.error_code = self.final_status = None
        self.response_usage = {}
        self.model_calls = 1
        self.model_ms = [5]

    def prime(self, wait_s):
        self.primed += 1

    def early_failure(self):
        return None

    def headers(self):
        return {"worker": self.session.key}

    def log_fields(self):
        return {}

    def open_spare(self, key, *, deadline, cancel):
        self.deadline = deadline
        self.opened.set()
        if isinstance(self.spare, Exception):
            raise self.spare
        if self.spare:
            self.spare.session.key = key
        return self.spare

    def adopt_spare(self, other):
        self.adopted = other

    def stream(self, keepalive_s):
        for event in self.events:
            if callable(event):
                event()
                continue
            if event.kind == "end":
                self.final_status = self.handle.status = event.status
                self.error_code = event.code
                self.response_usage = event.usage
            yield event

    def close(self, *, client_gone=False):
        if client_gone:
            self.handle.interrupt()
        self.closed += 1


END = Out("end", status="completed", usage={"input_tokens": 7})


@pytest.fixture
def setup(tmp_path):
    ledger = AnalyticsLedger(tmp_path)
    pool = Pool()
    ex = Exchange(pool, [])
    ex.spare = Exchange(pool, [Out("reasoning", text="summary"), Out("text", text="second"), END])
    ex.events = [Out("keepalive"), Out("text", text=""), lambda: ex.handle.interrupted.wait(2)]
    ledger.record_turn(profile="local", account=ACCOUNT, plane="worker", status="failed", error_code="overloaded")

    def prepare(**kwargs):
        args = dict(
            ledger=ledger,
            profile="local",
            account=ACCOUNT,
            pool=POOL,
            started=time.monotonic(),
            deadline=time.monotonic() + 3,
            seconds=0.01,
        )
        return hedge.prepare(ex, **(args | kwargs))

    return ledger, pool, ex, prepare


def test_summary_commits_one_winner_and_counts_both(setup):
    ledger, pool, ex, prepare = setup
    race = prepare()
    race.prime(10)
    assert not race.early_failure()
    assert race.headers() == {"worker": ex.spare.session.key, "x-dot-bridge-hedged": "1"}
    assert ex.adopted is ex.spare and ex.deadline == race.deadline
    assert [event.text for event in race.stream(1)] == ["summary", "second", ""]
    race.close()
    race.close()
    assert ex.closed == 0 and ex.spare.closed == 1
    assert ex.handle.interrupted.is_set() and [key for key, _ in pool.released] == [ex.session.key]
    assert race.response_id == REQUEST
    ledger.record_turn(
        profile="local",
        plane=race.route,
        response_id=race.response_id,
        usage=race.response_usage,
        status=race.final_status,
        **hedge.attempt_fields(race),
    )
    totals = ledger.summarize(group_by="surface")["groups"]["responses"]
    assert totals["total_tokens"] == 11 and totals["loser_tokens"] == 4
    assert totals["turns"] == totals["completed"] == 1


def test_simultaneous_no_mixed_output(setup):
    _, pool, ex, prepare = setup
    gate = threading.Barrier(2, timeout=2)
    for branch, name in ((ex, "primary"), (ex.spare, "secondary")):
        branch.events = [gate.wait, Out("text", text=name), Out("text", text=name), END]
    race = prepare()
    race.prime(0)
    events = list(race.stream(1))
    race.close()
    assert events[0].text == events[1].text in ("primary", "secondary")
    assert len(events) == 3 and events[-1] == END
    assert ex.closed + ex.spare.closed == len(pool.released) == 1
    assert pool.released[0][0] != race.headers()["worker"]


@pytest.mark.parametrize(
    "guard",
    [
        "retry",
        "tools",
        "environment",
        "shared",
        "codex",
        "resume",
        "prior",
        "idempotent",
        "helper",
        "not_fresh",
        "disabled",
        "healthy",
        "tool_result",
        "previous",
    ],
)
def test_no_speculation_outside_safe_subset(setup, guard):
    _, _, ex, prepare = setup
    ex.events = [Out("text", text="ok"), END]
    args = {}
    if guard == "retry":
        args["retry"] = True
    if guard == "tools":
        ex.req.tools = [{"type": "function"}]
    if guard == "environment":
        ex.environment.mode = "managed"
    if guard == "shared":
        ex.session.isolation = "shared"
    if guard == "codex":
        ex.route = "codex_prewarm"
    if guard == "resume":
        ex.mode = "resume"
    if guard == "prior":
        ex.binding.calls = {"a": "b"}
    if guard == "idempotent":
        ex.req.submission_key = "submission"
    if guard == "helper":
        ex.req.helper = True
    if guard == "not_fresh":
        ex.fresh = False
    if guard == "disabled":
        args["seconds"] = 0
    if guard == "healthy":
        args["account"] = "different"
    if guard == "tool_result":
        ex.req.items = [{"type": "function_call_output"}]
    if guard == "previous":
        ex.req.previous_response_id = "prior"
    race = prepare(**args)
    race.prime(0)
    assert list(race.stream(1)) == ex.events
    race.close()
    assert ex.primed == 1 and not ex.opened.is_set() and not hedge.race_headers(race)
    assert hedge.attempt_fields(race)["first_output_ms"] >= 0


def test_primary_early_or_no_spare(setup):
    _, _, ex, prepare = setup
    ex.events = [Out("text", text="ok"), END]
    race = prepare(seconds=1)
    race.prime(0)
    assert list(race.stream(1)) == ex.events and not ex.opened.is_set()
    race.close()
    ex.spare = None
    ex.events = [lambda: ex.opened.wait(1), Out("text", text="only"), END]
    race = prepare()
    race.prime(0)
    assert list(race.stream(1))[0].text == "only"
    race.close()
    assert ex.opened.is_set() and not hedge.race_headers(race)


def test_informative_error_before_headers(setup):
    _, _, ex, prepare = setup
    ex.events = [lambda: ex.opened.wait(1), Out("end", status="failed", code="dot_worker_limit", message="retry")]
    ex.spare.events = [Out("end", status="failed", code="stream_lost")]
    race = prepare()
    race.prime(0)
    assert race.early_failure().code == "dot_worker_limit"
    assert hedge.race_headers(race)
    race.close()


@pytest.mark.parametrize("before", [True, False])
def test_disconnect_cancels_both(setup, before):
    _, pool, ex, prepare = setup
    ex.spare.events = [lambda: ex.spare.handle.interrupted.wait(1)]
    if not before:
        ex.spare.events.insert(0, Out("text", text="winner"))
    race = prepare(disconnected=lambda: before and ex.opened.is_set())
    if before:
        with pytest.raises(ConnectionAbortedError):
            race.prime(0)
    else:
        race.prime(0)
        assert next(race.stream(1)).text == "winner"
    race.close(client_gone=True)
    assert ex.handle.interrupted.is_set() and ex.spare.handle.interrupted.is_set()
    assert {k for k, _ in pool.released} == {ex.session.key, ex.spare.session.key}


def test_deadline_is_shared(setup):
    _, _, ex, prepare = setup
    ex.spare.events = [lambda: ex.spare.handle.interrupted.wait(1)]
    deadline = time.monotonic() + 0.6  # Enough for a busy computer to start both.
    race = prepare(deadline=deadline)
    race.prime(10)
    race.close()
    assert race.early_failure().code == "turn_timeout" and ex.deadline == deadline
    assert ex.handle.interrupted.wait(1) and ex.spare.handle.interrupted.wait(1)


def test_silent_spare_cannot_mask_primary_retry_hint(setup):
    _, _, ex, prepare = setup
    ex.events = [lambda: ex.opened.wait(1), Out("end", status="failed", code="dot_worker_limit")]
    specific = BridgeError("retry", code="dot_worker_limit")
    specific.retry_after = 3
    ex.early_failure = lambda: specific
    ex.spare.events = [lambda: ex.spare.handle.interrupted.wait(1)]
    race = prepare(deadline=time.monotonic() + 0.2)
    race.prime(0)
    race.close()
    assert race.early_failure() is specific and ex.spare.handle.interrupted.wait(1)


def test_receipt_can_signal_disconnect_without_writer_exception(setup):
    _, pool, ex, prepare = setup
    ex.req.receipt = SimpleNamespace(disconnected=False)
    race = prepare()
    race.prime(0)
    ex.req.receipt.disconnected = True
    with pytest.raises(ConnectionAbortedError):
        list(race.stream(1))
    race.close(client_gone=False)
    assert len(pool.released) == 2 and ex.spare.handle.interrupted.is_set()


@pytest.mark.parametrize("failure", ["failed", OSError("archive")])
def test_private_guarded_cleanup_after_restart(setup, failure):
    ledger, pool, ex, prepare = setup
    pool.failure = failure
    race = prepare()
    race.prime(0)
    list(race.stream(1))
    race.close()
    other = Pool()
    restart = AnalyticsLedger(ledger.codex_home)
    assert hedge.retry_cleanup(restart, other, account="unrelated") == 0 and not other.released
    [receipt] = (ledger.state_dir / "hedge-cleanup").glob("*.json")
    assert ACCOUNT not in receipt.read_text() and REQUEST not in receipt.read_text()
    assert hedge.retry_cleanup(restart, other, account=ACCOUNT) == 1
    assert other.released == [(ex.session.key, ex.session.binding())]
    assert not receipt.exists() and hedge.retry_cleanup(restart, other, account=ACCOUNT) == 0


def test_spare_refusal_does_not_mask_primary(setup):
    ledger, pool, ex, prepare = setup
    ex.spare = BridgeError("No spare available.", code="worker_unavailable")
    ex.events = [lambda: ex.opened.wait(1), Out("text", text="primary"), END]
    race = prepare()
    race.prime(0)
    assert list(race.stream(1))[0].text == "primary"
    race.close()
    assert not pool.released and not hedge.race_headers(race)
    [refusal] = [row for row in ledger.read_records() if row["reason"] == "hedge"]
    assert refusal["status"] == "refused" and not refusal["winner"]


def test_late_spare_lease_is_interrupted_and_charged_once(setup):
    ledger, pool, ex, prepare = setup
    release = threading.Event()
    original = ex.open_spare

    def late(key, *, deadline, cancel):
        result = original(key, deadline=deadline, cancel=cancel)
        release.wait(2)
        return result

    ex.open_spare = late
    ex.events = [lambda: ex.opened.wait(1), Out("text", text="first"), END]
    race = prepare()
    race.prime(0)
    assert list(race.stream(1))[0].text == "first"
    release.set()
    race.close()
    assert pool.released == [(ex.spare.session.key, ex.spare.session.binding())]
    assert ex.spare.handle.interrupted.is_set()
    [row] = [r for r in ledger.read_records() if r.get("reason") == "hedge"]
    assert row["total_tokens"] == 4 and not row["winner"]


def test_winner_cannot_extend_deadline_or_switch_after_text(setup):
    _, _, ex, prepare = setup
    ex.spare.events = [Out("text", text="first"), lambda: ex.spare.handle.interrupted.wait(1)]
    race = prepare(deadline=time.monotonic() + 0.2)
    race.prime(0)
    events = list(race.stream(1))
    race.close()
    assert len(events) == 2 and events[0].text == "first" and events[1].code == "turn_timeout"
    assert ex.spare.handle.interrupted.wait(1) and ex.handle.interrupted.wait(1)


def test_no_adoption_on_foreign_pool(setup):
    _, pool, ex, prepare = setup
    foreign = Pool()
    ex.spare.state.pool = foreign
    ex.events = [lambda: ex.opened.wait(1), Out("text", text="own"), END]
    race = prepare()
    race.prime(0)
    assert list(race.stream(1))[0].text == "own"
    race.close()
    assert not foreign.released and not pool.released and not ex.adopted


def test_cleanup_generation_mismatch_is_never_retried_unguarded(setup):
    ledger, pool, ex, prepare = setup
    pool.failure = "failed"
    race = prepare()
    race.prime(0)
    list(race.stream(1))
    race.close()
    pool.failure = BridgeError("Changed generation", code="worker_lost")
    assert hedge.retry_cleanup(ledger, pool, account=ACCOUNT) == 1
    assert pool.released == [(ex.session.key, ex.session.binding())] * 2
    assert hedge.retry_cleanup(ledger, pool, account=ACCOUNT) == 0


def test_real_exchange_usage_and_worker_registry_with_scripted_dot(tmp_path):
    """Use the real driver, meter, stream and release, faking just the upstream and D's binding handoff."""
    ledger = AnalyticsLedger(tmp_path)
    ledger.record_turn(profile="local", account=ACCOUNT, plane="worker", status="completed", first_output_ms=10_000)
    asb = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), asb, source_originators=("orbit_cca", "orbit_cca_web"))
    bridge = provider.WorkerBridge(lambda *_: pool, janitor=False)
    profile = resolve_profile(codex_home=tmp_path)
    req = provider.parse_request(
        {"model": "gpt-6.3-astra", "input": "offline fixture"},
        {},
        wire="responses",
        defaults=provider.RequestDefaults(),
    )

    def script(tid, turn, text):
        usage = notif(
            "threadTokenUsageUpdated",
            threadId=tid,
            turnId=turn,
            tokenUsage={"last": {"inputTokens": 11, "outputTokens": 2}},
        )
        if len(asb.added) == 1:
            return [usage]
        return [
            notif("itemAgentMessageDelta", threadId=tid, turnId=turn, delta="ok", itemId="m1"),
            usage,
            done(tid, turn),
        ]

    asb.script = script
    try:
        ex = bridge.open(profile, None, req, principal_id="local", plane="worker")
        pool.spares_target = 1
        pool._refill(req.context_window, req.model)
        pool.spares_target = 0
        assert len(asb.forks) == 2

        def open_spare(key, *, deadline, cancel):
            session = pool.acquire(
                key,
                model=req.model,
                effort=req.effort,
                context_window=req.context_window,
                tools=[],
                developer_instructions=provider.developer_instructions(req, ex.environment),
            )
            handle = session.start_turn(asb.added[0]["text"], model=req.model, effort=req.effort)
            return provider.Exchange(
                bridge,
                ex.state,
                provider.Binding(key, "one_shot", "fixture"),
                req,
                handle,
                mode=ex.mode,
                binding_kind=ex.binding_kind,
                hashes=ex.hashes,
                requested_effort=req.effort,
            )

        def transfer(other):
            other.binding = ex.binding
            other.binding.handle = other.handle

        ex.fresh = True
        ex.open_spare = open_spare
        ex.adopt_spare = transfer
        race = hedge.prepare(
            ex,
            ledger=ledger,
            profile=profile.name,
            account=ACCOUNT,
            seconds=0.05,
            started=time.monotonic(),
            deadline=time.monotonic() + 4,
        )
        try:
            race.prime(0)
            assert race.early_failure() is None and hedge.race_headers(race)
            events = list(race.stream(1))
            assert [event.kind for event in events] == ["text", "end"]
            assert events[-1].usage["total_tokens"] == 13
        finally:
            race.close()
        assert not ex.binding.lock.locked()
        assert len(asb.forks) == 2 and asb.interrupts and asb.archived == [ex.session.thread_id]
        [loser] = [row for row in ledger.read_records() if not row["winner"]]
        assert loser["total_tokens"] == 13 and loser["remote_archive"] == "confirmed"
        pool.release(race.session.key, binding=race.session.binding())
    finally:
        pool.close()
        bridge.close()


@pytest.mark.parametrize("source", ["primary", "spare", "opening", "retired", "selected"])
def test_service_policy_ends_both_branches(setup, source):
    from dot_bridge.errors import PolicyRefusal

    _, _, ex, prepare = setup
    refusal = PolicyRefusal("service reason")
    release = threading.Event()

    def refuse():
        assert release.wait(2)
        raise refusal

    ex.events = [refuse] if source in ("primary", "retired") else [lambda: ex.handle.interrupted.wait(2)]
    spare = ex.spare
    if source == "opening":
        ex.spare = refusal
    elif source == "spare":
        spare.events = [refuse]
    elif source == "primary":
        spare.events = [lambda: spare.handle.interrupted.wait(2)]
    else:
        spare.events = [
            Out("text", text="first"),
            refuse if source == "selected" else lambda: spare.handle.interrupted.wait(2),
            END,
        ]

    race = prepare()
    try:
        if source in ("retired", "selected"):
            race.prime(0)
            stream = race.stream(1)
            assert next(stream).text == "first" and ex.adopted is spare
            release.set()
            events = [ev for ev in stream if ev.kind != "keepalive"]
            assert len(events) == 1 and events[0].code == refusal.code and "service reason" in events[0].message
        else:
            ex.events.insert(0, lambda: ex.opened.wait(1))
            release.set()
            race.prime(1)
            assert race.early_failure() is refusal
        peer = spare if source in ("primary", "retired") else ex
        assert peer.handle.interrupted.wait(1)
    finally:
        release.set()
        race.close()


def test_winner_waits_for_the_retired_turn_decision(setup):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from dot_bridge.errors import PolicyRefusal

    _, pool, ex, prepare = setup
    # The service accepts the interrupt first and supplies its decision during archive.
    release = threading.Event()
    ex.handle.interrupt = ex.handle.interrupted.set
    ex.events = [lambda: ex.handle.interrupted.wait(2), Out("keepalive")]
    archive = pool.release

    def finish(key, **kwargs):
        if key == ex.session.key:
            assert release.wait(3)
            ex.handle.upstream_error = PolicyRefusal("late service reason")
            ex.handle.status, ex.handle.error_code = "failed", "cyber_policy"
        return archive(key, **kwargs)

    pool.release = finish
    race = prepare()
    try:
        race.prime(0)
        output = race.stream(1)
        assert next(output).text == "summary"
        assert next(output).text == "second"
        with ThreadPoolExecutor(1) as executor:
            terminal = executor.submit(next, output)
            try:
                with pytest.raises(TimeoutError):
                    terminal.result(0.2)
            finally:
                release.set()
            last = terminal.result(1)
        assert last.code == "cyber_policy" and "late service reason" in last.message
    finally:
        release.set()
        race.close()


def test_retired_refusal_suppresses_buffered_winner_text(setup):
    from dot_bridge.errors import PolicyRefusal

    _, _, ex, prepare = setup
    release = threading.Event()
    buffered = threading.Event()

    def refuse():
        assert release.wait(2)
        raise PolicyRefusal("service reason")

    ex.events = [refuse]
    spare = ex.spare
    spare.events = [
        Out("text", text="selected"),
        Out("text", text="queued"),
        buffered.set,
        lambda: spare.handle.interrupted.wait(2),
        END,
    ]
    race = prepare()
    try:
        race.prime(0)
        stream = race.stream(1)
        assert next(stream).text == "selected" and buffered.wait(1)
        release.set()
        assert spare.handle.interrupted.wait(1)
        remaining = list(stream)
        assert len(remaining) == 1 and remaining[0].code == "cyber_policy"
    finally:
        release.set()
        race.close()


@pytest.mark.parametrize("fault", [KeyboardInterrupt, MemoryError])
def test_detached_handoff_failure_unlocks_binding(tmp_path, monkeypatch, fault):
    from dot_bridge import replay

    asb = FakeAsb()
    asb.script = lambda *_: []
    pool = make_pool(tmp_path, FakeBackend(), asb)
    bridge = provider.WorkerBridge(lambda *_: pool, janitor=False)
    profile = resolve_profile(codex_home=tmp_path)
    req = provider.parse_request(
        {"model": "gpt-6.3-astra", "input": "offline fixture"},
        {"thread-id": "conversation"},
        wire="responses",
        defaults=provider.RequestDefaults(),
    )
    try:
        with replay.claim(tmp_path, "a" * 64) as req.receipt:
            ex = bridge.open(profile, None, req, principal_id="local", plane="worker")
            ex.abandon()

            def fail(keys):
                assert ex.binding.lock.locked()
                raise fault()

            monkeypatch.setattr(pool, "hand_over", fail)
            with pytest.raises(fault):
                ex.close()
            assert not ex.binding.lock.locked()
            assert ex.binding.owner is None
            assert req.receipt.detached()
    finally:
        monkeypatch.undo()
        bridge.close()


def test_hedge_cleanup_thread_failure_closes_winner(setup, monkeypatch):
    _, _, ex, prepare = setup
    race = prepare()
    assert race.seconds

    def unavailable_thread(*args):
        raise RuntimeError("cannot start cleanup thread")

    monkeypatch.setattr(race, "_spawn", unavailable_thread)
    with pytest.raises(RuntimeError, match="cannot start cleanup thread"):
        race.close(client_gone=True)
    assert ex.closed == 1
    assert ex.handle.interrupted.is_set()


@pytest.mark.parametrize("where", ["after lock", "before return"])
def test_interrupted_admission_return_clears_owner(tmp_path, where):
    import sys
    from dot_bridge import replay

    asb = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), asb)
    bridge = provider.WorkerBridge(lambda *_: pool, janitor=False)
    req = provider.parse_request(
        {"model": "gpt-6.3-astra", "input": "offline fixture"},
        {"thread-id": "conversation"},
        wire="responses",
        defaults=provider.RequestDefaults(),
    )
    profile = resolve_profile(codex_home=tmp_path)
    seen = []

    def interrupt(frame, event, arg):
        if frame.f_code is not provider.WorkerBridge.open.__code__:
            return None
        if event == "line":
            binding = frame.f_locals.get("binding")
            if binding is not None and binding.lock.locked() and (where == "after lock" or binding.owner is not None):
                seen.append(binding)
                raise KeyboardInterrupt()
        return interrupt

    try:
        with replay.claim(tmp_path, "a" * 64) as req.receipt:
            previous = sys.gettrace()
            try:
                with pytest.raises(KeyboardInterrupt):
                    sys.settrace(interrupt)
                    bridge.open(profile, None, req, principal_id="local", plane="worker")
            finally:
                sys.settrace(previous)
            (binding,) = seen
            assert not binding.lock.locked() and binding.owner is None
            if where == "before return":
                assert req.receipt.data["turn_id"] and len(asb.added) == 1
            else:
                assert not req.receipt.data and not asb.added
    finally:
        bridge.close()


def test_interrupt_while_checking_binding_ownership():
    import sys

    bridge = provider.WorkerBridge(lambda *_: None, janitor=False)
    binding = provider.Binding("key", "header", "scope")
    acquired = []

    def interrupt(frame, event, arg):
        if frame.f_code is not provider.WorkerBridge._lock_binding.__code__:
            return None
        if event == "line" and binding.lock.locked():
            acquired.append(True)
            raise KeyboardInterrupt()
        return interrupt

    previous = sys.gettrace()
    try:
        with pytest.raises(KeyboardInterrupt):
            sys.settrace(interrupt)
            bridge._lock_binding(None, binding)
    finally:
        sys.settrace(previous)
    assert acquired and not binding.lock.locked()

    def interrupted_reader_check():
        raise MemoryError()

    binding.owner = SimpleNamespace(no_readers=interrupted_reader_check)
    with binding.lock:
        with pytest.raises(MemoryError):
            bridge._lock_binding(None, binding)
        assert binding.lock.locked()


def test_interruption_after_spare_adoption_releases_transferred_owner(tmp_path, monkeypatch):
    from unittest.mock import Mock

    req = provider.parse_request(
        {"model": "fixture", "input": "hello"}, {}, wire="responses", defaults=provider.RequestDefaults()
    )
    state = SimpleNamespace(store=provider.BindingStore(tmp_path), pool=Mock())

    def make(key):
        b = provider.Binding(key, "one_shot", "scope")
        session = SimpleNamespace(key=key, thread_id=key, generation=1, origin="fork")
        handle = SimpleNamespace(session=session, status="completed", signals={}, error_code=None)
        return provider.Exchange(
            None, state, b, req, handle, mode="new_turn", binding_kind="one_shot", hashes=[], requested_effort=None
        )

    first = make("gw1:" + "a" * 40)
    second = make("gw1:hedge:" + "b" * 32)
    first.binding.lock.acquire()
    first.binding.owner = first
    second._spare_of = first
    second._committed = True
    race = hedge.prepare(
        first, ledger=Mock(), profile="fixture", started=time.monotonic(), deadline=time.monotonic() + 10
    )
    spare = race.spare = hedge._Branch(second, time.monotonic(), "hedge", "hedge")

    def ready():
        yield from ()
        return spare

    monkeypatch.setattr(race, "_choose", ready)
    monkeypatch.setattr(race, "_discard", lambda *args: None)
    commit = race._commit

    def once(branch):
        race._commit = commit
        assert branch is spare and first._closed and second.binding is first.binding
        raise MemoryError("winner recording interrupted")

    monkeypatch.setattr(race, "_commit", once)
    with pytest.raises(MemoryError):
        list(race._select())
    race.close()
    assert race.selected is spare
    assert not first.binding.lock.locked()
