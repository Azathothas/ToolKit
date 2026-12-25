# SPDX-License-Identifier: 0BSD
"""The submission after a refused model: an error counts only for the turn that it belongs to.

The live service refused the default model, and then reported the second turn on the same thread as refused
too, 0.2 to 1.8 s after its admission. The events of that run were not saved, so the stand-in plays each
service behaviour that fits the times: a replayed error without a turn ID, a reply that names the refused
turn while the service still ends it, and a second turn that the service runs with the first model.
"""

import json
import threading
import time
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import call
from test_fix_f import finish_batch, server, tool
from test_qa_blind_fixes import make_bundle
from test_worker_plane import FakeAsb, done, notif

from dot_bridge import agent_spec, dot_limits, dots_workers, model_health
from dot_bridge import asb as asb_module
from dot_bridge.agent_spec import DEFAULT_MODEL
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.asb import AsbTurnDriver
from dot_bridge.errors import AsbRpcError

SECOND = "gpt-6.4-astra"
ROWS = [dict(CATALOG[0], slug=slug) for slug in (DEFAULT_MODEL, SECOND, "gpt-6.2-sol")]
BEHAVIOURS = ["unscoped_replay", "old_turn_in_reply", "first_model_again", "scoped_replay"]


def error_for(model):
    return {
        "codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_OTHER"},
        "additionalDetails": "Original Codex error code: modelNotFound",
        "message": f"The '{model}' model is not supported when using Codex with a ChatGPT account.",
    }


class Service:
    """Refuses models by turn error, and keeps a thread busy with the refused turn for `closing` seconds."""

    def __init__(self, asb, behaviour, *, delay, closing=0.6, refused=(DEFAULT_MODEL,)):
        self.asb, self.behaviour, self.delay, self.closing = asb, behaviour, delay, closing
        self.refused = set(refused)
        self.ended = {}
        self.first = {}
        asb.add_user_message = self.add

    def later(self, seconds, thread, *events):
        def put():
            for event in events:
                self.asb.feed(thread).put(event)

        if seconds:
            timer = threading.Timer(seconds, put)
            timer.daemon = True
            timer.start()
        else:
            put()

    def failed(self, thread, turn, model, scoped=True):
        ids = {"turnId": turn} if scoped else {}
        return notif("error", threadId=thread, willRetry=False, error=error_for(model), **ids)

    def closed(self, thread, turn, model):
        end = dict(id=turn, status="TURN_STATUS_FAILED", error=error_for(model))
        self.asb.listed_turns.setdefault(thread, []).insert(0, end)
        self.ended[thread] = time.monotonic()
        return notif("turnCompleted", threadId=thread, turn=end)

    def add(self, thread, text, **kw):
        self.asb.turn_seq += 1
        turn, model = f"turn-{self.asb.turn_seq}", kw["model"]
        self.asb.added.append({"thread": thread, "text": text, "turn": turn, **kw})
        busy = thread in self.first and thread not in self.ended
        if model in self.refused:
            self.first[thread] = turn, model
            self.later(0, thread, self.failed(thread, turn, model))
            timer = threading.Timer(self.closing, lambda: self.later(0, thread, self.closed(thread, turn, model)))
            timer.daemon = True
            timer.start()
        elif busy and self.behaviour == "old_turn_in_reply":
            turn, _ = self.first[thread]
        elif busy and self.behaviour == "first_model_again":
            self.later(self.delay, thread, self.failed(thread, turn, self.first[thread][1]))
        else:
            if thread in self.first and "replay" in self.behaviour:
                old, stale = self.first[thread]
                self.later(self.delay, thread, self.failed(thread, old, stale, scoped="unscoped" not in self.behaviour))
            text_event = notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="ok")
            self.later(self.delay + 0.1, thread, text_event, done(thread, turn))
        started = "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_STARTED"
        return {"turn": {"id": turn}, "admissionOutcome": started}


