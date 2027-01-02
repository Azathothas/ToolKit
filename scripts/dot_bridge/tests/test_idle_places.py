# SPDX-License-Identifier: 0BSD
# ruff: noqa: F811
"""A conversation keeps its place between two messages only as long as nobody else needs it."""

import json
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from provider_harness import TOKEN
from test_codex_reserve import CODEX_MODEL, DOT_MODEL, clock, ended, h, reserve  # noqa: F401
from test_limit_wait import PATH, until
from test_pool_fallback import LIMIT, enabled, pause, record_limits, restart, service_shows  # noqa: F401
from test_provider_bridge import completed
from test_worker_plane import done, notif

from dot_bridge import codex_limits, dot_limits, limit_wait
from dot_bridge.asb import RPC_METHODS, AsbRpcError, _unwrap_asb_error
from dot_bridge.gateway_share import CODEX, ShareLimit, Shares


class Service:
    """Turns take `seconds`. `most`: how many of each credit ran at the same time.

    `together`: the first ones end only when so many run at once. On a slow machine 40 messages need 18 s to begin.
    `gate`: no turn ends before it is set."""

    def __init__(self, r, seconds, together=0, gate=None):
        self.gate = gate or threading.Event()
        if not together and gate is None:
            self.gate.set()
        self.lock, self.now, self.most, self.texts = threading.Lock(), 0, 0, []
        answer = r.h.asb.script

        def script(thread, turn, text):
            with self.lock:
                self.now += 1
                self.most = max(self.most, self.now)
                self.texts.append(text)
                if together and self.now >= together:
                    self.gate.set()
            self.gate.wait(120)
            time.sleep(seconds)
            with self.lock:
                self.now -= 1
            return answer(thread, turn, text)

        r.h.asb.script = script


def send(r, n, model=CODEX_MODEL, stream=False, named=True, **headers):
    if named:
        headers["thread-id"] = f"talk {n}"
    return r.h.post(PATH, dict(model=model, stream=stream, input=f"message {n}"), headers)


def text_of(reply, stream):
    return completed(reply)["output_text"] if stream else reply.json()["output"][-1]["content"][0]["text"]


@pytest.mark.parametrize("places", [1, 4])
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "plain"])
@pytest.mark.parametrize("named", [True, False], ids=["with id", "without id"])
def test_twenty_messages_at_once(reserve, monkeypatch, places, stream, named):
    monkeypatch.setattr(limit_wait, "SPACING_S", 0.05)
    reserve.shares.set(*CODEX, places, None)
    service = Service(reserve, 0.05)
    with ThreadPoolExecutor(20) as pool:
        replies = list(pool.map(lambda n: send(reserve, n, stream=stream, named=named), range(20)))
    assert [r.status_code for r in replies] == [200] * 20
    assert [text_of(r, stream) for r in replies] == ["OK"] * 20
    assert len(reserve.turns) == 20 and service.most <= places


@pytest.mark.parametrize("places", [1, 4])
@pytest.mark.parametrize("credits", ["codex", "fallback", "dot"])
def test_twenty_messages_one_after_the_other(reserve, request, places, credits):
    """Five seconds lie between two messages. An idle place is kept for sixty, or at Dot for a hundred and eighty."""
    r, model = reserve, CODEX_MODEL
    if credits != "codex":
        model = DOT_MODEL
    if credits == "fallback":
        r = request.getfixturevalue("enabled")
        r.h.stop()
        r.h.config.update(codex_daily_limit=None)
        r.h.start()
        pause(r)
    if credits == "dot":
        r.shares.pause("b", None, "both")
        r.shares.set("account", "a", places, None)
    else:
        r.shares.set(*CODEX, places, None)
    for n in range(20):
        reply = send(r, n, model, **{"x-dot-bridge-limit-wait": "0"})  # It may not wait at all.
        assert reply.status_code == 200, (n, reply.text)
        until(lambda: not open_places(r.shares))
    assert len(r.turns) == 20 and {c for _, c in r.turns} == {"dot" if credits == "dot" else "codex"}


@pytest.mark.parametrize("stream", [True, False], ids=["stream", "plain"])
def test_more_places_than_slots_refuse_nobody(enabled, monkeypatch, tmp_path, stream):
    """Live, 16 at once with 16 places at one account: 8 were answered, and 8 refused after three seconds."""
    r = enabled
    monkeypatch.setattr(limit_wait, "SPACING_S", 0.05)
    monkeypatch.setattr("dot_bridge.http_server.PLACE_LOOK_S", 0.3)
    restart(r, codex_daily_limit=None, pool_slots=2)
    record_limits(tmp_path)
    r.shares.set(*CODEX, 20, None)
    service = Service(r, 1.5)
    with ThreadPoolExecutor(20) as pool:
        replies = list(pool.map(lambda n: send(r, n, DOT_MODEL, stream), range(20)))
    assert [reply.status_code for reply in replies] == [200] * 20
    assert [text_of(reply, stream) for reply in replies] == ["OK"] * 20
    assert len(r.turns) == 20 and {c for _, c in r.turns} == {"codex"} and service.most <= 4


