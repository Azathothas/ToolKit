# SPDX-License-Identifier: 0BSD
# ruff: noqa: F811 - pytest fixtures imported from the two-service harness
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial

import pytest
from test_codex_reserve import reserve, CODEX_MODEL, DOT_MODEL, h, clock, quota_end  # noqa: F401
from dot_bridge.gateway_share import CODEX
from test_limit_wait import clients, held, PATH, SIMPLE, START, completed, until
from test_worker_plane import FakeAsb, notif

from dot_bridge import asb, gateway
from dot_bridge.errors import ValidationError


def test_order_requires_fresh_consent(tmp_path):
    orders = ["one=codex,dot:other", "two=dot"]
    with pytest.raises(ValidationError, match="--allow-codex-credits"):
        gateway.gateway_settings("worker", 18999, credits_for=orders)
    settings, _ = gateway.gateway_settings(
        "worker", 18999, credits="dot,codex", credits_for=orders, allow_codex_credits=True
    )
    argv = gateway.serve_argv(settings, tmp_path)
    assert [argv[i + 1] for i, v in enumerate(argv) if v == "--credits-for"] == orders
    assert argv[argv.index("--credits") + 1] == "dot,codex"
    saved = settings.serve_settings()
    saved.pop("allow_codex_credits")
    with pytest.raises(ValidationError, match="--allow-codex-credits"):
        gateway.gateway_settings(**saved)


@pytest.mark.parametrize("order", ["", "codex,dot,codex", "dot,dot", "other", "dot,codex:m"])
def test_invalid_order(order):
    with pytest.raises(ValidationError):
        gateway.gateway_settings("worker", 18999, credits=order, allow_codex_credits=True)


_sending, _list_items = threading.Lock(), FakeAsb.list_items


def send_and_list(self, tid, text, **kw):
    """Like the service: a turn that ended at the limit is listed as failed, with nothing but its message."""
    from test_pool_fallback import SEEN

    if self.add_error is not None:
        raise self.add_error
    with _sending:
        self.turn_seq += 1
        turn = f"turn-{self.turn_seq}"
    before = [dict(id=row["turn"]) for row in reversed(self.added) if row["thread"] == tid]
    self.added.append({"thread": tid, "text": text, "turn": turn, **kw})
    events = list(self.script(tid, turn, text))
    notes = [e["result"].get("notification", {}) for e in events if isinstance(e, dict)]
    end = next((n["turnCompleted"]["params"]["turn"] for n in notes if "turnCompleted" in n), None)
    if end and tid not in self.listed_turns and (end["status"] == "TURN_STATUS_FAILED" or end.get("server_notice")):
        self.listed_turns[tid] = [dict(id=turn, status=end["status"]), *before]
        self.__dict__.setdefault("ended_items", {})[turn] = [SEEN] + [{"agentMessage": {"text": "half"}}] * (
            len(events) > 1
        )
    for event in events:
        self.feed(tid).put(event)
    return {"turn": {"id": turn}, "admissionOutcome": asb.ADMISSION_STARTED}


def listed_items(self, tid, *, turn_id=None, **kw):
    ended = self.__dict__.get("ended_items", {})
    return {"items": ended[turn_id]} if turn_id in ended else _list_items(self, tid, turn_id=turn_id, **kw)


def ordered(r, **options):
    service = r.h.asb
    service.add_user_message, service.list_items = partial(send_and_list, service), partial(listed_items, service)
    r.h.config.update(codex_models=(), **options)
    r.shares.set(*CODEX, 20, None)
    r.h.restart()


@pytest.fixture(autouse=True)
def the_list_shows_each_end(monkeypatch):
    monkeypatch.setattr(FakeAsb, "add_user_message", send_and_list)
    monkeypatch.setattr(FakeAsb, "list_items", listed_items)


@pytest.mark.parametrize("first", ["dot", "codex"])
def test_exhaust_members_before_switch(reserve, first):
    second = "dot" if first == "codex" else "codex"
    ordered(reserve, credits=f"{first},{second}", limit_wait_seconds=0)
    if first == "dot":
        reserve.limited.update(a=True, b=True)
    else:
        reserve.full.update(["a", "b"])
    reply = reserve.ask("one")
    assert reply.status_code == 200, (reply.text, reserve.turns)
    assert [c for _, c in reserve.turns] == [first, first, second]
    assert reply.headers["x-dot-bridge-billing"] == second


def test_opposite_orders(reserve):
    ordered(reserve, credits="dot,codex", credits_for=(CODEX_MODEL + "=codex,dot",))
    assert reserve.ask("one").status_code == reserve.ask("two", DOT_MODEL).status_code == 200
    assert [c for _, c in reserve.turns] == ["codex", "dot"]


@pytest.mark.parametrize("hold", [0, gateway.DEFAULT_LIMIT_WAIT])
def test_ten_clients(reserve, hold):
    ordered(reserve, credits="dot,codex", max_concurrent=16, pool_slots=16, limit_wait_seconds=hold)
    reserve.limited.update(a=True, b=True)
    with clients(reserve.h, 10) as group:
        jobs = [group.submit(reserve.h.post, PATH, SIMPLE, {"thread-id": f"t{i}"}) for i in range(10)]
        for job in jobs:
            assert completed(job.result(60))["output_text"] == "OK"
    assert sum(c == "codex" for _, c in reserve.turns) == 10


