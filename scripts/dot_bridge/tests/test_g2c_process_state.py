# SPDX-License-Identifier: 0BSD
import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from filelock import FileLock

from dot_bridge import (
    analytics,
    auth,
    catalog,
    cli,
    delegate,
    documents,
    dot_limits,
    gateway,
    install_mcp,
    runtime_env,
    sessions,
    upstream,
)
from dot_bridge.errors import BridgeError


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / ".dot_bridge"
    folder.mkdir()
    return folder


def test_catalog_start(tmp_path, monkeypatch):
    api = Mock()
    api.get_wham_models.return_value = {"models": [{"slug": "m"}]}
    clock = [0]
    cache = catalog.ModelCatalog(ttl_s=1, clock=lambda: clock[0])
    cache.rows(api, tmp_path, None)
    clock[0] = 2
    with monkeypatch.context() as m:
        m.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError))
        assert cache.rows(api, tmp_path, None)[1] == "live_stale"
    assert not cache._inflight
    cache.background = False
    assert cache.rows(api, tmp_path, None)[1] == "live"
    assert cache.fetches == 2


def test_fallback_age(tmp_path):
    path = tmp_path / "models_cache.json"
    path.write_text('{"models":[{"slug":"old"}]}')
    api = Mock()
    cache = catalog.ModelCatalog()
    assert cache.rows(api, tmp_path, None)[1] == "local_cache"
    os.utime(path, (1, 1))
    assert cache.rows(api, tmp_path, None) == ([], "none")


def test_version_late_owner(monkeypatch):
    clock = [1000.0]
    name = "g2-test"
    monkeypatch.setitem(runtime_env._VERSION_CACHE, name, ({}, 0))
    jobs = []
    monkeypatch.setattr(runtime_env, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(runtime_env.threading.Thread, "start", lambda job: jobs.append(job))
    runtime_env._ttl_cached(name, lambda: {"version": "old"})
    clock[0] += 601
    runtime_env._ttl_cached(name, lambda: {"version": "new"})
    for job in reversed(jobs):
        job.run()
    assert runtime_env._VERSION_CACHE[name][0]["version"] == "new"


def test_single_rotation(tmp_path, monkeypatch):
    manager = auth.AuthManager(tmp_path)
    creds = SimpleNamespace(account_id="a", access_token="new", claims=Mock())
    creds.claims.chatgpt_account_id = "a"
    creds.claims.is_expired.return_value = False
    started, release = threading.Event(), threading.Event()

    def rotate(*args, **kwargs):
        started.set()
        release.wait(3)
        return creds

    monkeypatch.setattr(manager, "_refresh_locked", Mock(side_effect=rotate))
    monkeypatch.setattr(auth, "load_auth_file", lambda home: creds)
    monkeypatch.setattr(auth, "FLIGHT_WAIT_SECONDS", 0.1)
    leader = threading.Thread(target=manager.refresh)
    leader.start()
    try:
        assert started.wait(1)
        assert manager.refresh(previous_access_token="old") is creds
        assert manager._refresh_locked.call_count == 1
    finally:
        release.set()
        leader.join()


def test_supervise(tmp_path, root, monkeypatch):
    instance = "a" * 32
    (root / "managed.json").write_text(json.dumps(dict(instance=instance, mode=gateway.DEFAULT_MODE, port=8040)))
    child = MagicMock()
    child.__enter__.return_value.wait.side_effect = [42] * 5 + [0]
    monkeypatch.setattr(gateway.subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(gateway.time, "sleep", lambda delay: None)
    assert gateway._supervise(root, instance, []) == 0
    assert gateway.subprocess.Popen.call_count == 6


def test_saved_policy(tmp_path, root, monkeypatch):
    gateway._save_settings(root, gateway.GatewaySettings(gateway.DEFAULT_MODE, 8041))
    (root / "gateway-settings.json").unlink()
    (root / "managed.json").write_text('{"settings":{"port":8042},"port":8043}')
    monkeypatch.setattr(gateway, "_port_free", lambda p: False)
    assert gateway._saved_settings(tmp_path)["port"] == 8041
    with pytest.raises(BridgeError) as exc:
        gateway.manage(tmp_path, "start")
    assert exc.value.code == "port_in_use"


def test_marker_scope(tmp_path, root):
    stale = root / ("stop-" + "a" * 32)
    stale.touch()
    keep = root / "stop-something-else"
    keep.touch()
    gateway._clean_stale(root)
    assert not stale.exists() and keep.exists()


def test_analytics_stalled(tmp_path, root, monkeypatch):
    ledger = analytics.AnalyticsLedger(tmp_path)
    with FileLock(ledger.lock_path):
        monkeypatch.setattr(analytics, "FileLock", lambda path, **kwargs: FileLock(path, timeout=0))
        ledger.record_turn(profile="p", plane="worker", status="completed")
        assert len(ledger.read_records()) == 1
    assert len(ledger.read_records()) == 1


def test_decoders_follow_the_processors_and_the_setting(monkeypatch):
    monkeypatch.delenv("DOT_BRIDGE_MEDIA_DECODERS", raising=False)
    for processors, count in ((1, 2), (2, 2), (5, 5), (64, 8), (None, 2)):
        monkeypatch.setattr(documents.os, "process_cpu_count", lambda n=processors: n)
        assert documents.decoder_count() == count
    for setting, count in (("1", 1), ("12", 12), ("99", 32), ("0", 2), ("many", 2)):
        monkeypatch.setenv("DOT_BRIDGE_MEDIA_DECODERS", setting)
        assert documents.decoder_count() == count


@pytest.fixture
def two_decoders(monkeypatch):
    monkeypatch.setattr(documents, "_SLOTS", threading.BoundedSemaphore(2))


def test_decoder_capacity(monkeypatch, two_decoders):
    monkeypatch.setattr(documents, "_TIMEOUT", 0.01)
    with documents._SLOTS, documents._SLOTS:
        with pytest.raises(BridgeError) as exc:
            documents.inspect_media(b"x", "x", convert=True)
        assert exc.value.code == "media_busy"
        assert exc.value.details["oldest_age_s"] >= 0 and "Retry shortly" in str(exc.value)
    monkeypatch.setattr(documents.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=0, stdout=b"{}")))
    assert documents.inspect_media(b"x", "x", convert=True) == {}


