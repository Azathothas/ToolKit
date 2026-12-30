# SPDX-License-Identifier: 0BSD
"""Offline recovery boundaries for H2."""

import base64
import io
import threading
import time
from types import SimpleNamespace as NS

import pytest
from filelock import FileLock
from PIL import Image
from test_round3_core import dispatcher as dispatcher

from dot_bridge import agents, mcp_stdio
from dot_bridge import worker_plane as wp
from dot_bridge.container_lock import ContainerLock

CTX = NS(http_client=None, progress_token=None, cancel_event=threading.Event())


@pytest.fixture
def team(tmp_path):
    client = NS(asb=NS(), backend=None)
    a = agents.AgentTeam(tmp_path, lambda: client, result_root=tmp_path)
    transport, principal = a._custody()
    row = dict(
        v=1,
        name="job",
        id="a" * 32,
        helpers=["job"],
        created_at="2026-01-01T00:00:00Z",
        owner=a.session,
        owner_transport=transport,
        owner_principal=principal,
        status="completed",
        turn=1,
        backend="dots",
        environment=dict(mode="managed"),
        workspace="off",
        model="test",
        timeout=100,
        requests=[],
        turns=[dict(turn=1, status="completed", text="old")],
    )
    yield a, row
    a.close()


def read(a, row, number=1):
    a._save(row)
    return a._result("job", None, {"turn": number}, CTX)


@pytest.mark.parametrize("loss", ["shutdown", "hard"])
def test_gc_rechecks_hold(team, loss):
    a, r = team
    r["captures"] = {"1": {"job": {"paths": ["report"]}}}
    a._save(r)
    key = wp.key_hash(agents.worker_key(r, "job"))
    rows = {
        key: dict(
            status="idle" if loss == "shutdown" else "active",
            environment=r["environment"],
            thread_id="test",
            owner=None if loss == "shutdown" else "b" * 32,
            last_used_at=wp._iso(1000),
        )
    }
    if loss == "hard":
        rows[key]["capture_record"] = a._path("job").stem
    pool = object.__new__(wp.WorkerPool)
    pool.registry = NS(lock=threading.RLock(), load=lambda: rows, save=lambda _: None)
    pool.registry_directory = wp._registry_directory()
    pool.home = a.root.parent.parent
    pool.root = a.root.parent / "workers"
    pool._lock = threading.RLock()
    pool._sessions = {}
    pool._spares = {}
    pool.owner = "c" * 32
    pool.clock = lambda: 1000 + wp.JANITOR_MANAGED_IDLE_S + 1
    pool.forks = wp.ForkLedger(pool.root, pool.clock)
    pool._owner_alive = lambda _: False
    pool._session_from_row = lambda *args: NS()
    pool._retire = lambda *args, **kw: pytest.fail("GC attempted retirement")
    pool.reconcile()
    pool.gc(older_than_s=wp.JANITOR_IDLE_S, managed_older_than_s=wp.JANITOR_MANAGED_IDLE_S)
    assert not pool._claim_archive(key, rows[key])
    (item,) = a.artifacts.collect(r, "job", [], [("report", b"ok")])
    r["captures"]["1"]["job"]["items"] = {"report": item}
    a._save(r)
    assert pool._claim_archive(key, rows[key])


