# SPDX-License-Identifier: 0BSD
"""A Dot usage limit pauses the clients of a gateway and does not end them."""

import argparse
import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from conftest import write_auth_json
from provider_harness import ANSWER_S, TOKEN, Harness, sse_events
from test_fix29_m4b import typed
from test_provider_bridge import EXEC_INPUT, completed, fixture, follow_up
from test_worker_plane import done, notif, tool_req

from dot_bridge import dot_limits, gateway, limit_wait, replay
from dot_bridge.asb import RPC_METHODS, _unwrap_asb_error
from dot_bridge.errors import ThreadNotFoundError, UsageLimitExceededError

PATH = "/v1/responses"
CAP = fixture("codex_turn_request.json")
START = datetime(2026, 12, 25, 12, 0, tzinfo=UTC).timestamp()
SIMPLE = {"model": "gpt-6.2-sol", "stream": True, "input": "check"}


class Service:
    """The Dot service: it serves turns, or it ends each turn at the usage limit."""

    def __init__(self, asb, clock):
        self.asb, self.clock = asb, clock
        self.limited = False
        self.message = "You've hit your limit."
        self.tools = False
        self.log = []
        asb.script, asb.on_tool = self.script, self.on_tool

    def refuse(self, thread, turn):
        info = {"string": "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"}
        return [_unwrap_asb_error(RPC_METHODS["ATTACH"], None, {"codexErrorInfo": info, "message": self.message})]

    def script(self, thread, turn, text):
        kind = "test" if str(text).startswith("Synthetic probe") else "turn"
        self.log.append((kind, self.clock(), self.limited))
        if self.limited:
            return self.refuse(thread, turn)
        if self.tools and kind == "turn":
            return [tool_req(thread, turn, f"r-{turn}", "exec", {"input": EXEC_INPUT}, ns="local__functions")]
        return self.answer(thread, turn)

    def on_tool(self, thread, turn, rid, out, ok):
        self.log.append(("tool", self.clock(), self.limited))
        return self.refuse(thread, turn) if self.limited else self.answer(thread, turn)

    @staticmethod
    def answer(thread, turn):
        return [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="DONE", itemId="m"),
            done(thread, turn),
        ]

    def count(self, kind, limited=None):
        return sum(k == kind and limited in (None, state) for k, _, state in self.log)


@pytest.fixture
def clock(monkeypatch):
    now = Mock(return_value=START)
    monkeypatch.setattr(dot_limits, "time", Mock(time=now))
    return now


class Gateway(Harness):
    tool_deadline_s = 900

    def _pool(self, pctx, bundle):
        pool = super()._pool(pctx, bundle)
        pool.max_workers = 32
        pool.tool_deadline_s = self.tool_deadline_s
        return pool


def make(tmp_path, monkeypatch, clock, **config):
    # The base has no such module. Its tests then fail on the answer, not on the import.
    try:
        from dot_bridge import limit_wait

        monkeypatch.setattr(limit_wait, "POLL_S", 0.02)
        monkeypatch.setattr(limit_wait, "SPACING_S", 0.02)
    except ImportError:
        pass
    h = Gateway(tmp_path, confirm_wait_seconds=0.2, **config)
    write_auth_json(h.home)
    h.service = Service(h.asb, clock)
    return h


def never_idle(monkeypatch):
    """No turn provably ends, so each place counts as at work for its whole time. For tests about who waits."""
    from dot_bridge.gateway_share import Shares

    monkeypatch.setattr(Shares, "_rest", staticmethod(lambda *args: None), raising=False)


@pytest.fixture
def h(tmp_path, monkeypatch, clock):
    server = make(tmp_path, monkeypatch, clock)
    try:
        yield server
    finally:
        server.stop()


def person(number):
    """The headers of one coding client."""
    raw = json.dumps(CAP["headers"]).replace("4000-8000-0000000000", f"4000-8000-0000000{number:03d}")
    return json.loads(raw)


def waits(h):
    held = getattr(h.server.state, "limit_waits", None)
    return held and held.snapshot() or {}


def held(h, *replies):
    """Until all these requests wait. An early answer fails with its text."""

    def check():
        early = [r.result() for r in replies if r.done()]
        assert not early, f"answered: {early[0].status_code} {early[0].text[-700:]}"
        return waits(h).get("waiting") == len(replies)

    until(check)


def until(check, seconds=ANSWER_S):
    end = time.monotonic() + seconds
    while not (value := check()):
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)
    return value


@contextmanager
def clients(h, count=1):
    """Threads for the clients. A failed check stops the gateway, or its held requests would keep the test open."""
    with ThreadPoolExecutor(count) as pool:
        try:
            yield pool
        except BaseException:
            h.stop()
            raise


def limit(h, message=None):
    h.service.limited = True
    if message:
        h.service.message = message


# --- acceptance ---


@pytest.mark.parametrize("missed", [0, 1], ids=["first-check", "second-check"])
def test_ten_running_workers_survive_a_limit(h, clock, missed):
    service = h.service
    service.tools = True
    bodies = [
        follow_up(CAP["body"], completed(h.post(PATH, CAP["body"], person(n)))["output"][-1], f"r{n}")
        for n in range(10)
    ]
    service.log.clear()
    limit(h)
    with clients(h, 10) as pool:
        replies = [pool.submit(h.post, PATH, body, person(n)) for n, body in enumerate(bodies)]
        held(h, *replies)
        assert service.count("test") == 0
        sent = len(service.log)
        clock.return_value = START + 599
        time.sleep(0.3)
        assert len(service.log) == sent, "a waiting client sends nothing"
        for _ in range(missed):
            clock.return_value = START + 601
            until(lambda: service.count("test", limited=True) == 1)
            time.sleep(0.3)
            clock.return_value = START + 1700
            time.sleep(0.2)
            assert waits(h)["waiting"] == 10 and service.count("test") == 1
        service.limited, service.tools = False, False
        clock.return_value = START + (1900 if missed else 601)
        results = [completed(r.result(ANSWER_S)) for r in replies]
    assert [r["output_text"] for r in results] == ["DONE"] * 10
    assert service.count("test", limited=False) == 1 and service.count("test", limited=True) == missed
    # The limit ended the turns. Each request ran once more, and no other submission exists.
    # A result that was held before its delivery goes to the turn that still waits for it.
    assert service.count("turn", limited=False) + service.count("tool", limited=False) == 10
    assert service.count("turn", limited=True) == 0
    rows = h.log(20)[10:]
    assert [r["status"] for r in rows] == [200] * 10 and len({r["req_id"] for r in rows}) == 10
    assert all(r["reason"] == "worker_limit_wait" and r["limit_wait_ms"] > 0 for r in rows)


@pytest.mark.parametrize("identity", ["keyed", "anonymous"])
@pytest.mark.parametrize("late", [False, True], ids=["turn", "submission"])
def test_one_request_is_submitted_once_after_the_wait(h, clock, identity, late):
    headers = person(1) if identity == "keyed" else {}
    limit(h)
    if late:
        h.asb.add_error = UsageLimitExceededError(
            "limit", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=429, codex_error_info="USAGE_LIMIT_EXCEEDED"
        )
    with clients(h, 1) as pool:
        reply = pool.submit(h.post, PATH, CAP["body"], headers)
        held(h, reply)
        h.service.limited, h.asb.add_error = False, None
        clock.return_value = START + 601
        response = reply.result(ANSWER_S)
    assert completed(response)["output_text"] == "DONE"
    assert h.service.count("turn", limited=False) == 1 and h.service.count("test") == 1
    if identity == "keyed":
        # The stored answer of a held stream is complete: a repeat costs no new turn.
        again = h.post(PATH, CAP["body"], headers)
        assert completed(again)["output_text"] == "DONE" and h.service.count("turn", limited=False) == 1


