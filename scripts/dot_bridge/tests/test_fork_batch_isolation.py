# SPDX-License-Identifier: 0BSD
"""Batch forks: a lost Fork reply is looked up and retried, one member's failed start fails only that
member, an uncertain fork settles to a final state, and batch status and advice agree on every view."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_agent_tools import call, client
from test_worker_plane import SRC_A, FakeAsb, FakeBackend, done, make_pool, notif

from dot_bridge import worker_plane
from dot_bridge.errors import AsbRpcError


def _503():
    return AsbRpcError(
        "ASB ThreadService/Fork error: upstream connect error or disconnect/reset before headers",
        method="ThreadService/Fork",
        status_code=503,
    )


class LostReplyAsb(FakeAsb):
    """Fork RPCs can lose their reply after the server made the fork (`commit_lost`), and ListThreads
    lists every unarchived fork with its source and creation time."""

    def __init__(self) -> None:
        super().__init__()
        self.commit_lost = 0
        self.lost_ids: list[str] = []
        self.fail_fork_at: int | None = None  # 1-based Fork call that gets a 503 before any fork is made

    def fork_thread(self, tid, **kw):
        if self.fail_fork_at is not None and len(self.forks) + 1 == self.fail_fork_at:
            self.fail_fork_at = None
            self.forks.append({"source": tid, "failed": True})
            raise _503()
        if self.commit_lost:
            self.commit_lost -= 1
            res = super().fork_thread(tid, **kw)
            self.lost_ids.append(res["thread"]["id"])
            self.meta[res["thread"]["id"]]["forkedFromId"] = tid
            raise _503()
        res = super().fork_thread(tid, **kw)
        self.meta[res["thread"]["id"]]["forkedFromId"] = tid
        return res

    def list_threads(self, *, limit=50, cursor=None, originators=None):
        self.asb_list_threads_calls.append({"originators": list(originators or [])})
        if self.asb_threads_error is not None:
            raise self.asb_threads_error
        values = [
            {"id": tid, "createdAt": meta.get("createdAt", int(time.time())), **meta}
            for tid, meta in self.meta.items()
            if meta.get("forkedFromId") and tid not in self.archived
        ]
        return {"data": {"values": values}}


@pytest.fixture
def settle_now(monkeypatch):
    monkeypatch.setattr(worker_plane, "FORK_SETTLE_S", 0.0)
    monkeypatch.setattr(worker_plane, "FORK_PEER_GRACE_S", 0.0)
    monkeypatch.setattr(worker_plane, "FORK_BACKOFF_S", (0.01, 0.01))


def _states(pool):
    return [entry["state"] for entry in pool.forks._load()["uncertain"].values()]


def test_settle_waits_for_the_settle_delay(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_plane, "FORK_BACKOFF_S", (0.01, 0.01))
    asb = LostReplyAsb()
    asb.fork_errors[SRC_A] = [_503()]
    pool = _pool(tmp_path, asb)
    try:
        with pytest.raises(Exception, match="Fork outcome unknown"):
            # No fork of the source is listed at all: nothing proves the listing would show one.
            pool.acquire("k1", **ACQUIRE)
        assert len(asb.forks) == 1
        (ref,) = pool.forks.unsettled()
        # A complete lookup found nothing, but a late fork may still appear: not final yet.
        assert pool.reconcile_forks() == {ref: "pending"}
        monkeypatch.setattr(worker_plane, "FORK_SETTLE_S", 0.0)
        assert pool.reconcile_forks() == {ref: "not_needed"}
    finally:
        pool.close()


ACQUIRE = dict(model="gpt-6.3-astra", effort="xhigh", context_window=None, tools=[], developer_instructions="w")


def _pool(tmp_path, asb):
    return make_pool(tmp_path, FakeBackend(), asb, source_originators=("orbit_cca", "orbit_cca_web"))


# --- the pool: a lost Fork reply ---


def test_lost_fork_with_no_ownership_proof_stops(tmp_path, settle_now):
    asb = LostReplyAsb()
    asb.commit_lost = 1
    pool = _pool(tmp_path, asb)
    try:
        with pytest.raises(Exception, match="Fork outcome unknown"):
            pool.acquire("k1", **ACQUIRE)
        assert asb.lost_ids and not asb.archived and len(asb.forks) == 1
        assert _states(pool) == ["ambiguous"]
    finally:
        pool.close()


def test_lost_fork_reply_with_nothing_made_settles_not_needed(tmp_path, settle_now):
    asb = LostReplyAsb()
    pool = _pool(tmp_path, asb)
    try:
        # A live sibling fork of the source shows the listing can see this source's forks.
        pool.forks.note_made(asb.fork_thread(SRC_A)["thread"]["id"])
        asb.fork_errors[SRC_A] = [_503()]
        session = pool.acquire("k1", **ACQUIRE)
        assert session.thread_id and asb.archived == []
        assert _states(pool) == ["not_needed"]
    finally:
        pool.close()


def test_unreadable_lookup_keeps_the_attempt_open_and_never_retries(tmp_path, settle_now):
    asb = LostReplyAsb()
    asb.commit_lost = 1
    asb.asb_threads_error = _503()
    pool = _pool(tmp_path, asb)
    try:
        with pytest.raises(Exception, match="Fork outcome unknown"):
            pool.acquire("k1", **ACQUIRE)
        # No second Fork: whether the first one made a thread is still unknown.
        assert len(asb.forks) == 1
        (ref,) = pool.forks.unsettled()
        assert pool.reconcile_forks([ref]) == {ref: "pending"}
        asb.asb_threads_error = None
        assert pool.reconcile_forks([ref]) == {ref: "ambiguous"} and not asb.archived
    finally:
        pool.close()


def test_a_journaled_peer_fork_is_never_taken_for_the_lost_one(tmp_path, settle_now):
    asb = LostReplyAsb()
    pool = _pool(tmp_path, asb)
    try:
        peer = asb.fork_thread(SRC_A)["thread"]["id"]
        pool.forks.note_made(peer)  # as a peer process does before it releases the source gate
        asb.fork_errors[SRC_A] = [_503()]
        pool.acquire("k1", **ACQUIRE)
        assert peer not in asb.archived
    finally:
        pool.close()


# --- agents: batches ---


@pytest.fixture
def bundle(monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    asb = LostReplyAsb()

    def script(thread, turn, text):
        if "FAIL" in text.splitlines()[-1]:
            return [done(thread, turn, "TURN_STATUS_FAILED")]
        last = text.splitlines()[-1]
        reply = "[[NEEDS_INPUT]] Which file?" if "ASK" in last else "answer to: " + last
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=reply), done(thread, turn)]

    asb.script = script
    return SimpleNamespace(
        asb=asb,
        backend=FakeBackend(),
        ledger=Mock(),
        quota=Mock(),
        sessions=Mock(),
        profile_name="default",
        ws=None,
        delegates=Mock(),
    )


def _spawn(a, prompts, request_key=None, **extra):
    tasks = [dict(name=n, prompt=p, ephemeral=True, **extra.get(n, {})) for n, p in prompts.items()]
    args = dict(name="team", prompt="common", backend="dots", assignments=tasks)
    if request_key:
        args["request_key"] = request_key
    out = call(a, "spawn", **args)
    assert not out["isError"], out
    return out


def _wait(a, names=("team",)):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        out = call(a, "wait", names=list(names), all=True, timeout=2)
        if out["structuredContent"].get("ready"):
            return out
    raise AssertionError("no result")


QUAD = {"q3byte": "task byte", "q3bad": "task bad", "q3ask": "task ask", "q3big": "task big"}


def test_one_fork_503_in_a_four_member_batch_is_retried_and_all_succeed(tmp_path, bundle, settle_now):
    # As live: the fourth fork of the batch gets the 503 while its siblings' forks are listed.
    bundle.asb.fail_fork_at = 4
    a = client(tmp_path, "host", bundle)
    _spawn(a, QUAD)
    page = _wait(a)["structuredContent"]["ready"][0]
    assert page["status"] == "completed", page
    assert all(f"answer to: {p}" in page["text"] for p in QUAD.values())
    assert len(bundle.asb.forks) == 5 and len(bundle.asb.added) == 4  # one Fork retried, no turn twice
    closed = call(a, "close", name="team")["structuredContent"]
    assert closed["status"] == "closed" and closed["remote_archive"] == "confirmed"
    a.close()


def test_first_fork_503_without_a_listed_sibling_fails_only_that_member(tmp_path, bundle, settle_now):
    # Nothing listed proves ListThreads shows this source's forks: no blind retry, one member fails alone.
    bundle.asb.fail_fork_at = 1
    a = client(tmp_path, "host", bundle)
    _spawn(a, QUAD)
    page = _wait(a)["structuredContent"]["ready"][0]
    assert page["status"] == "partial_failure", page
    (failed,) = page["failed_members"]
    assert failed["error_code"] == "worker_unavailable"
    assert sum(f"answer to: {p}" in page["text"] for p in QUAD.values()) == 3
    assert len(bundle.asb.forks) == 4
    closed = call(a, "close", name="team")["structuredContent"]
    assert closed["status"] == "closed" and closed["remote_archive"] == "confirmed", closed
    a.close()


def test_an_unsettled_fork_fails_only_its_member_and_close_settles_it(tmp_path, bundle, settle_now, monkeypatch):
    asb = bundle.asb
    asb.commit_lost = 1
    asb.asb_threads_error = _503()  # the lookup cannot run: the member's fork stays uncertain
    a = client(tmp_path, "host", bundle)
    _spawn(a, QUAD)
    out = _wait(a)
    page = out["structuredContent"]["ready"][0]
    assert page["status"] == page["error_code"] == "partial_failure", page
    (failed,) = page["failed_members"]
    assert failed["error_code"] == "worker_unavailable"
    done_members = [n for n in QUAD if n != failed["name"]]
    assert all(f"answer to: {QUAD[n]}" in page["text"] for n in done_members)
    actions = {m["name"]: m for m in page["member_actions"]}
    assert set(actions) == {failed["name"]}
    inspect = actions[failed["name"]]
    assert inspect["action"] == "inspect" and not inspect["retry_safe"]
    assert (
        page["next_call"]
        == inspect["next_call"]
        == dict(
            tool="agent_result",
            arguments=dict(
                name=failed["name"], turn=1, verbose=True, ack=True, expected_generation_id=page["generation_id"]
            ),
        )
    )
    checked = call(a, "result", **page["next_call"]["arguments"])["structuredContent"]
    assert checked["next_call"] is None and not checked["retry_safe"]
    assert out["isError"] is False  # other members returned usable answers
    assert len(asb.forks) == 4  # no blind second Fork for the uncertain one

    # The lookup is still impossible: close names the exact next call instead of an operator task.
    monkeypatch.setattr(worker_plane, "FORK_SETTLE_S", 3600.0)
    first = call(a, "close", name="team")["structuredContent"]
    assert first["status"] == "cleanup_pending" and first["remote_archive"] == "pending"
    assert first["retry_after_s"] > 0
    assert first["next_call"] == dict(
        tool="agent_close", arguments=dict(name="team", expected_generation_id=first["generation_id"])
    )
    assert "reconciliation_required" not in first
    listed = call(a, "list")["structuredContent"]["agents"][0]
    assert listed["status"] == "cleanup_pending" and listed["next_call"]["tool"] == "agent_close"

    # The listing works again and the settle delay has passed: the next close is final.
    asb.asb_threads_error = None
    monkeypatch.setattr(worker_plane, "FORK_SETTLE_S", 0.0)
    final = call(a, "close", **first["next_call"]["arguments"])["structuredContent"]
    assert final["status"] == "closed" and final["remote_archive"] == "ambiguous", final
    assert asb.lost_ids[0] not in asb.archived
    assert call(a, "list")["structuredContent"]["agents"] == []
    a.close()


def test_janitor_settles_an_uncertain_fork_without_a_client(tmp_path, settle_now):
    asb = LostReplyAsb()
    asb.commit_lost = 1
    asb.asb_threads_error = _503()
    pool = _pool(tmp_path, asb)
    try:
        with pytest.raises(Exception, match="Fork outcome unknown"):
            pool.acquire("k1", **ACQUIRE)
        asb.asb_threads_error = None
        out = pool.janitor_pass()
        assert list(out["uncertain_forks"].values()) == ["ambiguous"]
        assert pool.forks.unsettled() == []
    finally:
        pool.close()


def test_an_older_unknown_receipt_without_a_ref_archives_nothing(tmp_path, bundle, settle_now):
    from dot_bridge import dots_workers

    asb = bundle.asb
    pool = _pool(tmp_path / "w", asb)
    try:
        now = time.time()
        orphan = asb.fork_thread(SRC_A)["thread"]["id"]  # what the lost reply may have made, never registered
        asb.meta[orphan]["createdAt"] = int(now - 595)
        pool.discover_sources()
        row = {
            "id": "g1",
            "name": "team",
            "helpers": ["x"],
            "turn": 1,
            "turns": [
                {
                    "turn": 1,
                    "status": "failed",
                    "started_at": worker_plane._iso(now - 600),
                    "completed_at": worker_plane._iso(now - 590),
                    "diagnostics": {"remote_archive": "unknown", "error_stage": "fork"},
                }
            ],
        }
        # No source was recorded: nothing can be matched to it, so it is final and nothing is archived.
        released = dots_workers.release_dot_workers(pool, row)
        assert released["remote_archive"] == "unknown" and released["fork_final"] is True
        assert asb.archived == [] and "uncertain_forks" not in released
    finally:
        pool.close()


def test_a_trimmed_legacy_row_archives_nothing(tmp_path, bundle, settle_now):
    from dot_bridge import dots_workers

    asb = bundle.asb
    pool = _pool(tmp_path / "w", asb)
    try:
        now = time.time()
        stray = asb.fork_thread(SRC_A)["thread"]["id"]
        asb.meta[stray]["createdAt"] = int(now - 60)
        row = {
            "id": "g2",
            "name": "team",
            "helpers": ["x"],
            "turn": 1,
            "turns": [],
            "created_at": worker_plane._iso(now - 120),
            "released": {"remote_archive": "unknown"},
        }
        released = dots_workers.release_dot_workers(pool, row)
        assert released["remote_archive"] == "unknown" and released["fork_final"] is True
        assert asb.archived == [] and asb.asb_list_threads_calls == []  # no 15-minute sweep
    finally:
        pool.close()


def _attempt(pool):
    now = time.time()
    return pool.forks.open(SRC_A, now - 5, now - 4)


def test_one_candidate_in_the_window_needs_ownership_evidence(tmp_path, settle_now):
    asb = LostReplyAsb()
    pool = _pool(tmp_path, asb)
    try:
        ref = _attempt(pool)
        lost = asb.fork_thread(SRC_A)["thread"]["id"]
        early = asb.fork_thread(SRC_A)["thread"]["id"]
        asb.meta[early]["createdAt"] = int(time.time() - 600)  # outside the attempt's own window
        assert pool.reconcile_forks([ref]) == {ref: "ambiguous"}
        assert lost not in asb.archived
    finally:
        pool.close()


def test_two_candidates_are_ambiguous_and_nothing_is_archived(tmp_path, settle_now):
    asb = LostReplyAsb()
    pool = _pool(tmp_path, asb)
    try:
        ref = _attempt(pool)
        asb.fork_thread(SRC_A)
        asb.fork_thread(SRC_A)
        assert pool.reconcile_forks([ref]) == {ref: "ambiguous"}
        assert asb.archived == []
        # Final: never looked up or retried again.
        calls = len(asb.asb_list_threads_calls)
        assert pool.reconcile_forks([ref]) == {ref: "ambiguous"} and pool.forks.unsettled() == []
        assert len(asb.asb_list_threads_calls) == calls
    finally:
        pool.close()


def _peer(tmp_path, registry=None, made=None):
    """A second cg_profile profile with its own dot_bridge worker state (it may share our account)."""
    import json

    home = tmp_path / "peer" / ".codex"
    root = home / ".dot_bridge" / "workers"
    root.mkdir(parents=True)
    if registry is not None:
        rows = {f"h{i}": {"thread_id": tid} for i, tid in enumerate(registry)}
        (root / "registry.json").write_text(json.dumps({"schema_version": 1, "workers": rows}), encoding="utf-8")
    if made is not None:
        (root / "fork-ledger.json").write_text(
            json.dumps({"schema_version": 1, "uncertain": {}, "made": dict.fromkeys(made, 1.0)}), encoding="utf-8"
        )
    cfg = {"profiles": {"peer": {"codexHomeDir": str(home)}}}
    (tmp_path / "cg_profiles.json").write_text(json.dumps(cfg), encoding="utf-8")
    return root


@pytest.mark.parametrize("held_by", ["registry", "journal"])
def test_a_peer_profiles_fork_in_the_window_is_never_archived(tmp_path, settle_now, held_by):
    asb = LostReplyAsb()
    pool = _pool(tmp_path / "own", asb)
    try:
        ref = _attempt(pool)
        theirs = asb.fork_thread(SRC_A)["thread"]["id"]  # the only candidate, but a peer profile holds it
        _peer(tmp_path, **{held_by if held_by == "registry" else "made": [theirs]})
        assert pool.reconcile_forks([ref]) == {ref: "not_needed"}
        assert asb.archived == []
    finally:
        pool.close()


def test_an_unreadable_peer_profile_is_ambiguous(tmp_path, settle_now):
    asb = LostReplyAsb()
    pool = _pool(tmp_path / "own", asb)
    try:
        ref = _attempt(pool)
        asb.fork_thread(SRC_A)
        root = _peer(tmp_path)
        (root / "registry.json").write_text("{damaged", encoding="utf-8")
        assert pool.reconcile_forks([ref]) == {ref: "ambiguous"}
        assert asb.archived == []
    finally:
        pool.close()


def test_a_candidate_younger_than_the_peer_grace_waits(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_plane, "FORK_SETTLE_S", 0.0)
    asb = LostReplyAsb()
    pool = _pool(tmp_path, asb)
    try:
        ref = _attempt(pool)
        lost = asb.fork_thread(SRC_A)["thread"]["id"]
        # A peer's in-flight Fork reply may not be journaled yet: not archived, not final.
        assert pool.reconcile_forks([ref]) == {ref: "pending"} and asb.archived == []
        monkeypatch.setattr(worker_plane, "FORK_PEER_GRACE_S", 0.0)
        assert pool.reconcile_forks([ref]) == {ref: "ambiguous"} and lost not in asb.archived
    finally:
        pool.close()


def test_a_listing_without_fork_fields_is_ambiguous(tmp_path, settle_now, monkeypatch):
    asb = LostReplyAsb()
    pool = _pool(tmp_path, asb)
    try:
        ref = _attempt(pool)
        asb.fork_thread(SRC_A)
        listed = asb.list_threads
        monkeypatch.setattr(
            asb,
            "list_threads",
            lambda **kw: {
                "data": {
                    "values": [
                        {k: v for k, v in t.items() if k != "forkedFromId"} for t in listed(**kw)["data"]["values"]
                    ]
                }
            },
        )
        assert pool.reconcile_forks([ref]) == {ref: "ambiguous"} and asb.archived == []
    finally:
        pool.close()


def test_an_ambiguous_fork_closes_once_with_a_warning(tmp_path, bundle, settle_now):
    asb = bundle.asb
    a = client(tmp_path, "host", bundle)
    # Strays of every source inside the window: the lost fork is never the only candidate.
    strays = [asb.fork_thread(src)["thread"]["id"] for src in (SRC_A, "src-orbit-b") for _ in range(2)]
    asb.commit_lost = 1
    _spawn(a, QUAD)
    page = _wait(a)["structuredContent"]["ready"][0]
    assert page["status"] == "partial_failure", page
    listed = call(a, "list")["structuredContent"]["agents"][0]
    assert listed["unarchived_forks"] == {"ambiguous": 1} and "fork_warning" in listed, listed
    closed = call(a, "close", name="team")["structuredContent"]
    assert closed["status"] == "closed" and closed["remote_archive"] == "ambiguous", closed
    assert "fork_warning" in closed and "next_call" not in closed and "reconciliation_required" not in closed
    assert not set(strays + asb.lost_ids) & set(asb.archived)
    assert call(a, "list")["structuredContent"]["agents"] == []
    a.close()


# --- batch status: all failed versus mixed ---


def test_all_members_failing_is_failed_with_the_shared_code_on_every_view(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    prompts = {"a1": "FAIL one", "a2": "FAIL two", "a3": "FAIL three"}
    _spawn(a, prompts, request_key="k-all")
    out = _wait(a)
    page = out["structuredContent"]["ready"][0]
    assert page["status"] == "failed" and page["error_code"] not in ("partial_failure", None), page
    assert {m["name"] for m in page["failed_members"]} == {"a1", "a2", "a3"}
    assert not out["isError"] and page["outcome"] == "worker_failure"
    result = call(a, "result", name="team")
    assert not result["isError"] and result["structuredContent"]["outcome"] == "worker_failure"
    assert result["structuredContent"]["status"] == "failed"
    assert result["structuredContent"]["error_code"] == page["error_code"]
    listed = call(a, "list")["structuredContent"]["agents"][0]
    assert listed["status"] == "failed" and listed["error_code"] == page["error_code"]
    assert len(listed["failed_members"]) == 3
    tasks = [dict(name=n, prompt=p, ephemeral=True) for n, p in prompts.items()]
    replay = call(a, "spawn", name="team", prompt="common", backend="dots", assignments=tasks, request_key="k-all")
    assert replay["structuredContent"]["status"] == "failed", replay
    a.close()


def test_mixed_batch_stays_partial_failure_and_advises_each_member(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    _spawn(a, {"ok1": "task fine", "bad": "FAIL now", "asker": "ASK me"}, asker={"expect_input": True})
    deadline = time.monotonic() + 20
    while call(a, "list")["structuredContent"]["agents"][0]["status"] in ("queued", "running"):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    result = call(a, "result", name="team")
    page = result["structuredContent"]
    assert page["status"] == page["error_code"] == "partial_failure", page
    assert [m["name"] for m in page["failed_members"]] == ["bad"]
    actions = {m["name"]: m["action"] for m in page["member_actions"]}
    assert actions == {"ok1": "inspect", "bad": "inspect", "asker": "answer"}
    for member in page["member_actions"]:
        if member["name"] != "asker":
            step = member["next_call"]
            assert step["tool"] == "agent_result" and step["arguments"]["name"] == member["name"]
            assert step["arguments"]["ack"] and step["arguments"]["turn"] == 1 and not member["retry_safe"]
    # A question is live: never close the batch, answer it first.
    assert page["next_call"] == {
        "tool": "agent_send",
        "arguments": {"name": "asker", "expected_generation_id": page["generation_id"]},
        "template": True,
        "required": ["message"],
    }
    assert "agent_close" not in page["suggested_action"]
    assert page["retry_safe"] is False
    assert result["isError"] is False
    listed = call(a, "list")["structuredContent"]["agents"][0]
    assert listed["status"] == "partial_failure" and [m["name"] for m in listed["failed_members"]] == ["bad"]
    a.close()


def test_failed_start_member_is_retried_alone(tmp_path, bundle, monkeypatch):
    from dot_bridge.errors import BridgeError

    real = worker_plane.WorkerPool.acquire
    refused = []

    def acquire(self, key, **kw):
        if not refused:
            refused.append(key)
            raise BridgeError("Fork source is busy. Retry shortly.", code="worker_unavailable")
        return real(self, key, **kw)

    monkeypatch.setattr(worker_plane.WorkerPool, "acquire", acquire)
    a = client(tmp_path, "host", bundle)
    _spawn(a, {"m1": "task one", "m2": "task two"})
    page = _wait(a)["structuredContent"]["ready"][0]
    assert page["status"] == "partial_failure", page
    (failed,) = page["failed_members"]
    action = next(m for m in page["member_actions"] if m["name"] == failed["name"])
    # Nothing ran for it: retry that member alone, never close the batch.
    assert action["action"] == "retry"
    step = page["next_call"]
    assert step == action["next_call"] and step["tool"] == "agent_spawn" and step["template"]
    assert set(step["required"]) == {"assignments", "backend", "name", "prompt"}
    assert step["arguments"]["expected_generation_id"] == page["generation_id"] and step["arguments"]["request_key"]
    tasks = [dict(name=n, prompt=p, ephemeral=True) for n, p in {"m1": "task one", "m2": "task two"}.items()]
    before = len(bundle.asb.added)
    sent = call(a, "spawn", prompt="common", backend="dots", assignments=tasks, **step["arguments"])
    assert not sent["isError"], sent
    again = _wait(a, names=(failed["name"],))["structuredContent"]["ready"][0]
    assert again["status"] == "completed" and again["text"] == "answer to: " + next(
        t["prompt"] for t in tasks if t["name"] == failed["name"]
    )
    assert len(bundle.asb.added) == before + 1
    assert again["turn"] == 2 and again["name"] == failed["name"]
    a.close()