def test_twenty_workers_with_pictures_wait_for_a_decoder(monkeypatch, two_decoders):
    """Each takes 0.1 s, and two run at once. The last ones wait for almost a second, and nobody is refused."""
    runs = []

    def decode(*_, input, **__):
        runs.append(input)
        time.sleep(0.1)
        return SimpleNamespace(returncode=0, stdout=b'{"pixels": 4}')

    monkeypatch.setattr(documents.subprocess, "run", decode)
    pictures = [f"picture of worker {n}".encode() for n in range(20)]
    with ThreadPoolExecutor(20) as pool:
        for _ in range(2):  # The next request of each worker carries the same picture in its history.
            found = list(
                pool.map(
                    lambda data: documents.inspect_media(data, "image/png", convert=True, cache_scope=data), pictures
                )
            )
            assert found == [{"pixels": 4}] * 20
    assert sorted(runs) == sorted(pictures)


def test_only_good_pictures_are_remembered(monkeypatch):
    run = Mock(return_value=SimpleNamespace(returncode=2, stdout=b""))
    monkeypatch.setattr(documents.subprocess, "run", run)
    for _ in range(2):
        with pytest.raises(BridgeError):
            documents.inspect_media(b"a broken picture", "image/png", convert=True, cache_scope="scope")
    assert run.call_count == 2
    run.return_value = SimpleNamespace(returncode=0, stdout=b'{"pixels": 1}')
    monkeypatch.setattr(documents, "MAX_KNOWN_IMAGES", 2)
    for n in range(4):
        documents.inspect_media(b"picture %d" % n, "image/png", convert=True, cache_scope="scope")
    assert len(documents._KNOWN_IMAGES) == 2


