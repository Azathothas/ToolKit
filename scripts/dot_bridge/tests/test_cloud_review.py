# SPDX-License-Identifier: 0BSD
"""Managed worker regressions from the independent cloud review."""

import threading
import time
from unittest.mock import Mock

import pytest
from test_agent_tools import long_waits
from test_cloud_env import computers_backend
from test_cloud_worker_env import ready_config
from test_fix_f import server, tool, wait_ready
from test_worker_plane import done, notif
from test_zero_setup import managed as managed

from dot_bridge import agents
from dot_bridge import cloud_worker_env as cloud
from dot_bridge.container_lock import ContainerLock

FILES = [{"path": "one", "content": "one"}]


@pytest.fixture
def client(tmp_path, managed, monkeypatch):
    managed.backend = computers_backend({"environment_id": "pc-env"})
    monkeypatch.setattr(agents, "CONTAINER_STOP_WAIT_S", 0.05)
    d = server(tmp_path, managed, result_root=tmp_path)
    try:
        yield d
    finally:
        d.close()


def spawn(d, **kwargs):
    return tool(d, "spawn", name="ci", environment="managed", prompt="check", **kwargs)["structuredContent"]


def wait(d, **kwargs):
    return wait_ready(d, ["ci"], **kwargs)[0]


def test_follow_up_survives_config_drift(client, managed, monkeypatch):
    spawn(client)
    assert wait(client)["status"] == "completed"
    with monkeypatch.context() as patch:
        patch.setattr(cloud.ConfigService, "find_named", lambda *a: [ready_config(install_script="stale")])
        tool(client, "send", name="ci", message="second")
        second = wait(client)
    third = tool(client, "send", name="ci", message="third")
    assert not third["isError"] and second["status"] == "completed"
    assert wait(client)["status"] == "completed" and not managed.asb.archived
    assert len(managed.asb.forks) == 1


@pytest.mark.parametrize("files", [[], FILES])
def test_busy_before_attachment_preserves_outcome(client, managed, files):

    def refused(thread, turn, text):
        managed.asb.container_of.pop(thread, None)
        return [
            notif(
                "turnCompleted",
                threadId=thread,
                turn={"id": turn, "status": "TURN_STATUS_FAILED", "error": {"message": "caas_session_limit_reached"}},
            ),
        ]

    managed.asb.script = refused
    spawn(client, **({"files": files} if files else {}))
    page = wait(client)
    assert page["error_code"] == "cloud_env_busy" and page["retry_after_s"] > 0
    assert page["remote_turn_created"] and not page["retry_safe"]
    assert len(managed.asb.forks) == len(managed.asb.archived) == 1


def test_busy_before_admission_with_files_keeps_retries(client, managed, monkeypatch):
    from dot_bridge.errors import CloudEnvBusyError

    monkeypatch.setattr(ContainerLock, "note_refused", Mock(side_effect=[0.01, 0.01, 180]))
    managed.asb.add_user_message = Mock(
        side_effect=CloudEnvBusyError("session limit reached", status_code=429, retry_after=0.01)
    )
    spawn(client, files=FILES)
    page = wait(client)
    assert page["error_code"] == "cloud_env_busy" and page["retry_after_s"] == 180
    assert len(managed.asb.forks) == len(managed.asb.archived) == 3


def block_rpc(monkeypatch, asb, method, *, guard=6):
    entered, release = threading.Event(), threading.Event()
    unary, read = asb.unary, asb.read_thread

    def blocked(name, *args, **kwargs):
        if name.endswith(method):
            entered.set()
            release.wait(guard)
        return unary(name, *args, **kwargs)

    def blocked_read(thread):
        if method == "ReadThread" and thread in asb.container_of:
            entered.set()
            release.wait(guard)
        return read(thread)

    monkeypatch.setattr(asb, "unary", blocked)
    monkeypatch.setattr(asb, "read_thread", blocked_read)
    asb.script = lambda t, n, _: [notif("itemAgentMessageDelta", threadId=t, turnId=n, delta="partial")]
    return entered, release


def test_staging_timeout_during_write(client, managed, monkeypatch):
    from dot_bridge import dots_workers, input_staging

    # Admission and upload start at different times. Advance the staging
    # deadline and its elapsed-time measurement only once WriteFile blocks.
    entered, release = block_rpc(monkeypatch, managed.asb, "WriteFile", guard=120)
    clock = Mock(wraps=time)
    offset = 0
    clock.monotonic.side_effect = lambda: time.monotonic() + offset
    monkeypatch.setattr(input_staging, "time", clock)
    monkeypatch.setattr(dots_workers, "time", clock)
    try:
        spawn(client, files=FILES, timeout_s=120)
        assert entered.wait(60)
        offset = input_staging.TOTAL_S + 1
        page = wait(client)
        assert page["error_code"] == "input_upload_failed"
        assert page["staging_ms"] >= input_staging.TOTAL_S * 1000
    finally:
        release.set()


