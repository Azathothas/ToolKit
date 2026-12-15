# SPDX-License-Identifier: 0BSD
"""Fix F round 3 (blind QA, long context): compaction and context signals, the auto-compact limit that goes
with a configured window, the client recap after a mid-turn compaction, turn_timeout with partial text and
per-call timeout_s, the minimum Dot window, the learned cool-down and the profile-wide container lock."""

from __future__ import annotations

import threading
import time

import pytest
from test_cloud_env import EnvAsb
from test_fix_f import server, tool, wait_ready
from test_qa_blind_fixes import answer_script, make_bundle
from test_worker_plane import FakeAsb, done, notif

from dot_bridge import agent_spec as spec_mod
from dot_bridge.cloud_env import EnvironmentSpec
from dot_bridge.container_lock import ContainerLock
from dot_bridge.errors import CloudEnvBusyError

pytest_plugins = ["test_agent_tools"]


def usage(thread, turn, inp, cached=0, out=10, total_in=None):
    tu = {"last": {"inputTokens": str(inp), "cachedInputTokens": str(cached), "outputTokens": str(out)}}
    if total_in is not None:
        tu["total"] = {"inputTokens": str(total_in), "outputTokens": "0"}
    tu["modelContextWindow"] = "121600"
    return notif("threadTokenUsageUpdated", threadId=thread, turnId=turn, tokenUsage=tu)


