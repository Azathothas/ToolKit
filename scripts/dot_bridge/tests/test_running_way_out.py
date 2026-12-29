# SPDX-License-Identifier: 0BSD
import time
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_pool_recovery import h as h, managed_client, without_pool
from dot_bridge import affinity, pool, replay


def stale_work(h, monkeypatch, tmp_path, pooled, wire):
    client = managed_client(h, monkeypatch, tmp_path)
    if not pooled:
        without_pool(h, "dot")
    model = client.body["model"]
    path = "/v1/responses" if wire == "responses" else "/v1/chat/completions"
    history = []

    def message(text):
        history.append(dict(role="user", content=text))
        return dict(model=model, stream=False, **{"input" if wire == "responses" else "messages": list(history)})

    body = message("first task")
    headers = dict(client.headers)
    h.service.lose["ADD_USER_MESSAGE"] = 1
    h.service.unlisted = "lost"
    h.service.silent = True
    h.asb.interrupt_turn = lambda thread, turn_id=None: h.asb.interrupts.append(turn_id) or {}
    # Lifecycle requests may be accepted without changing the stale service turn row.
    h.asb.archive_thread = h.service.archive
    initial = h.post(path, body, headers)
    assert initial.status_code >= 400
    assert len(h.asb.added) == 1
    candidates = list(tmp_path.glob("**/.dot_bridge/replay/*.json"))
    prior = next(p for p in candidates if replay.Receipt(p).data.get("client_message_id"))
    home = prior.parents[2]
    h.service.unlisted = False
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 900)
    monkeypatch.setattr(replay, "PRIOR_WAIT_S", 0)
    clock = Mock(wraps=time)
    elapsed = SimpleNamespace(seconds=0, wall_step=0)
    # The filesystem clock must follow simulated wall time on newly published receipts.
    # Otherwise a fresh answer appears older than its one-hour cache lifetime.
    write = replay.atomic_write_text

    def write_at(path, *args, **kwargs):
        write(path, *args, **kwargs)
        wall = time.time() + elapsed.seconds + elapsed.wall_step
        os.utime(path, (wall, wall))

    monkeypatch.setattr(replay, "atomic_write_text", write_at)
    clock.time.side_effect = lambda: time.time() + elapsed.seconds + elapsed.wall_step
    clock.monotonic.side_effect = lambda: time.monotonic() + elapsed.seconds
    wall = Mock(wraps=time)
    wall.time.side_effect = clock.time.side_effect
    for module in (pool, affinity):
        monkeypatch.setattr(module, "time", wall)
    monkeypatch.setattr(replay, "time", clock)
    wait_clock = replay.wait_clock
    monkeypatch.setattr(replay, "wait_clock", lambda since, stamp, source: wait_clock(since, stamp, clock))

    def next_message(label):
        client.turn_id(label)
        return message(label), dict(client.headers)

    return SimpleNamespace(
        post=lambda pair: h.post(path, *pair),
        next=next_message,
        original=(body, headers),
        time=elapsed,
        prior=prior,
        home=home,
    )


@pytest.mark.parametrize("wire", ["responses", "chat"])
@pytest.mark.parametrize("restart", [False, True])
def test_running_work_is_refused_once_after_the_deadline(h, monkeypatch, tmp_path, wire, restart):
    """The service may never close the record of a lost turn. Its conversation must not end with it."""
    work = stale_work(h, monkeypatch, tmp_path, True, wire)
    for seconds in (0, 600):
        work.time.seconds = seconds
        assert work.post(work.next(f"message-{seconds}")).status_code == 503
        assert len(h.asb.added) == 1
    if restart:
        h.server.bridge.hand_over()
        h.restart()
    work.time.seconds = 960
    refusal = work.post(work.next("message after the deadline"))
    assert refusal.status_code == 409 and refusal.headers["x-should-retry"] == "false"
    text = refusal.json()["error"]["message"]
    assert "still runs" in text and "Check them first" in text and "new message" in text
    assert len(h.asb.added) == 1 and not h.asb.interrupts
    (old,) = h.service.running()
    h.service.silent = False
    follow_up = work.next("I checked them, go on")
    for _ in range(3):  # The account has one container slot. The janitor frees it.
        reply = work.post(follow_up)
        if reply.status_code != 429:
            break
        for workers in h.pools:
            workers.janitor_pass()
    assert reply.status_code == 200, reply.text
    assert work.post(work.next("and once more")).status_code == 200
    first, *later = [row["thread"] for row in h.asb.added]
    assert len(later) == 2 and len(set(later)) == 1 and first not in later
    # The first message never runs again. Its own answer can still come.
    assert work.post(work.original).status_code != 200 and len(h.asb.added) == 3
    h.service.finish(old, "late answer")
    late = work.post(work.original)
    assert len(h.asb.added) == 3, late.text