@pytest.mark.parametrize("method", ["WriteFile", "ReadThread"])
def test_interrupt_reaps_transfer_before_close(client, managed, monkeypatch, method):
    entered, release = block_rpc(monkeypatch, managed.asb, method)
    try:
        # The fake sends no terminal event. Bound teardown even if setup fails
        # before the interrupt, and allow the upload to start on a busy host.
        spawn(client, files=FILES, timeout_s=15)
        assert entered.wait(10)
        tool(client, "send", name="ci", message="next", interrupt=True)
        with long_waits(client):
            inbox = tool(client, "wait", names=["ci"], timeout=30)["structuredContent"]
        assert inbox["ready"] and inbox["ready"][0]["error_code"] == "cancelled"
        close = tool(client, "close", name="ci")["structuredContent"]
        if close["status"] == "closed":
            assert not any(t.name == "bridge-file-transfer" for t in threading.enumerate())
        else:
            assert close["status"] == "cleanup_pending"
    finally:
        release.set()
    # The first close can return while TEAM still owns the asynchronous archive.
    wait_for_retirement(client)
    assert tool(client, "close", name="ci")["structuredContent"]["status"] == "closed"


def wait_for_retirement(client):
    with client.team.lock:
        retiring = list(client.team._retirements.values())
    for retirement in retiring:
        retirement.join(3)
        assert not retirement.is_alive()


@pytest.mark.parametrize("phase", ["running", "deleting"])
def test_disconnected_live_phase_keeps_cleanup(client, managed, monkeypatch, phase):
    spawn(client)
    assert wait(client)["status"] == "completed"
    original = managed.asb.unary

    def rpc(method, *args, **kwargs):
        result = original(method, *args, **kwargs)
        if method.endswith("ReadEnvironmentStatuses"):
            result["data"]["values"][0]["observations"] = {"phase": phase, "failure": {"code": "startup"}}
        return result

    with monkeypatch.context() as patch:
        patch.setattr(managed.asb, "unary", rpc)
        close = tool(client, "close", name="ci")["structuredContent"]
        assert close["status"] == "cleanup_pending" and client.team._path("ci").exists()
    assert tool(client, "close", name="ci")["structuredContent"]["container"] == "stopped"


def test_retained_target_survives_lookup_failure_and_restart(client, managed, monkeypatch, tmp_path):
    spawn(client)
    assert wait(client)["status"] == "completed"
    read = managed.asb.read_thread

    def after_archive(thread):
        if thread in managed.asb.archived:
            return {"thread": {}}
        raise OSError("transient")

    monkeypatch.setattr(managed.asb, "read_thread", after_archive)
    unary = managed.asb.unary

    def still_running(method, *args, **kwargs):
        reply = unary(method, *args, **kwargs)
        if method.endswith("ReadEnvironmentStatuses"):
            reply["data"]["values"][0]["observations"] = {"phase": "running"}
        return reply

    with monkeypatch.context() as pending:
        pending.setattr(managed.asb, "unary", still_running)
        first = tool(client, "close", name="ci")["structuredContent"]
        assert first["status"] == "cleanup_pending"
        client.close()
    other = server(tmp_path, managed)
    try:
        second = tool(other, "close", name="ci")["structuredContent"]
        assert second["container"] == "stopped"
    finally:
        monkeypatch.setattr(managed.asb, "read_thread", read)
        other.close()


@pytest.mark.parametrize("orphan", [False, True])
def test_replaced_or_orphaned_send_has_receipt(client, managed, tmp_path, orphan):
    started = threading.Event()
    managed.asb.script = lambda *_: started.set() or []
    spawn(client)
    assert started.wait(3)
    queued = tool(client, "send", name="ci", message="second")["structuredContent"]
    assert queued["turn"] == 2
    snapshot = client.team._load(client.team._path("ci"))
    tool(client, "send", name="ci", interrupt=True, message="third")
    wait(client, all=True)
    if orphan:
        client.close()
        client = server(tmp_path, managed)
        client.team._save(snapshot)
        tool(client, "adopt", name="ci")
    try:
        result = tool(client, "result", name="ci", turn=2)["structuredContent"]
        assert result.get("follow_up") == "dropped" and result["error_code"] == "cancelled"
        if not orphan:
            assert tool(client, "result", name="ci", turn=3)["structuredContent"]["follow_up"] == "dropped"
    finally:
        if orphan:
            client.close()


