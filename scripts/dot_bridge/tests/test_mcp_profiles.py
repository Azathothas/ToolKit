import hashlib

import pytest

from dot_bridge.errors import ValidationError
from dot_bridge.mcp_stdio import McpDispatcher, _wire_json
from dot_bridge.profiles import ProfileContext, ProfileInfo, selected_profiles


def test_selection_pins_distinct_homes_without_opening_them(tmp_path):
    ctx = ProfileContext(
        "base",
        tmp_path,
        "test",
        discovered=(
            ProfileInfo("a", tmp_path / "one", aliases=("alias",)),
            ProfileInfo("b", tmp_path / "two"),
        ),
    )
    chosen = selected_profiles(ctx, "alias,b")
    assert list(chosen) == ["alias", "b"]
    assert chosen["alias"].locked_codex_home == tmp_path / "one"
    assert not chosen["alias"].allow_cross_profile
    assert not list(tmp_path.iterdir())
    for bad in ("a,alias", "a,auto", "missing", "a,", ""):
        with pytest.raises(ValidationError):
            selected_profiles(ctx, bad)


@pytest.mark.parametrize(
    ("credits", "digest"),
    [
        (False, "9207a1b9da36481286d2ec6cd2509797b7cfbbff079600c2cb72604436fd9d82"),  # PinnedSha256
        (True, "2890819f6f5f8f96e49dfd3a45b724ed0f3f53509ef592d644833c241dc26c8a"),  # PinnedSha256
    ],
)
def test_single_home_discovery_bytes(tmp_path, credits, digest):
    server = McpDispatcher(ProfileContext("test", tmp_path, "test"), allow_codex_credits=credits)
    assert hashlib.sha256(_wire_json(server._handle_tools_list()).encode()).hexdigest() == digest
    server.close()


def multi(tmp_path, count, **options):
    from test_fix_f import codex_bundle

    profiles = {}
    made = []
    for i in range(count):
        label = f"p{i}"
        home = tmp_path / label
        home.mkdir(exist_ok=True)
        profiles[label] = ProfileContext(label, home, "test")

    def clients(profile):
        made.append(profile.name)
        return codex_bundle()

    return McpDispatcher(
        profiles["p0"], profiles=profiles, client_factory=clients, allow_codex_credits=True, **options
    ), made


def invoke(server, action, **args):
    from test_fix_f import tool

    return tool(server, action, **args)["structuredContent"]


def settle(server):
    for team in server._http_teams.copy().values():
        with team.lock:
            threads = [job[1] for job in team.jobs.values()]
        for thread in threads:
            thread.join(6)
            assert not thread.is_alive()


@pytest.mark.parametrize("count", [2, 4])
def test_lifecycle_and_once_only_delivery(tmp_path, count):
    server, made = multi(tmp_path, count)
    try:
        props = server._handle_tools_list()["tools"]
        spawn = next(t for t in props if t["name"] == "worker_spawn")
        assert spawn["inputSchema"]["properties"]["profile"]["default"] == "auto"
        assert not made and not server._http_teams
        for i in range(count):
            label, name = f"p{i}", f"work{i}"
            receipt = invoke(server, "spawn", backend="codex", profile=label, name=name, prompt=label)
            assert receipt["profile"] == label and receipt["profile_reason"] == "explicit profile", receipt
            assert made == list(server.profiles)[: i + 1]
        settle(server)
        duplicate = invoke(server, "spawn", profile="p0", name="work1", prompt="another task", backend="codex")
        assert duplicate["code"] == "name_in_use"
        expected = {(f"work{i}", f"p{i}") for i in range(count)}
        for action, field in (("list", "agents"), ("wait", "ready")):
            out = invoke(server, action)
            assert {(r["name"], r["profile"]) for r in out[field]} == expected, out
        assert invoke(server, "wait", timeout=0)["ready"] == []
        assert invoke(server, "result", name="work1")["text"].endswith("p1")
        assert invoke(server, "send", name="work1", message="again")["profile"] == "p1"
        settle(server)
        named = invoke(server, "wait", names=["work0", "work1"], timeout=0)
        assert named["ready"][0]["profile"] == "p1"
        assert named["worker_profiles"] == {"work0": "p0", "work1": "p1"}
        assert invoke(server, "close", name="work1")["profile"] == "p1"
    finally:
        server.close()


def test_durable_key_and_ambiguous_names(tmp_path):
    server, _ = multi(tmp_path, 2)
    args = dict(name="work", backend="codex", prompt="reply", request_key="stable")
    try:
        first = invoke(server, "spawn", **args)
        settle(server)
    finally:
        server.close()
    server, _ = multi(tmp_path, 2)
    try:
        again = invoke(server, "spawn", **args)
        assert again["profile"] == first["profile"] and again.get("profile_reason") == "request_key", again
        assert again["generation_id"] == first["generation_id"]
        other = server.profiles["p1"]
        from test_fix_f import codex_bundle

        single = McpDispatcher(other, client_factory=lambda _: codex_bundle(), allow_codex_credits=True)
        try:
            invoke(single, "spawn", backend="codex", name="work", prompt="private")
            invoke(single, "wait", timeout=3)
            ambiguous = invoke(server, "result", name="work")
            assert "Supply profile" in ambiguous["error"]
            assert invoke(server, "result", name="work", profile="p0")["profile"] == "p0"
        finally:
            single.close()
        adopted = invoke(server, "adopt", name="work", profile="p0")
        assert adopted.get("generation_id") == first["generation_id"], adopted
    finally:
        server.close()