def test_refusal_that_is_recorded_late(h, clock, monkeypatch):
    """The turn shows its end before the finish hook of the worker records the refusal."""
    from dot_bridge.worker_plane import WorkerSession

    finish = WorkerSession._on_finish

    def late(session, driver):
        time.sleep(0.4 if h.service.limited else 0)
        finish(session, driver)

    monkeypatch.setattr(WorkerSession, "_on_finish", late)
    limit(h)
    with clients(h) as pool:
        reply = pool.submit(h.post, PATH, CAP["body"], person(1))
        held(h, reply)
        time.sleep(0.8)
        assert h.service.count("turn", limited=True) == 1 and dot_limits.health(h.home)["count"] == 1
        h.service.limited = False
        clock.return_value = START + 601
        assert completed(reply.result(ANSWER_S))["output_text"] == "DONE"


def test_ledger_keeps_both_attempts(h, clock):
    limit(h)
    with clients(h) as pool:
        reply = pool.submit(h.post, PATH, CAP["body"], person(1))
        held(h, reply)
        h.service.limited = False
        clock.return_value = START + 601
        completed(reply.result(ANSWER_S))
    h.log(1)
    rows = [
        c.kwargs for c in h.bundle.ledger.record_turn.call_args_list if c.kwargs["status"] in ("failed", "completed")
    ]
    assert [r["status"] for r in rows] == ["failed", "completed"]
    assert rows[0]["response_id"] == rows[1]["response_id"] and rows[0]["attempt_id"] != rows[1]["attempt_id"]


def test_stream_shows_signs_of_life_that_the_client_counts(h, clock, monkeypatch):
    """Comments do not reset the idle clock of the coding client. Events do."""
    monkeypatch.setattr(h.server.state.config, "sse_keepalive_seconds", 0.1)
    limit(h)
    kinds = []
    with httpx.stream(
        "POST", h.base + PATH, json=SIMPLE, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=15
    ) as response:
        assert response.status_code == 200
        for line in response.iter_lines():
            if line.startswith("event: "):
                kinds.append(line[7:])
            if len(kinds) == 5:
                h.service.limited = False
                clock.return_value = START + 601
    assert kinds[:5] == ["response.created"] + ["response.in_progress"] * 4
    assert kinds.count("response.created") == 1 and kinds[-1] == "response.completed"


@pytest.mark.parametrize("route", ["messages", "chat/completions"])
def test_other_protocols_wait_too(h, clock, monkeypatch, route):
    monkeypatch.setattr(h.server.state.config, "sse_keepalive_seconds", 0.05)
    limit(h)
    body = {
        "model": "gpt-6.2-sol",
        "stream": True,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "check"}],
    }
    with clients(h, 1) as pool:
        reply = pool.submit(h.post, "/v1/" + route, body, {"anthropic-version": "2023-06-01"})
        held(h, reply)
        time.sleep(0.4)
        h.service.limited = False
        clock.return_value = START + 601
        text = reply.result(ANSWER_S).text
    assert "DONE" in text and text.count('"message_start"') == (route == "messages")
    assert '"error"' not in text and h.service.count("turn", limited=False) == 1
    assert ('"type": "ping"' in text) if route == "messages" else ('"choices": []' in text)


# --- the end of the wait ---


def test_time_over_is_one_final_error(tmp_path, monkeypatch, clock):
    from dot_bridge import limit_wait

    monkeypatch.setattr(limit_wait, "time", Mock(wraps=time, monotonic=lambda: time.monotonic() + clock() - START))
    h = make(tmp_path, monkeypatch, clock, limit_wait_seconds=900)
    try:
        limit(h)
        with clients(h, 1) as pool:
            reply = pool.submit(h.post, PATH, CAP["body"], person(1))
            held(h, reply)
            clock.return_value = START + 899
            until(lambda: dot_limits.health(h.home).get("count") == 2)  # A replace on Windows can hide the file.
            assert h.service.count("test") == 1 and not reply.done()
            clock.return_value = START + 901
            response = reply.result(ANSWER_S)
        assert response.status_code == 200
        [failed] = [e for e in sse_events(response.text) if e["type"] == "response.failed"]
        error = failed["response"]["error"]
        assert error["code"] == error["reason"] == dot_limits.WORKER
        assert error["retry_after"] == "2026-12-25T12:34:59+00:00"
        assert "recheck" in error["message"] and error["retry_after"] in error["message"]
        [row] = h.log(1)
        assert (row["status"], row["reason"], row["error_code"]) == (400, "worker_limit_wait_over", dot_limits.WORKER)
        assert not waits(h)
    finally:
        h.stop()


@pytest.mark.parametrize("clock_text, held", [("Try again at 12:30 PM.", True), ("Try again at 2:00 PM.", False)])
def test_named_reset_decides(h, clock, clock_text, held):
    limit(h, "You've hit your limit. " + clock_text)
    with clients(h, 1) as pool:
        reply = pool.submit(h.post, PATH, CAP["body"], person(1))
        if held:
            until(lambda: waits(h).get("next_try") == "2026-12-25T12:30:00+00:00")
            h.service.limited = False
            clock.return_value = START + 1801
            assert completed(reply.result(ANSWER_S))["output_text"] == "DONE"
            return
        response = reply.result(ANSWER_S)
    assert response.status_code == 400 and response.headers["X-Should-Retry"] == "false"
    error = response.json()["error"]
    assert error["code"] == dot_limits.WORKER and error["reset_at"] == "2026-12-25T14:00:00+00:00"


@pytest.mark.parametrize("case", ["off", "buffered", "forced", "header"])
def test_refused_at_once(tmp_path, monkeypatch, clock, case):
    h = make(tmp_path, monkeypatch, clock, limit_wait_seconds=0 if case == "off" else 4500)
    try:
        limit(h)
        headers = {"x-dot-bridge-force": "1"} if case == "forced" else {}
        if case == "header":
            headers["X-Dot-Bridge-Limit-Wait"] = "0"
        response = h.post(PATH, SIMPLE | {"stream": case != "buffered"}, headers)
        assert response.status_code == 400 and response.json()["error"]["code"] == dot_limits.WORKER
        assert not waits(h)
    finally:
        h.stop()


def test_worker_with_its_own_tools_is_not_sent_again(tmp_path, monkeypatch, clock):
    """Commands of a managed worker may have run before the limit ended its turn."""
    from test_cloud_env import EnvAsb

    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    h = make(tmp_path, monkeypatch, clock, worker_environment="managed", environment_allow_writes=True)
    h.asb = EnvAsb()
    h.service = Service(h.asb, clock)
    try:
        limit(h)
        response = h.post(PATH, SIMPLE)
        failed = sse_events(response.text)[-1] if response.status_code == 200 else response.json()
        assert dot_limits.WORKER in json.dumps(failed), response.text
        assert h.service.count("turn") == 1 and not waits(h)
    finally:
        h.stop()


