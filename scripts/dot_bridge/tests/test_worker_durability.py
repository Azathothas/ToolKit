# SPDX-License-Identifier: 0BSD
"""Worker turns keep their answers, producer delays and cleanup when something beside them fails."""

import json
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import DEFAULT, Mock

import pytest
import test_bridge_qa as bridge_qa
from filelock import FileLock, Timeout
from test_acquisition_diagnostics import workers as workers
from test_agent_tools import call as agent_call
from test_agent_tools import client as agent_client
from test_cloud_review import client as managed_client
from test_ephemeral_history import wire_client as wire_client
from test_fix_f import server, tool, wait_ready
from test_worker_plane import fakes as fakes
from test_zero_setup import managed as managed

from dot_bridge import agents, asb, delegate, dot_limits, sessions
from dot_bridge.container_lock import ContainerLock
from dot_bridge.errors import AsbRpcError, BridgeError, CloudEnvBusyError, ThreadNotFoundError
from dot_bridge.fileio import read_shared
from dot_bridge.worker_plane import DotWorkerLimitError

clients = bridge_qa.clients
managed_client = managed_client


def ready(server, name, tries=5):
    for _ in range(tries):
        page = agent_call(server, "wait", names=[name], timeout=2)["structuredContent"]
        if page.get("ready"):
            return page["ready"][0]
    raise AssertionError(page)


# --- credit workers with file access use verifiable history ---


@pytest.mark.parametrize("workspace", ["read", "write"])
@pytest.mark.parametrize("ephemeral", [None, False, True])
def test_workspace_worker_history(clients, wire_client, tmp_path, workspace, ephemeral):
    client, _ = wire_client
    bundle = Mock(asb=client)
    bundle.sessions.model_resolver = clients.delegates.model_resolver
    work = tmp_path / "work"
    work.mkdir()
    server = agent_client(clients.backend.auth.codex_home, "test", bundle)
    server.team.allow_write = True
    options = {} if ephemeral is None else {"ephemeral": ephemeral}
    try:
        spawned = agent_call(
            server, "spawn", name="unit", prompt="work", workspace=workspace, workspace_root=str(work), **options
        )
        assert not spawned["isError"], spawned
        page = ready(server, "unit")
        if ephemeral:
            # An explicit choice keeps failing closed. The answer is never accepted without history.
            assert page["error_code"] == "stream_lost" and not page.get("text")
        else:
            assert page["status"] == "completed", page
        assert client.prewarm.call_args.kwargs["ephemeral"] is bool(ephemeral)
        client.archive_thread.assert_not_called()
        assert not agent_call(server, "close", name="unit", discard_unread=True)["isError"]
    finally:
        server.close()
    client.add_user_message.assert_called_once()
    client.archive_thread.assert_called_once_with("worker")


def test_stream_lost_text_fits_every_route(clients, wire_client):
    client, _ = wire_client
    client.list_items = Mock(side_effect=PermissionError())
    images = SimpleNamespace(history_verified=False, incomplete=True, pending=False, history=True)
    with pytest.raises(BridgeError) as failure:
        asb._verified_history(client, "worker", "turn", images)
    # Dot workers raise this text too, and they refuse ephemeral=false.
    assert failure.value.code == "stream_lost" and "ephemeral" not in str(failure.value)
    result = clients.delegates.delegate("work", mode="subagent", ephemeral=True)
    assert result["error_code"] == "stream_lost"
    assert "Do not submit it again" in result["error"] and "Omit ephemeral" in result["error"]


# --- a finished delegation outlives a failed receipt ---


def until(check, seconds=5):
    end = time.monotonic() + seconds
    while not (value := check()) and time.monotonic() < end:
        time.sleep(0.02)
    assert value
    return value


@pytest.fixture
def durable(clients, tmp_path, monkeypatch):
    """A manager whose results root fails chosen writes. `stage` names the write by what it records."""
    manager = clients.delegates
    manager.results_root = tmp_path / "results"
    monkeypatch.setattr(delegate, "SETTLE_RETRY_S", (0.05, 0.05, 0.05), raising=False)
    real, failing = sessions._atomic_write_json, {}

    def write(path, payload):
        result = payload.get("result", {})
        stage = (
            "final"
            if result.get("finished_at")
            else "claim"
            if result.get("remote_archive") == "unconfirmed"
            else "thread"
            if result.get("thread_id")
            else "start"
        )
        if failing.get(stage, 0) > 0:
            failing[stage] -= 1
            raise PermissionError("sharing violation")
        return real(path, payload)

    monkeypatch.setattr(sessions, "_atomic_write_json", write)
    return manager, failing


@pytest.mark.parametrize("stage", ["thread", "claim", "final"])
def test_receipt_write_failure_keeps_answer(wire_client, durable, stage):
    client, _ = wire_client
    manager, failing = durable
    failing[stage] = 1
    started = manager.delegate("work", mode="subagent", wait=False)
    final = manager.status(started["id"], wait=True, timeout=5)
    assert (final["status"], final.get("text"), final["remote_archive"]) == ("completed", "answer", "confirmed")
    saved = until(lambda: manager._saved(started["id"]) if manager._saved(started["id"])["finished_at"] else None)
    assert saved["text"] == "answer" and not saved.get("error")
    client.add_user_message.assert_called_once()
    client.archive_thread.assert_called_once_with("worker")


def test_failed_archive_is_retried(wire_client, durable):
    client, _ = wire_client
    manager, _ = durable
    client.archive_thread.side_effect = [OSError("lost"), OSError("lost"), None]
    started = manager.delegate("work", mode="subagent", wait=False)
    final = manager.status(started["id"], wait=True, timeout=5)
    assert (final["status"], final["text"]) == ("completed", "answer")
    until(lambda: manager.status(started["id"])["remote_archive"] == "confirmed")
    until(lambda: manager._saved(started["id"])["remote_archive"] == "confirmed")
    assert "cleanup_retry_at" not in manager.status(started["id"])
    assert client.archive_thread.call_count == 3
    client.add_user_message.assert_called_once()


def test_archive_retries_end(wire_client, durable):
    client, _ = wire_client
    manager, _ = durable
    client.archive_thread.side_effect = OSError("lost")
    result = manager.delegate("work", mode="subagent")
    assert result["text"] == "answer" and result["remote_archive"] == "unconfirmed" and result["cleanup_retry_at"]
    until(lambda: client.archive_thread.call_count == 4)
    time.sleep(0.2)
    assert client.archive_thread.call_count == 4
    assert "cleanup_retry_at" not in manager.status(result["id"])


