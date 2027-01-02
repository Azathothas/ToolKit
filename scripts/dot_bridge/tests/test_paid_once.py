# SPDX-License-Identifier: 0BSD
# ruff: noqa: F811
"""With a credit order no message is paid twice: if the first credits may have worked for it, no others take it."""

import threading
import time

import httpx
import pytest
from provider_harness import TOKEN
from test_codex_reserve import CODEX, DOT_MODEL, clock, h, quota_end, reserve  # noqa: F401
from test_limit_wait import PATH, until
from test_pool_fallback import SEEN, record_limits
from test_worker_plane import done, notif, tool_req

from dot_bridge import codex_limits, replay
from dot_bridge.affinity import Affinity
from dot_bridge.asb import RPC_METHODS
from dot_bridge.errors import AsbRpcError, BridgeError
from dot_bridge.pool_credits import Ordered, PayerKept

ORDERS = ["dot,codex", "codex,dot"]
TOOLS = [dict(type="function", name="exec_command", parameters=dict(type="object"))]


@pytest.fixture(autouse=True)
def short(monkeypatch):
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 2.0)
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 0.5)


@pytest.fixture(params=["pool", "one profile"])
def gateway(request, reserve, tmp_path):
    """`start(order)` begins with this credit order. `limit(credits)` closes them for each account."""
    r = reserve
    r.pooled = request.param == "pool"

    def answer(thread, turn, text):
        r.turns.append(("one", "codex" if thread.startswith("prewarm") else "dot"))
        return [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="OK", itemId="m"),
            done(thread, turn),
        ]

    if not r.pooled:
        r.h.asb.script = answer

    def start(order):
        r.h.stop()
        r.h.config.update(codex_models=(), credits=order, limit_wait_seconds=0)
        if not r.pooled:
            r.h.config.update(dot_pool=None)
        r.shares.set(*CODEX, 20, None)
        r.h.start()

    def homes():
        return [tmp_path / "a", tmp_path / "b"] if r.pooled else [r.h.home]

    def limit(credits):
        for home in homes():
            if credits == "codex":
                codex_limits.remember(home, codex_limits._stamp(time.time() + 3600))
            else:
                record_limits(home.parent, [home.name])

    r.start, r.limit = start, limit
    return r


def post(r, text="once only", key=None, stream=False, thread="one", **body):
    items = text if isinstance(text, list) else [words(text)]
    head = {"x-dot-bridge-limit-wait": "0", **({"thread-id": thread} if thread else {})}
    if key:
        head["idempotency-key"] = key
    return r.h.post(PATH, dict(model=DOT_MODEL, input=items, stream=stream, **body), head)


def words(text):
    return dict(type="message", role="user", content=[dict(type="input_text", text=text)])


def payers(r):
    return [credits for _, credits in r.turns]


def insist(r, seconds=6, **options):
    """The client sends it again until the time is over, longer than the pool needs to give the lost turn up."""
    end, replies = time.monotonic() + seconds, []
    while time.monotonic() < end:
        replies.append(post(r, **options))
        time.sleep(0.5)
    return replies


def lose_first(r, *, shown=False, taken=True):
    send, lost = r.h.asb.add_user_message, []

    def lose(*args, **kwargs):
        if lost:
            return send(*args, **kwargs)
        lost.append(1)
        if taken:
            send(*args, **kwargs)
            row = r.h.asb.added[-1]
            if shown:
                r.h.asb.listed_turns[row["thread"]] = [dict(id=row["turn"], status="TURN_STATUS_IN_PROGRESS")]
        raise AsbRpcError("no reply", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=504)

    r.h.asb.add_user_message = lose


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("key", ["k", None], ids=["with a key", "without a key"])
@pytest.mark.parametrize("shown", [True, False], ids=["the list shows it", "the list is empty"])
def test_a_lost_answer_is_not_paid_again_by_others(gateway, order, key, shown):
    """Dot ran the message, its answer was lost, and Dot met its limit. The repeat began on the other credits."""
    r, first = gateway, order.partition(",")[0]
    r.start(order)
    lose_first(r, shown=shown)
    post(r, key=key)
    r.limit(first)
    replies = insist(r, key=key)
    assert set(payers(r)) == {first}, payers(r)
    assert all(x.status_code != 200 for x in replies)
    assert post(r, "another message", thread="two").status_code == 200  # The others take what is new.
    assert payers(r)[-1] != first


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("thread", ["one", None], ids=["a conversation", "no conversation"])
def test_a_gateway_that_dies_in_between_changes_nothing(gateway, order, thread):
    r, first = gateway, order.partition(",")[0]
    r.start(order)
    lose_first(r)
    post(r, thread=thread)
    r.h.stop()
    r.limit(first)
    r.h.start()
    insist(r, thread=thread)
    assert set(payers(r)) == {first}, payers(r)