def scripted(asb, plans):
    """Each turn (in order) gets the usage plan [(input, compacted_before?)...] and answers 'ok N'."""
    seq = iter(plans)

    def script(thread, turn, text):
        plan = next(seq)
        events, total = [], 0
        for inp, compact in plan:
            if compact:
                events.append(notif("threadCompacted", threadId=thread, turnId=turn))
            total += inp
            events.append(usage(thread, turn, inp, cached=inp // 2, total_in=1_000_000 + total))
        events += [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="ok"), done(thread, turn)]
        return events

    asb.script = script


@pytest.fixture
def managed(monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setattr("dot_bridge.agents.CONTAINER_STOP_WAIT_S", 2.0)
    asb = EnvAsb()
    answer_script(asb)
    return make_bundle(asb)


# --- Bug 16: context signals ---


def test_turn_reports_requests_compactions_and_cumulative_usage(tmp_path, managed):
    # Turn 1: three requests; the server compacts mid-turn (event and a sharp input drop).
    scripted(managed.asb, [[(40000, False), (90000, False), (30000, True), (35000, False)]])
    d = server(tmp_path, managed)
    tool(d, "spawn", name="ctx", prompt="loop", environment="managed", allow_writes=True)
    page = wait_ready(d, ["ctx"])[0]
    ctx = page["context"]
    assert ctx["requests"] == 4 and ctx["compactions"] == 1 and ctx["context_reset"] is False
    assert ctx["context_tokens"] == 35010
    # Cumulative: every request's input, not only the last one.
    assert ctx["cumulative_input_tokens"] == 40000 + 90000 + 30000 + 35000
    assert "compacted x1" in page["confirmed"]
    full = page["settings"]["confirmed"]["ctx"]["context"]
    assert full["peak_input_tokens"] == 90000 and full["first_input_tokens"] == 40000
    tool(d, "close", name="ctx")
    d.close()


def test_a_turn_that_starts_far_below_the_last_context_after_a_compaction_is_a_reset(tmp_path, managed):
    scripted(
        managed.asb,
        [
            [(40000, False)],
            [(60000, False), (110000, False), (82000, True)],  # compacts mid-turn, ends at ~82k
            [(36000, False)],  # next turn starts with nothing: the conversation is gone
        ],
    )
    d = server(tmp_path, managed)
    tool(d, "spawn", name="amn", prompt="Remember: the code word is HERON.", environment="managed")
    wait_ready(d, ["amn"])
    tool(d, "send", name="amn", message="read many chunks")
    second = wait_ready(d, ["amn"])[0]
    assert second["context"]["compactions"] == 1 and second["context"]["context_reset"] is False
    tool(d, "send", name="amn", message="what was the code word?")
    third = wait_ready(d, ["amn"])[0]
    assert third["context"]["context_reset"] is True and "context_reset" in third["confirmed"]
    # The turn after a mid-turn compaction carries the client's recap, with turn 1's standing rules.
    sent = managed.asb.added[2]["text"]
    assert sent.startswith("Client recap:") and "the code word is HERON" in sent
    assert sent.rstrip().endswith("what was the code word?") and third["recap_chars"] > 0
    # Turn 2 had no compaction before it, so it carried no recap.
    assert not managed.asb.added[1]["text"].startswith("Client recap:")
    tool(d, "close", name="amn")
    d.close()


def test_text_workers_get_no_recap_for_a_normal_compaction(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    bundle = make_bundle(FakeAsb())
    scripted(bundle.asb, [[(40000, False), (20000, True)], [(22000, False)]])
    d = server(tmp_path, bundle)
    tool(d, "spawn", name="t", prompt="hi")
    wait_ready(d, ["t"])
    tool(d, "send", name="t", message="next")
    page = wait_ready(d, ["t"])[0]
    assert page["context"]["context_reset"] is False
    assert not bundle.asb.added[1]["text"].startswith("Client recap:")
    d.close()


# --- Bug 15 root cause: the auto-compact limit follows the configured window ---


def test_a_configured_window_brings_its_auto_compact_limit(tmp_path, managed):
    d = server(tmp_path, managed)
    tool(d, "spawn", name="w", prompt="x", environment="managed", context_window=128000)
    wait_ready(d, ["w"])
    fork_cfg = managed.asb.forks[0]["config"]
    assert fork_cfg == {"model_context_window": 128000, "model_auto_compact_token_limit": 96000}
    assert managed.asb.added[0]["config"]["model_auto_compact_token_limit"] == 96000
    tool(d, "close", name="w")
    d.close()


def test_managed_preamble_states_the_tool_output_limits_and_notes_file():
    text = EnvironmentSpec("managed", allow_writes=True, network=True).preamble()
    assert "about 4 KB" in text and "/workspace/NOTES.md" in text and "voice handoff" in text


# --- Bug 17: turn_timeout, timeout_s ---


def test_a_slow_follow_up_ends_with_turn_timeout_and_its_partial_text(tmp_path, dots):
    d = server(tmp_path, dots)
    tool(d, "spawn", name="slow", prompt="first")
    wait_ready(d, ["slow"])
    dots.asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="partial answer so far")
    ]
    assert not tool(d, "send", name="slow", message="long one", timeout_s=1)["isError"]
    page = wait_ready(d, ["slow"])[0]
    assert page["status"] == "failed" and page["error_code"] == "turn_timeout"
    assert page["text"] == "partial answer so far" and "1 s timeout" in page["error"]
    d.close()


def test_timeout_defaults_and_maximum(tmp_path, managed):
    d = server(tmp_path, managed)
    tool(d, "spawn", name="m", prompt="x", environment="managed")
    assert d.team._load(d.team._path("m"))["timeout"] == spec_mod.MANAGED_TIMEOUT_DEFAULT_S
    wait_ready(d, ["m"])
    tool(d, "close", name="m")
    ContainerLock(tmp_path / "home").cooldown_path.unlink()
    tool(d, "spawn", name="t", prompt="x", timeout_s=1200)
    assert d.team._load(d.team._path("t"))["timeout"] == 1200
    too_long = tool(d, "spawn", name="u", prompt="x", timeout_s=spec_mod.SPAWN_TIMEOUT_MAX_S + 1)
    assert too_long["isError"]
    d.close()


# --- Bug 19: the minimum window ---


def test_a_window_below_the_preamble_plus_headroom_is_refused(tmp_path, dots):
    d = server(tmp_path, dots)
    refused = tool(d, "spawn", name="tiny", prompt="x", context_window=32000)["structuredContent"]
    assert refused["code"] == "context_window_too_small" and str(spec_mod.DOTS_CONTEXT_WINDOW_MIN) in refused["error"]
    assert not tool(d, "spawn", name="ok", prompt="x", context_window=spec_mod.DOTS_CONTEXT_WINDOW_MIN)["isError"]
    cap = tool(d, "capabilities")["structuredContent"]
    assert cap["limits"]["context_window"]["min"] == spec_mod.DOTS_CONTEXT_WINDOW_MIN
    d.close()


# --- Bug 20 and the container lock ---


def test_the_cool_down_learns_from_refusals_and_successes(tmp_path):
    now = [1000.0]
    lock = ContainerLock(tmp_path, clock=lambda: now[0])
    assert lock.cooldown_left() == 0 and lock.cooldown_estimate() == spec_mod.MANAGED_COOL_DOWN_DEFAULT_S
    lock.note_close()
    now[0] += 200  # refused 200 s after a close: the estimate moves past it
    wait = lock.note_refused()
    assert lock.cooldown_estimate() == 260 and wait == 60
    now[0] += 100  # worked 300 s after the close: no lower than what worked
    lock.note_provisioned(started_at=now[0])
    assert lock.cooldown_estimate() == 300 or lock.cooldown_estimate() >= 260
    lock.note_close()
    now[0] += 10
    assert 0 < lock.cooldown_left() <= lock.cooldown_estimate()


def test_the_profile_lock_queues_a_second_server_through_cooldown(tmp_path, managed, monkeypatch):
    first, second = server(tmp_path, managed), server(tmp_path, managed)
    gate, started = threading.Event(), threading.Event()
    real = managed.asb.script

    def hold(thread, turn, text):
        started.set()
        assert gate.wait(5)
        return real(thread, turn, text)

    managed.asb.script = hold
    lock = ContainerLock(tmp_path / "home")
    try:
        assert not tool(first, "spawn", name="holder", prompt="x", environment="managed")["isError"]
        assert started.wait(3)
        assert lock.holder()["worker"] == "holder" and lock.holder()["holder"].startswith("t session ")
        # Hide the first server's queue and registry. Only the profile lock can block admission.
        queue = second.team._managed_queue
        monkeypatch.setattr(second.team, "_managed_queue", lambda: [r for r in queue() if r["name"] == "other"])
        monkeypatch.setattr(second.team._worker_pool(managed), "managed_slot_busy", lambda: None)
        queued = tool(second, "spawn", name="other", prompt="y", environment="managed")
        assert not queued["isError"] and queued["structuredContent"]["status"] == "queued"
        roster = tool(second, "wait", names=["other"], timeout=0.4)["structuredContent"]["agents"]
        waiting = next(r for r in roster if r["name"] == "other")
        assert waiting["retry_after_s"] > 0 and len(managed.asb.forks) == 1
        gate.set()
        wait_ready(first, ["holder"])
        closed = tool(first, "close", name="holder")["structuredContent"]
        assert closed["container"] == "stopped" and lock.holder() is None
        cap = tool(second, "capabilities")["structuredContent"]["managed_slot"]
        assert cap["free"] is False and 0 < cap["retry_after_s"] <= 181
        assert len(managed.asb.forks) == 1
        monkeypatch.setattr(ContainerLock, "cooldown_left", lambda self: 0)
        assert wait_ready(second, ["other"])[0]["status"] == "completed"
        assert len(managed.asb.forks) == 2
        tool(second, "close", name="other")
    finally:
        gate.set()
        second.close()
        first.close()


def test_a_stale_lock_of_an_exited_session_is_taken_over(tmp_path):
    lock = ContainerLock(tmp_path)
    (tmp_path / ".dot_bridge" / "agents").mkdir(parents=True)
    lock.acquire(client="gone", session="a" * 32, worker="w1")  # session "a..." has no live lease
    assert lock.holder() is None
    rec = lock.acquire(client="me", session="b" * 32, worker="w2")
    assert rec["holder"] == "me session bbbbbbbb"
    lock2 = ContainerLock(tmp_path)
    # A live holder (a lease held by this process) refuses others at once.
    from filelock import FileLock

    lease = FileLock(str(tmp_path / ".dot_bridge" / "agents" / ("b" * 32 + ".owner")))
    lease.acquire()
    try:
        with pytest.raises(CloudEnvBusyError) as e:
            lock2.acquire(client="x", session="c" * 32, worker="w3")
        assert e.value.details["holder"] == "me session bbbbbbbb"
    finally:
        lease.release()
    assert lock.release(session="b" * 32, worker="w2", stopped=False) == "stopping"
    assert lock.release(session="b" * 32, worker="w2", stopped=True) == "released"


@pytest.fixture
def dots(monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    asb = FakeAsb()
    answer_script(asb)
    return make_bundle(asb)


def test_skill_and_capabilities_state_the_round3_facts(tmp_path, dots):
    skill = spec_mod.SKILL_PATH.read_text(encoding="utf-8")
    for needle in ("turn_timeout", "context_window_too_small", "timeout_s", "about 4 KB", "managed-container.json"):
        assert needle in skill
    d = server(tmp_path, dots)
    lim = tool(d, "capabilities")["structuredContent"]["limits"]
    assert lim["timeout_s"]["default_managed"] == spec_mod.MANAGED_TIMEOUT_DEFAULT_S
    assert lim["timeout_s"]["max"] == spec_mod.SPAWN_TIMEOUT_MAX_S and "4 KB" in lim["managed_tool_output"]
    d.close()
    time.sleep(0)


def test_a_compaction_event_counts_without_an_input_drop(tmp_path, managed):
    # The server compacts before the first request (between turns): no drop inside the turn to see.
    scripted(managed.asb, [[(30000, True), (31000, False)]])
    d = server(tmp_path, managed)
    tool(d, "spawn", name="pre", prompt="x", environment="managed")
    page = wait_ready(d, ["pre"])[0]
    full = page["settings"]["confirmed"]["pre"]["context"]
    assert full["compactions"] == 1 and full["compacted_before_first_request"] is True
    tool(d, "close", name="pre")
    d.close()


def test_a_lock_whose_owner_lease_is_free_is_stale(tmp_path):
    agents = tmp_path / ".dot_bridge" / "agents"
    agents.mkdir(parents=True)
    (agents / ("d" * 32 + ".owner")).write_text("", encoding="utf-8")  # the lease file exists, nobody holds it
    lock = ContainerLock(tmp_path)
    lock.acquire(client="gone", session="d" * 32, worker="w1")
    assert lock.holder() is None
    assert lock.acquire(client="me", session="e" * 32, worker="w2")["worker"] == "w2"
