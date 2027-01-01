# SPDX-License-Identifier: 0BSD
"""Round four. Fake transports, temporary worker registries and offline profiles."""

import threading
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from test_cloud_worker_env import FakeAsb as ConfigAsb
from test_cloud_worker_env import FakeBuildAsb, ready_config
from test_fix_f import codex_bundle, finish_batch, long_waits, server, tool, wait_ready
from test_mcp_remote import call, initialize
from test_mcp_remote import remote as remote
from test_round2_core import PAIR, acquire, rpc
from test_round3_core import dispatcher as dispatcher
from test_worker_plane import FakeAsb, FakeBackend, make_pool
from test_zero_setup import managed as managed

from dot_bridge import agent_spec, agents, mcp_stdio, worker_plane
from dot_bridge import cloud_worker_env as cloud
from dot_bridge.asb import AsbTurnDriver
from dot_bridge.cloud_env import EnvironmentSpec
from dot_bridge.errors import AsbRpcError, BridgeError
from dot_bridge.result_files import ResultFileError, extract_files
from dot_bridge.worker_plane import WorkerPool


@pytest.mark.parametrize("kind,prefix", [("summary", "password="), ("output", "Bearer ")])
@pytest.mark.parametrize("http", [False, True])
def test_long_progress_keeps_redaction_context(dispatcher, kind, prefix, http):
    d, bundle = dispatcher
    bundle.asb.script = lambda *_: []
    tool(d, "spawn", name="live", prompt="test")
    activity = d.team._activity["live"]
    # The start of a turn hides the activity before it.
    end = time.monotonic() + 20
    while "live" not in activity.idle():
        assert time.monotonic() < end, "The turn never started."
        time.sleep(0.01)
    data = prefix + "a" * 2100 + "SENTINEL"
    for start in range(0, len(data), 25):
        activity.add("live", kind, data[start : start + 25])
    messages = []
    ctx = Mock(cancel_event=threading.Event(), http_client=("host", "") if http else None, progress_token=1)

    def report(progress, total, message):
        messages.append(message)
        if f"{kind} active" in message:
            ctx.cancel_event.set()

    ctx.emit_progress.side_effect = report
    try:
        # The wait ends with the report and not with a time: a loaded machine needs longer for the first look.
        with pytest.raises(agents.CancelledError):
            d.team.call("wait", {"timeout": 60}, ctx)
        assert "SENTINEL" not in str(messages)
    finally:
        tool(d, "close", name="live")


@pytest.mark.parametrize("reply", [500, 502, 503, 504, "INTERNAL", None, {}])
def test_ambiguous_fork_stops_before_retry_or_room(dispatcher, monkeypatch, reply):
    d, bundle = dispatcher
    fork = Mock(return_value={})
    if not isinstance(reply, dict):
        fork.side_effect = AsbRpcError(
            "retry",
            status_code=reply if isinstance(reply, int) else None,
            rpc_code=reply if isinstance(reply, str) else None,
        )
    bundle.asb.fork_thread = fork
    room = Mock()
    monkeypatch.setattr(agents, "run_dots", room)
    tool(d, "spawn", name="failed", prompt="test")
    result = wait_ready(d, ["failed"])[0]
    assert result["error_code"] == "worker_unavailable"
    fork.assert_called_once()
    room.assert_not_called()


def test_live_holder_resumes_before_new_head(tmp_path, managed, monkeypatch):
    first, second = server(tmp_path, managed), server(tmp_path, managed)
    release = threading.Event()
    watch = first.team._watch_idle

    def delayed(*args):
        assert release.wait(45)
        watch(*args)

    monkeypatch.setattr(first.team, "_watch_idle", delayed)
    try:
        tool(first, "spawn", name="a", prompt="first", environment="managed")
        assert wait_ready(first, ["a"])[0]["status"] == "completed"
        with first.team.lock:
            row = first.team._load(first.team._path("a"))
            row["queue_order"] = 2
            first.team._save(row)
        tool(second, "spawn", name="b", prompt="next", environment="managed")
        tool(first, "send", name="a", message="follow")
        reply = wait_ready(first, ["a"])[0]
        assert reply["status"] == "completed" and reply["turn"] == 2
        release.set()
        assert wait_ready(second, ["b"])[0]["status"] == "completed"
    finally:
        release.set()
        second.close()
        first.close()


