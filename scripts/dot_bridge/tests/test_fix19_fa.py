# SPDX-License-Identifier: 0BSD
"""Offline lifecycle regressions for release 0.1.3."""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_attach_circuit_cancel import FakeAsb, _driver
from test_cloud_env import MANAGED
from test_cloud_worker_env import FakeAsb as ConfigAsb
from test_cloud_worker_env import ready_config
from test_fork_batch_isolation import ACQUIRE, SRC_A, LostReplyAsb, _peer, _pool
from test_w3_c import managed as managed_fixture
from test_w3_c import server, tool, wait_ready
from test_worker_plane import done, drain, notif

from dot_bridge import asb, dots_workers, upstream
from dot_bridge import cloud_worker_env as cloud
from dot_bridge import worker_plane as wp
from dot_bridge.env_access import Environments
from dot_bridge.errors import AsbRpcError, BackendError, BridgeError
from dot_bridge.fork_ledger import ForkLedger, combine, epoch_of, peek_made

managed = managed_fixture


@pytest.mark.parametrize("paths", [["missing", "good"], ["good", "missing"]])
def test_partial_capture(tmp_path, managed, monkeypatch, paths):
    original = managed.asb._exec

    def capture(fs, argv, req):
        if argv[0] == "/usr/bin/python3" and argv[-2] == "missing":
            return {"exitCode": 44, "stdout": ""}
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", capture)
    d = server(tmp_path, managed, result_root=tmp_path)
    try:
        tool(
            d,
            "spawn",
            name="one",
            prompt="checkpoint",
            environment="managed",
            allow_writes=True,
            files=[dict(path="good", data_base64="eA==")],
            outputs=paths,
        )
        page = wait_ready(d, ["one"])[0]
        assert page["status"] == "outputs_incomplete" and page["text"]
        assert page["missing_outputs"] == ["missing"]
        assert [a["path"] for a in page["artifacts"]] == ["good"]
        assert not managed.asb.stopped
        assert "export_artifacts" not in page["delivery_modes"]
        read = tool(d, "result", name="one", turn=page["turn"])["structuredContent"]
        assert "export_artifacts" not in read["delivery_modes"]
        refused = tool(d, "result", name="one", turn=page["turn"], export_artifacts=True, dest="complete")
        assert refused["isError"] and not (tmp_path / "complete").exists()
        assert not tool(d, "result", name="one", export_artifacts=True, allow_partial=True, dest="out")["isError"]
        assert (tmp_path / "out/good").read_bytes() == b"x"
    finally:
        d.close()


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    p = _pool(tmp_path, LostReplyAsb())
    yield p
    p.close()


def startup():
    return asb.WorkerStartup(time.monotonic() + 10, threading.Event(), Mock())


def refusal():
    return BridgeError("busy", code="upstream_unavailable", details={"local": True, "circuit": "asb"})


@pytest.mark.parametrize("error", [refusal(), AsbRpcError("timeout", status_code=504)])
def test_managed_reservation(pool, monkeypatch, error):
    def fail(*args, **kw):
        assert pool.forks.unsettled()
        raise error

    monkeypatch.setattr(pool.asb, "fork_thread", fail)
    with pytest.raises(BridgeError):
        pool.acquire("managed", environment=MANAGED, **ACQUIRE)
    other = _pool(pool.home, pool.asb)
    try:
        if error.code == "asb_rpc_error":
            assert other.managed_slot_busy()
            other.clock = lambda: time.time() + 200
            other.reconcile_forks()
        assert other.managed_slot_busy() is None
    finally:
        other.close()


@pytest.mark.parametrize("reply", [{}, {"thread": {"id": " "}}, BackendError("decode")])
def test_unknown_receipts(pool, monkeypatch, reply):
    monkeypatch.setattr(pool.asb, "fork_thread", Mock(side_effect=[reply]))
    s = startup()
    with s.activate(), pytest.raises(BridgeError):
        pool.acquire("lost", **ACQUIRE)
    assert s.thread_created is None and s.uncertain_forks == pool.forks.unsettled()


def test_final_immutable(pool):
    ref = pool.forks.open(SRC_A, 0, 1)
    pool.forks.record(ref, ["first"], state="confirmed")
    pool.forks.record(ref, ["second"], state="not_needed")
    assert pool.forks.entry(ref)["state"] == "confirmed"
    assert pool.forks.archived() == {"first"}


