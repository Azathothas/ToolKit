# SPDX-License-Identifier: 0BSD
"""Managed staging and lost follow-up regressions."""

import hashlib
import json
import os
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
from test_cloud_env import MANAGED, EnvAsb
from test_cloud_review import FILES, spawn, wait
from test_cloud_review import client as client
from test_fix25_history import THREAD, TURN, answer, pages
from test_fix_f import tool
from test_zero_setup import managed as managed

from dot_bridge.asb import AsbClient, AsbTurnDriver
from dot_bridge.input_files import READY_MARKER, InputFile, marker_text
from dot_bridge.input_staging import StagingPool
from dot_bridge.worker_plane import WorkerSession


def stage(client, files, turn=1):
    session = object.__new__(WorkerSession)
    session.pool = SimpleNamespace(asb=client, _managed_target=lambda _: "env")
    session.environment = MANAGED
    pool = SimpleNamespace(acquire=lambda: session)
    staging = StagingPool(pool, threading.Event(), lambda *a, **kw: None, turn=turn)
    return staging.acquire().upload_files(files, timeout_s=210, marker=True, cancel_event=threading.Event())


@pytest.mark.parametrize("count", [15, 32, 4])
def test_many_files(count):
    client = EnvAsb()
    files = [InputFile(f"{i}.txt", bytes([i]) * 250000) for i in range(count)]
    files[:3] = [InputFile("sub/a b", b""), InputFile("q' $(x)", b"\x00"), InputFile("\u96ea", b"\xff")]
    if count == 4:
        files[-1] = InputFile("large", bytes(5 * 1024 * 1024))
    else:
        target = 2500000 if count == 15 else 8000000
        size = (target - 2) // (count - 3)
        for i in range(3, count):
            files[i] = InputFile(f"{i}.txt", bytes([i]) * size)

    def unpack(fs, argv, req):
        assert argv[:2] == ["sh", "-c"]
        path, digest, marker = argv[-3:]
        header, payload = fs.pop(path).split(b"\n", 1)
        assert marker == READY_MARKER and hashlib.sha256(header + b"\n").hexdigest() == digest
        assert "/workspace/" + marker not in fs
        for name, size, expected in json.loads(header):
            data, payload = payload[:size], payload[size:]
            assert hashlib.sha256(data).hexdigest() == expected
            fs["/workspace/" + name] = data
        assert not payload
        return {"exit_code": 0, "stdout": "verified"}

    client._exec = unpack
    result = stage(client, files)
    assert sum(m == "WriteFile" for m, _ in client.unary_calls) == (3 if count == 4 else 2)
    assert sum(m == "ExecuteCommand" for m, _ in client.unary_calls) == 1
    assert result["input_route"] == ("archive+per_file" if count == 4 else "archive")
    assert all(client.files["env"]["/workspace/" + f.path] == f.data for f in files)
    assert client.files["env"]["/workspace/.dot-bridge-inputs"] == b"# turn 1\n" + marker_text(files)


def test_lost_follow_up(tmp_path):
    clock = [0]
    client = object.__new__(AsbClient)
    final = "x" * 10000
    history = pages([answer(final)]).list_items
    # The final item exists only after the turn has ended.
    client.list_items = lambda *a, **kw: history(*a, **kw) if clock[0] >= 40 else {"items": []}

    def turns(*args, **kwargs):
        if clock[0] == 0:
            raise OSError("temporary")
        return {"turns": [dict(id=TURN, status="in_progress" if clock[0] < 40 else "completed")]}

    client.list_turns = turns
    driver = AsbTurnDriver(client, THREAD, clock=lambda: clock[0], drift_home=tmp_path, max_reconnects=0)
    driver.turn_id = TURN
    driver._on_text_delta({"delta": final[:6459]})
    driver._on_stream_end(None)
    assert driver.status == "running"
    for clock[0] in range(5, 41, 5):
        driver._check_silence(clock[0])
    assert driver.status == "completed"
    assert driver.text == "".join(driver._messages.emitted) == final
    assert driver.signals["recovery"]["last"] == "completed"