@pytest.mark.parametrize("error", [OSError, RuntimeError])
def test_transient_lookup_refuses_before_queue(client, monkeypatch, error):
    lookup = Mock(side_effect=[error("down"), [ready_config(install_script="stale")]])
    monkeypatch.setattr(cloud.ConfigService, "find_named", lookup)
    result = spawn(client)
    assert result.get("error_code") == "cloud_env_config_error" and not client.team._path("ci").exists()
    assert lookup.call_count == 1


def test_admission_and_final_check_only(client, managed, monkeypatch):
    calls = []
    unary = managed.asb.unary

    def record(method, *args, **kwargs):
        if method.endswith("/ListConfigs"):
            calls.append(kwargs["timeout"])
        return unary(method, *args, **kwargs)

    monkeypatch.setattr(managed.asb, "unary", record)
    spawn(client)
    assert wait(client)["status"] == "completed"
    assert len(calls) == 2 and max(calls) <= 10


def test_locked_publication_cancels_before_build(client, managed, monkeypatch):
    from filelock import FileLock

    pending = cloud._snapshot_pending(client.team.root.parent.parent)
    pending.parent.mkdir(parents=True, exist_ok=True)
    publish = Mock(side_effect=cloud.CloudEnvConfigError("unwanted publication"))
    monkeypatch.setattr(cloud, "_publish", publish)
    entered = threading.Event()
    original = cloud.ensure_config

    def prepare(*args, **kwargs):
        entered.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(cloud, "ensure_config", prepare)
    with FileLock(str(pending.parent / "cloud-config.lock")):
        pending.touch()
        refusal = spawn(client)
        pending.unlink()
        if not client.team._path("ci").exists():
            gate = threading.Event()
            start = client.team._try_managed

            def hold(*args):
                return start(*args) if gate.is_set() else 0.01

            monkeypatch.setattr(client.team, "_try_managed", hold)
            spawn(client)
            pending.touch()
            gate.set()
        else:
            pending.touch()
        assert entered.wait(3)
        tool(client, "close", name="ci")
        with long_waits(client):
            inbox = tool(client, "wait", names=["ci"], timeout=30)["structuredContent"]
    assert refusal.get("error_code") == "cloud_env_config_error"
    assert inbox["ready"][0]["error_code"] == "cancelled"
    publish.assert_not_called()


def test_connection_cannot_overrun_during_slow_progress(client, managed, monkeypatch):
    from dot_bridge import input_staging

    monkeypatch.setattr(input_staging, "CONNECT_S", 0.02)
    original = managed.asb.read_thread
    progress = input_staging.StagingPool.progress

    def slow_read(thread):
        if thread in managed.asb.container_of:
            time.sleep(0.04)
        return original(thread)

    def slow_progress(self, *args, **kwargs):
        if kwargs.get("staging"):
            time.sleep(0.12)
        return progress(self, *args, **kwargs)

    monkeypatch.setattr(managed.asb, "read_thread", slow_read)
    monkeypatch.setattr(input_staging.StagingPool, "progress", slow_progress)
    spawn(client, files=FILES)
    result = wait(client)
    assert result["error_code"] == "input_upload_failed"
    assert not any(managed.asb.files.values())