@pytest.mark.parametrize("policy", [False, True])
def test_no_switch_after_output_or_policy(reserve, policy):
    ordered(reserve, credits="dot,codex", limit_wait_seconds=0)
    seen = []

    def failure(t, u, _):
        seen.append(t)
        if policy:
            return [notif("error", threadId=t, turnId=u, error={"code": "cyber_policy"}, willRetry=False)]
        return [
            notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="HALF", itemId="m"),
            *quota_end(t, u),
        ]

    reserve.h.asb.script = failure
    result = reserve.h.post(PATH, SIMPLE)
    assert "HALF" in result.text if not policy else result.status_code == 400
    assert len(seen) == 1


def test_both_closed_wait_for_dot(reserve, clock):
    ordered(reserve, credits="dot,codex", limit_wait_seconds=60)
    reserve.full.update(["a", "b"])
    reserve.limited.update(a=True, b=True)
    with clients(reserve.h) as group:
        job = group.submit(reserve.h.post, PATH, SIMPLE)
        held(reserve.h, job)
        reserve.limited.update(a=False, b=False)
        clock.return_value = START + 601
        assert completed(job.result(20))["output_text"] == "OK"
    assert reserve.turns[-1][1] == "dot"


def lines_of_payers(home):
    """Who may have worked for a message, as the gateway wrote it."""
    found = []
    for path in (home / ".dot_bridge/pools/credit-order").rglob("*.sqlite*"):
        if path.suffix.startswith(".sqlite") and not path.name.endswith(("-wal", "-shm", "-journal")):
            with closing(sqlite3.connect(path, timeout=10)) as db:
                found += db.execute("SELECT payer FROM pool_submissions").fetchall()
    return found


def test_due_probe_and_return_on_next_turn(h, clock):
    h.config.update(credits="dot,codex", allow_codex_credits=True, limit_wait_seconds=0)
    h.restart()
    prewarm = h.asb.prewarm
    fresh = set()

    def record(**kwargs):
        response = prewarm(**kwargs)
        fresh.add(response["thread"]["id"])
        return response

    h.asb.prewarm = record
    script = h.asb.script
    h.asb.script = lambda t, u, x: h.service.answer(t, u) if t in fresh else script(t, u, x)
    h.service.refuse = quota_end
    h.service.limited = True
    body = SIMPLE | {"stream": False}
    for _ in range(2):
        assert h.post(PATH, body).headers["x-dot-bridge-billing"] == "codex"
    assert h.service.count("turn") == 1
    h.service.limited = False
    clock.return_value = START + 601
    # The same words are a new message once the line of the answered one is gone, which is after its answer went out.
    until(lambda: not lines_of_payers(h.home))
    assert h.post(PATH, body).headers["x-dot-bridge-billing"] == "dot"
    assert h.service.count("test") == 1


def test_fifty_arrivals_share_one_probe(h, clock):
    import threading
    from dot_bridge import dot_limits
    from dot_bridge.worker_plane import DotWorkerLimitError

    ctx = h.dispatcher.profile_ctx
    dot_limits.remember_worker(h.home, DotWorkerLimitError("limit", codex_error_info=dot_limits.SERVICE_CODE))
    clock.return_value = START + 601
    barrier = threading.Barrier(50, timeout=30)

    def arrive():
        barrier.wait()
        dot_limits.admit(h.home, test_due=lambda: h.server.state.limit_waits.test(ctx, 10))

    with clients(h, 50) as group:
        try:
            jobs = [group.submit(arrive) for _ in range(50)]
        except BaseException:
            barrier.abort()
            raise
        for job in jobs:
            job.result(timeout=45)
    assert h.service.count("test") == 1


def test_token_cap_and_status(reserve):
    ordered(reserve, credits="codex,dot", codex_cap="10")
    original = reserve.h.asb.script

    def counted(t, u, x):
        return [
            notif(
                "threadTokenUsageUpdated",
                threadId=t,
                turnId=u,
                tokenUsage={"last": {"inputTokens": 9, "outputTokens": 2}},
            ),
            *original(t, u, x),
        ]

    reserve.h.asb.script = counted
    assert reserve.ask("one").status_code == 200
    assert reserve.ask("two").status_code == 200
    assert [credit for _, credit in reserve.turns] == ["codex", "dot"]
    status = reserve.h.get("/healthz").json()["credit_order"]
    assert gateway.served_release(reserve.h.server.server_address[1])["credit_order"] == status
    row = status["models"][CODEX_MODEL]
    assert row["current"] == "dot" and row["reason"] == "codex_cap" and row["since"]
    assert status["tokens"] == 11
    assert any(
        row.get("event") == "credit_change" for row in map(json.loads, reserve.h.log_path.read_text().splitlines())
    )


def test_unavailable_second_model(reserve):
    ordered(reserve, credits_for=(CODEX_MODEL + "=dot,codex:absent",), limit_wait_seconds=0)
    reserve.limited.update(a=True, b=True)
    assert reserve.ask("one").status_code != 200
    assert all(c == "dot" for _, c in reserve.turns)
    row = reserve.h.get("/healthz").json()["credit_order"]["models"][CODEX_MODEL]
    assert row["current"] == "dot" and "absent" in row["reason"]


def test_percent_cap():
    from dot_bridge.credit_order import Run

    policy = Run({}, "40%")
    policy.check_window({"five_hour_window": {"used_percent": 39}, "weekly_window": {"used_percent": 20}})
    assert not policy.closed
    policy.check_window({"five_hour_window": {"used_percent": 40}, "weekly_window": {"used_percent": 20}})
    assert policy.closed