@pytest.mark.parametrize("identity", ["keyed", "anonymous"])
def test_limit_after_the_first_output(h, clock, identity):
    """The client has half an answer. It gets a repeatable failure, and its repeat waits."""
    headers = person(1) if identity == "keyed" else {}
    refuse = h.service.refuse

    def half(thread, turn):
        return [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="HALF", itemId="m"),
            *refuse(thread, turn),
        ]

    h.service.refuse = half
    limit(h)
    first = h.post(PATH, CAP["body"], headers).text
    assert "HALF" in first and dot_limits.WORKER not in first
    assert not any(e["type"] in ("response.completed", "response.failed") for e in sse_events(first))
    with clients(h) as pool:
        reply = pool.submit(h.post, PATH, CAP["body"], headers)
        held(h, reply)
        h.service.limited = False
        clock.return_value = START + 601
        assert completed(reply.result(ANSWER_S))["output_text"] == "DONE"
    assert h.service.count("turn", limited=True) == 1 and h.service.count("turn", limited=False) == 1


def test_tool_result_waits_longer_than_the_paused_turn(h, clock, monkeypatch):
    """A tool result is held before its delivery. The service gives up its turn. The history replaces it."""
    service = h.service
    service.tools = True
    body = follow_up(CAP["body"], completed(h.post(PATH, CAP["body"], person(1)))["output"][-1], "result")
    limit(h)
    other = h.post(PATH, SIMPLE | {"stream": False})
    assert other.status_code == 400
    with clients(h) as pool:
        reply = pool.submit(h.post, PATH, body, person(1))
        held(h, reply)
        assert service.count("tool") == 0
        [thread] = [a["thread"] for a in h.asb.added if "Synthetic" not in str(a["text"])][:1]

        def gone(tid, *args, **kwargs):
            raise ThreadNotFoundError("gone", method=RPC_METHODS["RESPOND_SERVER_REQUEST"], status_code=404)

        monkeypatch.setattr(h.asb, "respond_server_request", gone)
        h.asb.listed_turns[thread] = [{"id": h.asb.added[0]["turn"], "status": "TURN_STATUS_INTERRUPTED"}]
        service.limited = service.tools = False
        clock.return_value = START + 601
        assert completed(reply.result(ANSWER_S))["output_text"] == "DONE"
    assert service.count("turn", limited=False) == 2


def test_tool_result_waits_longer_than_the_tool_deadline(h, clock, monkeypatch):
    """The gateway gives up the call at its own deadline. The held result still reaches the model once."""
    monkeypatch.setattr(Gateway, "tool_deadline_s", 0.5)
    service = h.service
    service.tools = True
    body = follow_up(CAP["body"], completed(h.post(PATH, CAP["body"], person(1)))["output"][-1], "tool result 1")
    limit(h)
    assert h.post(PATH, SIMPLE | {"stream": False}).status_code == 400
    with clients(h) as pool:
        reply = pool.submit(h.post, PATH, body, person(1))
        held(h, reply)
        time.sleep(1.5)
        first = h.asb.added[0]
        h.asb.listed_turns[first["thread"]] = [{"id": first["turn"], "status": "TURN_STATUS_FAILED"}]
        service.limited = service.tools = False
        clock.return_value = START + 601
        assert completed(reply.result(ANSWER_S))["output_text"] == "DONE"
    sent = [str(a["text"]) for a in h.asb.added] + [text for _, _, text in h.asb.responses]
    assert sum("tool result 1" in text for text in sent) == 1


def test_repeat_of_a_held_request_joins_the_same_turn(h, clock):
    limit(h)
    with clients(h, 2) as pool:
        replies = [pool.submit(h.post, PATH, CAP["body"], person(1)) for _ in range(2)]
        held(h, *replies)
        h.service.limited = False
        clock.return_value = START + 601
        assert all("DONE" in r.result(ANSWER_S).text for r in replies)
    assert h.service.count("turn", limited=False) == 1


@pytest.mark.parametrize("pool_of_two", [False, True], ids=["one-account", "pool"])
def test_hours_in_the_queue_are_no_refusal_of_the_owner(h, clock, monkeypatch, tmp_path, pool_of_two):
    """The budget for an owner that does not answer runs only while a request holds its key, never in the queue."""
    limited, _ = pooled(h, monkeypatch, tmp_path) if pool_of_two else ({}, None)
    limited.update(dict.fromkeys(limited, True))
    h.service.limited = True
    later = Mock(wraps=time)
    monkeypatch.setattr(replay, "time", later)
    with clients(h, 2) as pool:
        first = pool.submit(h.post, PATH, CAP["body"], person(1))
        held(h, first)
        repeat = pool.submit(h.post, PATH, CAP["body"], person(1))
        held(h, first, repeat)
        until(lambda: not [*tmp_path.rglob("*.wait"), *tmp_path.rglob("*.owner*.lock")])
        later.monotonic.side_effect = lambda: time.monotonic() + 7200
        later.time.side_effect = lambda: time.time() + 7200
        limited.update(dict.fromkeys(limited, False))
        h.service.limited = False
        h.asb.added.clear()
        clock.return_value = START + 7201
        answers = [first.result(ANSWER_S), repeat.result(ANSWER_S)]
    assert all("DONE" in answer.text for answer in answers)
    # Known since 0.2.1: who joins opened its own stream before, so it gets response.created twice and completed()
    # refuses its numbers. Either of the two can be the one that asks, for both go on at the same moment.
    whole = []
    for answer in answers:
        with suppress(AssertionError):
            whole.append(completed(answer)["output_text"])
    assert "DONE" in whole
    assert len([a for a in h.asb.added if not str(a["text"]).startswith("Synthetic probe")]) == 1


def test_a_new_wait_for_the_owner_does_not_count_the_time_in_the_queue(monkeypatch, tmp_path):
    later, key = Mock(wraps=time), "a" * 64
    monkeypatch.setattr(replay, "time", later)
    for ahead in (0, 7200):
        later.monotonic.side_effect = lambda ahead=ahead: time.monotonic() + ahead
        later.time.side_effect = lambda ahead=ahead: time.time() + ahead
        with replay.owned(tmp_path, key):
            assert replay.owner_wait(tmp_path, key)[1] < 60
            assert (tmp_path / (key + ".wait")).exists()
        assert not (tmp_path / (key + ".wait")).exists()


# --- the time ---


def test_refusals_within_the_wait_do_not_move_it(tmp_path, clock):
    write_auth_json(tmp_path)
    for n in range(8):
        clock.return_value = START + n
        dot_limits.remember_worker(tmp_path, typed("limit"), turn=f"t{n}")
    state = dot_limits.health(tmp_path)
    assert state["retry_after"] == "2026-12-25T12:10:00+00:00" and state["count"] == 8
    clock.return_value = START + 601
    dot_limits.remember_worker(tmp_path, typed("limit"), turn="due")
    assert dot_limits.health(tmp_path)["retry_after"] == "2026-12-25T12:30:01+00:00"
    # A named reset within the wait is new evidence.
    clock.return_value = START + 660
    dot_limits.remember_worker(tmp_path, typed("Try again at 12:20 PM."), turn="named")
    clock.return_value = START + 670
    dot_limits.remember_worker(tmp_path, typed("limit"), turn="unnamed")
    assert dot_limits.health(tmp_path)["retry_after"] == "2026-12-25T12:20:00+00:00"