@pytest.mark.parametrize("way", ["second message", "named model"])
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "plain"])
def test_every_message_waits_for_a_slot(enabled, monkeypatch, tmp_path, way, stream):
    """Only the first message of a conversation did. The later ones were refused after a second."""
    r = enabled
    monkeypatch.setattr(limit_wait, "SPACING_S", 0.05)
    monkeypatch.setattr("dot_bridge.http_server.PLACE_LOOK_S", 0.3)
    if way == "named model":
        restart(r, codex_fallback_model=None, codex_daily_limit=None, codex_models=(CODEX_MODEL,), pool_slots=1)
    else:
        restart(r, codex_daily_limit=None, pool_slots=1)
        record_limits(tmp_path)
    r.shares.set(*CODEX, 20, None)
    model, history = CODEX_MODEL if way == "named model" else DOT_MODEL, {}
    if way == "second message":
        for n in range(4):
            first = r.ask(f"talk {n}", model)
            history[n] = [first.json()["output"][-1]]
    asked, service = len(r.turns), Service(r, 2)

    def ask(n):
        said = [dict(type="message", role="user", content=[dict(type="input_text", text=t)]) for t in ("hello", "on")]
        items = [said[0], *history[n], said[1]] if history else said[:1]
        return r.h.post(PATH, dict(model=model, stream=stream, input=items), {"thread-id": f"talk {n}"})

    with ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(ask, range(4)))
    assert [reply.status_code for reply in replies] == [200] * 4, [reply.text[-200:] for reply in replies]
    assert [text_of(reply, stream) for reply in replies] == ["OK"] * 4
    assert len(r.turns) == asked + 4 and {c for _, c in r.turns} == {"codex"} and service.most <= 2


def test_who_waits_longer_gets_the_slot_first(enabled, monkeypatch, tmp_path):
    """A newcomer took each slot that opened, so one message was overtaken by ten later ones."""
    r = enabled
    monkeypatch.setattr(limit_wait, "SPACING_S", 0.3)
    monkeypatch.setattr("dot_bridge.http_server.PLACE_LOOK_S", 0.6)
    restart(r, codex_daily_limit=None, pool_slots=1)
    record_limits(tmp_path)
    r.shares.pause("b", None, "codex")
    r.shares.set(*CODEX, 50, None)
    # All times of this test are a third of the real ones, so this one as well.
    monkeypatch.setattr(r.h.server.state.codex_pool, "_queue_s", 0.33)
    Service(r, 0.5)
    order = []

    def ask(n):
        assert send(r, n, DOT_MODEL).status_code == 200
        order.append(n)

    with ThreadPoolExecutor(16) as pool:
        asked = []
        for n in range(16):
            asked.append(pool.submit(ask, n))
            time.sleep(0.33)
        for a in asked:
            a.result(60)
    overtaken = {n: sum(later > n for later in order[: order.index(n)]) for n in order}
    assert len(order) == 16 and max(overtaken.values()) <= 2, overtaken


def test_a_wait_for_a_slot_holds_up_no_other_gateway(enabled, monkeypatch, tmp_path):
    """Its message stood in the queue for the places of the home, although the other gateway had free slots."""
    r = enabled
    restart(r, codex_daily_limit=None, pool_slots=1)
    record_limits(tmp_path)
    r.shares.set(*CODEX, 3, None)
    service, other = Service(r, 4), Shares(r.h.home)
    with ThreadPoolExecutor(3) as pool:
        asked = [pool.submit(send, r, n, DOT_MODEL) for n in range(3)]
        until(lambda: service.now == 2 and r.h.server.state.limit_waits.snapshot())
        other.admit([CODEX], "new at the other gateway", run="other")
        other.end_place("other", True, True)
        assert [a.result(40).status_code for a in asked] == [200] * 3


@pytest.mark.parametrize("credits", ["codex", "dot"])
def test_the_slots_follow_the_places(enabled, monkeypatch, tmp_path, credits):
    """Somebody gave one account 40 places and was held at 8, and then at 32 for the whole gateway. Nobody named those."""
    r = enabled
    restart(r, codex_daily_limit=None)
    if credits == "codex":
        record_limits(tmp_path)
    r.shares.pause("b", None, "both" if credits == "dot" else "codex")
    state = r.h.server.state
    pools = {"dot": state.dot_pool, "codex": state.codex_pool}
    member = next(m for m in state.dot_pool.config.members if m.profile.name == "a")
    r.shares.remove(*CODEX)
    until(lambda: all(one._slots(member) == 8 for one in pools.values()))
    r.shares.set(*(CODEX if credits == "codex" else ("account", "a")), 40, None)  # While the gateway runs.
    until(lambda: pools[credits]._slots(member) == math.inf)
    assert pools["dot" if credits == "codex" else "codex"]._slots(member) == 8  # Each credit counts by itself.
    assert state.more_workers("a") == 32 and state.more_workers("b") == (32 if credits == "codex" else 0)
    service = Service(r, 0.5, together=33)
    now = {"x-dot-bridge-limit-wait": "0"}  # Nobody may wait.
    with ThreadPoolExecutor(40) as pool:
        replies = list(pool.map(lambda n: send(r, n, DOT_MODEL, **now), range(40)))
    assert [reply.status_code for reply in replies] == [200] * 40, [
        x.text[-200:] for x in replies if x.status_code != 200
    ][:2]
    assert 32 < service.most <= 40 and {c for _, c in r.turns} == {credits}


