# SPDX-License-Identifier: 0BSD
"""Offline replay of the round-eight owner losses."""

import base64
import hashlib
import threading
import time
from types import SimpleNamespace as NS

import pytest
from test_fix22_g3 import call, exit_at, snapshot, spawn, tool, wait_ready
from test_fix22_g3 import clients as clients
from test_fix22_g3 import managed as managed
from test_fix23_h2 import team as team
from test_round3_core import dispatcher as dispatcher

from dot_bridge import agents, worker_plane


def roster(client):
    return call(client, "list", compact=True)["agents"][0]


def follow(client, reply):
    step = reply["next_call"]
    return tool(client, step["tool"].partition("_")[2], **step["arguments"])["structuredContent"]


def test_two_losses_and_partial_rescue(clients, managed, monkeypatch, tmp_path):
    first, second, last, peer = (clients() for _ in range(4))
    paths = ["receipt.txt", "block.bin", "absent.txt"]
    real = {"receipt.txt": b"phase-four", "block.bin": b"k" * 4194304}
    original = managed.asb._exec
    started, release = threading.Event(), threading.Event()
    phase = "broken"
    reads = []
    followed = []

    def advance(client, reply):
        step = reply["next_call"]
        # Adoption is required once per lost owner. No duplicate step for any owner.
        assert (client, step) not in followed
        followed.append((client, step))
        return follow(client, reply)

    def execute(fs, argv, req):
        if argv[0] != "/usr/bin/python3":
            return original(fs, argv, req)
        path = argv[-2]
        reads.append(path)
        if phase == "broken" and path != paths[0]:
            raise agents.BridgeError("offline", code="asb_rpc_error")
        if path == paths[-1]:
            if phase == "blocked":
                started.set()
                assert release.wait(12)
            return dict(exitCode=44, stdout="")
        data = real[path]
        offset, size = map(int, argv[-4:-2])
        chunk = base64.b64encode(data[offset : offset + size]).decode()
        return dict(exitCode=0, stdout=hashlib.sha256(data).hexdigest() + " " + chunk)

    spawn(first)
    wait_ready(first, ["job"])
    for _ in range(2):
        call(first, "send", message="intact", outputs=["first"])
        wait_ready(first, ["job"])
    monkeypatch.setattr(managed.asb, "_exec", execute)
    call(first, "send", message="rescue", outputs=paths)
    initial = wait_ready(first, ["job"])[0]
    assert initial["turn"] == 4
    assert initial["missing_outputs"] == paths[1:]
    failure = initial["capture"]["failures"][paths[1]]
    assert failure["cause"] == "transfer_failed" and failure["tries"] == 1 and failure["last_try"]
    phase = "reachable"
    listed = roster(first)
    assert listed["next_call"] == initial["next_call"]
    for number in (1, 2, 3, 4):
        args = listed["next_call"]["arguments"]
        assert args["turn"] == number and args["allow_partial"] and not args.get("ack")
        listed = advance(first, listed)
        saved = tmp_path / args["dest"]
        if number == 4:
            assert (saved / paths[0]).read_bytes() == real[paths[0]]
        else:
            assert (saved / "first").read_bytes() == b"first"
    assert not listed["next_call"]["arguments"].get("allow_partial")
    strict = advance(first, listed)
    assert strict["written"] == [] and strict["missing_outputs"] == paths[-1:]
    assert strict["recovered_paths"] == [paths[1]]
    assert strict["next_call"]["arguments"]["allow_partial"]
    exit_at(first, snapshot(first))
    lost = roster(second)
    assert lost["owner_lost"]
    phase = "blocked"
    try:
        before = time.monotonic()
        adopting = advance(second, lost)
        assert time.monotonic() - before < 5
        assert started.wait(2)
        assert adopting["phase"] == "capture"
        assert adopting["recovery_summary"]["pending"] == [4]
        assert adopting["next_call"]["tool"] == "worker_wait"
        poll = tool(peer, "wait", names=["job"], timeout=0)["structuredContent"]
        assert poll["pending"] and all(p["turn"] < 4 for p in poll["ready"])
        assert poll["next_call"]["tool"] == "worker_result" and poll["next_call"]["arguments"]["turn"] == 4
        assert poll["files_to_rescue"][0]["files_done"] == 2
        assert poll["agents"][0]["capture"]["files_done"] == 2
        checkpoint = snapshot(second)
    finally:
        release.set()
    # Restore the precise checkpoint at which the second process was killed.
    for _ in range(200):
        if not second.team._capturing:
            break
        time.sleep(0.01)
    exit_at(second, checkpoint)
    phase = "reachable"
    again = roster(last)
    assert again["owner_lost"]
    recovered = advance(last, again)
    assert [x["turn"] for x in recovered["recovery_summary"]["safe_completions"]] == [1, 2, 3]
    assert recovered["assignment_status"]["job"]["status"] == "outputs_incomplete"
    step = recovered["next_call"]
    assert step["arguments"]["allow_partial"]
    assert recovered["capture"]["failures"][paths[-1]]["cause"] == "missing_in_workspace"
    count = len(reads)
    assert recovered["capture"]["failures"][paths[-1]]["tries"] == 4
    wait = tool(last, "wait", names=["job"], timeout=0, all=True)["structuredContent"]
    assert wait["next_call"] == step and wait["counts"]["outputs_incomplete"] == 1
    compact = tool(peer, "wait", names=["job"], timeout=0, all=True, include_text=False)["structuredContent"]
    assert not compact.get("next_call") and "owning session" in compact["suggested_action"]
    pool = last.team._pool
    digest = worker_plane.key_hash(agents.worker_key(snapshot(last), "job"))
    cli = worker_plane.workers_command(pool, "close", key=digest)
    listing = worker_plane.workers_command(pool, "list")
    entry = next(item["recovery"] for item in listing["registry"] if "recovery" in item)
    for page in (cli, entry):
        assert not page.get("next_call") and "owning session" in page["suggested_action"]
    for page in (roster(last), call(last, "result", turn=4), call(last, "close")):
        assert page["next_call"] == step
    partial = advance(last, recovered)
    assert len(reads) == count
    assert step["arguments"]["unpublished_only"] and len(partial["written"]) == 1
    dest = tmp_path / step["arguments"]["dest"]
    assert (dest / paths[1]).read_bytes() == real[paths[1]]
    assert not (dest / paths[0]).exists() and not (dest / paths[-1]).exists()
    close = partial["next_call"]
    assert close["tool"] == "worker_close" and close["arguments"]["abandon"] == paths[-1:]
    assert tool(last, "close", **dict(close["arguments"], abandon=paths))["isError"]
    assert tool(last, "close", **dict(close["arguments"], discard_unread=True))["isError"]
    for page in (roster(last), call(last, "result", turn=4), call(last, "close")):
        assert page["next_call"] == close
    closed = advance(last, partial)
    assert closed["status"] == "closed" and closed["abandoned_outputs"] == paths[-1:]
    assert len(managed.asb.added) == 4


