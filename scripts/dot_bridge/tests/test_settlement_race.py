import time
import pytest
from unittest.mock import Mock
from test_pool_recovery import h as h, goes_on, managed_client, lost, intents, pool, replay


def test_known_running_effectful_turn_remains_retrievable(h, monkeypatch, tmp_path):
    client = managed_client(h, monkeypatch, tmp_path)
    client.body["stream"] = False
    lost(h, client, silent=True)
    original = dict(client.body), dict(client.headers)
    (intent,) = intents(h).values()
    receipt = h.members[0].profile.codex_home / ".dot_bridge" / "replay" / (intent["receipt_key"] + ".json")
    h.service.unlisted = False
    clock = Mock(wraps=time)
    clock.time.return_value = time.time()
    clock.monotonic.return_value = time.monotonic()
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 900)
    monkeypatch.setattr(replay, "PRIOR_WAIT_S", 0)
    monkeypatch.setattr(pool, "time", clock)
    monkeypatch.setattr(replay, "time", clock)
    client.say()
    for elapsed in (0, 600, 600):
        clock.time.return_value += elapsed
        clock.monotonic.return_value += elapsed
        assert client.post() is None
    saved = replay.Receipt(receipt).data
    assert len(h.service.running()) == 1 and len(h.asb.interrupts) == 0
    assert saved["state"] in ("active", "submitting")
    (turn,) = h.service.running()
    h.service.finish(turn, "managed result")
    h.service.silent = False
    assert client.post(*original)["output_text"] == "managed result"
    goes_on(h, client)
    assert len(h.asb.added) == 2


@pytest.mark.parametrize("stream", [False, True])
def test_completion_racing_interruption_remains_readable(h, monkeypatch, stream):
    from test_pool_recovery import Client

    client = lost(h, Client(h, stream=stream).say(), silent=True)
    original = dict(client.body), dict(client.headers)
    (intent,) = intents(h).values()
    path = h.members[0].profile.codex_home / ".dot_bridge" / "replay" / (intent["receipt_key"] + ".json")
    (turn,) = h.service.running()
    h.service.steps = 0
    h.service.unlisted = h.service.silent = False
    finished = []

    def finish_first(thread, turn_id=None):
        assert turn_id == turn["row"]["id"]
        h.service.finish(turn, "finished before interruption")
        finished.append(True)
        return {}

    monkeypatch.setattr(h.asb, "interrupt_turn", finish_first)
    monkeypatch.setattr(replay, "PRIOR_WAIT_S", 0)
    clock = Mock(wraps=time)
    clock.time.return_value = time.time()
    clock.monotonic.return_value = time.monotonic()
    monkeypatch.setattr(pool, "time", clock)
    client.say()
    assert client.post() is None
    clock.time.return_value += 2
    clock.monotonic.return_value += 2
    later = client.post()
    assert finished and later
    # A previous-version gateway must be able to replay it before a new one reads it.
    stored = replay.Receipt(path)
    assert stored.data["state"] == "complete"
    assert stored.response_items()
    again = client.post(*original)
    assert again and again["output_text"] == "finished before interruption"
    assert len(h.asb.added) == 2


def test_detached_stop_records_timeout_only_after_confirmation(tmp_path, monkeypatch):
    from dot_bridge.errors import BridgeError

    receipt = replay.Receipt(tmp_path / ("a" * 64 + ".json"))
    receipt.save(state="active", phase="admitted", turn_id="first", abandoned=True, key="key", created_at=time.time())
    status = "in_progress"
    monkeypatch.setattr(replay, "saved_worker", lambda *_: {"thread_id": "thread", "environment": {"mode": "none"}})
    monkeypatch.setattr(replay, "lookup", lambda *_: replay.Lookup("admitted", status, "first"))
    service = Mock()
    with pytest.raises(BridgeError):
        receipt.stop_detached(tmp_path, service, expired=True)
    assert receipt.data["state"] == "active" and receipt.data["stop_requested"] == "first"
    assert "reader_timeout" not in receipt.data

    def confirmed(*args, **kwargs):
        nonlocal status
        status = "interrupted"

    service.interrupt_turn.side_effect = confirmed
    assert receipt.stop_detached(tmp_path, service, expired=True)
    assert replay.Receipt(receipt.path).data["reader_timeout"] == replay.READER_TIMEOUT_S


def test_legacy_chat_stream_replays_on_the_first_read(tmp_path):
    from types import SimpleNamespace

    receipt = replay.Receipt(tmp_path / ("a" * 64 + ".json"))
    receipt.save(state="retired", phase="terminal", settled_text="answer", response_id="chatcmpl-original")
    req = SimpleNamespace(wire="chat", model="model", artifacts=False, include_usage=True, stream=True)
    receipt.render_settled(req, None)
    writer = Mock()
    receipt.replay(writer)
    assert writer._write_sse.call_args.args == ("[DONE]",)


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize(
    "delivery",
    [
        {"phase": "pause_verification"},
        {"phase": "tool_delivery", "submitted": ["a", "b"], "attempted": ["a"]},
    ],
)
def test_undelivered_tool_result_cannot_replay_an_earlier_answer(tmp_path, pooled, delivery):
    receipt = replay.Receipt(tmp_path / ("a" * 64 + ".json"))
    receipt.save(
        state="submitting",
        **delivery,
        pooled=pooled,
        turn_id="turn",
        response_id="resp_original",
        output_format=dict(wire="responses", model="model", stream=False),
    )
    service = Mock()
    service._try_recover_completed_turn.return_value = ("completed", "prior answer", None, None)
    assert receipt.retire(replay.Lookup("admitted", "completed", "turn"), asb=service, thread="thread") == pooled
    if pooled:
        assert receipt.data["undelivered"] and receipt.data["state"] == "retired"
    else:
        assert receipt.data["phase"] == delivery["phase"]
    assert "settled_text" not in receipt.data


def test_status_after_crash_preserves_confirmed_reader_timeout(tmp_path, monkeypatch):
    # The interrupt reached the service. The reaper exited before it could publish the terminal receipt.
    key = "a" * 64
    with replay.claim(tmp_path, key) as receipt:
        receipt.save(
            state="active",
            phase="admitted",
            turn_id="first",
            key="binding",
            generation=1,
            thread_hash="tag",
            created_at=time.time(),
            pooled="member",
            abandoned=True,
            stop_requested="first",
            stop_at_deadline=True,
        )
    monkeypatch.setattr(replay, "_worker_index", lambda _: {(1, "tag"): {"thread_id": "thread"}})
    monkeypatch.setattr(replay, "lookup", lambda *_: replay.Lookup("admitted", "interrupted", "first"))
    assert replay.status(tmp_path, Mock())["retired"] == 1
    from dot_bridge.errors import BridgeError

    with pytest.raises(BridgeError) as failure, replay.claim(tmp_path, key, retry_terminal=True):
        pytest.fail("The confirmed timeout allowed a new submission")
    assert failure.value.code == "reader_timeout"
