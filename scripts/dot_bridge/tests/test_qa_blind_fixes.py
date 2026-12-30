# SPDX-License-Identifier: 0BSD
"""Fixes from the blind Claude Code QA (2026-12-14): answers visible in structuredContent, effort evidence
from the thread default, queued cloud_env_busy, catalog default effort, per-assignment settings,
optional ephemeral, compact status, result files, the cloud worker environment config and the tailbridge
pin with its fallback."""

from __future__ import annotations

import hashlib
import io
import itertools
import json
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_agent_tools import call, client, long_waits
from test_cloud_env import EnvAsb, computers_backend
from test_worker_plane import FakeAsb, FakeBackend, done, make_pool, notif

from dot_bridge import agents as agents_mod
from dot_bridge import cloud_worker_env
from dot_bridge import tailnet_worker as tw
from dot_bridge.errors import CloudEnvBusyError, ValidationError
from dot_bridge.mcp_stdio import McpDispatcher, run_stdio_server
from dot_bridge.profiles import resolve_profile
from dot_bridge.result_files import ResultFileError, ResultWriter, check_relative, extract_files

pytest_plugins = ["test_agent_tools"]


def answer_script(asb: FakeAsb, *, effort_update: str | None = None, window: str = "828400"):
    def script(thread, turn, text):
        events = [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="answer to: " + text.splitlines()[-1])
        ]
        if effort_update:
            events.append(
                notif(
                    "rawResponseItemCompleted",
                    threadId=thread,
                    turnId=turn,
                    item={"configurationUpdate": {"reasoning": {"effort": effort_update}}},
                )
            )
        events.append(
            notif(
                "threadTokenUsageUpdated",
                threadId=thread,
                turnId=turn,
                tokenUsage={"last": {"inputTokens": "10", "outputTokens": "2"}, "modelContextWindow": window},
            )
        )
        events.append(done(thread, turn))
        return events

    asb.script = script


def make_bundle(asb) -> SimpleNamespace:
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


@pytest.fixture
def dots(monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    asb = FakeAsb()
    answer_script(asb)
    return make_bundle(asb)


def thread_effort(asb: FakeAsb, effort: str) -> None:
    """Forks report a thread-level reasoningEffort through ReadThread, as the live server does."""
    real = asb.fork_thread

    def fork(tid, **kw):
        res = real(tid, **kw)
        asb.meta[res["thread"]["id"]]["reasoningEffort"] = effort
        return res

    asb.fork_thread = fork


def write_catalog(home: Path, rows: list[dict]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "models_cache.json").write_text(json.dumps({"models": rows}), encoding="utf-8")


# --- 1. the answer reaches clients that show structuredContent (Claude Code) ---


class _Out(io.StringIO):
    def __init__(self) -> None:
        super().__init__()
        self.replies: queue.Queue = queue.Queue()

    def write(self, s: str) -> int:
        for line in s.splitlines():
            if line.strip():
                msg = json.loads(line)
                if "id" in msg:
                    self.replies.put(msg)
        return super().write(s)


def test_stdio_answer_text_is_in_structured_content_and_content(tmp_path, dots):
    server = McpDispatcher(
        resolve_profile(codex_home=tmp_path),
        client_factory=lambda ctx: dots,
        tool_set="workers",
        max_wait_seconds=5,
        max_result_chars=3000,
    )
    out = _Out()
    replies: dict = {}

    def stdin():
        def req(i, method, params=None):
            return json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}) + "\n"

        def expect(i):
            while i not in replies:
                msg = out.replies.get(timeout=15)
                replies[msg["id"]] = msg

        yield req(1, "initialize", {"clientInfo": {"name": "claude-code", "version": "2"}})
        expect(1)
        tool = "tools/call"
        yield req(2, tool, {"name": "worker_spawn", "arguments": {"name": "solo", "prompt": "2+2?"}})
        expect(2)
        yield req(3, tool, {"name": "worker_wait", "arguments": {"names": ["solo"], "timeout": 5}})
        expect(3)
        yield req(4, tool, {"name": "worker_result", "arguments": {"name": "solo"}})
        expect(4)

    assert run_stdio_server(server, stdin=stdin(), stdout=out) == 0
    spawn = replies[2]["result"]
    assert spawn["structuredContent"]["status"] == "running" and "settings" not in spawn["structuredContent"]
    wait = replies[3]["result"]
    ready = wait["structuredContent"]["ready"][0]
    assert ready["text"] == "answer to: 2+2?", "the answer must stay in structuredContent"
    assert wait["content"][0]["text"] == "answer to: 2+2?", "content leads with the answer"
    meta = wait["content"][1]["text"]
    assert meta.startswith("[worker_wait] name=solo turn=1 status=completed") and "\n" not in meta
    assert "ok" in meta.split() or "effort unverified" in meta
    result = replies[4]["result"]
    assert result["structuredContent"]["text"] == "answer to: 2+2?"
    assert result["content"][0]["text"] == "answer to: 2+2?"
    assert result["content"][1]["text"].startswith("[worker_result] name=solo turn=1")


def finish_after(asb, delays):
    """The answer to a prompt that ends with one of these words comes that many seconds after its start."""
    script = asb.script

    def late(thread, turn, text):
        events = script(thread, turn, text)
        delay = next((seconds for word, seconds in delays.items() if text.endswith(word)), 0)
        if not delay:
            return events
        threading.Timer(delay, lambda: [asb.feed(thread).put(event) for event in events]).start()
        return []

    asb.script = late


def start_one_and_a_batch(a):
    tasks = [dict(name=n, prompt="task " + n) for n in ("alpha", "bravo")]
    assert not call(a, "spawn", name="one", prompt="task one", backend="dots")["isError"]
    assert not call(a, "spawn", name="two", prompt="y", backend="dots", assignments=tasks)["isError"]


def test_several_ready_answers_are_labelled_in_content(tmp_path, dots):
    a = client(tmp_path, "host", dots)
    start_one_and_a_batch(a)
    # At its limit a wait hands out what is ready by then, and that is not both on a busy computer.
    with long_waits(a):
        got = call(a, "wait", timeout=30, all=True)
    rows = got["structuredContent"]["ready"]
    assert len(rows) == 2 and all(r["text"] for r in rows)
    assert "=== one turn 1 ===" in got["content"][0]["text"] and "=== two turn 1 ===" in got["content"][0]["text"]
    call(a, "close", name="one")
    call(a, "close", name="two")
    a.close()


