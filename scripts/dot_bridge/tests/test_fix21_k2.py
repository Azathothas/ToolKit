# SPDX-License-Identifier: 0BSD
"""D2. Offline owner loss, transport failures and competing completion consumers."""

import multiprocessing
import os
import time
from datetime import datetime
from unittest.mock import Mock

import pytest
from test_agent_tools import long_waits
from test_fix20_g2b import call, start
from test_fix_f import codex_bundle, server, tool, wait_ready
from test_round3_core import dispatcher as dispatcher

from dot_bridge import agents
from dot_bridge.agents import wait_delivery


def _owner(root, pipe, mode):
    d = server(root, codex_bundle())
    call(d, "spawn", name="race", backend="codex", prompt="MELON")
    if mode == "wait":
        pipe.send(wait_ready(d, ["race"])[0])
    else:
        _finished(d)
        page = call(d, "result", name="race")
        if mode == "lost_claim":
            with wait_delivery():
                pipe.send(call(d, "result", name="race", ack=True, expected_completion_id=page["completion_id"]))
                pipe.close()
                os._exit(0)  # Crash between the atomic claim and transport confirmation.
        pipe.send(page)
    pipe.close()
    os._exit(0)  # Lose the lease without running dispatcher shutdown.


def _finished(d):
    deadline = time.monotonic() + 5
    while d.team.jobs and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not d.team.jobs


def _contender(root, barrier, pipe, direct):
    d = server(root, codex_bundle())
    try:
        barrier.wait(15)
        adoption = tool(d, "adopt", name="race")["structuredContent"]
        while adoption.get("mine") is False and "code" not in adoption:  # Not decided yet, and it says so.
            adoption = tool(d, "adopt", **adoption["next_call"]["arguments"])["structuredContent"]
        barrier.wait(15)
        roster = call(d, "list", name="race", compact=True)["agents"][0]
        page = call(d, "result", name="race") if direct else wait_ready(d, ["race"])[0]
        barrier.wait(15)
        claim = call(d, "result", name="race", ack=True, expected_completion_id=page["completion_id"])
        pipe.send((adoption.get("code", "adopted"), roster, page, claim))
        barrier.wait(15)
    finally:
        pipe.close()
        d.close()


@pytest.mark.parametrize("mode", ["wait", "read", "direct", "lost_claim"])
def test_process_race(tmp_path, mode):
    """Replay race.py with two live adopters, including a race on the first delivery itself."""
    ctx = multiprocessing.get_context("spawn")
    read, write = ctx.Pipe(duplex=False)
    owner = ctx.Process(target=_owner, args=(tmp_path, write, mode))
    owner.start()
    write.close()
    assert read.poll(30)
    original = read.recv()
    read.close()
    owner.join(15)
    assert owner.exitcode == 0
    barrier = ctx.Barrier(2)
    readers, contenders = [], []
    for _ in range(2):
        read, write = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=_contender, args=(tmp_path, barrier, write, mode == "direct"))
        proc.start()
        write.close()
        readers.append(read)
        contenders.append(proc)
    try:
        assert all(r.poll(45) for r in readers)
        results = [r.recv() for r in readers]
    finally:
        for r, proc in zip(readers, contenders, strict=True):
            r.close()
            proc.join(20)
            if proc.is_alive():
                proc.terminate()
                proc.join(5)
    assert all(p.exitcode == 0 for p in contenders)
    # The loser can also meet the registry while the winner writes. Both answers leave the worker to the winner.
    assert sorted(r[0] for r in results) in (["adopted", "not_owner"], ["adopted", "busy"])
    assert [r[1]["mine"] for r in results] == [r[0] == "adopted" for r in results]
    pages = [r[2] for r in results]
    claims = [r[3] for r in results]
    assert all(p["completion_id"] == original["completion_id"] for p in pages + claims)
    deliveries = claims + ([] if mode == "direct" else pages)
    if mode in ("wait", "lost_claim"):
        deliveries.append(original)
    assert sum(p["delivery"] == "first" for p in deliveries) == 1
    assert all(p["delivery"] in ("first", "reread", "redelivered") for p in deliveries)
    assert len({(p["first_delivered_at"], p["first_delivered_by"]) for p in deliveries}) == 1
    assert datetime.fromisoformat(claims[0]["first_delivered_at"]).tzinfo
    if mode == "direct":
        assert all("delivery" not in p for p in pages)
        assert all(p["claimed"] == (p["delivery"] == "first") for p in claims)
    if mode == "lost_claim":
        assert original["claimed"] and any(p.get("delivery_pending") for p in pages)
        claims.append(original)
    assert sum(p["claimed"] for p in claims) == 1
    assert len({(p["claimed_by"], p["claimed_at"]) for p in claims}) == 1
    if mode == "wait":
        assert all(not r[1]["unread"] and not r[1]["undelivered"] for r in results)
        assert original["first_delivered_by"] != claims[0]["claimed_by"]