def test_gate_recheck(pool, monkeypatch):
    ref = pool.forks.open(SRC_A, 0, 1)
    real = pool.forks.entry

    def concurrent(r):
        old = real(r)
        pool.forks.record(r, ["first"], state="confirmed")
        return old

    monkeypatch.setattr(pool.forks, "entry", concurrent)
    assert pool.reconcile_forks([ref])[ref] == "confirmed"
    assert not pool.asb.asb_list_threads_calls


@pytest.mark.parametrize("content", ["{", "[]", '{"made":[]}', '{"schema_version":1,"made":{},"uncertain":{"x":{}}}'])
def test_bad_journal(tmp_path, content):
    journal = ForkLedger(tmp_path, time.time)
    journal.path.write_text(content)
    assert peek_made(tmp_path) is None
    with pytest.raises(OSError):
        journal.note_made("new")
    assert journal.path.read_text() == content


def test_peer_backup(tmp_path):
    root = _peer(tmp_path, registry=["live"])
    (root / "registry.json").rename(root / "registry.json.bak")
    assert wp.WorkerPool._peer_state(root) == {"live"}


@pytest.mark.parametrize("peer", [False, True])
def test_protect_lease(pool, tmp_path, peer):
    now = time.time()
    ref = pool.forks.open(SRC_A, now - 80, now - 75)
    tid = pool.asb.fork_thread(SRC_A)["thread"]["id"]
    pool.asb.meta[tid]["createdAt"] = now - 80
    root = _peer(tmp_path) if peer else pool.root
    leases = Environments(root.parent.parent, pool.backend, pool.asb)
    leases.path.parent.mkdir(exist_ok=True)
    leases._save({"env-" + "b" * 32: dict(mode="fork", thread_id=tid, state="running")})
    assert pool.reconcile_forks([ref])[ref] == "not_needed"
    assert not pool.asb.archived


def test_delayed_peer(pool):
    now = time.time()
    ref = pool.forks.open(SRC_A, now - 61, now - 61)
    tid = pool.asb.fork_thread(SRC_A)["thread"]["id"]
    pool.asb.meta[tid]["createdAt"] = now - 61
    pool.clock = lambda: now
    assert pool.reconcile_forks([ref])[ref] in ("ambiguous", "pending")
    pool.clock = lambda: now + 95
    assert pool.reconcile_forks([ref])[ref] == "ambiguous"
    assert not pool.asb.archived


def test_deadline(pool, monkeypatch):
    s = startup()

    def lose(*args, **kw):
        s.stop.set()
        raise AsbRpcError("lost", status_code=504)

    pool.discover_sources()
    pool.asb.asb_list_threads_calls.clear()
    monkeypatch.setattr(pool.asb, "fork_thread", lose)
    with s.activate(), pytest.raises(BridgeError):
        pool.acquire("expired", **ACQUIRE)
    assert not pool.asb.asb_list_threads_calls and pool.forks.unsettled()


def test_rotation(pool, monkeypatch):
    refs = [pool.forks.open(str(i), 0, 1) for i in range(3)]
    monkeypatch.setattr(pool, "_fork_lookup", lambda entry: None)
    pool.reconcile_forks(limit=1)
    assert pool.forks.unsettled()[0] == refs[1]
    for _ in range(12):
        pool.reconcile_forks(limit=1)
    assert not pool.forks.unsettled()


def test_pass_budget(pool, monkeypatch):
    ref = pool.forks.open(SRC_A, 0, 1)
    monkeypatch.setattr(pool, "gc", lambda **kw: {"archived": 1, "failed": 0})
    pool.janitor_pass(limit=1)
    assert pool.forks.unsettled() == [ref]


@pytest.mark.parametrize("bad", [None, {"id": "x"}, {"id": "x", "forkedFromId": SRC_A, "createdAt": float("nan")}])
def test_bad_listing(pool, monkeypatch, bad):
    ref = pool.forks.open(SRC_A, 0, 1)
    monkeypatch.setattr(
        pool.asb, "list_threads", lambda **kw: {"threads": [{"id": "ok", "forkedFromId": "other"}, bad]}
    )
    assert pool.reconcile_forks([ref])[ref] in ("pending", "ambiguous")


def test_epoch():
    for value in [float("inf"), 10**500, "1" * 5000]:
        assert epoch_of(value) is None


def test_precedence():
    assert combine(["unknown", "pending"]) == "pending"
    assert combine(["failed", "pending"]) == "failed"
    assert "list clutter" not in wp.FORK_AMBIGUOUS_ADVICE