def test_interrupted_replacement_invalidates_manifest(client, managed, monkeypatch):
    start = [*FILES, {"path": "two", "content": "two"}]
    spawn(client, files=start)
    assert wait(client)["status"] == "completed"
    fs = next(iter(managed.asb.files.values()))
    marker = "/workspace/.dot-bridge-inputs"
    previous = fs[marker]
    entered, release = threading.Event(), threading.Event()
    unary = managed.asb.unary

    def rpc(method, request=None, **kwargs):
        if method.endswith("/WriteFile") and request["path"].endswith("/two"):
            entered.set()
            release.wait(5)
        return unary(method, request, **kwargs)

    def close():
        # The idle slot watcher can retry the archive even after the upload retirement has ended.
        changes = client.team._changes
        deadline = time.monotonic() + 30
        while True:
            observed = changes.sequence
            result = tool(client, "close", name="ci")["structuredContent"]
            if result.get("error_code") != "busy":
                return result
            remaining = deadline - time.monotonic()
            assert remaining > 0, result
            changes.wait(observed, remaining)

    with monkeypatch.context() as patch:
        patch.setattr(managed.asb, "unary", rpc)
        patch.setattr(managed.asb, "archive_thread", Mock(side_effect=OSError("down")))
        try:
            replacement = [dict(f, content="new") for f in start]
            tool(client, "send", name="ci", message="replace", files=replacement)
            assert entered.wait(3)
            tool(client, "send", name="ci", message="next", interrupt=True)
            wait(client, all=True)
            assert fs["/workspace/one"] == b"new" and fs["/workspace/two"] == b"two"
            assert fs.get(marker, b"FAILED").startswith(b"FAILED") and fs.get(marker) != previous
            assert tool(client, "send", name="ci", message="unsafe")["isError"]
        finally:
            release.set()
        wait_for_retirement(client)
        assert close()["error_code"] == "cleanup_pending"
    assert close()["status"] == "closed"


def test_extract_dot_means_result_root(client, managed, tmp_path):
    def script(t, n, text):
        body = "=== FILE: output.txt ===\nhello\n=== END FILE ==="
        return [notif("itemAgentMessageDelta", threadId=t, turnId=n, delta=body), done(t, n)]

    managed.asb.script = script
    tool(client, "spawn", name="ci", prompt="file")
    wait(client)
    assert not tool(client, "result", name="ci", extract_files=True, dest=".")["isError"]
    assert (tmp_path / "output.txt").read_text().strip() == "hello"


def test_compact_batch_previews_fit_budget(client, managed):
    body = "\U0001f680" * 200 + "\nprivate"

    def script(t, n, text):
        return [notif("itemAgentMessageDelta", threadId=t, turnId=n, delta=body), done(t, n)]

    managed.asb.script = script
    client.team.max_chars = 90
    tool(client, "spawn", name="ci", assignments=[dict(name=n, prompt=n) for n in ("alpha", "beta")])
    result = wait(client, all=True, include_text=False, verbose=True)
    rows = result["assignments"]
    assert all(r.get("first_line") and body.startswith(r["first_line"]) for r in rows)
    assert all(r["total_bytes"] == len(body.encode()) for r in rows)
    assert len(result.get("first_line", "")) + sum(len(r["first_line"]) for r in rows) <= 90