@pytest.fixture
def team(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    bundle = make_bundle(FakeAsb())
    bundle.backend.get_wham_models = Mock(return_value={"models": ROWS})
    d = server(tmp_path, bundle, result_root=tmp_path)
    home = d.team.root.parent.parent
    write_auth_json(home)
    bundle.ledger = AnalyticsLedger(home)
    yield d, bundle.asb, home
    d.close()


def models(asb):
    return [turn["model"] for turn in asb.added]


def refused(home):
    return set(model_health.refused_models(home))


@pytest.mark.parametrize("delay", [0, 0.3], ids=["with_the_reply", "later"])
@pytest.mark.parametrize("behaviour", BEHAVIOURS)
def test_the_second_model_answers_after_the_refusal_of_the_default(team, behaviour, delay):
    d, asb, home = team
    Service(asb, behaviour, delay=delay)
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    result = tool(d, "result", name="job", turn=1, verbose=True)["structuredContent"]
    assert (result["status"], result["text"]) == ("completed", "ok"), result
    assert (result["requested_model"], result["effective_model"]) == (DEFAULT_MODEL, SECOND)
    assert models(asb) == [DEFAULT_MODEL, SECOND]
    assert refused(home) == {DEFAULT_MODEL}
    # The second model has a fork of its own, and the refused one is archived.
    first, second = (turn["thread"] for turn in asb.added)
    assert first != second and asb.archived == [first]
    assert result["attempts"] == 2
    closed = call(d, "close", name="job", discard_unread=True)
    assert closed["remote_archive"] == "confirmed" and asb.archived == [first, second]


@pytest.mark.parametrize("behaviour", BEHAVIOURS[:3])
def test_each_worker_of_a_batch_gets_its_own_second_fork(team, behaviour):
    d, asb, home = team
    Service(asb, behaviour, delay=0.2)
    call(d, "spawn", name="team", assignments=[dict(name=n, prompt=n) for n in ("one", "two")])
    finish_batch(d, "team")
    for name in ("one", "two"):
        assert call(d, "result", name=name, turn=1)["effective_model"] == SECOND
    # A member that starts after the first refusal takes the second model at once, on its unused fork.
    threads = [{t["thread"] for t in asb.added if t["model"] == model} for model in (DEFAULT_MODEL, SECOND)]
    assert len(threads[1]) == 2 and not threads[0] & threads[1] and refused(home) == {DEFAULT_MODEL}
    call(d, "close", name="team", discard_unread=True)
    assert sorted(asb.archived) == sorted({turn["thread"] for turn in asb.added})


@pytest.mark.parametrize("behaviour", BEHAVIOURS)
def test_a_follow_up_keeps_its_thread_and_waits_for_the_end_of_the_refused_turn(team, behaviour):
    d, asb, home = team
    service = Service(asb, behaviour, delay=0.2, refused=())
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    service.refused = {DEFAULT_MODEL}
    call(d, "send", name="job", message="again")
    finish_batch(d, "job", 2)
    result = tool(d, "result", name="job", turn=2)["structuredContent"]
    assert (result["status"], result["effective_model"]) == ("completed", SECOND), result
    assert models(asb) == [DEFAULT_MODEL, DEFAULT_MODEL, SECOND]
    assert len({turn["thread"] for turn in asb.added}) == 1 and refused(home) == {DEFAULT_MODEL}


def test_a_follow_up_ends_with_the_refusal_while_the_turn_stays_open(team, monkeypatch):
    d, asb, home = team
    monkeypatch.setattr(dots_workers, "SETTLE_S", 0.5)
    service = Service(asb, "old_turn_in_reply", delay=0, closing=30, refused=())
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    service.refused = {DEFAULT_MODEL}
    call(d, "send", name="job", message="again")
    finish_batch(d, "job", 2)
    result = tool(d, "result", name="job", turn=2)["structuredContent"]
    assert result["error_code"] == "model_unavailable" and models(asb) == [DEFAULT_MODEL, DEFAULT_MODEL]
    # The next message goes to the model that its receipt names.
    service.closing = 0
    receipt = call(d, "send", name="job", message="once more")
    finish_batch(d, "job", 3)
    ran = call(d, "result", name="job", turn=3)
    assert receipt["model"] == receipt["effective_model"] == ran["effective_model"] == models(asb)[-1] == SECOND


def test_a_refusal_for_another_model_is_never_stored(team):
    d, asb, home = team
    asb.script = lambda thread, turn, text: [
        notif("error", threadId=thread, turnId=turn, willRetry=False, error=error_for(DEFAULT_MODEL))
    ]
    call(d, "spawn", name="job", prompt="work", model=SECOND)
    finish_batch(d, "job")
    result = tool(d, "result", name="job", turn=1, verbose=True)["structuredContent"]
    assert result["error_code"] == "model_unavailable" and refused(home) == set()
    assert DEFAULT_MODEL in result["error"] and SECOND in result["error"] and "Send the work again" in result["error"]
    asb.script = lambda thread, turn, text: [
        notif("error", threadId=thread, turnId=turn, willRetry=False, error=error_for(SECOND))
    ]
    call(d, "spawn", name="own", prompt="work", model=SECOND)
    finish_batch(d, "own")
    assert refused(home) == {SECOND}


def test_the_detail_names_the_refusal(team):
    d, asb, home = team
    asb.script = lambda thread, turn, text: [
        notif("error", threadId=thread, turnId=turn, willRetry=False, error=error_for(SECOND))
    ]
    call(d, "spawn", name="job", prompt="work", model=SECOND)
    finish_batch(d, "job")
    result = tool(d, "result", name="job", turn=1, verbose=True)["structuredContent"]
    row = [r for r in AnalyticsLedger(home).read_records() if r.get("error_code") == "model_unavailable"][-1]
    assert row["error_detail"] == result["error_detail"] == f"modelNotFound: the service refused {SECOND}"


def test_a_follow_up_runs_on_the_model_of_its_receipt(team):
    d, asb, home = team
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    key = dot_limits.scope(home)
    model_health.observe(home, key, DEFAULT_MODEL, accepted=False)
    receipt = call(d, "send", name="job", message="again", request_key="two")
    finish_batch(d, "job", 2)
    ran = call(d, "result", name="job", turn=2)
    assert receipt["model"] == receipt["effective_model"] == ran["effective_model"] == models(asb)[-1] == SECOND
    assert receipt["requested_model"] == ran["requested_model"] == DEFAULT_MODEL
    again = call(d, "send", name="job", message="again", request_key="two")
    assert again["replayed"] and again["turn"] == 2


def test_a_failed_second_fork_leaves_nothing_behind(team, monkeypatch):
    d, asb, home = team
    Service(asb, "old_turn_in_reply", delay=0)
    fork = asb.fork_thread

    def once(*args, **kwargs):
        if asb.added:
            raise AsbRpcError("refused", status_code=400, rpc_code="3", method="Fork")
        return fork(*args, **kwargs)

    monkeypatch.setattr(asb, "fork_thread", once)
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    result = tool(d, "result", name="job", turn=1, verbose=True)["structuredContent"]
    assert result["status"] == "failed" and result["submission"] == "rejected" and result["attempts"] == 2, result
    assert result["remote_turn_created"] is False and models(asb) == [DEFAULT_MODEL]
    assert result["remote_thread_created"] is False and result["remote_archive"] == "not_needed"
    # The first fork is archived, so the next message starts a new worker.
    monkeypatch.setattr(asb, "fork_thread", fork)
    call(d, "send", name="job", message="more")
    finish_batch(d, "job", 2)
    assert call(d, "result", name="job", turn=2)["effective_model"] == SECOND
    closed = call(d, "close", name="job", discard_unread=True)
    assert closed["name_free"] and asb.archived == [turn["thread"] for turn in asb.added], closed


def test_a_refused_archive_never_stops_the_second_model(team):
    d, asb, home = team
    Service(asb, "scoped_replay", delay=0)
    archive, refusals = asb.archive_thread, []

    def refuse(thread):
        if len(refusals) < 2:
            refusals.append(thread)
            raise AsbRpcError("The turn is still ending.", status_code=409, rpc_code="FAILED_PRECONDITION")
        return archive(thread)

    asb.archive_thread = refuse
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    result = call(d, "result", name="job", turn=1)
    assert (result["status"], result["effective_model"]) == ("completed", SECOND)
    first, second = (turn["thread"] for turn in asb.added)
    assert first in refusals and first not in asb.archived
    # The janitor archives it later, and the running worker stays.
    pool = d.team._pool
    real = pool.clock
    for later in (600, 1200):
        pool.clock = lambda later=later: real() + later
        pool.janitor_pass()
    assert asb.archived == [first]
    asb.archive_thread = archive
    assert call(d, "close", name="job", discard_unread=True)["remote_archive"] == "confirmed"
    assert asb.archived == [first, second]


def test_a_follow_up_never_waits_for_the_catalog_under_the_team_lock(team):
    d, asb, home = team
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    model_health.observe(home, dot_limits.scope(home), DEFAULT_MODEL, accepted=False)
    (home / "models_cache.json").write_text(json.dumps({"models": ROWS}))
    d.team._models._rows.clear()
    fetching, answer = threading.Event(), threading.Event()

    def slow(*args, **kwargs):
        fetching.set()
        answer.wait(10)
        return {"models": ROWS}

    d.team.clients().backend.get_wham_models = slow
    threading.Timer(3, answer.set).start()
    start = time.monotonic()
    receipt = call(d, "send", name="job", message="again")
    call(d, "list")
    assert time.monotonic() - start < 2 and receipt["model"] == SECOND
    answer.set()
    finish_batch(d, "job", 2)
    assert call(d, "result", name="job", turn=2)["effective_model"] == SECOND == models(asb)[-1]


def test_a_worker_on_the_former_default_moves_on_in_its_first_follow_up(team):
    d, asb, home = team
    former = agent_spec.FORMER_DEFAULT_MODEL
    d.team.clients().backend.get_wham_models.return_value = {"models": [dict(ROWS[0], slug=former), *ROWS]}
    service = Service(asb, "scoped_replay", delay=0, closing=0.1, refused=())
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    with d.team.lock:
        row = d.team._load(d.team._path("job"))
        d.team._save(json.loads(json.dumps(row).replace(DEFAULT_MODEL, former)))
    service.refused = {former}
    call(d, "send", name="job", message="more")
    finish_batch(d, "job", 2)
    result = tool(d, "result", name="job", turn=2)["structuredContent"]
    assert result["status"] == "completed", result
    assert (result["requested_model"], result["effective_model"]) == (former, DEFAULT_MODEL)
    assert models(asb)[-2:] == [former, DEFAULT_MODEL] and refused(home) == {former}


def test_the_refused_turn_is_no_queue_time(team):
    d, asb, home = team
    Service(asb, "scoped_replay", delay=0)
    add = asb.add_user_message

    def slow(*args, **kwargs):
        time.sleep(0 if asb.added else 1)
        return add(*args, **kwargs)

    asb.add_user_message = slow
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    result = tool(d, "result", name="job", turn=1, verbose=True)["structuredContent"]
    assert result["queue_ms"] < 900 and result["latency"]["setup_ms"] >= 900, result["latency"]


USAGE_LIMIT = {
    "codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"},
    "message": "You have hit your usage limit.",
}