@pytest.mark.parametrize(
    ("point", "expected"),
    [
        ("before dispatch", "interrupted"),
        ("after dispatch without id", "interrupted"),
        ("running", "interrupted"),
        ("model finished", "completed"),
        ("between files", "completed"),
        ("files done but images pending", "completed"),
        ("recovering", "completed"),
        ("second recovery", "completed"),
    ],
)
def test_crash_table(team, point, expected):
    a, r = team
    evidence = dict(state="admitted", turn_id="remote", thread_id="thread", deadline_s=time.time() + 60)
    r.update(turns=[], submissions={"1": {"job": evidence}}, status="running", inflight={"1": ["job"]})

    def history(*args, images, **kwargs):
        if point == "running":
            return "running", "", None, None
        data = io.BytesIO()
        Image.new("RGB", (8, 8)).save(data, "PNG")
        images.item(
            dict(imageGeneration=dict(id="pic", status="completed", result=base64.b64encode(data.getvalue()).decode())),
            "remote",
            "thread",
        )
        return "completed", "ok", None, None

    a.clients().asb._try_recover_completed_turn = history
    if point == "before dispatch":
        r["helpers"] = ["first", "second"]
        r["submissions"]["1"] = {h: dict(state="prepared") for h in r["helpers"]}
    elif point == "after dispatch without id":
        evidence.update(state="dispatching", turn_id=None)
    elif point == "running":
        evidence["deadline_s"] = time.time() - 1
    else:
        evidence["confirmed"] = dict(usage={"input_tokens": 20})
        plan = dict(paths=["a", "b"], answer="ok", items={})
        r["captures"] = {"1": {"job": plan}}
        completed = {"model finished": 0, "between files": 1}.get(point, 2)
        if not completed:
            plan.pop("answer")
        for path in plan["paths"][:completed]:
            (item,) = a.artifacts.collect(r, "job", [], [(path, b"ok")])
            plan["items"][path] = item
        if point in ("recovering", "second recovery"):
            r["recovering"] = {"1": dict(turn=1, submission_evidence=r.pop("submissions")["1"])}
    turn = a._recover_turn(r, 1, r.get("recovering", {}).get("1", {}), r["helpers"])
    assert turn["status"] == expected
    a._store_recovery(r, turn)
    if point == "second recovery":
        turn = a._recover_turn(r, 1, turn, r["helpers"])
        a._store_recovery(r, turn)
    page = read(a, r)
    if point == "before dispatch":
        assert page["next_call"] is None
        step = page["next_call_template"]
        assert step["tool"] == "worker_spawn" and page["retry_safe"] and step["template"]
        assert step["required"] == ["assignments"] and step["arguments"]["request_key"]
        assert step["arguments"]["expected_generation_id"] == r["id"]
    elif expected == "interrupted":
        assert not page["retry_safe"] and page["terminal_state"] == "unresolved"
        verbose = a._result("job", None, page["next_call"]["arguments"], CTX)
        assert not verbose.get("next_call") and not verbose["retryable"]
        from unittest.mock import patch

        with patch.object(wp, "reconcile_managed_fork"):
            closed = a.call("close", {"name": "job"}, CTX)
        assert closed["status"] == "interrupted" and "unresolved" in closed["error"]
        assert "discard_unread" in closed["suggested_action"]
    else:
        assert any(x.get("generated") for x in turn["settings"]["confirmed"]["job"]["artifacts"])
        assert turn["usage"]["usage_partial"]
        assert page["status"] == ("outputs_incomplete" if point in ("model finished", "between files") else "completed")


def test_dropped_manifest(team):
    a, r = team
    args = dict(name="job", message="produce", request_key="key", outputs=["second"])
    fp, fields = a._request_hash("send", args, [], r)
    r.update(
        requests=["key"],
        request_hashes={"key": fp},
        request_fields={"key": fields},
        pending_turns={"2": ["job"]},
        send_receipts={"key": dict(turn=2, name="job")},
    )
    a._save(r)
    a._record_dropped(r, [2], "Owner exited")
    assert r["request_origins"]["key"] == dict(name="job", turn=2, action="send")
    r["turn"] = 2
    assert read(a, r)["status"] == "completed"
    a._check_send(a._load(a._path("job")), args)


