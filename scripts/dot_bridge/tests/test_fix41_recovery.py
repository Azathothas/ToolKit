# SPDX-License-Identifier: 0BSD
"""A dropped stream must not lose a finished answer (issue 175). Every service here is a stand-in."""

import json
import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from conftest import write_auth_json
from provider_harness import sse_events
from test_fix22_g4 import RESPONSES, rows
from test_fix22_g4 import h as h
from test_provider_bridge import codex_turn_script, completed, fixture, follow_up
from test_worker_plane import SRC_A, FakeAsb, FakeBackend, done, make_pool, notif

from dot_bridge import asb as asb_mod
from dot_bridge import replay, worker_plane
from dot_bridge.asb import RPC_METHODS, AsbClient, AsbTurnDriver
from dot_bridge.auth import AuthManager
from dot_bridge.errors import AsbRpcError, BridgeError, UsageLimitExceededError
from dot_bridge.worker_plane import WorkerUnavailable, short_hash

THREAD, TURN = "thread", "turn-1"
FINAL = {"string2": "MESSAGE_PHASE_STRING2_FINAL_ANSWER"}
ANSWER = "The whole answer."


def unknown(method="LIST_TURNS", **fields):
    return AsbRpcError("ASB read failed.", method=RPC_METHODS[method], rpc_code=2, status_code=500, **fields)


def message(text, phase=None):
    return {"agentMessage": {"text": text, **({"phase": phase} if phase else {})}}


class Service(FakeAsb):
    """The scripted worker service plus the two reads that recovery may use besides ListTurns."""

    def __init__(self):
        super().__init__()
        self.reads = []
        self.turns_error = self.state_error = self.items_error = self.attach_error = None
        self.state = {}
        self.items = []

    def list_turns(self, tid, **kw):
        self.reads.append("ListTurns")
        if self.turns_error:
            raise self.turns_error
        return super().list_turns(tid, **kw)

    def get_thread_execution_state(self, tid):
        self.reads.append("GetThreadExecutionState")
        if self.state_error:
            raise self.state_error
        return {"state": self.state}

    def list_items(self, tid, *, turn_id=None, limit=100, cursor=None):
        self.reads.append("ListItems")
        if self.items_error:
            raise self.items_error
        return {"data": {"values": self.items}}

    def attach(self, tid, **kw):
        if self.attach_error:
            self.attach_count += 1
            raise self.attach_error
        yield from super().attach(tid, **kw)

    def ended(self, turn=TURN):
        self.state = {"isIdle": True, "idleAfterTurnId": turn}


@pytest.fixture
def fast(monkeypatch):
    """Keep the shape of the wait table and shorten it."""
    monkeypatch.setattr(asb_mod, "RECOVERY_WAITS_S", (0.05, 0.1, 0.2, 0.4), raising=False)
    monkeypatch.setattr(asb_mod, "backoff", lambda *a, **kw: 0.01)
    monkeypatch.setattr(asb_mod, "_REOPEN_S", 0.2)


def started(service, tmp_path, **options):
    driver = AsbTurnDriver(service, THREAD, drift_home=tmp_path, turn_timeout_s=options.pop("budget", 20), **options)
    driver.start("work", model="m", effort=None)
    return driver


def partial(thread, turn, _):
    return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="The whole "), None]


def rest(thread, turn):
    """The replay that a new Attach sends: the item in full, then the terminal event."""
    return [
        notif("itemCompleted", threadId=thread, turnId=turn, item=message(ANSWER, FINAL)),
        done(thread, turn),
    ]


# --- the stream drops, one source after another is broken ---


def test_healthy_turn_makes_no_additional_read(tmp_path):
    service = Service()
    # A healthy Attach includes the completed message. A bare delta requires final-item verification.
    service.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="echo:" + text),
        notif("itemCompleted", threadId=thread, turnId=turn, item=message("echo:" + text, FINAL)),
        done(thread, turn),
    ]
    driver = started(service, tmp_path)
    assert driver.wait(5) == "completed" and driver.text == "echo:work"
    assert service.reads == [] and service.attach_count == len(service.added) == 1


def test_replay_finishes_the_turn_while_every_lookup_fails(tmp_path, fast):
    service = Service()
    service.script = partial
    service.turns_error, service.state_error, service.items_error = unknown(), unknown(), unknown("LIST_ITEMS")
    driver = started(service, tmp_path)
    for event in rest(THREAD, TURN):
        service.feed(THREAD).put(event)
    assert driver.wait(10) == "completed" and driver.text == ANSWER == "".join(driver._messages.emitted)
    assert len(service.added) == 1 and not service.interrupts


def test_attach_outage_outlasts_the_first_retries(tmp_path, fast):
    service = Service()
    service.script = partial
    service.turns_error, service.state_error, service.items_error = unknown(), unknown(), unknown("LIST_ITEMS")
    driver = started(service, tmp_path)
    service.attach_error = unknown("ATTACH")
    time.sleep(2)
    assert driver.status == "running"
    failed = service.attach_count
    # Four short waits, then the longest one. A fixed short wait would make far more attempts.
    assert 5 <= failed <= 16
    service.attach_error = None
    for event in rest(THREAD, TURN):
        service.feed(THREAD).put(event)
    assert driver.wait(5) == "completed" and driver.text == ANSWER
    assert len(service.added) == 1 and not service.interrupts


def test_waits_outlast_an_outage_of_forty_seconds():
    from dot_bridge.upstream import RECOVERY_WAITS_S, recovery_wait

    assert RECOVERY_WAITS_S == (1, 2, 4, 8, 15, 30)
    waits = [recovery_wait(n) for n in range(12)]
    for n, wait in enumerate(waits):
        nominal = RECOVERY_WAITS_S[min(n, 5)]
        assert 0.79 * nominal <= wait <= 1.21 * nominal
    assert sum(waits[:6]) > 40 and len({round(recovery_wait(5), 6) for _ in range(5)}) > 1


@pytest.mark.parametrize("state", [None, {}, {"status": "idle"}, {"isIdle": False}, "ended"])
def test_items_finish_the_turn_without_list_turns(tmp_path, fast, state):
    """Attach stays quiet. A message with the mark of a final answer is enough, whatever the state says."""
    service = Service()
    service.script = partial
    service.turns_error = unknown()
    service.items = [message(ANSWER, FINAL)]
    if state is None:
        service.state_error = unknown()
    elif state == "ended":
        service.ended()
    else:
        service.state = state
    driver = started(service, tmp_path)
    assert driver.wait(5) == "completed" and driver.text == ANSWER
    assert len(service.added) == 1 and not service.interrupts


def test_items_of_a_running_turn_are_not_its_answer(tmp_path, fast):
    service = Service()
    service.script = partial
    service.turns_error = unknown()
    service.state = {"isIdle": False}
    service.items = [message("The whole", None)]
    driver = started(service, tmp_path, idle_timeout_s=0.3)
    assert driver.wait(0.6) == "running"
    service.ended()
    service.items = [message(ANSWER, FINAL)]
    assert driver.wait(5) == "completed" and driver.text == ANSWER
    assert len(service.added) == 1 and not service.interrupts