@pytest.mark.parametrize("whole", [True, False])
@pytest.mark.parametrize("order", list(itertools.permutations(("one", "alpha", "bravo"))))
def test_answers_of_any_order_arrive_once_with_their_names(tmp_path, dots, order, whole):
    """Each wait ends before the next answer comes, so parts of a batch are handed out alone too."""
    finish_after(dots.asb, {name: 0.25 * place for place, name in enumerate(order)})
    a = client(tmp_path, "host", dots)
    start_one_and_a_batch(a)
    seen = []
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        got = call(a, "wait", timeout=0.1, all=whole)
        page, content = got["structuredContent"], got["content"][0]["text"]
        rows = page.get("ready", [])
        for row in rows:
            for part in row.get("assignments") or [row]:
                assert part["status"] == "completed" and "answer to: task " + part["name"] in row["text"]
                seen.append(part["name"])
            assert row["text"] in content
            assert len(rows) == 1 or f"=== {row['name']} turn 1 ===\n{row['text']}" in content
        if not rows and not page["pending"]:
            break
    assert sorted(seen) == ["alpha", "bravo", "one"]
    call(a, "close", name="one")
    call(a, "close", name="two")
    a.close()


# --- 3. effort confirmed by the thread's own effort ---


def test_effort_equal_to_the_thread_default_is_confirmed_as_thread_default(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    asb, backend = FakeAsb(), FakeBackend()
    answer_script(asb)
    thread_effort(asb, "REASONING_EFFORT_LOW")
    pool = make_pool(tmp_path, backend, asb)
    try:
        low = pool.acquire("low", model="m", effort="low", context_window=None, tools=[], developer_instructions=None)
        low.start_turn("hi", model="m", effort="low").wait(5)
        assert low.confirmed["effort_evidence"] == "thread_default" and low.confirmed["effort"] == "low"
        assert low.confirmed["thread_effort"] == "low"
        low.start_turn("again", model="m", effort="low").wait(5)
        assert low.confirmed["effort_evidence"] == "unchanged_since_confirmed" and low.confirmed["effort"] == "low"
        # A different effort with no configurationUpdate proves nothing.
        high = pool.acquire("hi", model="m", effort="high", context_window=None, tools=[], developer_instructions=None)
        high.start_turn("hi", model="m", effort="high").wait(5)
        assert high.confirmed["effort_evidence"] == "unverified" and high.confirmed["effort"] is None
    finally:
        pool.close()


def test_unknown_thread_effort_stays_unverified(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    asb, backend = FakeAsb(), FakeBackend()
    answer_script(asb)
    pool = make_pool(tmp_path, backend, asb)
    try:
        s = pool.acquire("k", model="m", effort="low", context_window=None, tools=[], developer_instructions=None)
        s.start_turn("hi", model="m", effort="low").wait(5)
        assert s.confirmed["effort_evidence"] == "unverified" and "thread_effort" not in s.confirmed
        assert s.confirmed["fork_inherited_turns"] == 0 and "inherited_turns" not in s.confirmed
    finally:
        pool.close()


# --- 4. busy cloud container: typed messages ---


def test_every_typed_error_code_has_its_own_message():
    generic = "Check the selected backend and quota"
    seen = set()
    for code in agents_mod.ERROR_MESSAGES:
        if code in agents_mod.spec_mod.OWN_MESSAGE_CODES or code.startswith(agents_mod.spec_mod.OWN_MESSAGE_PREFIXES):
            continue  # the bridge writes these messages itself (never server text)
        msg = agents_mod.error_message(RuntimeError("internal /oaiproto.path"), code)
        assert generic not in msg and "oaiproto" not in msg
        seen.add(msg)
    # Every listed code has its own message.
    assert len(seen) == len(
        [
            c
            for c in agents_mod.ERROR_MESSAGES
            if c not in agents_mod.spec_mod.OWN_MESSAGE_CODES
            and not c.startswith(agents_mod.spec_mod.OWN_MESSAGE_PREFIXES)
        ]
    )
    busy = agents_mod.error_message(CloudEnvBusyError("x", retry_after=90), "cloud_env_busy")
    assert "90 seconds" in busy and "fork or draft slot" in busy
    unknown = agents_mod.error_message(RuntimeError("secret detail"), "brand_new_code")
    assert "brand_new_code" in unknown and "secret detail" not in unknown and generic not in unknown


class _BusyPool:
    attempts = 0

    def acquire(self, key, **kwargs):
        self.attempts += 1
        # Exercise both retries quickly and preserve the platform's final retry hint.
        retry = 0.01 if self.attempts < 3 else 120
        raise CloudEnvBusyError("server said caas_session_limit_reached", retry_after=retry)

    def release(self, key, **kwargs):
        return {"remote_archive": "not_needed"}

    def managed_slot_busy(self, khash=None):
        return None

    def close(self, **kwargs):
        pass


def test_async_cloud_env_busy_keeps_its_code_message_and_retry(tmp_path, dots):
    a = client(tmp_path, "host", dots)
    pool = _BusyPool()
    a.team.pool_factory = lambda b: pool
    assert not call(a, "spawn", name="cloud", prompt="x", backend="dots", environment="managed")["isError"]
    with long_waits(a):
        ready = call(a, "wait", timeout=30)["structuredContent"]["ready"][0]
    assert pool.attempts == 3
    assert ready["error_code"] == "cloud_env_busy" and ready["retry_after_s"] == 120
    assert "fork or draft slot" in ready["error"]
    assert "bridge_capabilities(slot_only=true)" in ready["error"]
    assert "--draft" not in ready["error"] and "quota" not in ready["error"]
    roster = call(a, "list")["structuredContent"]["agents"][0]
    assert roster["error_code"] == "cloud_env_busy" and roster["retry_after_s"] == 120
    call(a, "close", name="cloud")
    a.close()


def test_managed_spawn_queues_while_another_is_starting_or_recently_closed(tmp_path, dots, monkeypatch):
    from test_fix_f import poll, wait_ready

    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    a = client(tmp_path, "host", dots)
    pool = make_pool(tmp_path, dots.backend, dots.asb)
    a.team.pool_factory = lambda b: pool
    a.team.root.mkdir(parents=True, exist_ok=True)
    row = dict(
        v=1, id="x" * 32, name="first", created_at="2026-12-14", turns=[], turn=1, backend="dots", helpers=["first"],
        workspace="off", timeout=60, requests=[], model="m", effort="low", context_window=None,
        environment={"mode": "managed", "allow_writes": False, "network": False}, status="running", phase="starting",
    )  # fmt: skip
    a.team._own(row)
    a.team._save(row)
    # Observe a real admission attempt while the first worker still owns the slot.
    checked = threading.Event()
    busy = a.team._managed_agent_busy

    def observe():
        held = busy()
        if held:
            checked.set()
        return held

    monkeypatch.setattr(a.team, "_managed_agent_busy", observe)
    queued = call(a, "spawn", name="second", prompt="x", backend="dots", environment="managed")
    assert not queued["isError"] and queued["structuredContent"]["status"] == "queued"
    assert checked.wait(10)
    assert not call(a, "wait", names=["second"], timeout=0)["structuredContent"]["ready"]
    assert not dots.asb.forks
    # A container archived moments ago and not verified stopped may still hold the session.
    now = pool.clock()
    stamp = __import__("datetime").datetime.fromtimestamp(now - 30, __import__("datetime").timezone.utc)
    pool.registry.update(
        "h" * 64,
        lambda _old: {
            "thread_id": "t",
            "status": "archived",
            "archived_at": stamp.isoformat().replace("+00:00", "Z"),
            "container": "stopping",
            "environment": {"mode": "managed"},
        },
    )
    with a.team.lock:
        a.team._path("first").unlink()
    # The scheduler publishes the retry delay only after probing the registry.
    page = poll(a, lambda p: p["ready"] or "retry_after_s" in p["agents"][0], names=["second"], timeout=0.6)
    assert not page["ready"]
    waiting = page["agents"][0]
    assert waiting["status"] == "queued" and 0 < waiting["retry_after_s"] <= 2
    assert not dots.asb.forks
    # Verified deletion frees the reservation without a shared cooldown floor.
    pool.registry.update("h" * 64, lambda old: {**old, "container": "stopped"})
    assert pool.managed_slot_busy() is None
    ready = wait_ready(a, ["second"])
    assert ready and ready[0]["status"] == "completed"
    call(a, "close", name="second")
    a.close()


# --- 5. default effort from the catalog ---


def test_default_effort_comes_from_the_catalog_else_medium(tmp_path, dots):
    write_catalog(tmp_path, [{"slug": "gpt-6.2-astra", "default_reasoning_level": "low"}])
    a = client(tmp_path, "host", dots)
    assert call(a, "spawn", name="cat", prompt="x", backend="dots")["structuredContent"]["effort"] == "low"
    with long_waits(a):
        page = call(a, "wait", timeout=30)["structuredContent"]["ready"][0]
    assert page["requested"] == "gpt-6.2-astra/low (catalog default)"
    assert dots.asb.added[0]["effort"] == "low"
    call(a, "close", name="cat")
    a.close()
    # No catalog: medium.
    bare = tmp_path / "bare"
    bare.mkdir()
    b = client(bare, "host", dots)
    spawned = call(b, "spawn", name="other", prompt="x", backend="dots")["structuredContent"]
    assert spawned["effort"] == "medium" and spawned["effort_source"] == "default medium"
    call(b, "wait", timeout=2)
    call(b, "close", name="other")
    b.close()


def test_unknown_model_and_effort_are_refused_at_spawn_with_the_valid_values(tmp_path, dots):
    write_catalog(
        tmp_path,
        [
            {"slug": "gpt-6.2-astra", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]},
            {"slug": "gpt-6.2-sol"},
        ],
    )
    a = client(tmp_path, "host", dots)
    bad = call(a, "spawn", name="x", prompt="p", backend="dots", model="gpt-0-nonexistent")
    assert bad["isError"] and "Unknown model 'gpt-0-nonexistent'" in bad["structuredContent"]["error"]
    assert "gpt-6.2-astra, gpt-6.2-sol" in bad["structuredContent"]["error"]
    bad = call(a, "spawn", name="x", prompt="p", backend="dots", effort="turbo")
    assert bad["isError"] and "Valid: low, high" in bad["structuredContent"]["error"]
    bad = call(
        a,
        "spawn",
        name="x",
        prompt="p",
        backend="dots",
        effort="low",
        assignments=[dict(name="q", prompt="p", model="nope")],
    )
    assert bad["isError"] and "Unknown model 'nope'" in bad["structuredContent"]["error"]
    assert not call(a, "list")["structuredContent"]["agents"] and not dots.asb.forks
    a.close()


# --- 9, 10. per-assignment settings; ephemeral optional ---


def test_assignments_carry_their_own_model_effort_and_window(tmp_path, dots):
    from test_fix_f import finish_batch

    write_catalog(
        tmp_path,
        [
            {"slug": "gpt-6.2-astra", "default_reasoning_level": "low"},
            {"slug": "gpt-6.2-sol", "default_reasoning_level": "medium"},
        ],
    )
    a = client(tmp_path, "host", dots)
    tasks = [
        dict(name="alpha", prompt="a", effort="high"),
        dict(name="bravo", prompt="b", model="gpt-6.2-sol", context_window=400000, ephemeral=True),
        dict(name="charlie", prompt="c"),
    ]
    spawned = call(a, "spawn", name="team", prompt="common", backend="dots", assignments=tasks)["structuredContent"]
    assert spawned["helper_settings"] == {
        "alpha": {"model": "gpt-6.2-astra", "effort": "high", "context_window": 872000},
        "bravo": {"model": "gpt-6.2-sol", "effort": "medium", "context_window": 272000},
        "charlie": {"model": "gpt-6.2-astra", "effort": "low", "context_window": 872000},
    }
    finish_batch(a, "team")
    ready = call(a, "wait", timeout=0, all=True, verbose=True)["structuredContent"]["ready"][0]
    settings = ready["settings"]
    assert settings["requested"]["charlie"]["model"] == spawned["helper_settings"]["charlie"]["model"]
    assert settings["raw"]["charlie"] == {}
    assert (
        settings["selected_model"]["charlie"],
        settings["selected_effort"]["charlie"],
        settings["resolved_window"]["charlie"],
    ) == (
        "gpt-6.2-astra",
        "low",
        872000,
    )
    by_thread = {x["thread"]: x for x in dots.asb.added}
    sent = {x["text"].splitlines()[-1]: x for x in by_thread.values()}
    assert sent["a"]["effort"] == "high" and sent["a"]["model"] == "gpt-6.2-astra"
    assert sent["b"]["effort"] == "medium" and sent["b"]["model"] == "gpt-6.2-sol"
    assert sent["c"]["effort"] == "low"
    windows = sorted(str(f["config"]) for f in dots.asb.forks)
    assert "{'model_context_window': 272000, 'model_auto_compact_token_limit': 204000}" in windows
    assert windows.count("{'model_context_window': 872000, 'model_auto_compact_token_limit': 654000}") == 2
    call(a, "close", name="team")
    a.close()


def test_ephemeral_is_optional_and_false_is_refused_clearly(tmp_path, dots):
    a = client(tmp_path, "host", dots)
    bad = call(
        a, "spawn", name="x", prompt="p", backend="dots", assignments=[dict(name="a", prompt="p", ephemeral=False)]
    )
    assert bad["isError"] and "ephemeral=false is not supported" in bad["structuredContent"]["error"]
    bad = call(a, "spawn", name="x", prompt="p", backend="dots", ephemeral=False)
    assert bad["isError"] and "ephemeral=false is not supported" in bad["structuredContent"]["error"]
    assert not call(a, "spawn", name="x", prompt="p", backend="dots", assignments=[dict(name="a", prompt="p")])[
        "isError"
    ]
    call(a, "wait", timeout=2)
    call(a, "close", name="x")
    a.close()


# --- 8. compact status ---


def test_full_settings_once_then_a_compact_line_with_timings(tmp_path, dots):
    answer_script(dots.asb, effort_update="high")
    a = client(tmp_path, "host", dots)
    call(a, "spawn", name="solo", prompt="one", backend="dots", effort="high")
    with long_waits(a):
        first = call(a, "wait", timeout=30, verbose=True)["structuredContent"]["ready"][0]
    assert first["settings"]["confirmed"]["solo"]["effort_evidence"] == "configuration_update"
    assert first["confirmed"] == "gpt-6.2-astra/high ok window 828400"
    assert first["duration_ms"] >= 0 and first["completed_at"].endswith("Z")
    call(a, "send", name="solo", message="two")
    with long_waits(a):
        second = call(a, "wait", timeout=30)["structuredContent"]["ready"][0]
    assert "settings" not in second and second["confirmed"] == "gpt-6.2-astra/high ok window 828400"
    assert "duration_ms" in second and "completed_at" in second
    # Reading turn 1 again still gives its full block; the roster never carries it.
    assert "settings" in call(a, "result", name="solo", turn=1)["structuredContent"]
    roster = call(a, "list")["structuredContent"]["agents"][0]
    assert "settings" not in roster and "reported_settings" not in roster
    assert roster["confirmed"] == "gpt-6.2-astra/high ok window 828400"
    assert len(json.dumps(roster)) < 700
    call(a, "close", name="solo")
    a.close()


# --- 7. result files ---


FILES_ANSWER = """Here you go.

=== FILE: pkg/core.py ===
```python
def add(a, b):
    return a + b
```
=== END FILE ===

=== FILE: README.md ===
# Title
=== END FILE ===
trailing prose
"""


def test_extract_files_parses_file_blocks_and_path_fences():
    assert extract_files(FILES_ANSWER) == [
        ("pkg/core.py", "```python\ndef add(a, b):\n    return a + b\n```\n"),
        ("README.md", "# Title\n"),
    ]
    fenced = 'intro\n```python path=src/a.py\nx = 1\n```\n```\nno path\n```\n~~~ file="b c.txt"\nhi\n~~~\n'
    assert extract_files(fenced) == [("src/a.py", "x = 1\n"), ("b c.txt", "hi\n")]
    assert extract_files("no files here") == []


@pytest.mark.parametrize(
    "bad",
    [
        "/etc/passwd",
        "\\\\server\\share\\x",
        "C:/Windows/x",
        "c:x",
        "~/x",
        "../x",
        "a/../../x",
        "a/./b",
        "a//b",
        "CON",
        "nul.txt",
        "dir/aux.py",
        "COM1",
        "trailing.",
        "trailing ",
        "a:stream",
        "a\x01b",
        ".git/hooks/pre-commit",
        "x/.GIT/config",
        "",
    ],
)
def test_unsafe_relative_paths_are_refused(bad):
    with pytest.raises(ResultFileError):
        check_relative(bad)


def test_writer_stays_in_root_never_overwrites_and_reports_hashes(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    w = ResultWriter(root)
    out = w.write("a/b.txt", b"hello")
    assert out == {"path": "a/b.txt", "bytes": 5, "sha256": hashlib.sha256(b"hello").hexdigest()}
    assert (root / "a" / "b.txt").read_bytes() == b"hello"
    with pytest.raises(ResultFileError, match="exists"):
        w.write("a/b.txt", b"other")
    assert (root / "a" / "b.txt").read_bytes() == b"hello"
    assert w.write("a/b.txt", b"other", overwrite=True)["bytes"] == 5
    assert (root / "a" / "b.txt").read_bytes() == b"other"
    with pytest.raises(ResultFileError, match="not a folder"):
        w.write("a/b.txt/c", b"x")
    # All or nothing: one bad path in a set writes nothing.
    with pytest.raises(ResultFileError):
        w.write_many([("ok.txt", "x"), ("../escape.txt", "y")])
    assert not (root / "ok.txt").exists() and not (tmp_path / "escape.txt").exists()
    with pytest.raises(ResultFileError, match="twice"):
        w.write_many([("Dup.txt", "x"), ("dup.txt", "y")])
    with pytest.raises(ResultFileError, match="No files"):
        w.write_many([])
    assert [f["path"] for f in w.write_many([("x/1.txt", "1"), ("x/2.txt", "2")], base="out")] == [
        "out/x/1.txt",
        "out/x/2.txt",
    ]


def _link_dir(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        if os.name != "nt":
            raise
        import _winapi

        _winapi.CreateJunction(str(target), str(link))


def test_links_that_escape_the_root_are_refused(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    try:
        _link_dir(root / "linked", outside)
    except OSError:
        pytest.skip("cannot create a directory link here")
    w = ResultWriter(root)
    with pytest.raises(ResultFileError, match="Links"):
        w.write("linked/x.txt", b"x")
    assert not list(outside.iterdir())
    (outside / "target.txt").write_text("keep", encoding="utf-8")
    try:
        os.symlink(outside / "target.txt", root / "file-link.txt")
    except OSError:
        return
    with pytest.raises(ResultFileError, match="Links"):
        w.write("file-link.txt", b"x", overwrite=True)
    assert (outside / "target.txt").read_text(encoding="utf-8") == "keep"


def test_agent_result_saves_and_extracts_under_the_result_root(tmp_path, dots):
    def script(thread, turn, text):
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=FILES_ANSWER), done(thread, turn)]

    dots.asb.script = script
    project = tmp_path / "project"
    project.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    server = McpDispatcher(
        resolve_profile(codex_home=home),
        client_factory=lambda ctx: dots,
        tool_set="workers",
        max_wait_seconds=2,
        result_root=project,
    )
    server.handle_message({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "t", "version": "1"}}})
    call(server, "spawn", name="gen", prompt="write it", backend="dots")
    call(server, "wait", timeout=2)
    saved = call(server, "result", name="gen", save_to="answers/gen.md")
    sc = saved["structuredContent"]
    assert not saved["isError"] and sc["text_omitted"] and "text" not in sc
    assert sc["written"][0]["path"] == "answers/gen.md" and sc["written"][0]["bytes"] == len(FILES_ANSWER.encode())
    assert (project / "answers" / "gen.md").read_text(encoding="utf-8") == FILES_ANSWER
    assert "FILE:" not in saved["content"][0]["text"] and "answers/gen.md" in saved["content"][0]["text"]
    again = call(server, "result", name="gen", save_to="answers/gen.md")
    assert again["isError"] and again["structuredContent"]["code"] == "result_file_refused"
    ex = call(server, "result", name="gen", extract_files=True, dest="src")["structuredContent"]
    assert [w["path"] for w in ex["written"]] == ["src/pkg/core.py", "src/README.md"]
    core = (project / "src" / "pkg" / "core.py").read_bytes()
    assert core == b"```python\ndef add(a, b):\n    return a + b\n```\n"
    assert ex["written"][0]["sha256"] == hashlib.sha256(core).hexdigest()
    for bad in (dict(save_to="../x.md"), dict(save_to=str(tmp_path / "abs.md")), dict(extract_files=True, dest="..")):
        res = call(server, "result", name="gen", **bad)
        assert res["isError"] and res["structuredContent"]["code"] == "result_file_refused"
    assert not (tmp_path / "x.md").exists() and not (tmp_path / "abs.md").exists()
    assert call(server, "result", name="gen", extract_files=True, dest="src")["isError"]
    assert not call(server, "result", name="gen", extract_files=True, dest="src", overwrite=True)["isError"]
    call(server, "close", name="gen")
    server.close()
    # Without a result root (the HTTP transport's default) saving is refused.
    (tmp_path / "home2").mkdir()
    no_root = client(tmp_path / "home2", "t", dots)
    call(no_root, "spawn", name="gen", prompt="write it", backend="dots")
    call(no_root, "wait", timeout=2)
    assert "disabled" in call(no_root, "result", name="gen", save_to="x.md")["structuredContent"]["error"]
    call(no_root, "close", name="gen")
    no_root.close()