def test_claim_is_bound_to_generation_and_turn(dispatcher):
    d = start(dispatcher)
    pin = wait_ready(d, ["team"])[0]["completion_id"]
    args = dict(name="team", ack=True, expected_completion_id=pin)
    call(d, "send", name="team", message="again")
    newer = wait_ready(d, ["team"])[0]["completion_id"]
    assert tool(d, "result", turn=2, **args)["isError"]
    assert call(d, "result", **args)["claimed"]
    assert call(d, "result", name="team", ack=True, expected_completion_id=newer)["claimed"]
    assert call(d, "close", name="team")["status"] == "closed"
    start(dispatcher)
    fresh = wait_ready(d, ["team"])[0]
    refused = tool(d, "result", **args)
    assert refused["isError"] and refused["structuredContent"]["code"] == "completion_mismatch"
    assert fresh["delivery"] == "first"
    assert call(d, "result", name="team", ack=True, expected_completion_id=fresh["completion_id"])["claimed"]


def test_nonowner_first_delivery_and_close(dispatcher, tmp_path):
    d = start(dispatcher)
    peer = server(tmp_path, dispatcher[1])
    try:
        _finished(d)
        page = call(peer, "result", name="team", ack=True)
        assert page["delivery"] == "first" and "claimed_by" not in page
        assert d.team.session not in str(page) and peer.team.session not in str(page)
        roster = call(d, "list")["agents"][0]
        assert roster["unread"] is roster["undelivered"] is False
        read = call(d, "result", name="team")
        assert read["delivery"] == "redelivered"
        assert read["first_delivered_by"] == page["first_delivered_by"]
        assert call(d, "close", name="team")["status"] == "closed"
    finally:
        peer.close()


def test_lost_ack_and_lost_claim(dispatcher):
    d = start(dispatcher)
    _finished(d)
    pin = call(d, "result", name="team")["completion_id"]
    with wait_delivery():
        call(d, "result", name="team", ack=True)
    assert call(d, "list")["agents"][0]["undelivered"]
    with wait_delivery():
        first = call(d, "result", name="team", ack=True, expected_completion_id=pin)
    assert first["claimed"] and first["delivery"] == "first"
    retry = call(d, "result", name="team", ack=True, expected_completion_id=pin)
    assert retry["claimed"] is False and retry["delivery"] == "redelivered"
    assert retry["claimed_by"] == first["claimed_by"]
    assert call(d, "result", name="team")["claimed_at"] == first["claimed_at"]
    assert retry["acknowledged"]
    assert not call(d, "list")["agents"][0]["undelivered"]
    assert not call(d, "wait", names=["team"], timeout=0)["ready"]


def test_claim_batch_and_member_share_records(dispatcher):
    d = start(dispatcher, batch=True)
    _finished(d)
    page = wait_ready(d, ["team"], all=True, include_text=False, verbose=True)[0]
    assert all(p["delivery"] == "preview" for p in page["assignments"])
    args = dict(name="team", ack=True, expected_completion_id=page["completion_id"])
    assert call(d, "result", **args)["claimed"]
    for part in page["assignments"]:
        prior = call(d, "result", name=part["name"], ack=True, expected_completion_id=part["completion_id"])
        assert prior["claimed"] is False
        assert prior["delivery"] == "reread" and prior["legacy_delivery"] == "redelivered"
    history = call(d, "result", name="team", last_successful=True)
    assert all(p["claimed_by"] == prior["claimed_by"] for p in history["assignments"])


def test_mixed_batch_cannot_partly_claim(dispatcher):
    d = start(dispatcher, batch=True)
    _finished(d)
    left = call(d, "result", name="left")
    call(d, "result", name="left", ack=True, expected_completion_id=left["completion_id"])
    batch = call(d, "result", name="team")
    denied = call(d, "result", name="team", ack=True, expected_completion_id=batch["completion_id"])
    assert denied["claimed"] is False
    assert not denied["acknowledged"]
    assert call(d, "list")["agents"][0]["undelivered"]
    right = wait_ready(d, ["team"])[0]
    assert right["name"] == "right" and right["delivery"] == "first"
    assert call(d, "result", name="right", ack=True, expected_completion_id=right["completion_id"])["claimed"]


def test_legacy_owner_receipt(dispatcher):
    d = start(dispatcher)
    _finished(d)
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        row["owner_delivered"] = {"1": ["team"]}
        d.team._save(row)
    # The legacy receipt confirms collection but has no acknowledged text range.
    assert call(d, "list", compact=True)["agents"][0]["undelivered"]
    page = wait_ready(d, ["team"])[0]
    assert page["delivery"] == "redelivered"
    assert page["first_delivered_at"] is None and page["first_delivered_by"] == "unknown"
    assert not call(d, "list", compact=True)["agents"][0]["undelivered"]


