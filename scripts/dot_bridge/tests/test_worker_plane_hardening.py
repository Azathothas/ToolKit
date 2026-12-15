# SPDX-License-Identifier: 0BSD
"""Worker plane hardening (TOOL-57 review): unadvertised tools, leaks and the janitor, registry
failures and recovery, admission, Attach stream lifetime, fork point, UpdateConfig fallbacks,
source discovery fallbacks and time handling."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from filelock import Timeout
from test_worker_plane import FakeAsb, FakeBackend, done, make_pool, notif, tool_req

from dot_bridge.asb import AsbTurnDriver
from dot_bridge.errors import AsbRpcError, BackendError, BridgeError, RpcUnavailableError
from dot_bridge.provider_bridge import BindingStore
from dot_bridge.worker_plane import (
    ROOT_THREAD_SOURCES,
    WorkerRegistry,
    _parse_iso,
    key_hash,
)


def drain(handle, timeout: float = 5.0) -> list:
    return list(handle.events(timeout=timeout))


def wait_for(cond, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


@pytest.fixture
def fakes(tmp_path: Path):
    asb, backend = FakeAsb(), FakeBackend()
    pool = make_pool(
        tmp_path, backend, asb, source_originators=("orbit_cca", "orbit_cca_web"), update_config_backoff_s=0
    )
    yield pool, asb, backend
    pool.close()


TOOLS = [
    {"type": "function", "name": "exec_command", "parameters": {"type": "object"}},
    {"type": "namespace", "name": "web", "tools": [{"type": "function", "name": "fetch"}]},
]


# --- M1: unadvertised tool calls ---


def test_unadvertised_tool_call_is_refused_to_the_worker_and_never_reaches_the_client(fakes):
    pool, asb, _ = fakes
    asb.script = lambda thread, turn, text: [
        tool_req(thread, turn, "bad", "local__delete_everything", {}),
        tool_req(thread, turn, "bad-ns", "fetch", {}, ns="local__other"),
        tool_req(thread, turn, "ok", "local__exec_command", {"cmd": "ls"}),
    ]
    asb.on_tool = lambda thread, turn, rid, out, ok: [done(thread, turn)] if rid == "ok" else []
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=TOOLS, developer_instructions=None)
    handle = session.start_turn("go", model="m", effort=None)
    calls = [e.tool_call for e in drain(handle) if e.type == "tool_call"]
    assert [c.name for c in calls] == ["exec_command"]
    refused = {rid: (ok, out) for rid, ok, out in asb.responses}
    for rid in ("bad", "bad-ns"):
        ok, out = refused[rid]
        assert ok is False and json.loads(out)["error"]["code"] == "tool_not_advertised"
    handle.submit_tool_output("ok", "a.txt")
    assert drain(handle)[-1].type == "completed"
    assert session.confirmed["tool_not_advertised"] == ["local__delete_everything", "fetch"]


def test_adopted_worker_with_a_new_tool_list_refuses_tools_it_no_longer_offers(tmp_path):
    asb, backend = FakeAsb(), FakeBackend()
    first = make_pool(tmp_path, backend, asb, source_originators=("orbit_cca",))
    first.acquire("conv", model="m", effort=None, context_window=None, tools=TOOLS, developer_instructions=None)
    first.close(keep_adoptable=True)
    second = make_pool(tmp_path, backend, asb, source_originators=("orbit_cca",))
    try:
        asb.script = lambda thread, turn, text: [
            tool_req(thread, turn, "old", "local__exec_command", {}),
            done(thread, turn),
        ]
        # The new request offers no tools at all: the adopted table is empty, so every call is refused.
        adopted = second.acquire(
            "conv", model="m", effort=None, context_window=None, tools=[], developer_instructions=None
        )
        events = drain(adopted.start_turn("go", model="m", effort=None))
        assert not [e for e in events if e.type == "tool_call"]
        assert asb.responses[-1][:2] == ("old", False)
    finally:
        second.close()


def test_missing_namespace_resolves_only_an_unambiguous_advertised_name(fakes):
    pool, _, _ = fakes
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=TOOLS, developer_instructions=None)
    assert session._resolve_tool("fetch", None) == ("fetch", "web", "function")
    with pytest.raises(BridgeError) as err:
        session._resolve_tool("local__fetch", "local__web")
    assert err.value.code == "tool_not_advertised"


# --- M2: release on close, eviction, binding eviction, janitor ---


def test_pool_close_archives_bound_workers_by_default(tmp_path):
    asb, backend = FakeAsb(), FakeBackend()
    pool = make_pool(tmp_path, backend, asb, source_originators=("orbit_cca",))
    a = pool.acquire("a", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    b = pool.acquire("b", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    assert pool.close() == {"archived": 2, "failed": 0, "detached": 0}
    assert {a.thread_id, b.thread_id} <= set(asb.archived)
    rows = json.loads((tmp_path / ".dot_bridge" / "workers" / "registry.json").read_text(encoding="utf-8"))
    assert {r["status"] for r in rows["workers"].values()} == {"archived"}


def test_janitor_archives_dead_owner_rows_bounded_and_managed_rows_sooner(tmp_path):
    asb, backend = FakeAsb(), FakeBackend()
    registry = WorkerRegistry(tmp_path / ".dot_bridge" / "workers")
    registry.root.mkdir(parents=True)
    now = time.time()

    def row(tid: str, age_s: float, env: str | None = None) -> dict[str, Any]:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - age_s))
        out = {"thread_id": tid, "status": "idle", "owner": None, "last_used_at": stamp, "origin": "fork"}
        if env:
            out["environment"] = {"mode": env}
        return out

    registry.save(
        {
            "old1": row("t-old1", 90000),
            "old2": row("t-old2", 90000),
            "old3": row("t-old3", 90000),
            "fresh": row("t-fresh", 60),
            "managed": row("t-managed", 3600, "managed"),
            "future": row("t-future", -7200),
            "gone": {**row("t-gone", 200000), "status": "archived", "archived_at": row("x", 200000)["last_used_at"]},
        }
    )
    pool = make_pool(tmp_path, backend, asb, source_originators=("orbit_cca",))
    try:
        assert "t-gone" not in {r["thread"] for r in pool.list_registry(show_ids=True)}  # pruned at pool start
        first = pool.janitor_pass(limit=2)
        assert first["archived"] == 2 and first["deferred"] >= 1
        second = pool.janitor_pass(limit=8)
        assert first["archived"] + second["archived"] == 4
        assert set(asb.archived) == {"t-old1", "t-old2", "t-old3", "t-managed"}
        # A stamp in the future (clock stepped back) never ages a row.
        assert second["clock_skew"] == 1
        assert pool.last_janitor["archived"] == second["archived"]
    finally:
        pool.close()


def test_janitor_thread_runs_and_stops_with_the_pool(tmp_path):
    asb, backend = FakeAsb(), FakeBackend()
    pool = make_pool(tmp_path, backend, asb, source_originators=("orbit_cca",), janitor_interval_s=0.05)
    assert wait_for(lambda: bool(pool.last_janitor))
    janitor = pool._janitor
    pool.close()
    assert janitor is not None and not janitor.is_alive()


def test_binding_evicted_from_memory_is_still_swept(tmp_path, monkeypatch):
    from dot_bridge import provider_bridge

    monkeypatch.setattr(provider_bridge, "MAX_MEMORY_BINDINGS", 2)
    clock = [1000.0]
    store = BindingStore(tmp_path, clock=lambda: clock[0])
    bindings = [store.create(f"k{i}", "one_shot", "s") for i in range(4)]
    clock[0] += 10**6
    idle_keys = {b.key for b in store.idle(clock[0])}
    assert idle_keys == {b.key for b in bindings}
    store.forget(bindings[0])
    assert bindings[0].key not in {b.key for b in store.idle(clock[0])}
    # An evicted binding asked for again comes back from memory, not a duplicate.
    assert store.get("k1") is bindings[1]


# --- M3: registry write failure, backup and recovery ---


def test_registry_write_failure_after_fork_archives_it_and_frees_the_slot(fakes, monkeypatch):
    pool, asb, _ = fakes
    real = pool.registry.update

    def failing(khash, fn):
        raise Timeout("registry.lock")

    monkeypatch.setattr(pool.registry, "update", failing)
    with pytest.raises(BridgeError) as err:
        pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    assert err.value.code == "registry_unavailable"
    assert err.value.details["remote_archive"] == "confirmed"
    assert asb.archived == ["fork-1"] and pool._reserved == 0 and pool.get("k") is None
    monkeypatch.setattr(pool.registry, "update", real)
    assert pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)


def test_corrupt_registry_is_quarantined_and_restored_from_the_last_good_backup(fakes, tmp_path, caplog):
    pool, _, _ = fakes
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    root = tmp_path / ".dot_bridge" / "workers"
    (root / "registry.json").write_text("{ torn write", encoding="utf-8")
    rows = pool.list_registry(show_ids=True)
    assert [r["thread"] for r in rows] == [session.thread_id]
    assert list(root.glob("registry.corrupt-*.json"))
    assert pool.registry.recovered and "restored" in caplog.text
    # Without a backup the damage is refused, never papered over.
    (root / "registry.json").write_text("[]", encoding="utf-8")
    (root / "registry.json.bak").unlink()
    with pytest.raises(BridgeError) as err:
        pool.list_registry()
    assert err.value.code == "invalid_registry"


def test_newer_registry_version_is_refused_and_left_in_place(tmp_path):
    root = tmp_path / ".dot_bridge" / "workers"
    root.mkdir(parents=True)
    newer = json.dumps({"schema_version": 99, "workers": {}})
    (root / "registry.json").write_text(newer, encoding="utf-8")
    (root / "registry.json.bak").write_text(json.dumps({"schema_version": 1, "workers": {}}), encoding="utf-8")
    with pytest.raises(BridgeError) as err:
        make_pool(tmp_path, FakeBackend(), FakeAsb())
    assert err.value.code == "invalid_registry"
    assert (root / "registry.json").read_text(encoding="utf-8") == newer
    assert not list(root.glob("registry.corrupt-*"))


# --- M8: admission ---


def test_spares_and_tool_paused_turns_do_not_count_against_max_workers(tmp_path):
    asb, backend = FakeAsb(), FakeBackend()
    asb.script = lambda thread, turn, text: [tool_req(thread, turn, "r", "local__exec_command", {})]
    pool = make_pool(tmp_path, backend, asb, source_originators=("orbit_cca",), max_workers=1, spares=1)
    try:
        main = pool.acquire(
            "main", model="m", effort=None, context_window=None, tools=TOOLS, developer_instructions=None
        )
        assert wait_for(lambda: pool.spare_status()["ready"].get("default") == 1)
        handle = main.start_turn("spawn helpers", model="m", effort=None)
        assert drain(handle)[0].type == "tool_call" and main.awaiting_tools
        # The main agent waits on its client tool: a sub-agent worker is admitted beside it.
        sub = pool.acquire("sub", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
        assert sub.thread_id != main.thread_id
        asb.script = lambda thread, turn, text: []
        sub.start_turn("work", model="m", effort=None)
        with pytest.raises(BridgeError) as full:
            pool.acquire("third", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
        assert full.value.code == "busy"
    finally:
        pool.close()


# --- M9: Attach stream lifetime ---


class _Resp:
    def __init__(self) -> None:
        self.closed = threading.Event()

    def close(self) -> None:
        self.closed.set()


def test_attach_stream_is_closed_when_the_turn_completes(fakes):
    _, asb, _ = fakes
    responses: list[_Resp] = []
    real_attach = asb.attach

    def attach(tid, *, on_response=None, **kw):
        resp = _Resp()
        responses.append(resp)
        if on_response:
            on_response(resp)
        yield from real_attach(tid, **kw)

    asb.attach = attach
    driver = AsbTurnDriver(asb, "t")
    driver.start("x", model="m", effort=None)
    assert drain(driver)[-1].type == "completed"
    assert responses and all(r.closed.wait(2) for r in responses)


def test_stream_end_during_a_tool_pause_reattaches_only_after_the_output_is_sent(fakes):
    pool, asb, _ = fakes
    asb.script = lambda thread, turn, text: [tool_req(thread, turn, "r", "local__exec_command", {}), None]
    asb.on_tool = lambda thread, turn, rid, out, ok: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="done"),
        done(thread, turn),
    ]
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=TOOLS, developer_instructions=None)
    handle = session.start_turn("go", model="m", effort=None)
    assert drain(handle)[0].type == "tool_call"
    assert wait_for(lambda: handle.signals.get("reattach_deferred") == 1)
    time.sleep(0.3)
    # No re-attach (and no history replay) while the client tool runs.
    assert asb.attach_count == 1 and "reattached" not in handle.signals
    handle.submit_tool_output("r", "ok")
    events = drain(handle)
    assert events[-1].type == "completed" and handle.text == "done"
    assert asb.attach_count == 2 and handle.signals["reattached"] == 1


# --- fork point ---


def test_first_turn_is_found_across_listturns_pages(fakes):
    pool, asb, _ = fakes
    asb.turns[asb_src := "src-orbit-a"] = 130  # more than one page, newest first
    sources = pool.discover_sources(refresh=True)
    src = next(s for s in sources if s.thread_id == asb_src)
    assert src.turn_count == 130 and src.first_turn_id == asb_src + "-t0"
    calls = [c for c in asb.list_turns_calls if c["thread"] == asb_src]
    assert len(calls) == 2 and calls[0]["sort"] == "asc" and calls[1]["cursor"] == "100"


def test_fork_that_inherits_more_than_one_turn_is_archived_and_the_next_source_used(fakes):
    pool, asb, _ = fakes
    real_fork = asb.fork_thread

    def fork(tid, **kw):
        res = real_fork(tid, **kw)
        if tid == "src-orbit-a":
            # lastTurnId ignored: the fork carries the source's whole history.
            asb.turns[res["thread"]["id"]] = 3
        return res

    asb.fork_thread = fork
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    assert asb.archived == ["fork-1"] and session.thread_id == "fork-2"
    assert session.confirmed["fork_inherited_turns"] == 0 and "inherited_turns" not in session.confirmed
    outcome = json.loads((pool.root / "strategies.json").read_text(encoding="utf-8"))["outcomes"]["fork"]
    assert outcome["outcome"] == "ok"


# --- UpdateConfig ---


def test_update_config_retries_then_reports_the_path(fakes):
    pool, asb, _ = fakes
    failures = [AsbRpcError("transient", status_code=503)]
    real = asb.update_config

    def flaky(tid, **kw):
        if failures:
            raise failures.pop(0)
        return real(tid, **kw)

    asb.update_config = flaky
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=TOOLS, developer_instructions="d")
    assert session.confirmed["config_path"] == "update_config_retry"
    drain(session.start_turn("x", model="m", effort=None))
    assert session.confirmed["config_path"] == "update_config_retry"


def test_unavailable_update_config_sends_instructions_per_turn_or_fails_typed_with_tools(fakes):
    pool, asb, _ = fakes

    def gone(tid, **kw):
        raise RpcUnavailableError("unsupported app-server method", method="ThreadService/UpdateConfig")

    asb.update_config = gone
    session = pool.acquire("k", model="m", effort=None, context_window=None, tools=[], developer_instructions="be d")
    assert session.confirmed["config_path"] == "per_turn_instructions"
    drain(session.start_turn("x", model="m", effort=None))
    assert asb.added[-1]["developer_instructions"].endswith("be d")
    with pytest.raises(BridgeError) as err:
        pool.acquire("t", model="m", effort=None, context_window=None, tools=TOOLS, developer_instructions=None)
    assert err.value.code == "worker_unavailable" or err.value.code == "update_config_unavailable"
    assert asb.archived  # the unusable fork is never kept


# --- source discovery ---


def test_tbo_failure_falls_back_to_asb_list_threads(fakes):
    pool, asb, backend = fakes

    def broken(**kw):
        raise BackendError("tbo down", status_code=502)

    backend.list_threads = broken
    asb.asb_threads = [
        {"id": "src-orbit-a", "parentThreadId": "root-thread", "originator": "orbit_cca"},
        {"id": "fork-x", "parentThreadId": "root-thread", "forkedFromId": "src-orbit-a"},
        {"id": "root-thread", "originator": "orbit_cca"},
    ]
    sources = pool.discover_sources(refresh=True)
    assert [s.thread_id for s in sources] == ["src-orbit-a"]
    assert pool.last_scan["lister"] == "asb_list_threads" and pool.last_scan["degraded"]
    assert asb.asb_list_threads_calls[0]["originators"] == ["orbit_cca", "orbit_cca_web"]


def test_failed_scan_uses_the_stale_last_good_list_loudly(fakes, caplog):
    pool, asb, backend = fakes
    good = pool.discover_sources(refresh=True)
    assert good

    def broken(**kw):
        raise BackendError("tbo down", status_code=502)

    backend.list_threads = broken
    asb.asb_threads_error = AsbRpcError("asb down")
    stale = pool.discover_sources(refresh=True)
    assert [s.thread_id for s in stale] == [s.thread_id for s in good]
    assert pool.last_scan["sources_stale"] and pool.last_scan["stale_reason"] == "scan_discovery_failed"
    assert "degraded" in caplog.text


# --- time ---


def test_naive_timestamps_are_utc_and_zoned_ones_keep_their_zone():
    assert _parse_iso("2026-12-14T00:00:00") == _parse_iso("2026-12-14T00:00:00Z")
    assert _parse_iso("2026-12-14T01:00:00+01:00") == _parse_iso("2026-12-14T00:00:00Z")
    assert _parse_iso("not a date") is None


def test_in_memory_source_ttl_follows_the_monotonic_clock(tmp_path):
    asb, backend = FakeAsb(), FakeBackend()
    mono = [100.0]
    wall = [time.time()]
    pool = make_pool(
        tmp_path,
        backend,
        asb,
        source_originators=("orbit_cca",),
        clock=lambda: wall[0],
        monotonic=lambda: mono[0],
    )
    try:
        pool.discover_sources()
        calls = backend.calls
        wall[0] += 10 * 86400  # a wall-clock jump alone does not expire the in-memory list
        pool.discover_sources()
        assert backend.calls == calls
        mono[0] += 601
        (pool.root / "sources.json").unlink()
        pool.discover_sources()
        assert backend.calls == calls + 1
    finally:
        pool.close()


def test_registry_key_hash_is_stable():
    assert key_hash("a") == key_hash("a") and "aeon" in ROOT_THREAD_SOURCES


# --- private files on one write path ---


def test_worker_registry_is_written_owner_only_through_fileio(tmp_path, monkeypatch):
    from dot_bridge import analytics, fileio

    restricted: list[str] = []
    real = fileio.restrict_to_owner

    def spy(path):
        restricted.append(Path(path).name)
        return real(path)

    monkeypatch.setattr(fileio, "restrict_to_owner", spy)
    monkeypatch.setattr(analytics, "restrict_to_owner", spy)
    monkeypatch.setattr(analytics, "_private_dirs", set())
    registry = WorkerRegistry(tmp_path / "workers")
    analytics._ensure_private_dir(registry.root)
    registry.save({"k": {"thread_id": "t"}})
    assert "workers" in restricted  # the folder (inherited by new files on Windows)
    assert any(name.startswith(".registry.json.") for name in restricted)  # the file, before it is renamed
    assert any(name.startswith(".registry.json.bak.") for name in restricted)


def test_a_file_system_that_refuses_owner_only_is_reported(tmp_path, monkeypatch, caplog):
    from dot_bridge import fileio, sessions

    monkeypatch.setattr(fileio, "restrict_to_owner", lambda path: False)
    sessions._atomic_write_json(tmp_path / "x.json", {"a": 1})
    assert json.loads((tmp_path / "x.json").read_text(encoding="utf-8")) == {"a": 1}
    assert "could not restrict" in caplog.text


# --- catalog-driven effort and window on the MCP paths ---


def test_mcp_arguments_accept_an_effort_and_window_the_catalog_offers(monkeypatch):
    from dot_bridge import asb as asb_mod
    from dot_bridge.arguments import TASK, WINDOW, check
    from dot_bridge.dots_workers import validate_dots

    monkeypatch.setattr(asb_mod, "_catalog_efforts", set())
    monkeypatch.setattr(asb_mod, "_catalog_max_window", 0)
    task = {"project_id": "p", "prompt": "x", "effort": "hyper"}
    with pytest.raises(BridgeError):
        check(task, TASK)
    with pytest.raises(BridgeError):
        check(1_000_000, WINDOW, "context_window")
    asb_mod.register_catalog_limits(["hyper"], 1_200_000)
    check(task, TASK)
    check(1_000_000, WINDOW, "context_window")
    check("default", WINDOW, "context_window")
    assert validate_dots({"effort": "HYPER", "context_window": 1_000_000})[1:] == ("hyper", 1_000_000, {})
    assert "enum" not in TASK["properties"]["effort"] and "maximum" not in json.dumps(WINDOW)


# --- agent tool hints ---


def test_agent_tool_hints_match_what_each_action_does():
    from dot_bridge.agents import specs

    tools = {name: hints for name, _desc, _props, _req, hints, _fn in specs(lambda *a: a, lambda *a: None)}
    assert tools["agent_list"]["readOnlyHint"] and not tools["agent_list"]["openWorldHint"]
    for name in ("agent_spawn", "agent_send", "agent_close"):
        assert tools[name]["destructiveHint"] and not tools[name]["readOnlyHint"], name
    assert tools["agent_adopt"]["idempotentHint"] and not tools["agent_send"]["idempotentHint"]


def test_listturns_sort_refusal_falls_back_to_unsorted_pages(fakes):
    from dot_bridge.asb import AsbInvalidArgumentError

    pool, asb, _ = fakes
    real = asb.list_turns

    def strict(tid, *, sort_direction=None, **kw):
        if sort_direction is not None:
            raise AsbInvalidArgumentError("unknown field sortDirection", rpc_code=3)
        return real(tid, **kw)

    asb.list_turns = strict
    src = next(s for s in pool.discover_sources(refresh=True) if s.thread_id == "src-orbit-a")
    assert src.first_turn_id == "src-orbit-a-t0" and pool._turn_sort_supported is False


def test_closing_a_live_attach_stream_ends_its_reader_and_leaves_unary_calls_alone():
    """Real sockets: a server that sends one event and then holds the stream open."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from types import SimpleNamespace

    from dot_bridge.asb import AsbClient

    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            return None

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body["method"].endswith("/Attach"):
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                line = b'{"result": {"notification": {}}}\n'
                self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))
                self.wfile.flush()
                release.wait(30)  # an idle stream: nothing more for a long time
                return
            out = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    creds = SimpleNamespace(access_token="t", account_id="a", claims=SimpleNamespace(chatgpt_account_is_fedramp=False))
    auth = SimpleNamespace(read=lambda **kw: creds, refresh=lambda **kw: None)
    client = AsbClient(auth, asb_url=f"http://127.0.0.1:{server.server_address[1]}/grpc")
    closers: list[Any] = []
    got: list[Any] = []
    ended = threading.Event()

    def reader():
        try:
            for ev in client.attach("thr", timeout=30, on_response=closers.append):
                got.append(ev)
        except Exception:  # noqa: BLE001 - a closed stream may end with a read error
            pass
        finally:
            ended.set()

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        assert wait_for(lambda: bool(got))
        t0 = time.monotonic()
        closers[0].close()
        assert ended.wait(5) and time.monotonic() - t0 < 5
        assert client.read_thread("x") == {}  # the shared connection is untouched
    finally:
        release.set()
        client.close()
        server.shutdown()