@pytest.mark.parametrize("order", ORDERS)
def test_an_order_without_the_first_credits_does_not_take_it_either(gateway, order):
    """The operator takes the first credits out of the order after the answer was lost."""
    r, (first, _, second) = gateway, order.partition(",")
    r.start(order)
    lose_first(r)
    post(r)
    r.start(second)
    replies = insist(r)
    assert set(payers(r)) == {first}, payers(r)
    if not r.pooled or first == "codex":
        assert "may have worked on this message already" in replies[-1].text


@pytest.mark.parametrize("order", ORDERS)
def test_a_client_that_left_in_the_middle_is_not_paid_again_by_others(gateway, order):
    """It read the first words. The turn went on to its end, and nobody got the answer."""
    r, first, go_on = gateway, order.partition(",")[0], threading.Event()
    r.start(order)
    asb, answer = r.h.asb, r.h.asb.script

    def script(thread, turn, text):
        answer(thread, turn, text)

        def late():
            go_on.wait(20)
            asb.feed(thread).put(done(thread, turn))

        threading.Thread(target=late, daemon=True).start()
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="working", itemId="m")]

    asb.script = script
    body = dict(model=DOT_MODEL, input=[words("once only")], stream=True)
    head = {"x-dot-bridge-limit-wait": "0", "Authorization": f"Bearer {TOKEN}"}
    with httpx.stream("POST", r.h.base + PATH, json=body, headers=head, timeout=20) as reply:
        for piece in reply.iter_text():
            if "working" in piece:
                break
    go_on.set()
    until(lambda: r.h.log(1)[-1].get("outcome"), 15)
    time.sleep(0.5)
    asb.script = answer
    r.limit(first)
    insist(r, 2, thread=None)
    assert set(payers(r)) == {first}, payers(r)


def ends_with_the_limit(r, first, items=None):
    """Each turn of the first credits ends with the typed limit, and the list shows `items` of it."""
    answer = r.h.asb.script

    def ended(thread, turn, text):
        out = answer(thread, turn, text)
        if r.turns[-1][1] != first:
            return out
        r.h.asb.listed_turns[thread] = [dict(id=turn, status="TURN_STATUS_FAILED")]
        return quota_end(thread, turn)

    r.h.asb.script = ended
    r.h.asb.list_items = lambda thread, turn_id=None, **kw: {"items": items or [SEEN]}


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("key", ["k", None], ids=["with a key", "without a key"])
def test_a_turn_that_did_nothing_lets_the_others_go_on(gateway, order, key):
    r, (first, _, second) = gateway, order.partition(",")
    r.start(order)
    ends_with_the_limit(r, first)
    reply = post(r, key=key)
    assert reply.status_code == 200, reply.text
    assert payers(r) == [first] * (2 if r.pooled else 1) + [second]


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("key", ["k", None], ids=["with a key", "without a key"])
def test_a_turn_that_may_have_worked_stays_with_its_payer(gateway, order, key):
    r, first = gateway, order.partition(",")[0]
    r.start(order)
    ends_with_the_limit(r, first, items=[SEEN, {"reasoning": {}}])
    reply = post(r, key=key)
    assert reply.status_code != 200
    insist(r, 2, key=key)
    assert set(payers(r)) == {first}, payers(r)