def test_unmarked_text_of_an_ended_turn_stays_a_draft(tmp_path, fast):
    """Idle proves the end of the turn. A turn that failed halfway is idle too."""
    service = Service()
    service.script = partial
    service.turns_error = unknown()
    service.ended()
    service.items = [message("The whole plan starts with")]
    driver = started(service, tmp_path)
    assert driver.wait(8) == "failed" and driver.signals["outcome"] == "answer_unreadable"
    assert driver.partial_text == "The whole plan starts with" and not driver.text_complete
    assert len(service.added) == 1 and not service.interrupts


def test_replay_tells_how_an_ended_turn_ended(tmp_path, fast):
    service = Service()
    service.script = partial
    service.turns_error = unknown()
    service.ended()
    service.items = [message("The whole plan starts with")]
    driver = started(service, tmp_path)
    row = {"id": TURN, "status": "TURN_STATUS_FAILED", "error": {"message": "overloaded"}}
    service.feed(THREAD).put(notif("turnCompleted", threadId=THREAD, turn=row))
    assert driver.wait(8) == "failed" and driver.error_code == "asb_rpc_error"
    assert isinstance(driver.upstream_error, asb_mod.TurnFailedError)


@pytest.mark.parametrize("live", [True, False])
def test_quiet_stream_still_delivers_after_a_failed_items_read(tmp_path, fast, live):
    service = Service()
    service.script = lambda t, u, _: [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="The whole ")]
    service.turns_error, service.items_error = unknown(), unknown("LIST_ITEMS")
    service.ended()
    attach = service.attach
    answer = rest(THREAD, TURN)
    forwarded = threading.Event()

    def replaying(tid, **kw):
        if service.attach_count:
            for event in answer:
                service.feed(tid).put(event)
        for event in attach(tid, **kw):
            yield event
            if event is answer[-1]:
                forwarded.set()

    service.attach = replaying
    list_items = service.list_items

    def failed_read(*args, **kw):
        try:
            return list_items(*args, **kw)
        finally:
            if live:
                for event in answer:
                    service.feed(THREAD).put(event)
                assert forwarded.wait(5)

    service.list_items = failed_read
    driver = started(service, tmp_path, idle_timeout_s=0.1)
    assert driver.wait(5) == "completed" and driver.text == ANSWER
    assert "ListItems" in service.reads
    assert service.attach_count == (1 if live else 2)
    assert len(service.added) == 1 and not service.interrupts


@pytest.mark.parametrize("outage", [0, 1])
@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("missing", [True, False])
def test_resumed_turn_takes_its_answer_from_the_replay(tmp_path, fast, listed, missing, outage):
    """After a restart no stream is open. A failed ListItems read must not hide the replay."""
    from dot_bridge.errors import ThreadNotFoundError

    service = Service()
    if listed:
        service.listed_turns[THREAD] = [{"id": TURN, "status": "completed"}]
    else:
        service.turns_error = unknown()
        service.ended()
    gone = ThreadNotFoundError("gone", method=RPC_METHODS["LIST_ITEMS"], rpc_code=5)
    service.items_error = gone if missing else unknown("LIST_ITEMS")
    for event in rest(THREAD, TURN):
        service.feed(THREAD).put(event)
    service.attach_error = unknown("ATTACH") if outage else None
    driver = AsbTurnDriver(service, THREAD, drift_home=tmp_path, turn_timeout_s=20)
    driver.recover_existing(TURN)
    if outage:
        assert driver.wait(outage) == "running" and service.attach_count > 1
        service.attach_error = None
    assert driver.wait(8) == "completed" and driver.text == ANSWER
    assert not service.added and not service.interrupts


def test_resumed_turn_without_any_answer_ends_after_its_replay(tmp_path, fast):
    service = Service()
    service.listed_turns[THREAD] = [{"id": TURN, "status": "completed"}]
    service.items_error = AsbRpcError("gone", method=RPC_METHODS["LIST_ITEMS"], rpc_code=5)
    driver = AsbTurnDriver(service, THREAD, drift_home=tmp_path, turn_timeout_s=20)
    driver.recover_existing(TURN)
    assert driver.wait(8) == "failed" and driver.signals["outcome"] == "answer_unreadable"
    assert service.attach_count == 1 and not service.added


def test_running_thread_does_not_explain_a_missing_turn(tmp_path, fast):
    """The history is readable and lacks the turn, for example because another turn runs."""
    service = Service()
    service.script = lambda *_: []
    service.state = {"isIdle": False}
    driver = started(service, tmp_path, idle_timeout_s=0.1)
    assert driver.wait(5) == "failed" and driver.error_code == "turn_stalled"


def test_hanging_list_turns_leaves_time_for_the_other_sources(tmp_path, fast):
    from dot_bridge.upstream import current_deadline

    service = Service()
    service.items = [message(ANSWER, FINAL)]
    items = service.list_items

    def hang(tid, **kw):
        time.sleep(max(0, current_deadline() - time.monotonic()))
        raise unknown()

    def in_time(tid, **kw):
        assert time.monotonic() < current_deadline()
        return items(tid, **kw)

    service.list_turns, service.list_items = hang, in_time
    with asb_mod.request_deadline(time.monotonic() + 4):  # The first source takes half of it.
        found = service._try_recover_completed_turn(THREAD, TURN, propagate_error=True)
    assert found[:2] == ("completed", ANSWER)


def test_instant_attach_failure_adds_no_lookup(tmp_path, fast):
    service = Service()
    service.script = partial
    service.turns_error, service.state_error, service.items_error = unknown(), unknown(), unknown("LIST_ITEMS")
    attach = service.attach

    def scripted_attach(tid, **kwargs):
        if 1 <= service.attach_count < 8:
            service.attach_count += 1
            raise unknown("ATTACH")
        if service.attach_count:
            for event in rest(THREAD, TURN):
                service.feed(tid).put(event)
        yield from attach(tid, **kwargs)

    service.attach = scripted_attach
    driver = started(service, tmp_path)
    assert driver.wait(15) == "completed" and driver.text == ANSWER
    assert service.attach_count == 9 and len(service.added) == 1
    assert 4 < service.reads.count("ListTurns") <= service.attach_count + 1


def test_synchronous_attach_failure_adds_no_lookup(fast):
    service = Service()
    service.script = partial
    service.turns_error, service.state_error, service.items_error = unknown(), unknown(), unknown("LIST_ITEMS")
    attach = service.attach

    def flaky(tid, **kw):
        if 0 < service.attach_count < 8:
            service.attach_count += 1
            raise unknown("ATTACH")
        if service.attach_count:
            for event in rest(THREAD, TURN):
                service.feed(tid).put(event)
        yield from attach(tid, **kw)

    service.attach = flaky
    assert AsbClient.run_turn(service, "work", thread_id=THREAD, timeout=15).text == ANSWER
    assert service.reads.count("ListTurns") <= service.attach_count == 9


