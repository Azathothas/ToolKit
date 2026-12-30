# SPDX-License-Identifier: 0BSD
"""Results, waits and refusals of workers must be true and name the next step."""

import json
import re
import threading
import time
from datetime import UTC, datetime

import pytest
from conftest import write_auth_json
from filelock import FileLock
from test_agent_tools import long_waits
from test_fix20_g2b import call
from test_fix22_g3 import clients as clients
from test_fix22_g3 import exit_at, snapshot, spawn
from test_fix_f import finish_batch, server, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_w3_c import managed as managed
from test_worker_plane import done, notif

from dot_bridge import __version__, agents, container_lock, dot_limits, env_access, worker_plane
from dot_bridge.agent_spec import worker_tool
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.container_lock import ContainerLock, compute_root
from dot_bridge.errors import BridgeError
from dot_bridge.usage_sources import hash_id
from dot_bridge.worker_plane import DotWorkerLimitError, WorkerPool

FENCE = chr(96) * 3
# The managed fixture replaces this check. Tests of the queue need the real one.
SLOT_CHECK = WorkerPool.managed_slot_busy


def until(check, limit=20):
    end = time.monotonic() + limit
    while not check():
        assert time.monotonic() < end
        time.sleep(0.03)


def run(dispatcher, body, **spawn):
    d, bundle = dispatcher
    bundle.asb.script = respond(body)
    call(d, "spawn", name="job", prompt="work", **spawn)
    return d, wait_ready(d, ["job"])[0]


# --- quoted file markers (#177) ---


@pytest.mark.parametrize(
    "body",
    [
        "The tool prints\n=== FILE: ...\n=== END ===\nlines.",
        "hello\n== END = x\nbye",
        f"Example:\n{FENCE}text\n=== FILE: a.txt ===\nfoo\n{FENCE}",
        "A truncated example:\n=== FILE: a.txt ===\nfoo",
        "It ends with\n=== END FILE ===",
    ],
)
def test_quoted_markers_are_text(dispatcher, tmp_path, body):
    d, ready = run(dispatcher, body)
    pages = [ready, call(d, "result", name="job"), call(d, "result", name="job", save_to="answer")]
    for page in pages:
        assert page["status"] == "completed" and not page.get("error") and "files_incomplete" not in page
        assert "count as text" in page["marker_warning"]
    assert pages[1]["text"] == body and (tmp_path / "answer").read_text(encoding="utf-8") == body
    assert call(d, "list", name="job")["agents"][0]["status"] == "completed"
    for partial in (False, True):
        refused = tool(d, "result", name="job", extract_files=True, allow_partial=partial)
        assert refused["isError"] and refused["structuredContent"]["error_code"] == "result_file_refused"


@pytest.mark.parametrize(
    "quote",
    [
        "The tool prints\n=== FILE: ...\n=== END ===\nlines.\n",
        "Quoted\n=== FILE: other.txt ===\nno end\n",
        "Quoted\n=== END = x\n",
        "Quoted\n=== END FILE: other.txt ===\n",
        '=== FILE: "other.txt ===\n',
        "=== FILE: photo.png ===\nnot a picture\n=== END FILE ===\n",
    ],
)
def test_only_declared_paths_count(dispatcher, tmp_path, quote):
    body = quote + "=== FILE: out.txt ===\nbody\n=== END FILE ===\ntail"
    d, ready = run(dispatcher, body, outputs=["out.txt"])
    assert ready["status"] == "completed" and ready["manifest_checked"] and "files_incomplete" not in ready
    assert call(d, "result", name="job")["text"] == body
    saved = call(d, "result", name="job", extract_files=True, expected_files=["out.txt"])
    assert [item["path"] for item in saved["written"]] == ["out.txt"]
    assert (tmp_path / "out.txt").read_bytes() == b"body\n"


EXAMPLE = "=== FILE: out.txt ===\nEXAMPLE\n=== END FILE: out.txt ===\n"