@pytest.mark.parametrize("legacy", [False, True])
def test_pruned_binding_does_not_create_new_worker(tmp_path, legacy):
    asb = FakeAsb()
    first = make_pool(tmp_path, FakeBackend(), asb)
    original = acquire(first)
    binding = original.binding()
    if legacy:
        binding.pop("thread_hash")
    first.close(keep_adoptable=True)
    second = make_pool(tmp_path, FakeBackend(), asb)
    try:
        assert acquire(second, binding=binding).thread_id == original.thread_id
        second.release("k")
        second.clock = lambda: 2_000_000_000
        assert second.reconcile()["pruned"] == 1
        with pytest.raises(BridgeError) as caught:
            acquire(second, binding=binding)
        assert caught.value.code == "worker_lost"
        assert len(asb.forks) == 1 and not asb.added
        if not legacy:
            assert acquire(second).generation == original.generation
            with pytest.raises(BridgeError) as caught:
                acquire(second, binding=binding)
            assert caught.value.code == "worker_lost"
    finally:
        second.close()


def test_recap_is_per_assignment_for_target_and_broadcast(dispatcher):
    d, bundle = dispatcher
    tool(d, "spawn", name="pair", prompt="common", assignments=[{"name": h, "prompt": "only-" + h} for h in "ab"])
    wait_ready(d, ["pair"], all=True)
    tool(d, "send", name="b", message="private-b")
    wait_ready(d, ["pair"], all=True)
    with d.team.lock:
        row = d.team._load(d.team._path("pair"))
        row["turns"][-1]["settings"]["confirmed"]["b"]["context"] = {"context_reset": True}
        row["turns"][-1]["parts"]["b"] = "answer-b"
        d.team._save(row)
    tool(d, "send", name="a", message="private-a")
    wait_ready(d, ["pair"], all=True)
    assert bundle.asb.added[-1]["text"] == "private-a"
    tool(d, "send", name="pair", message="both")
    wait_ready(d, ["pair"], all=True)
    messages = [v["text"] for v in bundle.asb.added[-2:]]
    assert "both" in messages
    recap = next(m for m in messages if m != "both")
    assert all(s in recap for s in ("common", "only-b", "private-b", "answer-b"))
    assert "only-a" not in recap and "private-a" not in recap


@pytest.mark.parametrize("by_hash", [True, False])
@pytest.mark.parametrize("adopt_first", [True, False])
def test_explicit_release_claim(tmp_path, monkeypatch, adopt_first, by_hash):
    asb = FakeAsb()
    first = make_pool(tmp_path, FakeBackend(), asb)
    second = make_pool(tmp_path, FakeBackend(), asb)
    original = acquire(first)
    first.release("k", archive=False)

    def close():
        return first.release_hash(original.key_hash) if by_hash else first.release("k")

    try:
        if adopt_first:
            claim = first._claim_archive

            def interleave(*args):
                assert acquire(second).thread_id == original.thread_id
                return claim(*args)

            monkeypatch.setattr(first, "_claim_archive", interleave)
            with pytest.raises(BridgeError) as caught:
                close()
            assert caught.value.code == "not_owner"
            assert first._row(original.key_hash)["owner"] == second.owner
            assert not asb.archived
        else:

            def archive(tid):
                with pytest.raises(BridgeError) as caught:
                    acquire(second)
                assert caught.value.code == "busy"
                asb.archived.append(tid)

            asb.archive_thread = archive
            assert close()["remote_archive"] == "confirmed"
            assert asb.archived == [original.thread_id]
    finally:
        first.close()
        second.close()


