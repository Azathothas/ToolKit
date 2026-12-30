# SPDX-License-Identifier: 0BSD
"""Offline follow-up scenarios for the second FB review."""

import json
import threading
import time

from test_agent_tools import call, client, long_waits
from test_fix_f import resolve_next_call, tool, wait_ready
from test_followup_polish import _finish_stalled, _stalling, _team
from test_followup_polish import bundle as bundle
from test_fork_batch_isolation import _wait
from test_qa_blind_fixes import write_catalog
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge import dots_workers as dw
from dot_bridge.errors import BridgeError


def test_issue68_rejected_bicycle_followup(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    prompt = (
        "Without tools, sort these bicycle parts alphabetically, then return only their initials as one uppercase "
        "string, preserving duplicates: saddle, hub, spoke, bell, chain, pedal."
    )
    message = (
        "Using the same list, return only the full names of the two parts with the repeated initial, "
        "in the order you sorted them, separated by a comma and a space."
    )
    name = "sololetters"
    try:
        bundle.asb.script = respond("BCHPSS")
        first = call(a, "spawn", name=name, backend="dots", model="gpt-6.2-astra", effort="xhigh", prompt=prompt)[
            "structuredContent"
        ]
        assert _wait(a, (name,))["structuredContent"]["ready"][0]["text"] == "BCHPSS"
        exc = BridgeError("Local refusal.", code="upstream_unavailable", details={"local": True})
        import httpx

        exc.__cause__ = httpx.ConnectError("Offline test. No connection.")
        exc.retry_after = 0.01
        bundle.asb.add_error = exc
        send = dict(name=name, request_key="repeat", message=message)
        assert call(a, "send", **send)["structuredContent"]["turn"] == 2
        with long_waits(a):
            page = call(a, "wait", names=[name], verbose=True, timeout=30)["structuredContent"]["ready"][0]
        assert page["submission"] == "rejected" and page["remote_turn_created"] is False
        assert call(a, "list")["structuredContent"]["agents"][0]["status"] == "failed"
        pinned = call(a, "result", name=name, turn=2)["structuredContent"]
        assert pinned["retry_safe"] and pinned["retryable"]
        time.sleep(pinned.get("retry_after_ms", 10) / 1000)
        bundle.asb.add_error = None
        bundle.asb.script = respond("saddle, spoke")
        again = call(a, "send", **send)["structuredContent"]
        assert not again.get("replayed") and again["turn"] == 3
        assert again["generation_id"] == first["generation_id"]
        assert "same request_key" in pinned["suggested_action"]
        assert _wait(a, (name,))["structuredContent"]["ready"][0]["text"] == "saddle, spoke"
        assert call(a, "send", **send)["structuredContent"]["replayed"]
        old = call(a, "result", name=name, turn=2)["structuredContent"]
        assert not old.get("request_key_reusable") and old["next_call"] is None
        assert old["superseded_by"] == 3 and not old["retry_safe"]
        assert len(bundle.asb.added) == 2
        assert call(a, "close", name=name)["structuredContent"]["status"] == "closed"
    finally:
        a.close()


def test_generation_and_field_conflicts(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    spawn = dict(name="w", backend="dots", prompt="private-first", request_key="once")
    try:
        call(a, "spawn", **spawn)
        _wait(a, ("w",))
        changed = dict(spawn, prompt="private-second", effort="high")
        out = call(a, "spawn", **changed)["structuredContent"]
        assert out["changed_fields"] == ["effort", "prompt"]
        assert "private-" not in json.dumps(out)
        call(a, "close", name="w")
    finally:
        a.close()
    b = client(tmp_path, "host", bundle)
    try:
        for args in (spawn, changed):
            out = call(b, "spawn", **args)["structuredContent"]
            assert out["code"] == "request_key_retired" and "closed" in out["error"]
            assert "private-" not in json.dumps(out)
        assert out["changed_fields"] == ["effort", "prompt"]
        assert len(bundle.asb.added) == 1
        assert not call(b, "spawn", **dict(spawn, request_key="another"))["isError"]
        _wait(b, ("w",))
        call(b, "close", name="w")
        assert call(b, "spawn", **spawn)["isError"]
    finally:
        b.close()


def test_resolved_windows(tmp_path, bundle):
    write_catalog(tmp_path, [dict(slug="gpt-6.2-astra", context_window=272000, max_context_window=872000)])
    d = client(tmp_path, "host", bundle)
    try:
        view = _team(d, [dict(name="cli", prompt="hi", context_window="default"), dict(name="max", prompt="p")])
        assert view["window_policy"] == "mixed" and view["resolved_context_window"] == "mixed"
        assert view["windows"]["cli"] == dict(policy="standard", resolved=272000, estimated_effective=258400)
        assert view["windows"]["max"] == dict(policy="max", resolved=872000, estimated_effective=828400)
        _wait(d)
        page = call(d, "result", name="cli")["structuredContent"]
        assert page["resolved_context_window"] == 272000 and page["window_policy"] == "standard"
    finally:
        d.close()


def test_cloud_explanation(dispatcher):
    d, _ = dispatcher
    page = tool(d, "capabilities", refresh=True)["structuredContent"]
    assert {"null", "unknown", "ready", "unavailable"} <= page["cloud_config_help"].keys()
    assert "env_exec" not in json.dumps(page)


def test_range_and_eof(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("a\xe7z")
    tool(d, "spawn", name="solo", prompt="go")
    wait_ready(d, ["solo"])
    for args in (dict(limit=0), dict(offset=-1), dict(offset=4)):
        out = tool(d, "result", name="solo", **args)["structuredContent"]
        assert "3 characters" in out["error"] and "worker_result" in out["error"]
        assert out["total_chars"] == 3 and out["total_bytes"] == 4
    empty = tool(d, "result", name="solo", offset=3, save_to="empty")["structuredContent"]
    assert "0 to 2" in empty["error"] and empty["total_chars"] == 3
    for off, eof in ((0, False), (2, True), (3, True)):
        page = tool(d, "result", name="solo", offset=off, limit=1)["structuredContent"]
        assert page["eof"] == eof and page["total_bytes"] == 4


def test_activity_gap_and_phase(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("done")
    tool(d, "spawn", name="one", prompt="p")
    wait_ready(d, ["one"])
    stream = d.team._activity["one"]
    cursor = stream.changes.sequence
    for _ in range(70):
        stream.add("one", "phase", "verify")
    out = tool(d, "wait", names=["one"], cursor=cursor, include_text=False, timeout=0)["structuredContent"]
    gap, phase = out["activity"][:2]
    assert gap["kind"] == "gap" and gap["dropped"] == 6 and gap["from_cursor"] == cursor
    assert phase["message"] == "verify"
    after = tool(d, "wait", names=["one"], cursor=out["next_cursor"], timeout=0)["structuredContent"]
    assert all(item["kind"] != "gap" for item in after["activity"])


def test_member_receipt_and_latency(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    try:
        _team(a)
        _wait(a)
        call(a, "send", name="fast", message="again")
        with long_waits(a):
            page = call(a, "wait", all=True, include_text=False, verbose=True, timeout=30)["structuredContent"][
                "ready"
            ][0]
        assert page["name"] == "fast" and page["batch"] == "team" and page["completion_id"].endswith(":fast")
        assert page["admission_queue_ms"] == page["latency"]["admission_queue_ms"]
        assert page["fork_queue_ms"] == page["latency"]["fork_queue_ms"]
        assert "cleanup" in page["timing_scope"] and "transfer" in page["timing_scope"]
        assert call(a, "result", name="team", turn=2)["structuredContent"]["assignments"][0]["name"] == "fast"
    finally:
        a.close()


def test_mine_filters(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    b = client(tmp_path, "host", bundle)
    try:
        _team(a)
        _wait(a)
        assert call(b, "list", mine=True)["structuredContent"]["agents"] == []
        assert call(b, "wait", mine=True, names=["fast"], timeout=0)["structuredContent"]["code"] == "unknown_id"
        assert call(a, "list", mine=True)["structuredContent"]["agents"]
    finally:
        a.close()
        b.close()


def test_duplicate_file(dispatcher, tmp_path):
    d, b = dispatcher
    b.asb.script = respond("=== FILE: twice.txt ===\nabc\n=== END FILE ===\n" * 2)
    tool(d, "spawn", name="one", prompt="p")
    wait_ready(d, ["one"])
    out = tool(d, "result", name="one", extract_files=True, expected_files=["twice.txt"])["structuredContent"]
    assert "twice.txt" in out["error"] and "duplicate" in out["error"].lower()
    assert not (tmp_path / "twice.txt").exists()


def test_active_exports(dispatcher, tmp_path):
    d, b = dispatcher
    finish = threading.Event()
    b.asb.script = lambda *args: (finish.wait(6), respond("answer")(*args))[1]
    try:
        tool(d, "spawn", name="one", prompt="go")
        for args in (dict(save_to="a"), dict(extract_files=True), dict(export_artifacts=True), dict(turn=1)):
            reply = tool(d, "result", name="one", **args)
            assert not reply["isError"]
            assert reply["structuredContent"]["next_call"]["tool"] == "worker_wait"
            assert not (tmp_path / "a").exists()
    finally:
        finish.set()


def test_steer_route_and_phase(dispatcher):
    d, _ = dispatcher
    row = {
        "name": "one",
        "turn": 1,
        "route": "dot_worker",
        "send_receipts": {"key": {"turn": 1, "delivery": "acknowledged", "mode": "steered", "route": "dot_worker"}},
        "turns": [],
        "inflight": {"1": ["one"]},
    }
    assert d.team._replay(row, "key")["route"] == "dot_worker"
    assert "completed" in dw.batch_phase({"a": "completed", "b": "run"}, ["a", "b"])


def test_uncertain_member_guards_running_sibling(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    _stalling(bundle.asb)
    try:
        _team(a, [dict(name="slow", prompt="STALL"), dict(name="fast", prompt="hi")])
        _wait(a, ("fast",))
        with a.team.lock:
            row = a.team._load(a.team._path("team"))
            row["partial_batch"]["settings"]["confirmed"]["fast"].update(
                status="failed", diagnostics=dict(submission="unknown", remote_archive="unknown")
            )
            a.team._save(row)
        receipt = call(a, "close", name="team")["structuredContent"]
        assert receipt["status"] == "unread_results" and receipt["uncertain_members"] == ["fast"]
        assert not a.team._load(a.team._path("team")).get("closing")
    finally:
        _finish_stalled(bundle.asb)
        a.close()


def test_mixed_rejection_keeps_key(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    try:
        _team(a)
        _wait(a)
        real = bundle.asb.add_user_message

        def reject(tid, text, **kw):
            if kw.get("effort") == "medium":
                raise BridgeError("Refused", code="upstream_unavailable", details={"local": True})
            return real(tid, text, **kw)

        bundle.asb.add_user_message = reject
        send = dict(name="team", message="again", request_key="both")
        call(a, "send", **send)
        _wait(a)
        changed = call(a, "send", **dict(send, message="new text"))["structuredContent"]
        assert changed["changed_fields"] == ["message"]
        assert call(a, "send", **send)["structuredContent"]["replayed"]
        assert len(bundle.asb.added) == 3
    finally:
        a.close()


def test_tombstone_principals(dispatcher, monkeypatch):
    d, _ = dispatcher
    row = dict(name="w", id="fixture", request_hashes={"once": "digest"})
    for owner in ("alpha", "beta"):
        monkeypatch.setattr(d.team, "_custody", lambda owner=owner: ("http", owner))
        assert d.team._tombstone("w") is None
        d.team._bury(row, {})
    monkeypatch.setattr(d.team, "_custody", lambda: ("http", "alpha"))
    assert d.team._tombstone("w")["retired_keys"]


def test_running_completion_pin(dispatcher):
    d, b = dispatcher
    gate = threading.Event()
    b.asb.script = lambda *args: (gate.wait(6), respond("ok")(*args))[1]
    try:
        first = tool(d, "spawn", name="w", prompt="go")["structuredContent"]
        pin = first["generation_id"] + ":1:w"
        out = tool(d, "result", name="w", expected_completion_id=pin)
        assert not out["isError"] and out["structuredContent"]["status"] == "running"
        assert tool(d, "result", name="w", expected_completion_id=pin + "wrong")["isError"]
    finally:
        gate.set()


def test_steer_replay_after_route_change(dispatcher):
    d, _ = dispatcher
    receipt = dict(name="w", turn=1, route="dot_worker_shared", fallback=True, mode="steered", delivery="acknowledged")
    row = dict(
        name="w",
        turn=2,
        route="dot_worker",
        id="g",
        helpers=["w"],
        send_receipts={"s": receipt},
        turns=[dict(turn=1, status="completed", route=None)],
    )
    replay = d.team._replay(row, "s")
    assert replay["route"] == "dot_worker_shared" and replay["fallback"]


def test_lost_reply_retains_duplicate_protection(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    try:
        call(a, "spawn", name="w", backend="dots", prompt="go")
        _wait(a, ("w",))
        bundle.asb.add_error = BridgeError("Unknown outcome.", code="upstream_unavailable")
        args = dict(name="w", message="again", request_key="key")
        call(a, "send", **args)
        page = _wait(a, ("w",))["structuredContent"]["ready"][0]
        assert not page.get("request_key_reusable")
        replay = call(a, "send", **args)["structuredContent"]
        assert replay["replayed"] and replay["turn"] == 2
        conflict = call(a, "send", **dict(args, message="changed"))["structuredContent"]
        assert conflict["changed_fields"] == ["message"]
    finally:
        a.close()


def test_latency_separates_slot_preparation_and_fork():
    marks = dict(slot_admitted=2, acquire=3, acquired=5, drive=5, admitted=6, end=7, fork_queue_ms=400, close_ms=200)
    split = dw.latency(marks, 0, 7)
    assert split["admission_queue_ms"] == 2000 and split["setup_ms"] == 1000
    assert split["fork_queue_ms"] == 400 and split["acquire_ms"] == 1400
    assert split["acquire_cleanup_ms"] == 200
    assert sum(value for key, value in split.items() if key != "e2e_ms") == split["e2e_ms"]


def test_keyed_targeted_retry_preserves_assignment(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    try:
        _team(a)
        _wait(a)
        bundle.asb.add_error = BridgeError("Refused.", code="upstream_unavailable", details={"local": True})
        args = dict(name="fast", message="again", request_key="only")
        call(a, "send", **args)
        page = _wait(a)["structuredContent"]
        rejected = page["ready"][0]
        assert rejected["name"] == "fast" and rejected["request_key_reusable"]
        assert resolve_next_call(page, rejected)["arguments"]["name"] == "fast"
        assert "fresh request_key" not in json.dumps(rejected)
        bundle.asb.add_error = None
        retry = call(a, "send", **args)["structuredContent"]
        assert not retry.get("replayed") and retry["turn"] == 3
        assert _wait(a)["structuredContent"]["ready"][0]["name"] == "fast"
    finally:
        a.close()


def test_complete_save_eof_and_bytes(dispatcher, tmp_path):
    d, b = dispatcher
    d.team.max_chars = 2
    b.asb.script = respond("alpha")
    tool(d, "spawn", name="write", prompt="go")
    wait_ready(d, ["write"])
    out = tool(d, "result", name="write", save_to="report")["structuredContent"]
    assert out["eof"] and out["total_bytes"] == 5 and (tmp_path / "report").read_bytes() == b"alpha"


def test_closed_generation_expiry(dispatcher, monkeypatch):
    d, _ = dispatcher
    row = dict(name="w", id="fixture", request_hashes={"once": "digest"})
    d.team._bury(row, {})
    mark = d.team._tombstone("w")
    assert "once" not in json.dumps(mark)
    from dot_bridge import agents

    now = time.time()
    monkeypatch.setattr(agents.time, "time", lambda: now + agents.CLOSED_NAME_TTL_S + 1)
    d.team._check_retired_key("w", "once", {})


def test_failed_tombstone_write_can_retry(dispatcher, monkeypatch):
    from dot_bridge import agents

    d, b = dispatcher
    b.asb.script = respond("yes")
    args = dict(name="w", prompt="go", request_key="old")
    tool(d, "spawn", **args)
    wait_ready(d, ["w"])
    real = agents._atomic_write_json

    def fail(path, row):
        if path.suffix == ".closed":
            raise OSError("temporary failure")
        return real(path, row)

    with monkeypatch.context() as scoped:
        scoped.setattr(agents, "_atomic_write_json", fail)
        assert tool(d, "close", name="w")["structuredContent"]["code"] == "cleanup_pending"
    assert tool(d, "close", name="w")["structuredContent"]["status"] == "closed"
    assert tool(d, "spawn", **args)["structuredContent"]["code"] == "request_key_retired"