def test_waiting_requests_go_on_in_order_and_apart(h, clock, monkeypatch):
    from dot_bridge import limit_wait

    monkeypatch.setattr(limit_wait, "SPACING_S", 0.2)
    released = []
    step = limit_wait.LimitWaits._step

    def watched(waiting, homes):
        before = list(waiting._waiting)
        went = step(waiting, homes)
        released.extend((w.order, time.monotonic()) for w in before if w not in waiting._waiting)
        return went

    monkeypatch.setattr(limit_wait.LimitWaits, "_step", watched)
    limit(h)
    with clients(h, 4) as pool:
        replies = []
        for n in range(4):
            replies.append(pool.submit(h.post, PATH, SIMPLE | {"input": f"client {n}"}))
            held(h, *replies)
        h.service.limited = False
        clock.return_value = START + 601
        assert [completed(r.result(ANSWER_S))["output_text"] for r in replies] == ["DONE"] * 4
    assert [order for order, _ in released] == [0, 1, 2, 3]
    assert all(b - a >= 0.19 for (_, a), (_, b) in zip(released, released[1:], strict=False))


def test_nobody_waits_no_test_turn(h, clock):
    limit(h)
    assert h.post(PATH, SIMPLE | {"stream": False}).status_code == 400
    clock.return_value = START + 700
    time.sleep(0.3)
    assert h.service.count("test") == 0


# --- the client goes, the gateway goes ---


def test_a_client_that_goes_frees_everything(tmp_path, monkeypatch, clock):
    h = make(tmp_path, monkeypatch, clock, max_concurrent=1)
    try:
        limit(h)
        state = h.server.state
        raw = json.dumps(SIMPLE).encode()
        head = f"POST {PATH} HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {TOKEN}\r\n"
        head += "Content-Type: application/json\r\n"
        socks = []
        for n in range(3):
            sock = socket.create_connection(("127.0.0.1", h.server.server_address[1]))
            sock.sendall(head.encode() + f"Content-Length: {len(raw)}\r\n\r\n".encode() + raw)
            socks.append(sock)
            until(lambda n=n: waits(h).get("waiting") == n + 1)
        # A waiting request holds no slot, even with one slot for all.
        assert state.concurrency_sem.acquire(blocking=False)
        state.concurrency_sem.release()
        for sock in socks:
            sock.close()
        until(lambda: not waits(h), 2)
        until(lambda: not h.server._connections, 2)
        rows = h.log(3)
        assert [(r["status"], r["reason"]) for r in rows] == [(499, "worker_limit_wait")] * 3
        clock.return_value = START + 700
        time.sleep(0.2)
        assert h.service.count("test") == 0
    finally:
        h.stop()


def test_restart_of_the_gateway(h, clock):
    limit(h)
    with clients(h, 1) as pool:
        reply = pool.submit(h.post, PATH, CAP["body"], person(1))
        held(h, reply)
        began = time.monotonic()
        h.stop()
        try:
            assert "response.completed" not in reply.result(ANSWER_S).text
        except httpx.HTTPError:
            pass  # A reset is as good as an early end of the stream.
        assert time.monotonic() - began < 5
        h.start()
        # The client repeats the request by itself.
        reply = pool.submit(h.post, PATH, CAP["body"], person(1))
        held(h, reply)
        h.service.limited = False
        clock.return_value = START + 601
        assert completed(reply.result(ANSWER_S))["output_text"] == "DONE"
    assert h.service.count("turn", limited=False) == 1


# --- pools ---


def pooled(h, monkeypatch, tmp_path):
    """Two accounts behind one gateway. Both use the scripted service, each with its own state."""
    from dot_bridge import http_server
    from dot_bridge.pool import Member, PoolConfig
    from dot_bridge.profiles import ProfileContext

    h.stop()
    members, bundles = [], {}
    limited = {}
    for name in ("a", "b"):
        home = tmp_path / name
        write_auth_json(home, account_id="acct-" + name, user_id="user-" + name)
        ctx = ProfileContext(
            name=name, codex_home=home, source="test", email=None, locked_codex_home=home, allow_cross_profile=False
        )
        bundle = Mock()
        bundle.backend.auth.read.return_value.account_id = "acct-" + name
        bundle.backend.get_wham_models = h.bundle.backend.get_wham_models
        bundles[home] = bundle
        members.append(Member(ctx, http_server.hash_token("acct-" + name)))
        limited[name] = False
    h.dispatcher._get_clients.side_effect = lambda ctx=None: bundles.get(getattr(ctx, "codex_home", None), h.bundle)
    cfg = PoolConfig(
        "fixture", "rev", tuple(members), frozenset([h.config["principals"][0].principal_id]), False, tmp_path / "pool"
    )
    monkeypatch.setattr(http_server, "load_dot_pool", lambda *_: cfg)
    h.config["dot_pool"] = "fixture"
    owners = {}
    build = h._pool

    def factory(ctx, bundle):
        pool = build(ctx, bundle)
        acquire = pool.acquire

        def named(*args, **kwargs):
            session = acquire(*args, **kwargs)
            owners[session.thread_id] = ctx.name
            return session

        pool.acquire = named
        return pool

    h.config["worker_pool_factory"] = factory
    served = []

    def script(thread, turn, text):
        name = owners[thread]
        kind = "test" if str(text).startswith("Synthetic probe") else "turn"
        served.append((name, kind, limited[name]))
        return h.service.refuse(thread, turn) if limited[name] else h.service.answer(thread, turn)

    h.asb.script = script
    h.start()
    return limited, served


def test_pool_uses_the_other_account_before_anybody_waits(h, clock, monkeypatch, tmp_path):
    limited, served = pooled(h, monkeypatch, tmp_path)
    limited["a"] = True
    replies = [h.post(PATH, CAP["body"], person(n)) for n in range(4)]
    assert [completed(r)["output_text"] for r in replies] == ["DONE"] * 4
    assert not [s for s in served if s[1] == "test"] and sum(s == ("b", "turn", False) for s in served) == 4
    assert sum(s[0] == "a" for s in served) <= 1


def test_pool_waits_only_when_all_accounts_are_limited(h, clock, monkeypatch, tmp_path):
    limited, served = pooled(h, monkeypatch, tmp_path)
    limited.update(a=True, b=True)
    with clients(h, 3) as pool:
        replies = [pool.submit(h.post, PATH, CAP["body"], person(n)) for n in range(3)]
        held(h, *replies)
        time.sleep(0.3)
        assert waits(h)["waiting"] == 3
        served.clear()
        limited["b"] = False
        clock.return_value = START + 620
        assert [completed(r.result(ANSWER_S))["output_text"] for r in replies] == ["DONE"] * 3
    assert [s for s in served if s[1] == "turn"] == [("b", "turn", False)] * 3
    assert len([s for s in served if s[1] == "test"]) <= 2


def test_signed_out_pool_member_does_not_end_the_wait_of_the_others(h, clock, monkeypatch, tmp_path):
    from dot_bridge.errors import AuthError
    from dot_bridge.pool import DotPool

    limited, served = pooled(h, monkeypatch, tmp_path)
    limited["b"] = True
    (tmp_path / "a" / "auth.json").unlink()
    signed_out = h.dispatcher._get_clients(Mock(codex_home=tmp_path / "a"))
    signed_out.backend.list_dots.side_effect = AuthError("signed out")
    dispatch, calls = DotPool.dispatch, []
    monkeypatch.setattr(DotPool, "dispatch", lambda *a, **k: calls.append(1) or dispatch(*a, **k))
    build = h.config["worker_pool_factory"]

    def factory(ctx, bundle):
        workers = build(ctx, bundle)
        if ctx.name == "a":
            workers.acquire = Mock(side_effect=AuthError("signed out"))
        return workers

    h.config["worker_pool_factory"] = factory
    h.start()
    # The pool learns from this answer that the first member is signed out.
    assert h.post(PATH, CAP["body"], person(1)).status_code == 401
    with clients(h) as pool:
        reply = pool.submit(h.post, PATH, CAP["body"], person(2))
        held(h, reply)
        # The signed-out member is no reason to try the request again.
        time.sleep(1)
        assert len(calls) == 2 and waits(h)["waiting"] == 1
        limited["b"] = False
        clock.return_value = START + 620
        assert completed(reply.result(ANSWER_S))["output_text"] == "DONE"
    assert len(calls) == 3
    assert [s for s in served if s[1] == "turn"][-1] == ("b", "turn", False) and {s[0] for s in served} == {"b"}


