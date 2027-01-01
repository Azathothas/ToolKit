# SPDX-License-Identifier: 0BSD
"""Both ends of a pooled HTTP request die while the service keeps the turn."""

import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import psutil
import pytest
from test_limit_wait import until
from test_pool_recovery import PATH, TOKEN, h as h, lost
from test_two_gateways import client, two as two

from dot_bridge import replay
from dot_bridge.errors import BridgeError
from dot_bridge.gateway_share import CODEX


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
    command = one.message.split("dot_bridge ")[-1].removesuffix(" to check it.").split()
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