@pytest.mark.parametrize("credits", ["codex", "dot"])
def test_a_message_beyond_the_last_place_waits_for_it(enabled, monkeypatch, tmp_path, credits):
    """With as many slots as places it was refused after 1.5 s on Dot, and it never stood in the queue of the home."""
    monkeypatch.setattr(limit_wait, "SPACING_S", 0.05)
    r = enabled
    restart(r, codex_daily_limit=None)
    if credits == "codex":
        record_limits(tmp_path)
    r.shares.pause("b", None, "both" if credits == "dot" else "codex")
    r.shares.set(*(CODEX if credits == "codex" else ("account", "a")), 12, None)
    state = r.h.server.state
    member = next(m for m in state.dot_pool.config.members if m.profile.name == "a")
    until(lambda: {"dot": state.dot_pool, "codex": state.codex_pool}[credits]._slots(member) >= 12)
    gate, ahead = threading.Event(), []
    service = Service(r, 0.5, gate=gate)
    with ThreadPoolExecutor(30) as pool:
        asked = [pool.submit(send, r, n, DOT_MODEL, True, **{"x-dot-bridge-limit-wait": "90"}) for n in range(30)]
        until(lambda: len(state.limit_waits._waiting) >= 6, 90)
        ahead.append(state.limit_waits.ahead(None, time.monotonic() + 60))
        gate.set()
        replies = [one.result() for one in asked]
    assert [reply.status_code for reply in replies] == [200] * 30, [
        x.text[:300] for x in replies if x.status_code != 200
    ]
    assert service.most <= 12 and {c for _, c in r.turns} == {credits} and len(r.turns) == 30
    assert ahead == [0]  # They stand in the queue of the home, and they hold up no slot of this gateway.


def test_the_highest_number_of_places_is_no_burden(enabled):
    r, state = enabled, enabled.h.server.state
    member = next(m for m in state.dot_pool.config.members if m.profile.name == "a")
    r.shares.set("account", "a", 2**63 - 1, None)
    until(lambda: state.dot_pool._slots(member) == math.inf)
    assert send(r, 1, DOT_MODEL).status_code == 200


def test_an_ordinary_turn_reads_the_numbers_without_a_writer(enabled, monkeypatch):
    """They are read at most once a second, never written, and a busy file keeps the last ones."""
    import sqlite3

    state = enabled.h.server.state
    member = state.dot_pool.config.members[0]
    reads, places = [], state.shares.places
    monkeypatch.setattr(state.shares, "places", lambda: reads.append(1) or places())
    with monkeypatch.context() as patch:
        patch.setattr(state.shares, "transaction", lambda **k: pytest.fail("a writer"))
        until(lambda: [state.dot_pool._slots(member) for _ in range(50)] and reads)
    assert len(reads) == 1

    def busy():
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr("dot_bridge.gateway_share.sqlite3.connect", lambda *a, **k: busy())
        time.sleep(1.1)
        assert state.dot_pool._slots(member) == 8 and len(reads) == 2


@pytest.mark.parametrize(
    ("slots", "places", "serves"), [(None, 0, 8), (None, 3, math.inf), (None, 16, math.inf), (4, 16, 4), (12, 3, 12)]
)
def test_a_number_that_the_user_set_counts(slots, places, serves):
    from dot_bridge.http_server import HttpGatewayConfig

    config = HttpGatewayConfig(pool_slots=slots)
    assert config.slots_for(places) == serves
    assert HttpGatewayConfig(pool_slots=slots, max_concurrent=5).places(4) == 5


def test_a_gateway_without_a_pool_has_no_more_workers(h):
    """Its server had the function bound as a method, and each message got a 500."""
    assert h.server.state.more_workers("default") == 0
    reply = h.post(PATH, dict(model="gpt-6.3-astra", input="hello"), {"thread-id": "one"})
    assert reply.status_code == 200, reply.text


def test_the_status_shows_places_and_slots(tmp_path):
    from types import SimpleNamespace

    from dot_bridge import gateway

    settings = SimpleNamespace(dot_pool=None, codex_fallback_model=CODEX_MODEL, codex_daily_limit=None)
    shares = Shares(tmp_path)
    for places, slots in ((3, 3), (16, 16)):
        shares.set(*CODEX, places, None)
        status = gateway.fallback_status(tmp_path, settings)
        assert (status["places"], status["slots_per_account"]) == (places, slots)