@pytest.mark.parametrize("end", ["=== END FILE: doc.md ===", "=== END FILE ==="])
@pytest.mark.parametrize("noise", ["", "=== FILE: ... ===\n", f"{FENCE}text\n=== END FILE: doc.md ===\n{FENCE}\n"])
@pytest.mark.parametrize("real", [False, True])
def test_an_example_inside_another_file_is_not_the_declared_file(dispatcher, tmp_path, end, noise, real):
    if noise.startswith("===") and "doc.md" not in end:
        pytest.skip("A bare end closes the innermost marker.")
    body = f"=== FILE: doc.md ===\nWrite\n{noise}{EXAMPLE}{end}\n"
    if real:
        body += "=== FILE: out.txt ===\nbody\n=== END FILE ===\n"
    d, ready = run(dispatcher, body, outputs=["out.txt"])
    if real:
        assert ready["status"] == "completed"
        call(d, "result", name="job", extract_files=True, expected_files=["out.txt"])
        assert (tmp_path / "out.txt").read_bytes() == b"body\n"
        return
    assert ready["status"] == "outputs_incomplete" and ready["missing_outputs"] == ["out.txt"]
    tool(d, "result", name="job", extract_files=True)
    assert not (tmp_path / "out.txt").exists()


def test_damaged_declared_file_names_the_repair(dispatcher):
    d, ready = run(dispatcher, "=== FILE: ...\n=== FILE: out.txt ===\nbody", outputs=["out.txt"])
    page = call(d, "result", name="job", ack=True)
    for view in (ready, page):
        assert view["status"] == "outputs_incomplete" and view["files_incomplete"] == ["out.txt"]
        assert "out.txt" in view["error"]
    assert page["next_call"]["tool"] == "worker_send" and page["next_call"]["arguments"]["outputs"] == ["out.txt"]


def test_incomplete_always_names_a_step(dispatcher):
    body = "=== FILE: saved.txt ===\nsaved\n=== END FILE ===\n=== FILE: lost.txt ===\npartial"
    d, ready = run(dispatcher, body)
    assert ready["status"] == "outputs_incomplete" and ready["next_call"]
    call(d, "result", name="job", ack=True)
    for page in (call(d, "result", name="job"), call(d, "list", name="job")["agents"][0]):
        assert page["next_call"]["tool"] == "worker_send", page
        assert "lost.txt" in page["next_call"]["arguments"]["message"]
    # The repair itself fails: the answer can only be accepted as it is, and the advice ends there.
    call(d, "send", **page["next_call"]["arguments"])
    wait_ready(d, ["job"])
    page = call(d, "result", name="job", ack=True)
    assert page["turn"] == 2 and page["status"] == "outputs_incomplete"
    assert page["next_call"]["tool"] == "worker_result" and page["next_call"]["arguments"]["allow_partial"]
    page = call(d, "result", **page["next_call"]["arguments"])
    assert page["next_call"]["tool"] == "worker_close"
    assert call(d, "close", **page["next_call"]["arguments"])["name_free"]


# --- a turn that ended without an answer is a state, not an argument error ---


def ended(dispatcher, monkeypatch, code):
    d, bundle = dispatcher
    if code == "remote_failure":
        bundle.asb.script = lambda thread, turn, text: [done(thread, turn, "TURN_STATUS_FAILED")]
    elif code == "interrupted":
        bundle.asb.script = lambda thread, turn, text: [done(thread, turn, "TURN_STATUS_INTERRUPTED")]
    else:

        def refuse(*args, **kwargs):
            raise BridgeError("Refused.", code=code)

        monkeypatch.setattr(WorkerPool, "acquire", refuse)
    call(d, "spawn", name="job", prompt="work", outputs=["out.txt"])
    wait_ready(d, ["job"])
    return d


@pytest.mark.parametrize("code", ["dot_worker_limit", "worker_lost", "stream_lost", "remote_failure", "interrupted"])
@pytest.mark.parametrize(
    "options",
    [dict(save_to="answer"), dict(extract_files=True), dict(export_artifacts=True), dict(turn=1, snapshot=True)],
)
def test_failed_turn_answers_a_poller_with_its_state(dispatcher, monkeypatch, tmp_path, code, options):
    d = ended(dispatcher, monkeypatch, code)
    plain = call(d, "result", name="job")
    first = call(d, "result", name="job", **options)
    assert first["status"] == plain["status"] == "failed" and first["error_code"] == plain["error_code"]
    assert plain["error"] in first["error"] and first["turn"] == 1
    assert first["retryable"] is False and first.get("next_call") == plain.get("next_call")
    assert first["suggested_action"] == plain["suggested_action"] and "Delivery complete" not in first["error"]
    if "snapshot" not in options:
        assert first["written"] == []
    if "save_to" in options:
        assert "no answer text" in first["error"]
    assert call(d, "result", name="job", **options) == first
    assert not (tmp_path / "answer").exists()
    # Nothing was refused, so the ledger must not count another failure.
    rows = AnalyticsLedger(d.team.root.parent.parent).read_records()
    assert not [row for row in rows if row.get("request_kind") == "result"]


