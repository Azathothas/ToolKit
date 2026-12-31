# SPDX-License-Identifier: 0BSD
import pytest
from unittest.mock import Mock
from test_limit_wait import until
from test_pool_recovery import h as h
from test_two_gateways import client, two as two


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("loss", ["reply", "stream"])
def test_uncertain_turn_survives_killed_gateway(two, pooled, loss):
    gateways = two(managed=True, pooled=pooled)
    service = gateways.service
    service.steps = 0
    service.silent = True
    service.unlisted = "lost"
    if loss == "reply":
        service.lose["ADD_USER_MESSAGE"] = 1
    else:
        (gateways.root / "lose-stream").touch()
    one = client(gateways, 1).say()
    one.patience = 12
    one.body["stream"] = False
    assert one.post() is None
    if loss == "stream":
        assert one.failures[-1][1] == "stream_lost", one.failures
    (old,) = service.running()
    container = gateways.remote.asb.container_of[old["thread"]]
    (worker,) = gateways.workers()
    worker.kill()  # SIGKILL on Linux. No drain, restart command, or shutdown hook.
    worker.wait(10)
    gateways.proc.wait(10)
    gateways.start()
    service.silent = False
    service.unlisted = True
    if loss == "reply":
        assert one.post() is None and len(gateways.remote.asb.added) == 1
        assert container not in gateways.remote.asb.stopped
    one.say("check")
    service.connect = Mock(wraps=service.connect)
    for hidden in (True, False, True, False):
        service.unlisted = hidden
        service.connect.reset_mock()
        reply = one.post()
        assert service.running() == [old] and container not in gateways.remote.asb.stopped
        assert len(gateways.remote.asb.added) == 1 and not gateways.remote.asb.interrupts
        service.connect.assert_any_call("LIST_TURNS")
        assert reply is None and one.failures[-1][0] in (409, 503), one.message
    assert "still runs" in one.message and "replay stop" in one.message
    service.finish(old, "finished")

    def continued():
        reply = one.post()
        if reply is None:
            assert one.failures[-1][:2] == (429, "cloud_env_busy"), one.message
        return reply

    assert until(continued, 15) and len(gateways.remote.asb.added) == 2


@pytest.mark.parametrize(
    "fault",
    [
        "missing receipt",
        "damaged receipt",
        "incomplete receipt",
        "damaged binding locator",
        "damaged worker locator",
        "old receipt",
    ],
)
@pytest.mark.parametrize("pooled", [False, True])
def test_recovery_locator_ends_after_terminal_evidence(h, monkeypatch, tmp_path, fault, pooled):
    import json
    from test_running_way_out import stale_work
    from dot_bridge import replay

    work = stale_work(h, monkeypatch, tmp_path, pooled, "responses")
    (old,) = h.service.running()
    prior = replay.Receipt(work.prior)
    if fault == "missing receipt":
        work.prior.unlink()
    elif fault == "damaged receipt":
        work.prior.write_text("{")
    elif fault == "incomplete receipt":
        work.prior.write_text(json.dumps({"state": "active"}))
    elif fault == "old receipt":
        prior.save(**(prior.data | {"created_at": replay.time.time() - 2 * replay.PENDING_TTL}))
        assert prior.retire()
    elif fault == "damaged worker locator":
        path = work.home / ".dot_bridge/workers/registry.json"
        registry = json.loads(path.read_text())
        (worker,) = [row for row in registry["workers"].values() if row.get("running_receipt") == work.prior.stem]
        worker["running_receipt"] = "../invalid"
        path.write_text(json.dumps(registry))
    else:
        (path,) = (work.home / ".dot_bridge" / "bindings").glob("*.json")
        record = json.loads(path.read_text())
        record["lost_submission"] = "../invalid"
        path.write_text(json.dumps(record))
    # Reload both the damaged binding and the worker registry without a graceful close.
    bridge = h.server.bridge
    for state in bridge._states.values():
        state.pool._janitor_stop.set()
        state.pool._lease.release()
    bridge._states.clear()
    h.restart()
    msg = work.next("continue")
    h.service.unlisted = True
    assert work.post(msg).status_code in (503, 409)
    work.time.seconds = 3700
    assert work.post(msg).status_code == 409
    assert len(h.asb.added) == 1 and h.asb.container_of[old["thread"]] not in h.asb.stopped
    h.service.unlisted = False
    h.service.finish(old, "finished")
    h.service.silent = False

    def continued():
        response = work.post(msg)
        if response.status_code == 429:
            for workers in h.pools:
                workers.janitor_pass()
            return False
        assert response.status_code == 200, response.text
        return True

    assert until(continued) and len(h.asb.added) == 2
    assert work.post(msg).status_code == 200 and len(h.asb.added) == 2
    rows = json.loads((work.home / ".dot_bridge/workers/registry.json").read_text())["workers"]
    assert all("running_receipt" not in row and "uncertain_dispatch" not in row for row in rows.values())
    assert all(
        "lost_submission" not in json.loads(path.read_text())
        for path in (work.home / ".dot_bridge/bindings").glob("*.json")
    )


