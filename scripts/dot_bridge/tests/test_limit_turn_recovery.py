# SPDX-License-Identifier: 0BSD
"""An admitted turn loses its reader during a usage limit."""

import httpx
import pytest

from test_pool_recovery import (
    Client,
    COMPLETED,
    FAILED,
    INTERRUPTED,
    LIMIT,
    PATH,
    RPC_METHODS,
    TOKEN,
    AsbRpcError,
    h as h,
    intents,
    replay,
)


def cut_at_limit(h, client, monkeypatch):
    h.service.steps = 0

    def partial(turn):
        turn["row"]["error"] = LIMIT
        h.asb.feed(turn["thread"]).put(h.service.text(turn, "partial answer"))

    with monkeypatch.context() as patch:
        patch.setattr(h.service, "step", partial)
        headers = {**client.headers, "Authorization": "Bearer " + TOKEN}
        with httpx.stream("POST", h.base + PATH, json=client.body, headers=headers) as response:
            assert response.status_code == 200
            assert any("partial answer" in line for line in response.iter_lines())
        assert h.log(1)[0]["status"] == 499
    if not h.server.state.dot_pool:
        (marker,) = (h.home / ".dot_bridge" / "replay" / "detached").glob("?" * 64)
        home, key = h.home, marker.read_text()
    else:
        (intent,) = intents(h).values()
        home = next(m.profile.codex_home for m in h.members if m.account == intent["account"])
        key = intent["receipt_key"]
    # The 499 log precedes receipt release. Status intentionally skips a busy writer.
    root = home / ".dot_bridge" / "replay"
    with replay.owned(root, key, wait=replay.GUARD_WAIT_S):
        receipt = replay.Receipt(root / (key + ".json"))
        assert receipt.detached()
    return h.service.running()[0], home, receipt


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("status", [INTERRUPTED, FAILED, "TURN_STATUS_CANCELLED", COMPLETED])
def test_repeat_of_ended_limit_turn(h, monkeypatch, status, restart):
    client = Client(h).say()
    turn, _, _ = cut_at_limit(h, client, monkeypatch)
    turn["row"]["status"] = status
    if status == COMPLETED:
        turn["row"]["items"] = [{"agentMessage": {"text": "original answer"}}]
    if restart:
        h.restart()
    reply = client.post()
    assert reply, client.stuck()
    assert reply["output_text"] == ("original answer" if status == COMPLETED else "finished after 0")
    assert client.post()["id"] == reply["id"]
    assert len(h.asb.added) == (1 if status == COMPLETED else 2)
    assert client.say().post()["output_text"] == "finished after 0"


@pytest.mark.parametrize("status", [INTERRUPTED, "TURN_STATUS_IN_PROGRESS"])
def test_end_racing_failed_precondition(h, monkeypatch, status):
    client = Client(h).say()
    turn, _, _ = cut_at_limit(h, client, monkeypatch)
    h.restart()
    stops = []

    def too_late(thread, turn_id=None):
        assert (thread, turn_id) == (turn["thread"], turn["row"]["id"])
        stops.append(turn_id)
        turn["row"]["status"] = status
        raise AsbRpcError("race", method=RPC_METHODS["INTERRUPT_TURN"], rpc_code="FAILED_PRECONDITION")

    monkeypatch.setattr(h.asb, "interrupt_turn", too_late)
    reply = client.say().post()
    assert stops == [turn["row"]["id"]]
    if status == INTERRUPTED:
        assert reply and reply["output_text"] == "finished after 0", client.stuck()
        assert len(h.asb.added) == 2
    else:
        assert reply is None and len(h.asb.added) == 1
        assert "still running after the stop request" in client.message
        assert "Run dot_bridge" in client.message


@pytest.mark.parametrize("advance", [False, True])
def test_resolve_interrupted_limit_turn(h, monkeypatch, advance):
    client = Client(h).say()
    turn, home, receipt = cut_at_limit(h, client, monkeypatch)
    turn["row"]["status"] = INTERRUPTED
    assert replay.resolve(home, receipt.reference(), h.asb)["status"] == "retired"
    h.restart()
    if advance:
        client.say()
    reply = client.post()
    assert reply and reply["output_text"] == "finished after 0", client.stuck()
    assert len(h.asb.added) == 2


