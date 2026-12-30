# SPDX-License-Identifier: 0BSD
from unittest.mock import Mock

import pytest
from test_running_way_out import stale_work
from test_pool_recovery import h as h, managed_client, without_pool

from dot_bridge import replay


@pytest.mark.parametrize("pooled", [True, False])
def test_ordinary_environment_io(h, monkeypatch, tmp_path, pooled):
    client = managed_client(h, monkeypatch, tmp_path)
    if not pooled:
        without_pool(h, "dot")
    # Count reads, writes and locks on the replay path and requests reaching the service.
    calls = {}
    for obj, name in [
        (replay, "read_shared"),
        (replay, "atomic_write_text"),
        (replay, "owned"),
        *(
            (h.asb, name)
            for name in (
                "add_user_message",
                "attach",
                "list_turns",
                "list_items",
                "read_thread",
                "fork_thread",
                "update_config",
                "interrupt_turn",
                "archive_thread",
            )
        ),
    ]:
        calls[name] = Mock(wraps=getattr(obj, name))
        monkeypatch.setattr(obj, name, calls[name])
    assert client.post()
    counts = {k: v.call_count for k, v in calls.items()}
    assert counts == dict(
        read_shared=1 if pooled else 2,
        atomic_write_text=5,
        owned=3 if pooled else 1,
        add_user_message=1,
        attach=1,
        list_turns=4,
        list_items=1,
        read_thread=4,
        fork_thread=1,
        update_config=1,
        interrupt_turn=0,
        archive_thread=0,
    )


@pytest.mark.parametrize("pooled", [True, False])
def test_ongoing_environment_keeps_original_worker(h, monkeypatch, tmp_path, pooled):
    work = stale_work(h, monkeypatch, tmp_path, pooled, "responses")
    first = work.next("check the earlier work")
    h.service.silent = False
    assert work.post(first).status_code == 503
    work.time.seconds = 960
    for msg in (first, first, work.next("check it again")):
        reply = work.post(msg)
        assert reply.status_code == 409, reply.text
        assert len(h.asb.added) == 1 and not h.asb.interrupts


def test_warning_dates_only_observed_progress(h, monkeypatch, tmp_path):
    from datetime import UTC, datetime

    work = stale_work(h, monkeypatch, tmp_path, True, "responses")
    items = []
    monkeypatch.setattr(h.asb, "list_items", lambda *a, **kw: {"items": list(items)})
    first = work.post(work.next("check the work")).text

    def stamp(t):
        return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d %H:%M")

    assert stamp(replay.Receipt(work.prior).data["created_at"]) in first
    assert "last sign of progress is unknown" in first
    work.time.seconds = 960
    items.append({"commandExecution": {"id": "build", "status": "in_progress", "command": "private-text"}})
    warning = work.post(work.next("check again")).text
    assert stamp(replay.time.time()) in warning and "last sign of progress" in warning
    work.time.seconds += 300
    unchanged = work.post(work.next("check once more")).text
    assert stamp(replay.time.time()) not in unchanged
    assert "private-text" not in work.prior.read_text() and "private-text" not in warning


@pytest.mark.parametrize("confirm", [True, False])
def test_stop_previews_and_verifies_exact_turn(h, monkeypatch, tmp_path, capsys, confirm):
    from types import SimpleNamespace
    from test_fix21_k1_replay import operator

    work = stale_work(h, monkeypatch, tmp_path, True, "responses")
    (old,) = h.service.running()
    profile = SimpleNamespace(home=work.home, asb=h.asb)
    work.post(work.next("check"))
    ref = replay.Receipt(work.prior).reference()
    before = work.prior.read_bytes()
    preview = operator(profile, monkeypatch, capsys, "stop", ref)
    assert preview["status"] == "confirmation_required" and preview["suggested_action"].endswith(ref + " --yes")
    assert before == work.prior.read_bytes() and not h.asb.interrupts

    def interrupt(thread, *, turn_id):
        assert (thread, turn_id) == (old["thread"], old["row"]["id"])
        h.asb.interrupts.append(turn_id)
        if confirm:
            old["row"]["status"] = "TURN_STATUS_INTERRUPTED"
        raise TimeoutError()

    monkeypatch.setattr(h.asb, "interrupt_turn", interrupt)
    report = operator(profile, monkeypatch, capsys, "stop", ref, "--yes", code=0 if confirm else 1)
    assert report["status"] == ("stop_confirmed" if confirm else "stop_unconfirmed")
    assert h.asb.interrupts == [old["row"]["id"]]
    h.service.silent = False
    work.time.seconds = 960
    new = work.next("continue")
    reply = work.post(new)
    assert reply.status_code == (200 if confirm else 409)
    assert len(h.asb.added) == (2 if confirm else 1)