def test_idle_after_another_turn_proves_nothing(tmp_path, fast):
    service = Service()
    service.script = partial
    service.turns_error = unknown()
    service.ended("turn-0")
    service.items = [message("The whole")]
    driver = started(service, tmp_path, budget=1, interrupt_grace_s=0.1)
    assert driver.wait(5) == "interrupted" and driver.error_code == "turn_timeout"
    assert len(service.added) == 1


@pytest.mark.parametrize("listed", [True, False])
def test_finished_turn_with_unreadable_answer(tmp_path, fast, listed):
    """ListItems answers 404, as it does for an ephemeral thread, and the new stream says nothing."""
    from dot_bridge.errors import ThreadNotFoundError

    service = Service()
    service.script = partial
    if listed:
        service.listed_turns[THREAD] = [{"id": TURN, "status": "completed"}]
    else:
        service.turns_error = unknown()
        service.ended()
    service.items_error = ThreadNotFoundError("gone", method=RPC_METHODS["LIST_ITEMS"], rpc_code=5)
    driver = started(service, tmp_path)
    assert driver.wait(8) == "failed"
    assert driver.error_message.startswith("The turn finished. Its answer could not be read.")
    assert "Retry the same request" in driver.error_message
    assert driver.error_code == "stream_lost" and driver.partial_text == "The whole "
    assert isinstance(driver.upstream_error, asb_mod.AnswerUnreadableError)
    assert driver.upstream_error.details["outcome"] == driver.signals["outcome"] == "answer_unreadable"
    assert len(service.added) == 1 and not service.interrupts


def test_replay_supplies_the_answer_of_an_ephemeral_thread(tmp_path, fast):
    from dot_bridge.errors import ThreadNotFoundError

    service = Service()
    service.script = partial
    service.listed_turns[THREAD] = [{"id": TURN, "status": "completed"}]
    service.items_error = ThreadNotFoundError("gone", method=RPC_METHODS["LIST_ITEMS"], rpc_code=5)
    attach = service.attach

    def replaying(tid, **kw):
        if service.attach_count:
            service.attach_count += 1
            kw["on_connected"]()
            yield from rest(THREAD, TURN)
            return
        yield from attach(tid, **kw)

    service.attach = replaying
    driver = started(service, tmp_path)
    assert driver.wait(5) == "completed" and driver.text == ANSWER
    assert len(service.added) == 1 and not service.interrupts


def test_quiet_turn_is_not_stopped_because_lookups_fail(tmp_path, fast):
    service = Service()
    service.script = lambda *_: []
    service.turns_error, service.state_error, service.items_error = unknown(), unknown(), unknown("LIST_ITEMS")
    driver = started(service, tmp_path, idle_timeout_s=0.1)
    assert driver.wait(1.5) == "running" and not service.interrupts
    for event in rest(THREAD, TURN):
        service.feed(THREAD).put(event)
    assert driver.wait(5) == "completed" and driver.text == ANSWER


def test_limit_on_the_new_stream_does_not_hide_a_finished_turn(tmp_path, fast):
    service = Service()

    def script(thread, turn, _):
        service.listed_turns[thread] = [{"id": turn, "status": "completed", "items": [message(ANSWER)]}]
        limit = UsageLimitExceededError("limit", method=RPC_METHODS["ATTACH"], rpc_code=2)
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="The whole "), limit]

    service.script = script
    driver = started(service, tmp_path)
    assert driver.wait(5) == "completed" and driver.text == ANSWER
    assert len(service.added) == 1 and not service.interrupts


@pytest.mark.parametrize("source", ["attach", "items"])
def test_synchronous_turn_recovers_without_list_turns(fast, source):
    service = Service()
    service.script = partial
    service.turns_error = unknown()
    service.state_error = unknown()
    service.items_error = unknown("LIST_ITEMS")
    if source == "items":
        service.items_error = None
        service.items = [message(ANSWER, FINAL)]
    attach = service.attach

    def flaky(tid, **kw):
        # The first replacement streams fail with a coded UNKNOWN inside a successful HTTP reply.
        if service.attach_count in (1, 2, 3) or (source == "items" and service.attach_count):
            service.attach_count += 1
            raise AsbRpcError("x", method=RPC_METHODS["ATTACH"], rpc_code=2, status_code=200)
        if service.attach_count:
            for event in rest(THREAD, TURN):
                service.feed(tid).put(event)
        yield from attach(tid, **kw)

    service.attach = flaky
    result = AsbClient.run_turn(service, "work", thread_id=THREAD, timeout=10)
    assert result.status == "completed" and result.text == ANSWER
    assert len(service.added) == 1 and not service.interrupts


def limit_reply(method):
    """The body of an HTTP 500 with gRPC UNKNOWN and a limit code. It does not tell what ran."""
    body = {"code": 2, "message": "limit", "codexErrorInfo": {"string": "USAGE_LIMIT_EXCEEDED"}}
    return asb_mod._unwrap_asb_error(RPC_METHODS[method], 500, body)


def test_limit_on_attach_never_looks_like_a_refused_submission(fast):
    """The callers of `run_turn` send the work to the room after a limit. This turn may still run."""
    service = Service()
    service.script = lambda t, u, _: [*partial(t, u, _)[:1], limit_reply("ATTACH")]
    service.turns_error, service.state_error, service.items_error = unknown(), unknown(), unknown("LIST_ITEMS")
    attach = service.attach

    def replaying(tid, **kw):
        if service.attach_count:
            for event in rest(THREAD, TURN):
                service.feed(tid).put(event)
        yield from attach(tid, **kw)

    service.attach = replaying
    result = AsbClient.run_turn(service, "work", thread_id=THREAD, timeout=10)
    assert result.status == "completed" and result.text == ANSWER and len(service.added) == 1
    lost = asb_mod._uncertain_limit(limit_reply("ATTACH"))
    assert type(lost) is AsbRpcError and lost.details["service_code"] == "USAGE_LIMIT_EXCEEDED"
    refused = asb_mod._unwrap_asb_error(
        RPC_METHODS["ATTACH"], 429, {"codexErrorInfo": {"string": "USAGE_LIMIT_EXCEEDED"}}
    )
    assert asb_mod._uncertain_limit(refused) is refused and type(refused) is UsageLimitExceededError


def test_limit_on_attach_does_not_end_a_running_turn(tmp_path, fast):
    service = Service()

    def script(thread, turn, _):
        service.listed_turns[thread] = [{"id": turn, "status": "in_progress"}]
        return [*partial(thread, turn, _)[:1], limit_reply("ATTACH")]

    service.script = script
    driver = started(service, tmp_path)
    assert driver.wait(1) == "running"
    service.items = [message(ANSWER, FINAL)]
    for event in rest(THREAD, TURN):
        service.feed(THREAD).put(event)
    assert driver.wait(5) == "completed", (driver.error_code, driver.error_message)
    assert driver.text == ANSWER and len(service.added) == 1


