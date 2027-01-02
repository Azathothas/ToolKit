# SPDX-License-Identifier: 0BSD
"""Both ends of a pooled HTTP request die while the service keeps the turn."""

import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import httpx
import psutil
import pytest
from provider_harness import ANSWER_S
from test_limit_wait import until
from test_pool_recovery import PATH, TOKEN, h as h, lost
from test_two_gateways import client, two as two

from dot_bridge import replay
from dot_bridge.errors import AsbRpcError, BridgeError
from dot_bridge.gateway_share import CODEX
from dot_bridge.upstream import current_deadline


@pytest.mark.parametrize("at", ["submission", "completed", "running", "delivery", "unlisted"])
def test_power_cut(two, monkeypatch, at):
    gateways = two(deadline=900, codex=True)
    gateways.shares.set(*CODEX, 1, None)
    service = gateways.service
    one = client(gateways, 1)
    one.body["model"] = "gpt-6.3-astra"
    one.say()
    delivery = at == "delivery"
    service.steps = int(delivery)
    if delivery:
        assert one.take(one.send(30))
    service.silent = True
    arrived, release = threading.Event(), threading.Event()
    method = "respond_server_request" if delivery else "add_user_message"
    send = getattr(service.asb, method)

    def hold_reply(*args, **kwargs):
        result = send(*args, **kwargs)
        arrived.set()
        if at in ("submission", "unlisted", "delivery"):
            release.wait(60)
        return result

    monkeypatch.setattr(service.asb, method, hold_reply)
    script = "import httpx,json,sys; httpx.post(**json.load(sys.stdin),timeout=90)"
    with subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, text=True) as caller:
        try:
            json.dump(
                dict(
                    url=gateways.base + PATH, json=one.body, headers=one.headers | {"Authorization": "Bearer " + TOKEN}
                ),
                caller.stdin,
            )
            caller.stdin.close()
            assert arrived.wait(30), gateways.log()
            if at in ("completed", "running"):

                def admitted():
                    return any(
                        replay.Receipt(p).data.get("state") == "active"
                        for name in "ab"
                        for p in (gateways.root / name / ".dot_bridge/replay").glob("?" * 64 + ".json")
                    )

                until(admitted, 30)
            children = psutil.Process(gateways.proc.pid).children(recursive=True)
            for child in psutil.Process(caller.pid).children(recursive=True):
                child.kill()
            caller.kill()
            gateways.proc.kill()
            for child in children:
                if child.is_running():
                    child.kill()
            gateways.proc.wait()
        finally:
            caller.kill()
            release.set()
    if at != "running":
        service.wake(old=True)
        until(lambda: not service.running(), 30)
    gateways.start()
    if at == "unlisted":
        service.unlisted = True
        for _ in range(3):
            assert one.post() is None
            status, _, delay = one.failures[-1]
            assert status == 503 and int(delay) > 0, (one.failures, one.message)
            time.sleep(int(delay))
        service.unlisted = False
    if at == "running":
        with ThreadPoolExecutor(1) as pool:
            answer = pool.submit(one.post)
            until(lambda: gateways.remote.reading(gateways.workers()[0].pid), 30)
            service.wake(old=True)
            reply = answer.result()
    else:
        reply = one.post()
    assert reply and reply["output_text"] == f"finished after {int(delivery)}", (one.failures, one.message)
    assert len(gateways.turns("a") + gateways.turns("b")) == 1
    assert len(service.offered) == len(service.taken) == int(delivery)


def pooled_request(h):
    h.stop()
    h.config.update(allow_codex_credits=True, codex_models=("gpt-6.3-astra",), force_plane=None)
    h.start()
    h.server.state.shares.set(*CODEX, 1, None)
    one = client(h, 1).say()
    one.body["model"] = "gpt-6.3-astra"
    h.service.steps = 0
    return one


@pytest.mark.parametrize("outage", [False, True])
def test_resolve_renews_evidence_wait_without_repeating(h, monkeypatch, outage):
    one = pooled_request(h)
    one.body["stream"] = False
    lost(h, one)
    h.restart()
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 0)
    if outage:
        h.service.down = True
        assert one.post() is None and one.failures[-1][0] == 503
    clock = Mock(wraps=time)
    clock.time.return_value = time.time() + 120
    clock.monotonic.return_value = time.monotonic() + 120
    monkeypatch.setattr(replay, "time", clock)
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 60)
    assert one.post() is None and one.failures[-1][0] == 409
    command = one.message.split("dot_bridge ")[-1].rstrip(".").split()[:5]
    assert command[:-1] == ["--profile", "a", "replay", "resolve"], one.message
    home = h.members[0].profile.codex_home
    assert replay.resolve(home, command[-1], h.asb)["status"] == "recovery_requested"
    assert one.post() is None and one.failures[-1][0] == 503
    h.service.down = h.service.unlisted = False
    assert one.work() == "finished after 0"
    assert len(h.asb.added) == 1 and not h.asb.interrupts


