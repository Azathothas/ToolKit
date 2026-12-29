# SPDX-License-Identifier: 0BSD
"""Owner loss at the admission boundary. Restore actual registry snapshots against a fake ASB."""

import time

import pytest
from test_fix20_g2b import BODY, PAIR, call
from test_fix_f import adopt, finish_batch, server, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge.worker_plane import TurnHandle

SPAWN = dict(name="team", prompt="pear", request_key="first")
SEND = dict(name="team", message="lime", request_key="next")


def snapshot(d):
    with d.team.lock:
        return d.team._load(d.team._path("team"))


def orphan(d, state):
    with d.team.lock:
        state["owner"] = "a" * 32
        d.team.seen.clear()
        d.team._save(state)


def terminal(turn, answer="PEAR"):
    return dict(id=turn, status="completed", items=[{"agentMessage": {"text": answer}}])


def interrupted(dispatcher, monkeypatch, *, follow=False, batch=False, queued=False, ask=False):
    d, bundle = dispatcher
    asb = bundle.asb
    if follow:
        call(d, "spawn", **SPAWN)
        wait_ready(d, ["team"])
    records = []
    save = d.team._save

    def record(row):
        save(row)
        records.append(snapshot(d))

    monkeypatch.setattr(d.team, "_save", record)
    before = []

    def script(thread, turn, text):
        before.append(snapshot(d))
        if batch and "L" in text.splitlines()[-1]:
            return respond("FAST")(thread, turn, text)
        return []

    asb.script = script
    if follow:
        call(d, "send", **SEND)
    else:
        call(d, "spawn", **SPAWN, **({"assignments": PAIR} if batch else {}), **({"expect_input": True} if ask else {}))
    try:
        until = time.monotonic() + 5
        while time.monotonic() < until:
            row = snapshot(d)
            if batch:
                # The service has admitted the open turn too. Without its turn ID the recovery cannot prove it.
                sent = row["submissions"]["1"].get("right", {}).get("turn_id")
                if row.get("partial_batch", {}).get("parts") == {"left": "FAST"} and len(before) == 2 and sent:
                    break
            elif row["phase"] == "working" and before:
                break
            time.sleep(0.01)
        else:
            pytest.fail("Did not reach the crash point")
        if queued:
            call(d, "send", **SEND)
            row = snapshot(d)
    finally:
        from test_worker_plane import done

        asb.script = respond("finished")
        for request in list(asb.added):
            asb.feed(request["thread"]).put(done(request["thread"], request["turn"]))
        # Finishing one job can launch a queued successor under the same lock.
        # Join outside it so both can commit before we restore the crash snapshot.
        while True:
            with d.team.lock:
                threads = [job[1] for job in d.team.jobs.values()]
            if not threads:
                break
            for thread in threads:
                thread.join(15)
                assert not thread.is_alive(), d.team.jobs
        assert not d.team.jobs
        monkeypatch.setattr(d.team, "_save", save)
    orphan(d, row)
    return records[0], before[-1], asb.added[int(follow)]


def test_early_loss_reuses_exact_key(dispatcher, monkeypatch):
    d, b = dispatcher
    initial, _, _ = interrupted(dispatcher, monkeypatch)
    orphan(d, initial)
    call(d, "adopt", name="team")
    page = call(d, "result", name="team", verbose=True)
    assert page["retry_safe"] and page["request_key_reusable"]
    assert page["next_call"]["tool"] == "worker_spawn"
    assert tool(d, "spawn", **dict(SPAWN, prompt="changed"))["isError"]
    count = len(b.asb.added)
    retry = call(d, "spawn", **SPAWN)
    assert retry["turn"] == 2
    wait_ready(d, ["team"], all=True)
    assert call(d, "spawn", **SPAWN)["replayed"]
    assert len(b.asb.added) == count + 1