def test_retry_before_admission(client, managed):
    spawn(client, files=FILES)
    first = wait(client)
    assert first["route"] == "dot_worker"
    assert first["input_route"] == "per_file"
    managed.asb.corrupt_read = True
    tool(client, "send", name="ci", message="replace", files=FILES)
    page = wait(client)
    assert page["error_code"] == "input_upload_failed"
    assert "file 1/1" in page["error"] and "one" in page["error"] and "ms" in page["error"]
    assert page["thread_reused"] and page["next_call_template"]["tool"] == "worker_send"
    assert "files" in page["next_call_template"]["required"]
    assert len(managed.asb.added) == 1
    managed.asb.corrupt_read = False
    assert not tool(client, "send", name="ci", message="replace", files=FILES)["isError"]
    assert wait(client)["status"] == "completed"
    assert len(managed.asb.forks) == 1


@pytest.mark.parametrize("failure", ["missing", "corrupt"])
def test_archive_failure(failure):
    rpc = EnvAsb()
    rpc._exec = lambda *args: {"exit_code": 127 if failure == "missing" else 1, "stdout": "1"}
    files = [InputFile("a b", b""), InputFile("q' $(x)", b"\x00"), InputFile("\u96ea", b"\xff")]
    if failure == "missing":
        assert stage(rpc, files, turn=2)["input_route"] == "per_file_fallback"
        for f in files:
            assert rpc.files["env"]["/workspace/" + f.path] == f.data
    else:
        from dot_bridge.errors import BridgeError

        with pytest.raises(BridgeError):
            stage(rpc, files, turn=2)
        assert rpc.files["env"]["/workspace/.dot-bridge-inputs"].startswith(b"FAILED")
    writes = [req["path"] for method, req in rpc.unary_calls if method == "WriteFile"]
    assert writes[0] == writes[-1] == "/workspace/.dot-bridge-inputs"


def test_close_one_attach_does_not_stop_turn(tmp_path):
    from test_worker_plane import FakeAsb, notif

    from dot_bridge.asb import _StreamCloser

    rpc = FakeAsb()
    original = rpc.attach
    final = "abcde" * 2000

    def attach(thread, **kw):
        closer = _StreamCloser(SimpleNamespace(extensions={}), None, kw["cancel_event"])
        kw["on_response"](closer)
        for event in original(thread, **kw):
            yield event
            closer.close()
            return

    def script(thread, turn, text):
        rpc.listed_turns[thread] = [dict(id=turn, status="completed", items=[answer(final)["item"]])]
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=final[:6459])]

    rpc.attach = attach
    rpc.script = script
    driver = AsbTurnDriver(rpc, THREAD, drift_home=tmp_path, turn_timeout_s=3)
    driver.start("follow up", model="m", effort=None)
    assert driver.wait(2) == "completed"
    assert driver.text == "".join(driver._messages.emitted) == final
    assert len(rpc.added) == 1 and not rpc.interrupts


def test_history_retry_and_replay_gap(tmp_path):
    rpc = object.__new__(AsbClient)
    rpc.list_turns = lambda *a, **kw: {"turns": [dict(id=TURN, status="in_progress")]}
    final = "x" * 6459 + "y" * 3541
    attempts = iter([OSError(), {"items": [answer(final)]}])

    def items(*args, **kwargs):
        result = next(attempts)
        if isinstance(result, Exception):
            raise result
        return result

    rpc.list_items = items
    driver = AsbTurnDriver(rpc, THREAD, drift_home=tmp_path, max_reconnects=0)
    driver.turn_id = TURN
    driver._on_text_delta({"delta": final[:6459]})
    driver._on_stream_end(None)
    driver._messages.begin_replay()
    driver._on_text_delta({"delta": final[6459:]})
    driver._on_turn_completed({"status": "completed"})
    assert driver.status == "running"
    driver._check_silence(5)
    assert driver.status == "completed" and driver.signals["recovery"]["items"] == 2
    assert driver.text == "".join(driver._messages.emitted) == final


