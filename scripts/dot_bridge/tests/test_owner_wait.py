from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock
import json
import time
import httpx
import pytest
from dot_bridge.errors import ThreadNotFoundError
from provider_harness import CATALOG
from test_pool_recovery import Client, PATH, h as h, http_server, intents, replay


ENDED = "The service ended this turn. Retrieve the original writer's answer with the same request."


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
    elif status == "completed":
        assert replies == [(503, "server_busy", "2"), (503, "server_busy", "2"), (409, "conversation_conflict", None)]
        assert error["message"] == ENDED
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


@pytest.mark.parametrize("path", [PATH, "/v1/chat/completions", "/v1/messages"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
def test_repeat_before_complete_receipt_is_published(h, monkeypatch, path, stream):
    h.service.steps = 0
    publishing, release = Event(), Event()
    save = replay.Receipt.save

    def hold_complete(receipt, **data):
        if data.get("state") == "complete":
            assert receipt.data["state"] == "active"
            publishing.set()
            assert release.wait(60)
        return save(receipt, **data)

    monkeypatch.setattr(replay.Receipt, "save", hold_complete)
    body = dict(model=CATALOG[0]["slug"], stream=stream)
    if path == PATH:
        body["input"] = "hello"
    else:
        body.update(messages=[dict(role="user", content="hello")], max_tokens=64)
    headers = {"idempotency-key": "same", "anthropic-version": "2023-06-01"}
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 900)
    # Only the answer is compared below. On a slow machine lines that keep the first stream open would be in it.
    monkeypatch.setattr(h.server.state.config, "sse_keepalive_seconds", 600)
    monkeypatch.setattr(replay, "HEARTBEAT_S", 600)
    clock = Mock(wraps=time)
    clock.monotonic.side_effect = lambda: time.monotonic() + offset
    clock.time.side_effect = lambda: time.time() + offset
    offset = 0
    monkeypatch.setattr(replay, "time", clock)

    def member_state():
        return [
            (
                h.server.state.dot_pool._store.health(m.account),
                h.server.state.shares.paused(m.profile.name),
                h.dispatcher._get_clients(m.profile).ledger.record_turn.call_count,
            )
            for m in h.members
        ]

    with ThreadPoolExecutor(1) as jobs:
        owner = jobs.submit(h.post, path, body, headers)
        try:
            assert publishing.wait(20)
            before, route = member_state(), intents(h)
            assert len(route) == 1
            # An independent gateway has its own live stream registry but shares the durable owner locks.
            with monkeypatch.context() as other:
                other.setattr(replay, "_streams", {})
                for offset in (0, 600, 1200):
                    reply = h.post(path, body, headers)
                    error = reply.json()["error"]
                    if offset < replay.MAX_OUTAGE_S:
                        assert (reply.status_code, error.get("code"), reply.headers.get("Retry-After")) == (
                            503,
                            "server_busy",
                            "2",
                        )
                        assert reply.headers.get("X-Should-Retry") != "false"
                        assert (
                            error["message"]
                            == "The original writer still owns this request. Its receipt is pending. Retry the same request."
                        )
                    else:
                        assert (reply.status_code, error["code"], error["message"]) == (
                            409,
                            "conversation_conflict",
                            ENDED,
                        )
                        assert "Retry-After" not in reply.headers and reply.headers["X-Should-Retry"] == "false"
            assert member_state() == before and intents(h) == route
            errors = [json.loads(line) for line in h.log_path.read_text().splitlines()]
            assert [(e["status"], e["error_code"], e["reason"]) for e in errors if e.get("error_code")] == [
                (503, "server_busy", "same_request_running"),
                (503, "server_busy", "same_request_running"),
                (409, "conversation_conflict", "http_server._await_same_request"),
            ]
        finally:
            release.set()
        answer = owner.result(20)
    assert answer.status_code == 200 and "finished after 0" in answer.text
    again = h.post(path, body, headers)
    assert again.status_code == 200 and again.headers["x-dot-bridge-replayed"] == "true"
    assert again.content == answer.content
    assert len(h.asb.added) == 1 and not h.asb.interrupts


def test_repeat_while_writer_receives_rejected_admission(h, monkeypatch):
    rejected, release = Event(), Event()
    row = {"admissionOutcome": "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_REJECTED"}
    history = h.asb.list_turns
    attempts = []

    def reject(thread, text, *, client_user_message_id=None, **kwargs):
        attempts.append(client_user_message_id)
        row["clientUserMessageId"] = client_user_message_id
        rejected.set()
        assert release.wait(30)
        return row

    def list_turns(*args, **kwargs):
        return {"data": {"values": [row]}} if rejected.is_set() else history(*args, **kwargs)

    monkeypatch.setattr(h.asb, "add_user_message", reject)
    monkeypatch.setattr(h.asb, "list_turns", list_turns)
    with ThreadPoolExecutor(1) as jobs:
        owner = jobs.submit(Client(h, stream=False).say().post)
        try:
            assert rejected.wait(15)
            repeat = Client(h, stream=False).say()
            assert repeat.post() is None
            status, code, delay = repeat.failures[-1]
            assert (status, code) == (503, "server_busy")
            assert int(delay) > 0 and len(attempts) == 1 and attempts[0]
            clock = Mock(wraps=time)
            clock.monotonic.side_effect = lambda: time.monotonic() + replay.MAX_OUTAGE_S
            monkeypatch.setattr(replay, "time", clock)
            assert repeat.post() is None
            assert repeat.failures[-1] == (409, "conversation_conflict", None) and repeat.message == ENDED
            assert len(attempts) == 1
        finally:
            release.set()
        assert owner.result(20) is None
    assert not h.asb.added