@pytest.mark.parametrize(
    ("field", "worse", "reason"),
    [
        ("ready", False, "account ready"),
        ("managed_free", False, "free managed slot"),
        ("estimate", 95, "more estimated Dot window remaining"),
        ("queued", 3, "fewer running or queued workers"),
        ("running", 2, "fewer running or queued workers"),
    ],
)
def test_auto_prefers_capacity(tmp_path, monkeypatch, field, worse, reason):
    server, _ = multi(tmp_path, 4)

    def observation(profile, ctx, managed):
        row = dict(profile=profile.name, ready=True, managed_free=True, estimate=10, queued=0, running=0)
        if profile.name != "p2":
            row[field] = worse
        return row

    monkeypatch.setattr(server.router, "observation", observation)
    assert server.router._choose(list(server.profiles), dict(environment="managed"), None) == ("p2", reason)


def test_only_a_proven_pre_admission_limit_retries(tmp_path, monkeypatch):
    from dot_bridge import dot_limits
    from dot_bridge.errors import BridgeError
    from dot_bridge import machine_workers

    server, _ = multi(tmp_path, 4)
    attempts = []

    def service(team, action, args, ctx, **kwargs):
        attempts.append(ctx.profile_ctx.name)
        if len(attempts) != 3:
            exc = BridgeError("Refused", code=dot_limits.WORKER)
            exc.before_dispatch = args["name"] == "safe"
            raise exc
        return {"name": args["name"]}

    monkeypatch.setattr(machine_workers, "call", service)
    try:
        reply = invoke(server, "spawn", name="safe", prompt="task")
        assert attempts == ["p0", "p1", "p2"] and reply["profile"] == "p2"
        reply = invoke(server, "spawn", name="uncertain", prompt="task")
        assert reply["code"] == dot_limits.WORKER and attempts[-1] == "p3" and len(attempts) == 4
    finally:
        server.close()


def test_a_missing_sign_in_leaves_other_profiles_usable(tmp_path):
    from dot_bridge.auth import AuthManager
    from test_fix_f import codex_bundle

    server, _ = multi(tmp_path, 2)

    def clients(profile):
        bundle = codex_bundle()
        if profile.name == "p0":
            bundle.backend.auth = AuthManager(profile.codex_home)
        return bundle

    server._client_factory = clients
    try:
        assert invoke(server, "spawn", profile="p0", name="job", prompt="work")["code"] == "auth_error"
        assert (
            invoke(server, "spawn", profile="p1", backend="codex", name="job", prompt="work")["profile_reason"]
            == "explicit profile"
        )
        settle(server)
        assert invoke(server, "wait", timeout=0)["ready"][0]["profile"] == "p1"
    finally:
        server.close()


@pytest.mark.parametrize(("tool_set", "create_tool"), [(None, "worker_spawn"), ("compute", "compute_up")])
def test_installed_entry_runs_stdio_and_survives_repair(tmp_path, monkeypatch, tool_set, create_tool):
    import io
    import json
    import sys
    import tomllib
    from dot_bridge.cli import main
    from dot_bridge.install_mcp import update_codex_config
    from dot_bridge.hosts import install_claude
    from dot_bridge.profiles import resolve_profile

    config = tmp_path / "profiles.json"
    config.write_text(
        json.dumps(
            {"profiles": {"a": {"codexHomeDir": str(tmp_path / "one")}, "b": {"codexHomeDir": str(tmp_path / "two")}}}
        )
    )
    home = tmp_path / "client"
    home.mkdir()
    flags = ["--tool-set", tool_set] if tool_set else []
    assert main(["--config", str(config), "--codex-home", str(home), "install-mcp", "--profiles", "a,b", *flags]) == 0

    def entry():
        return tomllib.loads((home / "config.toml").read_text())["mcp_servers"]["dot_bridge"]["args"]

    argv = entry()
    assert argv[argv.index("--profiles") + 1] == "a,b"
    update_codex_config(home, bootstrap=True)
    assert entry() == argv

    ctx = resolve_profile(codex_home=home, config_path=config)
    preview = install_claude(ctx, "claude-desktop", tmp_path / "desktop", "user", tool_set, False, True, profiles="a,b")
    assert preview["entry"]["args"][-len(argv) :] == argv
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"id":1,"method":"tools/list"}\n'))
    assert main(argv) == 0
    listing = json.loads(output.getvalue())["result"]["tools"]
    spawn = next(t for t in listing if t["name"] == create_tool)
    assert spawn["inputSchema"]["properties"]["profile"]["enum"] == ["auto", "a", "b"]
    assert not (tmp_path / "one").exists() and not (tmp_path / "two").exists()


