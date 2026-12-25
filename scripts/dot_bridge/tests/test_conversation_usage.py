# SPDX-License-Identifier: 0BSD
"""Usage of remote gateway clients, one row for each conversation (issue 184)."""

import json
from unittest.mock import Mock

import pytest
from provider_harness import Harness
from test_usage_report import _run, ctx, meta, rec, rollout, write_rollout
from test_worker_plane import done, notif

from dot_bridge import analytics, hedge
from dot_bridge.analytics import AnalyticsLedger, response_digest
from dot_bridge.profiles import resolve_profile
from dot_bridge.worker_plane import short_hash

THREADS = [f"machine-{m}-thread-{t}" for m in "abc" for t in "12"]


def sessions(home, *argv):
    rc, text = _run(home, ["--by", "session", "--offline", "--json", *argv])
    assert rc == 0
    return json.loads(text)


def record(home, response, *, total=100, **fields):
    profile = resolve_profile(codex_home=home).name
    fields = (
        dict(profile=profile, client_home=home, plane="dot_worker", model="gpt-6.2-sol", status="completed") | fields
    )
    fields.setdefault("ts", "2026-12-10T10:00:02Z")
    usage = {"input_tokens": total, "output_tokens": 0, "total_tokens": total, "cached_input_tokens": 0}
    AnalyticsLedger(home).record_turn(**fields, response_id=response, usage=usage if total else None)


def test_gateway_rows_name_the_conversation_of_the_access_log(tmp_path):
    h = Harness(tmp_path)
    h.bundle.ledger = AnalyticsLedger(h.home)
    h.bundle.asb = h.asb

    def answer(thread, turn, text):
        count = {"inputTokens": "90", "outputTokens": "10", "totalTokens": "100", "cachedInputTokens": "0"}
        return [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="ok"),
            notif(
                "threadTokenUsageUpdated",
                threadId=thread,
                turnId=turn,
                tokenUsage={"last": count, "total": count, "modelContextWindow": "272000"},
            ),
            done(thread, turn),
        ]

    h.asb.script = answer
    try:
        body = dict(model="gpt-6.2-sol", input="check")
        for thread in THREADS:
            assert h.post("/v1/responses", body, {"thread-id": thread}).status_code == 200
        assert h.post("/v1/responses", body).status_code == 200
        message = dict(model="gpt-6.2-sol", max_tokens=99, messages=[dict(role="user", content="check")])
        assert (
            h.post(
                "/v1/messages", message, {"thread-id": "messages-thread", "anthropic-version": "2023-06-01"}
            ).status_code
            == 200
        )
        logged = {row["conv"] for row in h.log(7) if row.get("conv")}
    finally:
        h.stop()
    rows = AnalyticsLedger(h.home).read_records()
    assert logged == {short_hash(t) for t in THREADS}
    assert {r["conv"] for r in rows if r.get("conv") and r["surface"] == "responses"} == logged
    assert not any(thread in json.dumps(rows) for thread in THREADS)
    groups = sessions(h.home, "--source", "bridge")["rows"]
    assert {g["key"] for g in groups} == {f"bridge:conversation:{c}" for c in logged} | {"bridge:-"}


def test_each_remote_conversation_has_a_row_and_the_sum_stays(tmp_path):
    for index, thread in enumerate(THREADS):
        for turn in range(2):
            record(tmp_path, f"resp-{index}-{turn}", total=100 + index, conv=short_hash(thread))
    before = sessions(tmp_path, "--source", "bridge")
    assert len(before["rows"]) == 6
    assert sum(g["total"] for g in before["rows"]) == before["totals"]["total"] == 2 * 615
    _, table = _run(tmp_path, ["--by", "session", "--offline", "--source", "bridge", "--no-color"])
    for thread in THREADS:
        assert f"Conversation {short_hash(thread)}" in table
    assert "No session" not in table
    record(tmp_path, "resp-anonymous", total=7)
    after = sessions(tmp_path, "--source", "bridge")
    assert {g["key"]: g["total"] for g in after["rows"]}["bridge:-"] == 7
    assert after["totals"]["total"] == 2 * 615 + 7


def test_messages_rows_keep_their_rule(tmp_path):
    record(tmp_path, "resp-m", surface="messages", conv=short_hash("messages-thread"))
    assert [g["key"] for g in sessions(tmp_path, "--source", "bridge")["rows"]] == ["bridge:-"]


@pytest.mark.parametrize("tokens", [50, 0])
def test_a_joined_local_session_stands_for_its_conversation(tmp_path, tokens):
    usage = {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0, "total_tokens": 100}
    lines = meta(provider="dot_bridge"), ctx("gpt-6.2-sol", "t1"), rec("resp-local", usage, "gpt-6.2-sol")
    write_rollout(tmp_path, "local", rollout(*lines))
    local = short_hash("sess-1")
    record(tmp_path, "resp-local", conv=local)
    # A second exchange of the same conversation that the session file does not hold.
    record(tmp_path, "resp-lost", total=tokens, conv=local, status="failed")
    record(tmp_path, "resp-remote", conv=short_hash("remote"))
    assert response_digest("resp-local") in (tmp_path / ".dot_bridge" / "analytics.jsonl").read_text()
    data = sessions(tmp_path)
    keys = {g["key"]: g["total"] for g in data["rows"]}
    assert f"bridge:conversation:{local}" not in keys
    assert keys[f"bridge:conversation:{short_hash('remote')}"] == 100
    assert data["totals"]["total"] == sum(keys.values()) == 200 + tokens


def test_a_session_outside_the_window_does_not_stand_for_its_conversation(tmp_path):
    usage = {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0, "total_tokens": 100}
    lines = meta(provider="dot_bridge"), ctx("gpt-6.2-sol", "t1"), rec("resp-local", usage, "gpt-6.2-sol")
    write_rollout(tmp_path, "local", rollout(*lines))
    local = short_hash("sess-1")
    record(tmp_path, "resp-local", conv=local)
    record(tmp_path, "resp-late", total=40, conv=local, ts="2026-12-20T10:00:00Z")
    data = sessions(tmp_path, "--since", "2026-12-15")
    assert {g["key"]: g["total"] for g in data["rows"]} == {f"bridge:conversation:{local}": 40}


def test_each_request_starts_without_a_conversation(tmp_path):
    with analytics.client_context("one"):
        analytics.set_conversation(short_hash("one"))
        # A race keeps the conversation for rows that another thread writes later.
        race = hedge.prepare(Mock(), ledger=None, profile="p", started=0, deadline=0)
        assert race.origin["conv"] == short_hash("one")
        with analytics.client_context("two"):
            assert analytics.current_conversation() is None
    assert analytics.current_conversation() is None