def test_mcp_cli_passes_the_result_root(tmp_path, monkeypatch):
    from dot_bridge import cli

    seen = {}

    def fake_run(dispatcher, **kw):
        seen["root"] = dispatcher.team.result_root
        return 0

    monkeypatch.setattr(cli, "run_stdio_server", fake_run)
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    assert cli.main(["--codex-home", str(home), "mcp", "--tool-set", "workers"]) == 0
    assert Path(seen["root"]).resolve() == tmp_path.resolve()
    assert cli.main(["--codex-home", str(home), "mcp", "--tool-set", "workers", "--result-root", str(home)]) == 0
    assert Path(seen["root"]) == home


# --- 11. the cloud worker environment config ---


class SetupAsb(EnvAsb):
    def _exec(self, fs, argv, req):
        if argv[:2] == ["sh", "-c"] and "cw-session-start" in argv[2]:
            self.execs.append(argv)
            return {
                "exit_code": 0,
                "stdout": "tailnet: backend=NeedsLogin\nsudo: none\nSESSION_START=done\n",
                "stderr": "",
            }
        return super()._exec(fs, argv, req)


def _managed_team(tmp_path, monkeypatch, resolver):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setattr("dot_bridge.agents.CONTAINER_STOP_WAIT_S", 5.0)
    asb = SetupAsb()
    answer_script(asb)
    bundle = make_bundle(asb)
    bundle.backend = computers_backend({"environment_id": "pc-env"})
    a = client(tmp_path, "host", bundle)
    pool = make_pool(tmp_path, bundle.backend, asb)
    pool.env_config_resolver = resolver
    a.team.pool_factory = lambda b: pool
    return a, asb, pool