def test_unknown_warning(tmp_path):
    row = {"helpers": ["x"], "turns": [{"turn": 1, "diagnostics": {"uncertain_forks": ["lost"]}}]}
    assert dots_workers.fork_doubts(tmp_path, row)["unarchived_forks"] == {"unknown": 1}
    assert "before this build" not in wp.FORK_UNKNOWN_ADVICE


@pytest.mark.parametrize("local", [True, False])
def test_standalone_recovery(pool, monkeypatch, local):
    leases = Environments(pool.home, pool.backend, pool.asb)
    error = refusal() if local else AsbRpcError("lost", status_code=504)
    monkeypatch.setattr(pool.asb, "fork_thread", Mock(side_effect=error))
    with pytest.raises(BridgeError):
        leases.start()
    if not local:
        assert leases.slot.holder()
        monkeypatch.setattr(wp, "FORK_SETTLE_S", 0)
        assert leases.gc()["released"]
    assert not leases.records() and not leases.slot.holder()


def test_post_header_resets(tmp_path):
    client = FakeAsb(tmp_path, fail_after=0)
    for _ in range(3):
        with pytest.raises(httpx.ReadError):
            list(client.attach("test"))
    assert client._circuit_attach.until > time.monotonic()


def test_late_eof(tmp_path):
    client = FakeAsb(tmp_path)
    client._client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"{}" + bytes([10])))
    )
    events = client.attach("test")
    assert next(events) == {}
    c = client._circuit_attach
    with pytest.raises(httpx.ReadError), c.call(None, "attach"):
        raise httpx.ReadError("reset")
    assert not list(events)
    assert c.failures == 1


def test_cancel_cooldown(monkeypatch):
    c = upstream.Circuit()
    stop = threading.Event()
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 100
    monkeypatch.setattr(upstream, "time", clock)
    c.until = clock.monotonic() + 0.6

    def cancel_during_wait(seconds):
        assert not stop.is_set()
        clock.monotonic.return_value += seconds
        stop.set()

    monkeypatch.setattr(c.changed, "wait", cancel_during_wait)
    with pytest.raises(BridgeError) as error, upstream.request_deadline(101, cancel=stop), c.call(None, "asb"):
        pytest.fail("admitted a cancelled call")
    assert error.value.code == "cancelled"
    assert stop.is_set() and clock.monotonic() < c.until


def test_connect_deadline(tmp_path, monkeypatch):
    client = FakeAsb(tmp_path)
    driver = asb.AsbTurnDriver(client, "thread", connect_timeout_s=0.5)
    clock = Mock()
    clock.monotonic.return_value = 100.0
    monkeypatch.setattr(asb, "time", clock)

    def resume(_):
        assert upstream.current_deadline() == 100.125
        clock.monotonic.return_value += 0.03125

    ready = Mock()
    ready.is_set.return_value = False

    def advance(seconds):
        clock.monotonic.return_value += seconds

    ready.wait.side_effect = advance
    reader = Mock(return_value=(ready, threading.Event(), []))
    monkeypatch.setattr(client, "resume", resume)
    monkeypatch.setattr(driver, "_spawn_reader", reader)
    send = Mock()
    monkeypatch.setattr(client, "add_user_message", send)
    with pytest.raises(AsbRpcError) as caught, upstream.request_deadline(100.125):
        driver.start("hi", model="m", effort=None, resume=True)
    reader.assert_called_once_with(0.09375)
    assert clock.monotonic() == 100.125
    assert caught.value.details["remote_turn_created"] is False
    send.assert_not_called()


@pytest.mark.parametrize("driver_mode", [False, True])
def test_reader_ownership(tmp_path, monkeypatch, driver_mode):
    client = FakeAsb(tmp_path)
    client._owns_client = True
    wake = threading.Event()
    closed = []
    owners = []
    sent = threading.Event()

    def send(*a, **kw):
        sent.set()
        return {"turnId": "one"}

    client.add_user_message = send

    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            owners.append(threading.get_ident())
            sent.wait(1)
            yield json.dumps(done("thread", "one")).encode() + bytes([10])
            wake.wait(3)
            raise httpx.ReadError("shutdown")

        def close(self):
            closed.append(threading.get_ident())
            wake.set()

    sock = SimpleNamespace(shutdown=lambda _: wake.set())

    def handler(request):
        return httpx.Response(
            200, stream=Stream(), extensions={"network_stream": SimpleNamespace(get_extra_info=lambda _: sock)}
        )

    own = httpx.Client(transport=httpx.MockTransport(handler))
    original = own.close

    def close():
        closed.append(threading.get_ident())
        original()

    monkeypatch.setattr(own, "close", close)
    monkeypatch.setattr(asb, "make_httpx_client", lambda **kw: own)
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        if driver_mode:
            d = asb.AsbTurnDriver(client, "thread")
            d.start("hi", model="m", effort=None)
            assert d.wait(2) == "completed"
            for reader in d._readers:
                reader.join(1)
        else:
            assert client.run_turn("hi", thread_id="thread", timeout=3).status == "completed"
        assert wake.is_set() and own.is_closed
        assert closed == owners * 2
    finally:
        wake.set()