def test_question_after_delivery(clients, managed):
    owner, other = clients(), clients()
    spawn(owner)
    wait_ready(owner, ["job"])
    row = snapshot(owner)
    row.update(status="needs_input", phase="needs_input")
    turn = row["turns"][0]
    turn.update(status="needs_input", text="Which fruit?")
    turn["settings"]["confirmed"]["job"]["status"] = "needs_input"
    exit_at(owner, row)
    for page in (call(other, "adopt"), roster(other)):
        assert page["question"] == "Which fruit?"
        step = page["next_call_template"]
        assert step["tool"] == "worker_send" and step["required"] == ["message"]
        assert step["arguments"] == dict(name="job", expected_generation_id=row["id"])


def test_dropped_followup_while_running(team):
    a, row = team
    row.update(
        status="running",
        phase="recovering",
        turn=3,
        inflight={"2": ["job"]},
        pending_turns={"3": ["job"]},
        recovering={"2": {}},
        environment={"mode": "none"},
    )
    a._record_dropped(row, [3], "owner exited")
    a._own(row)
    a._save(row)
    view = a._view(row)
    assert view["turn"] == view["active_turn"] == 2 and view["latest_submission"] == 3
    assert view["next_call"]["tool"] == "worker_wait"
    assert "retry_call" not in view


def test_staging_and_live_owner(clients, managed):
    owner, peer = clients(), clients()
    spawn(owner)
    wait_ready(owner, ["job"])
    row = snapshot(owner)
    row.update(inputs_ready=False, exec_ready=True)
    assert not owner.team._view(row)["exec_ready"]
    refused = tool(peer, "adopt", name="job")["structuredContent"]
    assert not refused.get("next_call") and "owning session" in refused["suggested_action"]


def test_capture_commit_boundary(team):
    a, row = team
    row.update(turns=[], status="running", phase="worker active")
    (item,) = a.artifacts.collect(row, "job", [], [("report", b"ok")])
    plan = dict(paths=["report"], items={"report": item}, active=True, remote_status="completed")
    row["captures"] = {"1": {"job": plan}}
    view = a._view(row)
    assert not view["capture"]["available"] and not view["available"]
    assert view["phase"] == "capture" and view["answer_status"] == "completed"
    plan["active"] = False
    assert not a._view(row)["available"]