def test_claim_fails_closed(dispatcher, monkeypatch):
    d = start(dispatcher)
    first = wait_ready(d, ["team"])[0]
    args = dict(name="team", ack=True, expected_completion_id=first["completion_id"])
    assert tool(d, "result", name="team", ack=True, expected_completion_id="")["isError"]
    with monkeypatch.context() as patch:
        patch.setattr(agents, "_atomic_write_json", Mock(side_effect=OSError("full")))
        failed = tool(d, "result", **args)
        assert failed["isError"] and failed["structuredContent"]["code"] == "registry_unavailable"
    assert call(d, "result", **args)["claimed"]
    assert not call(d, "result", **args)["claimed"]


def test_content_only_client_sees_prior_claim(dispatcher):
    d = start(dispatcher)
    _finished(d)
    with long_waits(d):
        waited = tool(d, "wait", names=["team"], timeout=30)
    first = waited["structuredContent"]["ready"][0]
    assert "delivery=first" in waited["content"][1]["text"]
    args = dict(name="team", ack=True, expected_completion_id=first["completion_id"])
    winner = tool(d, "result", **args)
    loser = tool(d, "result", **args)
    assert "claimed=True" in winner["content"][1]["text"]
    meta = loser["content"][1]["text"]
    assert "claimed=False" in meta and "delivery=reread" in meta and "legacy_delivery=redelivered" in meta
    for key in ("first_delivered_by", "first_delivered_at", "claimed_by", "claimed_at"):
        assert f"{key}={winner['structuredContent'][key]}" in meta


def test_competing_flush_survives_rollback(dispatcher, tmp_path):
    from contextvars import Context

    d = start(dispatcher)
    _finished(d)
    peer = server(tmp_path, dispatcher[1])
    try:
        with wait_delivery():
            first = wait_ready(d, ["team"])[0]
            assert call(peer, "list", name="team")["agents"][0]["undelivered"]
            with long_waits(peer):
                second = Context().run(call, peer, "wait", names=["team"], timeout=30)
            assert second["ready"][0]["delivery"] == "redelivered"
            assert second["ready"][0]["delivery_pending"]
        assert not call(d, "list")["agents"][0]["unread"]
        repeated = call(d, "wait", names=["team"], timeout=0)
        assert repeated["delivery"] == "reread" and repeated["legacy_delivery"] == "redelivered"
        assert repeated["ready"][0]["first_delivered_by"] == first["first_delivered_by"]
        assert "delivery_pending" not in repeated["ready"][0]
    finally:
        peer.close()


def test_receipt_write_failure_after_flush(dispatcher, monkeypatch):
    d = start(dispatcher)
    _finished(d)
    with monkeypatch.context() as patch, wait_delivery() as flushed:
        first = wait_ready(d, ["team"])[0]
        patch.setattr(agents, "_atomic_write_json", Mock(side_effect=OSError("full")))
        flushed()
    assert call(d, "list")["agents"][0]["unread"]
    retry = call(d, "wait", names=["team"], timeout=0)["ready"]
    assert len(retry) == 1 and retry[0]["delivery"] == "redelivered"
    assert retry[0]["first_delivered_at"] == first["first_delivered_at"]
    assert not call(d, "list")["agents"][0]["undelivered"]


def test_recovered_answer_outlives_interruption_flush(dispatcher, tmp_path, monkeypatch):
    from test_fix21_k1 import interrupted, terminal

    d, bundle = dispatcher
    _, _, request = interrupted(dispatcher, monkeypatch)
    call(d, "adopt", name="team")
    peer = server(tmp_path, bundle)
    try:
        with wait_delivery() as flushed:
            notice = call(peer, "wait", names=["team"], timeout=0)["ready"][0]
            assert notice["status"] == "interrupted"
            bundle.asb.listed_turns[request["thread"]] = [terminal(request["turn"])]
            assert call(d, "result", name="team")["status"] == "completed"
            flushed()
        assert call(d, "list")["agents"][0]["undelivered"]
        final = call(peer, "wait", names=["team"], timeout=0)["ready"]
        assert len(final) == 1 and final[0]["text"] == "PEAR"
        assert final[0]["delivery"] == "redelivered"
        assert final[0]["completion_id"] == notice["completion_id"]
        assert not call(d, "list")["agents"][0]["unread"]
    finally:
        peer.close()


def test_malformed_claim_key_fails_closed(dispatcher):
    d = start(dispatcher)
    first = wait_ready(d, ["team"])[0]
    args = dict(name="team", ack=True, expected_completion_id=first["completion_id"])
    assert call(d, "result", **args)["claimed"]
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        ledger = row["deliveries"]
        ledger[row["id"] + ":broken"] = ledger.pop(first["completion_id"])
        d.team._save(row)
    refused = tool(d, "result", **args)
    assert refused["isError"] and refused["structuredContent"]["code"] == "invalid_registry"