@pytest.mark.parametrize("option", ["--pool-slots", "--worker-max"])
def test_the_refusal_names_full_slots(enabled, monkeypatch, tmp_path, option):
    r = enabled
    restart(r, codex_daily_limit=None, **({"pool_slots": 1} if option == "--pool-slots" else {}))
    record_limits(tmp_path)
    service = Service(r, 4)
    if option == "--worker-max":
        # The pool of an account exists from its first message on.
        with ThreadPoolExecutor(2) as pool:
            assert [x.status_code for x in pool.map(lambda n: send(r, f"first {n}", DOT_MODEL), range(2))] == [200] * 2
        assert len(r.h.pools) == 2
        for workers in r.h.pools:
            workers.max_workers = 1
    with ThreadPoolExecutor(2) as pool:
        running = [pool.submit(send, r, n, DOT_MODEL) for n in range(2)]
        until(lambda: service.now == 2)
        message = send(r, 9, DOT_MODEL, **{"x-dot-bridge-limit-wait": "0"}).json()["error"]["message"]
        assert [a.result(30).status_code for a in running] == [200, 200]
    assert message.endswith(f"set by {option}).") and "Every slot for Codex credits is at work" in message


def open_places(shares):
    with shares.transaction() as db:
        shares._places(db)
        return db.execute("SELECT run FROM running UNION ALL SELECT run FROM places").fetchall()


def test_the_longest_idle_place_goes_and_its_conversation_goes_on(reserve):
    reserve.shares.set(*CODEX, 2, None)
    first, second = reserve.ask("first"), reserve.ask("second")
    ended(reserve.shares)
    assert reserve.ask("third").status_code == 200
    ended(reserve.shares)
    with reserve.shares.transaction() as db:
        assert db.execute("SELECT count(*) FROM visits WHERE kind='codex'").fetchone() == (2,)
    threads = len(reserve.h.asb.added)
    again = reserve.ask("first", items=("hello", first.json()["output"][-1], "go on"))
    assert again.status_code == 200 and second.status_code == 200
    # The same worker goes on. It gets only the new message, and nothing runs twice.
    assert len(reserve.turns) == 4 and len(reserve.h.asb.added) == threads + 1
    assert "hello" not in str(reserve.h.asb.added[-1])


def test_a_place_at_work_is_never_taken(tmp_path):
    shares = Shares(tmp_path)
    for subject in (CODEX, ("account", "a"), ("client", "c")):
        shares.set(*subject, 1, None)
        shares.admit([subject], "one", run="r1" + subject[0])
        with pytest.raises(ShareLimit):
            shares.admit([subject], "two", run="r2" + subject[0])
        shares.end_place("r1" + subject[0], True, True)
        shares.admit([subject], "two", run="r4" + subject[0])
        with pytest.raises(ShareLimit):
            shares.admit([subject], "one", run="r5" + subject[0])


@pytest.mark.parametrize("subject", [CODEX, ("account", "a"), ("client", "c")], ids=["codex", "account", "client"])
@pytest.mark.parametrize("lost", ["reader", "gateway", "older gateway"])
def test_the_end_of_another_turn_proves_nothing_about_a_lost_one(tmp_path, monkeypatch, subject, lost):
    """Its place went to somebody else as soon as the next message of the conversation was over or refused."""
    from types import SimpleNamespace

    from dot_bridge import gateway_share

    shares = Shares(tmp_path)
    shares.set(*subject, 1, None)
    if lost == "reader":
        shares.admit([subject], "one", run="first")
        shares.end_place("first", False, False)
    elif lost == "gateway":
        ended = Shares(tmp_path)
        ended.admit([subject], "one", run="first")
        ended.close()
    else:
        shares.admit([subject], "one")  # It writes the visit, and no word about the turn.
    for run in ("answered", "refused before it ran"):
        shares.admit([subject], "one", run=run)
        shares.end_place(run, run == "answered", True)
        with pytest.raises(ShareLimit):
            shares.admit([subject], "two", run="two")
    # After its usual time nobody waits for it any more.
    later = time.time() + gateway_share.RETURN + 1
    monkeypatch.setattr(gateway_share, "time", SimpleNamespace(time=lambda: later))
    shares.admit([subject], "two", run="two")
    shares.end_place("two", True, True)
    shares.admit([subject], "one", run="again")
    shares.end_place("again", True, True)
    shares.admit([subject], "two", run="last")


@pytest.mark.parametrize("subject", [CODEX, ("account", "a"), ("client", "c")], ids=["codex", "account", "client"])
def test_a_doubt_lasts_its_time_and_no_longer(tmp_path, monkeypatch, subject):
    """On Codex credits it ended with the next answer a minute later. Elsewhere each answer began it again."""
    from types import SimpleNamespace

    from dot_bridge import gateway_share

    began, ahead = time.time(), [0]
    monkeypatch.setattr(gateway_share, "time", SimpleNamespace(time=lambda: began + ahead[0]))
    shares = Shares(tmp_path)
    shares.set(*subject, 1, None)
    shares.admit([subject], "one", run="lost")
    shares.end_place("lost", False, False)

    def other_waits():
        try:
            shares.admit([subject], "two", run=f"two at {ahead[0]}")
        except ShareLimit:
            return True
        return False

    for ahead[0] in range(0, gateway_share.RETURN, 150):  # It talks on, and each of these turns provably ends.
        shares.admit([subject], "one", run=f"one at {ahead[0]}")
        shares.end_place(f"one at {ahead[0]}", True, True)
        ahead[0] += 65
        assert other_waits(), ahead[0]
    ahead[0] = gateway_share.RETURN + 5
    assert not other_waits()


