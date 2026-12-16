# SPDX-License-Identifier: 0BSD
"""D14. Exercise provider retries through the offline HTTP harness and fake ASB."""

import json
from contextlib import nullcontext
from unittest.mock import Mock

import pytest
import test_r17_p6 as pool_cases
from test_provider_bridge import completed
from test_r17_p2 import gateway as gateway
from test_resilience import BODY, HEADERS, PATH
from test_worker_plane import done, notif

from dot_bridge import cli, replay
from dot_bridge.errors import AsbRpcError

base = pool_cases.base
config = pool_cases.config
pooled = pool_cases.gateway


def request(h):
    return h.post(PATH, BODY, HEADERS)


def lose(h):
    send = h.asb.add_user_message
    captured = {}

    def lost(thread, text, **kwargs):
        captured.update(thread=thread, message=kwargs.get("client_user_message_id", "missing"))
        raise AsbRpcError("lost submission reply", status_code=504)

    h.asb.add_user_message = lost
    try:
        assert request(h).status_code == 504
    finally:
        h.asb.add_user_message = send
    return captured["thread"], captured["message"]


def answer(message):
    return dict(
        id="original-turn",
        status="completed",
        clientUserMessageId=message,
        items=[{"agentMessage": {"text": "restored answer"}}],
    )


def denial(message):
    return dict(clientUserMessageId=message, admissionOutcome="ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_DENIED")


def receipt_path(h):
    (path,) = (h.home / ".dot_bridge" / "replay").glob("*.json")
    return path


def operator(h, monkeypatch, capsys, *args, code=0):
    monkeypatch.setattr(cli, "AuthManager", Mock())
    monkeypatch.setattr(cli, "AsbClient", lambda *a, **kw: nullcontext(h.asb))
    capsys.readouterr()
    result = cli.main(["replay", *args, "--json", "--codex-home", str(h.home)])
    out = capsys.readouterr().out
    assert result == code
    assert "original-turn" not in out and "question" not in out and "fork-" not in out
    return json.loads(out)


def test_lost_reply_admitted_behind_newer_turns(gateway):
    h = gateway
    thread, message = lose(h)
    assert message != "missing"
    h.asb.listed_turns[thread] = [
        dict(id=f"other-{n}", status="completed", clientUserMessageId=f"foreign-{n}") for n in range(26)
    ] + [answer(message)]
    h.restart()
    response = request(h)
    assert response.status_code == 200 and completed(response)["output_text"] == "restored answer"
    assert request(h).content == response.content
    assert not h.asb.added


def test_lost_reply_running_reattaches(gateway):
    h = gateway
    thread, message = lose(h)
    h.asb.listed_turns[thread] = [
        answer("foreign") | {"id": "foreign"},
        dict(id="live", status="IN_PROGRESS", clientUserMessageId=message),
    ]

    def reconnect(tid, **kwargs):
        kwargs["on_connected"]()
        yield notif("itemAgentMessageDelta", threadId=tid, turnId="live", delta="continued")
        yield done(tid, "live")

    h.asb.attach = reconnect
    response = request(h)
    assert response.status_code == 200 and completed(response)["output_text"] == "continued"
    assert not h.asb.added


def test_lost_reply_refused_resubmits_once(gateway):
    h = gateway
    thread, message = lose(h)
    h.asb.listed_turns[thread] = [denial(message)]
    reply = request(h)
    assert reply.status_code == 200
    assert request(h).content == reply.content
    assert len(h.asb.added) == 1