def test_unrelated_close(team, tmp_path, monkeypatch):
    a, r = team
    slot = ContainerLock(tmp_path)
    session = "c" * 32
    slot.acquire(client="stdio", session=session, worker="job")
    slot.release(session=session, worker="job", stopped=False)
    held = slot.holder()
    r["environment"] = {"mode": "none"}
    monkeypatch.setattr(agents, "_utc_now_iso", lambda: wp._iso(time.time() + 1))
    a._bury(r, dict(remote_archive="not_needed"))
    slot.clock = lambda: time.time() + 2
    account = NS(holder=lambda: None, mutex=FileLock(str(tmp_path / "account.lock")))
    leases = NS(
        legacy_slot=slot,
        home=tmp_path,
        slot=account,
        records=lambda: {},
        lock=FileLock(str(tmp_path / "lease.lock")),
        backend=NS(),
    )

    def unavailable(*args):
        raise agents.BridgeError("offline")

    monkeypatch.setattr("dot_bridge.env_access._verified_computers", unavailable)
    assert wp._reconcile_profile_stop(leases, held, False)["state"] != "released"


def test_rootless_backoff(team, monkeypatch):
    a, r = team
    a.http = True
    a.result_root = None
    r.update(
        captures={"1": {"job": {"paths": ["missing"]}}}, workers={"job": {}}, phase="completed", owner_transport="http"
    )
    r["turns"][0]["settings"] = dict(confirmed=dict(job=dict(status="completed")))

    def unavailable(*args):
        raise agents.BridgeError("offline", code="cloud_env_offline")

    a._worker_pool = lambda *args: NS(capture_session=unavailable)
    a.http_principal = r["owner_principal"]
    a._save(r)
    monkeypatch.setattr(wp, "reconcile_managed_fork", lambda *args, **kw: None)
    for _ in range(2):
        page = a.call("adopt", {"name": "job"}, NS(http_client=("test", ""), cancel_event=threading.Event()))
    assert page["next_call"]["arguments"]["ack"] and not page["retryable"]
    answer = a._result("job", None, page["next_call"]["arguments"], CTX)
    assert answer["text"] == "old" and not answer["next_call"] and not answer["retryable"]
    assert "Cannot verify" in answer["suggested_action"]


def test_cancel_intent(team):
    a, r = team
    r.update(
        status="stopping",
        phase="interrupt requested",
        turns=[],
        inflight={"1": ["job"]},
        submissions={"1": {"job": dict(state="admitted", thread_id="thread", turn_id="turn")}},
        pending_turns={"2": ["job"]},
        pending_queue={"2": {"arguments": {"interrupt": True}}},
    )
    a.clients().asb._try_recover_completed_turn = lambda *a, **k: ("cancelled", "", 1, None)
    recovered = a._recover_snapshot(r)
    a._record_dropped(r, [2], "The owner exited before delivery.")
    r["turn"] = 2
    a._store_recovery(r, recovered[1])
    page = read(a, r)
    mcp_stdio._reports_failure("worker_result", page)
    assert page["outcome"] == "cancelled_by_request"


def test_permanent_storage(team, monkeypatch):
    a, r = team
    a._save(r)
    monkeypatch.setattr(agents, "PERSIST_TIMEOUT_S", 0.05, raising=False)
    calls = []

    def fail():
        calls.append(1)
        if len(calls) > 5:
            pytest.fail("unbounded persistence")
        raise OSError("full")

    with pytest.raises(agents.BridgeError) as error:
        a._persist(("job", 1), fail)
    assert error.value.code == "registry_unavailable"
    assert not a._persisting
    with pytest.raises(agents.BridgeError):
        a.call("result", dict(name="job"), CTX)
    a.close()


