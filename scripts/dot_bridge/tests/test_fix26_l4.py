from pathlib import Path
from types import SimpleNamespace

import pytest
from test_fix19_fd import binaries as binaries
from test_fix22_g5 import profile as profile
from test_fix22_g7 import snapshot as snapshot
from test_round3_core import dispatcher as dispatcher

from dot_bridge import acceptance, backend, cli, documentation, install_mcp


def test_fill_visible():
    limits = []
    pages = iter([([], "a"), ([1], "b"), ([2], "c")])

    def fetch(*args, params):
        limits.append(params["limit"])
        items, cursor = next(pages)
        return dict(items=items, cursor=cursor, hidden_count=1)

    fake = SimpleNamespace(resolve_dot=lambda _: ({"id": "d"}, None), request_json=fetch)
    result = backend.DotsBackendClient.list_threads(fake, limit=2)
    assert limits == [2, 2, 1]
    assert result["items"] == [1, 2] and result["cursor"] == "c"
    assert result["empty_pages_skipped"] == 1 and result["hidden_count"] == 3


@pytest.mark.parametrize("present,works", [(False, True), (True, True), (True, False)])
def test_wire_optional(monkeypatch, present, works):
    monkeypatch.setattr(
        acceptance, "_wire_binary", lambda c: (Path("fake.exe"), "test") if present and c == "codex-cli" else None
    )

    def probe(client, case, timeout, binary, info):
        info["version"] = "1"
        return works, "probe"

    monkeypatch.setattr(acceptance, "_wire_client", probe)
    report = acceptance.run_wire_test()
    assert report["ok"] is works
    if not present:
        assert report["status"] == "skipped"


def test_guidance(tmp_path):
    for command in ("setup-profile", "post-install"):
        assert cli._build_parser().parse_args([command, "--no-agents-md"]).no_agents_md
    p = tmp_path / "AGENTS.md"
    documentation.refresh(tmp_path)
    p.write_bytes(b"My rules\n" + p.read_bytes())
    documentation.refresh(tmp_path, no_agents_md=True, preview=True)
    assert "dot_bridge" in p.read_text()
    documentation.refresh(tmp_path, no_agents_md=True)
    documentation.refresh(tmp_path)
    assert p.read_text() == "My rules\n"
    assert (tmp_path / "skills/dot-bridge/SKILL.md").is_file()


def test_review_backups(tmp_path):
    copies = [tmp_path / f"config.toml.dot_bridge-backup-20260101T00000{i}Z" for i in range(9)]
    for p in copies:
        p.write_text("test")
    copies[2].unlink()
    copies[2].hardlink_to(copies[3])

    def review(**kw):
        return install_mcp.backup_report(tmp_path, prune=True, include_unindexed=True, **kw)

    plan = review()
    assert all(p.exists() for p in copies)
    assert plan["targets"]["config.toml"]["would_remove"] == [copies[1].name]
    copies[1].write_text("changed")
    with pytest.raises(install_mcp.ValidationError):
        review(confirm=plan["confirm"])
    review(confirm=review()["confirm"])
    assert [p.exists() for p in copies] == [True, False] + [True] * 7


def test_gateway_opt_ins(tmp_path):
    from provider_harness import WORKER_CATALOG as CATALOG
    from provider_harness import Harness
    from test_fix22_g4 import BODY, COUNT, MESSAGES, VERSION, rows

    from dot_bridge.model_aliases import project_aliases

    h = Harness(tmp_path, log_model_names=("test-missing",), claude_aliases="recommended")
    h.bundle.backend.get_wham_models.return_value = {"models": CATALOG}
    try:
        for path in (MESSAGES, COUNT):
            for label in ("test-missing", "private-value"):
                assert h.post(path, dict(BODY, model=label), VERSION).status_code == 400
        entries = rows(h, 4)
        assert [e["requested_model"] for e in entries] == ["test-missing", "unknown"] * 2
        assert "private-value" not in str(entries)
        response = h.post(COUNT, dict(BODY, model="claude-haiku-4-5"), VERSION)
        assert response.status_code == 200
        assert response.headers["x-dot-bridge-model-alias"].endswith("->gpt-6.2-sol")
        assert not project_aliases(h.home, CATALOG)[1]
        patterns = project_aliases(h.home, CATALOG, preset="recommended")[1]
        assert patterns["claude-haiku*"]["effort"] == "low"
        assert patterns["claude-opus*"]["effort"] == "high"
        assert cli._build_parser().parse_args(["use", "claude", "--claude-aliases", "recommended"]).claude_aliases
        (h.home / ".dot_bridge").mkdir(exist_ok=True)
        (h.home / ".dot_bridge/model-aliases.json").write_text('{"claude-*":"gpt-6.2-astra"}')
        response = h.post(COUNT, dict(BODY, model="claude-haiku-4-5"), VERSION)
        assert response.headers["x-dot-bridge-model-alias"].endswith("->gpt-6.2-astra")
    finally:
        h.stop()