def test_managed_workers_fork_onto_the_cloud_worker_config_with_its_start_skill(tmp_path, monkeypatch):
    boots = []
    monkeypatch.setattr(
        cloud_worker_env,
        "bootstrap",
        lambda asb, env_id, **kw: boots.append(env_id) or {"state": "current", "exit_code": 0, "seconds": 2.9},
    )
    named = cloud_worker_env.Resolution("asenvcfg_mine", "/workspace", "default:named", name="dot-bridge cloud worker")
    a, asb, pool = _managed_team(tmp_path, monkeypatch, lambda asb, home: named)
    assert not call(a, "spawn", name="cloud", prompt="build", backend="dots", environment="managed")["isError"]
    with long_waits(a):
        ready = call(a, "wait", timeout=30, verbose=True)["structuredContent"]["ready"][0]
    assert asb.forks[0]["environments"] == [
        {"managed": {"environment_config_id": "asenvcfg_mine", "cwd": "/workspace"}}
    ]
    cfg = ready["settings"]["confirmed"]["cloud"]["environment_config"]
    assert cfg["source"] == "default:named" and cfg["name"] == "dot-bridge cloud worker" and cfg["fallback"] is False
    assert "asenvcfg_mine" not in json.dumps(ready)
    instructions = asb.added[0]["developer_instructions"]
    assert "cw-session-start" in instructions and "~/.agents/skills/cloud-worker-ops/SKILL.md" in instructions
    assert "~/.agents/skills/tailbridge/SKILL.md" in instructions and "/workspace/AGENTS.md" in instructions
    setup = ready["environment_setup"]
    assert boots == [next(iter(asb.container_of.values()))]
    assert setup["bootstrap"] == {"state": "current", "exit_code": 0, "seconds": 2.9}
    assert (
        setup["session_start"]["state"] == "done" and "tailnet: backend=NeedsLogin" in setup["session_start"]["status"]
    )
    # The safety net runs after the first turn only.
    call(a, "send", name="cloud", message="again")
    with long_waits(a):
        assert "environment_setup" not in call(a, "wait", timeout=30)["structuredContent"]["ready"][0]
    assert len(boots) == 1
    call(a, "close", name="cloud")
    pool.close()
    a.close()


