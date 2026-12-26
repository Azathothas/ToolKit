# SPDX-License-Identifier: 0BSD
"""0.1.2 polish: a follow-up keeps its worker's own settings, progress names the live phase and idle time,
closing an unknown name is refused, legacy records do not flag the registry, and a batch may omit its name."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_agent_tools import call, client
from test_fork_batch_isolation import LostReplyAsb, _wait
from test_worker_plane import FakeBackend, done, notif

from dot_bridge import hosts
from dot_bridge.errors import BridgeError


@pytest.fixture
def bundle(monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.delenv("DOT_BRIDGE_DEFAULT_EFFORT", raising=False)
    asb = LostReplyAsb()
    asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="answer to: " + text.splitlines()[-1]),
        done(thread, turn),
    ]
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


MIXED = [
    {"name": "fast", "prompt": "task fast", "effort": "low"},
    {"name": "tests", "prompt": "task tests", "model": "gpt-6.2-astra", "effort": "medium"},
]


def _team(a, assignments=MIXED, **extra):
    out = call(a, "spawn", name="team", prompt="common", backend="dots", assignments=assignments, **extra)
    assert not out["isError"], out
    return out["structuredContent"]


def _refuse_next_start(asb):
    asb.add_error = BridgeError("attach upstream unavailable. Retry shortly.", code="upstream_unavailable")


# --- 1. a follow-up inherits the worker's own spawn settings ---


def test_failed_member_follow_up_reports_the_member_settings_not_the_server_default(tmp_path, bundle, monkeypatch):
    # qa5: a helper spawned at medium, with the server default at xhigh, failed its follow-up at start and the
    # receipt said "requested gpt-6.2-astra/xhigh (requested)".
    monkeypatch.setenv("DOT_BRIDGE_DEFAULT_EFFORT", "xhigh")
    a = client(tmp_path, "host", bundle)
    _team(a)
    _wait(a)
    _refuse_next_start(bundle.asb)
    assert not call(a, "send", name="tests", message="again")["isError"]
    page = _wait(a, names=("tests",))["structuredContent"]["ready"][0]
    assert page["status"] == "failed" and page["error_code"] == "upstream_unavailable", page
    assert page["requested"] == "gpt-6.2-astra/medium (requested)", page
    record = json.loads(a.team._path("team").read_text())
    assert record["turns"][-1]["settings"]["requested"]["tests"]["effort"] == "medium"
    # The ledger books the member's own settings too.
    booked = [c.kwargs for c in bundle.ledger.record_turn.call_args_list if c.kwargs.get("status") == "failed"]
    assert booked and booked[-1]["effort"] == "medium"
    # The retry that runs asks the worker for its spawn effort.
    bundle.asb.add_error = None
    assert not call(a, "send", name="tests", message="once more")["isError"]
    _wait(a, names=("tests",))
    assert bundle.asb.added[-1]["effort"] == "medium"
    a.close()


def test_broadcast_follow_up_keeps_each_members_settings(tmp_path, bundle, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_DEFAULT_EFFORT", "xhigh")
    a = client(tmp_path, "host", bundle)
    windowed = [dict(MIXED[0], context_window=200000), dict(MIXED[1], context_window=200000)]
    view = _team(a, windowed)
    # The batch view names the members' own settings, not the spawn-level window.
    assert view["context_window"] == 200000 and view["effort"] == "mixed"
    _wait(a)
    before = len(bundle.asb.added)
    sent = call(a, "send", name="team", message="all again")["structuredContent"]
    assert sent["assignments"] == {"fast": "gpt-6.2-astra/low", "tests": "gpt-6.2-astra/medium"}
    page = _wait(a)["structuredContent"]["ready"][0]
    assert page["requested"] == "mixed (see assignments)"
    asked = sorted((x["effort"], x["config"]["model_context_window"]) for x in bundle.asb.added[before:])
    assert asked == [("low", 200000), ("medium", 200000)]
    a.close()


def test_single_worker_follow_up_keeps_its_spawn_settings(tmp_path, bundle, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_DEFAULT_EFFORT", "xhigh")
    a = client(tmp_path, "host", bundle)
    out = call(a, "spawn", name="solo", prompt="first", backend="dots", effort="medium", context_window=200000)
    assert not out["isError"], out
    _wait(a, names=("solo",))
    _refuse_next_start(bundle.asb)
    call(a, "send", name="solo", message="second")
    failed = _wait(a, names=("solo",))["structuredContent"]["ready"][0]
    assert failed["requested"].startswith("gpt-6.2-astra/medium"), failed
    bundle.asb.add_error = None
    call(a, "send", name="solo", message="third")
    _wait(a, names=("solo",))
    last = bundle.asb.added[-1]
    assert last["effort"] == "medium" and last["config"]["model_context_window"] == 200000
    a.close()


# --- 2. stall and phase reporting ---


def _stalling(asb):
    """A turn whose prompt ends in STALL emits one usage event (on a 272k window) and then nothing."""

    def script(thread, turn, text):
        if "STALL" in text.splitlines()[-1]:
            usage = {"last": {"inputTokens": "9639", "outputTokens": "5"}, "modelContextWindow": "258400"}
            return [notif("threadTokenUsageUpdated", threadId=thread, turnId=turn, tokenUsage=usage)]
        return [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="answer to: " + text.splitlines()[-1]),
            done(thread, turn),
        ]

    asb.script = script


def _finish_stalled(asb):
    for added in asb.added:
        if "STALL" in added["text"]:
            asb.feed(added["thread"]).put(done(added["thread"], added["turn"]))


def _poll(a, check, names=None, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        args = {"timeout": 0, "include_text": False}
        if names:
            args["names"] = list(names)
        out = call(a, "wait", **args)["structuredContent"]
        if out.get("error_code") != "busy" and check(out):
            return out
        time.sleep(0.05)
    raise AssertionError(f"condition never held: {out}")


def test_a_stalled_first_turn_shows_working_idle_time_and_the_window_mismatch_early(tmp_path, bundle):
    # polaris-qa3: "waiting for Dot workers (q3choose start, attempt 1)" for 240 s after a usage event at 11 s,
    # and the 258400 window surfaced only in the final receipt.
    _stalling(bundle.asb)
    a = client(tmp_path, "host", bundle)
    assert not call(a, "spawn", name="solo", prompt="STALL", backend="dots")["isError"]

    def live(out):
        agent = next((x for x in out["agents"] if x["name"] == "solo"), {})
        return agent.get("phase") == "working" and agent.get("settings_warning")

    agent = _poll(a, live, names=("solo",))["agents"][0]
    assert agent["settings_warning"]["solo"] == {
        "context_window_mismatch": True,
        "requested_window": 872000,
        "effective_window": 258400,
        # The same comparison as the final receipt (issue 53).
        "settings_mismatch": {"context_window": {"requested": 872000, "confirmed": 258400}},
    }
    time.sleep(1.1)
    listed = next(x for x in call(a, "list", compact=True)["structuredContent"]["agents"] if x["name"] == "solo")
    assert listed["phase"] == "working" and listed["silent_s"] >= 1 and listed["settings_warning"]
    _finish_stalled(bundle.asb)
    page = _wait(a, names=("solo",))["structuredContent"]["ready"][0]
    assert page["status"] == "completed"
    # Finished: no idle clock and no live warning on the roster; the receipt keeps the confirmed flag.
    final = next(x for x in call(a, "list")["structuredContent"]["agents"] if x["name"] == "solo")
    assert "silent_s" not in final and "settings_warning" not in final
    assert "context_window_mismatch" in page["confirmed"]
    a.close()


def test_member_and_batch_phases_never_contradict(tmp_path, bundle):
    # qa4: the batch phase named a member that had already completed while another was still running.
    _stalling(bundle.asb)
    a = client(tmp_path, "host", bundle)
    _team(a, [{"name": "quick", "prompt": "done fast"}, {"name": "slow", "prompt": "STALL"}])

    def split(out):
        agent = next((x for x in out["agents"] if x["name"] == "team"), {})
        return agent.get("batch_phase", "").startswith("working (1 running, 1 completed)")

    agent = _poll(a, split, names=("slow",))["agents"][0]
    assert agent["phase"] == "working" and set(agent["assignment_status"]) == {"slow"}
    roster = next(x for x in call(a, "list")["structuredContent"]["agents"] if x["name"] == "team")
    states = roster["assignment_status"]
    assert roster["phase"] == "working (1 running, 1 completed)"
    assert states["quick"]["status"] == "completed" and states["slow"]["status"] == "running"
    assert "silent_s" in states["slow"] and "silent_s" not in states["quick"]
    time.sleep(0.3)
    _finish_stalled(bundle.asb)
    _wait(a)
    # Every member's latency parts add up to its end-to-end time; the quick one waited for its sibling.
    quick = call(a, "result", name="quick", verbose=True)["structuredContent"]["latency"]
    slow = call(a, "result", name="slow", verbose=True)["structuredContent"]["latency"]
    for parts in (quick, slow):
        assert parts["e2e_ms"] == sum(v for k, v in parts.items() if k != "e2e_ms"), parts
    # The slow member can also wait before its start, so only its run and the sum above have a fixed bound.
    assert quick["sibling_wait_ms"] >= 250
    assert slow["run_ms"] >= 250
    a.close()


# --- 3. worker_close of a name that never existed ---


def test_close_refuses_an_unknown_name_and_stays_idempotent_for_a_closed_one(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    refused = call(a, "close", name="never-existed")
    assert refused["isError"] and refused["structuredContent"]["code"] == "unknown_id"
    assert "Check worker_list" in json.dumps(refused["structuredContent"])
    assert not call(a, "spawn", name="solo", prompt="hi", backend="dots")["isError"]
    _wait(a, names=("solo",))
    first = call(a, "close", name="solo")["structuredContent"]
    assert first["status"] == "closed"
    assert call(a, "close", name="solo")["structuredContent"] == first
    a.close()
    # A later session of the same principal: the repeated close is still a no-op, not an error.
    b = client(tmp_path, "host", bundle)
    again = call(b, "close", name="solo")
    assert not again["isError"], again
    assert again["structuredContent"]["status"] == "closed" and again["structuredContent"]["already_closed"]
    assert again["structuredContent"]["generation_id"] == first["generation_id"]
    stale = call(b, "close", name="solo", expected_generation_id="0" * 32)
    assert stale["isError"] and stale["structuredContent"]["code"] == "generation_mismatch"
    # The name is free again, and a new worker under it is a different generation.
    assert not call(b, "spawn", name="solo", prompt="again", backend="dots")["isError"]
    b.close()


# --- 4. registry_incomplete ---


def test_legacy_records_do_not_flag_the_registry_and_unreadable_ones_say_why(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    assert not call(a, "spawn", name="good", prompt="hi", backend="dots")["isError"]
    _wait(a, names=("good",))
    record = json.loads(a.team._path("good").read_text())
    legacy = {k: v for k, v in record.items() if k not in ("owner_transport", "owner_principal")}
    a.team._path("old").write_text(json.dumps({**legacy, "name": "old"}))
    roster = call(a, "list")["structuredContent"]
    assert "registry_incomplete" not in roster and [x["name"] for x in roster["agents"]] == ["good"]
    a.team._path("broken").write_text("{")
    for out in (call(a, "list")["structuredContent"], call(a, "wait", timeout=0)["structuredContent"]):
        assert out["registry_incomplete"] is True
        assert out["registry_note"].startswith("1 unreadable worker record")
    # The legacy record is still refused by name, never adopted silently.
    assert call(a, "adopt", name="old")["structuredContent"]["code"] == "invalid_registry"
    a.close()


# --- 5. a batch may omit its name ---


def test_a_batch_without_a_name_is_named_after_its_first_assignment(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    schema = next(t for t in a.handle_message({"id": 9, "method": "tools/list"})["result"]["tools"])
    assert schema["name"] == "worker_spawn" and "name" not in schema["inputSchema"].get("required", [])
    tasks = [{"name": "cli", "prompt": "one"}, {"name": "tests", "prompt": "two"}]
    out = call(a, "spawn", backend="dots", assignments=tasks, request_key="k1")
    assert not out["isError"], out
    assert out["structuredContent"]["name"] == "cli-batch"
    assert call(a, "spawn", backend="dots", assignments=tasks, request_key="k1")["structuredContent"]["replayed"]
    _wait(a, names=("cli-batch",))
    # A taken name is refused, never silently renamed.
    clash = call(a, "spawn", backend="dots", assignments=[{"name": "cli", "prompt": "x"}])
    assert clash["isError"] and clash["structuredContent"]["code"] == "name_in_use"
    missing = call(a, "spawn", backend="dots", prompt="no name")
    assert missing["isError"] and 'worker_spawn(name="review"' in missing["structuredContent"]["error"]
    a.close()


# --- 6. skill refresh ---


def test_install_skill_refreshes_the_skill_despite_the_users_own_agents_md(tmp_path):
    own = "# My rules\nUse worker_spawn from dot_bridge for big jobs.\n"
    (tmp_path / "AGENTS.md").write_text(own, encoding="utf-8")
    done_ = hosts.install_skill(tmp_path, "codex", None, False)
    assert done_["action"] == "install" and done_["skill_current"]
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == own
    assert any(n.startswith("AGENTS.md left unchanged (unmanaged guidance)") for n in done_["notices"])
    # The skill copy itself is still strict: a differing copy needs --force.
    skill = tmp_path / "skills" / "dot-bridge" / "SKILL.md"
    skill.write_text("stale\n", encoding="utf-8")
    with pytest.raises(BridgeError, match="--force"):
        hosts.install_skill(tmp_path, "codex", None, False)


def test_stale_host_skill_copies_are_named_with_their_refresh_command(tmp_path, bundle, monkeypatch):
    from dot_bridge.agent_spec import skill_stamp
    from dot_bridge.agents import spec_hash

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    (tmp_path / "home").mkdir()
    a = client(tmp_path / "home", "host", bundle)
    codex_home = a.team.root.parent.parent
    hosts.install_skill(codex_home, "codex", None, False)
    running = spec_hash()
    current = hosts.SKILL.read_text(encoding="utf-8")
    shipped = skill_stamp([hosts.SKILL])
    old = current.replace(f"Tool spec `{shipped}`", "Tool spec `e4db2b22ceee`")
    shared = tmp_path / ".agents" / "skills" / "dot-bridge" / "SKILL.md"  # HOME is tmp_path in tests
    shared.parent.mkdir(parents=True)
    shared.write_text(old, encoding="utf-8")
    notes = a.team._skill_advisories().get("skill_advisories", [])
    stale = [n for n in notes if str(shared) in n]
    assert len(stale) == 1 and "e4db2b22ceee" in stale[0] and running in stale[0]
    assert stale[0].endswith("Run: dot_bridge install-skill --target agents --force")
    codex_copy = codex_home / "skills" / "dot-bridge" / "SKILL.md"
    assert any(str(codex_copy) in n for n in notes) == (shipped != running)
    a.close()