def test_queue_observation(tmp_path):
    import time
    from concurrent.futures import ThreadPoolExecutor

    from filelock import FileLock

    from dot_bridge import worker_plane as wp

    pool = object.__new__(wp.WorkerPool)
    pool.root = tmp_path
    pool.fork_concurrency = 1

    def wait():
        with wp.worker_timings() as fields, pool._fork_slot():
            return fields

    with ThreadPoolExecutor(2) as ex:
        with FileLock(str(tmp_path / "fork-slot-0.lock")):
            tasks = [ex.submit(wait) for _ in range(2)]
            for _ in range(100):
                snapshot = wp.fork_waiters(tmp_path)
                if len(snapshot) == 2:
                    break
                time.sleep(0.01)
            assert [i["queue_position"] for i in snapshot] == [1, 2]
        assert sorted(t.result()["queue_position"] for t in tasks) == [1, 2]
    assert wp.fork_waiters(tmp_path) == []


def test_version_evidence(tmp_path):
    from dot_bridge import runtime_env as rt

    agent = rt.codex_desktop_user_agent()
    version = rt.detect_codex_desktop_version()

    def observe(status, body):
        rt.observe_desktop(tmp_path, agent, "Read", status, body)
        return rt.desktop_refused(tmp_path)

    assert not observe(403, "Permission denied")
    assert not observe(400, "Unsupported Codex Desktop version 0.0.1")
    assert observe(400, '{"message":"Unsupported Codex Desktop version ' + version + '"}')
    assert observe(503, "outage")
    assert not observe(200, "")


def test_cost_and_slots(tmp_path):
    from dot_bridge import agent_spec as spec
    from dot_bridge import analytics

    ledger = analytics.AnalyticsLedger(tmp_path)
    for kind, value in [("spawn", 12000), ("spawn", 15500), ("send", 90000)]:
        ledger.record_turn(
            profile="p",
            plane="dot_worker",
            model="example",
            status="completed",
            diagnostics={"request_kind": kind, "fork_ms": 3000},
            usage={"input_tokens": value, "model_calls": 1},
        )
    sample = spec.fork_observations(ledger)
    assert (sample["min"], sample["max"], sample["samples"]) == (12000, 15500, 2)
    instructions = spec.server_instructions(allow_codex_credits=False, max_wait=60, page_chars=100)
    assert "fork" in instructions and "profile" in instructions and "session" in instructions.lower()


@pytest.fixture
def manager(tmp_path, monkeypatch):
    from test_w3_c import Compute, FakeBackend

    from dot_bridge import env_access as env

    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    monkeypatch.setattr(env, "ONBOARDING_DELETE_WAIT_S", 0)
    return env.Environments(tmp_path, FakeBackend(), Compute())