@pytest.mark.parametrize("source", ["attach", "nothing"])
def test_synchronous_turn_reads_the_replay_of_a_finished_turn(fast, monkeypatch, source):
    monkeypatch.setattr(asb_mod, "_REOPEN_S", 0.1)
    service = Service()
    service.script = partial
    service.listed_turns[THREAD] = [{"id": TURN, "status": "completed"}]
    service.items_error = AsbRpcError("gone", method=RPC_METHODS["LIST_ITEMS"], rpc_code=5)
    attach = service.attach

    def flaky(tid, **kw):
        # Attach is down for longer than three failed history reads take.
        if 0 < service.attach_count < 6:
            service.attach_count += 1
            raise unknown("ATTACH")
        if service.attach_count and source == "attach":
            for event in rest(THREAD, TURN):
                service.feed(tid).put(event)
        yield from attach(tid, **kw)

    service.attach = flaky
    if source == "attach":
        assert AsbClient.run_turn(service, "work", thread_id=THREAD, timeout=15).text == ANSWER
    else:
        with pytest.raises(asb_mod.AnswerUnreadableError):
            AsbClient.run_turn(service, "work", thread_id=THREAD, timeout=15)
    assert service.attach_count > 6 and len(service.added) == 1 and not service.interrupts


def refusal(kind, method="ATTACH"):
    """A definite refusal: the service answered, and it is not an UNKNOWN answer."""
    from dot_bridge.errors import AuthError

    if kind == "limit":
        return asb_mod._unwrap_asb_error(
            RPC_METHODS[method], 429, {"codexErrorInfo": {"string": "USAGE_LIMIT_EXCEEDED"}}
        )
    if kind == "missing":
        return asb_mod._unwrap_asb_error(RPC_METHODS[method], 404, {"code": 5, "message": "thread not found"})
    return AuthError("Sign in again.")


def broken_reads(service):
    service.turns_error, service.state_error, service.items_error = unknown(), unknown(), unknown("LIST_ITEMS")


@pytest.mark.parametrize("info", ["USAGE_LIMIT_EXCEEDED", "CREDITS_DEPLETED"])
def test_uncertain_limit_on_attach_never_ends_a_turn(tmp_path, fast, info):
    """No source knows the turn at that moment. The limit stays a detail of an UNKNOWN answer."""
    body = {"code": 2, "message": "Your workspace is out of credits.", "codexErrorInfo": {"string": info}}
    limit = asb_mod._unwrap_asb_error(RPC_METHODS["ATTACH"], 500, body)
    assert isinstance(limit, UsageLimitExceededError)
    service = Service()
    service.script = lambda t, u, _: [*partial(t, u, _)[:1], limit]
    broken_reads(service)
    driver = started(service, tmp_path)
    service.attach_error = limit
    assert driver.wait(1) == "running"
    service.attach_error = None
    for event in rest(THREAD, TURN):
        service.feed(THREAD).put(event)
    assert driver.wait(5) == "completed" and driver.text == ANSWER
    assert len(service.added) == 1 and not service.interrupts


def test_uncertain_limit_on_a_lookup_is_not_the_cause_of_the_end(tmp_path, fast):
    service = Service()
    service.script = lambda t, u, _: [notif("turnCompleted", threadId=t, turn={"id": u})]
    broken_reads(service)
    service.turns_error = limit_reply("LIST_TURNS")
    driver = started(service, tmp_path)
    assert driver.wait(5) == "failed" and driver.error_code == "unknown_turn_status"
    assert type(driver.upstream_error) is AsbRpcError
    assert driver.upstream_error.details["service_code"] == "USAGE_LIMIT_EXCEEDED"


@pytest.mark.parametrize("kind", ["limit", "missing", "auth"])
@pytest.mark.parametrize("resumed", [True, False])
def test_refused_attach_does_not_replace_a_finished_turn(tmp_path, fast, kind, resumed):
    service = Service()
    service.listed_turns[THREAD] = [{"id": TURN, "status": "completed"}]
    service.items_error = limit_reply("LIST_ITEMS") if kind == "limit" else unknown("LIST_ITEMS")
    service.script = lambda t, u, _: [*partial(t, u, _)[:1], refusal(kind)]
    if resumed:
        service.attach_error = refusal(kind)
        driver = AsbTurnDriver(service, THREAD, drift_home=tmp_path, turn_timeout_s=20)
        driver.recover_existing(TURN)
    else:
        driver = started(service, tmp_path)
        service.attach_error = refusal(kind)
    assert driver.wait(1.5) == "running", (driver.error_code, driver.error_message)
    service.items_error, service.items = None, [message(ANSWER, FINAL)]
    assert driver.wait(5) == "completed" and driver.text == ANSWER
    assert len(service.added) == (not resumed) and not service.interrupts


@pytest.mark.parametrize("kind", ["limit", "missing", "auth", "closed"])
def test_finished_turn_without_any_source_keeps_its_own_outcome(tmp_path, fast, kind):
    service = Service()
    service.listed_turns[THREAD] = [{"id": TURN, "status": "completed"}]
    service.items_error = refusal("missing", "LIST_ITEMS")
    if kind == "closed":
        service.feed(THREAD).put(notif("threadClosed", threadId=THREAD, turnId=TURN))
    else:
        service.attach_error = refusal(kind)
    driver = AsbTurnDriver(service, THREAD, drift_home=tmp_path, turn_timeout_s=20)
    driver.recover_existing(TURN)
    assert driver.wait(8) == "failed" and driver.error_code == "stream_lost"
    assert isinstance(driver.upstream_error, asb_mod.AnswerUnreadableError)
    assert driver.signals["outcome"] == "answer_unreadable" and not service.added


@pytest.mark.parametrize("kind", ["limit", "missing", "auth"])
def test_refused_attach_still_ends_an_unfinished_turn(tmp_path, fast, kind):
    codes = {"limit": "usage_limit_exceeded", "missing": "thread_not_found", "auth": "auth_error"}
    service = Service()
    service.script = lambda t, u, _: [*partial(t, u, _)[:1], refusal(kind)]
    broken_reads(service)
    driver = started(service, tmp_path)
    assert driver.wait(5) == "failed" and driver.error_code == codes[kind]
    with pytest.raises(type(refusal(kind))) as refused:
        AsbClient.run_turn(service, "work", thread_id=THREAD, timeout=10)
    assert refused.value.submission == "started"