@pytest.mark.parametrize("cause", ["callback", "expired", "reader"])
def test_cleanup_prewarm(tmp_path, monkeypatch, cause):
    client = FakeAsb(tmp_path)
    s = startup()

    def pre(**kw):
        if cause == "expired":
            s.deadline = time.monotonic() - 1
        return {"threadId": "fresh"}

    client.prewarm = pre
    archived = []
    client.archive_thread = lambda tid: archived.append((tid, asb.startup_timeout(2)))
    if cause == "reader":
        monkeypatch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError()))
    callback = Mock(side_effect=RuntimeError()) if cause == "callback" else None
    with s.activate(), pytest.raises((RuntimeError, BridgeError)):
        client.run_turn("hi", on_thread_ready=callback, archive_after=True)
    assert archived == [("fresh", 2)]


def test_refused_message(tmp_path):
    client = FakeAsb(tmp_path)
    client.add_user_message = Mock(side_effect=refusal())
    s = startup()
    with s.activate(), pytest.raises(BridgeError):
        _driver(client).start("hi", model="m", effort=None)
    assert s.turn_created is False and s.submission == "rejected"


def test_configuration_accumulates(pool):
    def script(thread, turn, text):
        return [
            notif("rawResponseItemCompleted", threadId=thread, turnId=turn, item={"configurationUpdate": config})
            for config in ({"reasoning": {"effort": "low"}}, {"model": "new"})
        ] + [done(thread, turn)]

    pool.asb.script = script
    session = pool.acquire("k", **ACQUIRE)
    events = drain(session.start_turn("hi", model=ACQUIRE["model"], effort="xhigh"))
    ev = [e for e in events if e.kind == "configurationUpdate"][-1]
    assert set(dots_workers.settings_warning(session.requested, ev)["settings_mismatch"]) == {"effort", "model"}
    assert set(session.confirmed["settings_mismatch"]) == {"model", "effort"}


def test_bool_window(pool):
    session = pool.acquire("k", **ACQUIRE)
    session.requested["context_window"] = 100
    d = asb.AsbTurnDriver(pool.asb, "thread")
    d.signals["modelContextWindow"] = True
    session._on_finish(d)
    assert "context_window_mismatch" not in session.confirmed


def test_setup_cancel():
    stop = threading.Event()

    def fail(**kw):
        stop.set()
        raise BridgeError("primary", code="environment_unverified")

    with pytest.raises(BridgeError, match="primary"):
        cloud.prepare(SimpleNamespace(prepare_managed=fail), None, stop, offline=False)


@pytest.mark.parametrize("lookup", [True, False])
def test_settlement_primary(tmp_path, lookup):
    leases = Environments(tmp_path, None, None)
    primary = OSError("install")
    leases.record = Mock(side_effect=OSError("read")) if lookup else lambda worker: {}
    leases._stop = Mock(side_effect=BridgeError("stop", code="cleanup_pending"))
    leases.settle("test", {}, primary)
    assert "env gc" in primary.__notes__[0]


def test_setup_wrapper(tmp_path, monkeypatch):
    service = ConfigAsb([ready_config()])
    pending = cloud._snapshot_pending(tmp_path)
    pending.parent.mkdir(exist_ok=True, parents=True)
    pending.touch()
    err = AsbRpcError("timeout", status_code=504)
    err.details["cleanup"] = {"worker": "test", "state": "cleanup_pending"}
    monkeypatch.setattr(cloud, "_publish", Mock(side_effect=err))
    with pytest.raises(cloud.CloudEnvConfigError) as error:
        cloud.ensure_config(service, tmp_path)
    assert error.value.details["cause"] == "timeout" and "env gc" in str(error.value)
    assert error.value.details["cleanup"] == err.details["cleanup"]


