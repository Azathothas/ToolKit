# SPDX-License-Identifier: 0BSD
"""Terminal workspace capture is independent of the answer reader."""

import base64
import hashlib
import time
from types import SimpleNamespace as NS

import pytest
from test_fix22_g3 import clients as clients
from test_fix22_g3 import managed as managed
from test_fix22_g3 import snapshot, spawn, tool, wait_ready
from test_fix23_h2 import CTX
from test_fix23_h2 import team as team
from test_round3_core import dispatcher as dispatcher

from dot_bridge import agents, cloud_env, worker_plane

PATHS = ["repo/src/sample/simple.py", "repo/tests/test_simple.py", "repo/Dockerfile"]


def history(status, turn="remote"):
    return dict(
        id=turn,
        status=status,
        items=[
            dict(agentMessage=dict(id="first", phase="commentary", text="I will reproduce the failure.")),
            dict(commandExecution=dict(id="test", command="python -m unittest", exitCode=1)),
            dict(fileChange=dict(id="edit", changes=[dict(path=PATHS[0], kind="update")])),
            dict(agentMessage=dict(id="second", phase="commentary", text="I will run the suite again.")),
            dict(commandExecution=dict(id="verify", command="python -m unittest", exitCode=0)),
            dict(agentMessage=dict(id="answer", phase="final_answer", text="Fixed. Both tests passed.")),
        ],
    )


CASES = [
    ("completed", None, "TURN_STATUS_COMPLETED"),
    ("failed", "worker_failed", "TURN_STATUS_FAILED"),
    ("cancelled", "cancelled", "TURN_STATUS_INTERRUPTED"),
    ("failed", "turn_timeout", "TURN_STATUS_INTERRUPTED"),
    ("failed", "stream_lost", "TURN_STATUS_COMPLETED"),
    ("failed", "unknown_turn_status", "TURN_STATUS_COMPLETED"),
    ("interrupted", "interrupted", "TURN_STATUS_INTERRUPTED"),
]


def setup_case(team, monkeypatch, tmp_path, case, reader, stored, gone):
    owner, r = team
    owner._own(r)
    answer, code, remote = case
    info = dict(status=answer, error_code=code)
    turn = r["turns"][0]
    turn.update(
        status=answer,
        error_code=code,
        settings=dict(confirmed={"job": info}),
        submission_evidence={"job": dict(state="admitted", thread_id="thread", turn_id="remote")},
    )
    items = owner.artifacts.collect(r, "job", [], [(p, p.encode()) for p in PATHS[:stored]])
    r.update(
        status=answer,
        workers={"job": dict(generation=1)},
        phase=answer,
        captures={
            "1": {
                "job": dict(
                    paths=PATHS, items={i["path"]: i for i in items}, digests={i["path"]: i["sha256"] for i in items}
                )
            }
        },
    )
    owner._save(r)
    owner.clients().asb.list_turns = lambda *args, **kw: dict(turns=[history(remote)])
    reads = []

    def execute(self, target, args, **opts):
        path = args[-2]
        reads.append(path)
        data = path.encode()
        return dict(exit_code=0, stdout=hashlib.sha256(data).hexdigest() + " " + base64.b64encode(data).decode())

    monkeypatch.setattr(cloud_env.EnvService, "execute", execute)
    pool = NS(asb=owner.clients().asb, pending_outputs=set(), _managed_target=lambda s: "guest")

    def capture(*args):
        if gone:
            raise agents.BridgeError("gone", code="cloud_env_expired")
        return NS(pool=pool, key="job", binding=lambda: r["workers"]["job"])

    pool.capture_session = capture
    a = owner if reader == "owner" else agents.AgentTeam(tmp_path, owner.clients, result_root=tmp_path)
    if reader in ("adopter", "orphan"):
        owner.lease.release()
    a._worker_pool = lambda *args: pool
    monkeypatch.setattr(worker_plane, "reconcile_managed_fork", lambda *args, **kwargs: None)
    if reader == "adopter":
        a.call("adopt", dict(name="job"), CTX)
    return a, r, reads


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("gone", [False, True])
@pytest.mark.parametrize("reader", ["owner", "peer", "adopter", "orphan"])
@pytest.mark.parametrize("stored", [0, 1, 3])
def test_terminal_matrix(team, monkeypatch, tmp_path, case, gone, reader, stored):
    a, r, reads = setup_case(team, monkeypatch, tmp_path, case, reader, stored, gone)
    try:
        # Exercise both entry points independently, without an explicit turn.
        export = dict(export_artifacts=True, dest="saved", allow_partial=True)
        if not gone and reader in ("owner", "orphan"):
            ask = export
        else:
            ask = {}
        end = time.monotonic() + 60
        # On a full computer the first look can end before all files are there. A client asks again.
        while (page := a._result("job", None, ask, CTX)).get("files_status") == "collecting":
            assert time.monotonic() < end, page
        assert page["answer_status"] == case[0]
        if gone and stored < 3:
            assert page["files_status"] == "unavailable" and page["status"] != "completed"
            assert page["never_captured"] == PATHS[stored:]
            assert "never captured" in page["error"].lower() and "corrupt" not in page["error"]
            with pytest.raises(agents.BridgeError) as err:
                a._result("job", None, dict(export, expected_files=PATHS), CTX)
            assert err.value.details["files_status"] == "unavailable"
            assert not (tmp_path / "saved").exists()
        else:
            assert page["files_status"] == "complete" and page["status"] == case[0]
            if "written" not in page:
                page = a._result("job", None, export, CTX)
            assert len(page["written"]) == 3
            assert sorted(reads) == sorted(PATHS[stored:])
            for p in PATHS:
                assert (tmp_path / "saved" / p).read_text() == p
        if reader in ("peer", "orphan"):
            assert a._load(a._path("job"))["owner"] == r["owner"]
    finally:
        if reader != "owner":
            a.close()