def test_failed_spare_transfer_and_legacy_alias(tmp_path, monkeypatch):
    asb = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), asb, spares=1)
    pool._refill(None, "m")
    spare, source = pool._spares[None][0]
    pool.spares_target = 0
    try:
        with monkeypatch.context() as patch:
            patch.setattr(pool.registry, "save", Mock(side_effect=OSError()))
            with pytest.raises(BridgeError):
                acquire(pool)
        assert pool._row(source)["status"] == "spare" and not pool.get("k")
        assert not pool._row(worker_plane.key_hash("k"))
    finally:
        pool.close()
    other = make_pool(tmp_path, FakeBackend(), asb)
    try:
        live = acquire(other)
        assert live.thread_id != spare.thread_id
        other.registry.update(source, lambda row: {**row, "thread_id": live.thread_id, "owner": None})
        assert other.gc(older_than_s=0)["archived"] == 0
        assert live.thread_id not in asb.archived
    finally:
        other.close()


@pytest.mark.parametrize("before", [True, False])
def test_cancel_before_add_never_interrupts_remote(before):
    asb = FakeAsb()
    event = threading.Event()
    asb.resume = Mock()
    attach = asb.attach

    def cancel_attach(*args, **kwargs):
        event.set()
        yield from attach(*args, **kwargs)

    asb.attach = cancel_attach
    driver = AsbTurnDriver(asb, "test")
    if before:
        event.set()
    with pytest.raises(CancelledError):
        driver.start("test", model="m", effort=None, resume=True, cancel_event=event)
    assert driver.status == "interrupted" and driver._reader_cancel.is_set()
    assert asb.resume.call_count == int(not before)
    assert not asb.added and not asb.interrupts


def test_policy_only_update_repairs_then_noop(tmp_path, monkeypatch):
    cfg = ready_config(network_policy={"disabled": {}})
    service = ConfigAsb([cfg])

    def update(self, config_id, spec, *, expected_upgrade, before_write):
        assert expected_upgrade is None
        before_write()
        cfg.update(spec.draft_patch(None, None))
        return cfg

    monkeypatch.setattr(cloud.ConfigService, "update", update)
    bake = Mock(return_value={"published": True})
    monkeypatch.setattr(cloud, "build_snapshot", bake)
    assert cloud.cloudenv_command(service, tmp_path, "update")[0]["updated"]
    assert not cloud.cloudenv_command(service, tmp_path, "update")[0]["updated"]
    bake.assert_called_once()
    cfg["network_policy"] = {"unrestricted": {}, "disabled": {}}

    def stale_update(self, config_id, spec, *, expected_upgrade, before_write):
        assert expected_upgrade is None
        before_write()
        return cfg

    monkeypatch.setattr(cloud.ConfigService, "update", stale_update)
    with pytest.raises(cloud.CloudEnvConfigError):
        cloud.cloudenv_command(service, tmp_path, "update")
    assert cloud._snapshot_pending(tmp_path).exists()
    bake.assert_called_once()


@pytest.mark.parametrize(
    "facts", [{}, {"steps_failed": ["go", "skills"]}, {"steps_failed": [], "steps_ok": ["skills"]}]
)
def test_missing_or_failed_setup_blocks_approval_then_retries(monkeypatch, facts):
    asb = FakeBuildAsb()
    with monkeypatch.context() as patch:
        patch.setattr(cloud, "bootstrap", Mock(return_value={"exit_code": 0, "setup": facts}))
        with pytest.raises(cloud.CloudEnvConfigError):
            cloud.build_snapshot(asb, "asenvcfg_mine", sleep=lambda _: None)
    assert "BeginOnboardingDraftApproval" not in asb.names
    assert asb.names[-1] == "DiscardOnboardingDraft"
    assert cloud.build_snapshot(asb, "asenvcfg_mine", sleep=lambda _: None)["published"]