def exited(manager, delegation_id, **changes):
    """Rewrite a saved delegation as one whose owner process is gone."""
    path = manager.results_root / (delegation_id + ".json")
    data = json.loads(path.read_text(encoding="utf8"))
    data["owner_pid"] = 0
    data["result"].update(changes)
    path.write_text(json.dumps(data), encoding="utf8")
    return path


def unarchived(manager, client):
    """A finished delegation whose archive request keeps failing."""
    client.archive_thread.side_effect = OSError("lost")
    started = manager.delegate("work", mode="subagent", wait=False)
    result = manager.status(started["id"], wait=True, timeout=5)
    assert (result["text"], result["remote_archive"]) == ("answer", "unconfirmed")
    return result


def another_manager(manager):
    """What a later process builds on the same results root."""
    later = delegate.DelegationManager(manager.backend, manager.asb, allow_codex_credits=True)
    later.results_root = manager.results_root
    return later


def test_pending_archive_of_an_exited_owner_is_retried(wire_client, durable, monkeypatch):
    client, _ = wire_client
    manager, _ = durable
    monkeypatch.setattr(delegate, "SETTLE_RETRY_S", ())
    result = unarchived(manager, client)
    path = exited(manager, result["id"])
    monkeypatch.setattr(delegate, "SETTLE_RETRY_S", (0.05, 0.05, 0.05))
    client.archive_thread.reset_mock(side_effect=True)
    client.archive_thread.side_effect = [OSError("lost"), None]
    another_manager(manager)
    # Nobody asks for this delegation. Its archive settles by itself.
    saved = until(lambda: (r := json.loads(read_shared(path))["result"])["remote_archive"] == "confirmed" and r)
    assert saved["text"] == "answer" and "cleanup_retry_at" not in saved
    assert client.archive_thread.call_count == 2
    client.add_user_message.assert_called_once()


def test_pending_archive_of_an_exited_owner_is_spaced_and_ends(wire_client, durable, monkeypatch):
    client, _ = wire_client
    manager, _ = durable
    monkeypatch.setattr(delegate, "SETTLE_RETRY_S", ())
    result = unarchived(manager, client)
    client.archive_thread.reset_mock()
    monkeypatch.setattr(delegate, "SETTLE_RETRY_S", (3600, 3600))
    exited(manager, result["id"])
    later = another_manager(manager)
    first = until(lambda: (page := later.status(result["id"])).get("cleanup_retry_at") and page)
    assert later.status(result["id"]) == first and first["text"] == "answer"
    until(lambda: client.archive_thread.call_count == 1)
    # An old record gets its attempts, then a final state instead of endless retries.
    old = {"finished_at": "2020-01-01T00:00:00+00:00", "cleanup_retry_at": "2020-01-01T00:00:00+00:00"}
    exited(manager, result["id"], **old)
    ended = later.status(result["id"])
    assert ended["remote_archive"] == "unconfirmed" and ended["cleanup_final"] and "cleanup_retry_at" not in ended
    assert later.status(result["id"]) == ended and client.archive_thread.call_count == 2


@pytest.mark.parametrize("verb", ["list", "status"])
def test_a_short_command_never_leaves_an_archive_request_behind(clients, wire_client, durable, monkeypatch, verb):
    """Its exit would cut a request of a background thread. `status` sends the due request itself."""
    from dot_bridge import cli

    client, _ = wire_client
    manager, _ = durable
    monkeypatch.setattr(delegate, "SETTLE_RETRY_S", ())
    result = unarchived(manager, client)
    monkeypatch.setattr(delegate, "SETTLE_RETRY_S", (3600,))
    home = clients.backend.auth.codex_home
    root = home / ".dot_bridge" / "delegations"
    root.mkdir(parents=True)
    root.joinpath(result["id"] + ".json").write_bytes(exited(manager, result["id"]).read_bytes())
    threads = []
    client.archive_thread.reset_mock(side_effect=True)
    client.archive_thread.side_effect = lambda *_: threads.append(threading.current_thread())
    monkeypatch.setattr(cli, "AsbClient", lambda *_, **__: client)
    monkeypatch.setattr(cli, "DotsBackendClient", lambda *_, **__: clients.backend)
    args = ["list"] if verb == "list" else ["status", result["id"]]
    before = threading.enumerate()
    assert cli.main(["--codex-home", str(home), "delegate", *args]) == 0
    assert "dot-bridge-archive-retry" not in [t.name for t in threading.enumerate() if t not in before]
    assert threads == ([] if verb == "list" else [threading.current_thread()])


def test_archive_of_a_live_owner_is_left_to_it(wire_client, durable, monkeypatch):
    client, _ = wire_client
    manager, _ = durable
    monkeypatch.setattr(delegate, "SETTLE_RETRY_S", (3600,))
    result = unarchived(manager, client)
    later = another_manager(manager)
    assert later.status(result["id"])["remote_archive"] == "unconfirmed"
    client.archive_thread.assert_called_once()


def test_a_missing_thread_counts_as_archived(wire_client, durable):
    client, _ = wire_client
    manager, _ = durable
    client.archive_thread.side_effect = ThreadNotFoundError("gone")
    assert manager.delegate("work", mode="subagent")["remote_archive"] == "confirmed"
    client.archive_thread.assert_called_once()


def test_uncertain_delegation_never_advises_a_repeat(clients, wire_client):
    client, _ = wire_client
    client.add_user_message.side_effect = AsbRpcError("reset", status_code=503)
    client.list_turns = Mock(side_effect=AsbRpcError("reset", status_code=503))
    result = clients.delegates.delegate("work", mode="subagent")
    assert result["status"] == "failed" and result["error_code"] == "asb_rpc_error"
    assert "Do not submit it again" in result["error"] and "Retry" not in result["error"]


# --- a busy registry never costs a running turn its answer ---


def refuse_registry(team, admitted, *functions):
    """Time out the registry lock for these callers once `admitted` holds."""
    reload, hits = team._reload, []

    def read(path, generation):
        caller = sys._getframe(1).f_code.co_name
        if caller in functions and admitted():
            hits.append(caller)
            raise Timeout("team.lock")
        return reload(path, generation)

    team._reload = read
    return hits


def test_registry_contention_keeps_direct_answer(workers):
    d, upstream, _ = workers
    hits = refuse_registry(d.team, lambda: upstream.added, "progress")
    tool(d, "spawn", name="helper", prompt="test")
    page = wait_ready(d, ["helper"])[0]
    assert hits and page["status"] == "completed" and "echo:" in page["text"]
    assert len(upstream.added) == 1