def test_explicit_alternate(reserve):
    ordered(reserve, credits_for=(CODEX_MODEL + "=dot,codex:" + DOT_MODEL,))
    reserve.limited.update(a=True, b=True)
    result = reserve.ask("other")
    assert result.status_code == 200, result.text
    assert result.json()["model"] == DOT_MODEL
    assert result.headers["x-dot-bridge-billing"] == "codex"


def test_machine_uses_gateway_order(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import machines, machine_workers, hosts, dot_limits
    from dot_bridge.http_server import HttpGatewayConfig, parse_token_specs
    from dot_bridge.machine_link import read_json

    config = HttpGatewayConfig(
        allow_codex_credits=True,
        credits="dot,codex",
        credits_for=(CODEX_MODEL + "=codex",),
        principals=parse_token_specs(["test-credential"]),
    )
    (tmp_path / ".dot_bridge").mkdir(exist_ok=True)
    with gateway.serving(tmp_path, 1234, config=config, token_files=[tmp_path / "bearer"]):
        row = read_json(tmp_path / ".dot_bridge" / "serve-1234.json")
        assert "token_file" in row
        monkeypatch.setattr(machines, "require_gateway", lambda home: dict(row["settings"], port=1234))
        monkeypatch.setattr(hosts, "checked_model", lambda home, model, effort, **kw: (model, effort))
        monkeypatch.setattr(dot_limits, "admit", lambda home: pytest.fail("local quota blocked ordered gateway"))
        worker = SimpleNamespace(home=tmp_path, team=SimpleNamespace(default_effort="low"))
        for model, expected in [(DOT_MODEL, "dot_or_codex"), (CODEX_MODEL, "codex")]:
            assert machine_workers.MachineWorkers._settings(worker, dict(model=model))["billing"] == expected


def test_one_client_place_survives_switch(reserve):
    from dataclasses import replace

    principal = replace(reserve.h.config["principals"][0], client_name="limited")
    ordered(reserve, credits="dot,codex", principals=(principal,), limit_wait_seconds=0)
    reserve.shares.set("client", "limited", 1, None)
    reserve.limited.update(a=True, b=True)
    answer, go_on = reserve.h.asb.script, threading.Event()

    def script(thread, turn, text):
        events = answer(thread, turn, text)
        if len(reserve.turns) >= 3:  # The turn on the second credits.
            assert go_on.wait(60)
        return events

    reserve.h.asb.script = script
    with ThreadPoolExecutor(1) as threads:
        first = threads.submit(reserve.ask, "one")
        try:
            until(lambda: len(reserve.turns) == 3)
            # It went on in its own place, and that place is at work.
            assert reserve.ask("two").status_code == 429
        finally:
            go_on.set()
        result = first.result()
    assert result.status_code == 200, result.text
    assert [credit for _, credit in reserve.turns] == ["dot", "dot", "codex"]


def test_old_saved_consent_cannot_enable_new_order(tmp_path):
    from test_managed_gateway import _wired_home

    home = _wired_home(tmp_path, 18999)
    settings, _ = gateway.gateway_settings("worker", 18999, allow_codex_credits=True)
    gateway._save_settings(home / ".dot_bridge", settings)
    with pytest.raises(ValidationError, match="--allow-codex-credits"):
        gateway.manage(home, "start", credits="codex,dot")


def test_restart_without_consent_never_prewarms(h):
    def forbidden(**kwargs):
        pytest.fail("prewarm attempted")

    h.asb.prewarm = forbidden
    h.config.update(credits="dot", limit_wait_seconds=0)
    h.service.refuse = quota_end
    h.service.limited = True
    for _ in range(2):
        h.restart()
        assert h.post(PATH, SIMPLE | {"stream": False}).status_code == 400
    assert not h.server.state.codex_pool


def test_cancel_while_both_closed(reserve):
    import httpx
    from provider_harness import TOKEN
    from test_limit_wait import until, waits

    ordered(reserve, credits="codex,dot", limit_wait_seconds=60)
    reserve.full.update(["a", "b"])
    reserve.limited.update(a=True, b=True)
    with httpx.stream(
        "POST", reserve.h.base + PATH, json=SIMPLE, headers={"Authorization": "Bearer " + TOKEN}, timeout=45
    ) as response:
        assert response.status_code == 200
        until(lambda: waits(reserve.h).get("waiting") == 1)
    until(lambda: not waits(reserve.h))
    assert len(reserve.turns) == 4


def test_daily_notice_exhausts_both_dot_members(reserve):
    from dot_bridge import dot_limits

    ordered(reserve, credits="dot,codex", limit_wait_seconds=0)
    script = reserve.h.asb.script

    def daily(t, u, x):
        normal = script(t, u, x)
        if reserve.turns[-1][1] == "codex":
            return normal
        return [
            notif(
                "turnCompleted",
                threadId=t,
                turn={"id": u, "status": "TURN_STATUS_COMPLETED", "server_notice": dot_limits.DAILY},
            )
        ]

    reserve.h.asb.script = daily
    assert reserve.ask("one").status_code == 200
    assert sorted(reserve.turns[:2]) == [("a", "dot"), ("b", "dot")]
    assert reserve.turns[-1][1] == "codex"


def test_codex_opens_before_dot(reserve, tmp_path):
    from dot_bridge import codex_limits

    ordered(reserve, credits="dot,codex", limit_wait_seconds=60)
    reserve.full.update(["a", "b"])
    reserve.limited.update(a=True, b=True)
    with clients(reserve.h) as group:
        job = group.submit(reserve.h.post, PATH, SIMPLE)
        held(reserve.h, job)
        reserve.full.remove("a")
        codex_limits.served(codex_limits.ticket(tmp_path / "a"))
        assert completed(job.result(20))["output_text"] == "OK"
    assert reserve.turns[-1] == ("a", "codex")


def test_running_probe_does_not_publish_its_reservation_as_a_reset(h, monkeypatch):
    from dot_bridge import limit_wait

    scheduler = h.server.state.limit_waits
    wait = limit_wait.Wait([h.dispatcher.profile_ctx], 60)
    wait.ordered = True
    scheduler._waiting.append(wait)
    wait.retry_at = original = "2026-12-25T12:30:00+00:00"
    import threading

    scheduler._testing[h.home] = threading.Event()
    scheduler._tested[h.home] = original
    monkeypatch.setattr(
        scheduler,
        "_state",
        lambda home: dict(
            state="refused",
            probe_owner="recorded",
            retry_after_source="probe reservation",
            retry_after="2026-12-25T12:40:01+00:00",
        ),
    )
    assert not scheduler._step(wait.homes)
    assert wait.retry_at == original


def test_quota_arrives_between_selection_and_reservation(reserve, monkeypatch):
    from dot_bridge import dot_limits
    from test_fix29_m4b import typed

    ordered(reserve, credits="dot,codex", limit_wait_seconds=0)
    router = reserve.h.server.state.dot_pool
    original = router._check

    def race(member, deadline):
        dot_limits.remember_worker(member.profile.codex_home, typed("limit"), turn="earlier")
        return original(member, deadline)

    monkeypatch.setattr(router, "_check", race)
    result = reserve.ask("race")
    assert result.status_code == 200, result.text
    assert [c for _, c in reserve.turns] == ["codex"]


def test_first_turn_on_second_credit_replays_history(reserve):
    ordered(reserve, credits="dot,codex", limit_wait_seconds=0)
    assert reserve.ask("history", items=("remember this phrase",)).status_code == 200
    reserve.limited.update(a=True, b=True)
    answer = dict(type="message", role="assistant", content=[dict(type="output_text", text="OK")])
    result = reserve.ask("history", items=("remember this phrase", answer, "next task"))
    assert result.status_code == 200, result.text
    assert reserve.turns[-1][1] == "codex"
    sent = str(reserve.h.asb.added[-1]["text"])
    assert "remember this phrase" in sent and "next task" in sent


def test_lost_answer_cannot_change_credit(reserve, monkeypatch):
    from dot_bridge import replay
    from dot_bridge.asb import RPC_METHODS
    from dot_bridge.errors import AsbRpcError

    ordered(reserve, credits="codex,dot", limit_wait_seconds=0)
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 4.0)
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 1.0)
    send = reserve.h.asb.add_user_message

    def lose(*args, **kwargs):
        send(*args, **kwargs)
        raise AsbRpcError("missing", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=504)

    reserve.h.asb.add_user_message = lose
    reserve.ask("lost")
    assert [c for _, c in reserve.turns] == ["codex"]