def test_recheck(manager, monkeypatch):
    from dot_bridge import cloud_worker_env as cloud
    from dot_bridge import env_access as env

    handle = manager.start(draft=True)["worker"]
    row = manager.records()[handle]
    row.update(state="cleanup_pending", closed=True)
    manager._store(handle, row)
    asb = manager.asb
    call = asb.unary
    cfg = dict(
        id=row["environment_config_id"],
        draft=dict(id=row["draft_id"]),
        is_owner=True,
        share_settings=cloud.SHARE_PRIVATE,
        environment_id=row["environment_id"],
    )

    def respond(method, *a, **kw):
        if method.endswith("ReadOnboardingDraft"):
            return {"config": cfg}
        return call(method, *a, **kw)

    monkeypatch.setattr(asb, "unary", respond)
    assert manager.gc()["pending"] == [handle]
    assert manager.records()[handle]["thread_checked"]
    cfg["thread_id"] = "original"
    asb.read_thread = lambda tid: dict(
        thread=dict(id=tid, environments=[dict(environment_id="draft-live")]), archived=tid in asb.archived
    )
    asb.archive_thread = lambda tid: asb.archived.append(tid)
    pending = manager.gc()["cleanup"][handle]
    assert pending["observed_at"] and "--recheck" in pending["recovery"] and not asb.archived
    args = cli._build_parser().parse_args(["env", "gc", "--recheck", handle])
    out = env.env_command(args, manager.home, manager.backend, manager.asb)
    assert asb.archived == ["original"] and out["pending"] == [handle]
    assert manager.pending_status(handle)["phase"] == "running"
    asb.stopped.add("draft-live")
    assert manager.gc()["released"] == [handle] and not manager.gc()["released"]


def test_noneditable(manager):
    from dot_bridge.errors import AsbRpcError, BridgeError

    handle = manager.start(draft=True)["worker"]
    call = manager.asb.unary
    refused = []

    def respond(method, *a, **kw):
        if method.endswith("DiscardOnboardingDraft"):
            refused.append(True)
            raise AsbRpcError("denied", rpc_code=9)
        return call(method, *a, **kw)

    manager.asb.unary = respond
    with pytest.raises(BridgeError) as caught:
        manager.stop(handle)
    info = caught.value.details["cleanup"]
    assert info["observed_at"] and info["phase"] == "running" and "support" in info["recovery"]
    assert manager.gc(recheck=handle)["pending"] == [handle] and len(refused) == 1


def test_attachments(manager):
    from unittest.mock import Mock

    from dot_bridge import env_access as env

    worker = manager.start()["worker"]
    backend = manager.backend
    backend.list_computers = Mock(wraps=backend.list_computers)

    def access():
        return env.open_target(manager.home, backend, manager.asb, worker=worker)

    first = access()
    assert first.timings["attachment_reused"] and not backend.list_computers.called
    first.attachment.path.unlink()
    access()
    assert access().timings["attachment_reused"]
    assert backend.list_computers.call_count == 1
    row = manager.records()[worker]
    for index, key in enumerate(("owner", "generation"), 2):
        row[key] = "changed"
        manager._store(worker, row)
        access()
        assert backend.list_computers.call_count == index
    with pytest.raises(env.BridgeError):
        first.status()
    manager.asb.container_of["fork-1"] = "foreign"
    with pytest.raises(env.BridgeError):
        access()


def test_docker(manager):
    from unittest.mock import Mock

    from dot_bridge import env_access as env

    worker = manager.start()["worker"]
    access = env.open_target(manager.home, manager.backend, manager.asb, worker=worker)
    access.service.info = Mock(return_value={"shell": "sh"})
    access.service.execute = Mock(
        return_value=dict(exit_code=0, stdout="free 2048\ndriver vfs\nImages 50MB\n", stderr="")
    )
    assert "docker" not in access.info() and not access.service.execute.called
    assert cli._build_parser().parse_args(["env", "info", "--docker", "--worker", worker]).docker
    info = access.info(docker=True)["docker"]
    assert info == dict(driver="vfs", workspace_free_bytes=2097152, disk_usage={"Images": "50MB"})
    access.service.execute.side_effect = env.BridgeError("offline")
    assert access.info(docker=True)["docker"] == {"status": "unavailable"}