def test_recovery_merges_persisted_confirmation(team):
    a, row = team
    row.update(turns=[], status="running", phase="recovering", effort="low", context_window=256000)
    evidence = dict(thread_id="thread", turn_id="turn", state="admitted")
    row["submissions"] = {
        "1": {
            "job": dict(
                evidence,
                confirmed=dict(
                    model="seen", effort="high", context_window=123456, observed_usage=dict(input_tokens=31)
                ),
            )
        }
    }
    previous = dict(
        submission_evidence={"job": evidence}, settings=dict(confirmed={"job": dict(status="running", run_ms=55)})
    )
    a.clients().asb._try_recover_completed_turn = lambda *args, **kw: ("completed", "done", None, None)
    record = a._recover_turn(row, 1, previous, ["job"])
    info = record["settings"]["confirmed"]["job"]
    assert (info["model"], info["effort"], info["context_window"], info["run_ms"]) == ("seen", "high", 123456, 55)
    assert info["usage"]["input_tokens"] == 31 and info["usage"]["usage_partial"]
    assert set(info["settings_mismatch"]) == {"model", "effort", "context_window"}


def test_slow_adopt_and_live_owner(clients, managed, monkeypatch):
    owner, other = clients(), clients()
    spawn(owner)
    wait_ready(owner, ["job"])
    refused = tool(other, "adopt", name="job")["structuredContent"]
    row = snapshot(owner)
    row["captures"]["1"]["job"]["items"].clear()
    row["turns"][0]["settings"]["confirmed"]["job"].pop("artifacts")
    exit_at(owner, row)
    release = threading.Event()
    original = managed.asb._exec

    def slow(fs, argv, req):
        if argv[0] == "/usr/bin/python3":
            release.wait(5.1)
            release.set()
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", slow)
    before = time.monotonic()
    try:
        page = call(other, "adopt")
        assert time.monotonic() - before < 5 and not refused.get("next_call")
        assert page["phase"] == "capture"
    finally:
        release.set()


def test_slow_history_returns_pollable_reservation(clients, managed, monkeypatch):
    owner, other, peer = clients(), clients(), clients()
    spawn(owner)
    wait_ready(owner, ["job"])
    exit_at(owner, snapshot(owner))
    release = threading.Event()
    original = other.team._recover_snapshot

    def slow(row):
        release.wait(5.2)
        return original(row)

    monkeypatch.setattr(other.team, "_recover_snapshot", slow)
    before = time.monotonic()
    try:
        page = call(other, "adopt")
        assert time.monotonic() - before < 5
        assert page["phase"] == "recovering"
        assert page["next_call"]["tool"] == "worker_wait"
        digest = worker_plane.key_hash(agents.worker_key(snapshot(owner), "job"))
        cli = worker_plane.workers_command(owner.team._pool, "close", key=digest)
        assert not cli.get("next_call")
        assert not call(peer, "result", turn=1).get("next_call")
        wait = tool(peer, "wait", names=["job"], timeout=0)["structuredContent"]
        assert not wait["ready"] and wait["pending"] and not wait.get("next_call")
        assert tool(peer, "adopt", name="job")["isError"]
    finally:
        release.set()
    for _ in range(300):
        if roster(other)["status"] == "completed":
            break
        time.sleep(0.01)
    assert roster(other)["mine"] and roster(other)["status"] == "completed"


def test_batch_rescue_does_not_abandon_an_unexported_sibling(team):
    a, row = team
    members = ["left", "right"]
    row.update(helpers=members, phase="completed")
    turn = row["turns"][0]
    turn.update(
        parts={h: "answer" for h in members}, settings=dict(confirmed={h: dict(status="completed") for h in members})
    )
    states = row["captures"] = {"1": {}}
    for h in members:
        (item,) = a.artifacts.collect(row, h, [], [(h, h.encode())])
        states["1"][h] = dict(
            paths=[h, h + ".absent"],
            items={h: item},
            attempts={h + ".absent": dict(cause="missing_in_workspace", tries=1, last_try="yesterday")},
        )
    a._own(row)
    a._save(row)
    assert a._page(row, turn)["next_call"] == a._capture_view(row)["next_call"]
    for member in members:
        step = a._capture_view(row)["next_call"]
        assert step["arguments"]["ack"] and step["arguments"]["name"] == member
        page = dict(text="answer", eof=True)
        agents.rescue.record(row, agents.rescue.displayed(row, turn, [member], page))
    for member in members:
        step = a._capture_view(row)["next_call"]
        assert step["arguments"]["name"] == member and step["arguments"]["export_artifacts"]
        plan = states["1"][member]
        plan["exported"] = {member: plan["items"][member]["sha256"]}
    assert a._capture_view(row)["next_call"]["arguments"]["abandon"] == ["left.absent", "right.absent"]