def test_real_peer_reads_without_taking_worker(clients, managed, tmp_path):
    owner, peer = clients(), clients()
    spawn(owner, PATHS)
    wait_ready(owner, ["job"])
    with owner.team.lock:
        r = snapshot(owner)
        r["captures"]["1"]["job"]["items"] = {}
        r["turns"][0]["settings"]["confirmed"]["job"].pop("artifacts")
        owner.team._save(r)
    page = tool(peer, "result", name="job", export_artifacts=True, dest="out")["structuredContent"]
    assert len(page["written"]) == 3, (
        page["capture"].get("capture_error"),
        page["capture"].get("remote_status"),
        page["capture"].get("workspace_reachable"),
    )
    assert not tool(owner, "send", name="job", message="continue")["isError"]
    wait_ready(owner, ["job"])
    assert len(managed.asb.added) == 2


@pytest.mark.parametrize("failure", ["stream_lost", "reader_error"])
def test_reader_loss_before_release(clients, managed, monkeypatch, tmp_path, failure):
    owner = clients()
    run = owner.team._run_dots

    def lose(bundle, row, *args):
        row["_capture"] = lambda *_: None
        _, settings, _, _, _ = run(bundle, row, *args)
        settings["confirmed"]["job"].update(
            status="failed", error_code="stream_lost", text_complete=False, remote_status="failed"
        )
        if failure == "reader_error":
            raise RuntimeError("reader stopped")
        exc = agents.BridgeError("unverified", code="stream_lost")
        exc.settings = settings
        raise exc

    monkeypatch.setattr(owner.team, "_run_dots", lose)
    original = managed.asb.list_turns

    def turns(thread, **kwargs):
        if managed.asb.added and managed.asb.added[-1]["thread"] == thread:
            return dict(turns=[history("TURN_STATUS_COMPLETED", managed.asb.added[-1]["turn"])])
        return original(thread, **kwargs)

    monkeypatch.setattr(managed.asb, "list_turns", turns)
    spawn(owner, PATHS)
    page = wait_ready(owner, ["job"])[0]
    assert page["answer_status"] == "failed" and page["files_status"] == "complete"
    assert len(snapshot(owner)["captures"]["1"]["job"]["items"]) == 3
    page = tool(owner, "result", name="job", export_artifacts=True, allow_partial=True, dest="out")["structuredContent"]
    assert len(page["written"]) == 3 and len(managed.asb.added) == 1