@pytest.mark.parametrize("case", ["empty", "different", "conflicting", "foreign", "read_error"])
def test_unknown_is_bounded_and_durable(gateway, monkeypatch, case):
    h = gateway
    thread, message = lose(h)
    if case == "different":
        h.asb.listed_turns[thread] = [answer("different")]
    if case == "conflicting":
        h.asb.listed_turns[thread] = [answer(message), dict(answer(message), id="another")]
    if case == "foreign":
        h.asb.listed_turns[thread] = [dict(answer(message), threadId="another")]
    if case == "read_error":
        h.asb.list_turns = Mock(side_effect=AsbRpcError("busy", status_code=503))
    first = request(h)
    assert first.status_code == 503 and not h.asb.added
    error = first.json()["error"]
    assert error["reconcile_after"] == int(first.headers["Retry-After"])
    assert "dot_bridge replay status" in error["message"] and "python -m" not in first.text
    assert "Retry shortly" not in first.text
    calls = len(h.asb.list_turns_calls)
    assert request(h).status_code == 503 and len(h.asb.list_turns_calls) == calls
    assert not h.asb.added
    if case == "empty":
        now = replay.time.time()
        monkeypatch.setattr(replay, "time", Mock(time=lambda: now, monotonic=replay.time.monotonic))
        for _ in range(8):
            now += 120
            response = request(h)
            assert response.status_code == 503 and 0 < int(response.headers["Retry-After"]) <= 60
        now += 120
        h.asb.listed_turns[thread] = [answer(message)]
        assert completed(request(h))["output_text"] == "restored answer" and not h.asb.added


def test_status_resolve_and_override(gateway, monkeypatch, capsys):
    h = gateway
    thread, message = lose(h)
    page = operator(h, monkeypatch, capsys, "status")
    (entry,) = page["pending"]
    assert entry["age_s"] >= 0 and entry["phase"] == "dispatching" and entry["lookup"] == "unknown"
    assert message not in json.dumps(page)
    ref = entry["ref"]
    operator(h, monkeypatch, capsys, "resolve", ref, code=1)
    h.asb.listed_turns[thread] = [answer(message)]
    assert operator(h, monkeypatch, capsys, "status")["pending"][0]["lookup"] == "admitted"
    operator(h, monkeypatch, capsys, "resolve", ref, code=1)
    assert receipt_path(h).exists()
    h.asb.listed_turns[thread] = []
    assert operator(h, monkeypatch, capsys, "resolve", ref, "--confirm-not-admitted")["cleared"]
    assert not operator(h, monkeypatch, capsys, "status")["pending"]


def test_operator_clears_verified_refusal(gateway, monkeypatch, capsys):
    h = gateway
    thread, message = lose(h)
    h.asb.listed_turns[thread] = [denial(message)]
    entry = operator(h, monkeypatch, capsys, "status")["pending"][0]
    assert entry["lookup"] == "not_admitted"
    assert operator(h, monkeypatch, capsys, "resolve", entry["ref"])["cleared"]
    assert request(h).status_code == 200 and len(h.asb.added) == 1
    operator(h, monkeypatch, capsys, "resolve", entry["ref"], code=1)


def test_pre_dispatch_crash_can_retry(gateway, monkeypatch):
    h = gateway
    original = replay.Receipt.save
    snapshots = []

    def save(self, **kwargs):
        original(self, **kwargs)
        if self.data.get("state") == "submitting":
            snapshots.append(self.path.read_bytes())

    monkeypatch.setattr(replay.Receipt, "save", save)
    lose(h)
    receipt_path(h).write_bytes(snapshots[0])
    assert request(h).status_code == 200 and len(h.asb.added) == 1


def test_pooled_unknown_preserves_retry_interval(pooled):
    h = pooled
    h.asb.add_user_message = Mock(side_effect=AsbRpcError("lost", status_code=504))
    headers = {"Idempotency-Key": "pool-retry", "thread-id": "pool-thread"}
    for _ in range(2):
        result = h.post(PATH, dict(BODY, stream=False), headers)
        assert result.status_code == 503
        assert result.json()["error"]["reconcile_after"] == int(result.headers["Retry-After"])
    assert h.asb.add_user_message.call_count == 1


def test_unlabelled_successor_is_not_proof(gateway):
    h = gateway
    thread, _ = lose(h)
    h.asb.listed_turns[thread] = [dict(id="somebody-else", status="completed")]
    assert request(h).status_code == 503 and not h.asb.added