def test_unrecoverable_attachment_requires_reconciliation(client, managed, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(managed.backend, "list_computers", Mock(side_effect=OSError("unavailable")))
        spawn(client)
        assert wait(client)["status"] == "completed"
        patch.setattr(managed.asb, "read_thread", Mock(side_effect=OSError("down")))
        first = tool(client, "close", name="ci")["structuredContent"]
        assert first["status"] == "cleanup_pending"
        patch.setattr(managed.asb, "read_thread", Mock(return_value={"thread": {}}))
        close = tool(client, "close", name="ci")["structuredContent"]
        assert close["status"] == "cleanup_pending"
        assert close.get("reconciliation_required") is True
        assert "attachment" in close["retry_advice"]
    assert tool(client, "close", name="ci")["structuredContent"]["container"] == "stopped"


def test_successive_manifests_are_turn_specific(client, managed):
    spawn(client, files=FILES)
    assert wait(client)["status"] == "completed"
    fs = next(iter(managed.asb.files.values()))
    marker = "/workspace/.dot-bridge-inputs"
    assert fs[marker].startswith(b"# turn 1\n")
    tool(client, "send", name="ci", message="repeat", files=FILES)
    assert wait(client)["status"] == "completed"
    assert fs[marker].startswith(b"# turn 2\n") and fs[marker].endswith(b"  one\n")


@pytest.mark.parametrize("method", ["fork_thread", "add_user_message"])
@pytest.mark.parametrize("status,rpc", [(504, 4), (200, "DEADLINE_EXCEEDED"), (429, 4)])
def test_ambiguous_session_limit_never_replays(client, managed, monkeypatch, method, status, rpc):
    from dot_bridge.asb import _unwrap_asb_error

    monkeypatch.setattr(ContainerLock, "note_refused", lambda self: 0.01)
    original = getattr(managed.asb, method)

    def lost(*args, **kwargs):
        original(*args, **kwargs)
        raise _unwrap_asb_error(method, status, {"code": rpc, "message": "session limit reached"}, retry_after=0.01)

    operation = Mock(side_effect=lost)
    monkeypatch.setattr(managed.asb, method, operation)
    spawn(client, timeout_s=3)
    page = wait(client)
    assert operation.call_count == 1
    assert page["retry_safe"] is False
    if method == "fork_thread":
        assert page["remote_thread_created"] is None and page["remote_archive"] == "unknown"
        # The managed dispatch now has a durable intent. Close awaits its lookup.
        assert tool(client, "close", name="ci")["structuredContent"]["remote_archive"] == "pending"
    else:
        assert page["remote_turn_created"] is None


@pytest.mark.parametrize(
    "listing",
    [
        None,
        {},
        {"items": {}},
        {"items": [None]},
        {"items": [{}]},
        {"items": [{"environmentId": "pc-env", "environment_id": "other"}]},
        {"items": [], "has_more": True},
    ],
)
def test_unverified_computer_listing_blocks_upload(client, managed, monkeypatch, listing):
    monkeypatch.setattr(managed.backend, "list_computers", Mock(return_value=listing))
    spawn(client, files=FILES)
    page = wait(client)
    assert not any(managed.asb.files.values())
    assert page["status"] == "failed"


def test_camel_case_computer_never_receives_marker(client, managed, monkeypatch):
    managed.backend.list_computers = Mock(return_value={"computers": [{"environmentId": "pc-env"}]})
    original = managed.asb.read_thread

    def attached(thread):
        result = original(thread)
        if thread in managed.asb.container_of:
            result["thread"]["environments"]["values"].insert(0, {"environment_id": "pc-env"})
        return result

    monkeypatch.setattr(managed.asb, "read_thread", attached)
    spawn(client, files=FILES, timeout_s=2)
    page = wait(client)
    assert not managed.asb.files.get("pc-env")
    assert page["status"] == "completed"
    assert managed.asb.files[next(iter(managed.asb.container_of.values()))]["/workspace/one"] == b"one"


@pytest.mark.parametrize("attachments", [[], [{"environmentId": "unrelated"}]])
def test_retire_only_staged_container(client, managed, monkeypatch, attachments):
    from dot_bridge import tailnet_worker

    spawn(client, files=FILES)
    assert wait(client)["status"] == "completed"
    target = next(iter(managed.asb.container_of.values()))
    managed.asb.stopped.add("unrelated")
    leave = Mock()
    monkeypatch.setattr(tailnet_worker, "leave_before_archive", leave)
    managed.asb.read_thread = Mock(return_value={"thread": {"environments": attachments}})
    managed.asb.archive_thread = Mock(return_value={})
    close = tool(client, "close", name="ci")["structuredContent"]
    assert close["status"] == "cleanup_pending"
    assert leave.call_args.args[-1] == target
    managed.asb.stopped.add(target)
    assert tool(client, "close", name="ci")["structuredContent"]["container"] == "stopped"


def test_admitted_without_attachment_needs_reconciliation(client, managed, monkeypatch):
    monkeypatch.setattr(managed.backend, "list_computers", Mock(side_effect=OSError()))
    spawn(client)
    assert wait(client)["status"] == "completed"
    managed.asb.read_thread = Mock(return_value={"thread": {"environments": []}})
    assert tool(client, "close", name="ci")["structuredContent"]["status"] == "cleanup_pending"


def test_retry_failed_verification_keeps_exact_binding(client, managed, monkeypatch):
    from dot_bridge.errors import AsbRpcError, CloudEnvBusyError
    from dot_bridge.worker_plane import short_hash

    monkeypatch.setattr(ContainerLock, "note_refused", lambda self: 0.01)
    managed.asb.add_user_message = Mock(side_effect=CloudEnvBusyError("busy", status_code=429, retry_after=0.01))
    listing, archive = managed.asb.list_turns, managed.asb.archive_thread

    def verify(thread, **kwargs):
        if thread == "fork-2":
            raise AsbRpcError("cannot verify", status_code=400)
        return listing(thread, **kwargs)

    def fail_second(thread):
        if thread == "fork-2":
            raise AsbRpcError("cannot archive", status_code=503)
        return archive(thread)

    managed.asb.list_turns = verify
    managed.asb.archive_thread = fail_second
    spawn(client, timeout_s=180)
    wait(client)
    assert len(managed.asb.forks) == 2
    row = client.team._load(client.team._path("ci"))
    assert row["workers"]["ci"]["thread_hash"] == short_hash("fork-2", 32)
    assert row["workers"]["ci"]["generation"] == 2
    managed.asb.archive_thread = archive
    assert tool(client, "close", name="ci")["structuredContent"]["remote_archive"] == "confirmed"
    assert managed.asb.archived == ["fork-1", "fork-2"]


@pytest.mark.parametrize("draft", ["", "prefix"])
def test_driver_timeout_preserves_delta(client, managed, monkeypatch, tmp_path, draft):
    from dot_bridge.asb import AsbTurnDriver

    def timeout(driver, body):
        driver._finish("interrupted", code="turn_timeout")

    monkeypatch.setattr(AsbTurnDriver, "_on_turn_completed", timeout)
    managed.asb.script = lambda t, n, _: [notif("itemAgentMessageDelta", threadId=t, turnId=n, delta=draft), done(t, n)]
    spawn(client)
    page = wait(client)
    assert page["error_code"] == "turn_timeout" and page["text"] == draft
    assert page["partial"] is bool(draft)
    result = tool(client, "result", name="ci", save_to="saved.txt")
    # Without any draft the reply is the state of the ended turn, not a refusal that invites a corrected call.
    assert result["isError"] is bool(draft) and not (tmp_path / "saved.txt").exists()
    explicit = tool(client, "result", name="ci", save_to="saved.txt", allow_partial=True)
    assert not explicit["isError"] and bool(explicit["structuredContent"]["written"]) is bool(draft)
    if draft:
        assert (tmp_path / "saved.txt").read_text() == draft


def test_preparation_uses_slot_deadline(client, managed, monkeypatch):
    from dot_bridge.worker_plane import WorkerPool

    def delayed(*args, **kwargs):
        time.sleep(1.1)
        return {}

    monkeypatch.setattr(WorkerPool, "prepare_managed", delayed)
    monkeypatch.setattr("dot_bridge.agent_spec.MANAGED_TIMEOUT_DEFAULT_S", 1)
    spawn(client, timeout_s=15)
    page = wait(client)
    assert not managed.asb.forks and not managed.asb.added
    assert page["error_code"] == "turn_timeout"


@pytest.mark.parametrize("lookup", ["unavailable", "empty", "truncated"])
def test_recovery_separates_remote_completion_from_text(lookup):
    from test_worker_plane import FakeAsb

    from dot_bridge.asb import AsbTurnDriver
    from dot_bridge.errors import AsbRpcError

    asb = FakeAsb()
    asb.script = lambda t, n, _: [
        notif("itemAgentMessageDelta", threadId=t, turnId=n, delta="prefix"),
        notif("turnCompleted", threadId=t, turn={"id": n}),
    ]
    asb.listed_turns["t"] = [{"id": "turn-1", "status": "TURN_STATUS_COMPLETED"}]
    error = AsbRpcError("unavailable", status_code=503)
    items = {"data": {"values": []}}
    if lookup == "truncated":
        items["nextCursor"] = "more"
    asb.list_items = Mock(side_effect=error) if lookup == "unavailable" else Mock(return_value=items)
    driver = AsbTurnDriver(asb, "t")
    driver.start("go", model="m", effort=None)
    driver.wait(5)
    assert driver.text == ""
    # Even verified empty history contradicts the prefix already delivered to the reader.
    assert driver.error_code == "stream_lost" and driver.partial_text == "prefix"
    assert not driver.text_complete and driver.signals["remote_status"] == "completed"
    if lookup == "unavailable":
        # The client learns that the turn finished. The failed read is a detail of that outcome.
        assert driver.upstream_error.details == {"outcome": "answer_unreadable", "cause": error.code}


def test_managed_retry_keeps_server_minimum(client, managed, monkeypatch):
    from dot_bridge.asb import _unwrap_asb_error

    monkeypatch.setattr(ContainerLock, "note_refused", lambda self: 0.01)
    error = _unwrap_asb_error("AddUserMessage", 429, {"message": "session limit reached"}, retry_after=300.2)
    managed.asb.add_user_message = Mock(side_effect=error)
    spawn(client, timeout_s=180)
    page = wait(client)
    assert managed.asb.add_user_message.call_count == 1
    assert page["error_code"] == "cloud_env_busy" and page["retry_after_s"] == 301


def test_retry_date_uses_server_clock_and_budget():
    import httpx

    from dot_bridge.asb import AsbClient, _parse_asb_retry_after
    from dot_bridge.errors import AsbRpcError

    client = object.__new__(AsbClient)
    client._headers = Mock(return_value=({}, None))
    client.auth = Mock()
    client.asb_url = "https://example.invalid"
    client.timeout = 2
    headers = {"Date": "Sun, 06 Nov 1994 08:49:37 GMT", "Retry-After": "Sun, 06 Nov 1994 08:49:57 GMT"}
    response = httpx.Response(503, headers=headers)
    send = Mock(return_value=response)
    with httpx.Client(transport=httpx.MockTransport(send)) as transport:
        client._client = transport
        with pytest.raises(AsbRpcError) as exc:
            client.unary("ThreadService/ListTurns")
    assert send.call_count == 1 and exc.value.retry_after == 20
    assert _parse_asb_retry_after("Sun, 06 Nov 2095 08:49:57 GMT") == 86400


@pytest.mark.parametrize("header_time,refresh_time", [(11, 0), (2, 9), (2, 3)])
def test_attach_budget_includes_header_and_refresh(monkeypatch, header_time, refresh_time):
    import httpx

    from dot_bridge import upstream
    from dot_bridge.asb import AsbClient
    from dot_bridge.errors import BackendError

    clock = 0

    def spend(seconds):
        nonlocal clock
        clock += seconds

    monkeypatch.setattr(upstream, "time", Mock(monotonic=lambda: clock))
    client = object.__new__(AsbClient)
    client.auth = Mock()
    client.auth.refresh.side_effect = lambda **kw: spend(refresh_time)
    client._headers = Mock(side_effect=lambda **kw: (spend(header_time), None))
    client.asb_url = "https://example.invalid"
    durations = []

    def connect(*args, timeout, **kwargs):
        from contextlib import nullcontext

        durations.append(timeout)
        return nullcontext(httpx.Response(401 if len(durations) == 1 else 200, content=b""))

    client._client = Mock(stream=connect)
    if header_time + refresh_time >= 10:
        with pytest.raises(BackendError):
            list(client.attach("worker", timeout=10))
        assert durations == ([] if header_time >= 10 else [8])
    else:
        assert not list(client.attach("worker", timeout=10))
        assert durations == [8, 3]


@pytest.mark.parametrize("batch", [False, True])
def test_recovered_draft_can_only_be_saved_explicitly(client, managed, tmp_path, batch):
    from dot_bridge.errors import AsbRpcError

    def stream(thread, turn, _):
        managed.asb.listed_turns[thread] = [{"id": turn, "status": "TURN_STATUS_COMPLETED"}]
        return [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="draft answer"),
            notif("turnCompleted", threadId=thread, turn={"id": turn}),
        ]

    managed.asb.script = stream
    managed.asb.list_items = Mock(side_effect=AsbRpcError("offline", status_code=503))
    if batch:
        assignments = [dict(name=n, prompt=n) for n in ("ci", "other")]
        tool(client, "spawn", name="batch", environment="managed", assignments=assignments)
        wait_ready(client, ["batch"], all=True)
        page = tool(client, "result", name="ci", verbose=True)["structuredContent"]
    else:
        spawn(client)
        page = wait(client, verbose=True)
    assert page["error_code"] == "stream_lost" and page["partial"]
    confirmed = page["settings"]["confirmed"]["ci"]
    assert confirmed["remote_status"] == "completed" and confirmed["text_complete"] is False
    assert tool(client, "result", name="ci", extract_files=".")["isError"]
    assert tool(client, "result", name="ci", save_to="draft.txt")["isError"]
    assert not (tmp_path / "draft.txt").exists()
    assert not tool(client, "result", name="ci", save_to="draft.txt", allow_partial=True)["isError"]
    assert (tmp_path / "draft.txt").read_text() == "draft answer"