def test_capture_classification_before_first_read_and_after_loss(team):
    a, row = team
    a._own(row)
    state = {"paths": ["absent"]}
    row["captures"] = {"1": {"job": state}}
    first = a._capture_view(row)["capture"]["failures"]["absent"]
    assert first == {"tries": 0, "last_try": None, "cause": "not_tried"}

    def gone():
        raise agents.BridgeError("gone", code="cloud_env_expired")

    a.artifacts.capture(row, "job", gone, state, lambda plan: None)
    assert state["attempts"]["absent"]["cause"] == "workspace_gone"
    row["turns"][0]["text"] = ""
    assert a._capture_view(row)["next_call"]["arguments"]["ack"]
    row["owner_delivered"] = {"1": ["job"]}
    assert a._capture_view(row)["next_call"] is None


def test_invalid_header_is_not_absence(clients, managed, monkeypatch):
    owner = clients()
    original = managed.asb._exec

    def invalid(fs, argv, req):
        if argv[0] == "/usr/bin/python3" and argv[-2] == "second":
            return dict(exitCode=0, stdout=" YQ==")
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", invalid)
    spawn(owner)
    page = wait_ready(owner, ["job"])[0]
    assert page["capture"]["failures"]["second"]["cause"] == "transfer_failed"
    assert page["next_call"]["arguments"]["allow_partial"]
    saved = follow(owner, page)
    assert not saved["next_call"]["arguments"].get("allow_partial")
    assert not follow(owner, saved).get("next_call")


@pytest.fixture
def partial_job(clients, managed, monkeypatch):
    owner = clients()
    original = managed.asb._exec
    state = ["missing"]

    def read(fs, argv, req):
        if argv[0] == "/usr/bin/python3" and argv[-2] == "second":
            if state[0] == "missing":
                return dict(exitCode=44, stdout="")
            if state[0] == "offline":
                raise agents.BridgeError("offline", code="asb_rpc_error")
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", read)
    spawn(owner)
    wait_ready(owner, ["job"], include_text=False)
    return owner, state


def test_rescue_reads_unseen_pages_before_close(partial_job):
    owner, _ = partial_job
    row = snapshot(owner)
    assert not row.get("answer_reads")
    row["turns"][0]["text"] = "important TAIL99"
    owner.team._save(row)
    first = roster(owner)
    assert first["next_call"]["arguments"]["ack"]
    with agents.wait_delivery():
        assert follow(owner, first)["text"].endswith("TAIL99")
    assert not snapshot(owner).get("answer_reads")
    assert roster(owner)["next_call"] == first["next_call"]
    page = call(owner, "result", ack=True, turn=1, limit=4)
    assert page["next_call"]["arguments"]["offset"] == 4
    tail = follow(owner, page)
    body = page["text"] + tail["text"]
    while not tail["eof"]:
        assert tail["next_call"]["arguments"]["limit"] == 4
        tail = follow(owner, tail)
        body += tail["text"]
    assert body == "important TAIL99"
    assert not tail["next_call"]["arguments"].get("ack")
    tail = follow(owner, tail)
    assert not tail.get("acknowledged")
    row = snapshot(owner)
    row["turns"][0]["text"] = "changed in recovery"
    owner.team._save(row)
    assert tool(owner, "close", **tail["next_call"]["arguments"])["isError"]
    replacement = follow(owner, roster(owner))
    assert replacement["text"] == "changed in recovery"
    assert follow(owner, replacement)["status"] == "closed"


@pytest.mark.parametrize("change", ["appeared", "offline"])
def test_close_rechecks_absence(partial_job, tmp_path, change):
    owner, state = partial_job
    saved = follow(owner, roster(owner))
    read = follow(owner, saved)
    assert read["next_call"]["arguments"]["abandon"] == ["second"]
    state[0] = change
    checked = follow(owner, read)
    assert snapshot(owner) and checked["status"] != "closed"
    if change == "offline":
        assert not checked.get("next_call")
        assert checked["capture"]["failures"]["second"]["cause"] == "transfer_failed"
    else:
        args = checked["next_call"]["arguments"]
        assert args["export_artifacts"] and not args.get("ack")
        exported = follow(owner, checked)
        assert (tmp_path / args["dest"] / "second").read_bytes() == b"second"
        assert follow(owner, exported)["status"] == "closed"


def test_peer_saves_without_close_loop(partial_job, clients):
    owner, _ = partial_job
    peer = clients()
    assert not roster(peer).get("next_call")
    saved = call(peer, "result", turn=1, export_artifacts=True, allow_partial=True)
    assert saved["written"] and not saved.get("next_call")
    assert "owning session" in saved["suggested_action"]
    assert not roster(peer).get("next_call")
    assert roster(owner)["next_call"]["arguments"]["ack"]


def test_collision_preserves_both_files(partial_job, tmp_path):
    owner, _ = partial_job
    old = tmp_path / "first"
    old.write_bytes(b"original")
    refused = follow(owner, roster(owner))
    args = refused["next_call"]["arguments"]
    assert args["expected_generation_id"] == snapshot(owner)["id"] and not args.get("overwrite")
    assert follow(owner, refused)["written"]
    assert old.read_bytes() == b"original"
    assert (tmp_path / args["dest"] / "first").read_bytes() == b"first"


