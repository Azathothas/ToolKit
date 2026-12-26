# SPDX-License-Identifier: 0BSD
import json
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from filelock import FileLock
from test_fix20_g2b import call
from test_fix_f import tool, wait_ready
from test_qa_blind_fixes import write_catalog
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_worker_plane import fakes as fakes

from dot_bridge import agent_spec, doc_spec
from dot_bridge.asb import AsbRpcError
from dot_bridge.worker_plane import FORK_SETTLE_S, workers_command


def test_discovery(dispatcher, tmp_path):
    write_catalog(tmp_path / "home", [dict(slug=f"model-{i}", context_window=272000) for i in range(10)])
    summary = call(dispatcher[0], "capabilities")
    print("default capability bytes", len(json.dumps(summary).encode()))
    full = call(dispatcher[0], "capabilities", refresh=True)
    for key in ("model_names", "model_windows", "model_efforts", "capability_cache", "freshness"):
        assert key not in summary
        assert key in full
    assert summary["settings_paths"]["wait"] and summary["result_root"] and summary["limits"]


def test_wait_cost_is_discoverable():
    for mode, tools in doc_spec.listings():
        if "/workers" in mode:
            assert len(json.dumps({"tools": tools}).encode()) <= 8042, mode
    assert "read" in agent_spec.wait_description()
    guide = (doc_spec.HERE / "delegation.md.in").read_text(encoding="utf-8")
    assert "thousands of characters" in guide and "include_text=false" in guide


BODY = "=== FILE: saved.txt ===\nsaved\n=== END FILE ===\n=== FILE: lost.txt ===\npartial\n=== FILE: tail.txt ==="


@pytest.mark.parametrize("declared", [False, True])
@pytest.mark.parametrize("rescue", [False, True])
def test_broken_blocks(dispatcher, tmp_path, declared, rescue):
    client, bundle = dispatcher
    bundle.asb.script = respond(BODY)
    options = dict(outputs=["saved.txt", "lost.txt", "tail.txt"]) if declared else {}
    call(client, "spawn", name="worker", prompt="work", **options)
    ready = wait_ready(client, ["worker"])[0]
    if rescue:
        receipt = call(
            client, "result", name="worker", extract_files=True, allow_partial=True, expected_files=["saved.txt"]
        )
        assert (tmp_path / "saved.txt").read_bytes() == b"saved\n"
        assert receipt["files_incomplete"] == ["lost.txt", "tail.txt"]
    else:
        for receipt in (ready, call(client, "result", name="worker")):
            assert receipt["status"] == "outputs_incomplete"
            assert receipt["files_incomplete"] == ["lost.txt", "tail.txt"]
            repair = receipt["repair_call"]
            assert repair["tool"] == "worker_send" and repair["arguments"]["name"] == "worker"
        assert tool(client, "result", name="worker", extract_files=True)["isError"]
        call(client, "send", **repair["arguments"])