def test_busy_loss_with_dropped_send(dispatcher, monkeypatch):
    d, b = dispatcher
    _, before, request = interrupted(dispatcher, monkeypatch, queued=True)
    thread, turn = request["thread"], request["turn"]
    assert before["submissions"]["1"]["team"]["state"] == "dispatching"
    assert before["submissions"]["1"]["team"]["thread_id"] == thread
    b.asb.listed_turns[thread] = [{"id": turn, "status": "TURN_STATUS_IN_PROGRESS"}]
    adopted = call(d, "adopt", name="team")
    assert adopted["status"] == "recovering" and adopted["permitted_actions"] == ["observe"]
    assert adopted["dropped_turns"] == [2]
    page = call(d, "result", name="team")
    assert page["turn"] == 1 and page["dropped_turns"] == [2]
    b.asb.listed_turns[thread] = [terminal(turn)]
    ready = wait_ready(d, ["team"], n=2)
    assert ready[0]["recovered"] and ready[0]["text"] == "PEAR"
    assert ready[1]["follow_up"] == "dropped"
    assert call(d, "result", name="team")["text"] == "PEAR"
    assert ready[1]["request_key_reusable"]
    assert call(d, "send", **SEND)["turn"] == 3
    assert wait_ready(d, ["team"])[0]["status"] == "completed"


def test_lost_reply_rechecks_pinned_identity(dispatcher, monkeypatch):
    d, b = dispatcher
    _, _, request = interrupted(dispatcher, monkeypatch, follow=True)
    thread, turn = request["thread"], request["turn"]
    b.asb.listed_turns[thread] = [terminal("unrelated")]
    call(d, "adopt", name="team")
    unknown = call(d, "result", name="team", turn=2, verbose=True)
    assert unknown["status"] == "interrupted" and not unknown["retry_safe"]
    assert "No further action" not in unknown["suggested_action"]
    assert unknown["next_call"]["tool"] == "worker_result"
    b.asb.listed_turns[thread] *= 25
    b.asb.listed_turns[thread].append(terminal(turn, "LIME"))
    page = call(d, "result", **unknown["next_call"]["arguments"])
    assert page["status"] == "completed" and page["text"] == "LIME" and page["recovered"]
    assert call(d, "send", **SEND)["replayed"] and len(b.asb.added) == 2


def test_dispatch_without_receipt_never_guesses(dispatcher, monkeypatch):
    d, b = dispatcher
    _, before, request = interrupted(dispatcher, monkeypatch)
    orphan(d, before)
    b.asb.listed_turns[request["thread"]] = [terminal(request["turn"])]
    call(d, "adopt", name="team")
    page = call(d, "result", name="team", verbose=True)
    assert page["submission"] == "unknown" and not page["retry_safe"]
    assert page["next_call"]["arguments"]["turn"] == 1
    assert call(d, "spawn", **SPAWN)["replayed"]


def check_recovered_pair(d, page):
    read = page["next_call"]
    assert read["arguments"]["name"] == "left" and read["arguments"]["ack"]
    left = call(d, "result", **read["arguments"])
    assert left["text"] == "FAST"
    step = call(d, "result", name="team", turn=1)["next_call"]
    assert step == dict(
        tool="worker_result",
        arguments=dict(name="right", turn=1, verbose=True, ack=True, expected_generation_id=page["generation_id"]),
    )
    right = call(d, "result", **step["arguments"])
    assert not right["retry_safe"] and right["next_call"] is None


def test_mixed_batch_preserves_roster(dispatcher, monkeypatch):
    d, _ = dispatcher
    interrupted(dispatcher, monkeypatch, batch=True)
    call(d, "adopt", name="team")
    page = call(d, "result", name="team", turn=1, verbose=True)
    assert {a["name"]: a["status"] for a in page["assignments"]} == {"left": "completed", "right": "interrupted"}
    check_recovered_pair(d, page)


@pytest.mark.parametrize("compact", [True, False])
def test_orphan_advice(dispatcher, compact):
    d, _ = dispatcher
    call(d, "spawn", **SPAWN)
    wait_ready(d, ["team"])
    orphan(d, snapshot(d))
    row = call(d, "list", name="team", compact=compact)["agents"][0]
    assert row["status"] == "orphaned" and "worker_close" not in row["recovery"]
    assert row["next_call"] == dict(
        tool="worker_adopt", arguments=dict(name="team", expected_generation_id=row["generation_id"])
    )