def test_meter_and_ledger(team):
    from dot_bridge import asb

    a, r = team
    driver = asb.AsbTurnDriver(NS(), "thread")
    driver._checkpoint = lambda *_: None
    events = []
    driver._emit = events.append
    for value in (10, 20):
        driver._on_usage(dict(inputTokens=value, outputTokens=1))
    meter = events[-1].data["turn_usage"]
    assert meter["input_tokens"] == 30 and meter["model_calls"] == 2
    calls = []
    a.clients().profile_name = "test"
    a.clients().ledger = NS(record_turn=lambda **kw: calls.append(kw))
    r.update(
        turns=[],
        captures={"1": {"job": dict(answer="ok", images=[], paths=["x"])}},
        submissions={
            "1": {
                "job": dict(
                    submission_id="original",
                    confirmed=dict(observed_usage=meter),
                    state="admitted",
                    turn_id="remote",
                    thread_id="thread",
                )
            }
        },
    )
    t = a._recover_turn(r, 1, {}, ["job"])
    a._store_recovery(r, t)
    assert t["usage"]["input_tokens"] == 30 and t["usage"]["usage_partial"]
    assert calls[0]["submission_id"] == "original" and calls[0]["model_calls"] == 2


@pytest.mark.parametrize("durable", [True, False])
def test_parallel_capture(monkeypatch, durable):
    import hashlib

    from dot_bridge import cloud_env, result_files

    active = peak = 0
    lock = threading.Lock()
    pair = threading.Event()

    def execute(self, target, args, **kwargs):
        nonlocal active, peak
        data = args[-2].encode()
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 2:
                pair.set()
        if data != b"one":
            pair.wait(0.1)
        with lock:
            active -= 1
        return dict(exit_code=0, stdout=hashlib.sha256(data).hexdigest() + " " + base64.b64encode(data).decode())

    monkeypatch.setattr(cloud_env.EnvService, "execute", execute)
    session = NS(pool=NS(asb=None, _managed_target=lambda s: "target"), binding=lambda: {})
    paths = ["one", "two", "three", "four", "five", "six", "seven"]
    expected = [(p, p.encode()) for p in paths]
    if durable:
        saved = {}
        result_files.capture_outputs(session, paths, commit=lambda path, data: saved.update({path: data}))
        assert saved == dict(expected)
    else:
        assert result_files.capture_outputs(session, paths) == expected
    assert 2 <= peak <= 3