def test_circuit_isolation():
    class Client:
        auth = SimpleNamespace(codex_home=None)

        @upstream.guarded("asb")
        def call(self, method, request):
            if request["threadId"] == "a":
                raise ConnectionError
            return "ok"

    client = Client()
    for _ in range(3):
        with pytest.raises(ConnectionError):
            client.call("ReadThread", {"threadId": "a"})
    with pytest.raises(BridgeError):
        client.call("ReadThread", {"threadId": "a"})
    assert client.call("ReadThread", {"threadId": "b"}) == "ok"


def test_pass_deadline(tmp_path, monkeypatch):
    now = [100000.0]
    monkeypatch.setattr(dot_limits, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(dot_limits, "scope", lambda home: "a")
    dot_limits._record(tmp_path, dot_limits.WORKER, "a", now[0])
    token = dot_limits.fleet_force(tmp_path)
    assert token
    now[0] += 301
    assert not dot_limits.fleet_force(tmp_path, token)
    assert dot_limits.blocked(dot_limits.health(tmp_path))


def test_probe_owner(tmp_path, monkeypatch):
    now = [100000.0]
    monkeypatch.setattr(dot_limits, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(dot_limits, "scope", lambda home: "a")
    dot_limits._record(tmp_path, dot_limits.WORKER, "a", now[0] - 601)
    with dot_limits.request():
        dot_limits.admit(tmp_path, claim=True)
    assert dot_limits.health(tmp_path)["probe_owner"]
    monkeypatch.setattr(dot_limits, "_probe_dead", lambda row: row.get("probe") == token)
    token = dot_limits._read(dot_limits._path(tmp_path, dot_limits.WORKER))["a"]["probe"]
    now[0] += 61
    with dot_limits.request():
        dot_limits.admit(tmp_path, claim=True)
    with dot_limits.request(), pytest.raises(BridgeError):
        dot_limits.admit(tmp_path, claim=True)


def test_preflight_reset(tmp_path, monkeypatch):
    q = analytics.QuotaInspector(None, None, analytics.AnalyticsLedger(tmp_path))

    def fetch(now):
        assert not q._lock.locked()
        return {"allowed": True}

    q._cached_preflight = {"allowed": False, "weekly_window": {"reset_at": "2001-01-01T00:00:00Z"}}
    q._cached_at = time.monotonic()
    monkeypatch.setattr(q, "_fetch_preflight", fetch)
    assert q.preflight()["allowed"]


def test_rooms(tmp_path):
    with delegate.room_turn_lock(tmp_path, room_id="a"):
        with delegate.room_turn_lock(tmp_path, timeout=0.2, room_id="b"):
            pass
        for room in ("a", None):
            with pytest.raises(delegate.RoomBusyError), delegate.room_turn_lock(tmp_path, timeout=0.02, room_id=room):
                pass


def test_room_crash(tmp_path, root):
    from test_r17_p7 import ROOM, FakeRoom, protocol, run

    room = FakeRoom(tmp_path)
    room.on_post = lambda _: room.add("u-dot", "answer")
    result = run(room, protocol())
    token = delegate.room_idempotency_token(ROOM, "fixture-key")
    journal = delegate._ReplyJournal(root, ROOM, token, None)
    journal.replaying = False
    journal.save(result.message_id)
    assert run(room, protocol()).messages == result.messages
    assert len(room.posts) == 1


def test_delegation_owner_loss(tmp_path, root):
    mgr = delegate.DelegationManager(Mock(), Mock(), ledger=analytics.AnalyticsLedger(tmp_path))
    mgr.results_root = root / "delegations"
    rid = "dlg_" + "f" * 16
    rec = delegate.DelegationRecord(rid, "subagent", "secret", None, None, status="running", durable=True)
    mgr._checkpoint(rec)
    path = mgr.results_root / (rid + ".json")
    old = time.time() - 3700
    os.utime(path, (old, old))
    assert mgr.status(rid)["status"] == "uncertain"
    assert mgr._active_slots == 0
    rec.finished_at = time.time()
    rec.status = "completed"
    mgr._checkpoint(rec)
    assert mgr.status(rid)["status"] == "completed"


def test_projects(tmp_path, root):
    reg = sessions.ProjectSessionRegistry(tmp_path)
    reg.upsert("good", {"thread_id": "t"})
    data = json.loads(reg.store_path.read_text())
    data["projects"]["bad"] = {"project_id": "bad", "thread_id": []}
    reg.store_path.write_text(json.dumps(data))
    assert reg.get("good")["thread_id"] == "t"
    reg.upsert("more", {})
    with pytest.raises(BridgeError):
        reg.get("bad")
    assert json.loads(reg.store_path.read_text())["projects"]["bad"] == data["projects"]["bad"]


def test_backup(tmp_path, root):
    target = tmp_path / "config.toml"
    target.write_text("x")
    copy = install_mcp._tracked_backup(tmp_path, target)
    (root / "backup-index.json").write_text("{")
    install_mcp._tracked_backup(tmp_path, target)
    assert copy.name in install_mcp._backup_index(tmp_path)[1]


def test_setup(tmp_path, root, monkeypatch):
    from dot_bridge.cloud_worker_env import build_spec

    monkeypatch.setattr(auth, "load_auth_file", lambda home: SimpleNamespace(account_id="a"))
    stamp = root / "setup-cloud.json"
    stamp.write_text(
        json.dumps(dict(account=hashlib.sha256(b"a").hexdigest(), ready=True, fingerprint=build_spec().fingerprint))
    )
    future = time.time() + 172800
    os.utime(stamp, (future, future))
    assert install_mcp._account_setup(tmp_path, None, True, background=False, catalog_pending=False, preview=True)


def test_recovery(tmp_path, root, capsys):
    marker = root / ("stop-" + "b" * 32)
    marker.touch()
    args = ["--codex-home", str(tmp_path), "--json", "recovery"]
    before = list(root.iterdir())
    assert cli.main([*args, "status"]) == 0
    row = json.loads(capsys.readouterr().out)["items"][0]
    assert list(root.iterdir()) == before
    assert all(k in row for k in ("cause", "age_s", "scope", "last_proof", "next_check", "expiry", "command", "ref"))
    marker.write_text("successor")
    assert cli.main([*args, "reconcile", row["ref"]]) != 0
    assert marker.read_text() == "successor"
    capsys.readouterr()
    assert cli.main([*args, "status"]) == 0
    current = json.loads(capsys.readouterr().out)["items"][0]
    assert cli.main([*args, "reconcile", current["ref"]]) == 0
    assert not marker.exists()


def test_no_resend_on_missing_history(tmp_path, monkeypatch):
    from test_r17_p7 import FakeRoom, protocol, run

    room = FakeRoom(tmp_path)
    monkeypatch.setattr(delegate, "RECONCILE_DELAY", 0)
    room.send_message = Mock(side_effect=delegate.RoomSendUncertainError("lost"))
    room.find_message_by_request_id = Mock(return_value=None)
    with pytest.raises(delegate.RoomSendUncertainError):
        run(room, protocol())
    with pytest.raises(delegate.RoomSendUncertainError):
        run(room, protocol())
    assert room.send_message.call_count == 1


def test_damaged_receipt_blocks_only_its_key(tmp_path, root):
    from test_r17_p7 import FakeRoom, protocol, run

    room = FakeRoom(tmp_path)
    room.on_post = lambda _: room.add("u-dot", "answer")
    run(room, protocol())
    next((root / "room-replies").glob("*.json")).write_text("{")
    with pytest.raises(delegate.RoomSendUncertainError):
        run(room, protocol())
    run(room, protocol(), key="independent")
    assert len(room.posts) == 2


def test_reconcile_lease(tmp_path, root):
    from dot_bridge import recovery

    marker = root / ("stop-" + "a" * 32)
    marker.touch()
    with FileLock(root / "gateway.owner"):
        item = recovery.status(tmp_path)["items"][0]
        assert recovery.reconcile(tmp_path, item["ref"])["status"] == "blocked"
        assert marker.exists()


def test_stale_probe_ref(tmp_path, root, monkeypatch):
    from dot_bridge import recovery

    now = time.time()
    monkeypatch.setattr(dot_limits, "scope", lambda home: "private-account")
    key = "private-account"
    dot_limits._record(tmp_path, dot_limits.WORKER, key, now - 601)

    def mark(token):
        dot_limits._update(
            tmp_path, dot_limits.WORKER, key, lambda row: dict(row, probe=token, probe_pid=99, probe_until=now + 300)
        )

    mark("first")
    monkeypatch.setattr(dot_limits, "_probe_dead", lambda row: True)
    item = next(i for i in recovery.status(tmp_path)["items"] if i["cause"] == "probe")
    assert key not in json.dumps(item)
    mark("second")
    assert recovery.reconcile(tmp_path, item["ref"])["status"] == "stale"
    path = dot_limits._path(tmp_path, dot_limits.WORKER)
    assert dot_limits._read(path)[key]["probe"] == "second"
    recovery.sweep(tmp_path)
    row = dot_limits._read(path)[key]
    assert row["count"] == 1 and "probe" not in row


def test_login_change_keeps_pin(tmp_path):
    pin = auth.AccountPin()
    before = SimpleNamespace(account_id="a")
    assert pin.check(before) is before
    with pytest.raises(auth.AuthError):
        pin.check(SimpleNamespace(account_id="b"))
    assert pin.check(before) is before


def test_quota_late_completion(tmp_path, monkeypatch):
    q = analytics.QuotaInspector(None, None, analytics.AnalyticsLedger(tmp_path))
    started, release = threading.Event(), threading.Event()

    def fetch(_):
        if not started.is_set():
            started.set()
            release.wait(3)
            return {"allowed": False}
        return {"allowed": True}

    monkeypatch.setattr(q, "_fetch_preflight", fetch)
    errors = []

    def slow():
        try:
            q.preflight()
        except BridgeError as exc:
            errors.append(exc.code)

    worker = threading.Thread(target=slow)
    worker.start()
    try:
        assert started.wait(1)
        q.invalidate()
        assert q.preflight()["allowed"]
    finally:
        release.set()
        worker.join()
    assert q.preflight()["allowed"] and errors == ["quota_busy"]


def test_publish_live_generation(tmp_path, root, monkeypatch):
    from dot_bridge import recovery

    instance = "b" * 32
    (root / "managed.json").write_text(json.dumps(dict(instance=instance, port=8031, mode=gateway.DEFAULT_MODE)))
    q = analytics.QuotaInspector(None, None, analytics.AnalyticsLedger(tmp_path))

    def fetch(_):
        recovery.publish(tmp_path, instance)
        items = recovery.status(tmp_path)["items"]
        row = next(r for r in items if r["cause"] == "quota_refresh")
        assert recovery.reconcile(tmp_path, row["ref"])["status"] == "blocked"
        return {"allowed": True}

    monkeypatch.setattr(q, "_fetch_preflight", fetch)
    with FileLock(root / "gateway.owner"):
        assert q.preflight()["allowed"]
        recovery.publish(tmp_path, instance)
        assert not recovery.status(tmp_path)["items"]


def test_drain_fences_lost_decrement(root, monkeypatch):
    instance = "d" * 32
    (root / "managed.json").write_text(json.dumps(dict(instance=instance, mode=gateway.DEFAULT_MODE, port=8001)))
    activity = gateway.GatewayActivity(instance, root)
    (root / f"gateway-update-{instance}").write_text("0")
    monkeypatch.setattr(gateway, "UPDATE_IDLE_SECONDS", 0)
    activity.background(1)
    assert not activity.begin_drain()
    assert activity.snapshot()["background_age_s"] >= 0
    activity.background(-1)
    assert activity.begin_drain()


def test_stalled_refresh_leader(tmp_path, monkeypatch):
    manager = auth.AuthManager(tmp_path)
    release = threading.Event()

    def rotate(*args, **kwargs):
        release.wait(0.8)
        raise RuntimeError("resumed")

    monkeypatch.setattr(manager, "_refresh_locked", Mock(side_effect=rotate))
    monkeypatch.setattr(auth, "FLIGHT_WAIT_SECONDS", 0.05)
    try:
        with pytest.raises(BridgeError):
            manager.refresh()
        with pytest.raises(BridgeError):
            manager.refresh()
        assert manager._refresh_locked.call_count == 1
    finally:
        release.set()
        if flight := auth._FLIGHTS.get(manager._key):
            assert flight.done.wait(1)


def test_unknown_policy_preserved(tmp_path, root):
    from dot_bridge import recovery

    gateway._save_settings(root, gateway.GatewaySettings(gateway.DEFAULT_MODE, 8041))
    policy = root / "gateway-settings.json"
    data = json.loads(policy.read_text())
    data["future_policy"] = True
    policy.write_text(json.dumps(data))
    for item in recovery.status(tmp_path)["items"]:
        assert recovery.reconcile(tmp_path, item["ref"])["status"] != "cleared"
    assert json.loads(policy.read_text()) == data


def test_same_size_marker_successor(tmp_path, root):
    from dot_bridge import recovery

    marker = root / ("gateway-update-" + "e" * 32)
    marker.write_text("111")
    stamp = marker.stat().st_mtime_ns
    old = recovery.status(tmp_path)["items"][0]
    marker.write_text("222")
    os.utime(marker, ns=(stamp, stamp))
    assert recovery.reconcile(tmp_path, old["ref"])["status"] == "stale"
    assert marker.read_text() == "222"


def test_recovery_refusal_is_not_cleared(tmp_path, root, monkeypatch):
    monkeypatch.setattr(dot_limits, "scope", lambda home: "private")
    from dot_bridge import recovery

    dot_limits._record(tmp_path, dot_limits.WORKER, "private", time.time())
    path = dot_limits._path(tmp_path, dot_limits.WORKER)
    before = path.read_bytes()
    item = recovery.status(tmp_path)["items"][0]
    assert item["cause"] == "worker_refusal"
    assert recovery.reconcile(tmp_path, item["ref"])["status"] == "blocked"
    assert path.read_bytes() == before


def test_live_waiter_releases(tmp_path, root, monkeypatch):
    from dot_bridge import recovery

    marker = root / ("gateway-update-" + "3" * 32)
    marker.write_text("123")
    before = recovery.status(tmp_path)["items"][0]
    original = recovery._recheck

    def race(home, item):
        marker.write_text("another generation")
        return original(home, item)

    monkeypatch.setattr(recovery, "_recheck", race)
    assert recovery.reconcile(tmp_path, before["ref"])["status"] == "stale"
    assert marker.read_text() == "another generation"


def test_durable_generation_fenced(tmp_path, root):
    mgr = delegate.DelegationManager(Mock(), Mock(), ledger=analytics.AnalyticsLedger(tmp_path))
    mgr.results_root = root / "delegations"
    rid = "dlg_" + "c" * 16
    rec = delegate.DelegationRecord(rid, "subagent", "secret", None, None, status="running", durable=True)
    mgr._checkpoint(rec)
    path = mgr.results_root / (rid + ".json")
    replacement = json.loads(path.read_text())
    replacement["generation"] = "successor"
    path.write_text(json.dumps(replacement))
    rec.status = "completed"
    rec.finished_at = time.time()
    with pytest.raises(BridgeError):
        mgr._checkpoint(rec)
    assert json.loads(path.read_text()) == replacement


def test_converters_stalled(tmp_path, monkeypatch, two_decoders):
    entered = threading.Barrier(3)
    release = threading.Event()

    def stall(*args, **kwargs):
        entered.wait(timeout=3)
        release.wait(3)
        return SimpleNamespace(returncode=0, stdout=b"{}")

    monkeypatch.setattr(documents.subprocess, "run", stall)
    monkeypatch.setattr(documents, "DECODER_QUEUE_S", 0.25)
    pool = [
        threading.Thread(target=documents.inspect_media, args=(b"x", "x"), kwargs={"convert": True}) for _ in range(2)
    ]
    for thread in pool:
        thread.start()
    try:
        entered.wait(timeout=3)
        with pytest.raises(BridgeError) as exc:
            documents.inspect_media(b"y", "y", convert=True)
        assert exc.value.details["active"] == 2
    finally:
        release.set()
        for thread in pool:
            thread.join(3)
    assert documents.decoder_status()["active"] == 0
