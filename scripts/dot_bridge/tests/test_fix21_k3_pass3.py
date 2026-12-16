# SPDX-License-Identifier: 0BSD
"""Legacy account fork recovery. Use only temporary profile state and fake inventory."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from filelock import FileLock
from test_w3_c import Compute, FakeBackend

from dot_bridge import env_access as env
from dot_bridge import worker_plane as wp
from dot_bridge.fork_ledger import ForkLedger
from dot_bridge.sessions import _atomic_write_json


@pytest.fixture
def legacy(tmp_path):
    manager = env.Environments(tmp_path, FakeBackend(), Compute())
    workers = tmp_path / ".dot_bridge" / "workers"
    agents = workers.parent / "agents"
    workers.mkdir(parents=True)
    agents.mkdir()
    generation = "1" * 32
    name = "crashed"
    key = wp.key_hash(f"agent:{generation}:{name}")
    slot = manager.slot
    slot.clock = lambda: time.time() - 7200
    held = slot.acquire(client="managed", worker=key, session="2" * 48)
    mark = dict(
        name=name, generation_id=generation, remote_archive="not_needed", closed_at=datetime.now(UTC).isoformat()
    )
    path = agents / "test.closed"
    _atomic_write_json(path, mark)
    return SimpleNamespace(
        manager=manager,
        workers=workers,
        agents=agents,
        slot=slot,
        held=held,
        mark=mark,
        path=path,
        key=key,
        journal=ForkLedger(workers, time.time),
    )


def test_legacy_release_once(legacy):
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: legacy.manager.gc(), range(2)))
    releases = [r["managed_slot"] for r in results if r.get("managed_slot", {}).get("state") == "released"]
    assert len(releases) == 1
    assert not legacy.slot.holder()
    assert legacy.manager.gc()["pending"] == []
    assert env.executor_preflight(legacy.manager.home, legacy.manager.backend, legacy.manager.asb)["ready"]
    events = legacy.journal._load()["reconciliations"]
    assert len(events) == 1
    event = next(iter(events.values()))
    assert event["state"] == "released" and event["age_s"] >= 7200
    assert (
        event["checks"]
        == releases[0]["checks"]
        == {
            "legacy": True,
            "closed_generation": True,
            "no_references": True,
            "inventory": True,
            "age": True,
            "owner_unlocked": True,
        }
    )
    assert not legacy.journal.unsettled()
    assert legacy.key not in json.dumps(releases) and legacy.held["session"] not in json.dumps(releases)


@pytest.mark.parametrize(
    "case,blocked",
    [
        ("pid", "process_identity"),
        ("process_start", "process_identity"),
        ("modern", "process_identity"),
        ("proof", "process_identity"),
        ("missing", "closed_generation"),
        ("duplicate", "closed_generation"),
        ("wrong_generation", "closed_generation"),
        ("unfinished", "closed_generation"),
        ("reopened", "active_generation"),
        ("registry", "registry"),
        ("backup", "registry_backup"),
        ("ledger", "fork_journal"),
        ("partial", "inventory"),
        ("container", "inventory"),
        ("draft", "pending_draft"),
        ("young", "age"),
        ("managed_lock", "owner_lock"),
        ("acquire_lock", "owner_lock"),
        ("session_lock", "owner_lock"),
        ("replaced", "reservation_changed"),
        ("journal_io", "journal_write"),
    ],
)
def test_legacy_blocker(legacy, monkeypatch, case, blocked):
    f = legacy
    lock = nullcontext()
    if case in ("pid", "process_start", "modern", "young"):
        extra = {
            "pid": {"pid": 123},
            "process_start": {"process_start": "123"},
            "modern": {"session": "v2-" + f.held["session"]},
            "young": {"since": time.time() - 899},
        }[case]
        f.slot._write(f.slot.path, {**f.held, **extra})
    elif case == "proof":
        _atomic_write_json(f.workers / "managed-owner.json", {"worker": f.key, "session": f.held["session"]})
    elif case == "missing":
        f.path.unlink()
    elif case == "duplicate":
        _atomic_write_json(f.agents / "duplicate.closed", f.mark)
    elif case == "wrong_generation":
        _atomic_write_json(f.path, dict(f.mark, generation_id="3" * 32))
    elif case == "unfinished":
        _atomic_write_json(f.path, dict(f.mark, remote_archive="pending"))
    elif case == "reopened":
        _atomic_write_json(f.agents / "active.json", {"id": f.mark["generation_id"], "status": "running"})
    elif case in ("registry", "backup"):
        registry = wp.WorkerRegistry(f.workers)
        path = registry.path if case == "registry" else registry.backup
        _atomic_write_json(path, {"schema_version": wp.REGISTRY_SCHEMA_VERSION, "workers": {f.key: {"status": "idle"}}})
    elif case == "ledger":
        claim = dict(worker=f.key, compute_owner=f.held["session"], compute_account="offline")
        f.journal.open("source", 0, 1, reservation=claim)
    elif case == "partial":
        f.manager.backend.list_computers = Mock(return_value={"items": [], "next_cursor": "more"})
    elif case == "container":
        f.manager.backend.list_computers = Mock(return_value={"items": [{"kind": "managed", "environment_id": "live"}]})
    elif case == "draft":
        worker = "env-" + "a" * 32
        row = dict(mode="draft", state="cleanup_pending", owner=f.held["session"], account="offline")
        f.manager._store(worker, row)
        lock = f.manager._operation(worker)
    elif case == "managed_lock":
        lock = FileLock(str(f.workers / "managed.lock"))
    elif case == "acquire_lock":
        lock = FileLock(str(f.workers / (f.key + ".acquire.lock")))
    elif case == "session_lock":
        lock = FileLock(str(f.workers / (f.held["session"] + ".owner")))
    elif case == "replaced":

        def replace(**kwargs):
            f.slot._write(f.slot.path, dict(f.held, session="b" * 48))
            return {"items": []}

        f.manager.backend.list_computers = replace
    elif case == "journal_io":
        monkeypatch.setattr(ForkLedger, "record_reconciliation", Mock(side_effect=OSError), raising=False)
    with lock:
        report = env.doctor_environments(f.manager.home, f.manager.backend, f.manager.asb)
    assert f.slot.holder() is not None
    assert report["managed_slot"]["blocked_check"] == blocked
    assert "managed_fork" in report["pending"]
    assert "env gc --json" in report["managed_slot"]["recovery"]
    assert f.key not in json.dumps(report["managed_slot"])


def test_legacy_preflight(legacy):
    m = legacy.manager
    assert env.executor_preflight(m.home, m.backend, m.asb)["ready"]
    assert not legacy.slot.holder()


@pytest.mark.parametrize(
    "change,blocked",
    [
        ("bad_backup", "registry_backup"),
        ("bad_receipt", "closed_generation"),
        ("bad_journal", "fork_journal"),
        ("time", "age"),
        ("during_read", "registry"),
        ("receipt_changed", "closed_generation"),
        ("draft_hash", "pending_draft"),
        ("later_close", "closed_generation"),
        ("future", "age"),
        ("owner", "owner_lock"),
        ("profile_owner", "owner_lock"),
        ("broken_leases", "pending_draft"),
        ("broken_owner", "pending_draft"),
        ("conflicting_start", "process_identity"),
        ("incomplete_generation", "active_generation"),
        ("ledger_source", "fork_journal"),
        ("ledger_made", "fork_journal"),
    ],
)
def test_legacy_gc_guards(legacy, change, blocked):
    f = legacy
    lock = nullcontext()
    if change == "bad_backup":
        wp.WorkerRegistry(f.workers).backup.write_text("invalid")
    elif change == "bad_receipt":
        (f.agents / "unknown.closed").write_text("invalid")
    elif change == "bad_journal":
        f.journal.path.write_text("invalid")
    elif change in ("time", "future"):
        f.slot._write(f.slot.path, dict(f.held, since=None if change == "time" else time.time() + 120))
    elif change in ("during_read", "receipt_changed"):

        def race(**kwargs):
            if change == "during_read":
                r = wp.WorkerRegistry(f.workers)
                with r.lock:
                    r.save({"other": {"compute_owner": f.held["session"]}})
            else:
                f.path.unlink()
            return {"items": []}

        f.manager.backend.list_computers = race
    elif change == "draft_hash":
        worker = "env-" + "b" * 32
        f.manager._store(
            worker,
            dict(mode="draft", state="cleanup_pending", setup_owner=wp.key_hash(f.held["session"]), account="offline"),
        )
        lock = f.manager._operation(worker)
    elif change == "later_close":
        _atomic_write_json(f.path, dict(f.mark, closed_at=wp._iso(f.held["since"] - 100)))
    elif change == "owner":
        owner = "a" * 32
        _atomic_write_json(f.path, dict(f.mark, owner=owner))
        lock = FileLock(str(f.agents / (owner + ".owner")))
    elif change == "profile_owner":
        owner = "c" * 32
        f.manager.legacy_slot.acquire(client="managed", session=owner, worker=f.mark["name"])
        lock = FileLock(str(f.agents / (owner + ".owner")))
    elif change == "broken_leases":
        f.manager.path.parent.mkdir(exist_ok=True)
        f.manager.path.write_text("invalid")
    elif change == "broken_owner":
        worker = "env-" + "b" * 32
        f.manager._store(worker, dict(mode="draft", state="cleanup_pending", owner=[], account="offline"))
        lock = f.manager._operation(worker)
    elif change == "conflicting_start":
        f.slot._write(f.slot.path, dict(f.held, owner_pid=123, owner_started_at="unknown"))
    elif change == "incomplete_generation":
        _atomic_write_json(f.agents / "active.json", {"id": [f.mark["generation_id"]]})
    elif change == "ledger_source":
        f.journal.open(f.key, 0, 1)
    elif change == "ledger_made":
        f.journal.note_made(f.key)
    with lock:
        report = f.manager.gc()
    assert report["managed_slot"]["blocked_check"] == blocked
    assert f.slot.holder() is not None
    assert "managed_fork" in report["pending"]