def test_order_shares_member_slots_across_payers(reserve):
    from dot_bridge.pool import PoolError

    ordered(reserve, credits="dot,codex", pool_slots=1)
    state = reserve.h.server.state
    member = state.dot_pool.config.members[0]
    with state.dot_pool._reserve([member], None, resume=False) as first:
        assert first == member
        with pytest.raises(PoolError) as refusal:
            with state.codex_pool._reserve([member], None, resume=False):
                pytest.fail("one member occupied two slots")
        assert refusal.value.reason == "pool_capacity"


def at_work(pool, member, most=30):
    """How many messages of this account the pool lets run at once, and what ends them."""
    from contextlib import ExitStack

    from dot_bridge.pool import PoolError

    stack = ExitStack()
    for n in range(most):
        try:
            stack.enter_context(pool._reserve([member], None, resume=False))
        except PoolError as exc:
            assert exc.reason == "pool_capacity"
            return n, stack
    return most, stack


@pytest.mark.parametrize("places", [3, 12])
def test_places_of_one_payer_leave_the_slots_of_the_other_alone(reserve, places):
    """With one account and an order. Nobody set a number of slots."""
    ordered(reserve, credits="dot,codex")
    reserve.shares.set(*CODEX, places, None)
    reserve.h.restart()
    state = reserve.h.server.state
    member = state.dot_pool.config.members[0]
    codex, running = at_work(state.codex_pool, member, 12)
    with running:
        assert codex == 12  # The places stop them later, where they can wait.
        dot, others = at_work(state.dot_pool, member)
        with others:
            assert dot == 8


def test_a_number_of_slots_counts_for_both_payers_together(reserve):
    ordered(reserve, credits="dot,codex", pool_slots=4)
    state = reserve.h.server.state
    member = state.dot_pool.config.members[0]
    codex, running = at_work(state.codex_pool, member, 3)
    with running:
        dot, others = at_work(state.dot_pool, member)
        with others:
            assert (codex, dot) == (3, 1)


def test_keyed_retry_after_cap_replays_first_answer(reserve):
    ordered(reserve, credits="codex,dot", codex_cap="1")
    body = {"model": CODEX_MODEL, "input": "charge once"}
    headers = {"thread-id": "cap", "idempotency-key": "same"}
    first = reserve.h.post(PATH, body, headers)
    assert first.status_code == 200, first.text
    assert reserve.h.get("/healthz").json()["credit_order"]["closed"]
    second = reserve.h.post(PATH, body, headers)
    assert second.status_code == 200, second.text
    assert [payer for _, payer in reserve.turns] == ["codex"]
    assert second.json()["id"] == first.json()["id"]


