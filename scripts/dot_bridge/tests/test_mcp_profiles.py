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
        (False, "9207a1b9da36481286d2ec6cd2509797b7cfbbff079600c2cb72604436fd9d82"),
        (True, "2890819f6f5f8f96e49dfd3a45b724ed0f3f53509ef592d644833c241dc26c8a"),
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
        expected = {(f"work{i}", f"p{i}") for i in range(count)}
        for action, field in (("list", "agents"), ("wait", "ready")):
            out = invoke(server, action)
            assert {(r["name"], r["profile"]) for r in out[field]} == expected, out
        assert invoke(server, "wait", timeout=0)["ready"] == []
        assert invoke(server, "result", name="work1")["text"].endswith("p1")
        assert invoke(server, "send", name="work1", message="again")["profile"] == "p1"
        settle(server)
        assert invoke(server, "wait", names=["work0", "work1"], timeout=0)["ready"][0]["profile"] == "p1"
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


def test_installed_entry_runs_stdio_and_survives_repair(tmp_path, monkeypatch):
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
    assert main(["--config", str(config), "--codex-home", str(home), "install-mcp", "--profiles", "a,b"]) == 0

    def entry():
        return tomllib.loads((home / "config.toml").read_text())["mcp_servers"]["dot_bridge"]["args"]

    argv = entry()
    assert argv[argv.index("--profiles") + 1] == "a,b"
    update_codex_config(home, bootstrap=True)
    assert entry() == argv

    ctx = resolve_profile(codex_home=home, config_path=config)
    preview = install_claude(ctx, "claude-desktop", tmp_path / "desktop", "user", None, False, True, profiles="a,b")
    assert preview["entry"]["args"][-len(argv) :] == argv
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"id":1,"method":"tools/list"}\n'))
    assert main(argv) == 0
    listing = json.loads(output.getvalue())["result"]["tools"]
    spawn = next(t for t in listing if t["name"] == "worker_spawn")
    assert spawn["inputSchema"]["properties"]["profile"]["enum"] == ["auto", "a", "b"]
    assert not (tmp_path / "one").exists() and not (tmp_path / "two").exists()