@pytest.mark.parametrize("kind", ["limit", "missing", "auth"])
@pytest.mark.parametrize("heals", [True, False])
def test_synchronous_refused_attach_does_not_replace_a_finished_turn(fast, monkeypatch, kind, heals):
    """A limit that escapes here sends the finished work to the room."""
    monkeypatch.setattr(asb_mod, "_REOPEN_S", 0.1)
    service = Service()
    service.listed_turns[THREAD] = [{"id": TURN, "status": "completed"}]
    service.items_error = unknown("LIST_ITEMS") if heals else refusal("missing", "LIST_ITEMS")

    def script(thread, turn, _):
        service.attach_error = refusal(kind)
        return [*partial(thread, turn, _)[:1], refusal(kind)]

    service.script = script
    items = service.list_items

    def heal(tid, **kw):
        if heals and service.reads.count("ListItems") >= 4:
            service.items_error, service.items = None, [message(ANSWER, FINAL)]
        return items(tid, **kw)

    service.list_items = heal
    begun = time.monotonic()
    if heals:
        assert AsbClient.run_turn(service, "work", thread_id=THREAD, timeout=30).text == ANSWER
    else:
        with pytest.raises(asb_mod.AnswerUnreadableError):
            AsbClient.run_turn(service, "work", thread_id=THREAD, timeout=30)
    # The refused replay had its turn, so the end does not wait for the deadline.
    assert time.monotonic() - begun < 15
    assert len(service.added) == 1 and not service.interrupts


def test_synchronous_refusal_reads_a_turn_that_ran_a_moment_ago(fast):
    service = Service()
    service.script = partial
    service.listed_turns[THREAD] = [{"id": TURN, "status": "in_progress"}]
    attach = service.attach

    def refused(tid, **kw):
        if service.attach_count:
            # The turn ended after the reading that found it running.
            row = {"id": TURN, "status": "completed", "items": [message(ANSWER, FINAL)]}
            service.listed_turns[THREAD] = [row]
            raise refusal("limit")
        yield from attach(tid, **kw)

    service.attach = refused
    assert AsbClient.run_turn(service, "work", thread_id=THREAD, timeout=10).text == ANSWER
    assert len(service.added) == 1


def test_synchronous_finished_turn_keeps_its_outcome_at_the_deadline(fast):
    service = Service()
    service.script = partial
    service.listed_turns[THREAD] = [{"id": TURN, "status": "completed"}]
    service.items_error = unknown("LIST_ITEMS")
    with pytest.raises(asb_mod.AnswerUnreadableError):
        AsbClient.run_turn(service, "work", thread_id=THREAD, timeout=2)
    # The turn has ended, so there is nothing to interrupt.
    assert len(service.added) == 1 and not service.interrupts


def test_synchronous_replay_replaces_the_quiet_stream(fast, monkeypatch):
    """Two open streams would deliver each event of the replay twice."""
    monkeypatch.setattr(replay, "SILENCE_S", 0.1)
    service = Service()
    service.script = partial
    service.items_error = unknown("LIST_ITEMS")
    attach, stops, open_streams = service.attach, [], []

    def watched(tid, **kw):
        # The first stream ends early while the turn runs. The second one stays quiet, and the turn ends.
        open_streams.append(sum(not stop.is_set() for stop in stops))
        stops.append(kw["cancel_event"])
        status = "in_progress" if len(stops) == 1 else "completed"
        service.listed_turns[THREAD] = [{"id": TURN, "status": status}]
        if len(stops) == 3:
            kw["on_connected"]()
            yield from rest(THREAD, TURN)
            return
        yield from attach(tid, **kw)

    service.attach = watched
    assert AsbClient.run_turn(service, "work", thread_id=THREAD, timeout=10).text == ANSWER
    assert open_streams == [0, 0, 0] and len(service.added) == 1


def test_items_that_contradict_the_turn_end_it_at_once(tmp_path, fast):
    """The items were read and are cut off. The open stream is quiet, and no replay is opened."""
    service = Service()
    service.script = lambda t, u, _: [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="The whole ")]
    service.listed_turns[THREAD] = [{"id": TURN, "status": "completed"}]
    service.items_error = asb_mod.IncompleteHistoryError("cut off", method=RPC_METHODS["LIST_ITEMS"])
    driver = started(service, tmp_path, idle_timeout_s=0.1)
    assert driver.wait(5) == "failed" and driver.signals["outcome"] == "answer_unreadable"
    assert service.reads.count("ListItems") == service.attach_count == 1


# --- the gateway: one submission, one answer ---


@pytest.mark.parametrize("wire", ["stream", "json"])
def test_gateway_keeps_a_turn_after_an_uncertain_limit_on_attach(h, fast, wire):
    service = h.asb
    service.script = lambda t, u, _: [*partial(t, u, _)[:1], limit_reply("ATTACH")]
    healthy = service.list_turns, service.attach
    start = []

    def list_turns(tid, **kw):
        if service.added:
            start.append(time.monotonic())
            if start[-1] - start[0] < 1.5:
                raise unknown()
        return healthy[0](tid, **kw)

    def attach(tid, **kw):
        if service.added:
            if not start or time.monotonic() - start[0] < 1.5:
                raise limit_reply("ATTACH")
            for event in rest(tid, service.added[0]["turn"]):
                service.feed(tid).put(event)
        yield from healthy[1](tid, **kw)

    service.list_turns, service.attach = list_turns, attach
    service.list_items = Mock(side_effect=unknown("LIST_ITEMS"))
    body = {"model": "gpt-6.3-astra", "input": "hi", "stream": wire == "stream"}
    for _ in range(2):
        reply = h.post(RESPONSES, body, {"Idempotency-Key": "one"})
        assert reply.status_code == 200 and ANSWER in reply.text, reply.text
    assert len(service.added) == 1 and not service.interrupts


@pytest.mark.parametrize("kind", ["limit", "missing"])
@pytest.mark.parametrize("wait", [True, False])
def test_gateway_restart_keeps_a_finished_turn(h, monkeypatch, fast, kind, wait):
    """`wait`: the request outlasts the fault. Otherwise it ends, and the retry reads the answer."""
    service = h.asb
    lost = {}

    def lose(tid, text, **kw):
        lost.update(thread=tid, message=kw["client_user_message_id"])
        raise AsbRpcError("reply lost", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=504)

    submit, service.add_user_message = service.add_user_message, lose
    body, key = {"model": "gpt-6.3-astra", "input": "hi"}, {"Idempotency-Key": "one"}
    assert h.post(RESPONSES, body, key).status_code == 504
    service.add_user_message = submit
    row = {"id": TURN, "status": "completed", "clientUserMessageId": lost["message"]}
    service.listed_turns[lost["thread"]] = [row]
    h.restart()
    reads, healed = [], []

    def list_items(tid, **kw):
        reads.append(tid)
        if healed or (wait and len(reads) > 5):
            return {"data": {"values": [message(ANSWER, FINAL)]}}
        raise unknown("LIST_ITEMS") if wait else refusal("missing", "LIST_ITEMS")

    service.list_items = list_items
    service.attach = Mock(side_effect=lambda *a, **kw: (_ for _ in ()).throw(refusal(kind)))
    first = h.post(RESPONSES, body, key)
    if not wait:
        assert "The turn finished. Its answer could not be read." in first.text
        healed.append(True)
        first = h.post(RESPONSES, body, key)
    assert first.status_code == 200 and first.json()["status"] == "completed" and ANSWER in first.text, first.text
    assert service.attach.called and not service.added