@pytest.mark.parametrize("batch", [False, True])
def test_registry_contention_keeps_managed_answer(managed_client, managed, batch):
    d = managed_client
    # The write that binds a new worker stays strict, so contend only while each member's turn is admitted.
    hits = refuse_registry(
        d.team,
        lambda: 0 < len(managed.asb.forks) == len(managed.asb.added),
        *("progress", "_show_phase", "_post_provision", "_tailnet_join"),
    )
    work = {"assignments": [{"name": n, "prompt": n} for n in ("left", "right")]} if batch else {"prompt": "x"}
    files = {} if batch else {"files": [{"path": "one", "content": "one"}]}
    tool(d, "spawn", name="ci", environment="managed", **work, **files)
    until(lambda: not d.team.jobs, 20)
    turn = d.team._load(d.team._path("ci"))["turns"][0]
    assert hits and turn["status"] == "completed", turn
    assert len(managed.asb.added) == (2 if batch else 1)


def test_registry_contention_fails_only_the_next_member(managed_client, managed):
    d = managed_client
    hits = refuse_registry(d.team, lambda: len(managed.asb.added) == 1, "publish")
    tool(
        d, "spawn", name="ci", environment="managed", assignments=[{"name": n, "prompt": n} for n in ("left", "right")]
    )
    until(lambda: not d.team.jobs, 20)
    turn = d.team._load(d.team._path("ci"))["turns"][0]
    confirmed = turn["settings"]["confirmed"]
    assert hits and turn["status"] == "partial_failure", turn
    assert confirmed["left"]["status"] == "completed" and turn["parts"]["left"]
    assert confirmed["right"]["error_code"] == "registry_unavailable"
    assert confirmed["right"]["diagnostics"]["submission"] == "rejected"


def finished_turn(d, name="ci"):
    until(lambda: not d.team.jobs, 20)
    return d.team._load(d.team._path(name))["turns"][0]


def test_registry_contention_keeps_the_answer_of_a_retried_start(managed_client, managed, monkeypatch):
    d = managed_client
    monkeypatch.setattr(ContainerLock, "note_refused", lambda self, retry_after=None: 0)
    send = managed.asb.add_user_message
    refused = CloudEnvBusyError("session limit reached", status_code=429, retry_after=0.01)
    managed.asb.add_user_message = Mock(side_effect=[refused, DEFAULT], wraps=send)
    refuse_registry(d.team, lambda: managed.asb.added, "_run_managed")
    tool(d, "spawn", name="ci", environment="managed", prompt="x")
    turn = finished_turn(d)
    assert (turn["status"], bool(turn["text"]), len(managed.asb.added)) == ("completed", True, 1), turn
    # The container of the accepted attempt is still held for a follow-up.
    assert not d.team._load(d.team._path("ci")).get("released")


@pytest.mark.parametrize("step", ["cooldown", "tailnet"])
def test_a_busy_file_after_the_turn_keeps_the_answer(managed_client, managed, monkeypatch, step):
    from dot_bridge import tailnet_worker

    d = managed_client
    hits = []

    def busy(*args, **kwargs):
        hits.append(step)
        raise Timeout("busy.lock")

    run, managed_run = d.team._run_dots, d.team._run_managed

    def active(*args):
        outcome = run(*args)
        outcome[1]["confirmed"]["ci"]["environment_activity"] = 1
        return outcome

    def on_tailnet(bundle, row, *args):
        return managed_run(bundle, dict(row, tailnet=True), *args)

    if step == "cooldown":
        monkeypatch.setattr(d.team, "_run_dots", active)
        monkeypatch.setattr(ContainerLock, "note_provisioned", busy)
    else:
        monkeypatch.setattr(d.team, "_run_managed", on_tailnet)
        monkeypatch.setattr(tailnet_worker, "join_agent_worker", busy)
    tool(d, "spawn", name="ci", environment="managed", prompt="x")
    turn = finished_turn(d)
    assert hits and (turn["status"], bool(turn["text"])) == ("completed", True), turn
    if step == "tailnet":
        assert turn["tailnet"] == {"status": "failed", "error_code": "Timeout"}


def test_registry_contention_keeps_a_held_workspace(managed_client, managed, monkeypatch):
    d = managed_client
    execute = managed.asb._exec

    def missing(fs, argv, req):
        return {"exitCode": 44, "stdout": ""} if argv[0] == "/usr/bin/python3" else execute(fs, argv, req)

    monkeypatch.setattr(managed.asb, "_exec", missing)
    hits = refuse_registry(d.team, lambda: managed.asb.added, "_run_managed")
    tasks = [{"name": n, "prompt": n} for n in ("left", "right")]
    tool(d, "spawn", name="ci", environment="managed", allow_writes=True, outputs=["x"], assignments=tasks)
    turn = finished_turn(d)
    assert hits and turn["parts"]["left"] and len(managed.asb.added) == 1, turn
    # The write is repeated with the final commit, so a retry still finds the workspace.
    assert d.team._load(d.team._path("ci"))["held_workspace"]["name"] == "left"