def test_member_counter(dispatcher):
    from test_fix22_g1 import batch, call, tool, wait_ready

    d, _ = batch(dispatcher)
    page = call(d, "result", name="right", member_turn=2)
    assert page["turn"] == 3 and page["member_turn"] == 2 and page["available_turns"] == [1, 3]
    assert tool(d, "result", name="right", member_turn=2, turn=2)["isError"]
    assert tool(d, "result", name="team", member_turn=2)["isError"]
    receipt = call(d, "send", name="right", message="again", request_key="third")
    assert receipt["turn"] == 4 and receipt["member_turn"] == 3
    assert wait_ready(d, ["right"])[0]["member_turn"] == 3
    assert call(d, "send", name="right", message="again", request_key="third")["member_turn"] == 3


@pytest.mark.parametrize("size", [8, 1000000, 1000001])
def test_disk_export(dispatcher, size):
    from test_fix22_g1 import batch, tool

    d, _ = batch(dispatcher, ())
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        info = row["turns"][0]["settings"]["confirmed"]["left"]
        info["artifacts"] = d.team.artifacts.collect(row, "left", [], [("out/x.bin", b"x" * size)])
        d.team._save(row)
    args = dict(name="left", export_artifacts=True)
    reply = tool(d, "result", **args)
    assert reply["structuredContent"]["written"]
    assert "inline_hint" not in reply["structuredContent"]
    assert len(reply["content"]) == 1
    assert len(tool(d, "result", **args, inline_artifacts=False, overwrite=True)["content"]) == 1
    assert len(tool(d, "result", **args, inline_artifacts=True, overwrite=True)["content"]) == 2


def test_release_rejected(dispatcher, monkeypatch):
    from test_fix22_g2 import BridgeError, call, tool, wait_ready, worker_plane

    d, b = dispatcher
    pool = d.team._worker_pool(b)
    acquire = pool.acquire

    def blocked(key, **kw):
        if kw["effort"] == "high":
            worker_plane.worker_startup.get().phase("queue")
            raise BridgeError("Queue expired.", code="queue_timeout")
        return acquire(key, **kw)

    monkeypatch.setattr(pool, "acquire", blocked)
    args = dict(
        name="team",
        assignments=[dict(name="left", prompt="ok", effort="low"), dict(name="right", prompt="retry", effort="high")],
        request_key="original",
    )
    call(d, "spawn", **args)
    wait_ready(d, ["team"], all=True)
    assert tool(d, "close", name="left", release_rejected=True)["isError"]
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        evidence = row["turns"][0]["settings"]["confirmed"]["right"]["diagnostics"]
        evidence["submission"] = "ambiguous"
        d.team._save(row)
    assert tool(d, "close", name="right", release_rejected=True)["isError"]
    with d.team.lock:
        evidence["submission"] = "rejected"
        d.team._save(row)
    assert call(d, "close", name="right", release_rejected=True)["status"] == "released"
    replay = call(d, "spawn", **args)
    assert replay["replayed"] and (replay.get("next_call") or {}).get("tool") != "worker_send"
    monkeypatch.setattr(pool, "acquire", acquire)
    call(d, "spawn", name="right", prompt="retry", request_key="fresh")
    assert wait_ready(d, ["right"])[0]["status"] == "completed"
    assert call(d, "result", name="left")["status"] == "completed"
    assert call(d, "result", name="team", turn=1)["assignments"][1]["status"] == "failed"
    assert len(call(d, "list", name="right")["agents"]) == 1
    assert tool(d, "send", name="team", message="again")["isError"]
    assert len(b.asb.added) == 2


def test_preset_lifetime(profile, capsys):
    import json

    from dot_bridge.model_aliases import claude_preset

    def use(*options):
        assert cli.main(["--json", "--codex-home", str(profile), "use", "claude", *options]) == 0
        return json.loads(capsys.readouterr().out)

    preset = ["--claude-aliases", "recommended"]
    assert use(*preset, "--dry-run")["changed"] and not claude_preset(profile)
    env = use(*preset)["settings"]["env"]
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "fast@low"
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "main@high"
    assert claude_preset(profile) and not use(*preset)["changed"]
    assert use("--status")["ok"]
    use("--rollback")
    assert not claude_preset(profile)