def test_last_successful_extracts_valid_files(dispatcher, tmp_path):
    d, b = dispatcher
    b.asb.script = respond(BODY)
    call(d, "spawn", **SPAWN)
    wait_ready(d, ["team"])
    b.asb.script = respond("=== FILE: bad.bin (base64) ===\n!?!\n=== END FILE ===")
    call(d, "send", **SEND)
    wait_ready(d, ["team"])
    latest = call(d, "result", name="team", last_successful=True)["assignments"][0]
    assert latest["turn"] == 2 and latest["artifact_validation"] == "invalid"
    out = call(d, "result", name="team", last_successful=True, extract_files=True)
    assert out["turn"] == 1 and out["artifact_validation"] == "block_format"
    assert (tmp_path / "hello.txt").read_bytes() == b"hello\n"


@pytest.mark.parametrize("elapsed", [0, 5677])
def test_admission_timings(dispatcher, monkeypatch, elapsed):
    d, _ = dispatcher
    monkeypatch.setattr(TurnHandle, "run_ms", property(lambda self: elapsed))
    if elapsed:
        monkeypatch.setattr(TurnHandle, "error_code", property(lambda self: "turn_timeout"))
    call(d, "spawn", **SPAWN, timeout_s=2)
    page = wait_ready(d, ["team"], verbose=True)[0]
    if elapsed:
        assert page["error_code"] == "turn_timeout"
        assert page["timeout_overrun_ms"] == 3677 and page["requested_timeout_ms"] == 2000
        assert page["run_ms"] == elapsed
    else:
        info = page["settings"]["confirmed"]["team"]
        assert page["timing"] == "buffered"
        assert page.get("run_ms") is None and page["latency"].get("run_ms") is None
        assert info.get("duration_ms") is None and info.get("first_output_ms") is None


def test_second_exit_reattaches_without_resubmission(dispatcher, monkeypatch):
    d, b = dispatcher
    _, _, request = interrupted(dispatcher, monkeypatch)
    thread, turn = request["thread"], request["turn"]
    b.asb.listed_turns[thread] = [{"id": turn, "status": "TURN_STATUS_IN_PROGRESS"}]
    count = b.asb.attach_count
    call(d, "adopt", name="team")
    until = time.monotonic() + 2
    while b.asb.attach_count == count and time.monotonic() < until:
        time.sleep(0.02)
    assert b.asb.attach_count == count + 1
    state = snapshot(d)
    stop, observer, _ = d.team.jobs["team", 1]
    stop.set()
    observer.join(3)
    assert not observer.is_alive()
    orphan(d, state)
    b.asb.listed_turns[thread] = [terminal(turn)]
    assert call(d, "adopt", name="team")["recovered"]
    assert call(d, "result", name="team")["text"] == "PEAR"
    assert len(b.asb.added) == 1 and not b.asb.interrupts


def test_busy_batch_keeps_finished_member_readable(dispatcher, monkeypatch):
    d, b = dispatcher
    interrupted(dispatcher, monkeypatch, batch=True)
    for req in b.asb.added:
        b.asb.listed_turns[req["thread"]] = [{"id": req["turn"], "status": "TURN_STATUS_IN_PROGRESS"}]
    assert call(d, "adopt", name="team")["status"] == "running"
    assert call(d, "result", name="left", turn=1)["text"] == "FAST"
    assert call(d, "result", name="right", turn=1)["status"] == "recovering"
    assert call(d, "result", name="right").get("error_code") is None
    for req in b.asb.added:
        b.asb.listed_turns[req["thread"]] = [terminal(req["turn"], "SLOW")]
    wait_ready(d, ["right"])
    page = call(d, "result", name="team", turn=1)
    assert "FAST" in page["text"] and "SLOW" in page["text"]


def test_early_followup_retries_once(dispatcher, monkeypatch):
    d, b = dispatcher
    initial, _, _ = interrupted(dispatcher, monkeypatch, follow=True)
    orphan(d, initial)
    call(d, "adopt", name="team")
    page = call(d, "result", name="team", turn=2)
    assert page["retry_safe"] and page["next_call"]["tool"] == "worker_send"
    assert tool(d, "send", **dict(SEND, message="different"))["isError"]
    assert call(d, "send", **SEND)["turn"] == 3
    assert call(d, "send", **SEND)["replayed"]
    wait_ready(d, ["team"], all=True)
    assert len(b.asb.added) == 3