def test_rejected_followup_excludes_stale_settings_and_usage(dispatcher, monkeypatch):
    d, _ = dispatcher
    tool(d, "spawn", name="pair", assignments=PAIR)
    wait_ready(d, ["pair"], all=True)
    session = next(s for s in d.team._pool._sessions.values() if s.key.endswith(":a"))
    session.confirmed.update(model_accepted=True, model="stale", context={"cumulative": {"total_tokens": 999}})
    monkeypatch.setattr(session, "start_turn", Mock(side_effect=BridgeError("rejected", code="admission_refused")))
    tool(d, "send", name="pair", message="followup")
    page = wait_ready(d, ["pair"], verbose=True, all=True)[0]
    assert page["status"] == page["error_code"] == "partial_failure"
    assert [(m["name"], m["error_code"]) for m in page["failed_members"]] == [("a", "admission_refused")]
    info = page["settings"]["confirmed"]["a"]
    assert info["error_code"] == "admission_refused" and "model_accepted" not in info and "model" not in info
    assert page["usage"]["total_tokens"] == 0
    assert page["usage"]["usage_unknown"] and page["usage"]["cached_input_tokens"] is None


@pytest.mark.parametrize("order", ["ab", "ba"])
def test_replay_uses_own_evidence(dispatcher, order):
    d, _ = dispatcher
    row = {
        "name": "pair",
        "id": "1" * 32,
        "owner": d.team.session,
        "turns": [],
        "send_receipts": {},
        "helpers": ["a", "b"],
        "error_code": "stale",
        "inflight": {"4": ["c"]},
        "usage": {"total_tokens": 999},
        "preview": "stale",
    }
    for number, h in enumerate(order, 2):
        status = "completed" if h == "a" else "failed"
        info = {"model": "m", "effort": "high" if h == "a" else "low", "status": status}
        if h == "b":
            info["error_code"] = "turn_timeout"
        row["turns"].append(
            {
                "turn": number,
                "status": status,
                "settings": {"confirmed": {h: info}},
                "route": "dot_worker",
                "text": "",
                "error": None,
            }
        )
        row["send_receipts"][h] = {"batch": "pair", "name": h, "turn": number}
    row["send_receipts"]["c"] = {"batch": "pair", "name": "c", "turn": 4}
    a = d.team._replay(row, "a")
    b = d.team._replay(row, "b")
    assert "m/high" in a["confirmed"] and not a.get("error_code")
    assert "m/low" in b["confirmed"] and b["error_code"] == "turn_timeout"
    running = d.team._replay(row, "c")
    assert running["status"] == "running"
    assert not {"usage", "error_code", "preview", "confirmed"}.intersection(running)


@pytest.mark.parametrize("error,legacy", [(False, False), (True, False), (False, True)])
def test_container_lookup_failure_keeps_cooldown(tmp_path, error, legacy):
    asb = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), asb)
    try:
        session = acquire(pool)
        session.environment = EnvironmentSpec(mode="managed")
        evidence = {} if legacy else {"provisioning_possible": False}
        pool.registry.update(
            session.key_hash, lambda row: {**row, "environment": session.environment.to_dict(), **evidence}
        )
        if error:
            asb.read_thread = Mock(side_effect=AsbRpcError("timeout", status_code=504))
        result = pool.release("k", verify_container_s=90)
        assert result["container"] == ("unverified" if error or legacy else "not_provisioned")
        assert bool(pool.managed_slot_busy()) == (error or legacy)
    finally:
        pool.close()


@pytest.mark.parametrize("remote_delivery", [True, False])
def test_unclosed_second_fence_refuses_entire_delivery(dispatcher, tmp_path, remote_delivery):
    d, _ = dispatcher
    for path in ("a.py", "b.py"):
        (tmp_path / path).write_text("keep", encoding="utf-8")
    if remote_delivery:
        d.team.result_root = None
    t = {"turn": 1, "status": "completed", "error": None, "text": "```py path=a.py\nx\n```\n```py path=b.py\ny"}
    row = {"name": "a", "id": "2" * 32, "owner": d.team.session, "turns": [t], "model": "m", "effort": "high"}
    ctx = Mock(http_client=("test", "") if remote_delivery else None)
    with pytest.raises(BridgeError) as caught:
        d.team._save_result(row, t, {"extract_files": True, "overwrite": True}, ctx)
    assert caught.value.code == "result_file_refused"
    assert all((tmp_path / path).read_text(encoding="utf-8") == "keep" for path in ("a.py", "b.py"))
    with pytest.raises(ResultFileError, match="Missing END FILE"):
        extract_files("=== FILE: a.py ===\nx\n")
    assert extract_files("=== FILE: a.py ===\nx\n=== END FILE ===") == [("a.py", "x\n")]