def test_discard_drains_before_reuse(partial_job, clients, monkeypatch):
    owner, state = partial_job
    exit_at(owner, snapshot(owner))
    state[0] = "appeared"
    other = clients()
    collect = other.team.artifacts.collect
    entered, release = threading.Event(), threading.Event()

    def pause(*args, **kw):
        entered.set()
        assert release.wait(10)
        return collect(*args, **kw)

    monkeypatch.setattr(other.team.artifacts, "collect", pause)
    try:
        adopted = call(other, "adopt")
        assert entered.is_set()
        thread = next(iter(other.team._rescues.values()))
        args = dict(discard_unread=True, expected_generation_id=adopted["generation_id"])
        draining = call(other, "close", **args)
        assert draining["status"] == "running" and draining["next_call"]["tool"] == "worker_close"
        assert snapshot(other)["id"] == adopted["generation_id"]
    finally:
        release.set()
    thread.join(5)
    assert not thread.is_alive()
    assert not other.team._path("job").exists()
    assert follow(other, draining)["status"] == "closed"
    assert not list(other.team.artifacts.root.glob("*.blob"))
    call(other, "spawn", prompt="again")
    assert wait_ready(other, ["job"])[0]["status"] == "completed"


def test_owner_loss_does_not_retire_peer_collector(partial_job, clients, monkeypatch):
    owner, state = partial_job
    state[0] = "appeared"
    peer, successor = clients(), clients()
    collect = peer.team.artifacts.collect
    entered, release = threading.Event(), threading.Event()

    def pause(*args, **kw):
        entered.set()
        assert release.wait(10)
        return collect(*args, **kw)

    monkeypatch.setattr(peer.team.artifacts, "collect", pause)
    reader = threading.Thread(target=tool, args=(peer, "result"), kwargs=dict(name="job", export_artifacts=True))
    reader.start()
    try:
        assert entered.wait(5)
        row = snapshot(owner)
        exit_at(owner, row)
        args = dict(discard_unread=True, expected_generation_id=row["id"])
        assert call(successor, "close", **args)["status"] == "running"
        assert snapshot(successor)["captures"]["1"]["job"]["active"]
    finally:
        release.set()
        reader.join(5)
    assert not reader.is_alive()
    assert call(successor, "close", **args)["status"] == "closed"
    assert not list(peer.team.artifacts.root.glob("*.blob"))


def test_shutdown_before_adoption_lease(clients, managed, monkeypatch):
    owner, other, peer = clients(), clients(), clients()
    spawn(owner)
    wait_ready(owner, ["job"])
    exit_at(owner, snapshot(owner))
    team = other.team
    original = team._adopt
    entered, resume = threading.Event(), threading.Event()

    def pause(*args):
        entered.set()
        assert resume.wait(10)
        return original(*args)

    monkeypatch.setattr(team, "_adopt", pause)
    call(other, "adopt")
    assert entered.is_set()
    closer = threading.Thread(target=team.close)
    closer.start()
    try:
        assert team._shutdown.wait(3) and closer.is_alive()
    finally:
        resume.set()
    closer.join(5)
    assert team.closed and not closer.is_alive() and not team.lease.is_locked
    assert not team.jobs and not team._rescues and roster(peer)["owner_lost"]


def test_dead_reservation_under_contention(clients, managed, monkeypatch):
    owner, other, peer = clients(), clients(), clients()
    spawn(owner)
    wait_ready(owner, ["job"])
    exit_at(owner, snapshot(owner))
    resume = threading.Event()
    team = other.team

    def pause(row):
        assert resume.wait(12)
        return {}

    monkeypatch.setattr(team, "_recover_snapshot", pause)
    call(other, "adopt")
    with peer.team.lock:
        worker = next(iter(team._rescues.values()))
        resume.set()
        worker.join(8)
        assert not worker.is_alive() and not team._rescues and not team._admission_leases
    assert call(peer, "adopt")["mine"]


def test_stopping_slot_offers_mcp_poll(team, monkeypatch):
    a, _ = team
    gate = NS(holder=lambda: dict(state="stopping"), cooldown_left=lambda: 0, _busy=lambda _: NS(retry_after=7))
    monkeypatch.setattr(a, "_container_lock", lambda: gate)
    view = a._managed_slot(None)
    assert view["retry_after_s"] == 7
    assert view["next_call"] == dict(tool="bridge_capabilities", arguments=dict(slot_only=True))
    assert "dot_bridge" not in view["recovery"] and "env gc" in view["operator_only"]