def test_running_is_not_terminal(team, monkeypatch, tmp_path):
    a, r, reads = setup_case(
        team, monkeypatch, tmp_path, ("failed", "turn_timeout", "TURN_STATUS_IN_PROGRESS"), "owner", 0, False
    )
    page = a._result("job", None, {}, CTX)
    assert not reads and page["files_status"] == "pending"


def test_later_turn_blocks_unpinned_paths(team, monkeypatch, tmp_path):
    a, r, reads = setup_case(team, monkeypatch, tmp_path, CASES[4], "peer", 1, False)
    r["turns"].append(dict(turn=2, status="completed", text="changed"))
    r["turn"] = 2
    a._save(r)
    page = a._result("job", None, dict(turn=1), CTX)
    assert not reads and page["files_status"] == "unverified_history"
    assert "later turn" in page["error"].lower()
    a.close()


def test_damaged_copy(team, monkeypatch, tmp_path):
    a, r, reads = setup_case(team, monkeypatch, tmp_path, CASES[4], "owner", 3, True)
    next(a.root.glob("*.blob")).write_bytes(b"damage")
    page = a._result("job", None, {}, CTX)
    assert page["files_status"] == "damaged" and "damaged" in page["error"].lower()
    assert not page.get("never_captured")


def test_failed_export_consent_preserves_verified_files(team, monkeypatch, tmp_path):
    a, r, reads = setup_case(team, monkeypatch, tmp_path, CASES[4], "owner", 0, False)
    with pytest.raises(agents.BridgeError) as err:
        a._result("job", None, dict(export_artifacts=True, dest="out"), CTX)
    refusal = err.value.details
    assert refusal["files_status"] == "complete" and refusal["answer_status"] == "failed"
    assert not (tmp_path / "out").exists()
    args = refusal["next_call"]["arguments"]
    assert args["ack"] and not args.get("export_artifacts")
    args = a.call("result", args, CTX)["next_call"]["arguments"]
    assert args["allow_partial"] and args["expected_generation_id"] == r["id"]
    assert len(a.call("result", args, CTX)["written"]) == 3
    assert len(reads) == 3


def test_pinned_repair_refuses_replaced_bytes(team, monkeypatch, tmp_path):
    a, r, reads = setup_case(team, monkeypatch, tmp_path, CASES[4], "owner", 3, False)
    r["turns"].append(dict(turn=2, status="completed", text="changed"))
    r["turn"] = 2
    a._save(r)
    item = r["captures"]["1"]["job"]["items"][PATHS[0]]
    a.artifacts._blob(r["id"], 1, item).write_bytes(b"damaged")

    def replaced(self, target, args, **kwargs):
        data = b"second turn"
        return dict(exit_code=0, stdout=hashlib.sha256(data).hexdigest() + " " + base64.b64encode(data).decode())

    monkeypatch.setattr(cloud_env.EnvService, "execute", replaced)
    result = a._result("job", None, dict(turn=1), CTX)
    assert result["files_status"] == "unverified_history"
    assert result["damaged_outputs"] == [PATHS[0]]
    assert result["capture"]["changed_outputs"] == [PATHS[0]]
    assert not result["available"]


def test_peer_progress_distinguishes_never_captured(team, monkeypatch, tmp_path):
    a, row, reads = setup_case(team, monkeypatch, tmp_path, CASES[4], "peer", 0, False)
    owner, _ = team
    execute = cloud_env.EnvService.execute
    seen = []

    def observed(self, target, args, **kwargs):
        if args[-2] == PATHS[0]:
            seen.append(owner._result("job", None, {}, CTX))
        return execute(self, target, args, **kwargs)

    monkeypatch.setattr(cloud_env.EnvService, "execute", observed)
    try:
        page = a._result("job", None, {}, CTX)
        assert page["files_status"] == "complete"
        (progress,) = seen
        assert progress["files_status"] == "collecting"
        assert progress["capture"]["workspace_reachable"] and progress["never_captured"] == PATHS
        assert progress["next_call"]["tool"] == "worker_wait"
        assert progress["next_call"]["arguments"]["expected_generation_id"] == row["id"]
        assert len(reads) == 3
    finally:
        a.close()
