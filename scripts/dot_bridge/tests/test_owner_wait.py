from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock
import time
import pytest
from test_pool_recovery import Client, h as h, http_server, replay


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("running", [False, True])
def test_json_claim_has_one_budget_across_posts(h, monkeypatch, pooled, running):
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 900)
    h.stop()
    if not pooled:
        h.config.pop("dot_pool")
    h.config["worker_turn_timeout_s"] = 60
    h.start()
    h.service.steps = 0
    h.service.silent = running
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
    monkeypatch.setattr(replay, "time", clock)
    replies = []
    with ThreadPoolExecutor(1) as jobs:
        producer = jobs.submit(Client(h, stream=False).say().post)
        try:
            assert held.wait(10)
            copy = Client(h, stream=False).say()
            for jump in (0, 600, 1200):
                assert copy.post() is None
                replies.append(copy.failures[-1])
        finally:
            h.service.wake(old=True)
            release.set()
        done = producer.result(20)
    again = copy.post()
    assert done and again["id"] == done["id"] and len(h.asb.added) == 1
    if running:
        assert replies[-1] == (503, "server_busy", "60")
        assert "still running since" in copy.message
    else:
        assert all(reply[0] == 409 for reply in replies)