def test_a_member_without_a_login_never_ends_a_wait(tmp_path, clock):
    """It has no evidence of a limit. That does not make it an account that serves."""
    from types import SimpleNamespace

    from dot_bridge import limit_wait

    write_auth_json(tmp_path / "b")
    dot_limits.remember_worker(tmp_path / "b", typed("limit"), turn="t")
    contexts = [SimpleNamespace(codex_home=tmp_path / name) for name in ("a", "b")]
    held = limit_wait.LimitWaits(4500, lambda ctx: dot_limits.remember_success(ctx.codex_home, None))
    wait = limit_wait.Wait(contexts, 4500)
    assert held.accepts(wait)
    wait.order = 0
    held._waiting.append(wait)
    assert not held._step(wait.homes) and not wait.go.is_set() and held._next == "2026-12-25T12:10:00+00:00"
    clock.return_value = START + 601
    assert held._step(wait.homes) and wait.go.is_set()


@pytest.mark.parametrize("names", ["ab", "a"], ids=["all", "one"])
def test_pool_member_that_is_limited_during_the_choice(h, clock, monkeypatch, tmp_path, names):
    from dot_bridge.pool import DotPool, PoolError

    _, served = pooled(h, monkeypatch, tmp_path)
    for name in names:
        dot_limits.remember_worker(tmp_path / name, typed("limit"), turn="earlier")
    dispatch, calls = DotPool.dispatch, []

    def crossed(*args, **kwargs):
        calls.append(1)
        if len(calls) <= 2:
            raise PoolError()
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(DotPool, "dispatch", crossed)
    with clients(h) as pool:
        reply = pool.submit(h.post, PATH, CAP["body"], person(1))
        if names == "ab":
            held(h, reply)
            clock.return_value = START + 620
        # With a free member the request goes on at once.
        assert completed(reply.result(ANSWER_S))["output_text"] == "DONE"
    assert len(calls) == 3 and sum(kind == "turn" for _, kind, _ in served) == 1


# --- status and settings ---


def test_status_shows_who_waits(h, clock):
    limit(h)
    with clients(h, 1) as pool:
        reply = pool.submit(h.post, PATH, SIMPLE)
        until(lambda: waits(h).get("next_try"))
        assert waits(h) == dict(
            waiting=1, since="2026-12-25T12:00:00+00:00", next_try="2026-12-25T12:10:00+00:00", reasons={"limit": 1}
        )
        h.service.limited = False
        clock.return_value = START + 601
        reply.result(ANSWER_S)
    assert not waits(h)


def test_status_reads_it_from_the_running_gateway(tmp_path, monkeypatch, clock):
    instance = "a" * 32
    h = make(tmp_path, monkeypatch, clock, instance=instance)
    try:
        limit(h)
        with clients(h) as pool:
            reply = pool.submit(h.post, PATH, SIMPLE)
            held(h, reply)
            proof = gateway._probe(h.server.server_address[1], TOKEN, instance)
            assert proof["limit_wait"]["waiting"] == 1 and proof["limit_wait"]["since"] == "2026-12-25T12:00:00+00:00"
            h.service.limited = False
            clock.return_value = START + 601
            reply.result(ANSWER_S)
        assert "limit_wait" not in gateway._probe(h.server.server_address[1], TOKEN, instance)
    finally:
        h.stop()


def test_setting_reaches_the_managed_gateway(tmp_path):
    settings, _ = gateway.gateway_settings("worker", 18999, environ={}, limit_wait_s=0)
    argv = gateway.serve_argv(settings, tmp_path)
    assert argv[argv.index("--limit-wait") + 1] == "0.0"
    default, _ = gateway.gateway_settings("worker", 18999, environ={})
    assert "--limit-wait" not in gateway.serve_argv(default, tmp_path)
    parser = argparse.ArgumentParser()
    gateway.add_limit_wait_argument(parser, default=gateway.DEFAULT_LIMIT_WAIT)
    assert parser.parse_args([]).limit_wait == gateway.DEFAULT_LIMIT_WAIT
    for bad in ("-1", "nan", "1e9"):
        with pytest.raises(SystemExit):
            parser.parse_args(["--limit-wait", bad])


def test_limit_probe_verifies_configured_member_before_dispatch(h, clock, monkeypatch, tmp_path):
    from dot_bridge import limit_wait
    from dot_bridge.profiles import Member

    pooled(h, monkeypatch, tmp_path)
    member = h.server.state.dot_pool.config.members[0]
    events = []
    verify = Member.verify_account

    def checked(self, identity):
        verify(self, identity)
        events.append(self)

    monkeypatch.setattr(Member, "verify_account", checked)
    monkeypatch.setattr(limit_wait, "probe", lambda *_: events.append("probe") or "completed")
    h.server.state.limit_waits._probe(member.profile)
    assert events == [member, "probe"]


@pytest.mark.parametrize("jump", [-86400, 86400])
def test_limit_wait_budget_survives_wall_clock_change(clock, monkeypatch, jump):
    from dot_bridge import limit_wait

    elapsed = Mock(return_value=10)
    monkeypatch.setattr(limit_wait, "time", Mock(monotonic=elapsed))
    wait = limit_wait.Wait([], 120)
    clock.return_value += jump
    elapsed.return_value += 119
    assert not wait.over()
    elapsed.return_value += 1
    assert wait.over()
    assert "2 min" in limit_wait.over_text(wait, "limit")