@pytest.mark.parametrize("route", ["messages", "responses"])
def test_live_queue_fixture(tmp_path, monkeypatch, route):
    import time
    from concurrent.futures import ThreadPoolExecutor

    from filelock import FileLock
    from provider_harness import TOKEN, Harness
    from test_fix22_g4 import BODY, MODEL, VERSION, rows

    from dot_bridge import gateway, worker_plane

    monkeypatch.setenv("DOT_BRIDGE_FORK_CONCURRENCY", "1")
    h = Harness(tmp_path, instance="fixture")
    root = h.home / ".dot_bridge" / "workers"
    root.mkdir(exist_ok=True, parents=True)
    try:
        with ThreadPoolExecutor(1) as pool:
            with FileLock(str(root / "fork-slot-0.lock")):
                task = pool.submit(
                    h.post, "/v1/" + route, BODY if route == "messages" else dict(model=MODEL, input="hello"), VERSION
                )
                for _ in range(100):
                    if worker_plane.fork_waiters(root):
                        break
                    time.sleep(0.02)
                stats = gateway._probe(h.server.server_address[1], TOKEN, "fixture")
                assert stats["fork_queue"][0]["queue_position"] == 1
            assert task.result().status_code == 200
        assert next(r for r in rows(h, 2) if r.get("path") == "/v1/" + route)["queue_position"] == 1
    finally:
        h.stop()


@pytest.mark.parametrize("changed", [True, False])
def test_published_with_old_lease(snapshot, changed):
    from dot_bridge import cloud_worker_env as cloud

    asb = snapshot.asb
    cloud.cloudenv_command(asb, snapshot.home, "update")
    if changed:
        asb.configs[0]["start_skill"] = "old"
    result, _ = cloud.cloudenv_command(asb, snapshot.home, "update")
    previous = result["previous_cleanup"] if changed else result["cleanup"]
    assert previous["phase"] == "running" and previous["observed_at"]
    assert len(asb.keys) == 1 + int(changed)
    asb.phase = "deleted"
    assert len(snapshot.gc()["released"]) == 1 + int(changed)


@pytest.mark.parametrize("command", ["post-install", "setup-profile"])
def test_setup_preference(command, binaries, tmp_path, monkeypatch, capsys):
    from dot_bridge import post_install

    home = tmp_path / "isolated"
    home.mkdir()
    monkeypatch.setattr(install_mcp, "_account_setup", lambda *a, **k: None)
    monkeypatch.setattr(post_install, "_check_sign_in", lambda *a, **k: 10)

    def run(verb, *args):
        assert cli.main(["--json", "--codex-home", str(home), verb, *args]) == (10 if verb == "post-install" else 0)
        capsys.readouterr()

    run(command, "--no-agents-md")
    run("post-install")
    run("setup-profile")
    assert not (home / "AGENTS.md").exists()
    assert "mcp_servers.dot_bridge" in (home / "config.toml").read_text()
    assert (home / "skills/dot-bridge/SKILL.md").is_file()


def test_gateway_allowlist(tmp_path):
    from dot_bridge import gateway

    settings, _ = gateway.gateway_settings("worker", 18426, log_model_names=["public-test"], environ={})
    argv = gateway.serve_argv(settings, tmp_path)
    assert argv[argv.index("--log-model-name") + 1] == "public-test"
    assert settings.serve_settings()["log_model_names"] == ["public-test"]
    with pytest.raises(gateway.ValidationError):
        gateway.gateway_settings("worker", 18426, log_model_names=["private/path"], environ={})


def test_expiry_and_rpc_failure(manager, monkeypatch):
    from unittest.mock import Mock

    from dot_bridge import env_access as env

    worker = manager.start()["worker"]
    manager.backend.list_computers = Mock(wraps=manager.backend.list_computers)

    def connect():
        return env.open_target(manager.home, manager.backend, manager.asb, worker=worker)

    access = connect()
    access.status()
    assert not manager.backend.list_computers.called
    with monkeypatch.context() as patch:
        patch.setattr(env, "ATTACHMENT_TTL_S", 0)
        access.status()
    assert manager.backend.list_computers.call_count == 1
    access.service.status = Mock(side_effect=env.BridgeError("offline"))
    with pytest.raises(env.BridgeError):
        access.status()
    connect()
    assert manager.backend.list_computers.call_count == 2