def test_unaccepted_draft_names_the_call_that_saves_it(dispatcher, tmp_path):
    d, _ = run(dispatcher, "half")
    with d.team.lock:
        row = d.team._load(d.team._path("job"))
        row["turns"][-1].update(status="failed", error_code="worker_failed")
        d.team._save(row)
    refused = tool(d, "result", name="job", save_to="draft")
    page = refused["structuredContent"]
    assert refused["isError"] and page["error_code"] == "worker_failed" and page["status"] == "failed"
    assert page["turn"] == 1 and page["retryable"] is False and page["written"] == []
    assert call(d, "result", **page["next_call"]["arguments"])["written"]
    assert (tmp_path / "draft").read_text() == "half"


def test_wrong_turn_is_still_an_argument_error(dispatcher):
    d, _ = run(dispatcher, "done")
    page = tool(d, "result", name="job", turn=7)["structuredContent"]
    assert page["error_code"] == "validation_error" and page["available_turns"] == [1]
    assert "latest turn is 1" in page["error"]


# --- a busy registry is no news, not a failure ---


@pytest.fixture
def working(dispatcher):
    """A worker whose stream stays open without a terminal event."""
    d, bundle = dispatcher
    bundle.asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="draft")
    ]

    def start():
        call(d, "spawn", name="job", prompt="work")
        until(lambda: snapshot(d)["phase"] == "working")
        return d

    yield start
    # The server drains open turns before it exits.
    tool(d, "close", name="job", discard_unread=True)


@pytest.mark.parametrize("finished", [False, True])
def test_busy_registry_answers_with_the_last_saved_state(dispatcher, working, finished, monkeypatch):
    if finished:
        d, bundle = dispatcher
        bundle.asb.script = respond("answer")
        call(d, "spawn", name="job", prompt="work")
        finish_batch(d, "job")
    else:
        d = working()

    def locked(action, **options):
        # The heartbeat holds the lock for one write, and a busy disk can take seconds for it.
        with FileLock(str(d.team.root / "team.lock"), timeout=60):
            asked.append(time.monotonic())
            return tool(d, action, **options)

    asked, gave_up, peek = [], [], d.team._peek
    monkeypatch.setattr(d.team, "_peek", lambda *a: gave_up.append(time.monotonic()) or peek(*a))
    for options in (dict(timeout=0), dict(timeout=1), dict(timeout=0, names=["job"])):
        reply = locked("wait", **options)
        # So long it competed for the lock. The time of the reads after it belongs to the disk.
        assert gave_up[-1] - asked[-1] < options["timeout"] + 3 and len(gave_up) == len(asked)
        page = reply["structuredContent"]
        assert not reply["isError"] and page["registry_busy"] and page["ready"] == []
        assert "worker_wait" in page["registry_note"]
        (agent,) = page["agents"]
        assert agent["name"] == "job" and agent["status"] == ("completed" if finished else "running")
        assert bool(page["pending"]) is not finished
        if finished:
            assert agent["next_call"]["tool"] == "worker_result"
    for options in ({}, dict(compact=True), dict(name="job")):
        reply = locked("list", **options)
        page = reply["structuredContent"]
        assert not reply["isError"] and page["registry_busy"] and [a["name"] for a in page["agents"]] == ["job"]
    assert locked("wait", names=["absent"], timeout=0)["structuredContent"]["error_code"] == "unknown_id"
    until(lambda: "registry_busy" not in call(d, "list"))
    if finished:
        # The reads without the lock consumed nothing.
        assert wait_ready(d, ["job"])[0]["text"] == "answer"


@pytest.mark.parametrize("action", ["result", "capabilities"])
def test_busy_registry_is_a_named_state_for_reads(dispatcher, monkeypatch, action):
    d, _ = run(dispatcher, "answer")
    monkeypatch.setattr(d.team.lock, "timeout", 0.2)
    options = dict(name="job") if action == "result" else {}
    with FileLock(str(d.team.root / "team.lock"), timeout=5):
        reply = d.handle_message(
            {"id": 7, "method": "tools/call", "params": {"name": worker_tool(action), "arguments": options}}
        )
    page = reply["result"]["structuredContent"]
    assert reply["result"]["isError"] and page["error_code"] == "busy"
    assert page["retryable"] and page["retry_safe"] and page["next_call"]["tool"] == worker_tool(action)
    assert not tool(d, action, **page["next_call"]["arguments"])["isError"]