def test_due_check_skips_a_member_that_recovered_before_dispatch(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import limit_wait, worker_plane

    monkeypatch.setattr(worker_plane, "probe_worker", lambda *args, **kwargs: pytest.fail("unneeded turn"))
    assert limit_wait.probe(SimpleNamespace(home=tmp_path), "model") == "skipped"


@pytest.mark.parametrize("admission", [True, False])
def test_policy_refusal_keeps_the_pool_member_and_never_waits(h, clock, monkeypatch, tmp_path, admission):
    limited, served = pooled(h, monkeypatch, tmp_path)
    error = {"code": "cyber_policy", "message": "service reason"}
    calls = []
    if admission:

        def refuse(*args, **kw):
            calls.append(1)
            raise _unwrap_asb_error(RPC_METHODS["ADD_USER_MESSAGE"], 429, error)

        h.asb.add_user_message = refuse
    else:

        def refuse(thread, turn):
            calls.append(1)
            return [notif("error", threadId=thread, turnId=turn, error=error, willRetry=False)]

        h.service.refuse = refuse
        limited.update(a=True, b=True)
    for _ in range(2):
        reply = h.post(PATH, SIMPLE, {"idempotency-key": "refused", "thread-id": "same"})
        assert reply.status_code == 400 and reply.json()["error"]["code"] == "cyber_policy", reply.text

    def recorded():
        return sum(
            call.kwargs.get("error_code") == "cyber_policy"
            for member in h.server.state.dot_pool.config.members
            for call in h.dispatcher._get_clients(member.profile).ledger.record_turn.call_args_list
        )

    end = time.monotonic() + 5
    while not recorded() and time.monotonic() < end:  # The ledger is written after the answer went out.
        time.sleep(0.01)
    time.sleep(0.1)
    assert recorded() == 1

    assert calls == [1] and len(served) <= 1
    assert not waits(h).get("waiting")


@pytest.mark.parametrize("admission", [True, False])
def test_refused_limit_probe_is_counted_once(h, monkeypatch, admission):
    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.errors import PolicyRefusal

    h.bundle.ledger = AnalyticsLedger(h.home)
    monkeypatch.setattr(dot_limits, "member_evidence", lambda *_: {"probe_due": True})
    calls = []
    submit = h.asb.add_user_message

    def service(*args, **kwargs):
        calls.append(1)
        if admission:
            raise PolicyRefusal()
        return submit(*args, **kwargs)

    h.asb.add_user_message = service
    h.asb.script = lambda t, u, _: [
        notif("error", threadId=t, turnId=u, error={"code": "cyber_policy"}, willRetry=False)
    ]
    h.server.state.limit_waits._probe(h.dispatcher.profile_ctx)
    assert calls == [1]
    assert dot_limits.snapshot(h.home, now=time.time())["policy_refusals"]["count"] == 1


def test_open_chat_stream_uses_public_quota_code_for_pool_refusal(h):
    from types import SimpleNamespace
    from dot_bridge.affinity import PoolError
    from dot_bridge.http_server import _Route, _status_for

    handler = object.__new__(h.server.RequestHandlerClass)
    handler._route = _Route.OTHER
    handler._limit = SimpleNamespace(homes=[])
    handler._write_sse = Mock()
    exc = PoolError("pool_limited", status_code=429)
    handler._write_held_error(exc)
    error = json.loads(handler._write_sse.call_args.args[0])["error"]
    assert error["code"] == dot_limits.WORKER and "no reset time" in error["message"]
    assert _status_for(exc) == 400


@pytest.mark.parametrize("route", ["responses", "chat/completions", "messages"])
def test_empty_quota_names_the_reset_on_every_wire(h, route):
    limit(h, "You've hit your limit. Try again at 2:00 PM.")
    body = {"model": SIMPLE["model"]}
    if route == "responses":
        body["input"] = "check"
    else:
        body.update(messages=[{"role": "user", "content": "check"}], max_tokens=64)
    reply = h.post("/v1/" + route, body, {"anthropic-version": "2023-06-01"})
    error = reply.json()["error"]
    assert error["code"] == "dot_worker_limit"
    assert error["reset_in_s"] == 7200
    assert error["message"] == (
        "Worker quota exhausted. Service reset at 2026-12-25 14:00 UTC (2 h remaining). "
        "For a Dot worker, force one try with x-dot-bridge-force: 1 or ask the gateway operator about pooling."
    )


@pytest.mark.parametrize("stream", [False, True])
def test_empty_pool_member_moves_even_with_wait_disabled(h, clock, monkeypatch, tmp_path, stream):
    limited, served = pooled(h, monkeypatch, tmp_path)
    limited["a"] = True
    response = h.post(PATH, SIMPLE | {"stream": stream}, {"X-Dot-Bridge-Limit-Wait": "0", "idempotency-key": "same"})
    assert response.status_code == 200 and "DONE" in response.text
    assert served == [("a", "turn", True), ("b", "turn", False)]


@pytest.mark.parametrize("route", ["responses", "chat/completions", "messages"])
def test_partial_quota_closes_without_protocol_terminal(h, route):
    """The client then asks again and can get another account. Only the row names the limit."""
    refusal = h.service.refuse
    h.service.refuse = lambda thread, turn: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="partial", itemId="m"),
        *refusal(thread, turn),
    ]
    limit(h)
    response = h.post(
        "/v1/" + route,
        {
            "model": SIMPLE["model"],
            "stream": True,
            "input" if route == "responses" else "messages": [{"role": "user", "content": "check"}],
            "max_tokens": 64,
        },
        {"anthropic-version": "2023-06-01"},
    )
    assert response.status_code == 200 and "partial" in response.text
    ends = ("dot_worker_limit", "message_stop", "[DONE]", "response.completed", "response.failed", "event: error")
    assert not any(end in response.text for end in ends)
    end = time.monotonic() + 5
    while not (row := [r for r in map(json.loads, h.log_path.open(encoding="utf8")) if r["path"] == "/v1/" + route]):
        assert time.monotonic() < end
        time.sleep(0.02)
    assert (row[-1]["error_code"], row[-1]["outcome"]) == ("dot_worker_limit", "failed")


def test_pool_learns_scoped_service_model_refusal_then_uses_other_member(h, clock, monkeypatch, tmp_path):
    from dot_bridge import model_health

    pooled(h, monkeypatch, tmp_path)
    h.asb.list_items = lambda *args, **kwargs: {"data": {"values": []}}
    seen = []

    def script(thread, turn, text):
        seen.append(h.asb.added[-1]["model"])
        if len(seen) == 1:
            error = {"code": "model_unavailable", "message": "refused"}
            return [
                notif(
                    "turnCompleted", threadId=thread, turn={"id": turn, "status": "TURN_STATUS_FAILED", "error": error}
                )
            ]
        return h.service.answer(thread, turn)

    h.asb.script = script
    reply = h.post(PATH, SIMPLE | {"stream": False}, {"idempotency-key": "model-refusal"})
    assert reply.status_code == 200 and "DONE" in reply.text, reply.text
    assert seen == [SIMPLE["model"]] * 2
    assert model_health.observations(tmp_path / "a")[SIMPLE["model"]]["status"] == "refused"
    assert SIMPLE["model"] not in model_health.refused_models(tmp_path / "b")


def test_substitute_and_effort_survive_keyed_pool_replay(h, monkeypatch, tmp_path):
    from dot_bridge import model_health
    from dot_bridge.profiles import ModelRoute

    _, served = pooled(h, monkeypatch, tmp_path)
    original, other = SIMPLE["model"], "gpt-6.3-astra"
    h.server.state.dot_pool.config.model_routes[original] = ModelRoute("b", other, "low")
    for name in ("a", "b"):
        home = tmp_path / name
        model_health.observe(home, dot_limits.scope(home), original, accepted=False)
    count = h.post(
        "/v1/messages/count_tokens",
        {"model": original, "messages": [{"role": "user", "content": "check"}]},
        {"anthropic-version": "2023-06-01"},
    )
    assert count.status_code == 200 and count.json()["input_tokens"] > 0 and not served
    body = SIMPLE | {"stream": False}
    for _ in range(2):
        reply = h.post(PATH, body, {"idempotency-key": "substitute"})
        assert reply.status_code == 200 and reply.json()["model"] == other
    assert served == [("b", "turn", False)]
    assert [(r["model"], r["effort"]) for r in h.asb.added] == [(other, "low")]


def test_unnamed_gateway_request_skips_refused_default(tmp_path):
    from dot_bridge import model_health

    h = Harness(tmp_path, default_model=SIMPLE["model"])
    try:
        write_auth_json(h.home)
        model_health.observe(h.home, dot_limits.scope(h.home), SIMPLE["model"], accepted=False)
        reply = h.post(PATH, {"input": "check"})
        assert all(row["model"] != SIMPLE["model"] for row in h.asb.added)
        assert reply.status_code == 200 or reply.json()["error"]["code"] == "model_unavailable"
    finally:
        h.stop()