def test_member_samples_and_timing(dispatcher):
    from test_fix22_g1 import call

    d, b = dispatcher
    member = dict(usage_known=True, status="completed", model_calls=1, input_tokens=100)
    b.ledger.read_records.return_value = [
        dict(
            member,
            plane="dot_worker",
            request_kind="spawn",
            fork_ms=800,
            input_tokens=350,
            member_usage=[member, dict(member, input_tokens=250)],
        )
    ]
    d.team._queue_samples[False].extend((400, 800))
    limits = call(d, "capabilities")["limits"]
    assert limits["fork_ms"] == dict(min=400, max=800, samples=2)
    values = limits["overhead_input_tokens"]["observed"]
    assert values["min"] == 100 and values["max"] == 250 and values["samples"] == 2


def test_thread_fill_preserves_verified_prefix():
    from unittest.mock import Mock

    from dot_bridge.errors import AuthError, BackendError, BridgeError

    first = {"items": ["one"], "cursor": "resume", "hidden_count": 1}
    fake = SimpleNamespace(resolve_dot=lambda _: ({"id": "fixture"}, None))
    for transient in (BridgeError("offline", code="upstream_unavailable"), BackendError("busy", status_code=503)):
        fake.request_json = Mock(side_effect=[first.copy(), transient])
        result = backend.DotsBackendClient.list_threads(fake, dot_name="room", limit=2, include_hidden=True)
        assert result["status"] == "partial" and result["items"] == ["one"]
        assert result["cursor"] == "resume" and result["hidden_count"] == 1
        assert result["next_call"]["arguments"] == dict(dot="room", cursor="resume", limit=2, include_hidden=True)
        fake.request_json = Mock(side_effect=transient)
        with pytest.raises(BridgeError):
            backend.DotsBackendClient.list_threads(fake, limit=2)
    for failure in (AuthError("expired"), BackendError("denied", status_code=403), {}, first.copy()):
        fake.request_json = Mock(side_effect=[first.copy(), failure])
        with pytest.raises(BridgeError):
            backend.DotsBackendClient.list_threads(fake, limit=2)


def test_opt_out_shows_unresolved_edit(tmp_path):
    path = tmp_path / "AGENTS.md"
    documentation.refresh(tmp_path)
    edited = path.read_bytes().replace(b"<!-- dot_bridge:end -->", b"edited\n<!-- dot_bridge:end -->")
    path.write_bytes(edited)
    conflict = documentation.refresh(tmp_path, no_agents_md=True)["AGENTS.md"]["problem"]
    assert conflict and path.read_bytes() == edited
    assert documentation.inspect_docs(tmp_path)["AGENTS.md"]["problem"] == conflict
    path.write_text("Personal instructions only.")
    assert "AGENTS.md" not in documentation.inspect_docs(tmp_path)


@pytest.mark.parametrize(
    "changed", ["owner", "generation", "thread_id", "compute_owner", "compute_account", "environment", "remote"]
)
def test_registry_refresh_keeps_only_the_same_target(tmp_path, changed):
    from unittest.mock import Mock

    from dot_bridge import env_access as env
    from dot_bridge import worker_plane

    registry = worker_plane.WorkerRegistry(tmp_path / ".dot_bridge" / "workers")
    key = worker_plane.key_hash("job")
    record = dict(
        environment={"mode": "managed"},
        thread_id="worker",
        generation=1,
        owner="same",
        status="active",
        turns=1,
        compute_owner="session",
        compute_account="account",
    )
    registry.update(key, lambda _: record)
    client, asb = Mock(), Mock()
    client.list_computers.return_value = {"items": []}
    asb.read_thread.return_value = {"thread": dict(id="worker", environments=[dict(environmentId="guest")])}
    access = env.open_target(tmp_path, client, asb, worker="job")
    access.service.status = Mock(return_value=dict(status="connected", phase="running"))
    access.status()
    registry.update(key, lambda r: dict(r, status="idle", turns=2, confirmed={"effort": "low"}))
    assert access.status()["phase"] == "running"
    assert asb.read_thread.call_count == 2 and client.list_computers.call_count == 1
    if changed == "remote":
        asb.read_thread.return_value["thread"]["environments"] = [dict(environmentId="other")]
        registry.update(key, lambda r: dict(r, turns=3))
    else:
        registry.update(key, lambda r: {**r, changed: "other"})
    with pytest.raises(env.BridgeError) as failure:
        access.status()
    assert failure.value.code == "environment_unverified"
    assert access.service.status.call_count == 2


