# SPDX-License-Identifier: 0BSD
# ruff: noqa: F811
"""A conversation keeps its place between two messages only as long as nobody else needs it."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from provider_harness import TOKEN
from test_codex_reserve import CODEX_MODEL, DOT_MODEL, clock, ended, h, reserve  # noqa: F401
from test_limit_wait import PATH, until
from test_pool_fallback import enabled, pause, record_limits  # noqa: F401
from test_provider_bridge import completed

from dot_bridge import limit_wait
from dot_bridge.gateway_share import CODEX, ShareLimit, Shares


class Service:
    """Turns take `seconds`. `most`: how many of each credit ran at the same time."""

    def __init__(self, r, seconds):
        self.lock, self.now, self.most, self.texts = threading.Lock(), 0, 0, []
        answer = r.h.asb.script

        def script(thread, turn, text):
            with self.lock:
                self.now += 1
                self.most = max(self.most, self.now)
                self.texts.append(text)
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
        began = time.monotonic()
        reply = send(r, n, model, **{"x-dot-bridge-limit-wait": "0"})
        assert reply.status_code == 200, (n, reply.text)
        assert time.monotonic() - began < 2
        until(lambda: not open_places(r.shares))
    assert len(r.turns) == 20 and {c for _, c in r.turns} == {"dot" if credits == "dot" else "codex"}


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
        # A reader that lost its stream is no proof that the turn is over.
        shares.end_place("r1" + subject[0], False, False)
        with pytest.raises(ShareLimit):
            shares.admit([subject], "two", run="r2" + subject[0])
        shares.admit([subject], "one", run="r3" + subject[0])
        shares.end_place("r3" + subject[0], True, True)
        shares.admit([subject], "two", run="r4" + subject[0])
        with pytest.raises(ShareLimit):
            shares.admit([subject], "one", run="r5" + subject[0])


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


def test_a_client_that_leaves_the_queue_costs_nothing(enabled):
    import httpx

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
