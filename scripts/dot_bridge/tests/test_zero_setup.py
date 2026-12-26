# SPDX-License-Identifier: 0BSD
"""First-use profile setup, managed FIFO and stdio workspace authority."""

import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from test_cloud_env import EnvAsb
from test_cloud_worker_env import FakeAsb as ConfigAsb
from test_cloud_worker_env import ready_config
from test_fix_f import server, tool, wait_ready
from test_qa_blind_fixes import answer_script, make_bundle
from test_worker_plane import ROOT, SRC_A, FakeAsb, FakeBackend

from dot_bridge import agent_spec
from dot_bridge import cloud_worker_env as cloud
from dot_bridge.container_lock import ContainerLock
from dot_bridge.errors import BridgeError, CloudEnvBusyError
from dot_bridge.mcp_stdio import run_stdio_server
from dot_bridge.worker_plane import WorkerPool


@pytest.fixture(autouse=True)
def no_spares(monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.delenv("DOT_BRIDGE_DEFAULT_EFFORT", raising=False)
    monkeypatch.delenv("DOT_BRIDGE_FORK_SEED", raising=False)


def test_profile_seeds_once_across_process_locks(tmp_path):
    backend = FakeBackend([])

    def start(task, **kwargs):
        assert "coding worker" in task
        backend.threads.append({"thread_id": SRC_A, "parent_thread_id": ROOT})
        return {"message_id": "sent"}

    backend.send_message = Mock(side_effect=start)
    pools = [WorkerPool(tmp_path, backend, FakeAsb(), spares=0) for _ in range(2)]
    try:
        with ThreadPoolExecutor(2) as executor:
            sources = list(executor.map(lambda p: p._sources_or_fail("gpt-6.3-astra"), pools))
        assert all(items[0].thread_id == SRC_A for items in sources)
        backend.send_message.assert_called_once()
        assert pools[1].strategy_status()["fork_seed"]["last"]["outcome"] == "ok"
    finally:
        for pool in pools:
            pool.close()


def test_failed_seed_never_hides_lost_guarantees(tmp_path, monkeypatch):
    bundle = make_bundle(FakeAsb())
    bundle.backend.threads = []
    bundle.backend.send_message = Mock(side_effect=BridgeError("unavailable"))
    monkeypatch.setattr("dot_bridge.agents.run_dots", lambda *a: ("reply", [], {}))
    d = server(tmp_path, bundle)
    try:
        tool(d, "spawn", name="room", prompt="test")
        page = wait_ready(d, ["room"])[0]
        assert page["guarantees"] == {"model": False, "effort": False, "reason": "no_fork_source"}
        assert "fallback" in page["note"]
        cap = tool(d, "capabilities")["structuredContent"]
        assert cap["fork_sources"] == 0
        assert cap["fork_seed"]["last"]["outcome"] == "failed"
        bundle.backend.send_message.assert_called_once()
    finally:
        d.close()


def test_default_effort_override_and_first_stale_spawn(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_DEFAULT_EFFORT", "xhigh")
    monkeypatch.setattr(agent_spec, "skill_stamp", lambda: "outdated")
    d = server(tmp_path, make_bundle(FakeAsb()))
    try:
        first = tool(d, "spawn", name="first", prompt="a")["structuredContent"]
        assert first["effort"] == "xhigh" and first["effort_source"] == "server default"
        for action in ("list", "capabilities"):
            advisory = tool(d, action)["structuredContent"]["advisory"]
            assert advisory.replace("`", "") == first["advisory"].replace("`", "")
        second = tool(d, "spawn", name="second", prompt="b", effort="low")["structuredContent"]
        assert "advisory" not in second and second["effort_source"] == "requested"
        assert second["effort"] == "low"
    finally:
        d.close()


def test_roots_list_replaces_workspace_and_rejects_delayed_reply(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new root"
    old.mkdir()
    new.mkdir()
    (new / "input.txt").write_text("text")
    d = server(tmp_path, make_bundle(FakeAsb()), result_root=tmp_path)
    output = io.StringIO()

    def messages():
        yield json.dumps(
            {"id": 1, "method": "initialize", "params": {"capabilities": {"roots": {"listChanged": True}}}}
        )
        yield json.dumps({"method": "notifications/initialized"})
        request = json.loads(output.getvalue().splitlines()[-1])
        assert request["method"] == "roots/list"
        yield json.dumps({"method": "notifications/roots/list_changed"})
        fresh = json.loads(output.getvalue().splitlines()[-1])
        assert d.team.client_roots == ()
        yield json.dumps({"id": request["id"], "result": {"roots": [{"uri": old.as_uri()}]}})
        assert d.team.client_roots == ()
        yield json.dumps(
            {
                "id": fresh["id"],
                "result": {"roots": [{"uri": old.as_uri()}, {"uri": new.as_uri()}, {"uri": "file://remote/share"}]},
            }
        )
        assert d.team.client_roots == (old, new)
        outside = tmp_path / "outside.txt"
        outside.write_text("outside")
        refused = tool(d, "spawn", name="outside", prompt="test", files=[str(outside)])
        assert refused["isError"] and "outside" in refused["structuredContent"]["error"]
        assert not tool(d, "spawn", name="absolute", prompt="test", files=[str(new / "input.txt")])["isError"]
        wait_ready(d, ["absolute"])
        assert not tool(d, "spawn", name="in", prompt="test", files=["input.txt"], root_index=1)["isError"]
        wait_ready(d, ["in"])
        assert not tool(d, "result", name="in", save_to="answer.txt", root_index=1)["isError"]
        assert (new / "answer.txt").is_file() and not (old / "answer.txt").exists()
        assert tool(d, "result", name="in", save_to="../escape")["isError"]
        yield json.dumps({"method": "notifications/roots/list_changed"})
        assert tool(d, "result", name="in", save_to="removed")["isError"]

    run_stdio_server(d, stdin=messages(), stdout=output)


@pytest.mark.parametrize("offline", [False, True])
def test_config_setup_is_single_flight_and_reused(tmp_path, monkeypatch, offline):
    service = ConfigAsb()

    def ready(self, config_id, **kw):
        self.asb.configs[0].update(
            ready_config(
                id=config_id,
                name=cloud.OFFLINE_CONFIG_NAME if offline else cloud.CONFIG_NAME,
                network_policy={"disabled": {}} if offline else {"unrestricted": {}},
            )
        )
        return self.asb.configs[0]

    monkeypatch.setattr(cloud.ConfigService, "wait_ready", ready)
    build = Mock(return_value={"published": True})
    monkeypatch.setattr(cloud, "build_snapshot", build)
    with ThreadPoolExecutor(2) as executor:
        results = list(executor.map(lambda _: cloud.ensure_config(service, tmp_path, offline=offline), range(2)))
    assert service.names().count("CreateConfig") == 1 and build.call_count == int(not offline)
    assert sorted(r[1]["changed"] for r in results) == [False, True]
    assert cloud.config_readiness(service, tmp_path)["offline" if offline else "managed"]


@pytest.fixture
def managed(tmp_path, monkeypatch):
    asb = EnvAsb()
    answer_script(asb)
    config = ConfigAsb([ready_config()])
    unary = asb.unary

    def rpc(method, *a, **kw):
        return (config.unary if "ConfigService" in method else unary)(method, *a, **kw)

    asb.unary = rpc
    monkeypatch.setattr(ContainerLock, "cooldown_left", lambda self: 0)
    monkeypatch.setattr(WorkerPool, "managed_slot_busy", lambda self: None)
    monkeypatch.setattr(WorkerPool, "post_provision", lambda *args: None)
    return make_bundle(asb)


def test_managed_batch_and_another_server_queue_in_order(tmp_path, managed, monkeypatch):
    gate = threading.Event()
    started = threading.Event()
    second_started = threading.Event()
    finish = threading.Event()
    prepare = WorkerPool.prepare_managed

    def slow(self, **kw):
        if managed.asb.added:
            second_started.set()
            assert finish.wait(5)
        started.set()
        assert gate.wait(5)
        return prepare(self, **kw)

    monkeypatch.setattr(WorkerPool, "prepare_managed", slow)
    first = server(tmp_path, managed)
    second = server(tmp_path, managed)
    try:
        assignments = [{"name": n, "prompt": n} for n in ("a", "b")]
        view = tool(first, "spawn", name="batch", environment="managed", assignments=assignments)["structuredContent"]
        assert view["assignment_status"]["b"]["queue_position"] == 2
        assert started.wait(3)
        live = tool(first, "list")["structuredContent"]["agents"][0]
        assert live["assignment_status"]["a"]["phase"] == "preparing cloud environment"
        assert "1 queued" in live["phase"] and "1 running" in live["phase"]
        another = tool(second, "spawn", name="c", prompt="c", environment="managed")["structuredContent"]
        assert another["status"] == "queued" and another["queue_position"] == 2
        # An agent has no env command. It can check the slot with its own tool.
        assert "bridge_capabilities(slot_only=true)" in another["capacity_hint"]
        assert "dot_bridge env" not in another["capacity_hint"]
        for receipt in (view, another):
            for step in ("compute up", "--lease", "machine add", 'environment="machine"'):
                assert step in receipt["capacity_hint"]
        gate.set()
        assert second_started.wait(4)
        assert tool(first, "result", name="a")["structuredContent"]["status"] == "completed"
        assert wait_ready(first, ["a"])[0]["name"] == "a"
        finish.set()
        # The first assignment has already been delivered. Only the second is unread.
        assert [r["name"] for r in wait_ready(first, ["batch"], all=True)] == ["b"]
        result = tool(first, "result", name="batch")["structuredContent"]
        assert [s["status"] for s in result["assignments"]] == ["completed", "completed"]
        assert wait_ready(second, ["c"])[0]["status"] == "completed"
        assert [r["text"] for r in managed.asb.added] == ["a", "b", "c"]
        assert len(managed.asb.archived) == 2
        tool(second, "close", name="c")
    finally:
        gate.set()
        finish.set()
        first.close()
        second.close()


def test_busy_retries_internally_and_failed_build_is_typed(tmp_path, managed, monkeypatch):
    prepare = Mock(side_effect=[CloudEnvBusyError("busy", retry_after=0.01), cloud.CloudEnvConfigError("failed")])
    d = server(tmp_path, managed)
    monkeypatch.setattr(d.team._worker_pool(managed), "prepare_managed", prepare)
    try:
        tool(d, "spawn", name="build", environment="managed", prompt="go")
        result = wait_ready(d, ["build"])[0]
        assert result["error_code"] == "cloud_env_config_error" and prepare.call_count == 2
        assert not managed.asb.forks
    finally:
        d.close()


def test_prewarm_seed_makes_a_first_turn_and_off_never_sends(tmp_path):
    from dot_bridge.worker_plane import StrategyFailed

    backend, asb = FakeBackend([]), FakeAsb()
    backend.send_message = Mock()
    pool = WorkerPool(tmp_path, backend, asb, spares=0, fork_seed="off")
    try:
        with pytest.raises(StrategyFailed, match="No Dot worker"):
            pool._sources_or_fail("m")
        pool.fork_seed = "prewarm"

        def run(prompt, *, thread_id, **kwargs):
            asb.turns[thread_id] = 1
            return Mock(status="completed")

        asb.run_turn = run
        source = pool._sources_or_fail("m")[0]
        assert source.first_turn_id and source.turn_count == 1
        assert len(asb.forks) == 1
        backend.send_message.assert_not_called()
        assert pool._sources_or_fail("m")[0] == source
    finally:
        pool.close()


def test_an_idle_container_yields_but_keeps_the_old_result(tmp_path, managed):
    first, second = server(tmp_path, managed), server(tmp_path, managed)
    try:
        tool(first, "spawn", name="one", prompt="original", environment="managed")
        original = wait_ready(first, ["one"])[0]
        assert original["status"] == "completed"
        tool(second, "spawn", name="two", prompt="second", environment="managed")
        assert wait_ready(second, ["two"])[0]["status"] == "completed"
        assert tool(first, "result", name="one")["structuredContent"]["text"] == original["text"]
        assert tool(first, "send", name="one", message="more")["structuredContent"]["code"] == "worker_lost"
        assert tool(first, "close", name="one")["structuredContent"]["remote_archive"] == "confirmed"
        tool(second, "close", name="two")
    finally:
        first.close()
        second.close()


def test_cancel_during_cooldown_never_acquires_or_closes_the_slot(tmp_path, managed, monkeypatch):
    waiting = threading.Event()

    def cooldown(self):
        waiting.set()
        return 100

    monkeypatch.setattr(ContainerLock, "cooldown_left", cooldown)
    d = server(tmp_path, managed)
    try:
        tool(d, "spawn", name="waiting", prompt="wait", environment="managed")
        assert waiting.wait(3)
        tool(d, "close", name="waiting")
        assert wait_ready(d, ["waiting"])[0]["status"] == "cancelled"
        tool(d, "close", name="waiting")
        assert not managed.asb.forks and not ContainerLock(tmp_path / "home").cooldown_path.exists()
    finally:
        d.close()


@pytest.mark.parametrize("offline", [False, True])
def test_first_managed_spawn_creates_the_config_it_forks_onto(tmp_path, managed, monkeypatch, offline):
    service = ConfigAsb()
    original = managed.asb.unary

    def unary(method, *args, **kwargs):
        if "ConfigService" in method:
            return service.unary(method, *args, **kwargs)
        return original(method, *args, **kwargs)

    managed.asb.unary = unary

    def ready(self, config_id, **kwargs):
        cfg = self.asb
        assert cfg is managed.asb
        created = service.configs[0]
        assert created["id"] == config_id
        assert created["network_policy"] == ({"disabled": {}} if offline else {"unrestricted": {}})
        created.update(
            status="ready",
            version_id="current",
            latest_ready_version_id="current",
        )
        return created

    monkeypatch.setattr(cloud.ConfigService, "wait_ready", ready)
    snapshot = Mock(return_value={"published": True})
    monkeypatch.setattr(cloud, "build_snapshot", snapshot)
    d = server(tmp_path, managed)
    try:
        tool(d, "spawn", name="fresh", prompt="x", environment="managed", network=not offline)
        result = wait_ready(d, ["fresh"])[0]
        assert result["status"] == "completed", result
        assert managed.asb.forks[0]["environments"][0]["managed"]["environment_config_id"] == service.configs[0]["id"]
        assert snapshot.call_count == int(not offline)
        assert service.names().count("CreateConfig") == 1
        tool(d, "close", name="fresh")
    finally:
        d.close()