@pytest.mark.parametrize("pooled", [False, True])
def test_uncertain_dispatch_survives_a_failed_registry_write(h, monkeypatch, tmp_path, pooled):
    from test_running_way_out import stale_work
    from dot_bridge.errors import BridgeError
    from dot_bridge.worker_plane import WorkerRegistry

    save = WorkerRegistry.save
    failed = []

    def fail_once(registry, rows, **kwargs):
        if not failed and any(row.get("uncertain_dispatch") for row in rows.values()):
            failed.append(True)
            raise BridgeError("Cannot write the worker registry.", code="registry_busy")
        return save(registry, rows, **kwargs)

    monkeypatch.setattr(WorkerRegistry, "save", fail_once)
    work = stale_work(h, monkeypatch, tmp_path, pooled, "responses")
    assert failed
    (old,) = h.service.running()
    h.service.unlisted = True
    h.service.silent = False
    msg = work.next("check")
    for elapsed in (0, 3700, 3710):
        work.time.seconds = elapsed
        assert work.post(msg).status_code in (409, 503)
        assert h.service.running() == [old] and len(h.asb.added) == 1


def test_cleanup_releases_a_locator_after_verified_nonadmission(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import replay, worker_plane

    key = "a" * 64
    pool = SimpleNamespace(home=tmp_path, asb=Mock())
    with replay.claim(tmp_path, key, expire=False) as prior:
        prior.save(state="retired", phase="expired", prior_phase="dispatching", client_message_id="submission")

    def refused(asb, thread, saved):
        assert saved["phase"] == "dispatching"
        return replay.Lookup("not_admitted")

    monkeypatch.setattr(replay, "lookup", refused)
    assert not worker_plane.WorkerPool._running_receipt(pool, key, "old")


@pytest.mark.parametrize("cleanup", [False, True])
def test_disconnected_before_locator_publication(two, monkeypatch, cleanup):
    gateways = two(managed=True, pooled=False)
    service = gateways.service
    service.steps = 0
    service.silent = True
    service.unlisted = True
    (gateways.root / "die").write_text("after the submission")
    one = client(gateways, 1).say()
    one.patience = 15
    assert one.post() is None
    assert (gateways.root / "died").exists()
    gateways.proc.wait(10)
    (old,) = service.running()
    container = gateways.remote.asb.container_of[old["thread"]]
    if cleanup:
        from dot_bridge import worker_plane
        from test_worker_plane import FakeBackend, make_pool

        monkeypatch.setattr(worker_plane, "_registry_directory", lambda: gateways.root / "registries")
        pool = make_pool(gateways.home, FakeBackend(), gateways.remote.asb)
        try:
            preview = pool.gc(older_than_s=0, dry_run=True)
            assert not preview["would_archive"] and not preview["would_release"]
            assert pool.gc(older_than_s=0)["kept"] == 1
        finally:
            pool.close()
    gateways.start()
    service.silent = False
    one.say("check")
    reply = one.post()
    assert container not in gateways.remote.asb.stopped, "unlisted work lost its environment"
    assert reply is None and len(gateways.remote.asb.added) == 1


def test_status_reads_the_registry_once_for_a_thousand_workers(tmp_path, monkeypatch):
    import json
    import time
    from dot_bridge import replay
    from dot_bridge.worker_plane import REGISTRY_SCHEMA_VERSION, short_hash

    folder = tmp_path / ".dot_bridge"
    (folder / "workers").mkdir(parents=True)
    (folder / "replay").mkdir()
    registry = folder / "workers" / "registry.json"
    workers = {}
    for number in range(1000):
        thread = f"thread-{number}"
        key = f"{number:064x}"
        workers[key] = dict(generation=1, thread_id=thread)
        saved = dict(
            state="active",
            phase="admitted",
            created_at=time.time(),
            turn_id="turn",
            generation=1,
            thread_hash=short_hash(thread, 32),
        )
        (folder / "replay" / (key + ".json")).write_text(json.dumps(saved))
    registry.write_text(json.dumps(dict(schema_version=REGISTRY_SCHEMA_VERSION, workers=workers)))
    reads = []
    read = replay.read_shared

    def counted(path):
        if path == registry:
            reads.append(path)
            assert len(reads) == 1
        return read(path)

    monkeypatch.setattr(replay, "read_shared", counted)
    service = Mock()
    service.list_turns.return_value = {"turns": [{"id": "turn", "status": "TURN_STATUS_IN_PROGRESS"}]}
    assert len(replay.status(tmp_path, service)["pending"]) == 1000
    assert service.list_turns.call_count == 1000 and len(reads) == 1


@pytest.mark.parametrize("damage", [None, "{"])
def test_status_lists_a_missing_receipt_without_another_client_retry(h, monkeypatch, tmp_path, damage):
    from test_running_way_out import stale_work
    from dot_bridge import replay

    work = stale_work(h, monkeypatch, tmp_path, False, "responses")
    work.post(work.next("check"))
    if damage is None:
        work.prior.unlink()
    else:
        work.prior.write_text(damage)
    (entry,) = replay.status(work.home, h.asb)["pending"]
    assert entry["suggested_action"].endswith("replay stop " + entry["ref"])
    assert replay.stop(work.home, entry["ref"], h.asb)["status"] == "confirmation_required"
    assert not h.asb.interrupts
    assert (work.prior.read_text() if work.prior.exists() else None) == damage


def test_pool_status_checks_worker_evidence_before_reporting_unsent(h, monkeypatch, tmp_path):
    import json
    from dot_bridge import affinity, profiles, replay
    from test_running_way_out import stale_work

    work = stale_work(h, monkeypatch, tmp_path, True, "responses")
    work.post(work.next("check"))
    (member,) = [m for m in h.members if m.profile.codex_home == work.home]
    (h.home / ".dot_bridge/dot-pools.json").write_text(json.dumps([{"id": "fixture"}]))
    monkeypatch.setattr(profiles, "_resolve_pool", lambda *_: h.pool_config)
    monkeypatch.setattr(affinity, "open_intents", lambda _: [(member.account, work.prior.stem, 0)])
    work.prior.unlink()
    (row,) = replay.pool_status(h.dispatcher.profile_ctx)
    assert row["phase"] == "expired"
    assert row["suggested_action"] == f"dot_bridge --profile {member.profile.name} replay status"
    assert not work.prior.exists() and len(h.asb.added) == 1


@pytest.mark.parametrize("disk_error", ["ENOSPC", "EROFS"])
def test_unwritable_locator_explains_the_unknown_submission(h, monkeypatch, tmp_path, disk_error):
    import errno
    from dot_bridge import worker_plane
    from test_running_way_out import stale_work

    write = worker_plane._atomic_write_json

    def unwritable(path, record, *args, **kwargs):
        if path.name == "registry.json" and any(row.get("uncertain_dispatch") for row in record["workers"].values()):
            raise OSError(getattr(errno, disk_error), "fixture-path-must-stay-private")
        return write(path, record, *args, **kwargs)

    monkeypatch.setattr(worker_plane, "_atomic_write_json", unwritable)
    work = stale_work(h, monkeypatch, tmp_path, False, "responses")
    request = work.next("check")
    refused = work.post(request)
    assert refused.status_code == 503
    assert "Restore write access" in refused.text and "fixture-path-must-stay-private" not in refused.text
    assert len(h.asb.added) == 1 and not h.asb.interrupts
    monkeypatch.setattr(worker_plane, "_atomic_write_json", write)
    assert "still runs" in work.post(request).text
    assert len(h.asb.added) == 1 and not h.asb.interrupts


def test_two_writers_cannot_replace_an_unsettled_locator(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from types import SimpleNamespace
    from dot_bridge import provider_bridge, replay, worker_plane
    from dot_bridge.errors import BridgeError

    folder = tmp_path / ".dot_bridge"
    root = folder / "workers"
    root.mkdir(parents=True)
    monkeypatch.setattr(worker_plane, "_registry_directory", lambda: tmp_path / "registries")
    worker = "conversation"
    key = worker_plane.key_hash(worker)
    registry = worker_plane.WorkerRegistry(root)
    registry.update(key, lambda _: dict(status="idle", thread_id="thread", generation=1))
    ready = Barrier(2)

    def protect(ref):
        registry = worker_plane.WorkerRegistry(root)
        state = SimpleNamespace(
            pool=SimpleNamespace(get=lambda _: None, registry=registry),
            store=provider_bridge.BindingStore(folder / "bindings"),
        )
        prior = replay.Receipt(folder / "replay" / (ref + ".json"))
        prior.save(
            state="submitting",
            phase="dispatching",
            key=worker,
            generation=1,
            client_message_id=ref,
            thread_hash=worker_plane.short_hash("thread", 32),
        )
        binding = state.store.create(worker, "header", "scope")
        ready.wait(timeout=10)
        try:
            provider_bridge.WorkerBridge._remember_running(state, binding, prior, "thread")
        except BridgeError as exc:
            assert exc.code == "conversation_conflict"
            return None
        return ref

    with ThreadPoolExecutor(max_workers=2) as writers:
        results = list(writers.map(protect, ["a" * 64, "b" * 64]))
    assert results.count(None) == 1
    (winner,) = [ref for ref in results if ref]
    assert replay.verified_locator(registry.load()[key])["receipt"] == winner
    assert provider_bridge.BindingStore(folder / "bindings").get(worker).lost_submission == winner


def test_local_nonadmission_survives_an_unreadable_worker_index(tmp_path):
    from dot_bridge import replay

    with replay.claim(tmp_path, "a" * 64, expire=False) as prior:
        prior.save(
            state="submitting",
            phase="prepared",
            key="binding",
            generation=1,
            created_at=replay.time.time(),
            thread_hash="b" * 32,
        )
        ref = prior.reference()
    folder = tmp_path / ".dot_bridge/workers"
    folder.mkdir()
    (folder / "registry.json").write_text("{")
    assert replay.resolve(tmp_path, ref, confirm_not_admitted=True)["status"] == "cleared"


@pytest.mark.parametrize("action", ["resolve", "stop", "status"])
def test_printed_replay_reference_selects_one_profile_in_both_shells(tmp_path, action):
    import json
    import shlex
    import shutil
    import subprocess
    from dot_bridge.replay import Receipt

    receipt = Receipt(tmp_path / "receipt")
    receipt.pooled = "team's lab"
    command = receipt.command(action)
    expected = ["--profile", receipt.pooled, "replay", action]
    if action != "status":
        expected.append(receipt.reference())
    assert shlex.split(command) == ["dot_bridge", *expected]
    if not shutil.which("pwsh"):
        pytest.skip("PowerShell is required for the native argument check")
    echo = "function dot_bridge { ConvertTo-Json -Compress -InputObject @($args) }\n"
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-Command", echo + command],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert json.loads(result.stdout) == expected