def test_unkeyed_early_loss_has_working_retry(dispatcher, monkeypatch):
    d, _ = dispatcher
    initial, _, _ = interrupted(dispatcher, monkeypatch)
    initial["requests"] = []
    initial["submissions"]["1"]["team"]["request_key"] = None
    orphan(d, initial)
    call(d, "adopt", name="team")
    page = call(d, "result", name="team", turn=1)
    step = page["next_call"]
    assert step["tool"] == "worker_spawn" and step["arguments"]["prompt"] == "pear"
    assert step["arguments"]["request_key"] and step["arguments"]["expected_generation_id"] == page["generation_id"]
    assert wait_ready(d, ["team"])[0]["status"] == "interrupted"
    assert call(d, "spawn", **step["arguments"])["turn"] == 2
    done = wait_ready(d, ["team"])[0]
    assert done["turn"] == 2 and done["status"] == "completed"


def test_timeout_override_in_batch(dispatcher, monkeypatch):
    d, _ = dispatcher
    call(d, "spawn", **SPAWN, assignments=PAIR)
    wait_ready(d, ["team"], all=True)
    monkeypatch.setattr(TurnHandle, "run_ms", property(lambda self: 5677))
    call(d, "send", **SEND, timeout_s=2)
    wait_ready(d, ["team"], all=True)
    page = call(d, "result", name="team", turn=2, verbose=True)
    assert all(a["timeout_overrun_ms"] == 3677 for a in page["assignments"])
    assert call(d, "result", name="left", turn=2)["requested_timeout_ms"] == 2000


def test_orphan_pending_result(dispatcher, monkeypatch):
    d, _ = dispatcher
    interrupted(dispatcher, monkeypatch)
    page = call(d, "result", name="team", turn=1)
    assert page["next_call"] == dict(
        tool="worker_adopt", arguments=dict(name="team", expected_generation_id=page["generation_id"])
    )


def test_unknown_read_then_completed_is_waitable(dispatcher, monkeypatch):
    d, b = dispatcher
    _, _, req = interrupted(dispatcher, monkeypatch)
    call(d, "adopt", name="team")
    page = call(d, "wait", names=["team"], timeout=0)["ready"][0]
    assert page["status"] == "interrupted"
    b.asb.listed_turns[req["thread"]] = [terminal(req["turn"])]
    assert page["next_call"]["arguments"]["ack"]
    recovered = call(d, "result", **page["next_call"]["arguments"])
    assert recovered["status"] == "completed" and recovered["text"] == "PEAR" and recovered["acknowledged"]
    assert not call(d, "wait", names=["team"], timeout=0)["ready"]
    assert call(d, "result", name="team", turn=1)["text"] == "PEAR"


def test_repeated_adopt_refreshes_unknown(dispatcher, monkeypatch):
    d, b = dispatcher
    _, _, req = interrupted(dispatcher, monkeypatch)
    assert call(d, "adopt", name="team")["status"] == "interrupted"
    b.asb.listed_turns[req["thread"]] = [terminal(req["turn"])]
    assert call(d, "adopt", name="team")["status"] == "completed"
    assert len(b.asb.added) == 1


def test_wrong_thread_is_unknown(dispatcher, monkeypatch):
    d, b = dispatcher
    _, _, req = interrupted(dispatcher, monkeypatch)
    b.asb.listed_turns[req["thread"]] = [dict(terminal(req["turn"]), threadId="other")]
    assert call(d, "adopt", name="team")["status"] == "interrupted"
    result = call(d, "result", name="team")
    assert result["submission"] == "unknown" and not result["retry_safe"]
    assert "PEAR" not in result["text"]


def test_coordinator_recovery_is_marked(dispatcher, monkeypatch):
    import json

    d, b = dispatcher
    initial, _, _ = interrupted(dispatcher, monkeypatch)
    initial["dot_receipt"] = {"room": "room", "after": "cursor", "run": "run", "input_tokens": 1}
    b.backend.resolve_dot = lambda _: ({"id": "dot"}, "room")
    orphan(d, initial)

    def answer(*args, **kwargs):
        return [
            dict(
                id="reply",
                is_from_dot=True,
                text=json.dumps(dict(run="run", workers=[dict(name="team", status="completed", answer="PEAR")])),
            )
        ]

    monkeypatch.setattr("dot_bridge.dots_workers.wait_for_dot_reply", answer)
    call(d, "adopt", name="team")
    page = wait_ready(d, ["team"])[0]
    assert page["status"] == "completed" and page["recovered"]