def test_spawn_order(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from dot_bridge.asb import WorkerStartup

    pool = object.__new__(wp.WorkerPool)
    pool.root = tmp_path
    pool.fork_concurrency = 1
    entered = threading.Event()
    order = []
    tickets = wp.ForkQueue()
    first, second = tickets.reserve(["first", "second"]).values()

    def run(name, ticket):
        startup = WorkerStartup(time.monotonic() + 5, threading.Event(), lambda *_: entered.set())
        startup.fork_ticket = ticket
        with startup.activate(), pool._fork_slot():
            order.append(name)

    with ThreadPoolExecutor(max_workers=2) as executor:
        later = executor.submit(run, "second", second)
        assert entered.wait(2)
        run("first", first)
        later.result()
    assert order == ["first", "second"]


def test_dispatch_correlation(dispatcher, monkeypatch):
    from test_fix21_k1 import call, interrupted, orphan, terminal

    d, b = dispatcher
    _, before, request = interrupted(dispatcher, monkeypatch)
    item = before["submissions"]["1"]["team"]
    assert item["client_message_id"] == request["client_user_message_id"]
    assert item["deadline_s"] > before["turn_started_s"]
    orphan(d, before)
    b.asb.listed_turns[request["thread"]] = [
        dict(terminal("foreign"), clientUserMessageId="other"),
        dict(terminal(request["turn"], "found"), clientUserMessageId=item["client_message_id"]),
    ]
    call(d, "adopt", name="team")
    assert call(d, "result", name="team", turn=1)["text"] == "found"
    assert len(b.asb.added) == 1


def test_storage_lock_timeout(team, monkeypatch):
    a, r = team
    a._own(r)
    a._save(r)
    monkeypatch.setattr(agents, "PERSIST_TIMEOUT_S", 0.05)
    with FileLock(a.lock.lock_file):
        with pytest.raises(agents.BridgeError) as err:
            a._persist(("job", 1), lambda: pytest.fail("lock not held"))
        assert err.value.code == "registry_unavailable"
        a.close()
    assert not a.lease.is_locked


def test_terminal_failure_preserves_admission(dispatcher, monkeypatch):
    from test_fix21_k1 import SPAWN, call, snapshot

    d, _ = dispatcher
    a = d.team
    save = a._save
    monkeypatch.setattr(agents, "PERSIST_TIMEOUT_S", 0.05)

    def fail(row):
        if row["turns"]:
            raise OSError("storage unavailable")
        save(row)

    monkeypatch.setattr(a, "_save", fail)
    call(d, "spawn", **SPAWN)
    until = time.monotonic() + 8
    while a.jobs and time.monotonic() < until:
        time.sleep(0.02)
    assert not a.jobs and not a._persisting
    assert snapshot(d)["submissions"]["1"]["team"]["turn_id"]
    with pytest.raises(agents.BridgeError) as error:
        a.call("result", dict(name="team"), CTX)
    assert error.value.code == "registry_unavailable"


def test_same_name_different_slot(team, tmp_path):
    a, row = team
    a._own(row)
    gate = ContainerLock(tmp_path)
    row.update(slot_owner=a.session)
    first = gate.acquire(client="stdio", session=a.session, worker="job", generation=row["id"])
    row["slot_id"] = first["slot_id"]
    replacement = gate.acquire(client="stdio", session=a.session, worker="job", generation=row["id"])
    assert not a._release_slot(row, "confirmed", "stopped")
    assert gate.holder() == replacement


def test_interrupt_scoped_to_exact_member(team):
    a, row = team
    row.update(
        helpers=["one", "two"],
        turns=[],
        status="running",
        inflight={"1": ["one", "two"]},
        submissions={
            "1": {
                h: dict(state="admitted", turn_id=h, thread_id=h, cancel_requested=h == "one") for h in ("one", "two")
            }
        },
    )
    a.clients().asb._try_recover_completed_turn = lambda *args, **kw: ("cancelled", "", 1, None)
    t = a._recover_snapshot(row)[1]
    assert a._member_answer(t, "one")["outcome"] == "cancelled_by_request"
    assert not a._member_answer(t, "two").get("outcome")


def test_reverse_arrival_at_real_gate(dispatcher, monkeypatch):
    from test_fix20_g2b import call
    from test_fix_f import wait_ready

    d, b = dispatcher
    pool = d.team._worker_pool(b)
    pool.fork_concurrency = 1
    entered = threading.Event()
    order = []
    local = threading.local()
    acquire = pool.acquire
    fork = pool._fork_available

    def delay(key, *args, **kwargs):
        local.name = key.split(":")[-1]
        if local.name == "first":
            assert entered.wait(5)
        return acquire(key, *args, **kwargs)

    def observed(*args, **kwargs):
        order.append(local.name)
        return fork(*args, **kwargs)

    original = pool._fork_slot

    def slot():
        if local.name == "second":
            entered.set()
        return original()

    monkeypatch.setattr(pool, "acquire", delay)
    monkeypatch.setattr(pool, "_fork_slot", slot)
    monkeypatch.setattr(pool, "_fork_available", observed)
    for name in ("first", "second"):
        call(d, "spawn", name=name, prompt="start")
    wait_ready(d, ["first", "second"], n=2)
    assert order == ["first", "second"]


def test_rootless_without_manifest(team):
    a, row = team
    a.http = True
    a.result_root = None
    row["captures"] = {"1": {"job": {"paths": [], "manifest_hash": "missing"}}}
    view = a._capture_view(row)
    assert view["outputs_incomplete"] and not view["retryable"]
    assert view["next_call"]["arguments"]["ack"]
    row.update(owner_transport="http")
    a.http_principal = row["owner_principal"]
    a._save(row)
    answer = a._result("job", None, view["next_call"]["arguments"], CTX)
    assert answer["text"] == "old" and answer["next_call"] is None
    assert "missing manifest" in answer["suggested_action"]