def test_gc_preview_and_retry(fakes):
    pool, asb, _ = fakes
    worker = pool.acquire("example", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    pool.release("example", archive=False)
    preview = workers_command(pool, "gc", dry_run=True, older_than_s=0)
    assert len(preview["would_archive"]) == 1 and worker.thread_id not in asb.archived

    asb.archive_thread = Mock(side_effect=AsbRpcError("offline"))
    assert pool.gc(older_than_s=0)["failed"] == 1
    assert pool.gc(older_than_s=0)["retry_deferred"] == 1
    assert pool.list_registry()[0]["archive_retry_at"]


@pytest.mark.parametrize("parent, state", [("different", "not_needed"), ("parent", "ambiguous")])
def test_gc_rechecks_ambiguous_fork(fakes, monkeypatch, parent, state):
    pool, asb, _ = fakes
    at = pool.clock() - FORK_SETTLE_S - 600
    ref = pool.forks.open("parent", at, at)
    pool.forks.record(ref, [], state="ambiguous", reason="incomplete_identity")
    asb.list_threads = Mock(return_value={"threads": [{"id": "candidate", "createdAt": at}]})
    asb.read_thread = Mock(return_value={"thread": {"id": "candidate", "forkedFromId": parent}})
    monkeypatch.setattr(pool, "_peer_forks", lambda: set())
    assert workers_command(pool, "gc")["uncertain_forks"][ref] == state
    asb.read_thread.assert_called_once_with("candidate")
    assert pool.forks.entry(ref)["state"] == state and not asb.archived


def test_spares_target_across_windows(fakes):
    pool, _, _ = fakes
    pool.spares_target = 1
    pool._refill(None, "m")
    pool._refill(272000, "m")
    assert sum(pool.spare_status()["ready"].values()) == 1


def test_batch_keeps_issues_on_each_member(dispatcher, tmp_path):
    client, bundle = dispatcher

    def answer(thread, turn, prompt):
        return respond(f"=== FILE: {thread}.txt ===\nkept\n=== END FILE ===\n=== FILE: {thread}.lost ===")(
            thread, turn, prompt
        )

    bundle.asb.script = answer
    call(client, "spawn", name="batch", assignments=[dict(name=n, prompt="work") for n in ("left", "right")])
    ready = wait_ready(client, ["batch"], all=True, include_text=False)[0]
    for part in ready["assignments"]:
        assert part["files_incomplete"] and part["repair_call"]["arguments"]["name"] == part["name"]
    receipt = call(client, "result", name="batch", extract_files=True, allow_partial=True)
    assert set(receipt["files_incomplete"]) == {part["files_incomplete"][0] for part in ready["assignments"]}
    for part in receipt["assignments"]:
        (path,) = part["files_incomplete"]
        assert (tmp_path / path.replace(".lost", ".txt")).read_bytes() == b"kept\n"


def test_own_janitor_expires_idle_bound_fork(fakes, monkeypatch):
    from test_worker_plane import drain

    pool, asb, _ = fakes
    worker = pool.acquire("idle", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    drain(worker.start_turn("hello", model="m", effort=None))
    later = pool.clock() + 7200
    monotonic = pool.monotonic() + 7200
    monkeypatch.setattr(pool, "clock", lambda: later)
    monkeypatch.setattr(pool, "monotonic", lambda: monotonic)
    pool.pending_outputs.add(worker.key)
    assert pool.janitor_pass()["kept"] == 1
    pool.pending_outputs.remove(worker.key)
    assert pool.janitor_pass()["archived"] == 1
    assert pool.get("idle") is None and asb.archived == [worker.thread_id]


def test_automatic_gc_honors_cleared_fork_lookup(fakes):
    pool, _, _ = fakes
    now = pool.clock()
    ref = pool.forks.open("parent", now, now)
    pool.forks.defer([ref], "owner", "name", "generation")
    assert pool.forks.clear_cleanup("owner", "name", "generation") == 1
    assert ref not in pool.forks.gc_attempts(now + 1000)
    assert ref in pool.forks.gc_attempts(now + 1000, manual=True)


@pytest.mark.parametrize("populated", [False, True])
def test_cli_gc_preview_preserves_profile(tmp_path, capsys, populated):
    from dot_bridge import cli
    from dot_bridge.worker_plane import WorkerRegistry

    write_auth_json(tmp_path)
    workers = tmp_path / ".dot_bridge" / "workers"
    if populated:
        workers.mkdir(parents=True)
        registry = WorkerRegistry(workers)
        stale = "b" * 32
        (workers / (stale + ".owner")).touch()
        with registry.lock:
            registry.save(
                {
                    "old": dict(status="archived", thread_id="expired", archived_at="2000-01-01T00:00:00Z"),
                    "orphan": dict(status="active", thread_id="abandoned", owner=stale),
                }
            )

    def snapshot():
        # The first call of a process looks for the desktop app, and PowerShell then makes AppData for a new home.
        found = [p for p in tmp_path.rglob("*") if p.relative_to(tmp_path).parts[0] != "AppData"]
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else None for p in found}

    before = snapshot()
    assert cli.main(["--codex-home", str(tmp_path), "dot-worker", "gc", "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert snapshot() == before
    assert plan["registry_reconciliation"] == dict(pruned=int(populated), orphaned=int(populated))
    assert [r["status"] for r in plan["would_archive"]] == (["idle"] if populated else [])


@pytest.mark.parametrize("status", ["active", "spare"])
@pytest.mark.parametrize("after_claim", [False, True])
def test_gc_checks_thread_alias_at_archive(fakes, monkeypatch, status, after_claim):
    pool, asb, _ = fakes
    worker = pool.acquire("idle", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    pool.release("idle", archive=False)
    owner = "c" * 32

    def add_alias():
        with pool.registry.lock:
            rows = pool.registry.load()
            rows["other"] = dict(rows[worker.key_hash], owner=owner, status=status)
            pool.registry.save(rows)

    with FileLock(str(pool.root / (owner + ".owner"))):
        if after_claim:
            claim = pool._claim_archive

            def racing_claim(*args, **kwargs):
                token = claim(*args, **kwargs)
                from dot_bridge.worker_plane import ForkArchiving

                with pytest.raises(ForkArchiving):
                    add_alias()
                return token

            monkeypatch.setattr(pool, "_claim_archive", racing_claim)
        else:
            add_alias()
            assert not pool.gc(older_than_s=0, dry_run=True)["would_archive"]
        pool.gc(older_than_s=0)
        if after_claim:
            assert worker.thread_id in asb.archived and pool._row(worker.key_hash)["status"] == "archived"
        else:
            assert worker.thread_id not in asb.archived
            assert pool._row(worker.key_hash)["status"] == "idle"


def test_fence_and_malformed_sibling_receipts(dispatcher, tmp_path):
    client, bundle = dispatcher
    bundle.asb.script = respond(
        '=== FILE: "bad.txt ===\npartial\n=== END FILE ===\n=== FILE: saved.txt ===\nkept\n=== END FILE ===\n'
        "```text path=fence.txt\ntruncated"
    )
    call(client, "spawn", name="worker", prompt="work")
    ready = wait_ready(client, ["worker"])[0]
    assert ready["status"] == "outputs_incomplete"
    assert ready["files_incomplete"] == ["bad.txt", "fence.txt"]
    assert tool(client, "result", name="worker", extract_files=True)["isError"]
    assert not (tmp_path / "saved.txt").exists()
    receipt = call(client, "result", name="worker", extract_files=True, allow_partial=True)
    assert receipt["files_incomplete"] == ready["files_incomplete"]
    assert (tmp_path / "saved.txt").read_bytes() == b"kept\n"
    assert not any((tmp_path / name).exists() for name in ready["files_incomplete"])


@pytest.mark.parametrize("opener", ['text path="broken.txt', 'text path: "broken.txt', 'file name="broken.txt'])
def test_h8c_literal_fence_is_opaque(dispatcher, tmp_path, opener):
    client, bundle = dispatcher
    fence = chr(96) * 3
    bundle.asb.script = respond(
        f"{fence}{opener}\n=== FILE: example.txt ===\nliteral\n=== END FILE ===\n{fence}\n"
        "=== FILE: sibling.txt ===\nkept\n=== END FILE ==="
    )
    call(client, "spawn", name="worker", prompt="work")
    ready = wait_ready(client, ["worker"])[0]
    assert ready["status"] == "outputs_incomplete"
    assert ready["files_incomplete"] == ["broken.txt"]
    result = call(client, "result", name="worker", extract_files=True, allow_partial=True)
    assert result["files_incomplete"] == ready["files_incomplete"]
    assert (tmp_path / "sibling.txt").read_bytes() == b"kept\n"
    assert not (tmp_path / "example.txt").exists()


@pytest.mark.parametrize("outer", ["outer.txt", '"outer.txt'])
def test_h8c_nested_file_is_opaque(outer):
    from dot_bridge.result_files import file_blocks

    skipped = []
    text = (
        f"=== FILE: {outer} ===\n=== FILE: example.txt ===\nliteral\n=== END FILE ===\n"
        "=== END FILE ===\n=== FILE: sibling.txt ===\nkept\n=== END FILE ==="
    )
    assert [(b.path, b.content) for b in file_blocks(text, incomplete=skipped)] == [("sibling.txt", "kept\n")]
    assert set(skipped) == {"outer.txt", "example.txt"}


@pytest.mark.parametrize("peer", [False, True])
def test_h8c_gc_mark_blocks_lease_during_transport(fakes, tmp_path, monkeypatch, peer):
    from concurrent.futures import ThreadPoolExecutor

    from dot_bridge.env_access import Environments
    from dot_bridge.errors import BridgeError

    pool, asb, _ = fakes
    worker = pool.acquire("idle", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    pool.release("idle", archive=False)
    env = Environments(tmp_path / "peer" if peer else pool.home, None, None)
    handle = "env-" + "1" * 32
    archive = pool._archive_quietly

    def at_transport(tid):
        marked = pool._row(worker.key_hash)
        assert marked["status"] == "archiving" and marked["archive_claim"]
        assert not pool.registry.lock.is_locked
        with ThreadPoolExecutor(1) as executor:
            with pytest.raises(BridgeError, match="archiv"):
                executor.submit(env._store, handle, dict(mode="fork", state="running", thread_id=tid)).result(timeout=3)
            executor.submit(env._store, handle, dict(mode="fork", state="running", thread_id="another")).result(
                timeout=3
            )
        return archive(tid)

    monkeypatch.setattr(pool, "_archive_quietly", at_transport)
    assert pool.gc(older_than_s=0)["archived"] == 1
    assert env.records()[handle]["thread_id"] == "another"
    assert asb.archived == [worker.thread_id] and pool._row(worker.key_hash)["status"] == "archived"


@pytest.mark.parametrize("remote", ["already_archived", "live", "unverified"])
def test_h8c_recovers_abandoned_archive(fakes, remote):
    pool, asb, _ = fakes
    worker = pool.acquire("idle", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    pool.release("idle", archive=False)
    pool.registry.update(worker.key_hash, lambda r: dict(r, status="archiving", archive_claim="old", owner=None))
    tid = worker.thread_id
    asb.read_thread = Mock(
        return_value={
            "thread": {"id": "different" if remote == "unverified" else tid},
            "isArchived": remote == "already_archived",
        }
    )
    assert pool.gc(older_than_s=0)["archived"] == int(remote != "unverified")
    asb.read_thread.assert_called_once_with(tid)
    assert asb.archived == ([tid] if remote == "live" else [])
    row = pool._row(worker.key_hash)
    assert (
        (row["status"] == "archived" and row["archive_claim"])
        if remote != "unverified"
        else (row["status"] == "archiving" and not row["owner"])
    )


def test_h8c_new_acquisition_retries_if_gc_marks_before_commit(fakes, monkeypatch):
    pool, asb, _ = fakes
    update = pool.registry.update
    marked = []

    def race(key, change):
        if not marked and asb.forks:
            tid = "fork-1"
            marked.append(tid)
            update("collector", lambda _: dict(thread_id=tid, status="archiving", archive_claim="gc", owner=pool.owner))
        return update(key, change)

    monkeypatch.setattr(pool.registry, "update", race)
    worker = pool.acquire("new", model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    assert marked and worker.thread_id != marked[0]
    assert pool._row(worker.key_hash)["thread_id"] == worker.thread_id
    assert marked[0] not in asb.archived


def test_h8d_gc_finishes_before_publication(fakes, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from dot_bridge.env_access import Environments
    from dot_bridge.worker_plane import ForkArchiving

    pool, asb, _ = fakes
    pool.registry.update("stale", lambda _: dict(status="idle", thread_id="fork-1", origin="fork", owner=None))
    update = pool.registry.update
    collected = []

    def race(key, change):
        if key != "stale" and asb.forks and not collected:
            with ThreadPoolExecutor(1) as executor:
                collected.append(executor.submit(pool.gc, older_than_s=0, limit=1).result(timeout=4))
        return update(key, change)

    monkeypatch.setattr(pool.registry, "update", race)
    options = dict(model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    worker = pool.acquire("new", **options)
    assert collected[0]["archived"] == 1 and asb.archived == ["fork-1"]
    assert worker.thread_id != "fork-1"
    assert pool._row(worker.key_hash)["thread_id"] == worker.thread_id
    tombstone = pool._row("stale")
    assert tombstone["status"] == "archived" and tombstone["archive_claim"] and tombstone["archived_at"]
    with pytest.raises(ForkArchiving):
        update("stale", lambda _: dict(status="spare", thread_id="fork-1"))
    update("stale", lambda _: dict(status="spare", thread_id="replacement"))
    env = Environments(pool.home.parent / "peer", None, None)
    with pytest.raises(ForkArchiving):
        env._store("env-" + "1" * 32, dict(mode="fork", state="running", thread_id="fork-1"))
    later = pool.clock() + 86401
    monkeypatch.setattr(pool, "clock", lambda: later)
    before = pool.registry.path.read_bytes()
    assert pool.gc(older_than_s=0, dry_run=True)["registry_reconciliation"]["pruned"] == 1
    assert pool.registry.path.read_bytes() == before
    assert pool.janitor_pass(limit=0)["pruned"] == 1
    env._store("env-" + "1" * 32, dict(mode="fork", state="running", thread_id="fork-1"))


@pytest.mark.parametrize("label", ["file path: ok.txt", "file path:", "file path:ok.txt"])
def test_h8d_colon_label(label):
    from dot_bridge.result_files import file_blocks

    issues = []
    fence = chr(96) * 3
    files = [(b.path, b.content) for b in file_blocks(f"{fence}{label}\nbody\n{fence}", incomplete=issues)]
    if label == "file path:":
        assert not files and issues == [label]
    else:
        assert files == [("ok.txt", "body\n")] and not issues


def test_h8d_empty_fence_partial_delivery(dispatcher, tmp_path):
    client, bundle = dispatcher
    fence = chr(96) * 3
    bundle.asb.script = respond(f"{fence}file path:\nbad\n{fence}\n=== FILE: kept.txt ===\nkept\n=== END FILE ===")
    call(client, "spawn", name="worker", prompt="work")
    ready = wait_ready(client, ["worker"])[0]
    assert ready["status"] == "outputs_incomplete" and ready["files_incomplete"] == ["file path:"]
    result = call(client, "result", name="worker", extract_files=True, allow_partial=True)
    assert result["files_incomplete"] == ready["files_incomplete"]
    assert (tmp_path / "kept.txt").read_bytes() == b"kept\n"