def test_unverified_history_is_recheckable(dispatcher, monkeypatch):
    d, b = dispatcher
    _, _, req = interrupted(dispatcher, monkeypatch)
    b.asb.listed_turns[req["thread"]] = [dict(id=req["turn"], status="completed", items=[])]
    b.asb.list_items = lambda *args, **kwargs: {"nextCursor": "truncated"}
    call(d, "adopt", name="team")
    page = call(d, "result", name="team", verbose=True)
    assert not page["retry_safe"] and page["next_call"]["tool"] == "worker_result"
    b.asb.listed_turns[req["thread"]] = [terminal(req["turn"])]
    assert call(d, "result", **page["next_call"]["arguments"])["text"] == "PEAR"


def test_only_unsubmitted_batch_member_can_retry(dispatcher, monkeypatch):
    d, _ = dispatcher
    interrupted(dispatcher, monkeypatch, batch=True)
    row = snapshot(d)
    row["submissions"]["1"]["right"].update(state="prepared", turn_id=None)
    orphan(d, row)
    call(d, "adopt", name="team")
    page = call(d, "result", name="team", turn=1)
    assert not page["retry_safe"]
    assert page["next_call"]["tool"] == "worker_result"
    left = call(d, "result", **page["next_call"]["arguments"])
    assert left["text"] == "FAST"
    own = call(d, "result", name="right", turn=1)
    retry = own["next_call"]
    assert retry == call(d, "result", name="team", turn=1)["next_call"]
    assert retry["tool"] == "worker_spawn" and own["retry_safe"]
    assert "assignments" in retry["arguments"] and retry["arguments"]["request_key"] != SPAWN["request_key"]
    assert wait_ready(d, ["right"])[0]["status"] == "interrupted"
    before = len(dispatcher[1].asb.added)
    assert call(d, "spawn", **(dict(SPAWN, assignments=PAIR) | retry["arguments"]))["turn"] == 2
    assert wait_ready(d, ["right"])[-1]["status"] == "completed"
    assert len(dispatcher[1].asb.added) == before + 1 and call(d, "result", name="left")["text"] == "FAST"


def test_close_recovering_never_claims_remote_cancel(dispatcher, monkeypatch):
    d, b = dispatcher
    _, _, req = interrupted(dispatcher, monkeypatch)
    b.asb.listed_turns[req["thread"]] = [{"id": req["turn"], "status": "TURN_STATUS_IN_PROGRESS"}]
    call(d, "adopt", name="team")
    closing = call(d, "close", name="team")
    assert closing["remote_cancel"] == "unavailable"
    assert closing["next_call"]["tool"] == "worker_wait"
    assert call(d, "close", name="team", discard_unread=True)["status"] == "closed"


def test_keyed_batch_retry_preserves_targets(dispatcher, monkeypatch):
    d, bundle = dispatcher
    initial, _, _ = interrupted(dispatcher, monkeypatch, batch=True)
    orphan(d, initial)
    call(d, "adopt", name="team")
    page = call(d, "result", name="team")
    assert page["retry_safe"]
    assert "assignments" in page["next_call"]["arguments"]
    assert "request_key" in page["next_call"]["arguments"]
    assert call(d, "spawn", **SPAWN, assignments=PAIR)["turn"] == 2
    wait_ready(d, ["team"], all=True)
    assert {req["text"].splitlines()[-1] for req in bundle.asb.added[-2:]} == {"L", "R"}


def test_conflicting_evidence_prefers_remote_identity(dispatcher, monkeypatch):
    d, b = dispatcher
    _, _, req = interrupted(dispatcher, monkeypatch)
    state = snapshot(d)
    state["submissions"]["1"]["team"]["state"] = "prepared"
    orphan(d, state)
    b.asb.listed_turns[req["thread"]] = [terminal(req["turn"])]
    call(d, "adopt", name="team")
    page = call(d, "result", name="team")
    assert page["status"] == "completed" and page["text"] == "PEAR"