def test_busy_advice_rounds_up():
    from dot_bridge.errors import CloudEnvBusyError

    assert "301 seconds" in agents.error_message(CloudEnvBusyError("busy", retry_after=300.2), "cloud_env_busy")


def test_transport_429_with_deadline_never_reposts():
    import httpx

    from dot_bridge.asb import AsbClient
    from dot_bridge.errors import AsbRpcError

    client = object.__new__(AsbClient)
    client._headers = Mock(return_value=({}, None))
    client.auth = Mock()
    client.asb_url = "https://example.invalid"
    client.timeout = 5
    response = httpx.Response(429, json={"code": 4, "message": "session limit reached"})
    send = Mock(return_value=response)
    with httpx.Client(transport=httpx.MockTransport(send)) as transport:
        client._client = transport
        with pytest.raises(AsbRpcError):
            client.unary("ThreadService/AddUserMessage")
    assert send.call_count == 1


def test_quoted_limit_cannot_trigger_managed_retirement(client, managed):
    def quote(thread, turn, text):
        return [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="caas_session_limit_reached"),
            done(thread, turn),
        ]

    managed.asb.script = quote
    spawn(client)
    page = wait(client)
    assert page["status"] == "completed" and page["text"] == "caas_session_limit_reached"
    assert not managed.asb.archived and len(managed.asb.added) == 1