def test_partial_keyed_history_must_extend_prefix():
    rpc = object.__new__(AsbClient)
    rpc.list_turns = lambda *a, **kw: {
        "turns": [dict(id=TURN, status="completed", itemsView="SUMMARY", items=[answer("abc")])]
    }
    rpc.list_items = pages([answer("abcdef")]).list_items
    assert rpc._try_recover_completed_turn(THREAD, TURN, verify_history=True)[1] == "abcdef"


@pytest.mark.skipif(os.name != "posix", reason="Managed machines use POSIX directory descriptors")
@pytest.mark.parametrize("case", ["valid", "traversal", "parent_link", "leaf_link", "hard_link", "corrupt"])
def test_unpack(tmp_path, case):
    from dot_bridge.input_archive import _UNPACK

    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.write_bytes(b"unchanged")
    name = "sub/q' $(x) \u96ea"
    if case == "traversal":
        name = "../outside"
    elif case == "parent_link":
        (root / "sub").symlink_to(tmp_path)
        name = "sub/outside"
    elif case in ("leaf_link", "hard_link"):
        name = "leaf"
        if case == "leaf_link":
            (root / name).symlink_to(outside)
        else:
            os.link(outside, root / name)
    data = bytes(range(256))
    header = (json.dumps([(name, len(data), hashlib.sha256(data).hexdigest())]) + "\n").encode()
    archive = root / ".stage"
    archive.write_bytes(header + (data[::-1] if case == "corrupt" else data))
    result = subprocess.run(
        [sys.executable, "-I", "-c", _UNPACK, str(archive), hashlib.sha256(header).hexdigest(), READY_MARKER],
        cwd=root,
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert outside.read_bytes() == b"unchanged" and not archive.exists()
    if case == "valid":
        assert result.returncode == 0 and (root / name).read_bytes() == data
    else:
        assert result.returncode == 1 and result.stdout.strip() == b"0"


@pytest.mark.parametrize("ephemeral", [True, False])
def test_synchronous_followup_survives_reader_loss(ephemeral):
    from test_worker_plane import FakeAsb, notif

    rpc = FakeAsb()
    final = "x" * 6459 + "y" * 3541
    seen = []

    def script(thread, turn, text):
        states = iter(["in_progress", "completed"])
        rpc.list_turns = lambda *a, **kw: {"turns": [dict(id=turn, status=next(states))]}
        rpc.list_items = lambda *a, **kw: {"items": [answer(final)["item"]]}
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=final[:6459]), None]

    rpc.script = script
    result = AsbClient.run_turn(
        rpc, "check", thread_id=THREAD, ephemeral=ephemeral, on_delta=seen.append, max_attach_reconnects=0, timeout=3
    )
    assert result.status == "completed"
    assert result.text == "".join(seen) == final
    assert len(rpc.added) == 1 and not rpc.interrupts


def test_marker_wait_tracks_staging_budget(monkeypatch):
    from dot_bridge import input_staging
    from dot_bridge.input_files import managed_note

    monkeypatch.setattr(input_staging, "TOTAL_S", 300)
    note = managed_note([InputFile("f", b"")], first_turn=True)
    assert "330s" in note and "340s" in note and "seq 165" in note


def test_explicit_running_survives_empty_lookup(tmp_path):
    rpc = object.__new__(AsbClient)
    rpc.list_turns = lambda *a, **kw: {"turns": []}
    rpc.list_items = lambda *a, **kw: {"items": []}
    driver = AsbTurnDriver(rpc, THREAD, drift_home=tmp_path)
    driver.turn_id = TURN
    driver._on_turn_completed({"status": "in_progress"})
    assert driver.status == "running"
    driver._on_text_delta({"delta": "ok"})
    driver._on_turn_completed({"status": "completed"})
    assert driver.text == "ok"