def roster(page):
    return [(member["name"], member["status"]) for member in page["assignments"]]


@pytest.mark.parametrize("outcome", ["unknown", "running", "completed", "failed"])
def test_split_driver(dispatcher, tmp_path, outcome):
    """Replay split.py from the on-disk snapshot after A consumed fast and before slow finished."""
    from test_worker_plane import done

    a, bundle = dispatcher
    asb = bundle.asb
    args = dict(
        name="team",
        request_key="split",
        ephemeral=True,
        assignments=[dict(name="fast", prompt="short"), dict(name="slow", prompt="long")],
    )
    asb.script = lambda thread, turn, text: respond("FAST-673")(thread, turn, text) if text == "short" else []
    generation = call(a, "spawn", **args)["generation_id"]
    pin = dict(turn=1, expected_generation_id=generation, limit=130, verbose=True)
    try:
        assert wait_ready(a, ["fast"])[0]["text"] == "FAST-673"
        until = time.monotonic() + 5
        while time.monotonic() < until:
            state = snapshot(a)
            if state["submissions"]["1"]["slow"].get("turn_id"):
                break
            time.sleep(0.01)
        slow = state["submissions"]["1"]["slow"]
        assert slow["turn_id"]
        assert call(a, "list", compact=True)["agents"][0]["assignment_status"]["slow"]["status"] == "running"
        live = call(a, "result", name="team", **pin)
        default = call(a, "result", name="team")
    finally:
        # Let the original fake pump exit without leaving a thread behind.
        for request in asb.added:
            if request["text"] == "long":
                asb.feed(request["thread"]).put(done(request["thread"], request["turn"]))
        wait_ready(a, ["slow"])
        # The last save of this owner must not follow the restored state.
        finish_batch(a, "team")
    orphan(a, state)
    b = server(tmp_path, bundle, allow_codex=False, result_root=tmp_path)
    try:
        if outcome != "unknown":
            status = "TURN_STATUS_IN_PROGRESS" if outcome == "running" else outcome
            asb.listed_turns[slow["thread_id"]] = [dict(terminal(slow["turn_id"], "SLOW"), status=status)]
        adopted = call(b, "adopt", name="team")
        assert call(b, "spawn", **args)["replayed"]
        expected = [("fast", "completed"), ("slow", "interrupted" if outcome == "unknown" else outcome)]
        assert roster(call(b, "result", name="team", **pin)) == expected
        assert roster(call(b, "result", name="team")) == expected
        assert call(b, "result", name="fast", **pin)["text"] == "FAST-673"
        member_status = "recovering" if outcome == "running" else expected[1][1]
        assert call(b, "result", name="slow", **pin)["status"] == member_status
        inbox = call(b, "wait", names=["team"], timeout=0, include_text=False)
        if outcome == "running":
            assert inbox["pending"][0]["helpers"] == ["slow"]
        else:
            assert roster(inbox["ready"][0]) == expected
        successes = call(b, "result", name="team", last_successful=True)
        assert roster(successes) == [
            ("fast", "completed"),
            ("slow", "completed" if outcome == "completed" else "no_success"),
        ]
        call(b, "result", name="fast", turn=1, expected_generation_id=generation, save_to="fast.txt")
        assert (tmp_path / "fast.txt").read_bytes() == b"FAST-673"
        assert len(asb.added) == 2
        assert roster(live) == roster(default) == [("fast", "completed"), ("slow", "running")]
        assert [(h, v["status"]) for h, v in adopted["assignment_status"].items()] == expected
    finally:
        b.close()


def test_sparse_legacy_batch_keeps_original_roster(dispatcher, monkeypatch):
    d, _ = dispatcher
    interrupted(dispatcher, monkeypatch, batch=True)
    row = snapshot(d)
    row.pop("submissions")
    row["inflight"] = {"1": ["left"]}
    orphan(d, row)
    call(d, "adopt", name="team")
    result = call(d, "result", name="team", turn=1, verbose=True)
    assert roster(result) == [("left", "completed"), ("right", "interrupted")]
    check_recovered_pair(d, result)