@pytest.mark.parametrize("fallback", ["none", "room"])
@pytest.mark.parametrize("wire", ["stream", "json", "chat", "keyed"])
def test_uncertain_submission_with_a_limit_code_runs_once(h, wire, fallback):
    h.stop()
    h.config["fallback_plane"] = fallback
    h.start()
    submit = h.asb.add_user_message

    def committed(*args, **kw):
        submit(*args, **kw)
        raise limit_reply("ADD_USER_MESSAGE")

    h.asb.add_user_message = committed
    path, body = RESPONSES, {"model": "gpt-6.3-astra", "input": "hi", "stream": wire == "stream"}
    if wire == "chat":
        path = "/v1/chat/completions"
        body = {"model": "gpt-6.3-astra", "messages": [{"role": "user", "content": "hi"}]}
    reply = h.post(path, body, {"Idempotency-Key": "one"} if wire == "keyed" else None)
    assert len(h.asb.added) == 1 and not h.bundle.delegates.delegate.called
    assert reply.status_code == 502 and "ROOM_REPLY" not in reply.text


@pytest.mark.parametrize("name", ["ADD_USER_MESSAGE", "FORK", "PREWARM", "RESPOND_SERVER_REQUEST", "INTERRUPT_TURN"])
def test_limit_code_of_an_uncertain_mutation_stays_a_detail(name):
    error = limit_reply(name)
    assert type(error) is AsbRpcError and error.details["service_code"] == "USAGE_LIMIT_EXCEEDED"
    assert asb_mod.submission_evidence(error) == "unknown"


def test_named_worker_follows_a_turn_after_an_uncertain_limit(tmp_path, fast):
    import threading

    service = Service()
    submit = service.add_user_message

    def committed(tid, text, **kw):
        turn = submit(tid, text, **kw)["turn"]["id"]
        item = {"userMessage": {"clientId": kw["client_user_message_id"]}}
        service.listed_turns[tid] = [{"id": turn, "status": "in_progress", "items": [item]}]
        raise limit_reply("ADD_USER_MESSAGE")

    service.add_user_message = committed
    startup = asb_mod.WorkerStartup(time.monotonic() + 120, threading.Event(), lambda *_: None)
    startup.checkpoint = lambda *_, **__: None
    with startup.activate():
        added, turn, pinned = asb_mod._submit_turn(service, THREAD, "work", client_user_message_id="m")
    assert (added, turn, pinned) == ({}, TURN, True) and len(service.added) == 1


def test_gateway_never_completes_with_unmarked_text(h, fast):
    service = h.asb
    service.script = partial
    list_turns = service.list_turns

    def broken(tid, **kw):
        if service.added:
            raise unknown()
        return list_turns(tid, **kw)

    service.list_turns = broken
    service.get_thread_execution_state = lambda tid: {
        "state": {"isIdle": True, "idleAfterTurnId": service.added[0]["turn"]}
    }
    service.list_items = lambda *a, **kw: {"data": {"values": [message("The whole I will now delete")]}}
    reply = h.post(RESPONSES, {"model": "gpt-6.3-astra", "input": "hi", "stream": True})
    assert reply.status_code == 200, reply.text
    last = sse_events(reply.text)[-1]
    assert last["type"] == "response.failed" and last["response"]["error"]["code"] == "stream_lost"
    assert len(service.added) == 1


@pytest.mark.parametrize("case", ["listed", "unknown", "outage"])
def test_gateway_cut_after_a_tool_call(h, monkeypatch, fast, case):
    cap = fixture("codex_turn_request.json")
    service = h.asb
    codex_turn_script(service)
    first = completed(h.post(RESPONSES, cap["body"], cap["headers"]))
    thread, turn = service.added[0]["thread"], service.added[0]["turn"]
    service.on_tool = lambda t, u, *_: [
        notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="Do", itemId="m2"),
        None,
    ]
    lookups = []

    def list_turns(tid, **_):
        lookups.append(tid)
        if case == "listed":
            return {"turns": [{"id": turn, "status": "in_progress"}]}
        raise unknown()

    monkeypatch.setattr(service, "list_turns", list_turns)
    monkeypatch.setattr(service, "list_items", Mock(side_effect=unknown("LIST_ITEMS")))
    attach = service.attach
    down_until = time.monotonic() + 2 if case == "outage" else 0
    streams = []

    def reconnect(tid, **kw):
        streams.append(tid)
        if time.monotonic() < down_until:
            raise unknown("ATTACH")
        for event in (
            notif("itemCompleted", threadId=tid, turnId=turn, item={"agentMessage": {"id": "m2", "text": "Done."}}),
            done(tid, turn),
        ):
            service.feed(tid).put(event)
        yield from attach(tid, **kw)

    monkeypatch.setattr(service, "attach", reconnect)
    body = follow_up(cap["body"], first["output"][-1], "one")
    reply = h.post(RESPONSES, body, cap["headers"])
    assert completed(reply)["output_text"] == "Done."
    if case == "outage":
        # The client saw progress while the bridge waited.
        assert sum(e["type"] == "response.in_progress" for e in sse_events(reply.text)) > 3
    assert streams and lookups and set(streams) == {thread}
    assert len(service.added) == 1 and service.responses == [("r1", True, "one")] and not service.interrupts


def test_gateway_reports_a_finished_turn_without_text(h, fast):
    service = h.asb

    def script(thread, turn, _):
        service.listed_turns[thread] = [{"id": turn, "status": "completed"}]
        return partial(thread, turn, _)

    service.script = script
    service.list_items = Mock(side_effect=AsbRpcError("x", method=RPC_METHODS["LIST_ITEMS"], rpc_code=5))
    reply = h.post(RESPONSES, {"model": "gpt-6.3-astra", "input": "hi", "stream": True})
    error = sse_events(reply.text)[-1]["response"]["error"]
    assert error["message"].startswith("The turn finished. Its answer could not be read.")
    assert error["code"] == "stream_lost" and len(service.added) == 1