def test_limit_without_rejection_evidence_keeps_delay(client, managed):
    from dot_bridge.asb import _unwrap_asb_error

    error = _unwrap_asb_error("AddUserMessage", 200, {"message": "session limit reached"}, retry_after=600)
    managed.asb.add_user_message = Mock(side_effect=error)
    spawn(client)
    page = wait(client)
    assert page["submission"] == "unknown" and page["retry_safe"] is False
    assert page["retry_after_s"] == 600
    assert managed.asb.add_user_message.call_count == 1


@pytest.mark.parametrize(
    "message",
    [
        "thread not found",
        "unsupported app-server method",
        "forking a thread with an external environment is not supported",
    ],
)
def test_fork_wording_alone_cannot_trigger_another_creation(client, managed, message):
    from dot_bridge.asb import _unwrap_asb_error

    fork = managed.asb.fork_thread

    def lost(*args, **kwargs):
        reply = fork(*args, **kwargs)
        if len(managed.asb.forks) == 1:
            raise _unwrap_asb_error("ThreadService/Fork", 200, {"message": message})
        return reply

    managed.asb.fork_thread = lost
    spawn(client)
    page = wait(client)
    assert len(managed.asb.forks) == 1 and not managed.asb.added
    assert page["submission"] == page["remote_archive"] == "unknown" and not page["retry_safe"]


