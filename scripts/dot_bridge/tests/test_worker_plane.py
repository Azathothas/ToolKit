# SPDX-License-Identifier: 0BSD
"""Dot worker plane: fork chain, tool mapping, resumable turn driver, registry, and agents backend=dots."""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from test_agent_tools import call, client

from dot_bridge import asb as asb_mod
from dot_bridge.asb import AsbClient, AsbInvalidArgumentError, AsbTurnDriver, drift_counters
from dot_bridge.errors import (
    AsbRpcError,
    BridgeError,
    CodexCreditsDisabledError,
    PolicyRefusal,
    ThreadNotFoundError,
    UsageLimitExceededError,
)
from dot_bridge.worker_plane import (
    DotWorkerLimitError,
    WorkerPool,
    WorkerUnavailable,
    key_hash,
    map_tools,
)


def make_pool(*args, **kwargs):
    # Background spare refills would add forks to every count below; spares get their own test.
    kwargs.setdefault("spares", 0)
    return WorkerPool(*args, **kwargs)


SRC_A, SRC_B, ROOT = "src-orbit-a", "src-orbit-b", "root-thread"


def notif(key: str, **params: Any) -> dict[str, Any]:
    return {"result": {"notification": {key: {"params": params}}}}


def tool_req(thread: str, turn: str, rid: str, name: str, args: Any, ns: str | None = None) -> dict[str, Any]:
    params = {"threadId": thread, "turnId": turn, "tool": name, "callId": "c-" + rid}
    params["arguments"] = args if isinstance(args, str) else json.dumps(args)
    if ns:
        params["namespace"] = ns
    return {"result": {"serverRequest": {"itemToolCall": {"id": {"string": rid}, "params": params}}}}


def done(thread: str, turn: str, status: str = "TURN_STATUS_COMPLETED") -> dict[str, Any]:
    return notif("turnCompleted", threadId=thread, turn={"id": turn, "status": status, "durationMs": "42"})


def overloaded(thread, turn):
    return notif(
        "turnCompleted",
        threadId=thread,
        turn={"id": turn, "status": "TURN_STATUS_FAILED", "error": {"code": "overloaded"}},
    )