def test_wait_gets_a_turn_among_many_writers(dispatcher):
    d, _ = run(dispatcher, "answer")
    call(d, "send", name="job", message="again")
    finish_batch(d, "job", 2)
    stop = threading.Event()

    def hog():
        while not stop.is_set():
            with FileLock(str(d.team.root / "team.lock"), timeout=5):
                time.sleep(0.05)
            time.sleep(0.02)

    thread = threading.Thread(target=hog)
    thread.start()
    try:
        with long_waits(d):
            assert call(d, "wait", names=["job"], timeout=30)["ready"][0]["turn"] == 2
    finally:
        stop.set()
        thread.join()


def test_idle_wait_leaves_the_lock_to_others(working, monkeypatch):
    d = working()
    scans = []
    scan = d.team._scan_rows
    monkeypatch.setattr(d.team, "_scan_rows", lambda **kw: scans.append(1) or scan(**kw))
    assert not call(d, "wait", timeout=2)["ready"]
    assert len(scans) <= 8


# --- the managed slot ---


def managed_pair(clients, **options):
    first, second = clients(), clients()
    call(first, "spawn", name="one", environment="managed", prompt="run", **options)
    wait_ready(first, ["one"])
    return first, second


def test_unconfirmed_release_is_retried_until_the_slot_is_free(clients, managed, monkeypatch):
    monkeypatch.setattr(agents, "RELEASE_GRACE_S", 0.1)
    monkeypatch.setattr(agents, "RELEASE_RETRY_S", 0.2, raising=False)
    first, second = managed_pair(clients)
    release = first.team._release_managed
    refusals = [1, 1]

    def flaky(pool, row, **kwargs):
        if refusals:
            refusals.pop()
            raise BridgeError("Unconfirmed.", code="cleanup_pending", details={"remote_archive": "pending"})
        return release(pool, row, **kwargs)

    monkeypatch.setattr(first.team, "_release_managed", flaky)
    call(second, "spawn", name="two", environment="managed", prompt="run")
    assert wait_ready(second, ["two"])[0]["status"] == "completed"
    row = call(first, "list", name="one")["agents"][0]
    assert row["status"] == "completed" and row["released"]["slot"] == "released" and not refusals


@pytest.mark.parametrize("moment", ["idle", "release"])
def test_a_busy_registry_does_not_end_the_watch(clients, managed, monkeypatch, moment):
    """Many workers can keep the registry busy for longer than one wait of the watcher."""
    monkeypatch.setattr(agents, "RELEASE_GRACE_S", 0.1)
    first, second = managed_pair(clients)
    monkeypatch.setattr(agents, "PERSIST_TIMEOUT_S", 0.3)
    release, seen = first.team._release_managed, []

    def hold():
        with FileLock(str(first.team.root / "team.lock"), timeout=5):
            time.sleep(1.2)

    def slow(pool, row, **kwargs):
        seen.append(row["name"])
        result = release(pool, row, **kwargs)
        if len(seen) == 1:
            threading.Thread(target=hold).start()
            time.sleep(0.2)
        return result

    if moment == "release":
        monkeypatch.setattr(first.team, "_release_managed", slow)
    else:
        time.sleep(0.6)
        hold()
        assert first.team._idle_thread.is_alive()
    call(second, "spawn", name="two", environment="managed", prompt="run")
    assert wait_ready(second, ["two"])[0]["status"] == "completed"
    until(lambda: call(first, "list", name="one")["agents"][0].get("released"))
    assert call(first, "list", name="one")["agents"][0]["released"]["slot"] == "released"
    assert not json.loads(first.team._path("one").read_text(encoding="utf-8")).get("yielding")


