import time
from unittest.mock import Mock
from test_pool_recovery import h as h, managed_client, lost, intents, pool, replay


def test_known_running_effectful_turn_remains_retrievable(h, monkeypatch, tmp_path):
    client = managed_client(h, monkeypatch, tmp_path)
    client.body["stream"] = False
    lost(h, client, silent=True)
    (intent,) = intents(h).values()
    receipt = h.members[0].profile.codex_home / ".dot_bridge" / "replay" / (intent["receipt_key"] + ".json")
    h.service.unlisted = False
    clock = Mock(wraps=time)
    clock.time.return_value = time.time()
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 900)
    monkeypatch.setattr(replay, "PRIOR_WAIT_S", 0)
    monkeypatch.setattr(pool, "time", clock)
    monkeypatch.setattr(replay, "time", clock)
    client.say()
    for elapsed in (0, 600, 600):
        clock.time.return_value += elapsed
        assert client.post() is None
    saved = replay.Receipt(receipt).data
    assert len(h.service.running()) == 1 and len(h.asb.interrupts) == 0
    assert saved["state"] in ("active", "submitting")