@pytest.mark.parametrize("stream", [True, False])
def test_keyed_retry_after_preferred_recovers(h, clock, stream):
    h.config.update(credits="dot,codex", allow_codex_credits=True, limit_wait_seconds=0)
    h.restart()
    prewarm = h.asb.prewarm
    fresh = set()

    def record(**kwargs):
        response = prewarm(**kwargs)
        fresh.add(response["thread"]["id"])
        return response

    turns = []

    def script(t, u, x):
        turns.append("codex" if t in fresh else "dot")
        if not fresh and h.service.limited:
            return h.service.refuse(t, u)
        return h.service.answer(t, u)

    h.asb.prewarm, h.asb.script = record, script
    h.service.refuse = quota_end
    h.service.limited = True
    headers = {"idempotency-key": "original", "thread-id": "one"}
    body = SIMPLE | {"stream": stream}
    first = h.post(PATH, body, headers)
    assert first.status_code == 200 and first.headers["x-dot-bridge-billing"] == "codex", first.text
    assert turns == ["dot", "codex"]
    h.service.limited = False
    clock.return_value = START + 601
    h.restart()
    second = h.post(PATH, body, headers)
    assert second.status_code == 200, second.text
    assert second.headers["x-dot-bridge-replayed"] == "true"
    assert turns == ["dot", "codex"]


def test_duplicate_waiting_when_cap_closes(reserve, monkeypatch):
    import threading
    from dot_bridge import replay

    ordered(reserve, credits="codex,dot", codex_cap="1")
    monkeypatch.setattr(replay, "OWNER_WAIT_S", 0.1)
    running, following = threading.Event(), threading.Event()
    handler = reserve.h.server.RequestHandlerClass
    wait = handler._await_same_request

    def followed(*args):
        following.set()
        return wait(*args)

    monkeypatch.setattr(handler, "_await_same_request", followed)
    script = reserve.h.asb.script

    def pause(*args):
        running.set()
        assert following.wait(10)
        return script(*args)

    reserve.h.asb.script = pause
    body = {"model": CODEX_MODEL, "input": "charge once"}
    headers = {"thread-id": "cap", "idempotency-key": "same"}
    with clients(reserve.h, 2) as group:
        first = group.submit(reserve.h.post, PATH, body, headers)
        assert running.wait(10)
        other = group.submit(reserve.h.post, PATH, body, headers)
        answers = [job.result(15) for job in (first, other)]
    assert [r.status_code for r in answers] == [200, 200]
    assert answers[0].json()["id"] == answers[1].json()["id"]
    assert [c for _, c in reserve.turns] == ["codex"]


@pytest.mark.parametrize("only", ["five_hour_window", "weekly_window"])
def test_percent_cap_requires_both_measurements(only):
    from dot_bridge.credit_order import Run

    policy = Run({}, "40%")
    policy.check_window({only: {"used_percent": 39}})
    assert policy.closed


def test_each_request_that_changes_payer_logs_its_switch(reserve):
    ordered(reserve, credits="dot,codex", limit_wait_seconds=0)
    reserve.limited.update(a=True, b=True)
    for thread in ("one", "two"):
        assert reserve.ask(thread).headers["x-dot-bridge-billing"] == "codex"
    rows = [json.loads(line) for line in reserve.h.log_path.read_text().splitlines()]
    switches = [r for r in rows if r.get("event") == "credit_change"]
    assert [(r["fallback_from"], r["billing"]) for r in switches] == [("dot", "codex")] * 2


def test_unrecognized_request_model_is_not_published(h):
    from dot_bridge import dot_limits
    from test_fix29_m4b import typed

    h.config.update(credits="dot,codex", allow_codex_credits=True, limit_wait_seconds=0)
    h.restart()
    dot_limits.remember_worker(h.home, typed("limit"))
    unknown = "private-request-text"
    response = h.post(PATH, SIMPLE | {"model": unknown, "stream": False})
    assert response.status_code >= 400
    assert unknown not in h.get("/healthz").text
    assert unknown not in h.log_path.read_text()


@pytest.mark.parametrize("stream", [False, True])
def test_no_payer_change_after_a_model_item_started(reserve, stream):
    ordered(reserve, credits="dot,codex", limit_wait_seconds=0)
    turns = []

    def fail(t, u, _):
        turns.append(t)
        return [
            notif("itemStarted", threadId=t, turnId=u, item={"id": "m", "agentMessage": {}}),
            *quota_end(t, u),
        ]

    reserve.h.asb.script = fail
    reserve.h.post(PATH, SIMPLE | {"stream": stream})
    assert len(turns) == 1


@pytest.mark.parametrize("payer", ["dot", "codex"])
def test_refused_reader_of_running_turn_cannot_change_payer(reserve, payer):
    from dot_bridge.asb import RPC_METHODS, _unwrap_asb_error

    ordered(reserve, credits="dot,codex" if payer == "dot" else "codex,dot", limit_wait_seconds=0)

    def refused_reader(t, u, _):
        reserve.h.asb.listed_turns[t] = [{"id": u, "status": "in_progress"}]
        return [_unwrap_asb_error(RPC_METHODS["ATTACH"], 429, {"codexErrorInfo": "USAGE_LIMIT_EXCEEDED"})]

    reserve.h.asb.script = refused_reader
    result = reserve.h.post(PATH, SIMPLE | {"stream": False}, {"idempotency-key": "busy-reader"})
    assert len(reserve.h.asb.added) == 1
    assert result.json()["error"]["code"] == "stream_lost"