def test_an_unsaved_member_answer_survives_a_later_abort(managed_client, managed, monkeypatch):
    from dot_bridge import cloud_worker_env

    d = managed_client
    prepare, calls = cloud_worker_env.prepare, []

    def broken(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise BridgeError("broken setup", code="cloud_env_config_error")
        return prepare(*args, **kwargs)

    monkeypatch.setattr(cloud_worker_env, "prepare", broken)
    # Only the early publication of the first answer fails.
    hits = refuse_registry(d.team, lambda: len(managed.asb.added) == 1 and not hits, "publish")
    tasks = [{"name": n, "prompt": n} for n in ("left", "right")]
    tool(d, "spawn", name="ci", environment="managed", assignments=tasks)
    turn = finished_turn(d)
    assert hits == ["publish"] and turn["parts"]["left"], turn
    assert turn["settings"]["confirmed"]["left"]["status"] == "completed"
    assert not turn["parts"]["right"]


def test_an_unreadable_record_keeps_the_answer(workers):
    d, upstream, _ = workers
    reload, hits = d.team._reload, []

    def read(path, generation):
        if upstream.added and sys._getframe(1).f_code.co_name == "progress":
            hits.append(1)
            raise BridgeError("Unreadable worker record.", code="invalid_registry") from PermissionError("shared")
        return reload(path, generation)

    d.team._reload = read
    tool(d, "spawn", name="helper", prompt="test")
    page = wait_ready(d, ["helper"])[0]
    assert hits and page["status"] == "completed" and "echo:" in page["text"]


def test_registry_contention_keeps_credit_answer(clients, wire_client):
    client, _ = wire_client
    bundle = Mock(asb=client)
    bundle.sessions.model_resolver = clients.delegates.model_resolver
    server = agent_client(clients.backend.auth.codex_home, "test", bundle)
    try:
        hits = refuse_registry(server.team, lambda: True, "mark_turn")
        agent_call(server, "spawn", name="unit", prompt="work")
        page = ready(server, "unit")
        assert hits and page["status"] == "completed" and page["text"] == "answer"
    finally:
        server.close()


# --- a turn refused before any fork leaves nothing to archive ---


@pytest.fixture
def limited(monkeypatch):
    """Switch the local usage limit check on and off."""
    state = {"on": True}

    def admit(home, **kwargs):
        if state["on"]:
            exc = DotWorkerLimitError("Dot worker limit reached.", retry_after=600, method="Attach")
            exc.before_dispatch = True
            raise exc

    monkeypatch.setattr(dot_limits, "admit", admit)
    return state


def assert_never_sent(page):
    assert page["error_code"] == "dot_worker_limit", page
    assert page["remote_archive"] == "not_needed" and page["submission"] == "rejected"
    assert page["remote_thread_created"] is False and page["remote_turn_created"] is False
    assert page["retryable"] is False


@pytest.mark.parametrize("batch", [False, True])
def test_limit_refusal_needs_no_archive(workers, limited, batch):
    d, upstream, _ = workers
    names = ["left", "right"] if batch else ["helper"]
    work = {"assignments": [{"name": n, "prompt": n} for n in names]} if batch else {"prompt": "x"}
    work.update(name="team" if batch else "helper", request_key="once")
    # The refusal comes before a worker exists: nothing is left to read or close, and the name and the key stay free.
    refused = tool(d, "spawn", **work)
    assert refused["isError"] and refused["structuredContent"]["code"] == "dot_worker_limit"
    assert not tool(d, "list")["structuredContent"]["agents"] and not upstream.forks
    limited["on"] = False
    assert not tool(d, "spawn", **work)["isError"]
    assert {page["status"] for page in wait_ready(d, names, n=len(names))} == {"completed"}


def test_limit_refusal_of_a_follow_up_keeps_history(workers, limited):
    d, upstream, _ = workers
    limited["on"] = False
    tool(d, "spawn", name="helper", prompt="first")
    assert wait_ready(d, ["helper"])[0]["status"] == "completed"
    limited["on"] = True
    refused = tool(d, "send", name="helper", message="second", request_key="again")
    assert refused["isError"] and refused["structuredContent"]["code"] == "dot_worker_limit"
    assert "echo:" in tool(d, "result", name="helper", turn=1)["structuredContent"]["text"]
    limited["on"] = False
    assert not tool(d, "send", name="helper", message="second", request_key="again")["isError"]
    page = wait_ready(d, ["helper"])[0]
    assert (page["status"], page["turn"]) == ("completed", 2)
    closed = tool(d, "close", name="helper")["structuredContent"]
    assert (closed["status"], closed["remote_archive"]) == ("closed", "confirmed")
    assert len(upstream.forks) == len(upstream.archived) == 1


def test_limit_refusal_gives_the_container_slot_back(managed_client, managed, limited):
    d = managed_client
    tool(d, "spawn", name="ci", environment="managed", prompt="x")
    assert_never_sent(wait_ready(d, ["ci"])[0])
    until(lambda: not d.team.jobs)
    assert d.team._container_lock().holder() is None and not managed.asb.forks
    closed = tool(d, "close", name="ci")["structuredContent"]
    assert (closed["status"], closed["remote_archive"]) == ("closed", "not_needed")


def test_limit_refusal_keeps_a_running_container(managed_client, managed, limited):
    d = managed_client
    limited["on"] = False
    tool(d, "spawn", name="ci", environment="managed", prompt="x")
    assert wait_ready(d, ["ci"])[0]["status"] == "completed"
    limited["on"] = True
    tool(d, "send", name="ci", message="second")
    assert_never_sent(wait_ready(d, ["ci"])[0])
    limited["on"] = False
    tool(d, "send", name="ci", message="third")
    assert wait_ready(d, ["ci"])[0]["status"] == "completed"
    assert len(managed.asb.forks) == 1 and not managed.asb.archived


# --- uncertain forks have a bounded life and a visible age ---


@pytest.fixture
def lost_fork(fakes, monkeypatch):
    """One uncertain fork with one candidate that nothing can prove to be ours."""
    pool, upstream, _ = fakes
    began = pool.clock()
    ref = pool.forks.open("source", began, began)
    upstream.asb_threads = [{"id": "candidate", "createdAt": began, "forkedFromId": "source"}]
    upstream.meta["candidate"] = {"createdAt": began, "forkedFromId": "source"}
    monkeypatch.setattr(pool, "_peer_forks", lambda: set())

    def at(hours):
        monkeypatch.setattr(pool, "clock", lambda: began + hours * 3600)
        pool.forks.clock = pool.clock
        return pool.janitor_pass()

    return pool, upstream, ref, at


def test_uncertain_fork_checks_end(lost_fork):
    pool, upstream, ref, at = lost_fork
    at(1)
    first = pool.forks.entry(ref)
    assert (first["state"], first["reason"]) == ("ambiguous", "unverified_ownership")
    at(23)
    again = pool.forks.entry(ref)
    assert again["checks"] == 2 and again["settled_at"] == first["settled_at"]
    calls = len(upstream.asb_list_threads_calls)
    at(25)
    at(26)
    assert pool.forks.entry(ref)["checks"] == 2 and len(upstream.asb_list_threads_calls) == calls
    # The verdict stays readable for the retention time, then the entry goes.
    at(24 * 8 + 2)
    pool.forks.note_made("other")
    assert pool.forks.entry(ref) is None
    assert not upstream.archived


def test_fork_check_that_always_fails_ends(lost_fork, monkeypatch):
    pool, upstream, ref, at = lost_fork
    monkeypatch.setattr(pool, "_peer_forks", Mock(side_effect=BridgeError("no inventory")))
    at(1)
    assert pool.forks.entry(ref)["state"] == "open"
    at(25)
    assert pool.forks.entry(ref)["state"] == "ambiguous" and pool.forks.entry(ref)["reason"] == "lookup_expired"
    assert not pool.forks.unsettled() and not upstream.archived


def test_uncertain_fork_age_is_visible(fakes):
    from dot_bridge.dots_workers import fork_doubts

    pool, _, _ = fakes
    now = time.time()
    ref = pool.forks.open("source", now - 120, now - 100)
    pool.forks.record(ref, [], state="ambiguous", reason="unverified_ownership")
    row = {"helpers": ["w"], "turns": [{"turn": 1, "diagnostics": {"uncertain_forks": [ref]}}]}
    assert 119 <= fork_doubts(pool.root, row)["unarchived_fork_age_s"] <= 130
    pool.forks.defer([ref], "owner", "w", "generation")
    assert 119 <= pool.forks.cleanup_view("owner")[0]["age_s"] <= 131


# --- an open worker stays available for worker_send ---


@pytest.mark.parametrize("restart", [False, True])
def test_idle_open_worker_keeps_its_history(workers, monkeypatch, restart):
    d, upstream, _ = workers
    tool(d, "spawn", name="helper", prompt="first")
    assert wait_ready(d, ["helper"])[0]["status"] == "completed"
    pool = d.team._pool
    clock, monotonic = pool.clock, pool.monotonic

    def pass_after(hours):
        monkeypatch.setattr(pool, "clock", lambda: clock() + hours * 3600)
        monkeypatch.setattr(pool, "monotonic", lambda: monotonic() + hours * 3600)
        return pool.janitor_pass()

    if restart:
        # An owner exit leaves the row without an owner. The record can still be adopted.
        for session in list(pool._sessions.values()):
            pool._record(session, status="idle", detach=True)
        pool._sessions.clear()
    pass_after(2)
    assert not upstream.archived
    tool(d, "send", name="helper", message="second")
    page = wait_ready(d, ["helper"])[0]
    assert page["status"] == "completed", page
    assert [a["thread"] for a in upstream.added] == ["fork-1", "fork-1"]
    pass_after(30)
    assert upstream.archived == ["fork-1"]


def test_closed_and_unreadable_records_do_not_keep_forks_for_good(workers, tmp_path, monkeypatch):
    from dot_bridge.dots_workers import open_worker_keys

    d, _, _ = workers
    tool(d, "spawn", name="helper", prompt="first")
    wait_ready(d, ["helper"])
    assert len(open_worker_keys(d.team.root)) == 1
    with d.team.lock:
        row = d.team._load(d.team._path("helper"))
        d.team._save(dict(row, closing=True))
    assert open_worker_keys(d.team.root) == set()
    (d.team.root / "broken.json").write_text("{", encoding="utf-8")
    assert open_worker_keys(d.team.root) is None


# --- pending cleanup finishes or ends by itself ---


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(agents, "CLEANUP_RETRY_S", (0.05, 0.05), raising=False)


def tombstone(d, name):
    path = d.team._tomb_path(name)
    return json.loads(read_shared(path)) if path.exists() else None


def stuck_container(d, managed, name="ci", **close):
    """Close a finished container worker while the platform still reports its container as running."""
    tool(d, "spawn", name=name, environment="managed", prompt="x")
    assert wait_ready(d, [name])[0]["status"] == "completed"
    archive = managed.asb.archive_thread

    def keep_running(tid):
        archive(tid)
        managed.asb.stopped.clear()

    managed.asb.archive_thread = keep_running
    pending = tool(d, "close", name=name, **close)["structuredContent"]
    assert (pending["status"], pending["container"]) == ("cleanup_pending", "still_running")
    return next(iter(managed.asb.container_of.values()))


def close_when_free(d, name="ci"):
    """The idle watcher can release the same slot at this moment. Then a close answers "busy", and a client asks again."""
    end = time.monotonic() + 60
    while "busy" in ((page := tool(d, "close", name=name)["structuredContent"]).get("code"), page.get("error_code")):
        assert time.monotonic() < end, page
        time.sleep(0.05)
    return page


def test_pending_container_stop_finishes(managed_client, managed, quick):
    d = managed_client
    container = stuck_container(d, managed)
    listed = tool(d, "list")["structuredContent"]["agents"]
    assert listed[0]["status"] == "cleanup_pending" and listed[0]["cleanup_age_s"] >= 0
    managed.asb.stopped.add(container)
    mark = until(lambda: tombstone(d, "ci"))
    assert (mark["remote_archive"], mark["container"]) == ("confirmed", "stopped")
    assert len(managed.asb.archived) == 1
    assert d.team._container_lock().holder() is None
    assert tool(d, "close", name="ci")["structuredContent"]["status"] == "closed"


def test_pending_cleanup_of_an_exited_owner_finishes(managed_client, managed, quick, tmp_path, monkeypatch):
    first = managed_client
    monkeypatch.setattr(first.team, "_start_cleaner", lambda: None, raising=False)
    container = stuck_container(first, managed)
    first.close()
    second = server(tmp_path, managed, result_root=tmp_path)
    try:
        assert tool(second, "list")["structuredContent"]["agents"][0]["status"] == "cleanup_pending"
        managed.asb.stopped.add(container)
        assert until(lambda: tombstone(second, "ci"))["container"] == "stopped"
    finally:
        second.close()


def test_cleanup_leaves_a_record_that_another_session_adopts(managed_client, managed, quick, tmp_path, monkeypatch):
    first = managed_client
    monkeypatch.setattr(agents.AgentTeam, "_start_cleaner", lambda self: None)
    stuck_container(first, managed)
    first.close()
    second = server(tmp_path, managed, result_root=tmp_path)
    try:
        team, retried = second.team, []
        monkeypatch.setattr(team, "_retry_cleanup", lambda row, last: retried.append(row["name"]))
        path = team._path("ci")
        path.write_text(json.dumps(json.loads(path.read_text(encoding="utf8")) | {"adopting": "b" * 32}), "utf8")

        def due():
            team._cleanup_retries = {row["id"]: (0, 0) for row in team._rows()}
            team._reconcile_cleanup()

        with FileLock(str(team.root / ("b" * 32 + ".owner"))):
            due()
            assert not retried
        due()
        assert retried == ["ci"]
    finally:
        second.close()


def test_a_changed_record_keeps_the_outcome_of_the_archive(managed_client, managed, monkeypatch):
    d = managed_client
    tool(d, "spawn", name="ci", environment="managed", prompt="x")
    assert wait_ready(d, ["ci"])[0]["status"] == "completed"
    pool = d.team._pool
    [session] = pool._sessions.values()
    archive = pool._archive_quietly

    def crossed(thread_id):
        outcome = archive(thread_id)
        pool.registry.update(session.key_hash, lambda row: dict(row, archive_claim="another"))
        return outcome

    monkeypatch.setattr(pool, "_archive_quietly", crossed)
    assert pool._retire(session) == ("confirmed", "unverified")


def test_a_record_that_the_janitor_removed_keeps_the_container_state(managed_client, managed):
    d = managed_client
    tool(d, "spawn", name="ci", environment="managed", prompt="x")
    assert wait_ready(d, ["ci"])[0]["status"] == "completed"
    pool = d.team._pool
    [session] = pool._sessions.values()
    row = pool._row(session.key_hash)
    assert row["compute_owner"] and not row.get("compute_released")
    pool.registry.update(session.key_hash, lambda _: None)
    assert pool._finish_reservation(session.key_hash, row, "stopped") == "stopped"


def test_failed_archive_of_a_credit_worker_finishes(clients, wire_client, quick):
    client, _ = wire_client
    bundle = Mock(asb=client)
    bundle.sessions.model_resolver = clients.delegates.model_resolver
    server = agent_client(clients.backend.auth.codex_home, "test", bundle)
    try:
        agent_call(server, "spawn", name="unit", prompt="work")
        assert ready(server, "unit")["status"] == "completed"
        lost = AsbRpcError("unavailable", status_code=503)
        client.archive_thread.side_effect = [lost, lost, None]
        assert agent_call(server, "close", name="unit")["isError"]
        assert until(lambda: tombstone(server, "unit"))["remote_archive"] == "confirmed"
        assert client.archive_thread.call_count == 3
    finally:
        server.close()


def test_stop_verified_by_the_janitor_frees_the_name(managed_client, managed, monkeypatch):
    d = managed_client
    # This case exercises explicit close after pool GC. Drive the team cleaner separately.
    monkeypatch.setattr(d.team, "_start_cleaner", lambda: None)
    # The idle watcher releases the same slot, and a close during that release answers "busy".
    monkeypatch.setattr(d.team, "_keep_slot", lambda row: None)
    stuck_container(d, managed)
    pool = d.team._pool
    managed.asb.stopped.update(managed.asb.container_of.values())
    pool.gc(older_than_s=0, managed_older_than_s=0)
    assert not pool.list_registry()
    closed = tool(d, "close", name="ci")["structuredContent"]
    assert (closed["status"], closed["container"]) == ("closed", "stopped")
    assert not d.team._path("ci").exists()


def test_close_reports_the_stop_when_cleanup_finishes_during_admission(managed_client, managed, monkeypatch):
    d = managed_client
    team = d.team
    monkeypatch.setattr(team, "_start_cleaner", lambda: None)
    # The idle watcher can independently retry the same release before the scheduled cleanup.
    monkeypatch.setattr(team, "_keep_slot", lambda row: None)
    stuck_container(d, managed)
    managed.asb.stopped.update(managed.asb.container_of.values())
    team._pool.gc(older_than_s=0, managed_older_than_s=0)
    row = team._load(team._path("ci"))
    assert row["status"] == "cleanup_pending" and not team._pool.list_registry()
    # Complete the scheduled cleanup after close samples the row and releases the registry lock.
    release = team.lock.release
    closer = threading.current_thread()
    finished = []

    def after_unlock(*args, **kwargs):
        release(*args, **kwargs)
        if threading.current_thread() is closer and not finished and not team.lock.is_locked:
            finished.append(row["id"])
            team._retry_cleanup(row, last=False)
            assert team.close_receipts["ci"]["generation_id"] == row["id"]

    monkeypatch.setattr(team.lock, "release", after_unlock)
    closed = tool(d, "close", name="ci")["structuredContent"]
    assert finished == [row["id"]]
    assert "status" in closed, closed
    assert (closed["status"], closed["container"], closed["generation_id"]) == ("closed", "stopped", row["id"]), closed


@pytest.mark.parametrize("slot_taken", [False, True])
def test_a_later_look_after_the_janitor_still_ends_the_worker(managed_client, managed, monkeypatch, slot_taken):
    """The next look of the worker found no record of the pool. It took this for "nothing to do", wrote that over its own
    proof of the archive, and the name and the slot stayed taken for a day."""
    from dot_bridge.dots_workers import release_dot_workers

    d = managed_client
    monkeypatch.setattr(d.team, "_start_cleaner", lambda: None)
    stuck_container(d, managed)
    row = json.loads(d.team._path("ci").read_text(encoding="utf8"))
    assert row["released"] == {"remote_archive": "confirmed", "container": "still_running"}
    pool = d.team._pool
    managed.asb.stopped.update(managed.asb.container_of.values())
    pool.gc(older_than_s=0, managed_older_than_s=0)
    assert not pool.list_registry()
    if slot_taken:  # Then the pool says so, and that is no proof of a stop.
        held = {"remote_archive": "pending", "reservation": "held", "reason": "reserved"}
        monkeypatch.setattr(pool, "_unbound_archive", lambda khash: dict(held))
        seen = release_dot_workers(pool, row)
        assert seen == {"remote_archive": "pending", "reservation": "held"}
        return
    for _ in range(2):
        seen = release_dot_workers(pool, row)
        assert (seen["remote_archive"], seen["container"]) == ("confirmed", "stopped")
        row["released"] = seen
    closed = close_when_free(d)
    assert (closed.get("status"), closed.get("container")) == ("closed", "stopped"), closed
    assert d.team._container_lock().holder() is None


@pytest.mark.parametrize("stopped", [False, True])
def test_a_janitor_during_the_close_keeps_the_confirmed_archive(managed_client, managed, monkeypatch, stopped):
    from dot_bridge import worker_plane

    d = managed_client
    monkeypatch.setattr(d.team, "_start_cleaner", lambda: None)
    container = stuck_container(d, managed)
    pool, wait, seen = d.team._pool, worker_plane.wait_stopped, []

    def crossed(*args, **kwargs):
        # The janitor checks the same container while this close waits for it.
        if not seen:
            seen.append(1)
            if stopped:
                managed.asb.stopped.add(container)
            pool.gc(older_than_s=0, managed_older_than_s=0)
            if not stopped:
                return "stopping"
        return wait(*args, **kwargs)

    monkeypatch.setattr(worker_plane, "wait_stopped", crossed)
    first = close_when_free(d)
    assert seen and first.get("remote_archive") == "confirmed", first
    if stopped:
        assert not pool.list_registry()
    else:
        assert first["status"] == "cleanup_pending" and first["container"] in ("stopping", "still_running")
        managed.asb.stopped.add(container)
    final = tool(d, "close", name="ci")["structuredContent"]
    assert (final["status"], final["remote_archive"], final["container"]) == ("closed", "confirmed", "stopped")
    assert len(managed.asb.archived) == 1 and d.team._container_lock().holder() is None


def test_cleanup_without_proof_ends(managed_client, managed, quick):
    d = managed_client
    stuck_container(d, managed)
    path = d.team._path("ci")
    with d.team.lock:
        row = d.team._load(path)
        d.team._save(dict(row, cleanup_since=time.time() - 90000))
    mark = until(lambda: tombstone(d, "ci"))
    assert mark["fork_final"] and mark["container"] == "still_running" and "left remote work" in mark["fork_warning"]
    until(lambda: not path.exists())
    assert len(managed.asb.archived) == 1


@pytest.mark.parametrize("closing", [False, True])
def test_cleanup_never_ends_an_unread_answer(managed_client, managed, quick, closing):
    d = managed_client
    tool(d, "spawn", name="ci", environment="managed", prompt="x")
    until(lambda: not d.team.jobs, 20)
    path = d.team._path("ci")
    with d.team.lock:
        row = d.team._load(path)
        row.update(status="cleanup_pending", phase="retry archive", cleanup_since=time.time() - 90000)
        d.team._save(dict(row, **({"closing": True} if closing else {})))
    until(lambda: d.team._load(path)["status"] == "completed")
    page = tool(d, "result", name="ci")["structuredContent"]
    assert page["status"] == "completed" and page["text"]
    assert managed.asb.archived == ["fork-1"]


# --- the producer's delay and cause arrive unchanged ---


def offline(delay=17):
    return asb._unwrap_asb_error("fixture", 400, {"message": "environment_offline"}, retry_after=delay)


@pytest.mark.parametrize("where", ["resolve", "info"])
@pytest.mark.parametrize("delay, shown", [(17, 17), (None, 5)])
def test_env_status_keeps_producer_delay(workers, monkeypatch, where, delay, shown):
    from dot_bridge import mcp_stdio
    from dot_bridge.profiles import resolve_profile

    access = Mock()
    access.status.return_value = {"status": "connected", "phase": "running"}
    access.info.side_effect = offline(delay)
    broken = {"side_effect": offline(delay)} if where == "resolve" else {"return_value": access}
    monkeypatch.setattr(mcp_stdio, "_env_access", Mock(**broken))
    d = mcp_stdio.McpDispatcher(
        resolve_profile(codex_home=workers[0].team.root.parent.parent), tool_set="full", client_factory=Mock()
    )
    try:
        request = {"name": "env_status", "arguments": {"worker": "someworker"}}
        result = d.handle_message({"id": 1, "method": "tools/call", "params": request})["result"]
        status = result["structuredContent"]
        assert (status["status"], status["retry_after_s"]) == ("connecting", shown)
    finally:
        d.close()


def test_env_command_refusal_keeps_producer_delay(workers, monkeypatch):
    from dot_bridge import mcp_stdio
    from dot_bridge.profiles import resolve_profile

    access = Mock()
    monkeypatch.setattr(mcp_stdio, "_env_access", Mock(side_effect=offline()))
    d = mcp_stdio.McpDispatcher(
        resolve_profile(codex_home=workers[0].team.root.parent.parent), tool_set="full", client_factory=Mock()
    )
    try:
        request = {"name": "env_exec", "arguments": {"worker": "someworker", "argv": ["true"]}}
        reply = d.handle_message({"id": 1, "method": "tools/call", "params": request})
        error = reply["result"]["structuredContent"]
        assert error["code"] == "cloud_env_connecting", (error, access)
        assert error["retry_after_s"] == 17 and "5 seconds" not in error["error"]
    finally:
        d.close()


def test_container_status_keeps_producer_delay():
    from dot_bridge.worker_plane import WorkerSession

    session = SimpleNamespace(
        environment=SimpleNamespace(mode="managed"),
        pool=SimpleNamespace(asb=Mock(), _container_env_id=Mock(side_effect=None, return_value="env")),
        check_capacity=Mock(side_effect=offline(17)),
    )
    assert WorkerSession.container_status(session)["retry_after_s"] == 17
    session.check_capacity.side_effect = offline(None)
    assert WorkerSession.container_status(session)["retry_after_s"] == 5


@pytest.mark.parametrize("environment", ["none", "managed"])
def test_a_rate_limit_shows_its_delay_in_seconds(managed_client, managed, environment):
    d = managed_client
    limited = asb._unwrap_asb_error("AddUserMessage", 429, {"message": "slow down"}, retry_after=9)
    managed.asb.add_user_message = Mock(side_effect=limited)
    tool(d, "spawn", name="ci", environment=environment, prompt="x")
    page = wait_ready(d, ["ci"])[0]
    for found in (page, tool(d, "result", name="ci")["structuredContent"]):
        assert found["error_code"] == "rate_limit_exceeded", found
        assert (found["retry_after_s"], found["retry_after_ms"]) == (9, 9000)


def test_container_worker_keeps_producer_delay(managed_client, managed):
    d = managed_client
    managed.asb.add_user_message = Mock(side_effect=offline())
    tool(d, "spawn", name="ci", environment="managed", prompt="x")
    page = wait_ready(d, ["ci"])[0]
    for found in (page, tool(d, "result", name="ci")["structuredContent"]):
        assert found["error_code"] == "cloud_env_connecting"
        assert (found["retry_after_s"], found["retry_after_ms"]) == (17, 17000)
    assert managed.asb.add_user_message.call_count == 1


def test_first_upload_refusal_keeps_cause_and_never_advises_a_repeat(managed_client, managed, monkeypatch):
    from dot_bridge.worker_plane import WorkerSession

    d = managed_client
    refused = CloudEnvBusyError("blocked", retry_after=7)
    refused.details["cause"] = "lock_contention"
    monkeypatch.setattr(WorkerSession, "upload_files", Mock(side_effect=refused))
    tool(d, "spawn", name="ci", environment="managed", prompt="x", files=[{"path": "one", "content": "one"}])
    page = wait_ready(d, ["ci"], verbose=True)[0]
    assert (page["error_code"], page["submission"], page["retry_after_s"]) == ("cloud_env_busy", "admitted", 7)
    assert page["retry_safe"] is False and page["retryable"] is False
    assert "Do not submit the work again" in page["error"] and "before retrying" not in page["error"]
    turn = d.team._load(d.team._path("ci"))["turns"][0]
    own = turn["settings"]["confirmed"]["ci"]
    assert (own["cause"], own["retry_after_s"]) == ("lock_contention", 7)
    assert len(managed.asb.added) == 1


def test_a_slot_that_was_already_returned_does_not_block_the_close(managed_client, managed):
    d = managed_client
    tool(d, "spawn", name="ci", environment="managed", prompt="x")
    assert wait_ready(d, ["ci"])[0]["status"] == "completed"
    # The slot was given back, but the write of that receipt was lost.
    d.team._container_lock().path.unlink()
    closed = tool(d, "close", name="ci")["structuredContent"]
    assert (closed["status"], closed["container"]) == ("closed", "stopped"), closed


def test_pending_member_close_finishes(workers, quick):
    d, upstream, _ = workers
    tool(d, "spawn", name="team", assignments=[{"name": n, "prompt": n} for n in ("left", "right")])
    wait_ready(d, ["left", "right"], n=2)
    until(lambda: not d.team.jobs)
    archive, failures = upstream.archive_thread, [AsbRpcError("unavailable", status_code=503)]

    def flaky(tid):
        if failures:
            raise failures.pop()
        return archive(tid)

    upstream.archive_thread = flaky
    pending = tool(d, "close", name="left")["structuredContent"]
    assert pending["status"] == "cleanup_pending"
    assert until(lambda: tombstone(d, "left"))["remote_archive"] == "confirmed"
    assert len(upstream.archived) == 1
    assert tool(d, "close", name="team")["structuredContent"]["status"] == "closed"


def stuck_member(d, upstream):
    """Close one member of an open batch while its archive keeps failing."""
    tool(d, "spawn", name="team", assignments=[{"name": n, "prompt": n} for n in ("left", "right")])
    wait_ready(d, ["left", "right"], n=2)
    until(lambda: not d.team.jobs)
    working = upstream.archive_thread
    upstream.archive_thread = Mock(side_effect=AsbRpcError("unavailable", status_code=503))
    assert tool(d, "close", name="left")["structuredContent"]["status"] == "cleanup_pending"
    return working


def test_pending_member_close_has_an_age_and_ends(workers, quick):
    d, upstream, _ = workers
    working = stuck_member(d, upstream)
    assert tool(d, "list")["structuredContent"]["agents"][0]["cleanup_age_s"] >= 0
    until(lambda: upstream.archive_thread.call_count > 3)
    assert tombstone(d, "left") is None
    path = d.team._path("team")
    with d.team.lock:
        row = d.team._load(path)
        row["member_cleanup"]["left"]["since"] -= 90000
        d.team._save(row)
    mark = until(lambda: tombstone(d, "left"))
    assert mark["fork_final"] and mark["remote_archive"] == "failed" and "left remote work" in mark["fork_warning"]
    row = until(lambda: "left" in (r := d.team._load(path)).get("released_names", ()) and r)
    assert not row["closing_members"] and not row["member_cleanup"]
    # The other member stays usable, and nothing repeats the ended cleanup.
    tries = upstream.archive_thread.call_count
    time.sleep(0.3)
    assert upstream.archive_thread.call_count == tries
    upstream.archive_thread = working
    assert "cleanup_age_s" not in tool(d, "list")["structuredContent"]["agents"][0]
    assert tool(d, "send", name="right", message="more")["structuredContent"]["status"] in ("running", "queued")
    assert wait_ready(d, ["right"])[0]["status"] == "completed"


def test_pending_member_close_never_ends_an_unread_answer(workers, quick):
    d, upstream, _ = workers
    tool(d, "spawn", name="team", assignments=[{"name": n, "prompt": n} for n in ("left", "right")])
    until(lambda: not d.team.jobs)
    path = d.team._path("team")
    with d.team.lock:
        row = d.team._load(path)
        row["closing_members"] = {"left": False}
        row["member_cleanup"] = {"left": {"since": time.time() - 90000}}
        d.team._save(row)
    d.team._start_cleaner()
    time.sleep(0.5)
    assert tombstone(d, "left") is None and not upstream.archived
    assert tool(d, "result", name="left")["structuredContent"]["text"]


def test_pending_member_close_of_an_exited_owner_finishes(workers, quick, monkeypatch, tmp_path):
    first, upstream, _ = workers
    monkeypatch.setattr(first.team, "_start_cleaner", lambda: None)
    working = stuck_member(first, upstream)
    second = server(tmp_path, first.team.clients())
    try:
        tool(second, "list")
        time.sleep(0.3)
        # The owner is alive, so its close is its own.
        assert upstream.archive_thread.call_count == 1
        first.close()
        upstream.archive_thread = working
        tool(second, "list")
        assert until(lambda: tombstone(second, "left"))["remote_archive"] == "confirmed"
        assert len(upstream.archived) == 1
        # Only the requested close ran. The batch still waits for adoption.
        row = until(
            lambda: "left" in (r := second.team._load(second.team._path("team"))).get("released_names", ()) and r
        )
        assert row["owner"] == first.team.session
    finally:
        second.close()


def test_a_result_is_read_again_while_its_file_is_replaced(wire_client, durable, monkeypatch):
    from pathlib import Path

    from dot_bridge import fileio

    client, _ = wire_client
    manager, _ = durable
    monkeypatch.setattr(delegate, "SETTLE_RETRY_S", ())
    result = unarchived(manager, client)
    path = manager.results_root / (result["id"] + ".json")
    busy, opened = [PermissionError(13, "in use")] * 2, Path.open

    def in_use(self, *args, **kwargs):
        if self == path and busy:
            raise busy.pop()
        return opened(self, *args, **kwargs)

    monkeypatch.setattr(fileio, "_transient", lambda exc: isinstance(exc, PermissionError))
    monkeypatch.setattr(Path, "open", in_use)
    assert manager._saved(result["id"])["text"] == "answer" and not busy
    # A file that stays closed is still an error, and the file stays.
    busy.extend([PermissionError(13, "in use")] * 50)
    with pytest.raises(delegate.DelegationError, match="Unreadable delegation result"):
        manager._saved(result["id"])
    busy.clear()
    assert path.exists()


def test_explicit_close_recovers_release_before_receipt(managed_client, managed, monkeypatch):
    d = managed_client
    monkeypatch.setattr(d.team, "_start_cleaner", lambda: None)
    tool(d, "spawn", name="unit", environment="managed", prompt="work")
    assert wait_ready(d, ["unit"])[0]["status"] == "completed"
    row = d.team._load(d.team._path("unit"))
    # The retirement completed but its process stopped before saving the receipt.
    released = d.team._release_managed(d.team._pool, row)
    assert released["container"] == "stopped" and released["slot"] == "released"
    monkeypatch.setattr(d.team._pool, "clock", lambda: time.time() + 2 * 86400)
    assert d.team._pool.reconcile()["pruned"] == 1
    assert not d.team._pool.list_registry()
    closed = tool(d, "close", name="unit")["structuredContent"]
    assert (closed["status"], closed["remote_archive"], closed["container"]) == ("closed", "confirmed", "stopped")
