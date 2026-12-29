from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock
import time
import httpx
import pytest
from dot_bridge.errors import ThreadNotFoundError
from test_pool_recovery import Client, PATH, h as h, http_server, replay


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("status", ["completed", "running", "missing", "outage"])
def test_json_claim_has_one_budget_across_posts(h, monkeypatch, pooled, status):
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 900)
    h.stop()
    if not pooled:
        h.config.pop("dot_pool")
    h.config["worker_turn_timeout_s"] = 60
    h.start()
    h.service.steps = 0
    h.service.silent = status != "completed"
    held, release = Event(), Event()
    original = h.server.bridge.open

    def hold(*args, **kwargs):
        ex = original(*args, **kwargs)
        held.set()
        assert release.wait(30)
        return ex

    monkeypatch.setattr(h.server.bridge, "open", hold)
    monkeypatch.setattr(replay, "OWNER_WAIT_S", 0.1)
    clock = Mock(wraps=time)
    jump = 0
    epoch = time.monotonic()
    clock.monotonic.side_effect = lambda: epoch + (time.monotonic() - epoch) * 100 + jump
    clock.time.side_effect = lambda: time.time() + jump
    monkeypatch.setattr(http_server, "time", clock)
    elapsed = Mock(wraps=time)
    elapsed.monotonic.side_effect = lambda: time.monotonic() + jump
    elapsed.time.side_effect = clock.time.side_effect
    monkeypatch.setattr(replay, "time", elapsed)
    replies = []
    with ThreadPoolExecutor(1) as jobs:
        producer = jobs.submit(Client(h, stream=False).say().post)
        try:
            assert held.wait(10)
            copy = Client(h, stream=False).say()
            if status == "missing":

                def missing(*args, **kwargs):
                    raise ThreadNotFoundError("No such thread", rpc_code="NOT_FOUND", status_code=404)

                monkeypatch.setattr(h.asb, "list_turns", missing)
            if status == "outage":
                monkeypatch.setattr(h.asb, "list_turns", Mock(side_effect=httpx.ConnectError("offline")))
            for jump in (0, 600, 1200):
                reply = httpx.post(
                    h.base + PATH, json=copy.body, headers={"Authorization": "Bearer " + copy.token, **copy.headers}
                )
                error = reply.json()["error"]
                replies.append((reply.status_code, error["code"], reply.headers.get("Retry-After")))
        finally:
            h.service.wake(old=True)
            release.set()
        done = producer.result(20)
    again = copy.post()
    assert done and again["id"] == done["id"] and len(h.asb.added) == 1
    if status == "running":
        assert replies[-1] == (503, "server_busy", "60")
        assert "still running since" in error["message"]
        assert error["turn_state"] == "in_progress" and error["running_since"]
    elif status == "outage":
        assert [r[0] for r in replies] == [503, 503, 409]
    else:
        assert all(reply[0] == 409 for reply in replies)


def test_wait_reads_only_the_selected_pool_members_receipt(h, monkeypatch):
    from test_pool_recovery import dot_limits, pool, typed

    first, second = h.members
    dot_limits.remember_worker(first.profile.codex_home, typed("limit"), turn="previous turn")
    original = h.server.bridge.open
    held, release = Event(), Event()
    digest = pool.digest
    keys = []

    def capture(*parts):
        if len(parts) == 4 and parts[1] == second.account:
            keys.append(parts)
        return digest(*parts)

    def hold(*args, **kwargs):
        ex = original(*args, **kwargs)
        held.set()
        assert release.wait(20)
        return ex

    monkeypatch.setattr(pool, "digest", capture)
    monkeypatch.setattr(h.server.bridge, "open", hold)
    monkeypatch.setattr(replay, "OWNER_WAIT_S", 0.1)
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 0)
    h.service.silent = True
    h.service.steps = 0
    with ThreadPoolExecutor(1) as jobs:
        producer = jobs.submit(Client(h, stream=False).say().post)
        try:
            assert held.wait(10)
            assert h.where() == [second.profile.name]
            seed, _, conv, fingerprint = keys[-1]
            stale_key = digest(seed, first.account, conv, fingerprint)
            with replay.claim(first.profile.codex_home, stale_key) as stale:
                stale.response_id = "old"
                stale.publish({}, {"id": "old", "output_text": "stale member"})
            repeat = Client(h, stream=False).say()
            assert repeat.post() is None
            assert repeat.failures[-1][0] == 503 and "still running since" in repeat.message
        finally:
            h.service.wake(old=True)
            release.set()
        assert producer.result(10) and len(h.asb.added) == 1


def test_refusal_clock_disappears_with_the_receipt_owner(tmp_path):
    key = "a" * 64
    with replay.claim(tmp_path, key) as owner:
        root = owner.path.parent
        first, _ = replay.owner_wait(root, key)
        assert replay.owner_wait(root, key)[0] == first
    assert not (root / (key + ".wait")).exists()