@pytest.mark.parametrize("source", ["ListTurns", "Attach"])
def test_failed_turn_is_not_reported_as_a_failed_lookup(h, fast, caplog, source, monkeypatch):
    """The field line "Upstream ListTurns failed (UNKNOWN, rpc)": ListTurns answered, and the TURN had failed."""
    service = h.asb
    error = {
        "message": "Model overloaded for tester@example.com",
        "codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_SERVER_OVERLOADED"},
    }

    def script(thread, turn, _):
        row = {"id": turn, "status": "TURN_STATUS_FAILED", "error": error}
        if source == "ListTurns":
            service.listed_turns[thread] = [row]
            return partial(thread, turn, _)
        return [notif("turnCompleted", threadId=thread, turn=row)]

    service.script = script
    caplog.set_level(logging.WARNING, logger="dot_bridge.rpc")
    monkeypatch.setattr(logging.getLogger("dot_bridge"), "propagate", True)
    reply = h.post(RESPONSES, {"model": "gpt-6.3-astra", "input": "hi", "stream": True})
    failure = sse_events(reply.text)[-1]["response"]["error"]
    assert "UNKNOWN" not in failure["message"] and "lookup" not in failure["message"]
    assert "service ended the turn" in failure["message"] and "SERVER_OVERLOADED" in failure["message"]
    assert source in failure["message"] and "overloaded for" not in reply.text
    assert rows(h)[-1]["error_code"] == "asb_rpc_error"
    assert len(service.added) == 1
    # Other turns can finish on the process-wide logger while this lookup is in flight.
    lines = [r.getMessage() for r in caplog.records if r.name == "dot_bridge.rpc"]
    prefix, address = error["message"].rsplit(" ", 1)
    [line] = [line for line in lines if line.startswith("turn_failed ") and prefix in line]
    assert all(address not in line for line in lines)
    failed = asb_mod._turn_failure(RPC_METHODS["LIST_TURNS"], error)
    assert not replay.transport_failure(failed) and not asb_mod.transient_rpc(failed)
    assert "SERVER_OVERLOADED" in line


# --- what an UNKNOWN answer keeps ---


def client(tmp_path, reply):
    write_auth_json(tmp_path)
    transport = httpx.Client(transport=httpx.MockTransport(reply))
    return AsbClient(AuthManager(tmp_path), http_client=transport, asb_url="http://service.test/grpc")


def test_unknown_answer_keeps_the_service_text_and_code(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(asb_mod, "backoff", lambda *a, **kw: 0)
    text = "storage shard moved, token=abcdef123456 for tester@example.com"
    body = {"code": 2, "message": text, "codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_INTERNAL_SERVER_ERROR"}}
    rpc = client(tmp_path, lambda _: httpx.Response(500, json=body))
    caplog.set_level(logging.WARNING, logger="dot_bridge.rpc")
    logging.getLogger("dot_bridge").propagate = True
    with pytest.raises(AsbRpcError) as error:
        rpc.list_turns(THREAD)
    details = error.value.details
    assert details["service_code"] == "INTERNAL_SERVER_ERROR" and "storage shard moved" in details["service_error"]
    lines = [r.getMessage() for r in caplog.records if r.name == "dot_bridge.rpc"]
    assert lines and all("storage shard moved" in line and '"ListTurns"' in line for line in lines)
    for secret in ("abcdef123456", "tester@example.com"):
        assert secret not in json.dumps(details) and secret not in "".join(lines)


@pytest.mark.parametrize("info", ["CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED", "USAGE_LIMIT_EXCEEDED"])
def test_unknown_answer_with_a_limit_code_is_the_usage_limit(tmp_path, info):
    body = {"code": "UNKNOWN", "message": "Try again at 5:00 PM.", "codexErrorInfo": {"string": info}}
    calls = []
    rpc = client(tmp_path, lambda r: calls.append(r) or httpx.Response(500, json=body))
    with pytest.raises(UsageLimitExceededError) as error:
        rpc.list_turns(THREAD)
    assert len(calls) == 1 and error.value.retry_hint == "Try again at 5:00 PM"
    # The type names the cause. It is still no proof that a submission was refused.
    assert asb_mod.submission_evidence(error.value) == "unknown"
    words = {"code": 2, "message": "usage limit reached"}
    assert type(asb_mod._unwrap_asb_error(RPC_METHODS["LIST_TURNS"], 500, words)) is AsbRpcError


# --- receipts ---


def saved(**fields):
    return {"thread_hash": short_hash(THREAD, 32), **fields}


@pytest.mark.parametrize(
    "state,items,expected",
    [
        ({"isIdle": False}, None, ("admitted", "in_progress")),
        ({"isIdle": True, "idleAfterTurnId": TURN}, [message(ANSWER, FINAL)], ("admitted", "completed")),
        ({"isIdle": True, "idleAfterTurnId": TURN}, [message(ANSWER)], ("admitted", "ended")),
        ({"isIdle": False}, [message(ANSWER, FINAL)], ("admitted", "completed")),
        ({"status": "idle"}, None, ("unanswered", None)),
        ({"isIdle": True, "idleAfterTurnId": TURN}, None, ("incomplete", None)),
        ({"isIdle": True, "idleAfterTurnId": "turn-0"}, None, ("unanswered", None)),
        (None, None, ("unanswered", None)),
    ],
)
def test_receipt_lookup_uses_the_other_sources(state, items, expected):
    service = Service()
    service.turns_error = unknown()
    if state is None:
        service.state_error = unknown()
    else:
        service.state = state
    if items is None:
        service.items_error = unknown("LIST_ITEMS")
    else:
        service.items = items
    found = replay.lookup(service, THREAD, saved(turn_id=TURN))
    assert (found.outcome, found.status) == expected
    # Without a turn id no other source can name the turn.
    assert replay.lookup(service, THREAD, saved(client_message_id="m")).outcome == "unanswered"
    service.turns_error = limit_reply("LIST_TURNS")
    assert replay.lookup(service, THREAD, saved(client_message_id="m")).outcome == "unanswered"


def test_unanswered_lookup_waits_and_never_blocks_for_good(tmp_path, monkeypatch):
    clock = Mock(wraps=time)
    clock.time.return_value = now = 100_000
    clock.monotonic.side_effect = lambda: time.monotonic() + clock.time.return_value - now
    monkeypatch.setattr(replay, "time", clock)
    service = Service()
    service.turns_error = unknown()
    receipt = replay.Receipt(tmp_path / ("a" * 64 + ".json"))
    receipt.save(**saved(state="submitting", phase="dispatching", created_at=now, client_message_id="m"))
    for offset in range(0, 890, 30):
        clock.time.return_value = now + offset
        with pytest.raises(BridgeError) as error:
            receipt.evidence(service, THREAD)
        assert error.value.code == "upstream_unavailable" and error.value.details["outage"] and not receipt.due()
    clock.time.return_value = now + 901
    with pytest.raises(BridgeError) as error:
        receipt.evidence(service, THREAD)
    assert error.value.code == "conversation_conflict" and receipt.due()
    # A later request looks again. The service answers, so the receipt settles without the operator.
    clock.time.return_value = now + 901 + replay.RECHECK_S
    receipt = replay.Receipt(receipt.path)
    assert not receipt.due()
    reference = receipt.reference()
    service.turns_error = None
    row = {"id": TURN, "status": "completed", "items": [{"userMessage": {"clientId": "m"}}]}
    service.listed_turns[THREAD] = [row]
    assert receipt.evidence(service, THREAD) == replay.Lookup("admitted", "completed", TURN)
    assert receipt.reference() == reference and "blocked_until" not in receipt.data