def test_retry_during_missing_evidence_keeps_the_warning(h, monkeypatch, tmp_path):
    work = stale_work(h, monkeypatch, tmp_path, True, "chat")
    message = work.next("check the work")
    assert work.post(message).status_code == 503
    h.service.unlisted = True
    assert work.post(message).status_code == 503
    h.service.unlisted = False
    h.service.silent = False
    work.time.seconds = 3700
    for _ in range(2):
        assert work.post(message).status_code == 409
    assert len(h.asb.added) == 1 and not h.asb.interrupts


@pytest.mark.parametrize("published", [False, True])
def test_fenced_reader_preserves_the_final_receipt(h, monkeypatch, tmp_path, published):
    from types import SimpleNamespace
    from dot_bridge.errors import BridgeError

    work = stale_work(h, monkeypatch, tmp_path, False, "responses")
    prior = replay.Receipt(work.prior)
    bridge = h.server.bridge
    state = bridge.state(h.dispatcher.profile_ctx, h.bundle)
    binding = state.store.get(prior.data["key"])
    binding.orphan = prior
    binding.orphan_since = 0
    session = state.pool.get(binding.worker_key or binding.key)
    binding.handle = SimpleNamespace(session=session, status="interrupted")
    # A receipt acquired before the previous writer finished carries an obsolete copy.
    current = replay.Receipt(work.prior)
    current.save(**(current.data | {"checks": 3}))
    if published:
        with replay.claim(work.home, current.path.stem, expire=False) as writer:
            writer.save(state="complete", checks=3)
            with pytest.raises(BridgeError, match="changed during recovery"):
                bridge._lock_binding(state, binding, receipt=writer)
            assert replay.Receipt(work.prior).data["state"] == "complete"
    else:
        with pytest.raises(BridgeError):
            bridge._lock_binding(state, binding)
    assert replay.Receipt(work.prior).data["checks"] == 3


@pytest.mark.parametrize("pooled", [False, True])
def test_restart_before_first_follow_up(h, monkeypatch, tmp_path, pooled):
    work = stale_work(h, monkeypatch, tmp_path, pooled, "responses")
    old = h.asb.added[0]["thread"]
    h.server.bridge.hand_over()
    h.restart()
    assert h.asb.container_of[old] not in h.asb.stopped
    h.service.silent = False
    for seconds in (0, 3700):
        work.time.seconds = seconds
        reply = work.post(work.next("check the work"))
        assert reply.status_code in (409, 503) and len(h.asb.added) == 1, reply.text


def test_cleanup_ignores_an_unrelated_damaged_receipt(h, monkeypatch, tmp_path):
    work = stale_work(h, monkeypatch, tmp_path, False, "responses")
    assert work.post(work.next("check the work")).status_code == 503
    (work.prior.parent / ("f" * 64 + ".json")).write_text("{")
    old = h.asb.added[0]["thread"]
    h.restart()
    assert h.asb.container_of[old] not in h.asb.stopped
    h.service.silent = False
    assert work.post(work.next("check again")).status_code in (409, 503)
    assert len(h.asb.added) == 1


@pytest.mark.parametrize("observed", [True, False])
def test_damaged_receipt_cannot_block_pool_shutdown(h, monkeypatch, tmp_path, observed):
    work = stale_work(h, monkeypatch, tmp_path, False, "responses")
    if observed:
        assert work.post(work.next("check the work")).status_code == 503
    state = h.server.bridge.state(h.dispatcher.profile_ctx, h.bundle)
    old = h.asb.container_of[h.asb.added[0]["thread"]]
    work.prior.write_text("{")
    h.stop()
    assert not state.pool._lease.is_locked and old not in h.asb.stopped


def test_missing_verified_receipt_keeps_the_worker(h, monkeypatch, tmp_path):
    work = stale_work(h, monkeypatch, tmp_path, False, "responses")
    message = work.next("check the work")
    assert work.post(message).status_code == 503
    work.prior.unlink()
    h.service.silent = False
    reply = work.post(message)
    assert reply.status_code == 503 and "still runs" in reply.text
    assert replay.Receipt(work.prior).data["phase"] == "expired"
    assert len(h.asb.added) == 1