@pytest.mark.parametrize(
    ("status", "answer", "free"),
    [
        (429, {"code": 429, "message": "Too many requests"}, True),
        (409, {"codexErrorInfo": LIMIT, "message": "limit"}, False),
        (200, {"codexErrorInfo": LIMIT, "message": "limit", "code": "ABORTED"}, False),
        (
            200,
            {"error": {"codexErrorInfo": LIMIT, "message": "limit", "code": "RESOURCE_EXHAUSTED"}, "turnId": "t"},
            False,
        ),
        (504, {"message": "gateway timeout"}, False),
    ],
    ids=["refused", "conflict", "aborted", "names a turn", "timeout"],
)
def test_only_a_plain_refusal_frees_the_place(enabled, status, answer, free):
    """The service took the message and ran it, and its answer only looked like a refusal. The place went away."""
    r, asb = enabled, enabled.h.asb
    pause(r)
    r.shares.set(*CODEX, 1, None)
    send_it, once = asb.add_user_message, []

    def taken(*args, **kwargs):
        reply = send_it(*args, **kwargs)
        if once:
            return reply
        once.append(1)
        raise _unwrap_asb_error(RPC_METHODS["ADD_USER_MESSAGE"], status, answer)

    asb.add_user_message = taken
    now = {"x-dot-bridge-limit-wait": "0"}
    assert send(r, 1, DOT_MODEL, **now).status_code != 200
    until(lambda: not open_places(r.shares))
    assert (send(r, 2, DOT_MODEL, **now).status_code == 200) is free


@pytest.mark.parametrize("names", ["this turn", "no turn"])
def test_a_stop_that_the_service_confirms_frees_the_place(enabled, names):
    """Somebody presses stop and begins anew. The new conversation waited a quarter of an hour for an empty place."""
    r, asb, answer, opened = enabled, enabled.h.asb, enabled.h.asb.script, []
    pause(r)
    r.shares.set(*CODEX, 1, None)

    def script(thread, turn, text):
        reply = answer(thread, turn, text)
        if opened:
            return reply
        opened.append((thread, turn))
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="working", itemId="m")]

    asb.script = script
    now = {"x-dot-bridge-limit-wait": "0"}
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(send, r, 1, DOT_MODEL, **now)
        until(lambda: opened)
        assert send(r, 2, DOT_MODEL, **now).status_code == 429  # It still runs.
        thread, turn = opened[0]
        # The service says that a turn is interrupted. Without its name it can be an earlier one of this thread.
        asb.feed(thread).put(done(thread, turn if names == "this turn" else "", "TURN_STATUS_INTERRUPTED"))
        assert first.result(20).status_code != 200
    until(lambda: not open_places(r.shares))
    assert send(r, 3, DOT_MODEL, **now).status_code == (200 if names == "this turn" else 429)


def test_a_lost_turn_beside_a_proven_one_keeps_the_place(tmp_path):
    shares = Shares(tmp_path)
    for subject in (CODEX, ("account", "a")):
        shares.set(*subject, 1, None)
        name = subject[0]
        shares.admit([subject], "one", run=name + "lost")
        shares.admit([subject], "one", run=name + "good")
        shares.end_place(name + "lost", False, False)
        shares.end_place(name + "good", True, True)
        with pytest.raises(ShareLimit):
            shares.admit([subject], "two", run=name + "two")


def test_two_turns_of_one_conversation_hold_one_place_until_both_end(tmp_path):
    shares = Shares(tmp_path)
    for subject in (CODEX, ("account", "a")):
        shares.set(*subject, 1, None)
        name = subject[0]
        shares.admit([subject], "one", run=name + "1")
        shares.admit([subject], "one", run=name + "2")
        shares.end_place(name + "1", True, True)
        with pytest.raises(ShareLimit):
            shares.admit([subject], "two", run=name + "3")
        shares.end_place(name + "2", True, True)
        shares.admit([subject], "two", run=name + "3")


def test_who_waited_longer_gets_the_idle_place(tmp_path):
    shares = Shares(tmp_path)
    shares.set(*CODEX, 1, None)
    shares.admit([CODEX], "one", run="1")
    shares.wait([CODEX], "two", 1.0)
    shares.end_place("1", True, True)
    with pytest.raises(ShareLimit):
        shares.admit([CODEX], "three", run="3")
    shares.admit([CODEX], "two", run="2")


@pytest.mark.parametrize("stream", [True, False], ids=["stream", "plain"])
@pytest.mark.parametrize("fallback", [True, False], ids=["fallback", "named model"])
def test_the_wait_is_visible_and_ends_with_the_time_of_the_client(request, reserve, tmp_path, stream, fallback):
    r, model = (request.getfixturevalue("enabled"), DOT_MODEL) if fallback else (reserve, CODEX_MODEL)
    if fallback:
        record_limits(tmp_path)
    r.shares.set(*CODEX, 1, None)
    r.shares.admit([CODEX], "works", run="held")
    began = time.monotonic()
    with ThreadPoolExecutor(1) as pool:
        asked = pool.submit(send, r, 1, model, stream, **{"x-dot-bridge-limit-wait": "3"})
        waits = until(lambda: r.h.server.state.limit_waits.snapshot())
        assert waits["reasons"] == {"codex_full": 1} and waits["since"] and waits["next_try"]
        reply = asked.result(20)
    assert 2.5 < time.monotonic() - began < 8 and not r.turns
    error = json.loads(reply.text.split("data: ")[-1])["response"]["error"] if stream else reply.json()["error"]
    if fallback:
        # Dot refused first, so the answer is its refusal.
        assert error["code"] == "dot_worker_limit" and "Every place on Codex credits is at work" in error["message"]
    else:
        assert "gateway_share_limit" in str(error) and "limit of 1 conversations" in error["message"]
    assert stream or reply.status_code == (400 if fallback else 429)
    r.shares.end_place("held", True, True)
    assert send(r, 2, model).status_code == 200