@pytest.mark.parametrize("offline,name", [(True, cloud.OFFLINE_CONFIG_NAME), (False, "custom")])
def test_no_bridge_hook_for_unrelated_config(tmp_path, offline, name):
    pool = make_pool(tmp_path, FakeBackend(), FakeAsb())
    try:
        s = acquire(pool)
        s.environment = EnvironmentSpec(mode="managed", offline=offline, network=not offline)
        s.environment_config = {"source": "offline:named" if offline else "default:named", "name": name}
        instructions = pool.effective_instructions("task", s.environment, setup=s.environment_config)
        assert "cw-session-start" not in instructions and "tailbridge" not in instructions
        assert pool.post_provision("k")["state"] == "skipped"
    finally:
        pool.close()


def test_http_workspace_requires_separate_root_and_rechecks_adoption(tmp_path):
    d = server(tmp_path, codex_bundle(), allow_codex=True)
    profile = d.profile_ctx
    root = tmp_path / "allowed"
    (root / "nested" / "source").mkdir(parents=True)
    try:
        listing = d._handle_tools_list(profile)["tools"]
        schema = next(t for t in listing if t["name"] == "worker_spawn")["inputSchema"]["properties"]
        assert schema["workspace"]["enum"] == ["off"] and "workspace_root" not in schema
        for scope in ("disabled", "outside"):
            if scope == "outside":
                d.allowed_file_root = root
            result = rpc(
                d,
                profile,
                scope,
                "worker_spawn",
                name="w",
                backend="codex",
                workspace="read",
                workspace_root=str(tmp_path),
                prompt="read",
            )
            assert result["code"] == "validation_error"
        team = next(team for key, team in d._http_teams.items() if key[-1] == "outside")
        assert (
            team._workspace({"workspace": "read", "workspace_root": str(root / "nested" / "source")})
            == root / "nested" / "source"
        )
        tool(d, "spawn", name="local", backend="codex", prompt="ok")
        wait_ready(d, ["local"])
        with d.team.lock:
            row = d.team._load(d.team._path("local"))
            row.update(workspace="read", workspace_root=str(tmp_path), owner="0" * 32)
            d.team._save(row)
        # Transport ownership must be checked before looking at private workspace settings.
        assert rpc(d, profile, "outside", "worker_adopt", name="local")["code"] == "not_owner"
        assert rpc(d, profile, "outside", "worker_send", name="local", message="more")["code"] == "not_owner"
    finally:
        d.close()


def test_capability_probes_leave_no_team_or_owner(remote, tmp_path):
    client, d, _ = remote
    for i in range(4):
        client.headers["Mcp-Session-Id"] = initialize(client, f"inspect{i}")
        cap = call(client, "capabilities", refresh=True)
        assert cap["http_workspace_access"] == "off"
        assert cap["defaults"]["effort"]["value"] == "xhigh"
        assert not d._http_teams
        assert not list(tmp_path.rglob("*.owner"))


def test_dot_reset_unknown_and_null_config_is_pending(dispatcher, monkeypatch):
    d, _ = dispatcher
    from dot_bridge import capability_cache

    snapshot = {
        "quota": {"weekly_window": {"reset_at": 1234}},
        "fork_sources": None,
        "cloud_configs": {"managed": None},
        "cache": {"refreshing": True},
    }
    monkeypatch.setattr(capability_cache, "capability_snapshot", Mock(return_value=snapshot))
    cap = tool(d, "capabilities", refresh=True)["structuredContent"]
    assert cap["cloud_config_state"]["managed"] == "unknown"
    assert cap["backends"]["codex"]["quota"]["weekly_window"]["reset_at"] == 1234
    assert "reset_at" not in cap["backends"]["dots"]
    error = agents.error_message(BridgeError("upstream detail"), "dot_worker_limit")
    assert "Dot reset time is unknown" in error and "upstream" not in error
    instructions = agent_spec.server_instructions(allow_codex_credits=False, max_wait=30, page_chars=6000)
    assert "--allow-codex-credits" in instructions and agent_spec.CODEX_OPT_IN_HOW not in instructions
    assert "Wait" in agent_spec.wait_description() and "eof" in agent_spec.RESULT_DESCRIPTION