@pytest.mark.parametrize("batch", [False, True])
def test_files_that_were_never_written_do_not_hold_the_slot(clients, managed, monkeypatch, tmp_path, batch):
    monkeypatch.setattr(agents, "RELEASE_GRACE_S", 0.1)
    execute = managed.asb._exec

    def absent(fs, argv, req):
        if argv[0] == "/usr/bin/python3":
            return {"exitCode": 44, "stdout": ""}
        return execute(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", absent)
    # A batch stops at the first member with missing files and keeps its workspace.
    tasks = dict(assignments=[dict(name=n, prompt=n) for n in ("a", "b")]) if batch else {}
    first, second = managed_pair(clients, allow_writes=True, outputs=["absent"], **tasks)
    finish_batch(first, "one")
    assert call(first, "list", name="one")["agents"][0]["outputs_incomplete"]
    call(second, "spawn", name="two", environment="managed", prompt="run")
    assert wait_ready(second, ["two"])[0]["status"] == "completed"
    with first.team.lock:
        row = first.team._load(first.team._path("one"))
    assert row["released"]["slot"] == "released" and "held_workspace" not in row
    # The finished answer stays readable without its container.
    for options in ({}, {}, dict(save_to="answer", allow_partial=True), dict(export_artifacts=True)):
        page = tool(first, "result", name="one", **options)["structuredContent"]
        assert page.get("error_code") != "not_owner" and "changed during capture" not in str(page), page
        if "save_to" in options:
            assert page["written"] and (tmp_path / "answer").read_text(encoding="utf-8")
        elif not options:
            assert page["text"] or page["assignments"]


@pytest.mark.parametrize("recovers", [False, True])
def test_uncaptured_files_hold_the_slot_for_a_limited_time(clients, managed, monkeypatch, recovers):
    monkeypatch.setattr(agents, "RELEASE_GRACE_S", 0.1)
    monkeypatch.setattr(agents, "RELEASE_CAPTURE_S", 2.5)
    execute = managed.asb._exec
    broken = True
    reads = []

    def flaky(fs, argv, req):
        if argv[0] == "/usr/bin/python3" and "/workspace/state" in fs:
            reads.append(time.monotonic())
            if broken:
                return {"exitCode": 1, "stdout": ""}
        return execute(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", flaky)
    first, second = clients(), clients()
    call(
        first,
        "spawn",
        name="one",
        environment="managed",
        prompt="run",
        allow_writes=True,
        files=[dict(path="state", content="only copy")],
        outputs=["state"],
    )
    wait_ready(first, ["one"])
    assert call(first, "list", name="one")["agents"][0]["outputs_incomplete"]
    broken = not recovers
    call(second, "spawn", name="two", environment="managed", prompt="run")
    until(lambda: call(first, "list", name="one")["agents"][0].get("release_warning"))
    warned, before = time.monotonic(), len(reads)
    time.sleep(1.2)
    assert not call(first, "list", name="one")["agents"][0].get("released")
    assert wait_ready(second, ["two"])[0]["status"] == "completed"
    # One last try at the only copy, after the limit and before the release.
    assert len(reads) > before and reads[before] - warned > 1.5
    page = tool(first, "result", name="one")["structuredContent"]
    assert page["answer_status"] == "completed" and page.get("missing_outputs", []) == ([] if recovers else ["state"])


@pytest.fixture
def real_queue(monkeypatch, managed, tmp_path):
    """The admission check of the product, with one compute account for every profile of the test."""
    monkeypatch.setattr(WorkerPool, "managed_slot_busy", SLOT_CHECK)
    for module in (container_lock, worker_plane, env_access):
        monkeypatch.setattr(module, "compute_root", lambda *args: tmp_path / "compute")


def released(client):
    return call(client, "list", name="one")["agents"][0].get("released")


def given_back(client):
    """The next worker can get the slot, and even finish, just before the list says so. A release can need a second try."""
    until(lambda: (released(client) or {}).get("slot") == "released")
    return True


@pytest.mark.parametrize("other_profile", [False, True])
def test_a_spawn_gets_the_slot_of_a_finished_worker(clients, managed, monkeypatch, tmp_path, real_queue, other_profile):
    monkeypatch.setattr(agents, "RELEASE_GRACE_S", 0.5)
    first, second = managed_pair(clients)
    if other_profile:
        (tmp_path / "other").mkdir()
        second = server(tmp_path / "other", managed)
    try:
        call(second, "spawn", name="two", environment="managed", prompt="run")
        assert wait_ready(second, ["two"])[0]["status"] == "completed"
        assert given_back(first)
    finally:
        second.close()


@pytest.mark.parametrize("other_profile", [False, True])
def test_a_closed_job_leaves_the_idle_worker_alone(clients, managed, monkeypatch, tmp_path, real_queue, other_profile):
    monkeypatch.setattr(agents, "RELEASE_GRACE_S", 1.5)
    first, second = managed_pair(clients)
    if other_profile:
        (tmp_path / "other").mkdir()
        second = server(tmp_path / "other", managed)
    try:
        call(second, "spawn", name="two", environment="managed", prompt="run")
        until(lambda: call(first, "list", name="one")["agents"][0].get("release_warning"))
        call(second, "close", name="two", discard_unread=True)
        time.sleep(3.5)
        assert not released(first)
        assert call(first, "send", name="one", message="again")["turn"] == 2
        wait_ready(first, ["one"])
    finally:
        second.close()


def leave(client, name="one"):
    """The process of a client ends without a close."""
    client.team._shutdown.set()
    with client.team.lock:
        row = client.team._load(client.team._path(name))
        # Its threads live on in this test, but a process that ended writes nothing.
        client.team._save = lambda row: None
        exit_at(client, row)


@pytest.mark.parametrize("adopted", [False, True])
def test_a_restart_does_not_lose_the_slot(clients, managed, monkeypatch, real_queue, adopted):
    monkeypatch.setattr(agents, "RELEASE_GRACE_S", 0.3)
    first, second = managed_pair(clients)
    leave(first)
    if adopted:
        call(second, "adopt", name="one")
    call(second, "spawn", name="two", environment="managed", prompt="run", queue_timeout_s=60)
    if not adopted:
        until(lambda: "queue_holder" in call(second, "list", name="two")["agents"][0])
        holder = call(second, "list", name="two")["agents"][0]["queue_holder"]
        assert holder["worker"] == "one" and holder["state"] == "completed" and holder["age_s"] >= 0
        assert holder["free_call"]["tool"] == "worker_adopt" and "worker_adopt" in holder["free_with"]
        assert call(second, "capabilities", slot_only=True)["managed_slot"]["queue_holder"]["worker"] == "one"
        call(second, "adopt", **holder["free_call"]["arguments"])
    assert wait_ready(second, ["two"])[0]["status"] == "completed"
    assert given_back(second)


# The stopped client is still a thread of this process and finds its turn taken over.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("known", [True, False])
def test_a_worker_adopted_at_work_gives_the_slot_back_later(clients, managed, monkeypatch, real_queue, known):
    monkeypatch.setattr(agents, "RELEASE_GRACE_S", 0.3)
    monkeypatch.setattr(agents, "RELEASE_CAPTURE_S", 5)
    asb, finish = managed.asb, managed.asb.script
    asb.script = lambda thread, turn, text: [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="x")]
    first, second = clients(), clients()
    call(first, "spawn", name="one", environment="managed", prompt="run")
    until(lambda: call(first, "list", name="one")["agents"][0]["phase"] == "working")
    state = "running"

    def lookup(*args, **kwargs):
        if not known:
            raise BridgeError("offline", code="upstream_unavailable")
        return (state, "answer" if state == "completed" else "", 1, None)

    monkeypatch.setattr(asb, "_try_recover_completed_turn", lookup)

    def gone(*args, **kwargs):
        raise BridgeError("This process is gone.", code="cleanup_pending")

    # Its threads go on in this test. They must not stop the container that a dead process leaves behind.
    monkeypatch.setattr(first.team, "_release_managed", gone)
    leave(first)
    for stop, *_ in first.team.jobs.values():
        stop.set()
    call(second, "adopt", name="one")
    asb.script = finish
    call(second, "spawn", name="two", environment="managed", prompt="run")
    until(lambda: not known or call(second, "list", name="two")["agents"][0]["status"] == "queued")
    time.sleep(2)
    # Without a proven end the turn can still run in its container. That holds the slot for a limited time.
    row = call(second, "list", name="one")["agents"][0]
    assert row["status"] == ("recovering" if known else "interrupted") and not row.get("released")
    state = "completed"
    assert wait_ready(second, ["two"])[0]["status"] == "completed"
    assert given_back(second)
    if known:
        assert call(second, "result", name="one")["text"] == "answer"


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_an_adopted_worker_notes_a_release_that_the_janitor_finished(clients, managed, monkeypatch, real_queue):
    """The slot is free before the next worker asks, so nobody ever waits for the adopted one."""
    asb, finish = managed.asb, managed.asb.script
    asb.script = lambda thread, turn, text: [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="x")]
    first, second = clients(), clients()
    call(first, "spawn", name="one", environment="managed", prompt="run")
    until(lambda: call(first, "list", name="one")["agents"][0]["phase"] == "working")
    monkeypatch.setattr(asb, "_try_recover_completed_turn", lambda *args, **kwargs: ("completed", "answer", 1, None))
    leave(first)
    for stop, *_ in first.team.jobs.values():
        stop.set()
    pool = second.team._worker_pool(second.team.clients())

    def free():
        pool.gc(older_than_s=0)
        return not pool.managed_slot_busy()

    until(free)
    call(second, "adopt", name="one")
    asb.script = finish
    call(second, "spawn", name="two", environment="managed", prompt="run")
    assert wait_ready(second, ["two"])[0]["status"] == "completed"
    assert given_back(second)
    assert call(second, "result", name="one")["text"] == "answer"