@pytest.mark.parametrize("keyed", [False, True])
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "plain"])
def test_a_message_that_dot_ended_gets_the_place_that_opens(enabled, keyed, stream):
    """It waited with the proof that Dot did nothing. Then it got the old refusal instead of the free place."""
    r = enabled
    service_shows(r)
    r.shares.set(*CODEX, 1, None)
    r.shares.admit([CODEX], "works", run="held")
    headers = {"x-dot-bridge-limit-wait": "20", **({"turn-id": "t1", "x-codex-turn-id": "t1"} if keyed else {})}
    with ThreadPoolExecutor(1) as pool:
        asked = pool.submit(send, r, 1, DOT_MODEL, stream, **headers)
        until(lambda: (r.h.server.state.limit_waits.snapshot() or {}).get("reasons") == {"codex_full": 1})
        time.sleep(0.3)
        r.shares.end_place("held", True, True)
        reply = asked.result(20)
    assert reply.status_code == 200 and text_of(reply, stream) == "OK"
    assert sorted(c for _, c in r.turns) == ["codex", "dot", "dot"]


@pytest.mark.parametrize("dot", ["paused", "limited"])
def test_a_wait_for_a_place_asks_calmly(enabled, monkeypatch, tmp_path, dot):
    """With paused accounts it asked again at once, all the time, and took half a processor."""
    from dot_bridge import pool as pools

    r, asked, dispatch = enabled, [], pools.DotPool.dispatch
    monkeypatch.setattr("dot_bridge.http_server.PLACE_LOOK_S", 0.5)
    monkeypatch.setattr(limit_wait, "SPACING_S", 0.5)
    pause(r) if dot == "paused" else record_limits(tmp_path)
    r.shares.set(*CODEX, 1, None)
    r.shares.admit([CODEX], "works", run="held")

    def noted(self, req, **options):
        asked.append(1)
        return dispatch(self, req, **options)

    monkeypatch.setattr(pools.DotPool, "dispatch", noted)
    send(r, 1, DOT_MODEL, **{"x-dot-bridge-limit-wait": "4"})
    assert 2 <= len(asked) <= 10 and not r.turns


def test_a_client_that_leaves_while_its_message_asks_again(enabled, monkeypatch):
    """The place opened in the very moment in which it hung up. Codex then answered nobody."""
    from dot_bridge import pool as pools

    r, dispatch = enabled, pools.DotPool.dispatch
    pause(r)
    r.shares.set(*CODEX, 1, None)
    r.shares.admit([CODEX], "works", run="held")
    gone, again = threading.Event(), threading.Event()

    def slow(self, req, **options):
        if options.get("waited") or r.h.server.state.limit_waits.snapshot() is None and again.is_set():
            gone.wait(10)
        again.set()
        return dispatch(self, req, **options)

    monkeypatch.setattr(pools.DotPool, "dispatch", slow)
    with pytest.raises(httpx.ReadTimeout):
        httpx.post(
            r.h.base + PATH,
            json=dict(model=DOT_MODEL, input="hello"),
            headers={"Authorization": f"Bearer {TOKEN}", "thread-id": "gone"},
            timeout=1.5,
        )
    r.shares.end_place("held", True, True)
    time.sleep(0.3)
    gone.set()
    time.sleep(1)
    assert not r.turns and not open_places(r.shares)


def test_a_client_that_leaves_the_queue_costs_nothing(enabled):
    r = enabled
    pause(r)
    r.shares.set(*CODEX, 1, None)
    r.shares.admit([CODEX], "works", run="held")
    with pytest.raises(httpx.ReadTimeout):
        httpx.post(
            r.h.base + PATH,
            json=dict(model=DOT_MODEL, input="hello"),
            headers={"Authorization": f"Bearer {TOKEN}", "thread-id": "gone"},
            timeout=1,
        )
    until(lambda: not r.h.server.state.limit_waits.snapshot())
    r.shares.end_place("held", True, True)
    time.sleep(0.5)
    assert not r.turns


def test_the_refusal_says_that_codex_is_at_its_limit_too(enabled, tmp_path):
    """It named only the reset of Dot at 05:58. Codex opened at 03:15, and only the log of the gateway said so."""
    r = enabled
    restart(r, codex_daily_limit=None)
    record_limits(tmp_path)
    r.full.update("ab")
    now = {"x-dot-bridge-limit-wait": "0"}
    for n in range(3):  # The service refuses each account once. Then the gateway knows it.
        send(r, n, DOT_MODEL, **now)
    asked, clock = len(r.turns), r"\d{4}-\d\d-\d\d \d\d:\d\d UTC\.$"

    def says(words):
        message = send(r, 9, DOT_MODEL, **now).json()["error"]["message"]
        assert len(r.turns) == asked and message.startswith("Worker quota exhausted.")
        assert re.search(words + clock, message), message

    says(r" Codex credits are at their limit too\. The service named no time\. The next try is at ")
    for name in "ab":
        codex_limits.remember(tmp_path / name, codex_limits._stamp(time.time() + 7200))
    says(r" Codex credits are at their limit too until ")