def test_failed_config_lookup_cannot_authorize_a_fork(tmp_path, monkeypatch):
    def broken(asb, home):
        raise RuntimeError("lookup exploded")

    a, asb, pool = _managed_team(tmp_path, monkeypatch, broken)
    try:
        failure = call(a, "spawn", name="cloud", prompt="build", backend="dots", environment="managed")
        assert failure["structuredContent"]["error_code"] == "cloud_env_config_error"
        assert not asb.forks and not a.team._path("cloud").exists()
    finally:
        a.close()
        pool.close()


def test_missing_required_config_refuses_before_fork(tmp_path, monkeypatch):
    def missing(asb, home):
        return cloud_worker_env.resolve(asb, home, environ={cloud_worker_env.ENV_OVERRIDE: "absent"}, use_cache=False)

    monkeypatch.setattr(cloud_worker_env.ConfigService, "find_named", lambda self, name: [])
    a, asb, pool = _managed_team(tmp_path, monkeypatch, missing)
    try:
        refused = call(a, "spawn", name="cloud", prompt="build", backend="dots", environment="managed")
        assert refused["structuredContent"]["error_code"] == "cloud_env_config_error"
        assert not asb.forks
    finally:
        a.close()
        pool.close()


def test_resolution_names_the_config_it_found(tmp_path):
    from test_cloud_worker_env import FakeAsb, ready_config

    cfg = ready_config(id="asenvcfg_x")
    res = cloud_worker_env.resolve(FakeAsb([cfg]), tmp_path, environ={}, use_cache=False)
    assert res.source == "default:named"
    assert res.public()["name"] == "dot-bridge cloud worker" and res.public()["config"] != cfg["id"]