def finish(client):
    deadline = time.monotonic() + 15
    while client.team.jobs:
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_complete_sibling_saved_before_abandon(clients, managed, monkeypatch, tmp_path):
    owner = clients()
    original = managed.asb._exec
    contents = iter([b"one", b"two", b"other"])

    def execute(fs, argv, req):
        if argv[0] != "/usr/bin/python3":
            return original(fs, argv, req)
        data = next(contents, None)
        if data is None:
            return dict(exitCode=44, stdout="")
        return dict(exitCode=0, stdout=hashlib.sha256(data).hexdigest() + " " + base64.b64encode(data).decode())

    monkeypatch.setattr(managed.asb, "_exec", execute)
    call(
        owner,
        "spawn",
        environment="managed",
        allow_writes=True,
        assignments=[dict(name=h, prompt="prepare") for h in ("left", "right")],
        outputs=["first", "second"],
    )
    finish(owner)
    wait_ready(owner, ["job"], all=True, include_text=False)
    page = roster(owner)
    for member in ("left", "right"):
        args = page["next_call"]["arguments"]
        assert args["name"] == member and args["ack"]
        page = follow(owner, page)
    assert page["next_call"]["arguments"]["name"] == "left"
    digest = worker_plane.key_hash(agents.worker_key(snapshot(owner), "left"))
    cli = worker_plane.workers_command(owner.team._pool, "close", key=digest)
    assert not cli.get("next_call") and "owning session" in cli["suggested_action"]
    premature = dict(name="job", expected_generation_id=snapshot(owner)["id"], abandon=["second"])
    assert tool(owner, "close", **premature)["isError"]
    for member in ("left", "right"):
        assert page["next_call"]["arguments"]["name"] == member
        page = follow(owner, page)
    assert sorted(p.read_bytes() for p in tmp_path.rglob("rescue-*/1/*/*")) == [b"one", b"other", b"two"]
    assert page["next_call"]["arguments"] == premature
    assert follow(owner, page)["status"] == "closed"


def test_remaining_batch_question_after_adopt(clients, managed):
    owner, other = clients(), clients()
    call(
        owner,
        "spawn",
        assignments=[dict(name=h, prompt=h + "?") for h in ("left", "right")],
        expect_input=True,
    )
    finish(owner)
    wait_ready(owner, ["job"], all=True)
    assert not tool(owner, "send", name="left", message="yes")["isError"]
    finish(owner)
    wait_ready(owner, ["job"])
    exit_at(owner, snapshot(owner))
    adopted = call(other, "adopt")
    assert adopted["recovery_summary"]["unresolved"] == [dict(name="right", turn=1)]
    for view in (adopted, roster(other)):
        assert "right?" in view["question"]
        assert (
            view["next_call_template"]["tool"] == "worker_send"
            and view["next_call_template"]["arguments"]["name"] == "right"
        )