def drive(asb, home, events, listed, *, idle, limit=20):
    """One turn on the driver alone. `listed(turn, age)` is its row in the list of turns, or None."""
    looks, start = [], time.monotonic()

    def list_turns(thread, **kwargs):
        looks.append(time.monotonic() - start)
        row = listed(asb.added[-1]["turn"], looks[-1])
        return {"data": {"values": [row] if row else []}}

    asb.list_turns = list_turns
    asb.script = events
    driver = AsbTurnDriver(asb, "fork-x", drift_home=home, turn_timeout_s=limit, idle_timeout_s=idle)
    driver.limit_scope = dot_limits.scope(home)
    driver.start("hi", model=SECOND, effort="low")
    driver.wait(limit)
    return driver, time.monotonic() - start, looks


def failed_turn(turn, error):
    return dict(id=turn, status="TURN_STATUS_FAILED", error=error)


def test_an_error_without_a_turn_id_is_checked_again_soon(team, monkeypatch):
    d, asb, home = team
    monkeypatch.setattr(asb_module, "_REOPEN_S", 0.3)
    driver, took, _ = drive(
        asb,
        home,
        lambda thread, turn, text: [notif("error", threadId=thread, willRetry=False, error=USAGE_LIMIT)],
        lambda turn, age: failed_turn(turn, USAGE_LIMIT) if age > 1 else None,
        idle=8,
    )
    assert driver.error_code == "usage_limit_exceeded" and took < 4


def test_an_error_that_no_list_confirms_keeps_its_code(team, monkeypatch):
    d, asb, home = team
    monkeypatch.setattr(asb_module, "_REOPEN_S", 0.1)
    for error, code in (
        (USAGE_LIMIT, "usage_limit_exceeded"),
        (dict(error_for("m"), message="no"), "model_unavailable"),
    ):
        driver, _, _ = drive(
            asb,
            home,
            lambda thread, turn, text, error=error: [notif("error", threadId=thread, willRetry=False, error=error)],
            lambda turn, age: None,
            idle=0.3,
        )
        assert driver.error_code == code
    assert not driver.upstream_error.proven and refused(home) == set()


def test_a_burst_of_errors_without_a_turn_id_makes_one_lookup(team):
    d, asb, home = team

    def events(thread, turn, text):
        noise = [notif("error", threadId=thread, willRetry=False, error=USAGE_LIMIT)] * 20
        return [*noise, notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="ok"), done(thread, turn)]

    def running(turn, age):
        time.sleep(0.1)
        return dict(id=turn, status="TURN_STATUS_IN_PROGRESS")

    driver, _, looks = drive(asb, home, events, running, idle=8)
    assert (driver.status, driver.text) == ("completed", "ok") and len(looks) == 1