@pytest.mark.parametrize("order", ORDERS)
def test_a_lost_tool_result_stays_with_its_turn(gateway, order):
    r, first = gateway, order.partition(",")[0]
    r.start(order)
    answer = r.h.asb.script

    def calls(thread, turn, text):
        answer(thread, turn, text)
        return [tool_req(thread, turn, "r" + turn, "local__exec_command", {"cmd": "x"})]

    r.h.asb.script = calls
    call = post(r, tools=TOOLS).json()["output"][-1]
    assert call["type"] == "function_call"
    r.h.asb.script = answer
    r.h.stop()  # Its worker is gone with the gateway, and the turn can still be open.
    r.limit(first)
    r.h.start()
    result = dict(type="function_call_output", call_id=call["call_id"], output="done")
    insist(r, text=[words("once only"), call, result], tools=TOOLS)
    assert set(payers(r)) == {first}, payers(r)


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("key", ["k", None], ids=["with a key", "without a key"])
def test_a_message_that_never_left_goes_to_the_others(gateway, order, key, monkeypatch):
    """No worker could begin, so nobody did this work. It stayed with the credits that are full now."""
    r, (first, _, second) = gateway, order.partition(",")
    r.start(order)

    def refused(*args, **kwargs):
        raise AsbRpcError("no worker", method=RPC_METHODS["FORK"], status_code=503)

    with monkeypatch.context() as patch:
        patch.setattr(r.h.asb, "fork_thread", refused)
        patch.setattr(r.h.asb, "prewarm", refused)
        assert post(r, key=key).status_code != 200
    assert not r.turns
    r.limit(first)
    reply = post(r, key=key)
    assert reply.status_code == 200, reply.text
    assert payers(r) == [second]


def test_the_same_words_after_an_answer_are_a_new_message(gateway, tmp_path):
    from test_credit_order import lines_of_payers

    r = gateway
    r.start("dot,codex")
    assert post(r, thread=None).status_code == 200
    until(lambda: not lines_of_payers(tmp_path))  # Its line goes away after the answer went out.
    r.limit("dot")
    assert post(r, thread=None).status_code == 200
    assert payers(r) == ["dot", "codex"]


def test_half_an_answer_is_work(gateway):
    r = gateway
    r.start("dot,codex")
    answer = r.h.asb.script

    def half(thread, turn, text):
        answer(thread, turn, text)
        return [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="HALF", itemId="m"),
            *quota_end(thread, turn),
        ]

    r.h.asb.script = half
    post(r, stream=True)
    r.h.asb.script = answer
    insist(r, 2, stream=True)
    assert set(payers(r)) == {"dot"}


def test_two_gateways_cannot_both_send_it_to_different_credits(tmp_path):
    """Both asked before either had sent it. The second one is refused at its own line."""
    first, second = (Ordered(Affinity(tmp_path / "pool"), "message", 3600) for _ in range(2))
    assert first.payer() is None and second.payer() is None
    first.submit("one", "dot")
    with pytest.raises(PayerKept):
        second.submit("two", "codex")
    second.submit("three", "dot")  # The same credits are no second payer.
    second.refused("three")
    assert second.payer() == "dot", "the line of the other gateway stays"
    second.refused("one")
    assert second.payer() == "dot", "only its own gateway knows that nothing began"
    first.refused("one")
    assert first.payer() is None


def test_a_refused_repeat_leaves_the_line_of_the_first_try(tmp_path):
    first = Ordered(Affinity(tmp_path / "pool"), "message", 3600)
    first.submit("key", "dot")
    repeat = Ordered(Affinity(tmp_path / "pool"), "message", 3600)
    repeat.submit("key", "dot")
    repeat.refused("key")
    assert repeat.payer() == "dot"


def test_a_call_binds_whoever_brings_its_result(tmp_path):
    store = Affinity(tmp_path / "pool")
    first = Ordered(store, "message", 3600)
    first.submit("turn", "dot")
    first.paused("turn", ["call"])
    result = Ordered(store, "message with its result", 3600, ["call"])
    assert result.payer() == "dot" and result.attempt() == "turn"
    result.submit("turn", "dot")
    result.refused("turn")  # The result did not arrive, and the turn still waits for it.
    assert result.payer() == first.payer() == "dot"
    result.forget("turn")
    assert result.payer() is None and first.payer() is None


def test_what_nobody_can_read_lets_nobody_else_pay(tmp_path):
    marks = Ordered(Affinity(tmp_path / "pool"), "message", 3600)
    marks.store.path.unlink()
    marks.store.path.write_bytes(b"no database" * 100)
    assert marks.payer() == "dot"
    with pytest.raises(BridgeError):
        marks.submit("one", "codex")