def test_archive_write_rejection_keeps_readback_route():
    rpc = EnvAsb()
    rpc.max_write = 400
    files = [InputFile(str(i), bytes([i]) * 200) for i in range(3)]
    assert stage(rpc, files)["input_route"] == "per_file_fallback"
    assert sum(m == "ReadFile" for m, _ in rpc.unary_calls) == len(files)
    assert all(rpc.files["env"]["/workspace/" + f.path] == f.data for f in files)


def test_stop_during_unpack_prevents_publication():
    from dot_bridge.errors import BridgeError
    from dot_bridge.input_staging import _current

    rpc = EnvAsb()

    def stop(*args):
        _current.get().staging.stop.set()
        return {"exit_code": 0, "stdout": "verified"}

    rpc._exec = stop
    with pytest.raises(BridgeError):
        stage(rpc, [InputFile(str(i), b"") for i in range(3)])
    assert "/workspace/" + READY_MARKER not in rpc.files["env"]


def test_early_completion_does_not_cut_off_staging(monkeypatch):
    from dot_bridge import input_staging

    clock = [0]
    monkeypatch.setattr(input_staging, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    staging = StagingPool(None, threading.Event(), lambda *a: None)

    def publish_after_40s(_):
        clock[0] += 1
        return clock[0] == 40

    staging.published.wait = publish_after_40s
    handle = input_staging._StagingTurn(SimpleNamespace(status="completed"), staging)
    assert handle.status == "completed" and clock[0] == 40


@pytest.mark.parametrize("prefix,replay", [("", ""), ("alpha", "alpha"), ("alpha", "bet"), ("alpha", "alphabet")])
@pytest.mark.parametrize("sync", [False, True])
def test_replay_requires_history(tmp_path, monkeypatch, prefix, replay, sync):
    from unittest.mock import Mock

    from test_worker_plane import FakeAsb, done, notif

    from dot_bridge import asb

    monkeypatch.setattr(asb, "backoff", lambda *a, **kw: 0)
    rpc = FakeAsb()
    rpc.list_items = Mock(return_value={"items": [answer("alphabet")["item"]]})

    def script(t, u, text):
        rpc.listed_turns[t] = [dict(id=u, status="in_progress")]

        def delta(value):
            return notif("itemAgentMessageDelta", threadId=t, turnId=u, delta=value)

        return [delta(prefix), None, delta(replay), done(t, u)]

    rpc.script = script
    emitted = []
    if sync:
        result = AsbClient.run_turn(rpc, "ask", thread_id=THREAD, on_delta=emitted.append, timeout=4)
    else:
        result = AsbTurnDriver(rpc, THREAD, drift_home=tmp_path, turn_timeout_s=4)
        result.start("ask", model="m", effort=None)
        result.wait(3)
        emitted = result._messages.emitted
    assert result.status == "completed" and result.text == "".join(emitted) == "alphabet"
    assert rpc.list_items.call_count == len(rpc.added) == 1


@pytest.mark.parametrize("down", [False, True])
def test_reopen_traffic(tmp_path, down):
    from unittest.mock import Mock

    rpc = object.__new__(AsbClient)
    rpc.list_turns = Mock(return_value={"turns": [dict(id=TURN, status="in_progress")]})
    now = 1
    driver = AsbTurnDriver(rpc, THREAD, clock=lambda: now, max_reconnects=0, drift_home=tmp_path, turn_timeout_s=1300)
    driver._busy_tick = now
    driver.turn_id = TURN
    driver._readers.append(SimpleNamespace(is_alive=lambda: not down))
    reopened = []

    def reopen():
        reopened.append(now)
        driver._reader_lost = False
        if down:
            driver._on_stream_end(None)

    driver._reattach = reopen
    driver._on_stream_end(None)
    for now in range(2, 1202):
        driver._tick_busy(now)
        if now - driver._last_probe_at >= driver._probe_interval():
            driver._check_silence(now)
    assert driver.status == "running"
    if down:
        assert reopened[:5] == [6, 16, 36, 76, 136]
        assert rpc.list_turns.call_count == len(reopened) + 1 <= 26
    else:
        assert reopened == [6] and driver._probe_interval() == driver.idle_timeout_s
        assert 24 <= rpc.list_turns.call_count <= 29
    rpc.list_turns.return_value = {"turns": [dict(id=TURN, status="completed")]}
    rpc.list_items = pages([answer("done")]).list_items
    for now in range(1202, 1262):
        driver._tick_busy(now)
        if now - driver._last_probe_at >= driver._probe_interval():
            driver._check_silence(now)
            break
    assert driver.status == "completed" and driver.text == "done"
    rpc.list_items.assert_called_once()


def test_early_answer_flag(client, managed, monkeypatch):
    from test_worker_plane import done, notif

    from dot_bridge.input_staging import _UploadSession

    managed.asb.script = lambda t, u, _: [
        notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="Finished"),
        done(t, u),
    ]
    original = _UploadSession._wait_for_transport

    def delayed(self):
        assert self.staging.handle.wait(3) == "completed"
        return original(self)

    monkeypatch.setattr(_UploadSession, "_wait_for_transport", delayed)
    spawn(client, files=FILES)
    page = wait(client)
    assert page["text"] == "Finished" and len(managed.asb.added) == 1
    assert page["inputs_used"] is False and "before" in page["input_note"]
    assert page["input_route"] == "per_file"