def test_another_profile_can_ask_for_the_slot(clients, managed, monkeypatch):
    monkeypatch.setattr(agents, "RELEASE_GRACE_S", 0.1)
    first, _ = managed_pair(clients)
    pool = first.team._pool
    slot = ContainerLock.compute(compute_root(pool.home, pool.asb))
    assert slot.holder()
    time.sleep(1.2)
    assert not call(first, "list", name="one")["agents"][0].get("released")
    with pytest.raises(BridgeError) as refusal:
        slot.acquire(client="other", session="b" * 32, worker="c" * 64)
    assert "held by" in str(refusal.value) and "worker_close" in str(refusal.value)
    # One refusal is not a queue. The caller must still be there when the warning has run out.
    until(lambda: call(first, "list", name="one")["agents"][0].get("release_warning"))
    time.sleep(1)
    assert not released(first)
    until(lambda: slot.want() or released(first))
    assert not slot.holder()


def test_a_refusal_names_the_holder_and_the_call_that_frees_it(clients, managed, monkeypatch):
    monkeypatch.setattr(agents, "RELEASE_GRACE_S", 300)
    first, second = managed_pair(clients)
    call(first, "spawn", name="mine", environment="managed", prompt="run", queue_timeout_s=2)
    until(lambda: "queue_holder" in call(first, "list", name="mine")["agents"][0])
    holder = call(first, "list", name="mine")["agents"][0]["queue_holder"]
    assert holder["worker"] == "one" and holder["state"] == "completed" and holder["age_s"] >= 0
    assert holder["free_call"]["tool"] == "worker_close" and holder["free_call"]["arguments"]["name"] == "one"
    failed = wait_ready(first, ["mine"])[0]
    assert failed["error_code"] == "queue_timeout" and "'one'" in failed["error"] and "worker_close" in failed["error"]
    slot = call(second, "capabilities", slot_only=True)["managed_slot"]
    assert slot["queue_holder"]["worker"] == "one" and "free_call" not in slot["queue_holder"]
    call(first, "close", **holder["free_call"]["arguments"], discard_unread=True)