def test_live_kill_pending_until_last_file(clients, managed, tmp_path, monkeypatch):
    owner, adopter = clients(), clients()
    names = ["calc.py", "test_calc.py", "data.bin"]
    spawn(owner, names)
    finish(owner)
    row = snapshot(owner)
    plan = row["captures"]["1"]["job"]
    for path in names[1:]:
        plan["items"].pop(path)
    row["turns"][0]["settings"]["confirmed"]["job"].pop("artifacts")
    exit_at(owner, row)
    original = managed.asb._exec
    release = threading.Event()

    def pause(fs, argv, req):
        if argv[0] == "/usr/bin/python3" and argv[-2] == names[1]:
            assert release.wait(12)
        return original(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", pause)
    try:
        view = call(adopter, "adopt")
        assert view["phase"] == "capture" and view["capture"]["files_done"] == 1
        poll = view["next_call"]
        assert poll == dict(tool="worker_wait", arguments=dict(names=["job"], expected_generation_id=row["id"]))
        before = time.monotonic()
        wait = tool(adopter, "wait", timeout=1, **poll["arguments"])["structuredContent"]
        assert time.monotonic() - before >= 0.9
        assert not wait["ready"] and wait["pending"] == [dict(name="job", turn=1, helpers=["job"])]
        assert wait["next_call"] == poll
        page = call(adopter, "result", turn=1, export_artifacts=True)
        assert page["written"] == [] and page["next_call"] == poll and page["retry_after_s"] == 2
        assert "text" not in page
    finally:
        release.set()
    ready = follow(adopter, wait)
    assert ready["ready"] and not ready["pending"]
    exported = follow(adopter, ready)
    assert len(exported["written"]) == 3
    for path in names:
        assert (tmp_path / ready["next_call"]["arguments"]["dest"] / path).read_bytes() == path.encode()
    assert follow(adopter, exported)["status"] == "closed"


def test_adoption_timeout_cannot_return_replacement(clients, managed, monkeypatch):
    owner, late, successor = clients(), clients(), clients()
    call(owner, "spawn", prompt="old")
    wait_ready(owner, ["job"])
    row = snapshot(owner)
    exit_at(owner, row)
    original = late.team._adopt
    entered, release = threading.Event(), threading.Event()

    def pause(*args):
        entered.set()
        assert release.wait(8)
        return original(*args)

    monkeypatch.setattr(late.team, "_adopt", pause)
    reply = {}
    pin = dict(name="job", expected_generation_id=row["id"])
    thread = threading.Thread(target=lambda: reply.update(tool(late, "adopt", **pin)["structuredContent"]))
    thread.start()
    try:
        assert entered.wait(3)
        assert tool(successor, "close", **pin)["structuredContent"]["status"] == "closed"
        new = call(successor, "spawn", prompt="replacement")
        thread.join(4)
        assert reply["error_code"] in ("generation_mismatch", "closed_generation")
        assert not reply.get("next_call") and new["generation_id"] not in str(reply)
    finally:
        release.set()
        thread.join(4)


def test_late_recovery_before_publication(partial_job, clients):
    owner, state = partial_job
    exit_at(owner, snapshot(owner))
    state[0] = "appeared"
    adopter = clients()
    page = call(adopter, "adopt")
    assert page["available"] and page["next_call"]["arguments"]["ack"]
    for _ in range(2):
        refusal = call(adopter, "close")
        assert refusal["status"] == "unread_results" and refusal["next_call"] == page["next_call"]
        page = follow(adopter, page)
    assert len(page["written"]) == 2
    assert follow(adopter, page)["status"] == "closed"


def test_managed_question_continues_missing_outputs(partial_job):
    owner, state = partial_job
    row = snapshot(owner)
    t = row["turns"][0]
    t.update(text="City?", status="needs_input")
    t["settings"]["confirmed"]["job"]["status"] = "needs_input"
    row.update(status="needs_input", phase="needs_input")
    owner.team._save(row)
    view = roster(owner)
    step = view["next_call_template"]
    assert view["question"] == "City?" and step["arguments"]["outputs"] == ["second"]
    state[0] = "appeared"
    sent = tool(owner, "send", **step["arguments"], message="Tokyo")["structuredContent"]
    assert sent["turn"] == 2
    finish(owner)
    view = roster(owner)
    published = []
    for _ in range(7):
        if not view.get("next_call"):
            break
        assert view["next_call"]["tool"] != "worker_send"
        view = follow(owner, view)
        published.extend(item["path"].split("/")[-1] for item in view.get("written", ()))
    assert sorted(published) == ["first", "second"]
    assert not view.get("missing_outputs")


def test_verified_artifact_without_capture_plan_is_published_once(team, tmp_path):
    bridge, row = team
    ctx = NS(http_client=None, progress_token=None, cancel_event=threading.Event())
    (item,) = bridge.artifacts.collect(row, "job", [], [("legacy.txt", b"old content")])
    row["turns"][0]["settings"] = dict(confirmed={"job": dict(artifacts=[item])})
    bridge._save(row)
    read = bridge._result("job", None, dict(turn=1, ack=True), ctx)
    step = read["next_call"]
    assert step["arguments"]["unpublished_only"]
    done = bridge._result("job", None, step["arguments"], ctx)
    assert (tmp_path / step["arguments"]["dest"] / "legacy.txt").read_bytes() == b"old content"
    assert not done.get("next_call")
    assert not bridge._guidance(bridge._load(bridge._path("job"))).get("next_call")


def test_empty_answer_still_delivers_status_before_close(partial_job):
    owner, _ = partial_job
    row = snapshot(owner)
    row["turns"][0]["text"] = ""
    row.pop("deliveries", None)
    owner.team._save(row)
    owner.team.seen.clear()
    read = roster(owner)
    assert read["next_call"]["arguments"]["ack"]
    export = follow(owner, read)
    assert export["next_call"]["arguments"]["allow_partial"]
    close = follow(owner, export)
    assert close["next_call"]["arguments"]["abandon"] == ["second"]
    assert follow(owner, close)["status"] == "closed"


def test_failed_recheck_without_binding_is_consumed(partial_job):
    client, _ = partial_job
    page = follow(client, roster(client))
    page = follow(client, page)
    row = snapshot(client)
    row["workers"].pop("job")
    plan = row["captures"]["1"]["job"]
    plan["attempts"]["second"]["cause"] = "transfer_failed"
    client.team._save(row)
    page = roster(client)
    assert page["next_call"]["arguments"]["export_artifacts"]
    failed = follow(client, page)
    for reply in (failed, roster(client), call(client, "close")):
        assert not reply.get("next_call")
        assert "transfer_failed" in reply["suggested_action"]
    assert snapshot(client)["captures"]["1"]["job"]["attempts"]["second"]["tries"] == 1


@pytest.mark.parametrize("probe", ["absent", "late", "failed"])
def test_managed_batch_replays_only_unsent_members(clients, managed, monkeypatch, probe):
    owner = clients()
    requests = []
    original = managed.asb._exec
    args = dict(
        name="job",
        environment="managed",
        allow_writes=True,
        outputs=["x", "y"],
        assignments=[dict(name=h, prompt=h, files=[dict(path=h, content=h)]) for h in "bcde"],
    )

    def read(fs, argv, req):
        if argv[0] != "/usr/bin/python3":
            return original(fs, argv, req)
        path = argv[-2]
        requests.append(path)
        if len(requests) == 5 and probe == "failed":
            raise agents.BridgeError("unreachable", code="asb_rpc_error")
        if path == "y" and (len(requests) == 4 or len(requests) == 5 and probe == "absent"):
            return dict(exitCode=44, stdout="")
        data = path.encode()
        return dict(exitCode=0, stdout=hashlib.sha256(data).hexdigest() + " " + base64.b64encode(data).decode())

    monkeypatch.setattr(managed.asb, "_exec", read)
    first = tool(owner, "spawn", **args)["structuredContent"]
    finish(owner)
    page = roster(owner)
    retries = []
    exports = []
    trace = []
    for _ in range(20):
        trace.append((page.get("status"), page.get("error_code"), page.get("suggested_action"), len(requests)))
        if not (step := page.get("next_call") or page.get("next_call_template")):
            break
        assert step["arguments"]["expected_generation_id"] == first["generation_id"]
        if step.get("template"):
            assert step["tool"] == "worker_spawn" and set(args) <= set(step["required"]) | step["arguments"].keys()
            filled = {**args, **step["arguments"]}
            page = tool(owner, "spawn", **filled)["structuredContent"]
            finish(owner)
            if page["turn"] == 1:
                assert len(requests) == 5 and not retries
                if probe == "failed":
                    assert not page.get("next_call") and "transfer_failed" in page["suggested_action"]
                    assert snapshot(owner)["held_workspace"]["name"] == "c"
                    return
                assert probe == "late" and page["next_call"]["arguments"]["unpublished_only"]
                continue
            retries.append(page["name"])
            replay = tool(owner, "spawn", **filled)["structuredContent"]
            assert replay.get("replayed")
        else:
            page = follow(owner, page)
        exports.extend(page.get("written", ()))
    assert probe != "failed" and retries == ["d", "e"] and len(exports) == 7 + (probe == "late"), str(trace)
    assert page["status"] == "closed" and page.get("abandoned_outputs", []) == (["y"] if probe == "absent" else [])


def lost_worker(clients):
    owner = clients()
    spawn(owner)
    wait_ready(owner, ["job"])
    exit_at(owner, snapshot(owner))


def test_a_loser_hears_it_also_when_the_look_at_the_owner_is_slow(clients, managed, monkeypatch):
    """The look at a living owner takes 1 s. On a busy PC the answer of a loser came before its end, without an error."""
    lost_worker(clients)
    winner, loser = clients(), clients()
    assert call(winner, "adopt")["mine"]
    monkeypatch.setattr(agents, "ADOPT_ANSWER_S", 0.2, raising=False)
    for _ in range(2):
        reply = tool(loser, "adopt", name="job")
        assert reply["isError"] and reply["structuredContent"]["code"] == "not_owner", reply
    assert snapshot(loser)["owner"] == winner.team.session


def test_an_attempt_beside_the_winner_does_not_call_the_worker_its_own(clients, managed, monkeypatch):
    """Both programs are between their look at the lost owner and the write of the new one."""
    lost_worker(clients)
    winner, loser = clients(), clients()
    recover, attempt = winner.team._recover_snapshot, loser.team._adopt
    recovered, tried = threading.Event(), threading.Event()

    def stop_winner(row):
        assert recovered.wait(30)
        return recover(row)

    def stop_loser(*args):
        assert tried.wait(30)
        return attempt(*args)

    monkeypatch.setattr(winner.team, "_recover_snapshot", stop_winner)
    monkeypatch.setattr(loser.team, "_adopt", stop_loser)
    monkeypatch.setattr(agents, "ADOPT_DECIDE_S", 0, raising=False)
    try:
        assert call(winner, "adopt")["mine"]
        for _ in range(2):  # The second call of the same session meets the first one.
            undecided = call(loser, "adopt")
            assert undecided["mine"] is False and undecided["next_call"]["tool"] == "worker_adopt"
            assert roster(loser)["mine"] is False and roster(winner)["mine"]
    finally:
        recovered.set()
        for thread in list(winner.team._rescues.values()):
            thread.join(10)
        tried.set()
        for thread in list(loser.team._rescues.values()):
            thread.join(10)
    assert snapshot(loser)["owner"] == winner.team.session
    reply = tool(loser, undecided["next_call"]["tool"].partition("_")[2], **undecided["next_call"]["arguments"])
    assert reply["structuredContent"]["code"] == "not_owner"