def test_marker_commit_cancellation():
    from dot_bridge.errors import BridgeError
    from dot_bridge.input_staging import _current

    rpc = EnvAsb()
    original = rpc.unary
    marker = "/workspace/" + READY_MARKER

    def cancel(method, req, **kwargs):
        if method.endswith("WriteFile") and req.get("path") == marker and marker in rpc.files.get("env", {}):
            _current.get().staging.stop.set()
        return original(method, req, **kwargs)

    rpc.unary = cancel
    with pytest.raises(BridgeError) as failure:
        stage(rpc, [InputFile("a", b"x")], turn=2)
    assert failure.value.code == "cancelled" and rpc.files["env"][marker].startswith(b"# turn 2")
    assert failure.value.details["input_commit"] == "committed"


def test_managed_batch_staging_error(client, managed):
    original = managed.asb._exec

    def reject(fs, argv, req):
        if argv[0] == "sh" and "python3" in argv[2]:
            return {"exit_code": 1, "stdout": "1"}
        return original(fs, argv, req)

    managed.asb._exec = reject
    tasks = [
        dict(name=n, prompt=n, files=[dict(path=f"{n}{i}.dat", content="x") for i in range(3)])
        for n in ("left", "right")
    ]
    tool(client, "spawn", name="ci", environment="managed", assignments=tasks)
    from test_runtime_hardening import _until

    _until(lambda: not client.team.jobs)
    for n in ("left", "right"):
        page = tool(client, "result", name=n, verbose=True)["structuredContent"]
        assert page["error_code"] == "input_upload_failed"
        assert "archive verification" in page["error"] and f"{n}1.dat" in page["error"]


@pytest.mark.parametrize("blocked", [False, True])
def test_cancel_during_marker_is_visible_on_wait(client, managed, blocked):
    from dot_bridge.input_staging import _current

    spawn(client)
    assert wait(client)["status"] == "completed"
    original = managed.asb.unary
    release = threading.Event()
    markers = []

    def cancel(method, req=None, **kwargs):
        if method.endswith("WriteFile") and req["path"].endswith(READY_MARKER):
            markers.append(True)
            if len(markers) == 2:
                _current.get().staging.stop.set()
                if blocked:
                    release.wait(10)
        return original(method, req, **kwargs)

    managed.asb.unary = cancel
    try:
        tool(client, "send", name="ci", message="new inputs", files=FILES)
        page = wait(client)
        assert page["status"] == "cancelled"
        assert page["input_commit"] == ("uncertain" if blocked else "committed")
        assert "committed" in page["input_note"]
        assert len(markers) == 2 and len(managed.asb.added) == 1
    finally:
        release.set()


