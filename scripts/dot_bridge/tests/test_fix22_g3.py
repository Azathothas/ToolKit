# SPDX-License-Identifier: 0BSD
"""Crash boundaries for managed captures, using only fake worker and container services."""

import base64
import hashlib
import threading
import time
from contextlib import ExitStack, closing

import pytest
from test_round3_core import dispatcher as dispatcher
from test_w3_c import managed as managed
from test_w3_c import server, tool, wait_ready

from dot_bridge import agents
from dot_bridge.errors import BridgeError
from dot_bridge.input_files import prepare_inputs, read_inputs


@pytest.fixture
def clients(tmp_path, managed, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    # Most tests expect an adoption that is complete when its answer comes. A busy machine needs more than 1.5 s for it.
    monkeypatch.setattr(agents, "ADOPT_ANSWER_S", 3.0)
    with ExitStack() as stack:

        def create():
            return stack.enter_context(closing(server(tmp_path, managed, result_root=tmp_path)))

        yield create


def call(client, action, **args):
    response = tool(client, action, name="job", **args)
    assert not response["isError"], response.get("structuredContent", {}).get("error")
    return response["structuredContent"]


def spawn(client, paths=("first", "second")):
    return call(
        client,
        "spawn",
        environment="managed",
        allow_writes=True,
        prompt="prepare",
        files=[dict(path=p, content=p) for p in paths],
        outputs=list(paths),
        request_key="initial",
    )


def snapshot(client):
    with client.team.lock:
        return client.team._load(client.team._path("job"))


def captured_blob(client, name="first", turn=1):
    row = snapshot(client)
    item = row["captures"][str(turn)]["job"]["items"][name]
    return client.team.artifacts._blob(row["id"], turn, item)


def exit_at(client, row):
    # Restore the durable record from the chosen crash boundary and release both process leases.
    with client.team.lock:
        client.team._save(row)
        client.team.lease.release()
        if client.team._pool:
            client.team._pool._lease.release()


def export(client, dest="saved", **options):
    return call(client, "result", turn=1, export_artifacts=True, dest=dest, **options)


def test_empty_base64_round_trip(clients, tmp_path):
    owner = clients()
    call(
        owner,
        "spawn",
        prompt="copy",
        environment="managed",
        allow_writes=True,
        files=[dict(path="empty", data_base64=""), dict(path="typed", data_base64="", mimeType="text/plain")],
        outputs=["empty", "typed"],
    )
    assert wait_ready(owner, ["job"])[0]["status"] == "completed"
    assert export(owner)["artifacts"][0]["bytes"] == 0
    assert (tmp_path / "saved/empty").read_bytes() == b""
    assert (tmp_path / "saved/typed").read_bytes() == b""
    for bad in (" ", None, "=", "A"):
        with pytest.raises(BridgeError):
            prepare_inputs(read_inputs(None, [dict(path="empty", data_base64=bad)]), True)


def test_capture_progress_and_close(clients, managed, monkeypatch):
    owner = clients()
    original = managed.asb._exec
    entered, resume = threading.Event(), threading.Event()

    def hold(fs, argv, req):
        if argv[0] == "/usr/bin/python3" and argv[-2] == "second":
            entered.set()
            assert resume.wait(15)
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", hold)
    spawn(owner)
    try:
        assert entered.wait(10)
        roster = tool(owner, "list", compact=True)["structuredContent"]["agents"][0]
        waiting = tool(owner, "wait", names=["job"], timeout=0, activity=True)["structuredContent"]
        for view in (roster, waiting["agents"][0], call(owner, "result", turn=1)):
            assert view["phase"] == "capture"
            progress = view["capture"]
            assert (progress["files_done"], progress["files_total"], progress["bytes"]) == (1, 2, 5)
            assert progress["workspace_reachable"] and progress["last_remote_observation"]
            assert progress["last_durable_checkpoint"]["path"] == "first"
        assert any(e["kind"] == "phase" and "capture" in e["message"] for e in waiting["activity"])
        assert call(owner, "close")["next_call"]["tool"] == "worker_wait"
    finally:
        resume.set()
    assert wait_ready(owner, ["job"])[0]["status"] == "completed"


@pytest.mark.parametrize("boundary", ["model", "final", "between"])
def test_crash_recollects_only_missing(clients, managed, tmp_path, monkeypatch, boundary):
    owner = clients()
    original = managed.asb._exec
    from dot_bridge.worker_plane import TurnHandle

    # A zero-duration fake is classified as buffered. Exercise actual timing recovery.
    monkeypatch.setattr(TurnHandle, "run_ms", property(lambda self: 2500))
    snapshots, reads = {}, []
    save = owner.team._save

    def checkpoint(row):
        save(row)
        evidence = row.get("submissions", {}).get("1", {}).get("job", {})
        if evidence.get("turn_id") and "model" not in snapshots:
            snapshots["model"] = snapshot(owner)

    def record(fs, argv, req):
        if argv[0] == "/usr/bin/python3":
            reads.append(argv[-2])
            snapshots.setdefault(argv[-2], snapshot(owner))
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", record)
    monkeypatch.setattr(owner.team, "_save", checkpoint)
    spawn(owner)
    wait_ready(owner, ["job"])
    row = snapshots[{"between": "second", "final": "first", "model": "model"}[boundary]]
    exit_at(owner, row)
    reads.clear()
    history = iter(["running", "completed"] if boundary == "model" else ["completed"])
    monkeypatch.setattr(
        managed.asb, "_try_recover_completed_turn", lambda *a, **kw: (next(history), "final", 10, None), raising=False
    )
    adopter = clients()
    receipt = call(adopter, "adopt")
    if boundary == "model":
        assert receipt["recovery_summary"]["pending"] == [1]
        assert receipt["phase"] == "recovering" and not receipt["exec_ready"]
        assert receipt["capture"]["remote_status"] == "running"
        assert receipt["capture"]["last_remote_observation"]
        assert receipt["capture"]["next_poll_at"] > receipt["capture"]["last_remote_observation"]
        assert receipt["inputs_ready"] is False
    page = wait_ready(adopter, ["job"])[0]
    assert page["status"] == "completed"
    if boundary == "model":
        missing = page["missing_evidence"]["job"]
        assert {"model", "effort", "context_window", "run_ms", "usage"} <= set(missing)
        assert "admitted_at" not in missing
    if boundary != "model":
        assert receipt["recovery_summary"]["safe_completions"] == [{"name": "job", "turn": 1}]
        info = call(adopter, "result", turn=1, verbose=True)["settings"]["confirmed"]["job"]
        assert info["context_window"] == 828400
        assert info["run_ms"] == row["submissions"]["1"]["job"]["confirmed"]["run_ms"]
        assert 0 < info["run_ms"] <= 2500 and info["usage"]["input_tokens"] == 10
    assert reads == (["second"] if boundary == "between" else ["first", "second"])
    export(adopter, expected_files=["first", "second"])
    for path in ("first", "second"):
        assert (tmp_path / "saved" / path).read_text() == path
    assert len(managed.asb.added) == 1


def test_large_binary_crash_inside_second_file(clients, managed, monkeypatch, tmp_path):
    owner = clients()
    original = managed.asb._exec
    data = {f"probe{i}.bin": hashlib.shake_256(f"pq7-{i}".encode()).digest(4194304) for i in range(3)}
    digests = {name: hashlib.sha256(content).hexdigest() for name, content in data.items()}
    snapshots = []
    reads = []

    def chunk(fs, argv, req):
        if argv[0] != "/usr/bin/python3":
            return original(fs, argv, req)
        offset, size = map(int, argv[-4:-2])
        name = argv[-2]
        reads.append(name)
        if name == "probe1.bin" and offset == size and not snapshots:
            snapshots.append(snapshot(owner))
        encoded = base64.b64encode(data[name][offset : offset + size]).decode()
        return {"exitCode": 0, "stdout": f"{digests[name]} {encoded}\n"}

    monkeypatch.setattr(managed.asb, "_exec", chunk)
    call(owner, "spawn", environment="managed", allow_writes=True, prompt="prepare", outputs=list(data))
    wait_ready(owner, ["job"])
    assert len(reads) == 18
    exit_at(owner, snapshots[0])
    reads.clear()
    adopter = clients()
    call(adopter, "adopt")
    # Adoption can return a progress receipt while the remaining files are being read.
    [receipt] = wait_ready(adopter, ["job"])
    assert receipt["capture"]["bytes"] == 12582912
    assert receipt["capture"]["files_done"] == 3
    assert set(reads) == {"probe1.bin", "probe2.bin"}
    export(adopter, expected_files=list(data))
    for name, content in data.items():
        assert (tmp_path / "saved" / name).read_bytes() == content
    assert len(managed.asb.added) == 1


def test_twice_interrupted_recovery_and_competing_adopter(clients, managed, monkeypatch, tmp_path):
    owner = clients()
    original = managed.asb._exec
    reads, records = [], {}

    def record(fs, argv, req):
        if argv[0] == "/usr/bin/python3":
            reads.append(argv[-2])
            records[argv[-2]] = snapshot(owner)
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", record)
    spawn(owner, ["first", "second", "third"])
    wait_ready(owner, ["job"])
    for path, expected in (
        ("first", ["first", "second", "third"]),
        ("second", ["second", "third"]),
        ("third", ["third"]),
    ):
        exit_at(owner, records[path])
        owner = clients()
        reads.clear()
        assert call(owner, "adopt")["status"] == "completed"
        assert reads == expected
        assert tool(clients(), "adopt", name="job")["isError"]
    assert len(managed.asb.added) == 1
    export(owner, expected_files=["first", "second", "third"])
    assert (tmp_path / "saved/third").read_bytes() == b"third"


def test_missing_blob_repaired_on_adoption(clients, managed, tmp_path):
    owner = clients()
    spawn(owner, ["first"])
    wait_ready(owner, ["job"])
    captured_blob(owner).unlink()
    exit_at(owner, snapshot(owner))
    adopter = clients()
    assert call(adopter, "adopt")["status"] == "completed"
    assert export(adopter)["status"] == "completed"
    assert (tmp_path / "saved/first").read_bytes() == b"first"
    assert len(managed.asb.added) == 1


def test_failed_capture_survives_shutdown_and_can_retry(clients, managed, monkeypatch, tmp_path):
    owner = clients()
    original = managed.asb._exec

    def unavailable(fs, argv, req):
        if argv[0] == "/usr/bin/python3":
            raise BridgeError("Offline", code="cloud_env_offline")
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", unavailable)
    spawn(owner)
    page = wait_ready(owner, ["job"])[0]
    assert page["status"] != "completed" and page["text"]
    assert page["capture"]["workspace_reachable"] is False
    owner.close()
    assert not managed.asb.stopped
    adopter = clients()
    assert call(adopter, "adopt")["status"] != "completed"
    monkeypatch.setattr(managed.asb, "_exec", original)
    assert export(adopter)["status"] == "completed"
    assert len(managed.asb.added) == 1
    assert (tmp_path / "saved/second").read_bytes() == b"second"


def test_live_peer_and_historical_adoption(clients, managed, tmp_path):
    owner, peer = clients(), clients()
    spawn(owner, ["first"])
    wait_ready(owner, ["job"])
    assert export(peer)["status"] == "completed"
    assert tool(peer, "adopt", name="job")["isError"]
    call(owner, "send", message="advance", files=[dict(path="first", content="new")], outputs=["first"])
    wait_ready(owner, ["job"])
    owner.close()
    call(peer, "adopt")
    export(peer, "old")
    call(peer, "result", turn=2, export_artifacts=True, dest="new")
    assert (tmp_path / "old/first").read_bytes() == b"first"
    assert (tmp_path / "new/first").read_bytes() == b"new"
    assert len(managed.asb.added) == 2


def test_corrupt_blob_never_substitutes_changed_bytes(clients, managed, tmp_path):
    owner = clients()
    spawn(owner, ["first"])
    page = wait_ready(owner, ["job"])[0]
    blob = captured_blob(owner)
    blob.write_bytes(b"wrong")
    workspace = next(iter(managed.asb.files.values()))
    workspace["/workspace/first"] = b"newer"
    owner.close()
    assert not managed.asb.stopped
    adopter = clients()
    adoption = call(adopter, "adopt")
    assert adoption["capture"]["changed_outputs"] == ["first"]
    assert adoption["recovery_summary"]["files_to_rescue"][0]["paths"] == ["first"]
    for view in (adoption, call(adopter, "result", turn=1), call(adopter, "close")):
        assert view["available"] is False
        assert view["status"] == "outputs_incomplete"
        assert view["missing_outputs"] == ["first"]
        assert view["next_call"]["tool"] == "worker_result"
    failure = tool(
        adopter,
        "result",
        name="job",
        turn=1,
        export_artifacts=True,
        dest="saved",
        ack=True,
        expected_completion_id=page["completion_id"],
    )
    assert failure["isError"] and not (tmp_path / "saved").exists()
    assert not managed.asb.stopped
    workspace["/workspace/first"] = b"first"
    assert export(adopter, ack=True, expected_completion_id=page["completion_id"])["claimed"]
    assert len(managed.asb.added) == 1
    assert call(adopter, "close")["status"] == "closed"
    assert not blob.exists()


def test_missing_output_blocks_close_after_delivery(clients, managed, monkeypatch):
    owner = clients()
    original = managed.asb._exec

    def missing(fs, argv, req):
        if argv[0] == "/usr/bin/python3" and argv[-2] == "first":
            return {"exitCode": 44, "stdout": ""}
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", missing)
    spawn(owner)
    for page in (wait_ready(owner, ["job"])[0], spawn(owner), call(owner, "result")):
        assert page["status"] == "outputs_incomplete"
        assert page["missing_outputs"] == ["first"]
        assert page["next_call"]["arguments"]["turn"] == 1
    refusal = call(owner, "close")
    assert refusal["status"] == "unread_results" and refusal["outputs_incomplete"]
    assert refusal["next_call"] == page["next_call"]
    assert not managed.asb.stopped
    assert call(owner, "close", discard_unread=True)["status"] == "closed"


def test_legacy_metadata_needs_matching_bytes(clients, managed, tmp_path):
    owner = clients()
    spawn(owner, ["first"])
    wait_ready(owner, ["job"])
    row = snapshot(owner)
    row.pop("captures", None)
    item = row["turns"][0]["settings"]["confirmed"]["job"]["artifacts"][0]
    item.pop("durable", None)
    exit_at(owner, row)
    adopter = clients()
    assert call(adopter, "adopt")["status"] == "completed"
    assert export(adopter)["artifacts"][0]["sha256"] == item["sha256"]
    assert (tmp_path / "saved/first").read_bytes() == b"first"
    assert len(managed.asb.added) == 1


def test_incomplete_legacy_receipt_does_not_shrink_required_outputs(clients, managed, tmp_path):
    owner = clients()
    spawn(owner)
    wait_ready(owner, ["job"])
    row = snapshot(owner)
    row.pop("captures", None)
    info = row["turns"][0]["settings"]["confirmed"]["job"]
    info["artifacts"] = info["artifacts"][:1]
    info["artifacts"][0].pop("durable", None)
    exit_at(owner, row)
    adopter = clients()
    view = call(adopter, "adopt")
    assert view["status"] == "outputs_incomplete" and not view["available"]
    assert not view["recovery_summary"]["safe_completions"]
    assert call(adopter, "close")["outputs_incomplete"]
    step = view["next_call_template"]
    assert step["required"] == ["expected_files"]
    reply = tool(adopter, "result", **step["arguments"], expected_files=["first", "second"])
    assert not reply["isError"] and reply["structuredContent"]["available"]
    for path in ("first", "second"):
        assert (tmp_path / path).read_text() == path
    assert len(managed.asb.added) == 1


@pytest.mark.parametrize("lost", ["index", "items"])
def test_durable_receipt_without_capture_index_still_guards_close(clients, managed, lost):
    owner = clients()
    call(
        owner,
        "spawn",
        environment="managed",
        allow_writes=True,
        prompt="prepare",
        files=[dict(path="first", content="first")],
        outputs=["first"],
    )
    wait_ready(owner, ["job"])
    row = snapshot(owner)
    if lost == "index":
        row.pop("captures", None)
    else:
        row.setdefault("captures", {})["1"] = {"job": {"paths": ["first"]}}
    for path in owner.team.root.glob("*.blob"):
        path.unlink()
    next(iter(managed.asb.files.values()))["/workspace/first"] = b"changed"
    exit_at(owner, row)
    adopter = clients()
    view = call(adopter, "adopt")
    assert view["status"] == "outputs_incomplete" and view["available"] is False
    assert view["recovery_summary"]["files_to_rescue"][0]["paths"] == ["first"]
    assert wait_ready(adopter, ["job"])[0]["available"] is False
    assert call(adopter, "close")["outputs_incomplete"]
    assert not managed.asb.stopped and len(managed.asb.added) == 1


def test_missing_generated_image_is_not_a_workspace_path(clients, managed, monkeypatch):
    from test_w3_b import completed, generation
    from test_w3_c import done, picture

    from dot_bridge.media import binary_part

    item = generation(binary_part(picture()))
    managed.asb.script = lambda t, n, _: [completed(item, n, t), done(t, n)]
    owner = clients()
    call(owner, "spawn", environment="managed", allow_writes=True, prompt="image")
    image = wait_ready(owner, ["job"])[0]["artifacts"][0]
    for path in owner.team.root.glob("*.blob"):
        path.unlink()
    exit_at(owner, snapshot(owner))
    monkeypatch.setattr(managed.asb, "_exec", pytest.fail)
    adopter = clients()
    view = call(adopter, "adopt")
    assert view["status"] == "outputs_incomplete" and view["available"] is False
    assert not view["recovery_summary"]["safe_completions"]
    assert view["recovery_summary"]["files_to_rescue"][0]["paths"] == [image["path"]]
    assert view["next_call"] is None and not view["retryable"]
    assert not snapshot(adopter).get("captures")


def test_lost_legacy_manifest_requires_exact_declaration(clients, managed, tmp_path):
    owner = clients()
    spawn(owner)
    wait_ready(owner, ["job"])
    row = snapshot(owner)
    row.pop("captures", None)
    row["turns"][0]["settings"]["confirmed"]["job"].pop("artifacts")
    exit_at(owner, row)
    adopter = clients()
    view = call(adopter, "adopt")
    assert view["status"] == "outputs_incomplete"
    assert view["next_call_template"]["required"] == ["expected_files"]
    assert tool(adopter, "result", name="job", turn=1, export_artifacts=True, expected_files=["second"])["isError"]
    assert not (tmp_path / "second").exists()
    assert export(adopter, expected_files=["first", "second"])["status"] == "completed"
    assert (tmp_path / "saved/second").read_bytes() == b"second"
    assert len(managed.asb.added) == 1


def test_managed_batch_preserves_incomplete_workspace(clients, managed, monkeypatch):
    owner = clients()
    original = managed.asb._exec

    def absent(fs, argv, req):
        if argv[0] == "/usr/bin/python3":
            return {"exitCode": 44, "stdout": ""}
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", absent)
    call(
        owner,
        "spawn",
        environment="managed",
        allow_writes=True,
        assignments=[dict(name=h, prompt="prepare") for h in ("left", "right")],
        outputs=["first"],
    )
    page = wait_ready(owner, ["job"], all=True)[0]
    assert page["status"] == "outputs_incomplete"
    assert call(owner, "close")["status"] == "outputs_incomplete"
    assert not managed.asb.stopped
    assert len(managed.asb.added) == 1
    monkeypatch.setattr(managed.asb, "_exec", original)
    next(iter(managed.asb.files.values()))["/workspace/first"] = b"restored"
    step = page["next_call"]
    assert step["tool"] == "worker_spawn" and "assignments" in step["arguments"]
    retry = tool(owner, "spawn", **step["arguments"])
    late = retry["structuredContent"]["next_call"]
    assert late["tool"] == "worker_result" and late["arguments"]["name"] == "left"
    assert tool(owner, "result", **late["arguments"])["structuredContent"]["written"]
    assert len(managed.asb.added) == 1


@pytest.mark.parametrize("recovered", [False, True])
def test_snapshot_reads_only_live_declarations(clients, managed, monkeypatch, recovered):
    from test_followup_polish import _finish_stalled, _stalling

    owner = clients()
    _stalling(managed.asb)
    call(owner, "spawn", environment="managed", allow_writes=True, prompt="STALL", outputs=["progress"])
    try:
        until = time.monotonic() + 10
        while not snapshot(owner).get("submissions", {}).get("1", {}).get("job", {}).get("turn_id"):
            assert time.monotonic() < until
            time.sleep(0.03)
        workspace = next(iter(managed.asb.files.values()))
        workspace.update({"/workspace/progress": b"7", "/workspace/private": b"hidden"})
        with monkeypatch.context() as patch:
            if recovered:
                load = owner.team._load
                reader = threading.get_ident()
                recovered_reads = []

                def followed(*args, **kwargs):
                    row = load(*args, **kwargs)
                    if threading.get_ident() == reader and "1" in row.get("submissions", {}):
                        row["recovering"] = {"1": {"submission_evidence": row["submissions"].pop("1")}}
                        recovered_reads.append(row["owner"] == owner.team.session)
                    return row

                patch.setattr(owner.team, "_load", followed)
            live = call(owner, "result", turn=1, snapshot=True)
            if recovered:
                assert recovered_reads and all(recovered_reads)
        assert live["status"] == "running" and live["snapshot"]
        assert [base64.b64decode(item["content"]) for item in live["files"]] == [b"7"]
        assert not list(owner.team.root.glob("*.blob"))
        assert tool(owner, "result", name="job", turn=1, snapshot=True, expected_files=["private"])["isError"]
        workspace["/workspace/progress"] = b"30"
    finally:
        _finish_stalled(managed.asb)
    page = wait_ready(owner, ["job"])[0]
    assert page["artifacts"][0]["sha256"] == hashlib.sha256(b"30").hexdigest()
    assert len(managed.asb.added) == 1


def test_batch_upload_verifies_before_publishing(clients, managed, monkeypatch):
    owner = clients()
    original = managed.asb.unary
    active = set()
    verified = set()
    lock = threading.Lock()
    batch = threading.Event()
    resume = threading.Event()
    paths = [f"file{i}" for i in range(7)]

    def observe(method, request=None, **kwargs):
        path = (request or {}).get("path", "").removeprefix("/workspace/")
        if method.endswith("WriteFile") and path in paths[1:5]:
            with lock:
                active.add(path)
                if len(active) == 4:
                    batch.set()
            assert resume.wait(10)
        if method.endswith("WriteFile") and path == ".dot-bridge-inputs":
            assert verified == set(paths)
        reply = original(method, request, **kwargs)
        if method.endswith("ReadFile") and path in paths:
            with lock:
                verified.add(path)
        return reply

    monkeypatch.setattr(managed.asb, "unary", observe)
    spawn(owner, paths)
    try:
        assert batch.wait(6)
        until = time.monotonic() + 4
        while True:
            progress = tool(owner, "list")["structuredContent"]["agents"][0].get("staging", {})
            if progress.get("files_done") == 1:
                break
            assert time.monotonic() < until
            time.sleep(0.03)
        assert progress["bytes"] == 5 and progress["files_total"] == 7
    finally:
        resume.set()
    assert wait_ready(owner, ["job"])[0]["status"] == "completed"
    assert verified == set(paths)


def test_adoption_summary_separates_dropped_work(dispatcher, monkeypatch):
    from test_fix21_k1 import interrupted, terminal

    owner, bundle = dispatcher
    _, _, request = interrupted(dispatcher, monkeypatch, queued=True)
    bundle.asb.listed_turns[request["thread"]] = [terminal(request["turn"])]
    summary = tool(owner, "adopt", name="team")["structuredContent"]["recovery_summary"]
    assert summary["dropped"] == [2]
    assert summary["safe_completions"] == [{"name": "team", "turn": 1}]
    assert not summary["pending"] and not summary["files_to_rescue"]


def test_adoption_summary_links_replacement(dispatcher, monkeypatch):
    from test_fix21_k1 import SPAWN, interrupted, orphan

    owner, _ = dispatcher
    initial, _, _ = interrupted(dispatcher, monkeypatch)
    orphan(owner, initial)
    tool(owner, "adopt", name="team")
    tool(owner, "spawn", **SPAWN)
    wait_ready(owner, ["team"], all=True)
    summary = tool(owner, "adopt", name="team")["structuredContent"]["recovery_summary"]
    assert summary["superseded"] == [{"name": "team", "turn": 1, "replaced_by": 2}]
    assert summary["safe_completions"] == [{"name": "team", "turn": 2}]


def test_refused_export_ends_automatic_retry(clients, managed, monkeypatch, tmp_path):
    owner = clients()
    original = managed.asb._exec

    def missing(fs, argv, req):
        if argv[0] == "/usr/bin/python3":
            return {"exitCode": 44, "stdout": ""}
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", missing)
    spawn(owner, ["first"])
    page = wait_ready(owner, ["job"])[0]
    close = call(owner, "close")
    assert close["next_call"]["tool"] == "worker_close"
    assert close["next_call"]["arguments"]["abandon"] == ["first"]
    args = dict(name="job", turn=1, export_artifacts=True, expected_generation_id=page["generation_id"])
    refused = tool(owner, "result", **args, ack=True, expected_completion_id=page["completion_id"])
    assert refused["isError"]
    data = refused["structuredContent"]
    assert data["status"] == "outputs_incomplete"
    assert data["available"] is False and data["missing_outputs"] == ["first"]
    assert not data["retryable"] and data["next_call"] == close["next_call"]
    assert data["written"] == [] and not (tmp_path / "first").exists()
    monkeypatch.setattr(managed.asb, "_exec", original)
    repaired = tool(owner, "result", **args, ack=True, expected_completion_id=page["completion_id"])
    assert repaired["structuredContent"]["claimed"]
    assert (tmp_path / "first").read_bytes() == b"first"
    assert len(managed.asb.added) == 1


def test_recollection_does_not_offer_an_empty_wait(clients, managed, monkeypatch):
    owner, peer = clients(), clients()
    spawn(owner, ["first"])
    wait_ready(owner, ["job"])
    captured_blob(owner).unlink()
    started, resume = threading.Event(), threading.Event()
    original = managed.asb._exec

    def block(fs, argv, req):
        if argv[0] == "/usr/bin/python3":
            started.set()
            assert resume.wait(15)
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", block)
    completed = []

    def recapture():
        # Simulate the storage task independently of stdio's per-name request queue.
        completed.append(owner.team._recollect(snapshot(owner), 1))

    retry = threading.Thread(target=recapture)
    retry.start()
    try:
        assert started.wait(8)
        view = call(owner, "adopt")
        assert view["recovery_summary"]["pending"] == [1]
        assert not view["recovery_summary"]["safe_completions"]
        roster = tool(peer, "list", name="job", compact=True)["structuredContent"]["agents"][0]
        for response in (roster, call(peer, "result", turn=1)):
            assert response["status"] == "running" and response["available"] is False
            assert response["next_call"]["tool"] == "worker_result" and response["retry_after_s"] == 2
            assert response["collector"] and response["files_to_rescue"][0]["turn"] == 1
        for response in (view, call(owner, "close")):
            assert response["status"] == "running" and response["available"] is False
            assert response["next_call"]["tool"] == "worker_wait"
            assert response["next_call"]["arguments"]["names"] == ["job"]
    finally:
        resume.set()
        retry.join(12)
    assert completed
    wait = tool(owner, "wait", **response["next_call"]["arguments"])["structuredContent"]
    assert not wait["pending"]
    assert tool(owner, "result", **wait["next_call"]["arguments"])["structuredContent"]["available"]


@pytest.mark.parametrize("cut", ["first", "third"])
def test_live_claim_and_later_capture_crash(clients, managed, monkeypatch, tmp_path, cut):
    owner, peer = clients(), clients()
    paths = ["first", "second", "third"]
    spawn(owner, paths)
    page = wait_ready(owner, ["job"])[0]
    claim = dict(ack=True, expected_completion_id=page["completion_id"], expected_files=paths)
    assert export(peer, "claimed", **claim)["claimed"]
    original = managed.asb._exec
    records = []

    def record(fs, argv, req):
        if argv[0] == "/usr/bin/python3" and argv[-2] == cut and not records:
            records.append(snapshot(owner))
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", record)
    call(owner, "send", message="next", outputs=paths, files=[dict(path=p, content="changed " + p) for p in paths])
    wait_ready(owner, ["job"])
    exit_at(owner, records[0])
    adopted = call(peer, "adopt")
    assert adopted["available"]
    assert [item["turn"] for item in adopted["recovery_summary"]["safe_completions"]] == [1, 2]
    assert not export(peer, "old", **claim)["claimed"]
    call(peer, "result", turn=2, export_artifacts=True, expected_files=paths, dest="later")
    for path in paths:
        assert (tmp_path / "old" / path).read_text() == path
        assert (tmp_path / "later" / path).read_text() == "changed " + path
    assert len(managed.asb.added) == 2


def test_missing_historical_bytes_do_not_recommend_permanent_retry(clients, managed):
    owner, peer = clients(), clients()
    spawn(owner, ["first"])
    wait_ready(owner, ["job"])
    owner.close()
    captured_blob(peer).unlink()
    adopted = call(peer, "adopt")
    for view in (adopted, call(peer, "result", turn=1), call(peer, "close")):
        assert view["outputs_incomplete"] and view["available"] is False
        assert view["next_call"] is None and not view["retryable"]
        assert view["capture"]["workspace_reachable"] is False
    assert not adopted["recovery_summary"]["safe_completions"]
    assert len(managed.asb.added) == 1


def test_followup_snapshot_never_reads_before_admission(clients, managed, monkeypatch):
    from dot_bridge.worker_plane import WorkerSession

    owner = clients()
    spawn(owner, ["first"])
    wait_ready(owner, ["job"])
    entered, resume = threading.Event(), threading.Event()
    original = WorkerSession.upload_files

    def block(self, *args, **kwargs):
        entered.set()
        assert resume.wait(15)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(WorkerSession, "upload_files", block)
    call(owner, "send", message="advance", files=[dict(path="first", content="next")], outputs=["first"])
    try:
        assert entered.wait(8)
        reply = tool(owner, "result", name="job", snapshot=True, turn=2)
        data = reply["structuredContent"]
        assert not data.get("files"), "A queued follow-up must not expose the previous turn's workspace"
        assert data["next_call"]["tool"] == "worker_wait"
        current = call(owner, "result")
        assert current["turn"] == 2 and current["status"] in ("running", "queued")
        assert not current.get("artifacts") and current["available"] is False
        assert call(owner, "result", last_completed=True)["turn"] == 1
        assert export(owner)["available"]
    finally:
        resume.set()
    assert wait_ready(owner, ["job"])[0]["status"] == "completed"


def test_reachability_tracks_last_file_and_retry_reuses_checkpoint(clients, managed, monkeypatch, tmp_path):
    owner = clients()
    original = managed.asb._exec
    reads = []

    def fail_second(fs, argv, req):
        if argv[0] == "/usr/bin/python3":
            reads.append(argv[-2])
            if reads == ["first", "second"]:
                raise BridgeError("Disconnected", code="cloud_env_offline")
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", fail_second)
    spawn(owner)
    page = wait_ready(owner, ["job"])[0]
    assert page["status"] == "outputs_incomplete" and not page["available"]
    assert page["capture"]["workspace_reachable"] is False
    assert page["capture"]["last_durable_checkpoint"]["path"] == "first"
    step = page["next_call"]
    assert step["tool"] == "worker_result" and step["arguments"]["allow_partial"]
    saved = tool(owner, "result", **step["arguments"])["structuredContent"]
    assert (tmp_path / step["arguments"]["dest"] / "first").read_text() == "first"
    assert reads == ["first", "second"]
    step = saved["next_call"]
    assert step["tool"] == "worker_result" and not step["arguments"].get("allow_partial")
    result = tool(owner, "result", **step["arguments"])["structuredContent"]
    assert result["available"] and result["status"] == "completed"
    assert reads == ["first", "second", "second"]
    for path in ("first", "second"):
        assert (tmp_path / step["arguments"]["dest"] / path).read_text() == path
    assert len(managed.asb.added) == 1


def test_legacy_request_cannot_capture_a_newer_active_turn(clients, managed):
    from test_followup_polish import _finish_stalled, _stalling

    owner = clients()
    spawn(owner, ["first"])
    wait_ready(owner, ["job"])
    _stalling(managed.asb)
    call(owner, "send", message="STALL")
    try:
        until = time.monotonic() + 10
        while not snapshot(owner).get("submissions", {}).get("2", {}).get("job", {}).get("turn_id"):
            assert time.monotonic() < until
            time.sleep(0.03)
        next(iter(managed.asb.files.values()))["/workspace/first"] = b"new"
        with owner.team.lock:
            row = snapshot(owner)
            row.pop("captures", None)
            row["turns"][0]["settings"]["confirmed"]["job"].pop("artifacts", None)
            owner.team._save(row)
        reply = tool(owner, "result", name="job", turn=1, export_artifacts=True, expected_files=["first"])
        assert reply["isError"], "A list of paths cannot prove historical file content"
        assert reply["structuredContent"]["available"] is False
        assert not reply["structuredContent"]["written"]
    finally:
        _finish_stalled(managed.asb)
    wait_ready(owner, ["job"])


def test_adoption_summary_keeps_early_member_while_sibling_runs(dispatcher, monkeypatch):
    from test_fix21_k1 import interrupted, terminal

    owner, bundle = dispatcher
    interrupted(dispatcher, monkeypatch, batch=True)
    requests = bundle.asb.added
    for request in requests:
        bundle.asb.listed_turns[request["thread"]] = [{"id": request["turn"], "status": "TURN_STATUS_IN_PROGRESS"}]
    try:
        receipt = tool(owner, "adopt", name="team")["structuredContent"]
        summary = receipt["recovery_summary"]
        assert summary["safe_completions"] == [{"name": "left", "turn": 1}]
        assert summary["pending_members"] == [{"name": "right", "turn": 1}]
        assert receipt["next_call"]["tool"] == "worker_wait"
    finally:
        for request in requests:
            bundle.asb.listed_turns[request["thread"]] = [terminal(request["turn"])]
    assert wait_ready(owner, ["right"])[0]["status"] == "completed"
    assert len(requests) == 2


def test_disk_verification_precedes_checkpoint(clients, managed, monkeypatch, tmp_path):
    from dot_bridge import fileio

    original = fileio.atomic_write_bytes

    def damaged(path, data, **options):
        if path.suffix == ".blob" and managed.asb.added:
            data = b"x" * len(data)
        return original(path, data, **options)

    monkeypatch.setattr(fileio, "atomic_write_bytes", damaged)
    owner = clients()
    spawn(owner, ["first"])
    page = wait_ready(owner, ["job"])[0]
    assert page["status"] != "completed" and not page.get("artifacts")
    assert page["capture"]["files_done"] == 0
    assert not page["capture"]["last_durable_checkpoint"]
    assert call(owner, "close")["outputs_incomplete"]
    monkeypatch.setattr(fileio, "atomic_write_bytes", original)
    assert export(owner)["status"] == "completed"
    assert (tmp_path / "saved/first").read_bytes() == b"first"
    assert len(managed.asb.added) == 1