def test_no_step_ends_a_holder_that_still_works(clients, managed):
    first, second = clients(), clients()
    finish = managed.asb.script
    managed.asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="x")
    ]
    call(first, "spawn", name="one", environment="managed", prompt="run")
    until(lambda: call(first, "list", name="one")["agents"][0]["phase"] == "working")
    managed.asb.script = finish
    try:
        for client in (first, second):
            holder = call(client, "capabilities", slot_only=True)["managed_slot"]["queue_holder"]
            assert holder["worker"] == "one" and holder["state"] == "running"
            assert "free_call" not in holder and "worker_close" not in holder["free_with"]
        assert "worker_wait" in call(first, "capabilities", slot_only=True)["managed_slot"]["queue_holder"]["free_with"]
    finally:
        call(first, "close", name="one", discard_unread=True)


# --- a silent worker ---


@pytest.mark.parametrize("remote", ["running", "completed", "lost"])
def test_long_silence_is_checked_once_and_only_reported(working, monkeypatch, remote):
    d = working()
    asb = d.team.clients().asb
    lookups = []

    def list_turns(thread, **kwargs):
        lookups.append(thread)
        if remote == "lost":
            raise BridgeError("offline", code="upstream_unavailable")
        turn = asb.added[-1]["turn"]
        status = "TURN_STATUS_IN_PROGRESS" if remote == "running" else "TURN_STATUS_COMPLETED"
        return {"data": {"values": [{"id": turn, "status": status}]}}

    monkeypatch.setattr(asb, "list_turns", list_turns)
    submissions = len(asb.added)
    agent = call(d, "list")["agents"][0]
    assert agent["silent_s"] >= 0 and agent["last_event_at"] and "silence_check" not in agent
    stream = d.team._activity["job"]
    # The draft is the last event. Only then can the clock move.
    until(lambda: any(event["kind"] == "output" for event in stream.events))
    with stream.changes.condition:
        stream.last["job"] -= agents.SILENCE_CHECK_S
    until(lambda: "checked_at" in call(d, "list", compact=True)["agents"][0].get("silence_check", {}))
    for page in (call(d, "wait", timeout=0), call(d, "list", name="job")):
        agent = page["agents"][0]
        assert agent["status"] == "running" and agent["silent_s"] >= agents.SILENCE_CHECK_S
        assert agent["silence_check"]["status"] == ("unknown" if remote == "lost" else remote)
    # The state at the service alone does not tell the caller what to do.
    assert ("worker_wait" in agent["silence_check"].get("suggested_action", "")) is (remote == "completed")
    assert agent["silence_check"].get("error_code") == ("upstream_unavailable" if remote == "lost" else None)
    assert len(lookups) == 1 and len(asb.added) == submissions
    stream.add("job", "event", "usage")
    agent = call(d, "list")["agents"][0]
    assert agent["silent_s"] < 5 and "silence_check" not in agent