def test_identity_in_scoped_items(gateway):
    h = gateway
    thread, message = lose(h)
    h.asb.listed_turns[thread] = [dict(id="other", status="completed"), dict(id="original", status="completed")]

    def items(tid, *, turn_id, limit):
        identity = message if turn_id == "original" else "different"
        return {
            "items": [
                {"item": {"userMessage": {"clientUserMessageId": identity}}},
                {"agentMessage": {"text": "verified"}},
            ]
        }

    h.asb.list_items = items
    result = request(h)
    assert result.status_code == 200 and completed(result)["output_text"] == "verified"
    assert not h.asb.added


def test_legacy_frontier_keeps_existing_single_successor(gateway):
    h = gateway
    thread, _ = lose(h)
    path = receipt_path(h)
    old = json.loads(path.read_text())
    for key in ("client_message_id", "phase", "created_at"):
        old.pop(key, None)
    path.write_text(json.dumps(old))
    h.asb.listed_turns[thread] = [dict(id="legacy", status="completed")]
    assert completed(request(h))["output_text"] == "from items"
    assert not h.asb.added


def test_fingerprint_race_only_one_resubmission(gateway):
    from concurrent.futures import ThreadPoolExecutor

    h = gateway
    thread, message = lose(h)
    h.asb.listed_turns[thread] = [denial(message)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(request, [h, h])
    assert first.status_code == second.status_code == 200 and first.content == second.content
    assert len(h.asb.added) == 1


def test_persist_admission_before_local_publication(gateway, monkeypatch):
    h = gateway
    from dot_bridge.worker_plane import WorkerSession

    start = WorkerSession.start_turn
    snapshots = []

    def snapshot(session, *args, **kwargs):
        handle = start(session, *args, **kwargs)
        snapshots.append(json.loads(receipt_path(h).read_text()))
        return handle

    monkeypatch.setattr(WorkerSession, "start_turn", snapshot)
    assert request(h).status_code == 200
    assert snapshots[0]["phase"] == "admitted" and snapshots[0].get("turn_id")


def test_legacy_age_survives_unsuccessful_checks(gateway, monkeypatch, capsys):
    import os

    h = gateway
    lose(h)
    path = receipt_path(h)
    old = json.loads(path.read_text())
    for key in ("client_message_id", "phase", "created_at"):
        old.pop(key, None)
    path.write_text(json.dumps(old))
    then = replay.time.time() - 5400
    os.utime(path, (then, then))
    before = operator(h, monkeypatch, capsys, "status")["pending"][0]
    assert request(h).status_code == 503
    after = operator(h, monkeypatch, capsys, "status")["pending"][0]
    assert after["age_s"] >= 5400 and after["ref"] == before["ref"]


def test_matching_admission_without_status_reattaches(gateway):
    h = gateway
    thread, message = lose(h)
    h.asb.listed_turns[thread] = [dict(id="live", clientUserMessageId=message)]

    def reconnect(tid, **kwargs):
        kwargs["on_connected"]()
        yield notif("itemAgentMessageDelta", threadId=tid, turnId="live", delta="attached")
        yield done(tid, "live")

    h.asb.attach = reconnect
    reply = request(h)
    assert reply.status_code == 200 and completed(reply)["output_text"] == "attached"
    assert not h.asb.added


def test_resolution_does_not_expire_a_completed_response(gateway):
    import os

    h = gateway
    lose(h)
    path = receipt_path(h)
    receipt = replay.Receipt(path)
    ref = receipt.reference()
    receipt.publish({}, {"output": []})
    then = replay.time.time() - replay.TTL - 10
    os.utime(path, (then, then))
    with pytest.raises(ValueError):
        replay.resolve(h.home, ref, h.asb, confirm_not_admitted=True)
    assert path.exists()


def test_prepared_crash_without_a_worker_can_be_resolved(tmp_path):
    with replay.claim(tmp_path, "a" * 64) as receipt:
        receipt.save(state="submitting", phase="prepared", key="fake")
        ref = receipt.reference()
    assert replay.resolve(tmp_path, ref, Mock())["cleared"]


def test_conflicting_phase_never_clears_acknowledged_submission(gateway):
    h = gateway
    thread, message = lose(h)
    path = receipt_path(h)
    saved = json.loads(path.read_text())
    path.write_text(json.dumps(dict(saved, phase="admitted")))
    h.asb.listed_turns[thread] = [denial(message)]
    assert request(h).status_code == 503 and not h.asb.added


def test_scoped_history_cannot_cross_turn_envelope(gateway):
    h = gateway
    thread, message = lose(h)
    h.asb.list_turns = Mock(return_value=dict(threadId=thread, turnId="other", turns=[answer(message)]))
    assert request(h).status_code == 503 and not h.asb.added


def test_same_thread_denied_followup(gateway):
    h = gateway
    first = completed(request(h))
    thread = h.asb.added[0]["thread"]
    history = dict(id=h.asb.added[0]["turn"], status="completed")
    h.asb.listed_turns[thread] = [history]
    send = h.asb.add_user_message

    def refused(tid, text, **kwargs):
        h.asb.listed_turns[tid] = [denial(kwargs["client_user_message_id"]), history]
        raise AsbRpcError("lost response", status_code=504)

    h.asb.add_user_message = refused
    follow = dict(BODY, input="second", previous_response_id=first["id"])
    assert h.post(PATH, follow, HEADERS).status_code == 504
    h.asb.add_user_message = send
    second = h.post(PATH, follow, HEADERS)
    assert second.status_code == 200
    assert h.post(PATH, follow, HEADERS).content == second.content
    assert len(h.asb.added) == 2 and h.asb.added[-1]["thread"] == thread


def test_cli_does_not_clear_a_new_submission(gateway, monkeypatch, capsys):
    h = gateway
    lose(h)
    ref = operator(h, monkeypatch, capsys, "status")["pending"][0]["ref"]
    path = receipt_path(h)
    receipt = replay.Receipt(path)
    receipt.dispatch()
    operator(h, monkeypatch, capsys, "resolve", ref, "--confirm-not-admitted", code=1)
    assert path.exists()


def test_older_page_client_identity(gateway):
    h = gateway
    thread, message = lose(h)
    h.asb.listed_turns[thread] = [
        dict(id=f"newer-{index}", clientUserMessageId=f"another-{index}", status="completed") for index in range(120)
    ] + [answer(message)]
    reply = request(h)
    assert reply.status_code == 200 and completed(reply)["output_text"] == "restored answer"
    assert not h.asb.added


def test_wire_uses_saved_request_identity():
    from dot_bridge.asb import AsbClient

    client = Mock()
    AsbClient.add_user_message(client, "fake-thread", "example", client_user_message_id="correlate")
    assert client.unary.call_args.args[1]["clientUserMessageId"] == "correlate"


def test_denial_cannot_override_item_evidence(gateway):
    h = gateway
    thread, message = lose(h)
    h.asb.listed_turns[thread] = [denial(message), dict(id="admitted", status="completed")]
    h.asb.list_items = Mock(return_value={"items": [{"userMessage": {"clientUserMessageId": message}}]})
    assert request(h).status_code == 503 and not h.asb.added


def test_absent_item_list_still_checks_message_identity(gateway):
    h = gateway
    thread, message = lose(h)
    h.asb.listed_turns[thread] = [dict(answer(message), items=None)]
    entry = replay.status(h.home, h.asb)["pending"][0]
    assert entry["lookup"] == "admitted"


def test_unlabelled_legacy_stub_is_unknown(gateway):
    h = gateway
    thread, _ = lose(h)
    path = receipt_path(h)
    old = json.loads(path.read_text())
    for key in ("client_message_id", "phase", "created_at"):
        old.pop(key, None)
    path.write_text(json.dumps(old))
    h.asb.listed_turns[thread] = [dict(id="unverified")]
    entry = replay.status(h.home, h.asb)["pending"][0]
    assert entry["lookup"] == "unknown"