@pytest.mark.parametrize("completed", [True, False])
def test_pooled_history_without_worker(h, completed, monkeypatch):
    one = pooled_request(h)
    lost(h, one, silent=not completed)
    h.restart()
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 0)
    h.service.unlisted = False
    if not completed:
        h.service.fail(1)
        h.service.silent = False

    def refuse_once():
        del h.refuse["a"]
        return BridgeError("Unavailable", code="worker_lost")

    h.refuse["a"] = refuse_once
    reply = one.post()
    assert reply and reply["output_text"] == "finished after 0", (one.failures, one.message)
    assert len(h.asb.added) == (1 if completed else 2)


@pytest.mark.parametrize("listed", ["at the first look", "only after the stop"])
def test_a_slow_list_of_turns_keeps_no_conversation_closed(h, monkeypatch, listed):
    """Seen live on 1 January: two workers were stopped in a turn, an hour before. Their service said "interrupted",
    but needed 1.8 s for it, and each look had 1 s or 2 s. Every retry got 409 recovery_wait_expired."""
    one = client(h, 1).say()
    h.service.steps, h.service.silent = 0, True
    home = h.members[0].profile.codex_home

    def receipts():
        return [replay.Receipt(p).data for p in (home / ".dot_bridge/replay").glob("?" * 64 + ".json")]

    script = "import httpx,json,sys; httpx.post(**json.load(sys.stdin),timeout=90)"
    with subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, text=True) as caller:
        try:
            headers = one.headers | {"Authorization": "Bearer " + TOKEN}
            json.dump(dict(url=h.base + PATH, json=one.body, headers=headers), caller.stdin)
            caller.stdin.close()
            until(lambda: any(r.get("phase") == "admitted" for r in receipts()), ANSWER_S)
        finally:  # The client leaves in the middle of the turn, whenever that has begun.
            for child in psutil.Process(caller.pid).children(recursive=True):
                child.kill()
            caller.kill()
    until(lambda: any(r.get("abandoned") for r in receipts()), ANSWER_S)
    (turn,) = h.service.turns.values()
    h.stop()
    (path,) = (home / ".dot_bridge/replay").glob("?" * 64 + ".json")
    # The record that 0.2.4 left: its own stop got no answer, and the first refusal is long ago.
    saved, tid = json.loads(path.read_text()), turn["row"]["id"]
    assert saved["state"] == "active" and saved["phase"] == "admitted" and saved["abandoned"]
    saved.update(stop_requested=tid, stop_at_deadline=True, first_seen=time.time() - 4000, safe=False)
    path.write_text(json.dumps(saved))
    turn["row"]["status"] = "TURN_STATUS_INTERRUPTED" if listed == "at the first look" else "TURN_STATUS_IN_PROGRESS"
    history, stops = h.asb.list_turns, []

    def slow(*args, **kwargs):
        end = current_deadline()
        if end is not None and end - time.monotonic() < 2.5:
            raise AsbRpcError("no answer in time", method="ListTurns") from httpx.ReadTimeout("slow")
        return history(*args, **kwargs)

    def stop(thread, turn_id=None):
        stops.append(turn_id)
        turn["row"]["status"] = "TURN_STATUS_INTERRUPTED"
        raise AsbRpcError("It is over.", method="InterruptTurn", status_code=400, rpc_code="FAILED_PRECONDITION")

    monkeypatch.setattr(h.asb, "list_turns", slow)
    monkeypatch.setattr(h.asb, "interrupt_turn", stop)
    h.service.silent = False
    h.start()
    one.patience = 30
    assert one.say("go on").post() is not None, (one.failures, one.message)
    assert not [f for f in one.failures if f[0] == 409] and len(h.asb.added) == 2
    assert stops == ([] if listed == "at the first look" else [tid])


@pytest.mark.parametrize("proof", ["answer", "idle", "unknown"])
def test_unlisted_acknowledged_turn_without_worker(h, monkeypatch, proof):
    one = pooled_request(h)
    lost(h, one, silent=proof == "unknown")
    home = h.members[0].profile.codex_home
    (path,) = (home / ".dot_bridge/replay").glob("?" * 64 + ".json")
    (turn,) = h.service.turns.values()
    tid = turn["row"]["id"]
    # The process received the turn ID and died before publishing its binding.
    replay.Receipt(path).admitted(tid)
    h.restart()
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 0)

    def refuse_once():
        del h.refuse["a"]
        return BridgeError("Unavailable", code="worker_lost")

    original_items = h.asb.list_items

    def items(thread, *, turn_id, **kwargs):
        if turn_id != tid:
            return original_items(thread, turn_id=turn_id, **kwargs)
        assert (thread, turn_id) == (turn["thread"], tid)
        answer = dict(turnId=tid, item=dict(agentMessage=dict(id="reply", phase="final_answer", text="original")))
        return {"data": {"values": [answer] if proof == "answer" else []}}

    h.refuse["a"] = refuse_once
    h.asb.list_items = items
    h.asb.get_thread_execution_state = Mock(
        return_value={"state": {"isIdle": True, "idleAfterTurnId": tid if proof == "idle" else "different"}}
    )
    reply = one.post()
    if proof == "unknown":
        assert reply is None and one.failures[-1][0] == 503
        assert not h.asb.interrupts and len(h.asb.added) == 1
    else:
        assert reply and reply["output_text"] == ("original" if proof == "answer" else "finished after 0"), (
            one.failures,
            one.message,
        )
        assert len(h.asb.added) == (1 if proof == "answer" else 2)