@pytest.mark.parametrize("output", [True, False])
def test_failed_turn_counts_its_measured_tokens(reserve, output):
    ordered(reserve, credits="codex,dot", codex_cap="10")
    original = reserve.h.asb.script

    def partial_answer(t, u, x):
        original(t, u, x)
        return [
            notif(
                "threadTokenUsageUpdated",
                threadId=t,
                turnId=u,
                tokenUsage={"last": {"inputTokens": 7, "outputTokens": 5}},
            ),
            *([notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="partial", itemId="m")] if output else []),
            notif("turnCompleted", threadId=t, turn={"id": u, "status": "TURN_STATUS_FAILED"}),
        ]

    reserve.h.asb.script = partial_answer
    assert reserve.ask("first").status_code >= 400
    reserve.h.asb.script = original
    assert reserve.ask("next").status_code == 200
    assert [payer for _, payer in reserve.turns] == ["codex", "dot"]
    assert reserve.h.get("/healthz").json()["credit_order"]["tokens"] == 12


@pytest.mark.parametrize("recorded", [True, False])
def test_conversation_missing_its_answer_cannot_change_payer(reserve, recorded):
    from dot_bridge import dot_limits
    from test_fix29_m4b import typed

    ordered(reserve, credits="dot,codex", limit_wait_seconds=0)
    assert reserve.ask("thread", items=("remember",)).status_code == 200
    reserve.limited.update(a=True, b=True)
    if recorded:
        for member in reserve.h.server.state.dot_pool.config.members:
            dot_limits.remember_worker(member.profile.codex_home, typed("limit"))
    response = reserve.ask("thread", items=("remember", "continue"))
    assert response.status_code != 200, reserve.turns
    assert all(c == "dot" for _, c in reserve.turns)


@pytest.mark.parametrize("complete", [True, False])
def test_single_profile_requires_its_answer_to_change_payer(h, complete):
    from dot_bridge import dot_limits
    from test_fix29_m4b import typed

    h.config.update(credits="dot,codex", allow_codex_credits=True, limit_wait_seconds=0)
    h.restart()
    headers = {"thread-id": "conversation"}
    body = SIMPLE | {"stream": False, "input": [{"role": "user", "content": "remember"}]}
    first = h.post(PATH, body, headers)
    assert first.status_code == 200
    h.restart()
    dot_limits.remember_worker(h.home, typed("limit"))
    if complete:
        body["input"].extend(first.json()["output"])
    body["input"].append({"role": "user", "content": "continue"})
    result = h.post(PATH, body, headers)
    if complete:
        assert result.status_code == 200, result.text
        assert result.headers["x-dot-bridge-billing"] == "codex"
        assert "DONE" in str(h.asb.added[-1]["text"])
    else:
        assert result.status_code == 409, result.text
        assert len(h.asb.added) == 1


def test_preferred_pool_cannot_drop_an_answer_from_the_other_payer(reserve, clock):
    ordered(reserve, credits="dot,codex", limit_wait_seconds=0)
    reserve.limited.update(a=True, b=True)
    first = reserve.ask("thread", items=("remember",))
    assert first.headers["x-dot-bridge-billing"] == "codex"
    reserve.limited.update(a=False, b=False)
    clock.return_value = START + 601
    before = len(reserve.turns)
    next_reply = reserve.ask("thread", items=("remember", "continue"))
    assert next_reply.json()["error"]["code"] == "pool_replay_required", reserve.turns[before:]
    assert len(reserve.turns) == before
    complete = reserve.ask("thread", items=("remember", first.json()["output"][-1], "continue"))
    assert complete.status_code == 200, complete.text
    assert complete.headers["x-dot-bridge-billing"] == "dot"


def test_model_override_cannot_shadow_displayed_default():
    with pytest.raises(ValidationError):
        gateway.gateway_settings("worker", 18999, credits="codex", credits_for=["*=dot"], allow_codex_credits=True)


def test_closed_percentage_cap_stops_quota_reads(reserve):
    ordered(reserve, credits="codex,dot", codex_cap="50%")
    contexts = [m.profile for m in reserve.h.server.state.dot_pool.config.members]
    checks = [reserve.h.dispatcher._get_clients(ctx).quota.preflight for ctx in contexts]
    for check in checks:
        check.reset_mock()
        check.return_value = {"five_hour_window": {"used_percent": 55}, "weekly_window": {"used_percent": 1}}
    result = reserve.ask("closed")
    assert result.headers["x-dot-bridge-billing"] == "dot"
    assert [check.call_count for check in checks] == [1, 0]


@pytest.mark.parametrize("pooled", [True, False])
def test_pending_tool_call_keeps_its_payer_after_cap(reserve, pooled):
    from test_worker_plane import tool_req, done

    h = reserve.h
    if not pooled:
        h.config.update(dot_pool=None, worker_pool_factory=h._pool)
    ordered(reserve, credits="codex,dot", codex_cap="1", limit_wait_seconds=0)
    h.asb.script = lambda t, u, x: [tool_req(t, u, "r", "local__exec_command", {"cmd": "x"})]
    h.asb.on_tool = lambda t, u, *rest: [done(t, u)]
    tools = [dict(type="function", name="exec_command", parameters=dict(type="object"))]
    result = reserve.ask("tool", tools=tools)
    assert result.status_code == 200 and result.headers["x-dot-bridge-billing"] == "codex"
    call = result.json()["output"][-1]
    assert call["type"] == "function_call"
    assert h.get("/healthz").json()["credit_order"]["closed"]
    reply = reserve.ask(
        "tool",
        items=("hello", call, dict(type="function_call_output", call_id=call["call_id"], output="finished")),
        tools=tools,
    )
    assert reply.status_code == 200, reply.text
    assert reply.headers["x-dot-bridge-billing"] == "codex"
    assert len(h.asb.responses) == 1 and len(h.asb.added) == 1