# --- one reset time ---


def test_a_refusal_without_a_clock_keeps_the_known_reset_time(dispatcher):
    d, _ = dispatcher
    home = d.team.root.parent.parent
    write_auth_json(home)
    now = time.time()

    def refuse(at, hint=None):
        error = DotWorkerLimitError("limit", codex_error_info=dot_limits.SERVICE_CODE)
        error.retry_observed, error.retry_hint, error.limit_source = at, hint, "ListTurns" if hint else "Attach"
        dot_limits.remember_worker(home, error, turn=str(at))

    target = datetime.fromtimestamp(now + 7200, UTC).replace(second=0, microsecond=0)
    refuse(now - 60, target.strftime("Try again at %H:%M"))
    refuse(now - 30)
    worker = call(d, "capabilities")["quota"]["limits"]["worker"]
    plane = dot_limits.snapshot(home)["planes"]["worker"]
    assert worker["reset_at"] == plane["reset_at"] == target.isoformat()
    assert worker["reset_source"] == "ListTurns" and worker["count"] == 2
    # The recheck still comes within an hour of the last wait.
    assert worker["retry_after_source"] == "bridge recheck" and worker["retry_after"] < worker["reset_at"]
    # A success ends the episode, and the old clock with it.
    dot_limits.remember_success(home, dot_limits.scope(home), observed=now - 20)
    refuse(now - 10)
    assert call(d, "capabilities")["quota"]["limits"]["worker"]["reset_at"] is None


# --- exported files (#82) ---


def test_export_writes_files_without_a_second_copy(clients, managed, tmp_path):
    d = clients()
    spawn(d, ["first"])
    wait_ready(d, ["job"])
    args = dict(name="job", export_artifacts=True, overwrite=True)
    reply = tool(d, "result", **args, dest="out")
    assert reply["structuredContent"]["written"] and [c["type"] for c in reply["content"]] == ["text"]
    assert (tmp_path / "out" / "first").read_bytes() == b"first"
    both = tool(d, "result", **args, dest="again", inline_artifacts=True)
    assert [c["type"] for c in both["content"]] == ["text", "resource"]


# --- log rows ---


def test_ledger_rows_name_the_version_the_refusal_and_the_thread(dispatcher):
    d, bundle = dispatcher
    d, _ = run(dispatcher, "answer")
    finish_batch(d, "job")
    tool(d, "result", name="job", turn=7)
    tool(d, "result", name="job", offset=99)
    ledger = d.team.root.parent / "analytics.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert {row["bridge_version"] for row in rows} == {__version__}
    refusals = [row for row in rows if row["status"] == "refused"]
    assert [row["refusal_reason"] for row in refusals] == ["agents._read_result", "agents._validate_page"]
    assert {row["error_code"] for row in refusals} == {"validation_error"}
    (done,) = [row for row in bundle.ledger.record_turn.call_args_list if row.kwargs["status"] == "completed"]
    ids = {k: done.kwargs[k] for k in ("thread_id", "turn_id")}
    assert ids["turn_id"] == bundle.asb.added[-1]["turn"]
    row = AnalyticsLedger(d.team.root.parent.parent).record_turn(profile="p", plane="agent", status="completed", **ids)
    for key, value in ids.items():
        assert re.fullmatch("[0-9a-f]{16}", row[key]) and row[key] == hash_id(value) == hash_id(row[key])