def test_targeted_turn_does_not_invent_peer_completion(dispatcher):
    d, _ = dispatcher
    call(d, "spawn", **SPAWN, assignments=PAIR)
    wait_ready(d, ["team"], all=True)
    call(d, "send", name="right", message="another")
    wait_ready(d, ["right"])
    page = call(d, "result", name="team", turn=2)
    assert roster(page) == [("left", "not_in_this_turn"), ("right", "completed")]
    assert page["assignments"][0]["turn"] == 1
    assert "completion_id" not in page["assignments"][0]
    assert "assignments" not in call(d, "result", name="right", turn=2)
    current = call(d, "result", name="team")
    assert roster(current) == [("left", "completed"), ("right", "completed")]
    assert current["assignments"][0]["turn"] == 1
    left = call(d, "result", name="left", turn=1)
    assert current["assignments"][0]["completion_id"] == left["completion_id"]
    assert current["member_turns"] == {"left": 1, "right": 2}


def test_followup_cannot_hide_split(dispatcher, monkeypatch):
    d, _ = dispatcher
    interrupted(dispatcher, monkeypatch, batch=True)
    call(d, "adopt", name="team")
    call(d, "send", name="left", message="keep going")
    wait_ready(d, ["left"], all=True)
    summary = call(d, "result", name="team")
    assert summary["turn"] == 2
    assert roster(summary) == [("left", "completed"), ("right", "interrupted")]
    assert summary["assignments"][1]["turn"] == 1
    assert summary["next_call"]["arguments"]["name"] == "right"
    assert summary["next_call"]["arguments"]["turn"] == 1


def test_split_during_independent_followup(dispatcher):
    from test_worker_plane import done

    d, b = dispatcher
    b.asb.script = lambda thread, turn, text: [] if text == "R" else respond("FAST")(thread, turn, text)
    call(d, "spawn", name="team", assignments=PAIR)
    try:
        wait_ready(d, ["left"])
        call(d, "send", name="left", message="continue")
        wait_ready(d, ["left"])
        current = call(d, "result", name="team")
        assert current["turn"] == 2
        assert roster(current) == [("left", "completed"), ("right", "running")]
        assert current["pending_turns"] == [1]
        assert current["next_call"]["tool"] == "worker_wait"
        live = call(d, "list", compact=True)["agents"][0]["assignment_status"]
        assert live["left"]["turn"] == 2 and live["right"]["turn"] == 1
    finally:
        for req in b.asb.added:
            if req["text"] == "R":
                b.asb.feed(req["thread"]).put(done(req["thread"], req["turn"]))
        wait_ready(d, ["right"])


def test_retry_question_after_second_loss(dispatcher, monkeypatch):
    d, b = dispatcher
    original, _, _ = interrupted(dispatcher, monkeypatch, ask=True)
    orphan(d, original)
    adopt(d, "team")
    call(d, "spawn", **SPAWN, expect_input=True)
    wait_ready(d, ["team"], all=True)
    retried = snapshot(d)
    turn = retried["turns"].pop()
    assert turn["turn"] == 2 and turn["status"] == "needs_input"
    retried.update(status="running", inflight={"2": ["team"]}, submissions={"2": turn["submission_evidence"]})
    req = b.asb.added[-1]
    b.asb.listed_turns[req["thread"]] = [terminal(req["turn"], "Which fruit?")]
    orphan(d, retried)
    adopt(d, "team")
    page = call(d, "result", name="team", turn=2)
    assert page["status"] == "needs_input" and page["question"] == "Which fruit?"


def test_current_summary_distinguishes_active_followup(dispatcher):
    import threading

    d, bundle = dispatcher
    call(d, "spawn", **SPAWN, assignments=PAIR)
    wait_ready(d, ["team"], all=True)
    gate = threading.Event()
    bundle.asb.script = lambda *args: (gate.wait(5), respond("second")(*args))[1]
    try:
        call(d, "send", name="right", message="next")
        current = call(d, "result", name="team")
        assert roster(current) == [("left", "completed"), ("right", "running")]
        assert current["assignments"][1]["turn"] == 2
        assert "completion_id" not in current["assignments"][1]
        pinned = call(d, "result", name="team", turn=1)
        assert roster(pinned) == [("left", "completed"), ("right", "completed")]
    finally:
        gate.set()
        wait_ready(d, ["right"])