def test_partial_wait_and_roster_follow_batch_turn_numbers(dispatcher):
    from test_fix_f_round3 import usage

    d, bundle = dispatcher
    gate = threading.Event()
    original = bundle.asb.script

    def script(thread, turn, text):
        if text == "slow":
            gate.wait(30)
        count = 200 if text == "slow" else 300
        return [usage(thread, turn, count), *original(thread, turn, text)]

    bundle.asb.script = script
    tool(d, "spawn", name="pair", assignments=PAIR)
    tool(d, "spawn", name="other", prompt="other")
    # Two early receipts may be one member and the unrelated worker.
    finish_batch(d, "pair")
    initial = wait_ready(d, ["pair", "other"], 2, all=True)
    assert {(r["name"], r["turn"]) for r in initial} == {("pair", 1), ("other", 1)}
    try:
        tool(d, "send", name="a", message="slow")
        tool(d, "send", name="b", message="fast")
        with long_waits(d):
            reply = tool(d, "wait", names=["pair"], timeout=4, all=True)
        out = reply["structuredContent"]
        assert [r["turn"] for r in out["ready"]] == [3]
        assert [r["name"] for r in out["agents"]] == ["pair"]
        assert out["pending"] == [{"name": "pair", "turn": 2, "helpers": ["a"]}]
        assert "pending=pair turn 2" in reply["content"][-1]["text"]
    finally:
        gate.set()
    assert wait_ready(d, ["pair"])[0]["turn"] == 2
    roster = tool(d, "list")["structuredContent"]["agents"][0]
    assert roster["turn"] == 3 and roster["usage"]["input_tokens"] == 300


def test_direct_shell_gated_during_upload_and_setup_warning(tmp_path, managed, monkeypatch):
    from dot_bridge.worker_plane import WorkerSession

    d = server(tmp_path, managed, allow_codex=False)
    entered, release = threading.Event(), threading.Event()

    def upload(*args, **kwargs):
        entered.set()
        release.wait(3)
        return {"delivery": "managed_upload", "count": 1}

    monkeypatch.setattr(WorkerSession, "upload_files", upload)
    monkeypatch.setattr(WorkerPool, "post_provision", lambda *args: {"session_start": {"state": "failed"}})
    script = managed.asb.script
    managed.asb.script = lambda *_: []
    access = Mock(home=d.profile_ctx.codex_home)
    access.target.kind = "worker"
    monkeypatch.setattr(mcp_stdio, "_env_access", lambda *_: access)
    handler = next(t.handler for t in mcp_stdio._env_tool_specs(d, {}, {}) if t.name == "env_exec")
    try:
        receipt = tool(
            d,
            "spawn",
            name="cloud",
            environment="managed",
            allow_writes=True,
            prompt="run",
            files=[{"path": "x", "content": "hi"}],
        )["structuredContent"]
        assert not receipt["inputs_ready"] and receipt["local_workspace_access"] == "off"
        assert entered.wait(3)
        access.target.worker = next(iter(d.team._pool._sessions.values())).key_hash[:12]
        with pytest.raises(BridgeError) as caught:
            handler({"worker": "cloud", "argv": ["pwd"]}, None)
        assert caught.value.code == "inputs_not_ready"
        access.exec.assert_not_called()
        release.set()
        for _ in range(100):
            if tool(d, "list")["structuredContent"]["agents"][0]["inputs_ready"]:
                break
            threading.Event().wait(0.02)
        for event in script(managed.asb.added[0]["thread"], managed.asb.added[0]["turn"], "run"):
            managed.asb.feed(managed.asb.added[0]["thread"]).put(event)
        page = wait_ready(d, ["cloud"])[0]
        assert page["status"] == "completed" and page["setup_warning"]
        assert tool(d, "list")["structuredContent"]["agents"][0]["inputs_ready"]
        handler({"worker": "cloud", "argv": ["pwd"]}, None)
        access.exec.assert_called_once()
    finally:
        release.set()
        tool(d, "close", name="cloud")
        d.close()