class Feed:
    """Per-thread event source: every live Attach stream gets each event; with none, events wait."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.subscribers: list[queue.Queue] = []
        self.backlog: list[Any] = []

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue()
        with self.lock:
            for item in self.backlog:
                q.put(item)
            self.backlog.clear()
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def put(self, item: Any) -> None:
        with self.lock:
            if not self.subscribers:
                self.backlog.append(item)
            for q in self.subscribers:
                q.put(item)
            if item is None:
                # End of stream closes every current subscriber; later events go to the next Attach.
                self.subscribers.clear()


class FakeBackend:
    def __init__(self, threads: list[dict[str, Any]] | None = None) -> None:
        self.threads = (
            threads
            if threads is not None
            else [
                {"thread_id": ROOT, "parent_thread_id": None},
                {"thread_id": SRC_A, "parent_thread_id": ROOT},
                {"thread_id": SRC_B, "parent_thread_id": ROOT},
                {"thread_id": "codex-work", "parent_thread_id": ROOT},
            ]
        )
        self.calls = 0

    def close(self) -> None:
        return None

    def list_computers(self, *, include_cloud: bool) -> dict[str, Any]:
        assert include_cloud
        return {"items": [{"environment_id": "pc-env", "kind": "user"}]}

    def get_primary_dot(self) -> dict[str, Any]:
        return {"profile": {"id": "dot-1"}, "selection": {"aeon_id": "aeon-1"}}

    def list_threads(self, *, limit: int = 50, cursor: str | None = None, include_hidden: bool = False):
        self.calls += 1
        assert include_hidden and limit <= 50
        return {"items": self.threads, "cursor": None}


class FakeAsb:
    """Scripted ASB. `script(thread, turn, text)` returns events for a new turn; `on_tool` for outputs."""

    _try_recover_completed_turn = AsbClient._try_recover_completed_turn

    def close(self) -> None:
        return None

    def __init__(self) -> None:
        self.meta = {
            SRC_A: {"originator": "orbit_cca", "threadSource": "aeon_child"},
            SRC_B: {"originator": "orbit_cca_web", "threadSource": "aeon_child"},
            ROOT: {"originator": "orbit_cca", "threadSource": "aeon"},
            "codex-work": {"originator": "codex_work_cca", "threadSource": "aeon_child"},
        }
        self.turns = {SRC_A: 3, SRC_B: 5}
        self.forks: list[dict[str, Any]] = []
        self.fork_errors: dict[str, list[BaseException]] = {}
        self.updates: list[dict[str, Any]] = []
        self.archived: list[str] = []
        self.added: list[dict[str, Any]] = []
        self.responses: list[tuple[str, bool, str]] = []
        self.interrupts: list[str | None] = []
        self.stopped_turns = set()
        self.feeds: dict[str, Feed] = {}
        self.attach_count = 0
        self.turn_seq = 0
        self.script = lambda thread, turn, text: [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="echo:" + text[:20]),
            done(thread, turn),
        ]
        self.on_tool = lambda thread, turn, rid, output, success: []
        self.add_error: BaseException | None = None
        self.listed_turns: dict[str, list[dict[str, Any]]] = {}
        self.list_turns_calls: list[dict[str, Any]] = []
        self.asb_threads: list[dict[str, Any]] = []
        self.asb_threads_error: BaseException | None = None
        self.asb_list_threads_calls: list[dict[str, Any]] = []

    # --- read side ---
    def read_thread(self, tid: str) -> dict[str, Any]:
        if tid not in self.meta:
            raise ThreadNotFoundError("ASB ReadThread error: thread not found")
        return {"thread": {"id": tid, **self.meta[tid]}, "archived": tid in self.archived}

    def list_turns(self, tid: str, *, limit: int = 50, cursor=None, sort_direction=None) -> dict[str, Any]:
        self.list_turns_calls.append({"thread": tid, "limit": limit, "cursor": cursor, "sort": sort_direction})
        if tid in self.listed_turns:
            values = self.listed_turns[tid]
        else:
            n = self.turns.get(tid, 0)
            # Newest first whatever was asked, as a server ignoring sort_direction would; the pool must sort.
            values = [{"id": f"{tid}-t{i}", "startedAt": f"2026-12-0{i + 1}T00:00:00Z"} for i in reversed(range(n))]
            if not values:
                # Explicit listed_turns fixtures still override the turns admitted by this fake.
                values = [{"id": row["turn"]} for row in reversed(self.added) if row["thread"] == tid]
        start = int(cursor or 0)
        # A confirmed stop is visible both on Attach and on a subsequent scoped ListTurns.
        page = [
            dict(row, status="TURN_STATUS_INTERRUPTED") if (tid, row.get("id")) in self.stopped_turns else row
            for row in values[start : start + limit]
        ]
        nxt = start + limit
        more = {"nextCursor": str(nxt)} if nxt < len(values) else {}
        if not values and self.meta.get(tid, {}).get("originator") == "Codex Desktop":
            # Measured with a new thread of the service: it leaves the empty list out. A real fork has turns.
            return {"data": {}}
        return {"data": {"values": page}, **more}

    def list_threads(self, *, limit=50, cursor=None, originators=None) -> dict[str, Any]:
        self.asb_list_threads_calls.append({"originators": list(originators or [])})
        if self.asb_threads_error is not None:
            raise self.asb_threads_error
        return {"data": {"values": list(self.asb_threads)}}

    def list_items(self, tid: str, *, turn_id: str | None = None, limit: int = 100) -> dict[str, Any]:
        return {"data": {"values": [{"agentMessage": {"text": "from items"}}]}}

    # --- write side ---
    def fork_thread(self, tid, *, last_turn_id=None, ephemeral=False, environments=None, config=None, timeout=90):
        self.forks.append({"source": tid, "last_turn_id": last_turn_id, "environments": environments, "config": config})
        errors = self.fork_errors.get(tid)
        if errors:
            raise errors.pop(0)
        fid = f"fork-{len(self.forks)}"
        self.meta[fid] = {"originator": self.meta[tid]["originator"], "threadSource": "aeon_child"}
        return {"thread": {"id": fid, "originator": self.meta[tid]["originator"]}}

    def prewarm(self, **kw):
        fid = f"prewarm-{len(self.forks)}"
        self.forks.append({"prewarm": kw})
        self.meta[fid] = {"originator": "Codex Desktop", "threadSource": "aeon_child"}
        return {"thread": {"id": fid}}

    def update_config(self, tid, **kw):
        self.updates.append({"thread": tid, **kw})
        return {}

    def archive_thread(self, tid):
        self.archived.append(tid)
        return {}

    def resume(self, tid, **kw):
        return {}

    def interrupt_turn(self, tid, turn_id=None):
        self.interrupts.append(turn_id)
        if turn_id:
            self.stopped_turns.add((tid, turn_id))
        self.feed(tid).put(done(tid, turn_id or "", "TURN_STATUS_INTERRUPTED"))
        return {}

    def feed(self, tid: str) -> Feed:
        return self.feeds.setdefault(tid, Feed())

    def attach(self, tid, *, timeout=300.0, cancel_event=None, on_connected=None, on_response=None):
        q = self.feed(tid).subscribe()
        self.attach_count += 1
        if on_connected:
            on_connected()
        try:
            while not (cancel_event and cancel_event.is_set()):
                try:
                    item = q.get(timeout=0.02)
                except queue.Empty:
                    continue
                if item is None:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            self.feed(tid).unsubscribe(q)

    def add_user_message(self, tid, text, **kw):
        if self.add_error is not None:
            raise self.add_error
        self.turn_seq += 1
        turn = f"turn-{self.turn_seq}"
        self.added.append({"thread": tid, "text": text, "turn": turn, **kw})
        for ev in self.script(tid, turn, text):
            self.feed(tid).put(ev)
        return {"turn": {"id": turn}, "admissionOutcome": asb_mod.ADMISSION_STARTED}

    def respond_server_request(self, tid, rid, *, content_items=None, success=True, payload=None):
        out = content_items[0]["inputText"]["text"]
        self.responses.append((rid, success, out))
        turn = next((a["turn"] for a in reversed(self.added) if a["thread"] == tid), "")
        for ev in self.on_tool(tid, turn, rid, out, success):
            self.feed(tid).put(ev)
        return {}


@pytest.fixture
def fakes(tmp_path: Path):
    asb, backend = FakeAsb(), FakeBackend()
    pool = make_pool(tmp_path, backend, asb, source_originators=("orbit_cca", "orbit_cca_web"), tool_deadline_s=900)
    yield pool, asb, backend
    pool.close()


def drain(handle, timeout: float = 5.0) -> list:
    return list(handle.events(timeout=timeout))


# --- creation ---


def test_fork_through_first_turn_maps_tools_and_persists_hashed_registry(fakes, tmp_path):
    pool, asb, _ = fakes
    tools = [
        {"type": "function", "name": "exec_command", "description": "run", "parameters": {"type": "object"}},
        {
            "type": "custom",
            "name": "apply_patch",
            "description": "patch",
            "format": {"type": "grammar", "syntax": "lark", "definition": "start: x"},
        },
        {
            "type": "namespace",
            "name": "web",
            "description": "client web",
            "tools": [{"type": "function", "name": "fetch", "parameters": {"type": "object"}}],
        },
        {"type": "web_search"},
    ]
    session = pool.acquire(
        "conv-1",
        model="gpt-6.3-astra",
        effort="xhigh",
        context_window=872000,
        tools=tools,
        developer_instructions="be brief",
    )
    fork = asb.forks[0]
    assert fork == {
        "source": SRC_A,
        "last_turn_id": SRC_A + "-t0",
        "environments": [],
        "config": {"model_context_window": 872000, "model_auto_compact_token_limit": 654000},
    }
    upd = asb.updates[0]
    assert upd["thread"] == session.thread_id and upd["environments"] == []
    assert upd["developer_instructions"].endswith("\n\nbe brief")
    assert upd["config"] == {"agents": {"max_threads": 1, "max_depth": 1}}
    specs = upd["dynamic_tools"]
    assert specs[0]["function"]["name"] == "local__exec_command"
    assert specs[1]["function"]["name"] == "local__apply_patch"
    assert specs[1]["function"]["inputSchema"]["required"] == ["input"]
    assert "start: x" in specs[1]["function"]["description"]
    assert specs[2]["namespace"]["name"] == "local__web"
    assert specs[2]["namespace"]["tools"]["values"][0]["function"]["name"] == "fetch"
    assert session.requested["skipped_tools"] == ["web_search"]
    assert session.source_originator == "orbit_cca" and session.route == "dot_worker"
    data = json.loads((tmp_path / ".dot_bridge" / "workers" / "registry.json").read_text(encoding="utf-8"))
    assert data["schema_version"] == 1
    row = data["workers"][key_hash("conv-1")]
    assert row["thread_id"] == session.thread_id and row["generation"] == 1 and row["strategy"] == "fork"
    assert "conv-1" not in json.dumps(data)
    # Same key, same window: reused without a second fork; new tools re-run UpdateConfig only.
    again = pool.acquire(
        "conv-1", model="gpt-6.2-sol", effort="low", context_window=None, tools=[], developer_instructions="be brief"
    )
    assert again is session and len(asb.forks) == 1 and len(asb.updates) == 2
    # A different context window is a new generation, never silently ignored.
    third = pool.acquire(
        "conv-1", model="m", effort=None, context_window=400000, tools=[], developer_instructions="be brief"
    )
    assert third.generation == 2 and third.thread_id != session.thread_id
    assert session.thread_id in asb.archived


def test_map_tools_reports_custom_kind_and_unaliases_namespace():
    specs, meta, skipped = map_tools(
        [
            {"type": "custom", "name": "shell"},
            {"type": "namespace", "name": "functions", "tools": [{"type": "custom", "name": "grep"}]},
        ]
    )
    assert meta[("local__shell", None)] == ("shell", None, "custom")
    assert meta[("grep", "local__functions")] == ("grep", "functions", "custom")
    assert not skipped and len(specs) == 2


def test_environment_refusal_moves_to_next_source_and_seam_retries_with_empty_list(fakes):
    pool, asb, _ = fakes
    env = AsbRpcError("forking a thread with an external environment is not supported", status_code=400)
    asb.fork_errors[SRC_A] = [env]
    session = pool.acquire("k1", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    assert [f["source"] for f in asb.forks] == [SRC_A, SRC_B] and session.source_originator == "orbit_cca_web"
    assert asb.updates[-1]["thread"] == session.thread_id and asb.updates[-1]["dynamic_tools"] == []
    pool.fork_environments = None
    asb.fork_errors[SRC_A] = [
        AsbRpcError("forking a thread with an external environment is not supported", status_code=400)
    ]
    pool.acquire("k2", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    assert [f["environments"] for f in asb.forks[2:]] == [None, []]


@pytest.mark.parametrize("stage", ["list_threads", "fork_thread", "prewarm", "update_config"])
def test_policy_refusal_stops_worker_acquisition(fakes, monkeypatch, stage):
    pool, service, backend = fakes
    if stage == "prewarm":
        pool.strategies = ("prewarm_orbit", "fork")
    calls = []

    def refuse(*args, **kwargs):
        calls.append(stage)
        raise PolicyRefusal("service reason")

    monkeypatch.setattr(backend if stage == "list_threads" else service, stage, refuse)
    with pytest.raises(PolicyRefusal):
        pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    assert calls == [stage] and not service.added
    assert not service.asb_list_threads_calls
    assert len(service.forks) == int(stage == "update_config")


@pytest.mark.parametrize("read,operation", [("list_items", "_clean_seed"), ("list_turns", "_inherited_turns")])
def test_refusal_during_fork_verification(fakes, monkeypatch, read, operation):
    pool, service, _ = fakes
    rpc = Mock(side_effect=PolicyRefusal("service reason"))
    monkeypatch.setattr(service, read, rpc)
    with pytest.raises(PolicyRefusal, match="service reason"):
        getattr(pool, operation)("fork")
    rpc.assert_called_once()


@pytest.mark.parametrize("stage", ["resolve", "offline", "setup"])
def test_managed_worker_refusal(fakes, monkeypatch, stage):
    from dot_bridge import cloud_worker_env as cloud

    pool, _, _ = fakes
    rpc = Mock(side_effect=PolicyRefusal("service reason"))
    if stage == "setup":
        pool.env_config_resolver = lambda *_: SimpleNamespace(needs_setup=True)
        monkeypatch.setattr(cloud, "ensure_config", rpc)
    else:
        monkeypatch.setattr(cloud.ConfigService, "find_named", rpc)
    with pytest.raises(PolicyRefusal, match="service reason"):
        pool.prepare_managed(offline=stage == "offline")
    rpc.assert_called_once()


def test_seed_refusal_survives_uncertain_cleanup(fakes, monkeypatch):
    pool, service, _ = fakes
    rpc = Mock(side_effect=PolicyRefusal("service reason"))
    monkeypatch.setattr(service, "run_turn", rpc, raising=False)
    startup = asb_mod.WorkerStartup(time.monotonic() + 10, threading.Event(), lambda *_: None)
    startup.turn_created = None
    with startup.activate(), pytest.raises(PolicyRefusal, match="service reason"):
        pool._prewarm_seed("m", startup.deadline)
    rpc.assert_called_once()


def test_rejected_last_turn_falls_back_to_full_fork(fakes):
    pool, asb, _ = fakes
    bad = AsbInvalidArgumentError("ASB Fork error: lastTurnId invalid", rpc_code=3)
    asb.fork_errors = {SRC_A: [bad], SRC_B: [AsbInvalidArgumentError("lastTurnId invalid", rpc_code=3)]}
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    assert session.strategy == "fork_full" and asb.forks[-1]["last_turn_id"] is None
    status = {s["name"]: s for s in pool.strategy_status()["chain"]}
    assert status["fork"]["last"]["outcome"] == "failed" and status["fork"]["last"]["code"] == "invalid_argument"
    assert status["fork_full"]["last"]["outcome"] == "ok"
    assert status["direct_source"]["enabled"] is False


def test_all_strategies_fail_with_reasons_and_usage_limit_propagates(fakes):
    pool, asb, _ = fakes
    asb.fork_errors = {
        SRC_A: [AsbInvalidArgumentError("no", rpc_code=3)] * 2,
        SRC_B: [ThreadNotFoundError("gone", rpc_code=5)],
    }
    with pytest.raises(WorkerUnavailable) as info:
        pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    reasons = info.value.reasons
    assert any(r.startswith("fork:") and r.endswith("invalid_argument") for r in reasons)
    assert "direct_source:disabled" in reasons and "worker_tool_create:not_implemented" in reasons
    assert info.value.code == "worker_unavailable"
    pool.discover_sources(refresh=True)
    asb.fork_errors = {SRC_A: [UsageLimitExceededError("workspace is out of credits")]}
    with pytest.raises(DotWorkerLimitError) as limit:
        pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    assert limit.value.code == "dot_worker_limit" and isinstance(limit.value, UsageLimitExceededError)
    assert len([f for f in asb.forks if f["source"] == SRC_A]) == 3


def test_direct_source_is_opt_in_shared_and_never_archived(tmp_path):
    asb, backend = FakeAsb(), FakeBackend()
    asb.fork_errors = {
        SRC_A: [AsbInvalidArgumentError("x", rpc_code=3)] * 2,
        SRC_B: [AsbInvalidArgumentError("x", rpc_code=3)] * 2,
    }
    pool = make_pool(
        tmp_path, backend, asb, source_originators=("orbit_cca", "orbit_cca_web"), allow_direct_source=True
    )
    try:
        session = pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions="hi")
        assert session.isolation == "shared" and session.thread_id == SRC_A
        assert session.route == "dot_worker_shared" and session.confirmed["isolation"] == "shared"
        assert not asb.updates
        handle = session.start_turn("q", model="m", effort=None)
        drain(handle)
        assert asb.added[-1]["developer_instructions"].endswith("\n\nhi")
        assert pool.release("k") == {"remote_archive": "not_needed"}
        assert SRC_A not in asb.archived
    finally:
        pool.close()


# --- turn driver ---


@pytest.mark.parametrize(
    ("draft", "answer"), [("", "partial answer"), ("part", "partial answer"), ("  ", "  indented")]
)
def test_itemless_completion_checks_the_turn_history(fakes, draft, answer, caplog):
    pool, asb, _ = fakes
    looked = []

    def history(thread, *, turn_id, limit):
        looked.append((thread, turn_id))
        return {"items": [{"turnId": turn_id, "agentMessage": {"text": answer}}]}

    asb.list_items = history
    asb.script = lambda thread, turn, _: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=draft),
        done(thread, turn),
    ]
    session = pool.acquire(
        "job", model="gpt-6.3-astra", effort="high", context_window=872000, tools=[], developer_instructions=None
    )
    handle = session.start_turn("task", model="gpt-6.3-astra", effort="high")
    events = drain(handle)
    assert events[-1].text == answer
    assert "".join(e.text for e in events if e.type == "text_delta") == events[-1].text
    assert looked == [(session.thread_id, handle.turn_id)]
    assert "without a completed message" in caplog.text


def test_itemless_completion_keeps_draft_when_history_has_another_turn(fakes):
    pool, asb, _ = fakes
    asb.list_items = lambda *a, **kw: {"items": [{"turnId": "other", "agentMessage": {"text": "private"}}]}
    asb.script = lambda thread, turn, _: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="draft"),
        done(thread, turn),
    ]
    session = pool.acquire(
        "job", model="gpt-6.3-astra", effort="high", context_window=872000, tools=[], developer_instructions=None
    )
    events = drain(session.start_turn("task", model="gpt-6.3-astra", effort="high"))
    assert events[-1].text == "draft"
    assert "".join(e.text for e in events if e.type == "text_delta") == "draft"


def test_text_turn_confirms_settings_from_server_signals(fakes):
    pool, asb, _ = fakes

    def script(thread, turn, text):
        return [
            notif("turnStarted", threadId=thread, turn={"id": turn}),
            notif(
                "rawResponseItemCompleted",
                threadId=thread,
                turnId=turn,
                item={"configurationUpdate": {"reasoning": {"effort": "xhigh"}}},
            ),
            notif("itemAgentMessageDelta", threadId="other-thread", turnId=turn, delta="LEAK"),
            notif("itemAgentMessageDelta", threadId=thread, turnId="old-turn", delta="STALE"),
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="Hel"),
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="lo"),
            notif(
                "threadTokenUsageUpdated",
                threadId=thread,
                turnId=turn,
                tokenUsage={"last": {"inputTokens": 40}, "total": {"inputTokens": 200}},
            ),
            notif(
                "threadTokenUsageUpdated",
                threadId=thread,
                turnId=turn,
                tokenUsage={
                    "last": {"inputTokens": "100", "outputTokens": "5"},
                    "total": {"inputTokens": "300"},
                    "modelContextWindow": "828400",
                },
            ),
            done(thread, turn),
        ]

    asb.script = script
    session = pool.acquire(
        "k", model="gpt-6.3-astra", effort="xhigh", context_window=872000, tools=[], developer_instructions=None
    )
    handle = session.start_turn("hi", model="gpt-6.3-astra", effort="xhigh", output_schema={"type": "object"})
    events = drain(handle)
    assert [e.text for e in events if e.type == "text_delta"] == ["Hel", "lo"]
    assert events[-1].type == "completed" and events[-1].text == "Hello"
    assert {e.kind for e in events if e.type == "signal"} == {"configurationUpdate", "usage", "modelContextWindow"}
    assert asb.added[-1]["output_schema"] == {"type": "object"} and asb.added[-1]["effort"] == "xhigh"
    c = session.confirmed
    assert c["effort"] == "xhigh" and c["effort_evidence"] == "configuration_update"
    assert c["context_window"] == 828400 and c["model_accepted"] is True and c["route"] == "dot_worker"
    assert c["usage"]["input_tokens"] == 140 and c["thread_total"]["input_tokens"] == 300
    assert c["last_call_usage"]["input_tokens"] == 100
    assert handle.last_call_usage == c["last_call_usage"] and handle.thread_total == c["thread_total"]
    assert handle.usage == c["usage"]
    # Same effort again: no configurationUpdate, carried forward with its own evidence label.
    asb.script = lambda thread, turn, text: [done(thread, turn)]
    drain(session.start_turn("again", model="gpt-6.3-astra", effort="xhigh"))
    assert session.confirmed["effort"] == "xhigh"
    assert session.confirmed["effort_evidence"] == "unchanged_since_confirmed"
    assert drain(handle) == []  # a finished handle yields nothing more


def test_tool_call_pauses_across_events_calls_and_resumes_from_another_thread(fakes):
    pool, asb, _ = fakes
    asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="Checking. "),
        tool_req(thread, turn, "r1", "local__exec_command", {"cmd": "ls"}),
    ]
    asb.on_tool = lambda thread, turn, rid, out, ok: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="Got " + out),
        done(thread, turn),
    ]
    session = pool.acquire(
        "k",
        model="m",
        effort="low",
        context_window=None,
        developer_instructions=None,
        tools=[{"type": "function", "name": "exec_command", "parameters": {"type": "object"}}],
    )
    handle = session.start_turn("go", model="m", effort="low")
    first = drain(handle)
    assert [e.type for e in first] == ["text_delta", "tool_call"]
    call_ev = first[-1].tool_call
    assert (call_ev.name, call_ev.arguments, call_ev.kind, call_ev.call_id) == (
        "exec_command",
        {"cmd": "ls"},
        "function",
        "c-r1",
    )
    assert handle.status == "awaiting_tools" and drain(handle, 0.5) == []
    with pytest.raises(BridgeError, match="Unknown"):
        handle.submit_tool_output("nope", "x")
    t = threading.Thread(target=handle.submit_tool_output, args=("r1", "a.txt"))
    t.start()
    t.join(5)
    second = drain(handle)
    assert [e.text for e in second if e.type == "text_delta"] == ["Got a.txt"]
    assert second[-1].type == "completed" and handle.text == "Checking. Got a.txt"
    assert asb.responses == [("r1", True, "a.txt")]
    with pytest.raises(BridgeError) as busy:
        handle.submit_tool_output("r1", "again")
    assert busy.value.code == "turn_finished"


def test_two_parallel_tool_calls_and_custom_tool_raw_input(fakes):
    pool, asb, _ = fakes
    asb.script = lambda thread, turn, text: [
        tool_req(thread, turn, "a", "local__apply_patch", {"input": "*** Begin Patch"}),
        tool_req(thread, turn, "b", "fetch", '{"url": "x"}', ns="local__web"),
        tool_req(thread, turn, "a", "local__apply_patch", {"input": "dup replay"}),
    ]
    answered = []

    def on_tool(thread, turn, rid, out, ok):
        answered.append(rid)
        return [done(thread, turn)] if len(answered) == 2 else []

    asb.on_tool = on_tool
    tools = [
        {"type": "custom", "name": "apply_patch"},
        {"type": "namespace", "name": "web", "tools": [{"type": "function", "name": "fetch"}]},
    ]
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=tools, developer_instructions=None)
    handle = session.start_turn("go", model="m", effort=None)
    calls = [e.tool_call for e in drain(handle)]
    assert [(c.name, c.namespace, c.kind) for c in calls] == [
        ("apply_patch", None, "custom"),
        ("fetch", "web", "function"),
    ]
    assert calls[0].arguments == "*** Begin Patch" and calls[1].arguments == {"url": "x"}
    assert {c.request_id for c in handle.pending_tool_calls()} == {"a", "b"}
    handle.submit_tool_output("b", "page")
    assert handle.status == "awaiting_tools"
    handle.submit_tool_output("a", "applied", success=False)
    assert drain(handle)[-1].type == "completed"
    assert asb.responses == [("b", True, "page"), ("a", False, "applied")]


def test_tool_deadline_answers_failure_and_interrupts(fakes):
    pool, asb, _ = fakes
    pool.tool_deadline_s = 0.3
    asb.script = lambda thread, turn, text: [tool_req(thread, turn, "r", "slow", {})]
    session = pool.acquire(
        "k",
        model="m",
        effort=None,
        context_window=None,
        developer_instructions=None,
        tools=[{"type": "function", "name": "slow"}],
    )
    handle = session.start_turn("go", model="m", effort=None)
    assert drain(handle)[0].type == "tool_call"
    assert handle.wait(5) == "interrupted"
    final = drain(handle, 5)
    assert final[-1].type == "interrupted" and final[-1].code == "tool_timeout"
    assert asb.responses[0][:2] == ("r", False) and "timed out" in asb.responses[0][2]
    assert asb.interrupts
    assert not session.busy


@pytest.mark.parametrize("advertised", [True, False])
def test_service_policy_stops_automatic_tool_replies(fakes, advertised):
    from dot_bridge.errors import PolicyRefusal

    pool, asb, _ = fakes
    pool.tool_deadline_s = 0.1
    asb.script = lambda thread, turn, text: [tool_req(thread, turn, rid, "slow", {}) for rid in ("a", "b")]
    calls = []

    def refuse(*args, **kwargs):
        calls.append(1)
        raise PolicyRefusal("service reason")

    asb.respond_server_request = refuse
    tools = [{"type": "function", "name": "slow" if advertised else "other"}]
    session = pool.acquire("k", model="m", effort=None, context_window=None, developer_instructions=None, tools=tools)
    handle = session.start_turn("go", model="m", effort=None)
    assert handle.wait(5) == "failed" and handle.error_code == "cyber_policy"
    assert calls == [1] and len(asb.added) == 1


def test_attach_drop_reattaches_and_dedupes_replayed_text(fakes):
    pool, asb, _ = fakes
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    tid = session.thread_id

    def script(thread, turn, text):
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="abc"), None]

    asb.script = script
    asb.list_items = lambda *a, **kw: {"items": [{"agentMessage": {"text": "abcde"}}]}
    handle = session.start_turn("go", model="m", effort=None)

    def replay():
        deadline = time.monotonic() + 5
        while asb.attach_count < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        turn = asb.added[-1]["turn"]
        for ev in (
            notif("itemAgentMessageDelta", threadId=tid, turnId=turn, delta="ab"),
            notif("itemAgentMessageDelta", threadId=tid, turnId=turn, delta="cde"),
            done(tid, turn),
        ):
            asb.feed(tid).put(ev)

    threading.Thread(target=replay, daemon=True).start()
    events = drain(handle, 8)
    assert "".join(e.text for e in events if e.type == "text_delta") == "abcde"
    assert events[-1].type == "completed" and handle.signals["reattached"] == 1


def test_stream_end_recovers_completed_turn_from_list_turns_and_items(fakes):
    pool, asb, _ = fakes
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    asb.script = lambda thread, turn, text: [None]
    asb.listed_turns[session.thread_id] = [{"id": "turn-1", "status": "TURN_STATUS_COMPLETED", "durationMs": 5}]
    handle = session.start_turn("go", model="m", effort=None)
    events = drain(handle, 5)
    assert events[-1].type == "completed" and handle.text == "from items" and handle.signals["recovered"]


def test_unknown_wire_shapes_are_logged_by_name_once(fakes, caplog):
    pool, asb, _ = fakes
    asb.script = lambda thread, turn, text: [
        notif("brandNewNotification", threadId=thread, turnId=turn, secretValue="VALUE-NOT-LOGGED"),
        notif("brandNewNotification", threadId=thread, turnId=turn, secretValue="VALUE-NOT-LOGGED"),
        notif("mcpServerStartupStatusUpdated", threadId=thread, turnId=turn),
        done(thread, turn),
    ]
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    before = drift_counters().get("notification:brandNewNotification", 0)
    with caplog.at_level(logging.WARNING, logger="dot_bridge.asb"):
        drain(session.start_turn("go", model="m", effort=None))
    assert drift_counters()["notification:brandNewNotification"] == before + 2
    assert "VALUE-NOT-LOGGED" not in caplog.text
    assert "mcpServerStartupStatusUpdated" not in json.dumps(drift_counters())


def test_usage_limit_is_classified_at_admission_and_mid_turn(fakes):
    pool, asb, _ = fakes
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    asb.add_error = UsageLimitExceededError("workspace is out of credits")
    with pytest.raises(DotWorkerLimitError):
        session.start_turn("go", model="m", effort=None)
    assert not session.busy
    asb.add_error = None
    asb.script = lambda thread, turn, text: [
        notif(
            "error",
            threadId=thread,
            turnId=turn,
            willRetry=False,
            error={"message": "usage limit reached", "codexErrorInfo": "USAGE_LIMIT_EXCEEDED"},
        ),
    ]
    events = drain(session.start_turn("go", model="m", effort=None))
    assert events[-1].type == "failed" and events[-1].code == "dot_worker_limit"


def test_one_turn_per_session_and_pool_capacity(tmp_path):
    asb, backend = FakeAsb(), FakeBackend()
    asb.script = lambda thread, turn, text: []
    pool = make_pool(tmp_path, backend, asb, max_workers=1, source_originators=("orbit_cca",))
    try:
        s1 = pool.acquire("a", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
        h = s1.start_turn("go", model="m", effort=None)
        with pytest.raises(BridgeError) as busy:
            s1.start_turn("again", model="m", effort=None)
        assert busy.value.code == "busy"
        with pytest.raises(BridgeError) as full:
            pool.acquire("b", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
        assert full.value.code == "busy"
        h.interrupt()
        assert h.wait(5) == "interrupted"
        # The least recently used idle session is archived (never only detached) to make room.
        s2 = pool.acquire("b", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
        assert s2.thread_id != s1.thread_id and s1.thread_id in asb.archived
        rows = {r["thread"]: r["status"] for r in pool.list_registry(show_ids=True)}
        assert rows[s1.thread_id] == "archived" and rows[s2.thread_id] == "idle"
    finally:
        pool.close()


def test_prewarm_origin_uses_same_session_machinery(fakes):
    pool, asb, _ = fakes
    # origin="prewarm" spends Codex credits: refused by default, run only after the explicit opt-in.
    with pytest.raises(CodexCreditsDisabledError):
        pool.acquire(
            "p", model="m", effort="low", context_window=None, origin="prewarm", tools=[], developer_instructions=None
        )
    assert not asb.forks
    pool.allow_codex_credits = True
    session = pool.acquire(
        "p",
        model="m",
        effort="low",
        context_window=None,
        origin="prewarm",
        tools=[{"type": "function", "name": "shell"}],
        developer_instructions="d",
    )
    assert session.route == "codex_prewarm"
    kw = asb.forks[-1]["prewarm"]
    assert kw["dynamic_tools"][0]["function"]["name"] == "local__shell" and kw["developer_instructions"].endswith(
        "\n\nd"
    )
    events = drain(session.start_turn("x", model="m", effort="low"))
    assert events[-1].type == "completed"


# --- registry ---


def test_registry_adoption_reconcile_gc_and_version_guard(tmp_path):
    asb, backend = FakeAsb(), FakeBackend()
    first = make_pool(tmp_path, backend, asb, source_originators=("orbit_cca",))
    session = first.acquire("conv", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    drain(session.start_turn("hello", model="m", effort=None))
    # Detached on close (the agents path): the next process adopts the same thread and its history.
    first.close(keep_adoptable=True)
    clock = [time.time()]
    second = make_pool(tmp_path, backend, asb, source_originators=("orbit_cca",), clock=lambda: clock[0])
    try:
        adopted = second.acquire(
            "conv", model="m", effort=None, context_window=None, tools=[], developer_instructions=None
        )
        assert adopted.thread_id == session.thread_id and len(asb.forks) == 1
        listing = second.list_registry()
        assert listing[0]["turns"] == 1 and listing[0]["thread"] != session.thread_id
        assert second.gc(older_than_s=60)["kept"] == 1
        second.release("conv", archive=False)
        clock[0] += 3600
        assert second.gc(older_than_s=60)["archived"] == 1 and session.thread_id in asb.archived
        assert [row["status"] for row in second.list_registry()] == ["archived"]
        assert second.release("conv") == {"remote_archive": "not_needed"}
    finally:
        second.close()
    reg = tmp_path / ".dot_bridge" / "workers" / "registry.json"
    reg.write_text(json.dumps({"schema_version": 99, "workers": {}}), encoding="utf-8")
    with pytest.raises(BridgeError) as bad:
        make_pool(tmp_path, backend, asb)
    assert bad.value.code == "invalid_registry"


def test_release_archives_and_reports_failure(fakes):
    pool, asb, _ = fakes
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    asb.archive_thread = Mock(side_effect=AsbRpcError("offline"))
    assert pool.release("k") == {"remote_archive": "failed"}
    assert pool.list_registry()[0]["status"] == "archive_failed"
    assert pool.gc(older_than_s=0)["retry_deferred"] == 1
    retry_time = pool.clock() + 60
    pool.clock = lambda: retry_time
    asb.archive_thread = Mock(return_value={})
    assert pool.gc(older_than_s=0)["archived"] == 1
    asb.archive_thread.assert_called_once_with(session.thread_id)


def test_driver_rejects_unknown_turn_replay_before_start(fakes):
    _, asb, _ = fakes
    asb.feed("t").put(notif("itemAgentMessageDelta", threadId="t", turnId="ancient", delta="OLD"))
    asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, delta="new"),
        done(thread, turn),
    ]
    driver = AsbTurnDriver(asb, "t")
    time.sleep(0.05)
    driver.start("x", model="m", effort=None)
    assert [e.text for e in driver.events(timeout=5)] == ["new", "new"]


# --- agents backend=dots ---


@pytest.fixture
def worker_bundle(monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    asb = FakeAsb()
    asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="answer to: " + text.splitlines()[-1]),
        notif(
            "threadTokenUsageUpdated",
            threadId=thread,
            turnId=turn,
            tokenUsage={"last": {"inputTokens": "10", "outputTokens": "2"}, "modelContextWindow": "828400"},
        ),
        done(thread, turn),
    ]
    b = SimpleNamespace(
        asb=asb,
        backend=FakeBackend(),
        ledger=Mock(),
        quota=Mock(),
        sessions=Mock(),
        profile_name="default",
        ws=None,
        delegates=Mock(),
    )
    return b


def test_agents_dots_runs_forked_workers_with_follow_up_on_same_thread(tmp_path, worker_bundle):
    from test_fix_f import finish_batch

    a = client(tmp_path, "host", worker_bundle)
    asb = worker_bundle.asb
    spawn = call(
        a,
        "spawn",
        name="solo",
        prompt="2+2?",
        backend="dots",
        model="gpt-6.3-astra",
        effort="xhigh",
        context_window=872000,
    )
    assert not spawn["isError"]
    finish_batch(a, "solo")
    result = call(a, "wait", timeout=0, verbose=True)
    ready = result["structuredContent"]["ready"][0]
    assert result["content"][0]["text"] == "answer to: 2+2?"
    assert ready["settings"]["route"] == "dot_worker"
    assert ready["settings"]["raw"] == {
        "model": "gpt-6.3-astra",
        "effort": "xhigh",
        "context_window": 872000,
    }
    assert ready["settings"]["confirmed"]["solo"]["context_window"] == 828400
    assert asb.forks[0]["config"] == {"model_context_window": 872000, "model_auto_compact_token_limit": 654000}
    assert "ignore it" in asb.updates[0]["developer_instructions"]
    assert asb.added[0]["model"] == "gpt-6.3-astra" and asb.added[0]["effort"] == "xhigh"
    assert not call(a, "send", name="solo", message="and 3+3?")["isError"]
    finish_batch(a, "solo", turn=2)
    assert call(a, "wait", timeout=0)["content"][0]["text"] == "answer to: and 3+3?"
    assert len(asb.forks) == 1 and asb.added[1]["thread"] == asb.added[0]["thread"]
    worker_bundle.ledger.record_turn.assert_called()
    assert worker_bundle.ledger.record_turn.call_args.kwargs["plane"] == "dot_worker"
    closed = call(a, "close", name="solo")["structuredContent"]
    assert closed["remote_archive"] == "confirmed" and asb.added[0]["thread"] in asb.archived
    a.close()


def test_agents_dots_runs_one_worker_per_assignment_in_parallel(tmp_path, worker_bundle):
    from test_fix_f import finish_batch

    a = client(tmp_path, "host", worker_bundle)
    rendezvous = threading.Barrier(2)
    script = worker_bundle.asb.script

    def together(*args):
        rendezvous.wait(10)
        return script(*args)

    worker_bundle.asb.script = together
    tasks = [dict(name=n, prompt="task " + n, ephemeral=True) for n in ("alpha", "bravo")]
    assert not call(a, "spawn", name="team", prompt="common", backend="dots", assignments=tasks)["isError"]
    # Wait for publication before asking for the aggregate. A timed wait alone can return pending.
    finish_batch(a, "team")
    text = call(a, "wait", names=["team"], all=True, timeout=0)["content"][0]["text"]
    assert "=== alpha ===\nanswer to: task alpha" in text and "=== bravo ===\nanswer to: task bravo" in text
    threads = {x["thread"] for x in worker_bundle.asb.added}
    assert len(worker_bundle.asb.forks) == 2 and len(threads) == 2
    assert call(a, "close", name="team")["structuredContent"]["remote_archive"] == "confirmed"
    assert threads <= set(worker_bundle.asb.archived)
    a.close()


def test_prewarm_orbit_is_opt_in_labelled_and_a_refusal_continues_the_chain(tmp_path):
    from dot_bridge.worker_plane import pool_options_from_env

    opts = pool_options_from_env(
        {"DOT_BRIDGE_WORKER_STRATEGIES": "prewarm_orbit, fork", "DOT_BRIDGE_WORKER_TURN_REDUNDANCY": "1"}
    )
    assert opts == {"strategies": ("prewarm_orbit", "fork"), "allow_direct_source": False, "turn_redundancy": True}
    assert pool_options_from_env({}) == {}
    asb, backend = FakeAsb(), FakeBackend()
    default = make_pool(tmp_path / "a", backend, asb)
    try:
        chain = {c["name"]: c for c in default.strategy_status()["chain"]}
        assert chain["prewarm_orbit"]["enabled"] is False and chain["prewarm_orbit"]["configured"] is False
    finally:
        default.close()
    pool = make_pool(tmp_path / "b", backend, asb, source_originators=("orbit_cca",), **opts)
    try:
        session = pool.acquire(
            "k",
            model="gpt-6.3-astra",
            effort="low",
            context_window=872000,
            tools=[{"type": "function", "name": "lookup"}],
            developer_instructions="dev",
            base_instructions="You are QUOKKA.",
        )
        kw = asb.forks[-1]["prewarm"]
        assert kw["service_name"] == "orbit_cca_desktop" and kw["product_metadata"] == {"aeon": {"aeon_id": "aeon-1"}}
        assert kw["client_metadata"] == {"aeon_kind": "orbit"} and kw["instructions"] == "You are QUOKKA."
        assert kw["dynamic_tools"][0]["function"]["name"] == "lookup" and kw["model_context_window"] == 872000
        assert not asb.updates  # tools travel on Prewarm; no UpdateConfig
        assert session.strategy == "prewarm_orbit" and session.route == "dot_worker"
        assert session.confirmed["billing_basis"] == "client_service_label"
        drain(session.start_turn("x", model="gpt-6.3-astra", effort="low"))
        assert asb.added[-1]["turn_context"] == {"originator": "orbit_cca_desktop", "modelSlug": "gpt-6.3-astra"}
        assert asb.added[-1]["mode"] == "start_if_idle"
        asb.prewarm = Mock(side_effect=UsageLimitExceededError("workspace is out of credits", status_code=429))
        other = pool.acquire("k2", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
        assert other.strategy == "fork" and other.confirmed["billing_basis"] == "forked_dot_thread"
        last = {c["name"]: c["last"] for c in pool.strategy_status()["chain"]}
        assert last["prewarm_orbit"]["code"] == "admission_refused" and last["fork"]["outcome"] == "ok"
    finally:
        pool.close()


def test_prewarm_labels_use_snake_case_nested_spellings(tmp_path):
    import httpx
    from conftest import write_auth_json

    from dot_bridge.auth import AuthManager

    home = tmp_path / "codex"
    write_auth_json(home)
    seen = {}

    def handler(request):
        payload = json.loads(request.content.decode())
        seen.update(payload["request"])
        return httpx.Response(200, json={"thread": {"id": "t"}})

    client_ = httpx.Client(transport=httpx.MockTransport(handler))
    real = AsbClient(AuthManager(home), asb_url="https://asb.example.com/grpc", http_client=client_)
    real.prewarm(
        model="m",
        ephemeral=False,
        service_name="orbit_cca_desktop",
        product_metadata={"aeon": {"aeon_id": "a"}},
        client_metadata={"aeon_kind": "orbit"},
        dynamic_tools=[{"function": {"name": "exec_command", "inputSchema": {}}}],
    )
    assert seen["serviceName"] == "orbit_cca_desktop"
    assert seen["productMetadata"] == {"aeon": {"aeon_id": "a"}}
    assert seen["config"]["responsesapi_client_metadata"] == {"values": {"aeon_kind": "orbit"}}
    assert seen["dynamicTools"]["values"][0] == {"function": {"name": "exec_command", "inputSchema": {}}}
    real.add_user_message(
        "t",
        "hi",
        effort=None,
        mode="start_if_idle",
        turn_context={"originator": "o"},
        developer_instructions="d",
        environments=[],
    )
    assert "effort" not in seen and seen["mode"] == "ADD_USER_MESSAGE_REQUEST_MODE_START_IF_IDLE"
    assert seen["turnContext"] == {"originator": "o"} and seen["environments"] == {"values": []}
    assert "outputSchema" not in seen and "summary" not in seen
    client_.close()


def test_warm_spare_is_leased_rechecked_bound_and_archived_on_close(tmp_path):
    asb, backend = FakeAsb(), FakeBackend()
    pool = WorkerPool(tmp_path, backend, asb, source_originators=("orbit_cca",), spares=1, max_workers=3)
    first = pool.acquire("a", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    deadline = time.monotonic() + 5
    while pool.spare_status()["ready"].get("default") != 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert pool.spare_status() == {"target": 1, "ready": {"default": 1}}
    assert [r["status"] for r in pool.list_registry()].count("spare") == 1
    spare_thread = asb.forks[1] and "fork-2"
    tools = [{"type": "function", "name": "lookup"}]
    second = pool.acquire("b", model="m", effort=None, context_window=None, tools=tools, developer_instructions="d")
    assert second.thread_id == spare_thread and len(asb.forks) >= 2
    bind = [u for u in asb.updates if u["thread"] == spare_thread][-1]
    assert bind["dynamic_tools"][0]["function"]["name"] == "lookup" and bind["developer_instructions"].endswith("d")
    assert "spare" not in [r["status"] for r in pool.list_registry() if r["thread"] != first.thread_id][:1]
    deadline = time.monotonic() + 5
    while pool.spare_status()["ready"].get("default") != 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    # Spares do not count against max_workers: a third bound worker leases the spare.
    third = pool.acquire("c", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    assert third.thread_id
    pool.close()
    spares = [r for r in pool.list_registry() if r["status"] == "spare"]
    assert not spares
    bound = {first.thread_id, second.thread_id, third.thread_id}
    assert set(f"fork-{i}" for i in range(1, len(asb.forks) + 1)) - bound <= set(asb.archived)


def test_stale_spare_is_discarded_and_a_fresh_worker_is_made(fakes):
    pool, asb, _ = fakes
    pool.spares_target = 1
    pool.acquire("a", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    deadline = time.monotonic() + 5
    while not pool.spare_status()["ready"] and time.monotonic() < deadline:
        time.sleep(0.01)
    spare_thread = "fork-2"
    asb.archived.append(spare_thread)  # archived behind the pool's back
    second = pool.acquire("b", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    assert second.thread_id not in (spare_thread, "fork-1")


def test_client_subagent_policy_limits_steers_and_flags_cloud_subagents(fakes):
    pool, asb, _ = fakes
    asb.script = lambda thread, turn, text: [
        notif(
            "itemCompleted",
            threadId=thread,
            turnId=turn,
            item={
                "subAgentActivity": {
                    "kind": "SUB_AGENT_ACTIVITY_KIND_STARTED",
                    "model": "gpt-x",
                    "reasoningEffort": "low",
                    "agentThreadId": "hidden-id",
                }
            },
        ),
        done(thread, turn),
    ]
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions="mine")
    bind = asb.updates[-1]
    assert bind["config"] == {"agents": {"max_threads": 1, "max_depth": 1}}
    assert bind["developer_instructions"].startswith("Use only permitted client tools")
    assert bind["developer_instructions"].endswith("mine")
    assert session.confirmed["subagents"] == {
        "policy": "client",
        "mechanism": "preamble+agents_limit",
        "native_disable": "unavailable",
    }
    events = drain(session.start_turn("x", model="m", effort=None))
    activity = [e for e in events if e.kind == "subAgentActivity"][0]
    assert activity.data["policy_violation"] == "cloud_subagent" and "hidden-id" not in json.dumps(activity.data)
    assert session.confirmed["policy_violation"] == "cloud_subagent"
    assert session.confirmed["subagent_activity"][0]["model"] == "gpt-x"


def test_subagent_limit_rejection_falls_back_to_preamble_and_worker_policy_is_opt_in(tmp_path):
    asb, backend = FakeAsb(), FakeBackend()
    real_update = asb.update_config

    def update(tid, **kw):
        if kw.get("config"):
            raise AsbInvalidArgumentError("config.agents.max_threads must be greater than zero")
        return real_update(tid, **kw)

    asb.update_config = update
    pool = make_pool(tmp_path / "a", backend, asb, source_originators=("orbit_cca",))
    try:
        s = pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
        assert s.confirmed["subagents"]["mechanism"] == "preamble"
    finally:
        pool.close()
    worker = make_pool(tmp_path / "b", backend, asb, source_originators=("orbit_cca",), subagents="worker")
    try:
        s = worker.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
        assert s.confirmed["subagents"] == {"policy": "worker", "mechanism": "cloud_delegation_on"}
        assert worker.asb.updates[-1]["developer_instructions"] == "" and "config" not in worker.asb.updates[-1]
    finally:
        worker.close()
    with pytest.raises(BridgeError):
        make_pool(tmp_path / "c", backend, FakeAsb(), subagents="cloud")


def test_itemless_completion_with_conflicting_history_fails(fakes):
    pool, asb, _ = fakes
    asb.list_items = lambda *a, **kw: {"items": [{"turnId": kw["turn_id"], "agentMessage": {"text": "final"}}]}
    asb.script = lambda thread, turn, _: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="draft"),
        done(thread, turn),
    ]
    session = pool.acquire(
        "job", model="gpt-6.3-astra", effort="high", context_window=872000, tools=[], developer_instructions=None
    )
    events = drain(session.start_turn("task", model="gpt-6.3-astra", effort="high"))
    assert (events[-1].type, events[-1].code) == ("failed", "stream_lost")


def test_itemless_final_message_after_a_completed_message(fakes):
    pool, asb, _ = fakes
    intro = {"agentMessage": {"id": "intro", "text": "First. "}}
    answer = {"agentMessage": {"id": "answer", "text": "Second."}}
    asb.list_items = lambda *a, **kw: {"items": [intro, answer]}
    asb.script = lambda thread, turn, _: [
        notif("itemCompleted", threadId=thread, turnId=turn, item=intro),
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, itemId="answer", delta="Sec"),
        done(thread, turn),
    ]
    session = pool.acquire(
        "job", model="gpt-6.3-astra", effort="high", context_window=872000, tools=[], developer_instructions=None
    )
    events = drain(session.start_turn("task", model="gpt-6.3-astra", effort="high"))
    assert events[-1].text == "First. Second."
    assert "".join(e.text for e in events if e.type == "text_delta") == events[-1].text


def test_probe_alone_opens_an_estimated_window(fakes):
    from dot_bridge import dot_limits
    from dot_bridge.worker_plane import probe_worker

    pool, _, _ = fakes
    result = probe_worker(pool, model="model", effort="low", context_window=None)
    assert result.checks["completed"]
    snap = dot_limits.snapshot(pool.home)
    assert snap["worker_usage"]["since"] and snap["worker_usage"]["requests"] == 1
    assert snap["activity"]["worker_completions"] == 0


def test_probe_cleanup_preserves_service_refusal(fakes, monkeypatch):
    from dot_bridge.errors import BridgeError
    from dot_bridge.worker_plane import probe_worker

    pool, asb, _ = fakes
    asb.script = lambda t, u, _: [notif("error", threadId=t, turnId=u, willRetry=False, error={"code": "cyber_policy"})]

    def disconnected(*args, **kw):
        raise BridgeError("Cleanup failed") from ConnectionRefusedError()

    monkeypatch.setattr(pool, "release", disconnected)
    result = probe_worker(pool, model="model", effort=None, context_window=None)
    assert len(asb.added) == 1
    assert result.error_code == "cyber_policy"
    assert result.remote_archive.startswith("failed")


def test_acquisition_lock_lifetime(tmp_path):
    pool = make_pool(tmp_path, FakeBackend(), FakeAsb())
    other = make_pool(tmp_path, FakeBackend(), FakeAsb())
    key = key_hash("key")
    with pool._acquisition_lock(key):
        with pool._acquisition_lock(key):
            pass
        with pytest.raises(BridgeError, match="Another process"):
            with other._acquisition_lock(key):
                pytest.fail("nested release lost ownership")
    assert not list(pool.root.glob("*.acquire.lock"))
    with other._acquisition_lock(key):
        pass


@pytest.mark.skipif(os.name != "posix", reason="native POSIX lock retirement")
def test_retiring_lock_keeps_legacy_owner_visible(tmp_path, monkeypatch):
    from dot_bridge.worker_plane import FileLock, _acquiring
    from filelock import Timeout

    path = str(tmp_path / "ab.acquire.lock")
    lock, legacy, other = (FileLock(path) for _ in range(3))
    release = lock.release

    def handoff():
        release()
        legacy.acquire(timeout=0)

    monkeypatch.setattr(lock, "release", handoff)
    try:
        with _acquiring(lock):
            pass
        with pytest.raises(Timeout), _acquiring(other):
            pytest.fail("acquired while the legacy owner still holds the key")
    finally:
        legacy.release()


@pytest.mark.skipif(os.name != "posix", reason="native POSIX lock retirement")
def test_acquisition_cleanup_keeps_nonempty_file(tmp_path):
    from dot_bridge.worker_plane import FileLock, _acquiring

    path = tmp_path / "ab.acquire.lock"
    path.write_bytes(b"saved record")
    with _acquiring(FileLock(str(path))):
        pass
    assert path.read_bytes() == b"saved record"