@pytest.mark.parametrize("route", ["responses", "messages", "chat/completions"])
def test_pool_can_move_after_a_heartbeat_before_content(h, clock, monkeypatch, tmp_path, route):
    limited, served = pooled(h, monkeypatch, tmp_path)
    limited["a"] = True
    refuse = h.service.refuse
    h.service.refuse = lambda *_: []
    monkeypatch.setattr(h.server.state.config, "sse_keepalive_seconds", 0.05)
    headers = {"Authorization": f"Bearer {TOKEN}", "anthropic-version": "2023-06-01", "X-Dot-Bridge-Limit-Wait": "0"}
    body = dict(SIMPLE)
    if route != "responses":
        body.update(messages=[{"role": "user", "content": body.pop("input")}], max_tokens=64)
    with httpx.stream("POST", h.base + "/v1/" + route, json=body, headers=headers, timeout=10) as response:
        assert response.status_code == 200
        (current,) = h.asb.added
        (error,) = refuse(current["thread"], current["turn"])
        h.asb.feed(current["thread"]).put(error)
        frames = list(response.iter_lines())
    assert served == [("a", "turn", True), ("b", "turn", False)]
    assert any("DONE" in line for line in frames) and not any(
        "dot_worker_limit" in line or "HTTP/1." in line for line in frames
    )
    if route == "responses":
        assert frames.count("event: response.created") == frames.count("event: response.completed") == 1
    if route == "messages":
        assert frames.count("event: message_start") == frames.count("event: message_stop") == 1


def test_same_pool_request_after_partial_answer_can_finish_on_next_member(h, clock, monkeypatch, tmp_path):
    limited, served = pooled(h, monkeypatch, tmp_path)
    limited["a"] = True
    refuse = h.service.refuse
    h.service.refuse = lambda thread, turn: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="partial", itemId="m"),
        *refuse(thread, turn),
    ]
    headers = person(1) | {"idempotency-key": "partial", "X-Dot-Bridge-Limit-Wait": "0"}
    partial = h.post(PATH, SIMPLE, headers)
    assert (
        "partial" in partial.text and "response.failed" not in partial.text and "dot_worker_limit" not in partial.text
    )
    assert served == [("a", "turn", True)]
    retried = h.post(PATH, SIMPLE, headers)
    assert retried.status_code == 200 and completed(retried)["output_text"] == "DONE", retried.text
    assert served == [("a", "turn", True), ("b", "turn", False)]


def test_released_request_expires_while_the_producer_slot_is_busy(tmp_path, monkeypatch, clock):
    h = make(tmp_path, monkeypatch, clock, max_concurrent=1)
    try:
        limit(h)
        with clients(h) as pool:
            reply = pool.submit(h.post, PATH, CAP["body"], person(1))
            held(h, reply)
            state = h.server.state
            assert state.concurrency_sem.acquire(timeout=1)
            try:
                [wait] = state.limit_waits._waiting
                h.service.limited = False
                clock.return_value = START + 601
                assert wait.go.wait(5)
                wait.end = time.monotonic()
                response = reply.result(2)
            finally:
                state.concurrency_sem.release()
        assert [e["type"] for e in sse_events(response.text)][-1] == "response.failed"
        assert h.service.count("turn", limited=False) == 0
    finally:
        h.stop()


def test_pending_probe_cannot_release_a_held_request(tmp_path, monkeypatch):
    import threading
    from types import SimpleNamespace

    from dot_bridge import limit_wait

    due = dict(state="refused", probe_due=True, retry_after="2026-12-25T12:10:00+00:00")
    monkeypatch.setattr(dot_limits, "member_evidence", lambda home: due)
    context = SimpleNamespace(codex_home=tmp_path)
    finish = threading.Event()
    waits = limit_wait.LimitWaits(60, lambda ctx: finish.wait())
    request = limit_wait.Wait([context], 60)
    waits._waiting.append(request)
    # Pool selection has started the same probe that the waiting queue observes.
    assert not waits.test(context, 0)
    try:
        assert not waits._step(request.homes)
        assert not request.go.is_set()
    finally:
        finish.set()
        assert waits.test(context, 5)
    assert waits._step(request.homes)
    assert request.go.is_set()


def test_an_account_that_opens_between_two_looks_is_untried(monkeypatch, tmp_path):
    """The request had tried it before. The account then reached its limit and opened again, and nobody saw the limit."""
    home = tmp_path / "a"
    state = dict(state="served", retry_after=None)
    monkeypatch.setattr(dot_limits, "member_evidence", lambda _: dict(state))
    waits = limit_wait.LimitWaits(100, lambda ctx: state.update(state="served", probe_due=False, retry_after=None))
    context = SimpleNamespace(codex_home=home)
    wait = limit_wait.Wait([context], 100)
    monkeypatch.setattr(waits, "_run", lambda: None)
    waits.join(wait)
    assert waits._step(wait.homes) and wait.go.is_set()
    waits.join(wait)
    assert not waits._step(wait.homes)  # It serves, but it refused this request. Not again at once.
    state.update(state="refused", probe_due=True, retry_after="2026-12-29T03:00:00+00:00")
    assert waits._step(wait.homes) and wait.go.is_set()


@pytest.mark.parametrize("clock_adjustment", [0, -3600, 3600])
def test_share_status_advances_to_the_next_poll_after_the_first_check(tmp_path, clock, monkeypatch, clock_adjustment):
    from dot_bridge import limit_wait

    timer = Mock()
    timer.monotonic.return_value = 10.0
    monkeypatch.setattr(limit_wait, "time", timer)
    clock.return_value = START
    manager = limit_wait.LimitWaits(60, None)
    wait = limit_wait.Wait([Mock(codex_home=tmp_path)], 60)
    wait.not_before = 10.2
    manager._waiting.append(wait)
    timer.monotonic.return_value = 15.0
    clock.return_value = START + 5 + clock_adjustment
    snapshots = []

    def sleeping(seconds):
        snapshots.append((seconds, manager.snapshot()))
        manager.close()

    monkeypatch.setattr(manager._wake, "wait", sleeping)  # A freed place ends this pause early.
    manager._run()
    [(seconds, status)] = snapshots
    assert datetime.fromisoformat(status["next_try"]).timestamp() == START + 5 + clock_adjustment + seconds


def test_full_client_cannot_monopolize_share_rechecks(monkeypatch):
    from dot_bridge import http_server

    now = 100.0
    monkeypatch.setattr(limit_wait, "time", SimpleNamespace(monotonic=lambda: now))
    waits = limit_wait.LimitWaits(600, None)
    waits._thread = object()  # Drive one real scheduler step per simulated second.
    busy = []
    for _ in range(12):
        waiter = limit_wait.Wait((), 600)
        waiter.reason = "client_full"
        busy.append(waiter)
        waits.join(waiter)
        now += 0.01
    available = limit_wait.Wait((), 600)
    available.reason = "client_full"
    waits.join(available)
    for _ in range(60):
        assert waits._step({})
        if available.go.is_set():
            return
        released = next(w for w in busy if w.go.is_set())
        released.not_before = now + http_server.SHARE_WAIT_S
        waits.join(released)
        now += limit_wait.SPACING_S
    pytest.fail("One client's full share used every recheck after the other client's share opened")