def test_rpc_envelope(tmp_path):
    client = FakeAsb(tmp_path)
    client.timeout = 1
    client._client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"code": "UNAVAILABLE"}))
    )
    with pytest.raises(AsbRpcError) as err:
        client.unary(asb.RPC_METHODS["FORK"])
    assert err.value.status_code == 200 and asb.transient_rpc(err.value)


def test_queue_marks():
    s = startup()
    s.timings["queue_ms"] = 10
    s.queued_at = time.monotonic() - 0.1
    s.finish_queue()
    assert s.timings["fork_queue_ms"] >= 99 and s.timings["queue_ms"] == 10


def test_marker_in_flight(tmp_path, managed, monkeypatch):
    original = managed.asb.unary
    entered = threading.Event()

    def slow(method, request=None, **kw):
        res = original(method, request, **kw)
        if method.endswith("WriteFile") and request["path"].endswith(".dot-bridge-inputs"):
            entered.set()
            time.sleep(0.85)
        return res

    monkeypatch.setattr(managed.asb, "unary", slow)
    monkeypatch.setattr(
        wp.WorkerPool,
        "resolve_offline_config",
        lambda self: cloud.Resolution("offline", "/workspace", "owned:offline", None),
    )
    d = server(tmp_path, managed, result_root=tmp_path)
    try:
        result = tool(
            d,
            "spawn",
            name="slow",
            prompt="read",
            environment="managed",
            network=False,
            allow_writes=True,
            files=[dict(path="input", content="ok")],
        )
        assert not result["isError"], result.get("structuredContent", {}).get("error_code")
        page = wait_ready(d, ["slow"])[0]
        assert entered.is_set()
        assert page["status"] == "completed", page.get("error_code")
    finally:
        d.close()


def test_managed_close_reconciles(pool, monkeypatch):
    ref = pool.forks.open(SRC_A, 0, 1)
    row = {
        "id": "x",
        "helpers": ["x"],
        "environment": {"mode": "managed"},
        "turns": [{"turn": 1, "diagnostics": {"remote_archive": "unknown", "uncertain_forks": [ref]}}],
    }
    assert dots_workers.release_dot_workers(pool, row)["remote_archive"] == "not_needed"


def test_timing_split():
    marks = dict(
        acquire=1, acquired=2, upload=2, drive=3, admitted=4, end=5, single=True, fork_queue_ms=200, upload_ms=1000
    )
    view = dots_workers.latency(marks, 0, 5.1)
    assert view["sibling_wait_ms"] == 0 and view["acquire_ms"] == 800
    assert view["fork_queue_ms"] == 200 and view["upload_ms"] == 1000
    marks.pop("drive")
    marks.pop("admitted")
    assert dots_workers.latency(marks, 0, 5.1)["sibling_wait_ms"] == 0


def test_nested_cleanup_visible(tmp_path, monkeypatch):
    from test_w3_c import Compute, make_bundle

    from dot_bridge.mcp_stdio import McpDispatcher
    from dot_bridge.profiles import resolve_profile

    bundle = make_bundle(Compute())
    d = McpDispatcher(resolve_profile(codex_home=tmp_path), tool_set="full", client_factory=lambda _: bundle)
    d.enable_destructive_tools = True
    cleanup = {"worker": "env-" + "a" * 32, "state": "cleanup_pending", "error_code": "cleanup_pending"}
    exc = BridgeError("setup", code="environment_unverified", details={"cleanup": cleanup})
    monkeypatch.setattr(Environments, "start", Mock(side_effect=exc))
    try:
        packet = {"id": 1, "method": "tools/call", "params": {"name": "env_start", "arguments": {}}}
        result = d.handle_message(packet)["result"]["structuredContent"]
        assert result["code"] == exc.code
        assert result["cleanup"] == cleanup and "env gc" in result["suggested_action"]
    finally:
        d.close()


def test_setup_rpc_timeout(tmp_path):
    # Production-shaped source metadata, so the uncertain-create recovery path is what the fixture reaches.
    service = ConfigAsb([ready_config(version_revision=1)])
    service.auth = SimpleNamespace(codex_home=tmp_path, read=lambda **kw: SimpleNamespace(account_id="example"))
    service.fail["CreateOnboardingDraft"] = AsbRpcError("timeout", status_code=504)
    pending = cloud._snapshot_pending(tmp_path)
    pending.parent.mkdir(exist_ok=True, parents=True)
    pending.touch()
    with pytest.raises(cloud.CloudEnvConfigError) as error:
        cloud.ensure_config(service, tmp_path)
    assert error.value.details["cause"] == "timeout"
    assert error.value.details["cleanup"]["state"] == "cleanup_pending"
    assert "env gc" in str(error.value)