# --- 11. tailbridge pin and fallback ---


def test_tailbridge_pins_match_the_cloud_worker_pins_file():
    pins = {r["name"]: r for r in cloud_worker_env.load_sources().pins}
    assert (pins["tailbridge"]["version"], pins["tailbridge"]["sha256"]) == (
        tw.TAILBRIDGE_PINNED_REF,
        tw.TAILBRIDGE_PINNED_SHA256,
    )
    fb = pins["tailbridge-fallback"]
    assert (fb["version"], fb["sha256"]) == (tw.TAILBRIDGE_FALLBACK_PINNED_REF, tw.TAILBRIDGE_FALLBACK_PINNED_SHA256)
    cfg = tw.TailnetConfig()
    assert (
        cfg.fallback[0] == tw.TAILBRIDGE_FALLBACK_PINNED_REF
        and cfg.public()["tailbridge"]["fallback"] == "c8deb01374ef"
    )
    assert tw.TailnetConfig(fallback_commit=None, fallback_sha256=None).fallback is None
    with pytest.raises(ValidationError):
        tw.TailnetConfig(fallback_commit="a" * 40, fallback_sha256=None)


def _bash() -> str | None:
    bash = shutil.which("bash")
    if os.name == "nt":
        # System32's bash.exe is a WSL launcher. Use the MSYS tools from this Git installation.
        git = shutil.which("git.exe")
        if git:
            for root in Path(git).parents:
                candidate = root / "usr/bin/bash.exe"
                if candidate.is_file():
                    bash = str(candidate)
                    break
    if not bash:
        return None
    probe = subprocess.run(
        [bash, "-c", "PATH=/usr/bin:/bin; command -v sha256sum"], capture_output=True, text=True, check=False
    )
    return bash if probe.returncode == 0 else None