def test_stale_tool_owner_cannot_bypass_closed_cap(reserve, monkeypatch):
    ordered(reserve, credits="codex,dot", codex_cap="0", limit_wait_seconds=0)
    monkeypatch.setattr(reserve.h.server.state.codex_pool, "owns_tool_result", lambda *args: True)
    items = (
        "hello",
        dict(type="function_call", call_id="missing", name="exec_command", arguments="{}"),
        dict(type="function_call_output", call_id="missing", output="finished"),
    )
    assert reserve.ask("stale", items=items).status_code != 200
    assert not reserve.h.asb.added


def test_switch_event_after_output_on_failed_second_payer(reserve):
    ordered(reserve, credits="dot,codex", limit_wait_seconds=0)
    reserve.limited.update(a=True, b=True)
    original = reserve.h.asb.script

    def fail(t, u, x):
        events = original(t, u, x)
        if reserve.turns[-1][1] == "codex":
            return [
                notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="partial", itemId="m"),
                notif("turnCompleted", threadId=t, turn={"id": u, "status": "TURN_STATUS_FAILED"}),
            ]
        return events

    reserve.h.asb.script = fail
    assert reserve.ask("partial").status_code >= 400
    status = reserve.h.get("/healthz").json()["credit_order"]
    assert status["models"].get(CODEX_MODEL, {}).get("current") == "codex"
    rows = [json.loads(line) for line in reserve.h.log_path.read_text().splitlines()]
    assert [(r["fallback_from"], r["billing"]) for r in rows if r.get("event") == "credit_change"] == [("dot", "codex")]


@pytest.mark.parametrize("pooled", [True, False])
def test_keyed_partial_answer_keeps_original_turn(reserve, pooled):
    from dot_bridge import dot_limits
    from test_fix29_m4b import typed

    h = reserve.h
    if not pooled:
        h.config.update(dot_pool=None, worker_pool_factory=h._pool)
    ordered(reserve, credits="dot,codex", limit_wait_seconds=0)

    def partial(t, u, x):
        return [
            notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="HALF", itemId="m"),
            *quota_end(t, u),
        ]

    h.asb.script = partial
    headers = {"thread-id": "one", "idempotency-key": "partial"}
    first = h.post(PATH, SIMPLE, headers)
    assert "HALF" in first.text
    if pooled:
        for member in h.server.state.dot_pool.config.members:
            dot_limits.remember_worker(member.profile.codex_home, typed("limit"))
    h.asb.script = lambda t, u, x: h.service.answer(t, u)
    repeat = h.post(PATH, SIMPLE, headers)
    assert len(h.asb.added) == 1, (repeat.status_code, repeat.text[:100])
    assert repeat.json()["error"]["code"] == dot_limits.WORKER


def test_keyed_single_profile_can_resume_when_codex_reopens(h):
    from dot_bridge import codex_limits

    h.config.update(credits="codex,dot", allow_codex_credits=True, limit_wait_seconds=60)
    h.restart()
    h.service.refuse = quota_end
    h.service.limited = True
    h.bundle.quota.after_refusal.return_value = None
    headers = {"idempotency-key": "both-limited", "thread-id": "one"}
    with clients(h) as group:
        job = group.submit(h.post, PATH, SIMPLE, headers)
        held(h, job)
        receipts = [json.loads(p.read_text()) for p in (h.home / ".dot_bridge" / "replay").glob("*.json")]
        assert not any(r.get("state") == "active" and "terminal_limit" not in r for r in receipts)
        h.service.limited = False
        codex_limits.served(codex_limits.ticket(h.home))
        assert completed(job.result(15))["output_text"] == "DONE"
    assert h.service.count("turn") == 3


@pytest.mark.parametrize("pooled", [True, False])
def test_ordered_codex_partial_replays_quota_without_a_new_turn(reserve, pooled, monkeypatch):
    from dot_bridge.errors import BridgeError

    h = reserve.h
    if not pooled:
        h.config.update(dot_pool=None, worker_pool_factory=h._pool)
    ordered(reserve, credits="codex,dot", limit_wait_seconds=0)
    h.asb.script = lambda t, u, x: [
        notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="HALF", itemId="m"),
        *quota_end(t, u),
    ]
    headers = {"thread-id": "one", "idempotency-key": "partial"}
    first = h.post(PATH, SIMPLE, headers)
    assert "HALF" in first.text

    def unexpected_open(*args, **kwargs):
        raise BridgeError("A terminal quota receipt needs no reattachment.", code="stream_lost")

    monkeypatch.setattr(h.server.state.bridge, "open", unexpected_open)
    repeat = h.post(PATH, SIMPLE, headers)
    assert len(h.asb.added) == 1
    assert repeat.status_code == 429, repeat.text[:150]
    assert repeat.json()["error"]["code"] == "usage_limit_exceeded"