def test_changed_turn_header_checks_the_ended_turn_immediately(h, monkeypatch):
    client = Client(h).say()
    turn, _, _ = cut_at_limit(h, client, monkeypatch)
    turn["row"]["status"] = INTERRUPTED
    monkeypatch.setattr("dot_bridge.provider_bridge.UNCERTAIN_S", 900)
    client.headers["Idempotency-Key"] = "another-try"
    answer = client.post()
    assert answer and answer["output_text"] == "finished after 0", client.stuck()
    assert len(h.asb.added) == 2


def test_same_request_after_status_settled_the_turn(h, monkeypatch):
    client = Client(h).say()
    turn, home, _ = cut_at_limit(h, client, monkeypatch)
    turn["row"]["status"] = INTERRUPTED
    assert replay.status(home, h.asb)["retired"] == 1
    reply = client.post()
    assert reply and reply["output_text"] == "finished after 0", client.stuck()
    assert len(h.asb.added) == 2


@pytest.mark.parametrize("advance", [True, False])
def test_ended_turn_on_limited_member_moves_to_open_member(h, monkeypatch, advance):
    from test_pool_recovery import dot_limits, typed

    client = Client(h).say()
    client.headers["X-Dot-Bridge-Limit-Wait"] = "0"
    turn, home, _ = cut_at_limit(h, client, monkeypatch)
    turn["row"]["status"] = INTERRUPTED
    dot_limits.remember_worker(home, typed("limit"), turn=turn["row"]["id"])
    h.service.limited.add(h.where()[0])
    from dot_bridge.worker_plane import DotWorkerLimitError

    h.refuse["a"] = lambda: DotWorkerLimitError("No new worker on this account.")
    if advance:
        client.say()
    answer = client.post()
    assert answer and answer["output_text"] == "finished after 0", client.stuck()
    assert h.where() == ["a", "b"]


def test_disconnect_while_pool_waits_for_the_limit(h, monkeypatch):
    from test_pool_recovery import dot_limits, typed

    client = Client(h).say()
    client.headers["X-Dot-Bridge-Limit-Wait"] = "1"
    peer = h.members[1].profile.codex_home
    dot_limits.remember_worker(peer, typed("limit"), turn="prior")
    h.service.steps = 0

    def limit_during_turn(turn):
        turn["row"]["error"] = LIMIT
        h.asb.feed(turn["thread"]).put(typed("limit"))

    with monkeypatch.context() as patch:
        patch.setattr(h.service, "step", limit_during_turn)
        headers = {**client.headers, "Authorization": "Bearer " + TOKEN}
        with httpx.stream("POST", h.base + PATH, json=client.body, headers=headers, timeout=15) as response:
            assert response.status_code == 200
            assert any(line.startswith(": dot-bridge waiting") for line in response.iter_lines())
        assert h.log(1)[-1]["status"] == 499
    (turn,) = h.service.turns.values()
    turn["row"]["status"] = INTERRUPTED
    h.restart()
    dot_limits.remember_success(peer, dot_limits.scope(peer))
    assert not dot_limits.blocked(dot_limits.member_evidence(peer))
    answer = client.post()
    assert answer and answer["output_text"] == "finished after 0", client.stuck()
    assert client.post()["id"] == answer["id"]
    assert client.say().post()["output_text"] == "finished after 0"
    assert h.where() == ["a", "b", "b"]


@pytest.mark.parametrize("settled", ["attach", "status", "resolve"])
@pytest.mark.parametrize("restart", [False, True])
def test_direct_limit_repeat(h, monkeypatch, settled, restart):
    h.config.pop("dot_pool")
    h.restart()
    assert not h.server.state.dot_pool
    client = Client(h).say()
    turn, home, receipt = cut_at_limit(h, client, monkeypatch)
    turn["row"]["status"] = INTERRUPTED
    if settled == "resolve":
        replay.resolve(home, receipt.reference(), h.asb)
    if settled == "status":
        assert replay.status(home, h.asb)["retired"] == 1
    if restart:
        h.restart()
    answer = client.post()
    assert answer and answer["output_text"] == "finished after 0", (client.failures, client.message)
    assert client.post()["id"] == answer["id"]
    assert len(h.asb.added) == 2
    assert client.say().post()["output_text"] == "finished after 0"
    assert len(h.asb.added) == 3