@pytest.mark.parametrize("lost,items", [(False, False), (True, True), (True, False)])
def test_terminal_evidence(tmp_path, lost, items):
    from unittest.mock import Mock

    rpc = object.__new__(AsbClient)
    rpc.list_turns = Mock(return_value={"turns": [dict(id=TURN, status="in_progress")]})
    rpc.list_items = Mock(return_value={"items": [answer("unrelated")]})
    driver = AsbTurnDriver(rpc, THREAD, max_reconnects=0, drift_home=tmp_path)
    driver.turn_id = TURN
    driver._on_text_delta({"delta": "alpha"})
    if lost:
        driver._on_stream_end(None)
    driver._on_turn_completed(dict(status="completed", items=[answer("alphabet")] if items else []))
    if lost and not items:
        assert driver.status == "failed" and driver.error_code == "stream_lost"
        rpc.list_items.assert_called_once()
    else:
        # Without a final message the stored history decides. It names this turn, and it has another text.
        assert driver.status == ("completed" if items else "failed")
        assert not items or driver.text == "alphabet"
        if items:
            rpc.list_items.assert_not_called()
        else:
            rpc.list_items.assert_called_once_with(THREAD, turn_id=TURN, limit=200)


def test_completion_during_marker_ack_is_not_early(client, managed):
    from test_worker_plane import done, notif

    from dot_bridge.input_staging import _current

    rpc = managed.asb
    rpc.script = lambda *_: []
    original = rpc.unary

    def publish(method, req=None, **kwargs):
        result = original(method, req, **kwargs)
        if method.endswith("WriteFile") and req["path"].endswith(READY_MARKER):
            handle = _current.get().staging.handle
            thread, turn = rpc.added[-1]["thread"], handle.turn_id
            rpc.feed(thread).put(notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="read"))
            rpc.feed(thread).put(done(thread, turn))
            assert handle.wait(3) == "completed"
        return result

    rpc.unary = publish
    spawn(client, files=FILES)
    page = wait(client)
    assert page["status"] == "completed" and page["text"] == "read"
    assert "inputs_used" not in page and "input_note" not in page


def test_quiet_replacement_checks_near_expiry(tmp_path):
    rpc = object.__new__(AsbClient)
    rpc.list_turns = lambda *a, **kw: {"turns": [dict(id=TURN, status="completed" if now >= 1201 else "running")]}
    rpc.list_items = pages([answer("alphabet")]).list_items
    now = 1
    driver = AsbTurnDriver(rpc, THREAD, clock=lambda: now, turn_timeout_s=1250, max_reconnects=0, drift_home=tmp_path)
    driver.turn_id = TURN
    driver._busy_tick = now
    driver._on_text_delta({"delta": "alpha"})
    driver._on_stream_end(None)
    driver._reader_lost = False
    for now in (51, 601, 1191, 1201):
        driver._tick_busy(now)
        if now - driver._last_probe_at >= driver._probe_interval():
            driver._check_silence(now)
    assert driver.status == "completed" and driver.text == "alphabet"