def test_ledger_distinguishes_payers_for_one_waited_response(h, monkeypatch, clock):
    from dot_bridge import codex_limits, dot_limits
    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.usage_sources import ledger_credit

    h.config.update(credits="dot,codex", allow_codex_credits=True, limit_wait_seconds=60)
    h.restart()
    h.bundle.quota.after_refusal.return_value = None
    h.bundle.ledger = ledger = AnalyticsLedger(h.home)
    turns = []

    def script(t, u, x):
        turns.append(t)
        if len(turns) <= 3:
            return quota_end(t, u)
        return [
            notif(
                "threadTokenUsageUpdated",
                threadId=t,
                turnId=u,
                tokenUsage={"last": {"inputTokens": 11, "outputTokens": 3}},
            ),
            *h.service.answer(t, u),
        ]

    h.asb.script = script
    handler = h.server.RequestHandlerClass
    wait = handler._await_limit

    def reopen(self, exc, wire):
        clock.return_value += 1
        dot_limits.remember_success(h.home, dot_limits.scope(h.home))
        codex_limits.served(codex_limits.ticket(h.home))
        return wait(self, exc, wire)

    monkeypatch.setattr(handler, "_await_limit", reopen)
    assert completed(h.post(PATH, SIMPLE))["output_text"] == "DONE"
    h.stop()
    assert len(turns) == 4
    rows = ledger.read_records()
    assert [(row["status"], ledger_credit(row["plane"], row)) for row in rows] == [
        ("failed", "Dot"),
        ("failed", "Codex"),
        ("failed", "Dot"),
        ("completed", "Codex"),
    ]
    assert rows[-1]["winner"] and rows[-1]["total_tokens"] == 14
    assert not any(row["winner"] for row in rows[:-1])
    assert [(row["billing"], row["total_tokens"]) for row in h.log()] == [("codex", 14)]


@pytest.mark.parametrize("order", ["codex,dot", "dot,codex"])
def test_reported_output_tokens_prevent_another_submission(reserve, order):
    ordered(reserve, credits=order, limit_wait_seconds=0)
    h = reserve.h
    h.asb.script = lambda t, u, x: [
        notif(
            "threadTokenUsageUpdated", threadId=t, turnId=u, tokenUsage={"last": {"inputTokens": 10, "outputTokens": 4}}
        ),
        *quota_end(t, u),
    ]
    assert reserve.ask("metered").status_code >= 400
    assert len(h.asb.added) == 1


def test_plane_refusal_explains_explicit_credit_orders():
    from dot_bridge.credits import refuse_codex_fallback

    with pytest.raises(ValidationError, match="credit order"):
        refuse_codex_fallback("subagent", "--fallback-plane")


def test_pool_refusal_explains_explicit_credit_orders():
    with pytest.raises(ValidationError, match="credit order"):
        gateway.gateway_settings("worker", 18999, dot_pool="pool", allow_codex_credits=True)


def test_machine_backend_refusal_explains_the_gateway_payer():
    from dot_bridge.machine_workers import MachineWorkers

    with pytest.raises(ValidationError, match="gateway"):
        MachineWorkers._check_spawn(None, dict(name="task", prompt="task", machine="test", backend="codex"))


def test_machine_gateway_refusal_explains_the_required_order(tmp_path):
    from dot_bridge.machine_supervisor import Gateway, HttpError

    root = tmp_path / ".dot_bridge"
    root.mkdir(exist_ok=True)
    (root / "managed.json").write_text(json.dumps(dict(mode="worker", settings=dict(allow_codex_credits=True))))
    with pytest.raises(HttpError, match="credit order"):
        Gateway(tmp_path).record()


@pytest.mark.parametrize("order", ["dot,codex", "codex,dot"])
def test_ordered_wait_sees_newly_granted_member(reserve, monkeypatch, order):
    from dataclasses import replace
    from dot_bridge import http_server

    h = reserve.h
    both = h.server.state.dot_pool.config
    grant = h.home / ".dot_bridge" / "dot-pools.json"
    active = replace(both, revision="first", members=both.members[:1])
    monkeypatch.setattr(http_server, "load_dot_pool", lambda *args: active)
    grant.write_text("[]")
    ordered(reserve, credits=order, limit_wait_seconds=60)
    reserve.limited["a"] = True
    reserve.full.add("a")
    with clients(h) as group:
        reply = group.submit(h.post, PATH, SIMPLE, {"idempotency-key": "waiting"})
        held(h, reply)
        active = both
        grant.write_text("[{},{}]")
        assert completed(reply.result(15))["output_text"] == "OK"
    assert reserve.turns[-1] == ("b", order.split(",")[0])


def test_ordered_wait_ignores_members_without_the_model(reserve, monkeypatch, tmp_path):
    from dot_bridge import dot_limits, codex_limits
    from test_fix29_m4b import typed
    from test_codex_reserve import wait_for_checks

    h = reserve.h
    ordered(reserve, credits="dot,codex", limit_wait_seconds=60)
    dot_limits.remember_worker(tmp_path / "a", typed("limit"))
    codex_limits.remember(tmp_path / "b")
    calls = []

    def restrict(router, eligible):
        dispatch = router.dispatch

        def choose(*args, compatible, **kwargs):
            calls.append(eligible)
            return dispatch(
                *args,
                compatible=lambda member, req: member.profile.name == eligible and compatible(member, req),
                **kwargs,
            )

        monkeypatch.setattr(router, "dispatch", choose)

    restrict(h.server.state.dot_pool, "a")
    restrict(h.server.state.codex_pool, "b")
    with clients(h) as group:
        reply = group.submit(h.post, PATH, SIMPLE)
        held(h, reply)
        wait_for_checks(h, monkeypatch)
        assert calls == ["a", "b"]
        codex_limits.served(codex_limits.ticket(tmp_path / "b"))
        assert completed(reply.result(15))["output_text"] == "OK"
    assert reserve.turns == [("b", "codex")]