@pytest.mark.skipif(_bash() is None, reason="needs bash with sha256sum")
@pytest.mark.parametrize("primary_ok", [True, False])
def test_install_script_uses_the_fallback_only_when_the_primary_fails(tmp_path, primary_ok):
    bash = _bash()
    home, fake = tmp_path / "home", tmp_path / "bin"
    home.mkdir()
    fake.mkdir()
    body = (
        b"#!/bin/sh\ncase $2 in status) echo backend=NeedsLogin;; esac\nexit 0\n"
        b"# --derp-ws-stock TAILBRIDGE_ID_HELPER\n"
    )
    digest = hashlib.sha256(body).hexdigest()
    (tmp_path / "tb").write_bytes(body)
    (fake / "curl").write_text(
        "#!/bin/sh\n"
        'out=""; url=""\n'
        "while [ $# -gt 0 ]; do\n"
        "  case $1 in -o) out=$2; shift;; -w) echo 200; exit 0;; http*) url=$1;; esac; shift\n"
        "done\n"
        f'case $url in *primary*) [ "{int(primary_ok)}" = 1 ] || exit 22;; esac\n'
        f'cp "{(tmp_path / "tb").as_posix()}" "$out"\n',
        encoding="utf-8",
        newline="\n",
    )
    (fake / "setsid").write_text('#!/bin/sh\n[ "$1" = -w ] && shift\n[ "$1" = -f ] && shift\nexec "$@"\n', newline="\n")
    for f in fake.iterdir():
        f.chmod(0o755)
    # Set the path inside Bash after MSYS has translated the inherited Windows PATH.
    # Refuse to run unless both commands resolve to our fixtures.
    env = {**os.environ, "HOME": home.as_posix(), "FIXTURE_BIN": fake.as_posix()}
    prelude = r"""
export PATH=/usr/bin:/bin
if command -v cygpath >/dev/null; then
    FIXTURE_BIN=$(cygpath -u "$FIXTURE_BIN")
    HOME=$(cygpath -u "$HOME")
fi
export PATH="$FIXTURE_BIN:/usr/bin:/bin"
for name in curl setsid; do
    [ "$(command -v "$name")" = "$FIXTURE_BIN/$name" ] || exit 91
done
"""
    args = ["https://x/primary/tailbridge", digest, "dot-x", "tag:t", "", "1", "https://x/fallback/tailbridge", digest]
    res = subprocess.run(
        [bash, "-c", prelude + tw.INSTALL_SCRIPT, "dtn", *args], capture_output=True, text=True, env=env, check=False
    )
    lines = dict(ln.split("=", 1) for ln in res.stdout.splitlines() if "=" in ln)
    assert lines.get("PIN") == ("primary" if primary_ok else "fallback"), res.stdout + res.stderr
    assert ("PRIMARY_FAILED" in lines) is (not primary_ok)
    if not primary_ok:
        assert lines["PRIMARY_FAILED"] == "download"


def test_join_reports_the_fallback_pin(tmp_path, monkeypatch):
    from test_tailnet_worker import FakeApi, FakePc, NodeAsb, seed_worker

    from dot_bridge.cloud_env import thread_environment_id

    # Environment verification has its own tests (test_orchestrator_leftovers.py).
    monkeypatch.setattr(tw, "verified_environment_id", lambda asb, backend, tid: thread_environment_id(asb, tid))

    api, pc = FakeApi(), FakePc()
    asb = NodeAsb(api, pc)
    real = asb._exec

    def exec_(fs, argv, req):
        out = real(fs, argv, req)
        if argv[:2] == ["sh", "-c"] and argv[2] == tw.INSTALL_SCRIPT:
            assert argv[-2].endswith(f"/{tw.TAILBRIDGE_FALLBACK_PINNED_REF}/scripts/tailbridge")
            out = {**out, "stdout": out["stdout"] + "PRIMARY_FAILED=checksum\nPIN=fallback\n"}
        return out

    asb._exec = exec_
    oauth = tmp_path / "oauth.txt"
    oauth.write_text("client_id=a\nclient_secret=b\n", encoding="utf-8")
    workers = tw.TailnetWorkers(
        tmp_path, asb, tw.TailnetConfig(oauth_file=oauth), api_factory=lambda cfg: api, pc=pc, sleep=lambda s: None
    )
    khash = seed_worker(tmp_path, asb)
    view = workers.join(khash)
    assert view["tailbridge"] == tw.TAILBRIDGE_FALLBACK_PINNED_REF[:12] and view["tailbridge_pin"] == "fallback"
    assert view["primary_failed"] == "checksum"


# --- round 2: container start failures, batches, worker limit, wait cap ---


def test_a_container_that_never_started_is_cloud_env_busy_not_success(tmp_path, monkeypatch):
    a, asb, pool = _managed_team(tmp_path, monkeypatch, lambda asb, home: cloud_worker_env.Resolution(
        "asenvcfg_base", "/workspace", "default:base"))  # fmt: skip

    def script(thread, turn, text):
        return [
            notif(
                "turnCompleted",
                threadId=thread,
                turn={"id": turn, "status": "TURN_STATUS_FAILED", "error": {"message": "caas_session_limit_reached"}},
            ),
        ]

    asb.script = script
    # This terminal server error arrives after admission, so automatic replay is unsafe.
    retries = Mock(return_value=180)
    monkeypatch.setattr("dot_bridge.container_lock.ContainerLock.note_refused", retries)
    monkeypatch.setattr("dot_bridge.container_lock.ContainerLock.cooldown_left", lambda self: 0)
    monkeypatch.setattr(pool, "managed_slot_busy", lambda *args: None)
    from test_fix_f import wait_ready

    call(a, "spawn", name="cloud", prompt="build", backend="dots", environment="managed")
    (ready,) = wait_ready(a, ["cloud"])
    assert (
        ready["status"] == "failed" and ready["error_code"] == "cloud_env_busy" and 30 <= ready["retry_after_s"] <= 600
    )
    assert "fork or draft slot" in ready["error"]
    assert "bridge_capabilities(slot_only=true)" in ready["error"] and "--draft" not in ready["error"]
    assert ready["remote_turn_created"] and not ready["retry_safe"]
    assert len(asb.added) == len(asb.forks) == len(asb.archived) == 1
    call(a, "close", name="cloud")
    pool.close()
    a.close()


def test_a_worker_that_quotes_the_error_after_real_container_work_is_not_misread(tmp_path, monkeypatch):
    a, asb, pool = _managed_team(
        tmp_path,
        monkeypatch,
        lambda asb, home: cloud_worker_env.Resolution("asenvcfg_base", "/workspace", "default:base"),
    )
    quote = "The log said caas_session_limit_reached."
    asb.script = lambda thread, turn, text: [
        notif("itemCompleted", threadId=thread, turnId=turn, item={"commandExecution": {"command": "ls"}}),
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=quote),
        done(thread, turn),
    ]
    try:
        call(a, "spawn", name="cloud", prompt="build", backend="dots", environment="managed")
        with long_waits(a):
            ready = call(a, "wait", timeout=30)["structuredContent"]["ready"][0]
        assert ready["status"] == "completed" and ready["text"] == quote
        assert len(asb.added) == 1 and not asb.archived
    finally:
        call(a, "close", name="cloud")
        pool.close()
        a.close()