@pytest.mark.parametrize("wrapped", [False, True])
def test_rpc_refusal_preserves_retry_after_on_http_success(wrapped):
    import httpx

    from dot_bridge.asb import AsbClient
    from dot_bridge.errors import CloudEnvBusyError

    client = object.__new__(AsbClient)
    client._headers = Mock(return_value=({}, None))
    client.auth = Mock()
    client.asb_url = "https://example.invalid"
    client.timeout = 2
    body = {"code": 8, "message": "session limit reached"}
    response = httpx.Response(200, json={"error": body} if wrapped else body, headers={"Retry-After": "600"})
    send = Mock(return_value=response)
    with httpx.Client(transport=httpx.MockTransport(send)) as transport:
        client._client = transport
        with pytest.raises(CloudEnvBusyError) as exc:
            client.unary("ThreadService/AddUserMessage")
    assert exc.value.retry_after == 600


def test_retry_waits_for_confirmed_container_retirement(client, managed, monkeypatch):
    from dot_bridge.errors import CloudEnvBusyError

    monkeypatch.setattr(ContainerLock, "note_refused", lambda self: 0.01)
    managed.asb.archive_thread = Mock(return_value={})

    def reject(thread, *args, **kwargs):
        managed.asb.container_of[thread] = "running-container"
        raise CloudEnvBusyError("busy", status_code=429, retry_after=0.01)

    managed.asb.add_user_message = Mock(side_effect=reject)
    spawn(client)
    page = wait(client)
    assert len(managed.asb.forks) == 1 and page["error_code"] == "cleanup_pending"
    assert not page["retry_safe"]
    assert client.team._load(client.team._path("ci"))["workers"]["ci"]["generation"] == 1
    managed.asb.stopped.add("running-container")
    assert tool(client, "close", name="ci")["structuredContent"]["container"] == "stopped"


def test_conflicting_status_id_cannot_verify_stop():
    from dot_bridge.cloud_env import EnvService, wait_stopped

    asb = Mock()
    row = {"environment_id": "worker", "environmentId": "other", "observations": {"phase": "stopped"}}
    asb.unary.return_value = {"data": {"values": [row]}}
    assert wait_stopped(EnvService(asb), "worker", timeout_s=0) == "unverified"


def test_fork_refusal_honors_longer_local_cooldown(client, managed, monkeypatch):
    from dot_bridge.asb import _unwrap_asb_error

    monkeypatch.setattr(ContainerLock, "note_refused", lambda self: 300)
    error = _unwrap_asb_error("ThreadService/Fork", 429, {"message": "session limit reached"}, retry_after=0.01)
    managed.asb.fork_thread = Mock(side_effect=error)
    spawn(client, timeout_s=90)
    page = wait(client)
    assert managed.asb.fork_thread.call_count == 1
    assert page["error_code"] == "cloud_env_busy" and page["retry_after_s"] == 300