@pytest.mark.parametrize("verb", ["status", "info", "exec"])
def test_refresh_replaces_hit_timings(manager, monkeypatch, verb):
    from unittest.mock import Mock

    from dot_bridge import env_access as env

    worker = manager.start()["worker"]
    now = [0.0]

    def clock():
        return now[0]

    access = env.open_target(manager.home, manager.backend, manager.asb, worker=worker, clock=clock)
    assert access.timings["attachment_reused"]

    def inventory(**kwargs):
        now[0] += 2
        return {"items": []}

    def rpc(*args, **kwargs):
        now[0] += 0.25
        return dict(status="connected", phase="running", exit_code=0, stdout="", stderr="")

    manager.backend.list_computers = Mock(side_effect=inventory)
    monkeypatch.setattr(env, "time", SimpleNamespace(time=env.time.time, monotonic=clock))
    monkeypatch.setattr(env, "ATTACHMENT_TTL_S", 0)
    setattr(access.service, "execute" if verb == "exec" else verb, rpc)
    result = access.exec(["true"]) if verb == "exec" else getattr(access, verb)()
    assert manager.backend.list_computers.call_count == 1
    assert "attachment_reused" not in result
    assert result["inventory_ms"] == result["attach_ms"] == 2000
    assert result["rpc_ms"] == 250


def test_profile_families_match_discovery_and_dispatch(profile, monkeypatch):
    import json

    from provider_harness import CATALOG, Harness

    from dot_bridge import claude
    from dot_bridge.model_aliases import project_aliases

    h = Harness(profile)

    def use(*args):
        return claude.setup(h.home, cli._build_parser().parse_args(["use", "claude", *args]))

    try:
        main, scope = (row["slug"] for row in CATALOG)
        monkeypatch.setattr(claude, "_origin", lambda home: (h.base, main))
        cache = h.home / "models_cache.json"
        cache.write_text(json.dumps(dict(models=CATALOG)))
        opts = ["--model", scope, "--claude-aliases", "recommended"]
        preview = use(*opts, "--dry-run")
        assert {p["source"] for p in h.get("/v1/models").json()["alias_patterns"].values()} == {"builtin"}
        plan = use(*opts)
        cache.write_text(json.dumps(dict(models=CATALOG[::-1])))
        for result in (preview, plan, use("--status")):
            assert result["ok"] and result["scope_model"] == scope and result["profile_sonnet"] == main
            assert result["settings"]["env"] == plan["settings"]["env"]
        patterns = h.get("/v1/models").json()["alias_patterns"]
        for family in ("sonnet", "haiku", "opus"):
            label = f"claude-{family}"
            name = label + "*"
            target = patterns[name]["model"]
            setting = plan["settings"]["env"][f"ANTHROPIC_DEFAULT_{family.upper()}_MODEL"]
            assert setting.split("@")[0] == target == project_aliases(h.home, CATALOG[::-1])[1][name]["model"]
            response = h.post("/v1/responses", dict(input="hi", model=label + "-4-5"))
            assert response.status_code == 200 and h.asb.added[-1]["model"] == target
        (h.home / ".dot_bridge/model-aliases.json").write_text(json.dumps({"claude-*": scope}))
        assert set(h.get("/v1/models").json()["alias_patterns"]) == {"claude-*"}
        assert h.post("/v1/responses", dict(input="hi", model="claude-sonnet-4-5")).status_code == 200
        assert h.asb.added[-1]["model"] == scope
        use("--rollback")
    finally:
        h.stop()