def test_batch_assignments_are_addressable_on_their_own(tmp_path, dots):
    a = client(tmp_path, "host", dots)
    tasks = [dict(name=n, prompt="task " + n) for n in ("r2-a", "r2-b")]
    assert not call(a, "spawn", name="batch", prompt="common", backend="dots", assignments=tasks)["isError"]
    with long_waits(a):
        page = call(a, "wait", timeout=30, all=True)["structuredContent"]["ready"][0]
    assert [(r["name"], r["total_chars"], r["status"]) for r in page["assignments"]] == [
        ("r2-a", 20, "completed"),
        ("r2-b", 20, "completed"),
    ]
    assert all({"confirmed", "duration_ms", "completed_at"} <= set(r) for r in page["assignments"])
    one = call(a, "result", name="r2-b")["structuredContent"]
    assert one["name"] == "r2-b" and one["batch"] == "batch" and one["text"] == "answer to: task r2-b"
    assert list(one["settings"]["confirmed"]) == ["r2-b"]
    # A follow-up to one assignment runs on that worker only and keeps the others' references.
    before = len(dots.asb.added)
    assert not call(a, "send", name="r2-a", message="only you")["isError"]
    with long_waits(a):
        follow = call(a, "wait", timeout=30)["structuredContent"]["ready"][0]
    assert len(dots.asb.added) == before + 1 and follow["text"] == "answer to: only you"
    assert follow["name"] == "r2-a" and follow["batch"] == "batch" and follow["completion_id"].endswith(":r2-a")
    assert call(a, "result", name="r2-a")["structuredContent"]["text"] == "answer to: only you"
    assert call(a, "result", name="r2-b")["structuredContent"]["turn"] == 1
    assert call(a, "result", name="r2-b", turn=2)["isError"]
    # Names are one namespace.
    clash = call(a, "spawn", name="r2-a", prompt="x", backend="dots")
    assert clash["isError"] and clash["structuredContent"]["code"] == "name_in_use"
    clash = call(a, "spawn", name="new", prompt="x", backend="dots", assignments=[dict(name="batch", prompt="y")])
    assert clash["isError"] and clash["structuredContent"]["code"] == "name_in_use"
    closed = call(a, "close", name="r2-a")
    assert not closed["isError"] and closed["structuredContent"]["status"] == "closed"
    assert call(a, "result", name="r2-b")["structuredContent"]["turn"] == 1
    assert call(a, "close", name="batch")["structuredContent"]["remote_archive"] == "confirmed"
    a.close()


def test_the_running_limit_counts_workers_not_spawns(tmp_path, dots):
    gate = threading.Event()
    real = dots.asb.script

    def slow(thread, turn, text):
        gate.wait(10)
        return real(thread, turn, text)

    dots.asb.script = slow
    a = client(tmp_path, "host", dots)
    four = [dict(name=f"w{i}", prompt="p") for i in range(4)]
    three = [dict(name=f"v{i}", prompt="p") for i in range(3)]
    assert not call(a, "spawn", name="b1", prompt="x", backend="dots", assignments=four)["isError"]
    assert not call(a, "spawn", name="b2", prompt="x", backend="dots", assignments=three)["isError"]
    assert agents_mod.MAX_RUNNING_WORKERS == 8
    over = call(
        a,
        "spawn",
        name="b3",
        prompt="x",
        backend="dots",
        assignments=[dict(name="u0", prompt="p"), dict(name="u1", prompt="p")],
    )
    assert over["isError"] and over["structuredContent"]["code"] == "busy"
    assert "reserved 7 of 8 slots" in over["structuredContent"]["error"]
    assert not call(a, "spawn", name="b4", prompt="x", backend="dots")["isError"]
    gate.set()
    for _ in range(20):
        if not a.team.jobs:
            break
        call(a, "wait", timeout=1, all=True)
    for n in ("b1", "b2", "b4"):
        call(a, "close", name=n)
    a.close()


def test_a_long_wait_reports_the_cap(tmp_path, dots):
    a = client(tmp_path, "host", dots)  # max_wait_seconds=2
    out = call(a, "wait", timeout=240)["structuredContent"]
    assert out["code"] == "validation_error" and "0 and 2" in out["error"]
    assert "capped_at_s" not in call(a, "wait", timeout=1)["structuredContent"]
    a.close()


def test_interrupt_does_not_claim_an_archive_and_own_adopt_says_so(tmp_path, dots):
    gate = threading.Event()
    real = dots.asb.script
    dots.asb.script = lambda thread, turn, text: (gate.wait(10), real(thread, turn, text))[1]
    a = client(tmp_path, "host", dots)
    call(a, "spawn", name="solo", prompt="long", backend="dots")
    stopped = call(a, "send", name="solo", message="instead", interrupt=True)["structuredContent"]
    assert stopped["status"] == "stopping" and "remote_archive" not in stopped and stopped["follow_up"] == "queued"
    gate.set()
    assert call(a, "adopt", name="solo")["structuredContent"]["note"].startswith("Already yours")
    for _ in range(10):
        if not a.team.jobs:
            break
        call(a, "wait", timeout=1, all=True)
    call(a, "close", name="solo")
    a.close()


def test_empty_and_non_empty_answers_both_stay_in_structured_content(tmp_path, dots):
    from dot_bridge.mcp_stdio import _answer_content

    for text in ("", "non-empty answer"):
        structured = {
            "name": "x",
            "turn": 1,
            "status": "interrupted",
            "total_chars": len(text),
            "next_offset": None,
            "text": text,
        }
        content = _answer_content("worker_result", structured)
        assert structured["text"] == text
        if text:
            assert content[0]["text"] == text and content[1]["text"].startswith("[worker_result] name=x")
        else:
            assert json.loads(content[0]["text"])["text"] == ""