@pytest.mark.parametrize("opens", ["within the wait", "after it"])
def test_a_stream_waits_for_the_credits_that_open_first(enabled, tmp_path, monkeypatch, opens):
    """Dot named a reset hours away. The stream was refused at once, although Codex opened within its time."""
    r, member = enabled, dot_limits.member_evidence
    restart(r, codex_daily_limit=None)
    monkeypatch.setattr(limit_wait, "LOOK_S", 0.2)
    record_limits(tmp_path)
    later = dot_limits._stamp(dot_limits.time.time() + 3 * 3600)
    monkeypatch.setattr(dot_limits, "member_evidence", lambda *a, **k: dict(member(*a, **k), reset_at=later))
    real = codex_limits.remember
    monkeypatch.setattr(codex_limits, "LEAST_S", 1)
    for name in "ab":
        real(tmp_path / name, codex_limits._stamp(time.time() + (4 if opens == "within the wait" else 60)))
    began = time.monotonic()
    reply = send(r, 1, DOT_MODEL, True, **{"x-dot-bridge-limit-wait": "20"})
    if opens == "within the wait":
        assert completed(reply)["output_text"] == "OK" and [c for _, c in r.turns] == ["codex"]
    else:
        assert time.monotonic() - began < 5 and not r.turns and "Worker quota exhausted" in reply.text


@pytest.mark.parametrize("since", ["one message was left", "the operator paused it"])
def test_a_stream_stops_to_wait_when_nothing_can_open(enabled, tmp_path, monkeypatch, since):
    """Three waited for the other credits and one message was left. The other two waited to the end for nothing.

    With the real times. The shorter ones of the tests let all three ask at the same moment."""
    r, member = enabled, dot_limits.member_evidence
    monkeypatch.setattr(limit_wait, "SPACING_S", 1.0)
    monkeypatch.setattr(limit_wait, "POLL_S", 2.0)
    monkeypatch.setattr(limit_wait, "LOOK_S", 0.2)
    monkeypatch.setattr(codex_limits, "LEAST_S", 1)
    restart(r, codex_daily_limit=1)
    record_limits(tmp_path)
    later = dot_limits._stamp(dot_limits.time.time() + 3 * 3600)
    monkeypatch.setattr(dot_limits, "member_evidence", lambda *a, **k: dict(member(*a, **k), reset_at=later))
    for name in "ab":
        codex_limits.remember(tmp_path / name, codex_limits._stamp(time.time() + 5))

    def ask(n):
        began = time.monotonic()
        return send(r, n, DOT_MODEL, True, **{"x-dot-bridge-limit-wait": "40"}).text, time.monotonic() - began

    with ThreadPoolExecutor(3) as pool:
        asked = [pool.submit(ask, n) for n in range(3)]
        until(lambda: (r.h.server.state.limit_waits.snapshot() or {}).get("waiting") == 3)
        if since == "the operator paused it":
            for name in "ab":
                r.shares.pause(name, None, "codex")
        replies = [a.result(60) for a in asked]
    answered = sum("response.completed" in text for text, _ in replies)
    assert answered == len(r.turns) == (1 if since == "one message was left" else 0)
    assert max(seconds for _, seconds in replies) < 25
    assert all("Worker quota exhausted" in text for text, _ in replies if "response.completed" not in text)


@pytest.mark.parametrize("names", [True, False], ids=["Dot names its reset", "Dot names none"])
@pytest.mark.parametrize("lasts", [False, True], ids=["passes", "lasts"])
@pytest.mark.parametrize("fault", ["too many requests", "no connection"])
def test_a_passing_fault_of_the_other_credits_is_tried_again(enabled, tmp_path, monkeypatch, fault, lasts, names):
    """They opened and had a fault in this moment. The stream was refused at once, or waited only for Dot."""
    r, member, tries = enabled, dot_limits.member_evidence, []
    monkeypatch.setattr(limit_wait, "LOOK_S", 0.3)
    restart(r, codex_daily_limit=None)
    record_limits(tmp_path)
    if names:
        later = dot_limits._stamp(dot_limits.time.time() + 3 * 3600)
        monkeypatch.setattr(dot_limits, "member_evidence", lambda *a, **k: dict(member(*a, **k), reset_at=later))
    asb, prewarm, send_it = r.h.asb, r.h.asb.prewarm, r.h.asb.add_user_message
    began = time.monotonic()

    def broken():
        tries.append(time.monotonic() - began)
        return lasts or len(tries) <= 2

    def connect(**kw):
        if fault == "no connection" and broken():
            raise AsbRpcError("no connection", method="CreateThread", status_code=503)
        return prewarm(**kw)

    def submit(*args, **kwargs):
        if fault == "too many requests" and broken():
            body = {"code": 429, "message": "Too many requests"}
            raise _unwrap_asb_error(RPC_METHODS["ADD_USER_MESSAGE"], 429, body)
        return send_it(*args, **kwargs)

    asb.prewarm, asb.add_user_message = connect, submit
    reply = send(r, 1, DOT_MODEL, True, **{"x-dot-bridge-limit-wait": "12"})
    if lasts:
        assert "Worker quota exhausted" in reply.text and not r.turns
        rounds = [b - a for a, b in zip(tries, tries[1:]) if b - a > 0.25]  # Both accounts are asked in one round.
        # Every 0.3 s it were 40. On a busy machine 2 s lie between both accounts of the first look, which is no gap.
        assert 2 <= len(rounds) <= 7 and max(rounds) > 4 * 0.3, rounds
    else:
        assert completed(reply)["output_text"] == "OK" and [c for _, c in r.turns] == ["codex"]