def test_gc_keeps_a_disconnected_pc_turn(tmp_path):
    from test_cloud_env import EnvAsb, computers_backend
    from test_worker_plane import make_pool
    from dot_bridge.cloud_env import EnvironmentSpec
    from dot_bridge.worker_plane import short_hash

    service = EnvAsb()
    backend = computers_backend({"kind": "user", "status": "connected", "environment_id": "pc-env"})
    project = tmp_path / "project"
    project.mkdir()
    pool = make_pool(tmp_path, backend, service)
    try:
        session = pool.acquire(
            "case",
            model="m",
            tools=[],
            context_window=None,
            effort=None,
            developer_instructions=None,
            environment=EnvironmentSpec("pc_readonly", pc_cwd=str(project)),
        )
        service.listed_turns[session.thread_id] = [{"id": "turn", "status": "TURN_STATUS_IN_PROGRESS"}]
        with replay.claim(tmp_path, "a" * 64, expire=False) as receipt:
            receipt.save(
                state="active",
                phase="admitted",
                generation=session.generation,
                turn_id="turn",
                thread_hash=short_hash(session.thread_id, 32),
            )
            session.running_receipt = receipt.path.stem
        pool._record(session, status="idle", detach=True)
        pool.registry.update(session.key_hash, lambda row: row | {"uncertain_dispatch": receipt.locator()})
        pool.hand_over([session.key])
        preview = pool.gc(older_than_s=0, dry_run=True)
        assert not preview["would_archive"] and not preview["would_release"]
        assert pool.gc(older_than_s=0)["kept"] == 1
        assert session.thread_id not in service.archived
        service.listed_turns[session.thread_id][0]["status"] = "TURN_STATUS_INTERRUPTED"
        assert pool.gc(older_than_s=0)["archived"] == 1
        row = pool._row(session.key_hash)
        assert "running_receipt" not in row and "uncertain_dispatch" not in row
    finally:
        pool.close()


def test_mcp_guidance_distinguishes_stop_preview_from_confirmation():
    from dot_bridge.agent_spec import error_text

    help_text = error_text("upstream_unavailable")
    assert "replay stop REF" in help_text and "--yes" in help_text


def test_stop_refuses_a_changed_remote_turn(h, monkeypatch, tmp_path):
    work = stale_work(h, monkeypatch, tmp_path, True, "responses")
    assert work.post(work.next("check the work")).status_code == 503
    ref = replay.Receipt(work.prior).reference()
    assert replay.stop(work.home, ref, h.asb)["status"] == "confirmation_required"
    (old,) = h.service.running()
    old["row"]["id"] = "different-turn"
    with pytest.raises(ValueError, match="turn changed"):
        replay.stop(work.home, ref, h.asb, yes=True)
    assert not h.asb.interrupts


def test_terminal_receipt_no_longer_pins_the_worker(h, monkeypatch, tmp_path):
    work = stale_work(h, monkeypatch, tmp_path, False, "responses")
    assert work.post(work.next("check the work")).status_code == 503
    bridge = h.server.bridge
    state = bridge.state(h.dispatcher.profile_ctx, h.bundle)
    prior = replay.Receipt(work.prior)
    binding = state.store.get(prior.data["key"])
    session = state.pool.get(binding.worker_key or binding.key)
    assert session.running_receipt == work.prior.stem
    (old,) = h.service.running()
    h.service.finish(old, "finished")
    with binding.lock:
        bridge._check_prior_submission(state, binding)
    assert binding.lost_submission is None
    assert session.running_receipt is None and "running_receipt" not in state.pool._row(session.key_hash)


def test_managed_stream_restart_keeps_the_disconnected_turn(tmp_path, monkeypatch):
    from provider_harness import Harness
    from test_cloud_env import EnvAsb
    from test_reader_stop import cut, next_message, rows
    from dot_bridge import worker_plane

    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    monkeypatch.setattr(worker_plane, "_registry_directory", lambda: tmp_path / "registries")
    monkeypatch.setattr(replay, "READER_GRACE_S", 0)
    h = Harness(tmp_path, confirm_wait_seconds=0, worker_environment="managed")
    h.stop()
    h.asb = EnvAsb()
    h.start()
    try:
        thread, turn = cut(h)
        assert rows(h)[0]["status"] == 499
        h.asb.listed_turns[thread] = [dict(id=turn, status="IN_PROGRESS")]
        h.restart()
        assert h.asb.container_of[thread] not in h.asb.stopped
        reply = next_message(h)
        assert reply.status_code == 503 and "last sign of progress" in reply.text
        assert len(h.asb.added) == 1 and not h.asb.interrupts
    finally:
        h.stop()