def test_held_machine_stream_announces_the_known_reset(h, clock, monkeypatch):
    from threading import Event

    announced, updated = Event(), Event()
    script = h.asb.script

    def probe(thread, turn, text):
        if str(text).startswith("Synthetic probe"):
            assert updated.wait(10)
        return script(thread, turn, text)

    monkeypatch.setattr(h.asb, "script", probe)
    handler = h.server.RequestHandlerClass
    write = handler._write_frame

    def frame(self, raw, *args, **kwargs):
        write(self, raw, *args, **kwargs)
        if raw.startswith(b": dot-bridge limit "):
            if announced.is_set():
                updated.set()
            announced.set()

    monkeypatch.setattr(handler, "_write_frame", frame)
    limit(h, "You've hit your limit. Try again at 12:30 PM.")
    with clients(h, 1) as pool:
        reply = pool.submit(h.post, PATH, CAP["body"], {**person(1), "x-dot-bridge-limit-wait": "1"})
        held(h, reply)
        assert announced.wait(5)
        h.service.limited = False
        clock.return_value = START + 1801
        body = reply.result(ANSWER_S).text
    prefix = ": dot-bridge limit "
    first, recheck = [json.loads(line[len(prefix) :]) for line in body.splitlines() if line.startswith(prefix)]
    assert first["code"] == recheck["code"] == "dot_worker_limit"
    assert first["retry_at"] == first["reset_at"] == recheck["reset_at"] == "2026-12-25T12:30:00+00:00"
    assert (first["reset_in_s"], recheck["reset_in_s"]) == (1800, 0)
    assert datetime.fromisoformat(recheck["retry_at"]).timestamp() == clock() + dot_limits.PROBE_SECONDS
    assert recheck["retry_in_s"] == dot_limits.PROBE_SECONDS
    assert sse_events(body)[-1]["type"] == "response.completed"


def test_held_error_keeps_a_service_reset_when_local_evidence_has_none(h, monkeypatch):
    from dot_bridge.http_server import _Route

    handler = object.__new__(h.server.RequestHandlerClass)
    handler._route = _Route.OTHER
    handler._limit = SimpleNamespace(homes=[h.home])
    handler._held_writer = None
    handler._write_sse = Mock()
    monkeypatch.setattr(dot_limits, "member_evidence", lambda home: {"state": "unknown", "reset_at": None})
    refusal = dot_limits.refusal({"reset_at": "2026-12-25T14:00:00+00:00", "retry_after": "2026-12-25T13:00:00+00:00"})
    handler._write_held_error(refusal)
    error = json.loads(handler._write_sse.call_args.args[0])["error"]
    assert error["reset_in_s"] == 7200 and error["retry_in_s"] == 3600


def test_a_slow_due_probe_does_not_hold_an_open_member(tmp_path, monkeypatch):
    import threading

    a, b = [SimpleNamespace(codex_home=tmp_path / name) for name in "ab"]
    due = dict(state="refused", probe_due=True, retry_after="2026-12-25T12:10:00+00:00")
    monkeypatch.setattr(
        dot_limits, "member_evidence", lambda home: due if home == a.codex_home else dict(state="served")
    )
    entered, finish = threading.Event(), threading.Event()

    def probe(ctx):
        entered.set()
        finish.wait(30)

    manager = limit_wait.LimitWaits(90, probe)
    wait = limit_wait.Wait([a, b], 90)
    manager._waiting.append(wait)
    with ThreadPoolExecutor(1) as thread:
        result = thread.submit(manager._step, wait.homes)
        try:
            assert entered.wait(10)
            assert wait.go.wait(10), "an open member waited for another member's probe"
        finally:
            finish.set()
        assert result.result(ANSWER_S)


def test_dot_wait_notice_follows_the_earliest_of_four_members(h, monkeypatch, clock, tmp_path):

    contexts = [SimpleNamespace(codex_home=tmp_path / name) for name in "abcd"]
    offsets = [4 * 3600, 3 * 3600, 2 * 3600, 5 * 3600]

    def state(home):
        delay = offsets["abcd".index(home.name)]
        return dict(state="refused", probe_due=False, retry_after=dot_limits._stamp(START + delay))

    monkeypatch.setattr(dot_limits, "member_evidence", state)
    manager = h.server.state.limit_waits
    wait = limit_wait.Wait(contexts, 36000)
    manager._waiting.append(wait)
    manager._step(wait.homes)
    assert wait.retry_at == dot_limits._stamp(START + 2 * 3600)
    offsets[2] = 6 * 3600
    manager._step(wait.homes)
    assert wait.retry_at == dot_limits._stamp(START + 3 * 3600)

    sent = []
    handler = object.__new__(h.server.RequestHandlerClass)
    handler._limit = wait
    handler._write_frame = sent.append
    handler._wait_notice(dot_limits.refusal(state(contexts[3].codex_home)))
    assert json.loads(sent[-1].split(b" ", 3)[3])["retry_at"] == wait.retry_at


def test_open_window_reports_the_next_queue_release(clock, monkeypatch, tmp_path):
    from dot_bridge import codex_limits

    homes = [tmp_path / name for name in "abcd"]
    manager = limit_wait.LimitWaits(4500, None)
    later = dot_limits._stamp(START + 5 * 3600)
    calls = []

    def evidence(home):
        calls.append(home)
        return dict(state="unknown") if home == homes[0] else dict(state="refused", retry_after=later)

    monkeypatch.setattr(codex_limits, "member_evidence", evidence)
    monkeypatch.setattr(limit_wait, "time", SimpleNamespace(monotonic=lambda: 100))
    waits = [limit_wait.Wait((), 4500) for _ in range(4)]
    for wait in waits:
        wait.codex_homes = lambda: homes
        wait.retry_at = later
    manager._waiting = waits.copy()
    assert manager._step({})
    manager._poll_at = 100 + limit_wait.SPACING_S
    assert waits[0].go.is_set() and not any(w.go.is_set() for w in waits[1:])
    assert sorted(calls) == homes
    assert manager.snapshot()["next_try"] == dot_limits._stamp(START + limit_wait.SPACING_S)


def test_ready_member_does_not_launch_a_probe_for_every_due_member(tmp_path, monkeypatch):
    from threading import Event

    homes = [SimpleNamespace(codex_home=tmp_path / name) for name in "abcd"]
    finish = Event()
    due = dict(state="refused", probe_due=True, retry_after="2026-12-25T12:10:00+00:00")
    monkeypatch.setattr(dot_limits, "member_evidence", lambda home: dict(state="served") if home.name == "d" else due)
    manager = limit_wait.LimitWaits(60, lambda ctx: finish.wait(8))
    request = limit_wait.Wait(homes, 60)
    manager._waiting.append(request)
    try:
        assert manager._step(request.homes) and request.go.is_set()
        assert len(manager._testing) == 1
    finally:
        finish.set()
        for ctx in homes[:3]:
            if ctx.codex_home in manager._testing:
                assert manager.test(ctx, 5)


def test_scheduler_sleeps_only_until_the_first_due_window(tmp_path, clock, monkeypatch):
    manager = limit_wait.LimitWaits(60, None)
    context = SimpleNamespace(codex_home=tmp_path)
    wait = limit_wait.Wait([context], 60)
    manager._waiting.append(wait)
    due = dot_limits._stamp(clock() + 0.25)
    monkeypatch.setattr(dot_limits, "member_evidence", lambda home: dict(state="refused", retry_after=due))
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        manager.close()

    monkeypatch.setattr(limit_wait, "time", SimpleNamespace(monotonic=lambda: 100))
    monkeypatch.setattr(manager._wake, "wait", sleep)  # A freed place ends this pause early.
    manager._run()
    assert sleeps == [0.25]