@pytest.mark.parametrize("count", [1, 3])
@pytest.mark.parametrize("landed", [True, False])
def test_input_write_recovery(monkeypatch, count, landed):
    from dot_bridge import upload_slots
    from dot_bridge.errors import AsbRpcError

    monkeypatch.setattr(upload_slots, "PAUSES", (0,))
    client = EnvAsb()
    unary, execute = client.unary, client._exec
    attempts = []

    def flaky(method, request, **kw):
        if method.endswith("/WriteFile") and not request["path"].endswith(READY_MARKER):
            attempts.append(request["path"])
            if len(attempts) == 1:
                if landed:
                    unary(method, request, **kw)
                raise AsbRpcError("lost reply", rpc_code="UNAVAILABLE")
        return unary(method, request, **kw)

    def unpack(fs, argv, req):
        if argv[:2] == ["sh", "-c"]:
            assert fs.pop(argv[-3]).endswith(b"abc")
            return {"exit_code": 0, "stdout": "verified"}
        return execute(fs, argv, req)

    client.unary, client._exec = flaky, unpack
    result = stage(client, [InputFile(str(i), bytes([97 + i])) for i in range(count)])
    assert attempts == [attempts[0]] * (1 if landed else 2)
    assert result["input_route"] == ("archive" if count == 3 else "per_file")
    assert "/workspace/" + READY_MARKER in client.files["env"]


def test_input_recovery_preserves_intervening_edit(monkeypatch):
    from dot_bridge import upload_slots
    from dot_bridge.errors import AsbRpcError, BridgeError

    monkeypatch.setattr(upload_slots, "PAUSES", (0,))
    client = EnvAsb()
    unary = client.unary
    path = "/workspace/note"
    writes = []

    def lose_reply(method, request, **kwargs):
        if method.endswith("/WriteFile") and request["path"] == path:
            writes.append(path)
            if len(writes) == 1:
                unary(method, request, **kwargs)
                client.files["env"][path] = b"editor save"
                raise AsbRpcError("lost reply", rpc_code="UNAVAILABLE")
        return unary(method, request, **kwargs)

    client.unary = lose_reply
    with pytest.raises(BridgeError):
        stage(client, [InputFile("note", b"input")])
    assert writes == [path]
    assert client.files["env"][path] == b"editor save"
    assert client.files["env"]["/workspace/" + READY_MARKER].startswith(b"FAILED")


def test_missing_archive_then_size_refusal_keeps_per_file_fallback(monkeypatch):
    from dot_bridge import upload_slots
    from dot_bridge.errors import AsbRpcError

    monkeypatch.setattr(upload_slots, "PAUSES", (0,))
    rpc = EnvAsb()
    rpc.max_write = 400
    unary = rpc.unary
    interrupted = False

    def send(method, request, **kw):
        nonlocal interrupted
        if method.endswith("/WriteFile") and not interrupted:
            interrupted = True
            raise AsbRpcError("lost connection", rpc_code="UNAVAILABLE")
        return unary(method, request, **kw)

    rpc.unary = send
    files = [InputFile(str(i), bytes([i]) * 200) for i in range(3)]
    assert stage(rpc, files)["input_route"] == "per_file_fallback"
    assert all(rpc.files["env"]["/workspace/" + f.path] == f.data for f in files)


def test_cancel_during_missing_file_probe_prevents_resend(monkeypatch):
    from dot_bridge import upload_slots
    from dot_bridge.errors import AsbRpcError, BridgeError
    from dot_bridge.input_staging import _current

    monkeypatch.setattr(upload_slots, "PAUSES", (0,))
    client = EnvAsb()
    unary, execute = client.unary, client._exec
    path = "/workspace/note"
    writes = []

    def send(method, request, **kw):
        if method.endswith("/WriteFile") and request["path"] == path:
            writes.append(path)
            if len(writes) == 1:
                raise AsbRpcError("lost reply", rpc_code="UNAVAILABLE")
        return unary(method, request, **kw)

    def cancel(fs, argv, req):
        result = execute(fs, argv, req)
        if argv[-1] == path:
            _current.get().staging.stop.set()
        return result

    client.unary, client._exec = send, cancel
    with pytest.raises(BridgeError):
        stage(client, [InputFile("note", b"input")])
    assert writes == [path]
    assert path not in client.files["env"]