def test_managed_selection_never_reconciles_a_remote_reservation(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge.mcp_stdio import CallContext
    from threading import Event

    server, _ = multi(tmp_path, 2)
    ctx = CallContext(None, None, Event(), lambda *_: None, server.profiles["p0"])
    team = server._agent_team(ctx)
    team.root.mkdir(parents=True)

    def reconcile(*args):
        pytest.fail("choosing a profile asked the live pool to reconcile a reservation")

    monkeypatch.setattr(team, "_pool", SimpleNamespace(managed_slot_busy=reconcile))
    assert server.router.observation(ctx.profile_ctx, ctx, True)["managed_free"]


def test_credit_preflight_fails_over_before_submission(tmp_path):
    from test_fix_f import codex_bundle

    server, _ = multi(tmp_path, 2)

    def clients(profile):
        bundle = codex_bundle()
        if profile.name == "p0":
            bundle.quota.preflight.return_value = {"allowed": False}
        return bundle

    server._client_factory = clients
    try:
        receipt = invoke(server, "spawn", name="job", prompt="task", backend="codex")
        assert receipt["profile"] == "p1" and receipt.get("generation_id"), receipt
        settle(server)
    finally:
        server.close()


def test_failed_flush_returns_every_profiles_results_to_wait(tmp_path, monkeypatch):
    from dot_bridge import mcp_profiles
    from dot_bridge.agents import wait_delivery

    # The subject is the delivery. A busy computer can need more than the usual limit for one read.
    monkeypatch.setattr(mcp_profiles, "PROFILE_READ_SECONDS", 20)
    server, _ = multi(tmp_path, 2)
    try:
        for label in server.profiles:
            invoke(server, "spawn", profile=label, name=label, prompt=label, backend="codex")
        settle(server)
        with wait_delivery():
            before = invoke(server, "wait", timeout=0)["ready"]
        after = invoke(server, "wait", timeout=0)["ready"]
        assert len(before) == len(after) == 2
        assert {(r["profile"], r["turn"]) for r in before} == {(r["profile"], r["turn"]) for r in after}
        assert invoke(server, "wait", timeout=0)["ready"] == []
    finally:
        server.close()


def test_dot_limit_and_capabilities_use_each_homes_own_evidence(tmp_path, monkeypatch):
    import json
    from conftest import write_auth_json
    from test_fix29_m4b import typed
    from test_qa_blind_fixes import make_bundle, answer_script
    from test_worker_plane import FakeAsb
    from test_fix_f import tool
    from dot_bridge import dot_limits
    from dot_bridge.analytics import AnalyticsLedger

    server, _ = multi(tmp_path, 4)
    made = []

    def clients(profile):
        made.append(profile.name)
        service = FakeAsb()
        answer_script(service)
        return make_bundle(service)

    server._client_factory = clients
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    for name in ("p0", "p1", "p2"):
        write_auth_json(server.profiles[name].codex_home, user_id=name)
    home = server.profiles["p0"].codex_home
    dot_limits.remember_worker(home, typed("Try again in 10 minutes."))
    ledger = AnalyticsLedger(server.profiles["p1"].codex_home)
    ledger.record_turn(profile="p1", plane="worker", status="completed", usage={"input_tokens": 50000000})
    try:
        summary = tool(server, "capabilities", slot_only=True)
        profiles = summary["structuredContent"]["profiles"]
        assert "managed_slot" in summary["structuredContent"]
        assert [row["ready"] for row in profiles] == [False, True, True, False], profiles
        assert profiles[0]["limited_until"] and profiles[1]["estimate"] > 0
        assert made == ["p0"]
        lines = summary["content"][0]["text"].splitlines()
        assert [json.loads(line)["profile"] for line in lines[:4]] == list(server.profiles)
        receipt = invoke(server, "spawn", name="job", prompt="work")
        assert receipt["profile"] == "p2" and receipt.get("generation_id"), receipt
        settle(server)
        assert made == ["p0", "p2"]
        assert invoke(server, "result", name="job")["status"] == "completed"
    finally:
        server.close()


def test_a_cold_registry_does_not_start_an_unrelated_team(tmp_path):
    import json

    server, made = multi(tmp_path, 2)
    root = server.profiles["p0"].codex_home / ".dot_bridge" / "agents"
    root.mkdir(parents=True)
    (root / "legacy.json").write_text(json.dumps({"name": "another", "helpers": ["another"]}))
    try:
        invoke(server, "spawn", profile="p1", backend="codex", name="work", prompt="run")
        assert [key[0] for key in server._http_teams] == [server.profiles["p1"].codex_home]
        assert made == ["p1"]
        settle(server)
    finally:
        server.close()


def test_retry_after_lost_admission_reply_stays_on_first_home(tmp_path, monkeypatch):
    from dot_bridge import machine_workers
    from dot_bridge.errors import BridgeError

    calls = []

    def uncertain(team, action, args, ctx, **kwargs):
        calls.append(ctx.profile_ctx.name)
        raise BridgeError("Admission status is uncertain.", code="worker_failed")

    monkeypatch.setattr(machine_workers, "call", uncertain)
    args = dict(name="work", prompt="task", request_key="repeat")
    server, _ = multi(tmp_path, 2)
    try:
        server.router.last_used["p0"] = 1
        assert invoke(server, "spawn", **args)["code"] == "worker_failed"
    finally:
        server.close()
    server, _ = multi(tmp_path, 2)
    try:
        reply = invoke(server, "spawn", **args)
        assert reply["profile_reason"] == "request_key" and calls == ["p1", "p1"]
    finally:
        server.close()


def test_full_tool_set_scopes_dot_tools_and_explains_deferred_leases(tmp_path):
    from test_mcp_compute import call

    server, made = multi(tmp_path, 2, tool_set="full")
    try:
        # Account-wide cleanup is deferred until the caller selects its home.
        out, failed = call(server, "compute_reap")
        assert failed and "needs a profile" in out["error"]
        assert made == []
    finally:
        server.close()


def test_full_tool_set_scopes_dot_tools_and_exposes_profile_leases(tmp_path):
    from unittest.mock import Mock
    from test_fix_f import codex_bundle

    server, _ = multi(tmp_path, 2, tool_set="full")
    made = []

    def clients(profile):
        made.append(profile.name)
        bundle = codex_bundle()
        bundle.backend.list_dots = Mock(return_value=[])
        return bundle

    server._client_factory = clients
    try:
        specs = {t["name"]: t for t in server._handle_tools_list()["tools"]}
        for name in ("compute_up", "env_start"):
            assert specs[name]["inputSchema"]["properties"]["profile"]["default"] == "auto"
        assert specs["compute_down"]["inputSchema"]["properties"]["profile"]["enum"] == ["p0", "p1"]
        server.handle_message(
            {"id": 5, "method": "tools/call", "params": {"name": "dot_list", "arguments": {"profile": "p1"}}}
        )
        assert made == ["p1"]
        response = server.handle_message({"id": 6, "method": "tools/list"}, http_client=("test", "1"))
        assert "stdio" in response["error"]["message"]
    finally:
        server.close()


def test_failed_account_releases_its_own_wait_reservation(tmp_path, monkeypatch):
    from dot_bridge import machine_workers
    from dot_bridge.agents import on_delivery
    from dot_bridge.errors import BridgeError

    server, _ = multi(tmp_path, 2)
    delivered = {}

    def observe(team, action, args, ctx, **kwargs):
        label = ctx.profile_ctx.name
        on_delivery(lambda success: delivered.update({label: success}))
        if label == "p0":
            raise BridgeError("Unreadable worker registry.", code="invalid_registry")
        return dict(ready=[dict(name="work", status="completed", text="answer", turn=1)], pending=[], agents=[])

    monkeypatch.setattr(machine_workers, "call", observe)
    try:
        result = invoke(server, "wait", timeout=0)
        assert result["ready"][0]["profile"] == "p1"
        assert result["profile_errors"] == {"p0": "invalid_registry"}
        assert delivered == {"p0": False, "p1": True}
    finally:
        server.close()


def test_two_servers_cannot_admit_the_same_worker_twice(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from dot_bridge import machine_workers

    first, _ = multi(tmp_path, 2)
    second, _ = multi(tmp_path, 2)
    entered, release = Event(), Event()
    original = machine_workers.call

    def slow_admission(team, action, args, ctx, **kw):
        if ctx.profile_ctx.name == "p0" and action == "spawn":
            entered.set()
            assert release.wait(5)
        return original(team, action, args, ctx, **kw)

    monkeypatch.setattr(machine_workers, "call", slow_admission)
    try:
        with ThreadPoolExecutor(2) as pool:
            options = dict(name="job", prompt="task", backend="codex")
            one = pool.submit(invoke, first, "spawn", profile="p0", **options)
            assert entered.wait(3)
            two = pool.submit(invoke, second, "spawn", profile="p1", **options)
            try:
                two.result(timeout=0.3)
            except TimeoutError:
                pass
            finally:
                release.set()
            assert one.result().get("generation_id")
            assert two.result().get("code") == "name_in_use"
        settle(first)
    finally:
        first.close()
        second.close()


def test_key_remembers_explicit_home_and_worker_across_client_entries(tmp_path, monkeypatch):
    from dataclasses import replace
    from dot_bridge import machine_workers
    from dot_bridge.errors import BridgeError

    first, _ = multi(tmp_path, 2)
    second, _ = multi(tmp_path, 2)
    second.router.route_context = replace(second.profile_ctx, codex_home=tmp_path / "client")
    calls = []

    def no_receipt(team, action, args, ctx, **kw):
        calls.append(ctx.profile_ctx.name)
        raise BridgeError("Receipt unavailable.", code="worker_failed")

    monkeypatch.setattr(machine_workers, "call", no_receipt)
    args = dict(prompt="task", request_key="key", backend="codex")
    try:
        assert invoke(first, "spawn", name="job", profile="p1", **args)["code"] == "worker_failed"
        replay = invoke(second, "spawn", name="job", **args)
        assert replay["profile_reason"] == "request_key" and calls == ["p1", "p1"]
        assert invoke(second, "spawn", name="different", **args)["code"] == "request_key_conflict"
        assert invoke(second, "spawn", name="job", profile="p0", **args).get("error")
        assert calls == ["p1", "p1"]
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("action", ["spawn", "list", "wait"])
def test_slow_profile_does_not_hold_up_healthy_profile(tmp_path, monkeypatch, action):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from dot_bridge import machine_workers
    from dot_bridge.agents import on_delivery

    server, _ = multi(tmp_path, 2)
    entered, release, rolled_back = Event(), Event(), Event()
    observation = server.router.observation

    def slow(profile, *args):
        if profile.name == "p0":
            entered.set()
            release.wait(4)
        return observation(profile, *args)

    def respond(team, method, args, ctx, **kw):
        if method != "spawn" and ctx.profile_ctx.name == "p0":
            entered.set()
            release.wait(4)
            on_delivery(lambda success: None if success else rolled_back.set())
        return {"ready": [{"name": "job", "status": "completed"}], "agents": [{"name": "job"}]}

    monkeypatch.setattr(server.router, "observation", slow)
    monkeypatch.setattr(machine_workers, "call", respond)
    args = dict(name="job", prompt="work", backend="codex") if action == "spawn" else {}
    try:
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(invoke, server, action, **args)
            try:
                assert entered.wait(1)
                reply = result.result(timeout=1.5)
                if action == "spawn":
                    assert reply["profile"] == "p1"
                else:
                    assert [r["profile"] for r in reply["agents"]] == ["p1"]
                    assert reply["profile_errors"]["p0"] == "busy"
            finally:
                release.set()
            if action != "spawn":
                assert rolled_back.wait(2)
    finally:
        server.close()


def test_auto_reports_ties_and_a_single_candidate(tmp_path):
    server, _ = multi(tmp_path, 2)
    try:
        labels = list(server.profiles)
        args = dict(backend="codex")
        assert server.router._choose(labels, args, None) == ("p0", "profile order")
        assert server.router._choose(["p1"], args, None) == ("p1", "only candidate")
    finally:
        server.close()


def test_auto_routes_around_a_locked_registry(tmp_path):
    from filelock import FileLock

    server, _ = multi(tmp_path, 2)
    try:
        root = server.profiles["p0"].codex_home / ".dot_bridge" / "agents"
        root.mkdir(parents=True)
        with FileLock(str(root / "team.lock")):
            receipt = invoke(server, "spawn", name="job", prompt="work", backend="codex")
            assert receipt["profile"] == "p1" and receipt["profile_reason"] == "registry available"
            settle(server)
    finally:
        server.close()


@pytest.mark.parametrize(
    "tool_set,advertised", [("workers", "worker_list"), ("compute", "compute_list"), ("full", "env_start")]
)
def test_doctor_can_probe_installed_profile_entry(two_profiles_env, monkeypatch, tool_set, advertised):
    import json
    import subprocess
    from dot_bridge import install_mcp

    home = two_profiles_env["alpha"]
    config = install_mcp.cg_profiles_config_path(None)
    entry = install_mcp.build_mcp_server_entry(home, profiles="alpha,beta", profile_config=config, tool_set=tool_set)
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout="\n".join(
                map(
                    json.dumps,
                    [
                        {"id": 1, "result": {"protocolVersion": "test"}},
                        {"id": 2, "result": {"tools": [{"name": advertised}]}},
                    ],
                )
            ),
        )

    monkeypatch.setattr(install_mcp.subprocess, "run", run)
    status = install_mcp.inspect_server(entry, home, probe=True)
    assert status["reachable"] is True and len(calls) == 1
    extra = dict(entry, args=[*entry["args"], "--enable-destructive-tools"])
    assert "probe_skipped" in install_mcp.inspect_server(extra, home, probe=True)
    assert len(calls) == 1


def test_load_counts_only_unfinished_batch_members(tmp_path):
    import json
    from filelock import FileLock

    server, _ = multi(tmp_path, 2)
    try:
        profile = server.profiles["p0"]
        root = profile.codex_home / ".dot_bridge" / "agents"
        root.mkdir(parents=True)
        owner = "1" * 32
        helpers = [f"work{i}" for i in range(8)]
        row = dict(
            name="batch",
            owner=owner,
            status="running",
            helpers=helpers,
            inflight={"1": helpers},
            partial_batch=dict(turn=1, parts=dict.fromkeys(helpers[:-2], "done")),
            assignment_status={helpers[-1]: {"stage": "queue"}},
            pending_turns={"2": [helpers[0]]},
        )
        (root / "batch.json").write_text(json.dumps(row))
        with FileLock(str(root / (owner + ".owner"))):
            seen = server.router.observation(profile, None, False)
            assert (seen["running"], seen["queued"]) == (1, 2)
    finally:
        server.close()


def test_auto_uses_the_sign_in_status_it_just_reported(tmp_path):
    from conftest import write_auth_json

    server, _ = multi(tmp_path, 2)
    try:
        (server.profiles["p0"].codex_home / "auth.json").write_text("{}")
        write_auth_json(server.profiles["p1"].codex_home)
        rows = invoke(server, "capabilities", slot_only=True)["profiles"]
        assert [r["ready"] for r in rows] == [False, True]
        assert server.router._choose(list(server.profiles), {}, None)[0] == "p1"
    finally:
        server.close()


def test_retry_after_definite_refusals_can_use_a_recovered_home(tmp_path, monkeypatch):
    from dot_bridge import machine_workers
    from dot_bridge.agents import AdmissionLimit

    args = dict(name="job", prompt="task", request_key="repeat", backend="codex")
    attempts = []
    recovered = False

    def admit(team, action, arguments, ctx, **kw):
        label = ctx.profile_ctx.name
        attempts.append(label)
        if recovered and label == "p0":
            return {"name": "job"}
        raise AdmissionLimit("Capacity unavailable.", code="busy")

    monkeypatch.setattr(machine_workers, "call", admit)
    first, _ = multi(tmp_path, 2)
    try:
        assert invoke(first, "spawn", **args)["code"] == "busy"
    finally:
        first.close()
    recovered = True
    second, _ = multi(tmp_path, 2)
    try:
        assert invoke(second, "spawn", **args).get("name") == "job"
        assert attempts == ["p0", "p1", "p0"]
    finally:
        second.close()


@pytest.mark.parametrize("stage", ["team", "client"])
def test_slow_profile_initialization_does_not_block_other_spawns(tmp_path, monkeypatch, stage):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from dot_bridge.agents import AgentTeam

    server, _ = multi(tmp_path, 2)
    entered, release = Event(), Event()

    def delay(home):
        if home == server.profiles["p0"].codex_home:
            entered.set()
            assert release.wait(5)

    if stage == "team":
        init = AgentTeam.__init__

        def build(self, home, *args, **kw):
            delay(home)
            init(self, home, *args, **kw)

        monkeypatch.setattr(AgentTeam, "__init__", build)
    else:
        factory = server._client_factory

        def build_client(profile):
            delay(profile.codex_home)
            return factory(profile)

        server._client_factory = build_client
    try:
        with ThreadPoolExecutor(2) as pool:

            def spawn(i):
                args = dict(profile=f"p{i}", name=f"job{i}", prompt="work", backend="codex")
                response = server.handle_message(
                    dict(id=i, method="tools/call", params=dict(name="worker_spawn", arguments=args))
                )
                return response["result"]["structuredContent"]

            one = pool.submit(spawn, 0)
            try:
                assert entered.wait(2)
                assert pool.submit(spawn, 1).result(timeout=1)["profile"] == "p1"
            finally:
                release.set()
            assert one.result()["profile"] == "p0"
        settle(server)
    finally:
        server.close()


def test_concurrent_auto_spawns_share_pending_capacity_reads(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from dot_bridge import mcp_profiles

    server, _ = multi(tmp_path, 2)
    # Both spawns must have selected their futures before either observation completes.
    pending = Barrier(4, timeout=10)
    observation = server.router.observation
    wait = mcp_profiles.wait
    calls = []

    def sample(profile, *args):
        calls.append(profile.name)
        pending.wait()
        return observation(profile, *args)

    def wait_for_reads(futures, **kwargs):
        if kwargs.get("return_when") == mcp_profiles.FIRST_COMPLETED:
            pending.wait()
        return wait(futures, **kwargs)

    monkeypatch.setattr(server.router, "observation", sample)
    monkeypatch.setattr(mcp_profiles, "wait", wait_for_reads)

    def spawn(i):
        args = dict(name=f"work{i}", prompt="task", backend="codex")
        msg = dict(id=i, method="tools/call", params=dict(name="worker_spawn", arguments=args))
        reply = server.handle_message(msg)
        assert "result" in reply, reply
        return reply["result"]["structuredContent"]

    try:
        with ThreadPoolExecutor(2) as pool:
            receipts = list(pool.map(spawn, (1, 2)))
            assert all(receipt.get("generation_id") for receipt in receipts)
            assert {r["profile"] for r in receipts} == set(server.profiles)
        assert sorted(calls) == sorted(server.profiles)
        settle(server)
    finally:
        server.close()


def test_unmeasured_window_is_reported_as_unmeasured(tmp_path, monkeypatch):
    server, _ = multi(tmp_path, 2)
    try:

        def observe(profile, *args):
            return dict(
                profile=profile.name,
                ready=True,
                managed_free=True,
                estimate=None if profile.name == "p0" else 20,
                running=0,
                queued=0,
            )

        monkeypatch.setattr(server.router, "observation", observe)
        assert server.router._choose(list(server.profiles), {}, None) == ("p0", "no current usage estimate")
    finally:
        server.close()


def test_aggregate_list_keeps_profile_cleanup_advice(tmp_path, monkeypatch):
    from dot_bridge import machine_workers

    server, _ = multi(tmp_path, 2)

    def report(team, action, args, ctx, **kw):
        return dict(agents=[], server_version="fixture", fork_cleanup=[dict(name="job")])

    monkeypatch.setattr(machine_workers, "call", report)
    try:
        receipt = invoke(server, "list")
        assert receipt.get("server_version") == "fixture"
        assert all(receipt["profile_details"][p]["fork_cleanup"] == [dict(name="job")] for p in server.profiles)
    finally:
        server.close()


def test_text_wait_reports_the_home_missing_from_a_partial_answer(tmp_path, monkeypatch):
    from dot_bridge import machine_workers
    from dot_bridge.errors import BridgeError
    from test_fix_f import tool

    server, _ = multi(tmp_path, 2)

    def observe(team, method, args, ctx, **kw):
        if ctx.profile_ctx.name == "p0":
            raise BridgeError("Unavailable.", code="busy")
        return dict(ready=[dict(name="job", turn=1, status="completed", text="done")])

    monkeypatch.setattr(machine_workers, "call", observe)
    try:
        reply = tool(server, "wait", timeout=0)
        text = "\n".join(block["text"] for block in reply["content"])
        assert "p0" in text and "busy" in text and "done" in text
    finally:
        server.close()


def test_unreadable_registry_cannot_confirm_a_new_worker_name(tmp_path, monkeypatch):
    from dot_bridge import machine_workers
    from unittest.mock import Mock

    server, _ = multi(tmp_path, 2)
    dispatch = Mock(return_value={"name": "job"})
    monkeypatch.setattr(machine_workers, "call", dispatch)
    root = server.profiles["p0"].codex_home / ".dot_bridge" / "agents"
    root.mkdir(parents=True)
    (root / ("0" * 64 + ".json")).write_text("{")
    try:
        assert invoke(server, "spawn", name="job", prompt="task", profile="p1").get("code") == "invalid_registry"
        dispatch.assert_not_called()
    finally:
        server.close()


def test_busy_route_key_has_a_bounded_refusal(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from filelock import FileLock
    from dot_bridge import mcp_profiles

    server, _ = multi(tmp_path, 2)
    args = dict(name="job", prompt="task", backend="codex", request_key="key")
    try:
        first = invoke(server, "spawn", **args)
        settle(server)
        assert first.get("generation_id")
        folder = tmp_path / ".dot_bridge" / "mcp-routes"
        # Windows removes a lock file at its release, so name it after the binding.
        pin = next(p for p in folder.glob("set-*") if p.suffix != ".lock")
        pin_lock = pin.with_name(pin.name + ".lock")
        monkeypatch.setattr(mcp_profiles, "ADMISSION_LOCK_SECONDS", 0.1, raising=False)
        finished = threading.Event()
        with ThreadPoolExecutor(1) as pool:
            with FileLock(str(pin_lock)):
                retry = pool.submit(invoke, server, "spawn", **args)
                retry.add_done_callback(lambda _: finished.set())
                assert finished.wait(0.8)
                assert retry.result()["code"] == "busy"
        assert invoke(server, "spawn", **args)["generation_id"] == first["generation_id"]
    finally:
        server.close()


def test_multi_profile_handshake_has_the_worker_spec_stamp(tmp_path):
    from dot_bridge.agents import AgentTeam

    server, _ = multi(tmp_path, 2)
    try:
        info = server.handle_message(dict(id=1, method="initialize", params={}))["result"]["serverInfo"]
        assert info.get("server_version") and info["server_version"] == AgentTeam.version_info()["server_version"]
        assert not server._http_teams
    finally:
        server.close()


def test_stalled_name_lookup_refuses_before_admission(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import Mock
    from dot_bridge import machine_workers

    server, _ = multi(tmp_path, 2)
    entered, release = threading.Event(), threading.Event()
    find = server.router._registry_team

    def stalled(profile, *args):
        if profile.name == "p0":
            entered.set()
            assert release.wait(4)
        return find(profile, *args)

    dispatch = Mock(return_value={})
    monkeypatch.setattr(server.router, "_registry_team", stalled)
    monkeypatch.setattr(machine_workers, "call", dispatch)
    try:
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(invoke, server, "spawn", profile="p1", name="job", prompt="task")
            try:
                assert entered.wait(1)
                assert pending.result(timeout=1)["code"] == "busy"
                dispatch.assert_not_called()
            finally:
                release.set()
    finally:
        server.close()


@pytest.mark.parametrize("settings", ["common", "different", "explicit"])
def test_stdio_uses_only_wire_settings_shared_by_selected_profiles(two_profiles_env, tmp_path, monkeypatch, settings):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from dot_bridge import cli, wire

    def write(home, value):
        path = home / ".dot_bridge" / wire.WIRE_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": 1, "asb": {"originator": value}}))
        return path

    launch = tmp_path / "launch"
    write(launch, "launch-only")
    labels = [key for key in two_profiles_env if key != "config"]
    homes = [two_profiles_env[key] for key in labels]
    write(homes[0], "common")
    write(homes[1], "common" if settings == "common" else "distinct")
    monkeypatch.delenv(wire.ENV_WIRE_FILE, raising=False)
    if settings == "explicit":
        monkeypatch.setenv(wire.ENV_WIRE_FILE, str(write(tmp_path / "shared", "explicit")))
    observed = []

    def serve(dispatcher):
        try:
            for profile in dispatcher.profiles.values():
                observed.append(dispatcher._get_clients(profile).asb.originator)
            write(homes[0], "edited")
            with ThreadPoolExecutor(1) as pool:
                observed.append(pool.submit(lambda: wire.reload().value("asb.originator")).result())
            return 0
        finally:
            dispatcher.close()

    monkeypatch.setattr(cli, "run_stdio_server", serve)
    result = cli.main(
        [
            "--config",
            str(two_profiles_env["config"]),
            "--codex-home",
            str(launch),
            "mcp",
            "--profiles",
            ",".join(labels),
        ]
    )
    if settings == "different":
        assert result == 1 and observed == []
    else:
        assert result == 0 and observed == [settings] * 3


def test_combined_startup_bounds_a_stalled_wire_read(tmp_path, monkeypatch):
    import threading
    import time
    from dot_bridge import wire

    release = threading.Event()
    monkeypatch.setattr(wire, "PROFILE_WIRE_TIMEOUT_S", 0.05, raising=False)
    monkeypatch.delenv(wire.ENV_WIRE_FILE, raising=False)

    def delayed(path):
        release.wait(2)
        return wire.DEFAULT_WIRE

    monkeypatch.setattr(wire, "load_wire", delayed)
    start = time.monotonic()
    try:
        with pytest.raises(ValidationError, match="Timed out"), wire.shared_profile_wire([tmp_path]):
            pytest.fail("Unchecked wire settings reached the server")
        assert time.monotonic() - start < 1.0
    finally:
        release.set()


def test_wait_goes_on_while_a_profile_is_slow(tmp_path, monkeypatch):
    """A wait of 30 seconds ended at once and empty, when no profile answered within the limit of one read."""
    import time
    from dot_bridge import mcp_profiles
    from dot_bridge.agents import AgentTeam

    server, _ = multi(tmp_path, 2)
    try:
        for label in server.profiles:
            invoke(server, "spawn", profile=label, name=label, prompt=label, backend="codex")
        settle(server)
        monkeypatch.setattr(mcp_profiles, "PROFILE_SLOW_SECONDS", 0.2)
        real, slow = AgentTeam._observe, {0: 0.6, 1: 0.6}

        def observe(self, action, *args, **options):
            time.sleep(slow.popitem()[1] if slow and action == "wait" else 0)
            return real(self, action, *args, **options)

        monkeypatch.setattr(AgentTeam, "_observe", observe)
        found = []
        for _ in range(2):
            found += invoke(server, "wait", timeout=5, all=True)["ready"]
        assert {r["profile"] for r in found} == set(server.profiles) and len(found) == 2
        assert not slow and invoke(server, "wait", timeout=0)["ready"] == []
    finally:
        server.close()


def test_finished_profile_read_is_delivered_during_dispatch(tmp_path, monkeypatch):
    from threading import Event
    from types import SimpleNamespace
    from dot_bridge import mcp_profiles
    from dot_bridge.agents import on_delivery

    server, _ = multi(tmp_path, 2)
    delivered, release = Event(), Event()
    now = 0.0

    class Homes(list):
        def __iter__(self):
            nonlocal now
            yield self[0]
            assert delivered.wait(30), "Dispatch prevented the first profile from publishing its reply"
            now = 2.0
            yield self[1]

    def read(label):
        if label == "p0":
            on_delivery(lambda success: delivered.set() if success else None)
        else:
            release.wait()
        return label

    monkeypatch.setattr(mcp_profiles, "time", SimpleNamespace(monotonic=lambda: now))
    try:
        found, errors = server.router._sample(Homes(["p0", "p1"]), "test", read, seconds=1)
        assert found == {"p0": "p0"} and errors == {"p1": "busy"}
    finally:
        release.set()
        server.close()


@pytest.mark.parametrize("first, peer, complete", [(0.6, 1.5, True), (0.01, 1.0, False)])
def test_capacity_counts_the_first_reply_during_dispatch(tmp_path, monkeypatch, first, peer, complete):
    from concurrent.futures import ALL_COMPLETED, wait
    from threading import Event
    from types import SimpleNamespace
    from dot_bridge import mcp_profiles

    server, _ = multi(tmp_path, 2)
    router = server.router
    now, release = 0.0, Event()

    class Homes(list):
        def __iter__(self):
            nonlocal now
            yield "p0"
            # Let the first answer arrive while the caller is still dispatching the reads.
            router.capacity_reads["p0", "test"].result(timeout=30)
            now = 0.75
            yield "p1"

    def read(label):
        nonlocal now
        if label == "p0":
            now = first
        else:
            release.wait()
        return label

    def timed_wait(futures, *, timeout, return_when=ALL_COMPLETED):
        nonlocal now
        if return_when == ALL_COMPLETED and now + timeout >= peer:
            now = peer
            release.set()
            return wait(futures, timeout=30)
        return wait(futures, timeout=0, return_when=return_when)

    monkeypatch.setattr(mcp_profiles, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(mcp_profiles, "wait", timed_wait)
    try:
        found, incomplete = router.sample_capacity(Homes(["p0", "p1"]), "test", read)
        assert found == ({"p0": "p0", "p1": "p1"} if complete else {"p0": "p0"})
        assert incomplete is not complete
    finally:
        release.set()
        server.close()


def test_a_slow_computer_is_no_busy_account(tmp_path):
    """Each account of a busy computer needed longer than 0.35 s, and all of them were reported as busy."""
    import time

    server, _ = multi(tmp_path, 3)
    router, delays = server.router, dict(p0=0.6, p1=0.8, p2=1.0)

    def read(label):
        time.sleep(delays[label])
        return label

    try:
        assert router._sample(router.profiles, "slow", read) == ({p: p for p in delays}, {})
        found, incomplete = router.sample_capacity(router.profiles, "slow", read)
        assert found == {p: p for p in delays} and not incomplete
        # One home that hangs beside quick ones costs no more than before.
        delays.update(p0=0, p1=0, p2=4)
        for sample in (
            lambda: router._sample(router.profiles, "hang", read),
            lambda: router.sample_capacity(router.profiles, "hang", read),
        ):
            began = time.monotonic()
            assert set(sample()[0]) == {"p0", "p1"}
            assert time.monotonic() - began < 2
    finally:
        server.close()


def test_revoked_profile_is_unavailable_before_and_after_inspection(tmp_path):
    import json
    from conftest import write_auth_json
    from dot_bridge.diagnostic_state import REFRESH_REPORT_NAME, auth_stamp

    server, _ = multi(tmp_path, 2)
    try:
        for profile in server.profiles.values():
            write_auth_json(profile.codex_home)
        home = server.profiles["p0"].codex_home
        report = home / ".dot_bridge" / REFRESH_REPORT_NAME
        report.parent.mkdir(exist_ok=True)
        report.write_text(json.dumps({"revoked": {"code": "token_revoked", "auth_stamp": auth_stamp(home)}}))
        labels = list(server.profiles)
        assert server.router._choose(labels, {}, None)[0] == "p1"
        rows = invoke(server, "capabilities", slot_only=True)["profiles"]
        assert [row["ready"] for row in rows] == [False, True]
        assert server.router._choose(labels, {}, None)[0] == "p1"
    finally:
        server.close()


def test_keyed_worker_retry_checks_the_login_in_its_home(tmp_path, monkeypatch):
    from conftest import write_auth_json
    from dot_bridge import machine_workers
    from dot_bridge.auth import load_auth_file
    from dot_bridge.errors import BridgeError

    first, _ = multi(tmp_path, 2)
    second, _ = multi(tmp_path, 2)
    home = first.profiles["p1"].codex_home
    attempts = []

    def uncertain(team, action, args, ctx, **kwargs):
        attempts.append(load_auth_file(ctx.profile_ctx.codex_home).account_id)
        raise BridgeError("Lost reply.", code="worker_failed")

    monkeypatch.setattr(machine_workers, "call", uncertain)
    args = dict(name="job", profile="p1", prompt="work", request_key="same", backend="codex")
    try:
        write_auth_json(home, account_id="first")
        assert invoke(first, "spawn", **args)["code"] == "worker_failed"
        write_auth_json(home, account_id="second")
        assert invoke(second, "spawn", **args)["code"] == "request_key_conflict"
        assert attempts == ["first"]
        write_auth_json(home, account_id="first")
        assert invoke(second, "spawn", **args)["code"] == "worker_failed"
        assert attempts == ["first", "first"]
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("legacy", ["home_path", "route_record"])
def test_key_with_no_recorded_login_requires_inspection(tmp_path, monkeypatch, legacy):
    import json
    from conftest import write_auth_json
    from dot_bridge import machine_workers
    from dot_bridge.errors import BridgeError

    server, _ = multi(tmp_path, 2)
    home = server.profiles["p1"].codex_home
    attempts = []

    def uncertain(team, action, args, ctx, **kwargs):
        attempts.append(ctx.profile_ctx.codex_home)
        raise BridgeError("Reply was lost.", code="worker_failed")

    monkeypatch.setattr(machine_workers, "call", uncertain)
    args = dict(name="job", profile="p1", prompt="work", backend="codex", request_key="retry")
    try:
        write_auth_json(home, account_id="first")
        assert invoke(server, "spawn", **args)["code"] == "worker_failed"
        routes = tmp_path / ".dot_bridge" / "mcp-routes"
        (entry,) = [p for p in routes.iterdir() if len(p.name) == 64 and not p.suffix]
        route = routes / entry.read_text()
        if legacy == "home_path":
            entry.write_text(str(home))
            route.unlink()
        else:
            old = json.loads(route.read_text())
            del old["login"]
            route.write_text(json.dumps(old))
        write_auth_json(home, account_id="second")
        assert invoke(server, "spawn", **args)["code"] == "submission_unresolved"
        assert attempts == [home]
    finally:
        server.close()