def test_the_gap_between_two_looks_has_an_end():
    """A fault of 45 minutes, and a stream that may wait 75. Its next look would have come after its end."""
    wait = limit_wait.Wait((), 4500)
    looks, now, wait.looked = [], 0.0, 0.0
    while now < 4500:
        now += 1
        if wait.may_look(now):
            looks.append(now)
            wait.looked, wait.faults = now, wait.faults + 1
    assert looks[:5] == [10, 20, 40, 80, 160] and len(looks) < 22
    assert max(b - a for a, b in zip(looks, looks[1:])) == limit_wait.LONGEST_LOOK_S


def test_a_full_slot_is_no_fault(enabled, tmp_path, monkeypatch):
    """The stream that waited longest asked least, so each later one was answered before it."""
    from dot_bridge.affinity import PoolError

    r, member, tries, prewarm = enabled, dot_limits.member_evidence, [], enabled.h.asb.prewarm
    monkeypatch.setattr("dot_bridge.http_server.PLACE_LOOK_S", 0.3)
    monkeypatch.setattr(limit_wait, "LOOK_S", 0.3)
    restart(r, codex_daily_limit=None)
    record_limits(tmp_path)
    later = dot_limits._stamp(dot_limits.time.time() + 3 * 3600)
    monkeypatch.setattr(dot_limits, "member_evidence", lambda *a, **k: dict(member(*a, **k), reset_at=later))
    began = time.monotonic()

    def full(**kw):
        tries.append(time.monotonic() - began)
        if tries[-1] > 5:
            return prewarm(**kw)
        error = PoolError()
        error.reason, error.before_dispatch, error.slots = "pool_capacity", True, 2
        raise error

    r.h.asb.prewarm = full
    reply = send(r, 1, DOT_MODEL, True, **{"x-dot-bridge-limit-wait": "20"})
    assert completed(reply)["output_text"] == "OK"
    rounds = [b - a for a, b in zip(tries, tries[1:]) if b - a > 0.25]
    assert len(rounds) >= 5 and max(rounds) < 2  # It doubled to more than two seconds.


def test_a_payer_that_is_switched_off_gets_the_message_once(enabled, tmp_path, monkeypatch):
    """Its limit was over by the record, so the stream waited, and it sent the message there every ten seconds."""
    r, member, tries = enabled, dot_limits.member_evidence, []
    monkeypatch.setattr(limit_wait, "LOOK_S", 0.2)
    restart(r, codex_daily_limit=None)
    record_limits(tmp_path)
    later = dot_limits._stamp(dot_limits.time.time() + 3 * 3600)
    monkeypatch.setattr(dot_limits, "member_evidence", lambda *a, **k: dict(member(*a, **k), reset_at=later))

    def refuse(*args, **kwargs):
        tries.append(1)
        body = {"code": 403, "message": "Codex is disabled for this workspace."}
        raise _unwrap_asb_error(RPC_METHODS["ADD_USER_MESSAGE"], 403, body)

    r.h.asb.add_user_message = refuse
    began = time.monotonic()
    reply = send(r, 1, DOT_MODEL, True, **{"x-dot-bridge-limit-wait": "8"})
    assert "Worker quota exhausted" in reply.text and time.monotonic() - began < 5
    assert 1 <= len(tries) <= 2 and not r.turns  # Each account at most once.


@pytest.mark.parametrize("reason", ["number", "places"])
def test_the_refusal_names_what_is_used_up(enabled, tmp_path, reason):
    r = enabled  # Two messages a day.
    record_limits(tmp_path)
    if reason == "number":
        assert [send(r, n, DOT_MODEL).status_code for n in range(2)] == [200, 200]
        words = "The 2 messages for today on Codex credits are used."
    else:
        r.shares.set(*CODEX, 1, None)
        r.shares.admit([CODEX], "works", run="held")
        words = "Every place on Codex credits is at work (limit 1)."
    reply = send(r, 3, DOT_MODEL, **{"x-dot-bridge-limit-wait": "0"})
    error = reply.json()["error"]
    assert reply.status_code == 400 and error["code"] == "dot_worker_limit"
    assert error["message"].startswith("Worker quota exhausted.") and error["message"].endswith(words)