def test_preset_commits_with_settings(profile, monkeypatch):
    from dot_bridge import claude, model_aliases

    def use(*args):
        return claude.setup(profile, cli._build_parser().parse_args(["use", "claude", *args]))

    original = claude.hosts._atomic_write_text
    unlink = Path.unlink

    def no_flag_write(path, *args, **kw):
        assert path.suffix != ".flag"
        return original(path, *args, **kw)

    def no_flag_unlink(path, *args, **kw):
        assert path.suffix != ".flag"
        return unlink(path, *args, **kw)

    monkeypatch.setattr(claude.hosts, "_atomic_write_text", no_flag_write)
    monkeypatch.setattr(Path, "unlink", no_flag_unlink)
    preset = ["--claude-aliases", "recommended"]
    assert use(*preset)["changed"] and model_aliases.claude_preset(profile)
    assert use("--status")["status"] == "managed"
    assert not use(*preset)["changed"]
    assert use("--rollback")["changed"] and not model_aliases.claude_preset(profile)
    assert use()["changed"] and not model_aliases.claude_preset(profile)
    assert use("--status")["status"] == "managed"


@pytest.mark.parametrize("restore", [False, True])
def test_preset_journal_interruption(profile, monkeypatch, restore):
    from dot_bridge import claude, model_aliases

    def use(*args):
        return claude.setup(profile, cli._build_parser().parse_args(["use", "claude", *args]))

    preset = ["--claude-aliases", "recommended"]
    if restore:
        use(*preset)
    args = ["--rollback"] if restore else preset
    save = claude._save_backup

    def interrupt(record, data):
        if data is None or "phase" not in data:
            raise OSError("interrupted final commit")
        save(record, data)

    with monkeypatch.context() as m:
        m.setattr(claude, "_save_backup", interrupt)
        with pytest.raises(OSError, match="interrupted final commit"):
            use(*args)
    assert model_aliases.claude_preset(profile) is restore
    assert not use("--status")["ok"]
    use(*args)
    assert model_aliases.claude_preset(profile) is not restore
    assert use("--status")["status"] == ("unmanaged" if restore else "managed")


def test_preset_scopes_share_targets_until_last_rollback(profile):
    import json

    from dot_bridge import claude, model_aliases

    def use(*options):
        return claude.setup(profile, cli._build_parser().parse_args(["use", "claude", *options]))

    cache = profile / "models_cache.json"
    rows = json.loads(cache.read_bytes())["models"]
    rows.insert(1, dict(rows[1], slug="alternate", max_context_window=4096))
    cache.write_text(json.dumps({"models": rows}))
    preset = ["--claude-aliases", "recommended"]
    alternate = ["--isolated-config", str(profile / "other")]
    assert use(*preset)["settings"]["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "fast@low"
    rows[1]["max_context_window"] = 200000
    cache.write_text(json.dumps({"models": rows}))
    second = use(*alternate, *preset, "--model", "fast")
    assert second["scope_model"] == "fast" and second["profile_sonnet"] == "main"
    use("--rollback")
    assert use(*alternate, "--status")["ok"]
    patterns = model_aliases.project_aliases(profile, rows)[1]
    assert patterns["claude-haiku*"]["model"] == "fast"
    use(*alternate, "--rollback")
    assert not model_aliases.project_aliases(profile, rows)[1]


def test_recommended_family_with_picker_suffix_reads_catalog_once(tmp_path, monkeypatch):
    from provider_harness import Harness, WORKER_CATALOG
    from test_fix22_g4 import BODY, COUNT, VERSION

    gateway = Harness(tmp_path, claude_aliases="recommended")
    gateway.bundle.backend.get_wham_models.return_value = {"models": WORKER_CATALOG}
    handler = gateway.server.RequestHandlerClass
    catalog = handler._catalog_rows
    requests = []

    def read_catalog(self, principal, ctx, bundle, model):
        requests.append(model)
        return catalog(self, principal, ctx, bundle, model)

    monkeypatch.setattr(handler, "_catalog_rows", read_catalog)
    try:
        response = gateway.post(COUNT, dict(BODY, model="claude-haiku-4-5-max"), VERSION)
        assert response.status_code == 200, response.text
        assert requests == ["claude-haiku-4-5-max"]
    finally:
        gateway.stop()