@pytest.mark.parametrize("pooled", [False, True])
def test_failed_binding_write_keeps_the_old_worker(h, monkeypatch, tmp_path, pooled):
    from dot_bridge.errors import BridgeError
    from dot_bridge.provider_bridge import BindingStore

    save = BindingStore.save
    attempts = []

    def fail_once(store, binding, **kw):
        if binding.lost_submission and not attempts:
            attempts.append(True)
            raise BridgeError("Cannot save the binding.", code="upstream_unavailable")
        return save(store, binding, **kw)

    monkeypatch.setattr(BindingStore, "save", fail_once)
    work = stale_work(h, monkeypatch, tmp_path, pooled, "responses")
    old = h.asb.container_of[h.asb.added[0]["thread"]]
    assert attempts  # Publication is attempted when the dispatch reply is lost.
    message = work.next("check the work")
    assert work.post(message).status_code >= 400 and attempts
    h.restart()
    assert old not in h.asb.stopped
    assert work.post(message).status_code in (503, 409)
    assert len(h.asb.added) == 1


@pytest.mark.parametrize("missing", [False, True])
def test_status_finds_stop_after_client_hides_warning(h, monkeypatch, tmp_path, missing):
    work = stale_work(h, monkeypatch, tmp_path, False, "responses")
    request = work.next("check")
    work.post(request)
    if missing:
        work.prior.unlink()
    work.time.seconds = 3 * replay.PENDING_TTL
    assert work.post(request).status_code in (409, 503)
    (entry,) = replay.status(work.home, h.asb)["pending"]
    assert entry["suggested_action"].endswith("replay stop " + entry["ref"])
    assert replay.stop(work.home, entry["ref"], h.asb)["status"] == "confirmation_required"


@pytest.mark.parametrize("pooled", [False, True])
def test_unconfirmed_stop_leaves_a_fresh_conversation_available(h, monkeypatch, tmp_path, pooled):
    from test_pool_recovery import Client

    work = stale_work(h, monkeypatch, tmp_path, pooled, "responses")
    (old,) = h.service.running()
    work.time.seconds = 3 * replay.PENDING_TTL
    refused = work.post(work.next("check"))
    ref = replay.Receipt(work.prior).reference()
    report = replay.stop(work.home, ref, h.asb, yes=True)
    assert report["status"] == "stop_unconfirmed"
    assert "new conversation" in report["suggested_action"]
    assert "new conversation" in refused.text
    h.service.silent = False
    fresh = Client(h, 2).say("independent question")
    fresh.headers["x-dot-bridge-environment"] = "none"
    assert fresh.post(), fresh.failures
    assert h.service.running() == [old]
    assert len(h.asb.added) == 2 and h.asb.added[-1]["thread"] != old["thread"]


def test_observing_more_progress_preserves_the_stop_preview(h, monkeypatch, tmp_path):
    work = stale_work(h, monkeypatch, tmp_path, False, "responses")
    request = work.next("check")
    work.post(request)
    ref = replay.Receipt(work.prior).reference()
    assert replay.stop(work.home, ref, h.asb)["status"] == "confirmation_required"
    monkeypatch.setattr(h.asb, "list_items", lambda *a, **kw: {"items": [{"commandExecution": {"id": "updated"}}]})
    work.post(request)
    assert replay.stop(work.home, ref, h.asb, yes=True)["status"] == "stop_unconfirmed"
    assert len(h.asb.interrupts) == 1


@pytest.mark.parametrize("retirement", ["archived", "released", "missing"])
def test_stop_requires_the_original_worker_to_remain_available(h, monkeypatch, tmp_path, retirement):
    import json

    work = stale_work(h, monkeypatch, tmp_path, False, "responses")
    work.post(work.next("check"))
    ref = replay.Receipt(work.prior).reference()
    registry = work.home / ".dot_bridge/workers/registry.json"
    data = json.loads(registry.read_bytes())
    (key,) = [key for key, row in data["workers"].items() if row.get("running_receipt") == work.prior.stem]
    if retirement == "missing":
        del data["workers"][key]
    else:
        data["workers"][key]["status"] = retirement
    registry.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="original worker"):
        replay.stop(work.home, ref, h.asb, yes=True)
    assert not h.asb.interrupts


def test_replay_preview_during_account_pause(h, monkeypatch, tmp_path):
    from dot_bridge.gateway_share import Shares

    work = stale_work(h, monkeypatch, tmp_path, True, "responses")
    work.post(work.next("check"))
    admin = Shares(h.home)
    account = h.where()[0]
    admin.pause(account, None)
    work.prior.unlink()
    (entry,) = replay.status(work.home, h.asb)["pending"]
    assert replay.stop(work.home, entry["ref"], h.asb)["status"] == "confirmation_required"
    assert not work.prior.exists() and not h.asb.interrupts
    assert work.post(work.next("continue")).status_code != 200
    assert len(h.asb.added) == 1 and admin.paused(account, "both")