def test_unrelated_stdio_roster_while_env_command_blocks(dispatcher, monkeypatch):
    d, _ = dispatcher
    gate = threading.Event()
    entered = threading.Event()
    access = Mock()

    def slow(*args, **kw):
        entered.set()
        gate.wait(4)
        return {"exit_code": 0}

    access.exec.side_effect = slow
    monkeypatch.setattr(mcp_stdio, "_env_access", lambda *_: access)
    d._tools.update({t.name: t for t in mcp_stdio._env_tool_specs(d, {}, {})})

    def call_tool(i, name, **args):
        return d.handle_message({"id": i, "method": "tools/call", "params": {"name": name, "arguments": args}})[
            "result"
        ]

    with ThreadPoolExecutor(2) as executor:
        command = executor.submit(call_tool, 1, "env_exec", worker="w", argv=["pwd"])
        try:
            assert entered.wait(1)
            result = executor.submit(call_tool, 2, "worker_list").result(timeout=1)
            assert result["structuredContent"]["agents"] == []
        finally:
            gate.set()
        assert not command.result()["isError"]


def test_http_eviction_drains_idle_teams_but_keeps_owner(remote, monkeypatch):
    from dot_bridge import http_server

    monkeypatch.setattr(http_server, "_MCP_SESSION_LIMIT", 2)
    client, dispatcher, asb = remote
    owner = initialize(client, "owner")
    client.headers["Mcp-Session-Id"] = owner
    call(client, "spawn", name="job", prompt="first")
    assert call(client, "wait", timeout=3)["ready"]
    client.headers.pop("Mcp-Session-Id")
    old = initialize(client, "idle")
    client.headers["Mcp-Session-Id"] = old
    call(client, "spawn", name="idle", prompt="second")
    assert call(client, "wait", names=["idle"], timeout=3)["ready"]
    call(client, "close", name="idle")
    idle_team = next(t for k, t in dispatcher._http_teams.items() if old in k[2])
    client.headers.pop("Mcp-Session-Id")
    replacement = initialize(client, "replacement")
    assert idle_team._pool is None and not idle_team.lease.is_locked
    assert client.get("/mcp", headers={"Mcp-Session-Id": old}).status_code == 404
    client.headers["Mcp-Session-Id"] = owner
    assert call(client, "send", name="job", message="same history")["turn"] == 2
    assert call(client, "wait", names=["job"], timeout=3)["ready"]
    assert asb.added[0]["thread"] == asb.added[-1]["thread"]
    team = next(t for k, t in dispatcher._http_teams.items() if owner in k[2])
    team.close()
    client.headers["Mcp-Session-Id"] = replacement
    assert call(client, "adopt", name="job")["mine"]
    assert call(client, "send", name="job", message="more")["turn"] == 3
    assert call(client, "wait", names=["job"], timeout=3)["ready"]
    assert asb.added[0]["thread"] == asb.added[-1]["thread"]
    call(client, "close", name="job")


def test_cooldown_survives_transient_windows_access_denial(tmp_path, monkeypatch):
    from dot_bridge import fileio
    from dot_bridge.container_lock import ContainerLock

    lock = ContainerLock(tmp_path, clock=lambda: 1000.0)
    lock.note_close()
    original = fileio.os.replace
    attempts = []

    def replace(src, dst):
        attempts.append(src)
        if len(attempts) == 1:
            error = PermissionError("transient handle")
            error.winerror = 5
            raise error
        original(src, dst)

    monkeypatch.setattr(fileio.os, "replace", replace)
    monkeypatch.setattr(fileio, "_transient", lambda exc: exc.winerror == 5)
    lock.note_refused()
    assert len(attempts) == 2
    assert lock.cooldown_left() == lock.cooldown_estimate() > 0
    assert not list(lock.dir.glob("*.tmp"))