def test_transient_read(tmp_path, monkeypatch):
    ledger = ForkLedger(tmp_path, time.time)
    ledger.open("source", 1, 2)
    before = ledger.path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr("dot_bridge.fork_ledger.read_shared", Mock(side_effect=PermissionError()))
        with pytest.raises(PermissionError):
            ledger.note_made("new")
    assert ledger.path.read_bytes() == before


def test_local_gate_shared(tmp_path, monkeypatch):
    a, b = (_pool(tmp_path / name, LostReplyAsb()) for name in ("a", "b"))
    try:
        monkeypatch.setattr(wp, "compute_root", lambda *args: tmp_path / "account")
        assert a._source_gate("source").lock_file == b._source_gate("source").lock_file
    finally:
        a.close()
        b.close()


def test_busy_journal_deadline(pool, monkeypatch):
    from filelock import FileLock

    ref = pool.forks.open(SRC_A, 0, 1)
    s = startup()
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 100
    monkeypatch.setattr(asb, "time", clock)
    monkeypatch.setattr(wp, "time", clock)
    s.deadline = 100.03
    acquire = pool.forks.lock.acquire
    budgets = []

    def contend(*args, timeout, **kwargs):
        budgets.append(timeout)
        assert 0 <= timeout <= s.deadline - clock.monotonic()
        clock.monotonic.return_value += timeout
        return acquire(*args, timeout=0, **kwargs)

    monkeypatch.setattr(pool.forks.lock, "acquire", contend)
    with FileLock(str(pool.forks.path) + ".lock"), s.activate():
        assert pool.reconcile_forks([ref])[ref] == "pending"
    assert budgets and budgets[0] == pytest.approx(0.03)


def test_malformed_candidate_with_unrelated_row(pool, monkeypatch):
    ref = pool.forks.open(SRC_A, 0, 1)
    monkeypatch.setattr(
        pool.asb, "list_threads", lambda **kw: {"threads": [{"id": "other", "forkedFromId": "p", "createdAt": "NaN"}]}
    )
    assert pool.reconcile_forks([ref])[ref] == "ambiguous"


def test_direct_close_is_local(tmp_path):
    client = FakeAsb(tmp_path)
    closers = []
    done = threading.Event()

    def read():
        try:
            list(client.attach("thread", on_response=lambda c: (closers.append(c), done.set())))
        except httpx.TransportError:
            pass

    t = threading.Thread(target=read, daemon=True)
    t.start()
    assert done.wait(2)
    closers[0].close()
    t.join(1)
    assert not t.is_alive() and client._circuit_attach.failures == 0


def test_unreadable_primary_backup(tmp_path):
    registry = wp.WorkerRegistry(tmp_path)
    registry.backup.write_text(json.dumps({"schema_version": 1, "workers": {"key": {"thread_id": "mine"}}}))
    assert registry.load()["key"]["thread_id"] == "mine"


def test_conflicting_identity(pool, monkeypatch):
    monkeypatch.setattr(pool.asb, "fork_thread", Mock(return_value={"threadId": "first", "thread": {"id": "second"}}))
    with pytest.raises(BridgeError, match="Fork outcome unknown"):
        pool.acquire("conflict", **ACQUIRE)
    assert pool.forks.unsettled()
    assert not pool.asb.archived


def test_source_gate_cancellation(pool):
    from concurrent.futures import CancelledError, ThreadPoolExecutor

    pool.discover_sources()
    s = startup()
    queued = threading.Event()
    s.progress = lambda stage, *_: queued.set() if stage == "queue" else None

    def submit():
        with s.activate():
            pool.acquire("q", **ACQUIRE)

    with ThreadPoolExecutor(1) as executor, pool._source_gate(SRC_A):
        work = executor.submit(submit)
        assert queued.wait(2)
        time.sleep(0.1)
        s.stop.set()
        with pytest.raises(CancelledError):
            work.result(0.4)
    assert not pool.asb.forks


def test_saturated_source_rotates(pool):
    ref = pool.forks.open(SRC_A, 0, 1)
    sibling = pool.forks.open("other", 0, 1)
    with pool._source_gate(SRC_A):
        assert pool.reconcile_forks(limit=1) == {ref: "pending"}
        assert pool.reconcile_forks(limit=1) == {sibling: "not_needed"}