def test_unanswered_lookup_leaves_the_rebuild_path_open(tmp_path):
    """A client-only turn may rebuild after its short window. The long outage window must not delay that."""
    service = Service()
    service.turns_error = unknown()
    receipt = replay.Receipt(tmp_path / ("a" * 64 + ".json"))
    receipt.save(
        **saved(state="submitting", phase="dispatching", created_at=time.time(), client_message_id="m", safe=True)
    )
    assert receipt.evidence(service, THREAD).outcome == "unanswered" and "outage_started" not in receipt.data


# --- the 503 storm ---


def bare_pool(tmp_path, service, **options):
    return make_pool(tmp_path, FakeBackend([]), service, fork_seed="prewarm", **options)


def acquire(pool):
    return pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)


def test_failed_seed_clears_by_itself(tmp_path, monkeypatch):
    service = Service()
    clock = SimpleNamespace(now=time.time())
    pool = bare_pool(tmp_path, service)
    pool.clock = lambda: clock.now
    attempts = []

    def seed(model, deadline):
        attempts.append(clock.now)
        if len(attempts) <= 3:
            raise worker_plane.StrategyFailed("rejected", code="seed_turn_failed")
        return [worker_plane.WorkerSource(SRC_A, "orbit_cca", 1, SRC_A + "-t0", prewarm_seed=True)]

    monkeypatch.setattr(pool, "_prewarm_seed", seed)
    try:
        waits = []
        while len(attempts) < 4 and clock.now - attempts[0] < 60 if attempts else True:
            try:
                session = acquire(pool)
                break
            except WorkerUnavailable as exc:
                assert 0 < exc.retry_after <= 60
                assert any("seed_turn_failed" in reason for reason in exc.reasons), exc.reasons
                assert "seconds" in str(exc)
                waits.append(exc.retry_after)
                before = len(attempts)
                with pytest.raises(WorkerUnavailable) as again:
                    acquire(pool)
                assert len(attempts) == before and again.value.retry_after > 0
                clock.now += exc.retry_after
        assert session.strategy == "fork" and len(attempts) == 4
        assert waits == sorted(waits) and waits[0] < waits[-1] and sum(waits) < 60
    finally:
        pool.close()


def test_default_seed_mode_holds_back_only_the_room_message(tmp_path, monkeypatch):
    service = Service()
    clock = SimpleNamespace(now=time.time())
    pool = bare_pool(tmp_path, service)
    pool.fork_seed = "auto"
    pool.clock = lambda: clock.now
    seeds, rooms = [], []

    def seed(model, deadline):
        seeds.append(clock.now)
        raise worker_plane.StrategyFailed("rejected", code="seed_turn_failed")

    def room(deadline):
        rooms.append(clock.now)
        raise BridgeError("room down")

    monkeypatch.setattr(pool, "_prewarm_seed", seed)
    monkeypatch.setattr(pool, "_room_seed", room)
    try:
        start = clock.now
        while clock.now - start < 400:
            with pytest.raises(WorkerUnavailable) as error:
                acquire(pool)
            clock.now += error.value.retry_after
        early = [at - start for at in seeds if at - start < 100]
        assert len(early) >= 4 and early[1] <= 6
        assert len(rooms) == 2 and rooms[1] - rooms[0] >= worker_plane.SEED_RETRY_S
    finally:
        pool.close()


@pytest.mark.parametrize("kind", ["auth", "forbidden", "limit"])
def test_final_seed_error_does_not_look_retryable(tmp_path, monkeypatch, kind):
    from dot_bridge.errors import AuthError, UpstreamForbidden

    error = {
        "auth": lambda: AuthError("Sign in again."),
        "forbidden": lambda: UpstreamForbidden("forbidden"),
        "limit": lambda: UsageLimitExceededError("The service gave no reset time."),
    }[kind]()
    pool = bare_pool(tmp_path, Service())
    monkeypatch.setattr(pool, "_prewarm_seed", Mock(side_effect=error))
    try:
        with pytest.raises(type(error)) as raised:
            acquire(pool)
        assert getattr(raised.value, "retry_after", None) is None
    finally:
        pool.close()


@pytest.mark.parametrize("mode,outcome", [("room", "failed"), ("prewarm", "starting")])
def test_uncertain_seed_keeps_the_long_wait(tmp_path, mode, outcome):
    """A room message or a seed that never reported back may still act. Its wait stays long, but it is named."""
    service = Service()
    pool = bare_pool(tmp_path, service)
    pool.fork_seed = mode
    pool._note_strategy("fork_seed", outcome, "timeout", [mode])
    try:
        with pytest.raises(WorkerUnavailable) as error:
            acquire(pool)
        assert 200 < error.value.retry_after <= worker_plane.SEED_RETRY_S
    finally:
        pool.close()


def test_gateway_names_the_wait_of_a_failed_seed(h, monkeypatch):
    h.backend.threads = []
    monkeypatch.setattr(
        worker_plane.WorkerPool,
        "_prewarm_seed",
        Mock(side_effect=worker_plane.StrategyFailed("rejected", code="seed_turn_failed")),
    )
    monkeypatch.setattr(worker_plane.WorkerPool, "_room_seed", Mock(side_effect=AssertionError("room")))
    h.stop()
    make = h.config["worker_pool_factory"]

    def factory(*args):
        pool = make(*args)
        pool.fork_seed = "prewarm"
        return pool

    h.config["worker_pool_factory"] = factory
    h.start()
    replies = [h.post(RESPONSES, {"model": "gpt-6.3-astra", "input": "hi"}) for _ in range(2)]
    for reply in replies:
        assert reply.status_code == 503 and reply.json()["error"]["code"] == "worker_unavailable"
        assert 0 < int(reply.headers["retry-after"]) <= 60


@pytest.mark.parametrize("failure", [httpx.ReadError("Disconnected during ListItems"), unknown("LIST_ITEMS")])
@pytest.mark.parametrize("listed_error", [False, True])
def test_pooled_receipt_survives_disconnect_while_reading_final_items(tmp_path, failure, listed_error):
    service = Service()
    service.ended()
    service.items = [message(ANSWER, FINAL)]
    receipt = replay.Receipt(tmp_path / ("a" * 64 + ".json"))
    receipt.save(**saved(state="active", phase="admitted", turn_id=TURN, pooled="member", safe=False))
    service.turns_error = unknown() if listed_error else None
    service.items_error = failure
    result = replay.lookup(service, THREAD, receipt.data)
    assert not receipt.retire(result, require_proof=True, asb=service, thread=THREAD)
    service.items_error = None
    result = replay.lookup(service, THREAD, receipt.data)
    assert receipt.retire(result, require_proof=True, asb=service, thread=THREAD)
    assert receipt.data["settled_text"] == ANSWER
