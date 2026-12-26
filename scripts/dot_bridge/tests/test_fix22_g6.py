# SPDX-License-Identifier: 0BSD
"""Offline regressions for setup, CLI, rooms and tailnet."""

import json
import shutil
import subprocess
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_fix_f import tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_tailnet_worker import LEAVE_SCRIPT, seed_worker
from test_tailnet_worker import _environment_is_the_container as _environment_is_the_container
from test_tailnet_worker import rig as rig

from dot_bridge import cli, delegate, desktop, doc_spec, docs, install_mcp, runtime_env
from dot_bridge import tailnet_worker as tn
from dot_bridge.backend import DotsBackendClient
from dot_bridge.errors import BridgeError
from dot_bridge.redaction import tool_error


def test_background_room(tmp_path, monkeypatch):
    room = SimpleNamespace(resolve_dot=lambda name: ({"is_primary": True}, "room"))
    manager = delegate.DelegationManager(room, SimpleNamespace(), ledger=SimpleNamespace(), model_resolver=object())
    gate = threading.Event()

    def turn(rec, **kwargs):
        assert gate.wait(4)
        rec.result_text = "private"
        return "completed"

    monkeypatch.setattr(manager, "_run_room", turn)
    job = manager.delegate("private", wait=False, name="check")
    try:
        (row,) = manager.recent()
        assert row["id"] == job["id"] and row["status"] == "running"
    finally:
        gate.set()
    assert manager._records[job["id"]].done_event.wait(4)
    manager.delegate("private")
    (row,) = manager.recent()
    assert row["name"] == "check" and row["status"] == "completed" and "private" not in str(row)


@pytest.mark.parametrize("visible", [[], [{"title": "visible"}]])
@pytest.mark.parametrize("hidden", [False, True])
def test_empty_thread_page(visible, hidden):
    pages = iter([{"items": [], "cursor": "more"}, {"items": visible, "cursor": None}])
    fake = SimpleNamespace(
        resolve_dot=lambda name: ({"id": "d", "is_primary": True}, "room"), request_json=lambda *a, **k: next(pages)
    )
    page = DotsBackendClient.list_threads(fake, include_hidden=hidden)
    assert page["items"] == visible and not page["cursor"]
    assert page["dot"] == "Dot" and page["empty_pages_skipped"] == 1


def test_bounded_thread_pages():
    def request(*a, params):
        return {"items": [], "cursor": str(int(params["cursor"] or 0) + 1)}

    fake = SimpleNamespace(resolve_dot=lambda name: ({"id": "d"}, "room"), request_json=request)
    page = DotsBackendClient.list_threads(fake)
    assert page["status"] == "partial" and page["next_call"]["arguments"]["cursor"] == page["cursor"]


def test_room_diagnostics(tmp_path, monkeypatch):
    body = {}
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404, json=body))) as client:
        backend = DotsBackendClient(SimpleNamespace(codex_home=tmp_path), http_client=client)
        primary = {"id": "d", "is_primary": True, "display_name": ""}
        monkeypatch.setattr(backend, "list_dots", lambda **kw: [primary])
        with pytest.raises(BridgeError, match="Dot.*primary"):
            backend.resolve_dot("absent")
        monkeypatch.setattr(backend, "resolve_dot", lambda name: (primary, "room"))
        monkeypatch.setattr(backend, "_headers", lambda **kw: ({}, None))
        with pytest.raises(BridgeError) as exc:
            backend.get_elicitation("missing")
        err = tool_error("dot_elicitation_get", exc.value)
        assert err["code"] == "unknown_id" and "message_id" in err["error"] and not err["retryable"]
        body["code"] = "room_not_found"
        with pytest.raises(BridgeError) as exc:
            backend.get_elicitation("missing")
        assert exc.value.code == "room_not_found"


@pytest.mark.parametrize("spawn", [{}, {"request_key": "first"}])
def test_worker_diagnostics(dispatcher, spawn):
    d, bundle = dispatcher
    bundle.asb.script = respond("done")
    tool(d, "spawn", name="check", prompt="work", **spawn)
    wait_ready(d, ["check"])
    error = tool(d, "result", name="check", expected_generation_id="wrong")["structuredContent"]["error"]
    assert "expected_generation_id" in error and "worker_list" in error and "changed" not in error
    tool(d, "close", name="check")
    for verb, kwargs in (("send", {"message": "again"}), ("result", {}), ("adopt", {})):
        row = tool(d, verb, name="check", **kwargs)["structuredContent"]
        assert row["code"] == "closed_generation" and "request_key" not in row["error"]
        assert "results" in row["error"]
    if spawn:
        keyed = tool(d, "send", name="check", message="again", request_key="second")["structuredContent"]
        assert "seven days" not in keyed["error"] and "key_expires_at" not in keyed


@pytest.fixture(autouse=True)
def offline_gateway(monkeypatch):
    from dot_bridge import gateway

    monkeypatch.setattr(gateway, "_port_free", lambda port: True)
    monkeypatch.setattr(gateway, "managed_request", lambda *a, **kw: SimpleNamespace(status_code=503))
    monkeypatch.setattr(install_mcp, "_account_setup", lambda *a, **kw: None)


def test_preview(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('model="demo"\n')
    for target in ("dots", "dots", "codex", "codex"):
        before = config.read_bytes()
        plan = desktop.use_backend(tmp_path, target, dry_run=True, gateway_fetch=lambda *_: pytest.fail("network"))
        assert config.read_bytes() == before
        assert plan["backend"]["backend"] == target and plan["after"].startswith(target)
        applied = desktop.use_backend(tmp_path, target, gateway_fetch=None)
        assert plan["changed"] == applied["changed"] == (before != config.read_bytes())
        assert plan["after"] == applied["after"]


@pytest.mark.parametrize("target", ["dots", "codex"])
def test_comments(tmp_path, target):
    config = tmp_path / "config.toml"
    header = b"\xef\xbb\xbfmodel = 'demo'\r\nvalues = [\r\n 1,2\r\n]\r\n"
    table = b"\r\n# Telemetry\r\n[analytics]\r\nenabled = false\r\n"
    config.write_bytes(header + table)
    desktop.use_backend(tmp_path, target, gateway_fetch=None)
    data = config.read_bytes()
    assert data.startswith(header + b"model_provider = ") and table in data
    config.write_bytes(header + b'model_provider = "other" # saved\r\n' + table)
    desktop.use_backend(tmp_path, target, gateway_fetch=None)
    assert b" # saved\r\n" + table in config.read_bytes()


@pytest.mark.parametrize("current", [None, [], ["CODEX_HOME"]])
def test_env_merge(tmp_path, monkeypatch, current):
    for key in install_mcp._UV_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    config = tmp_path / "config.toml"
    if current is not None:
        config.write_text("[mcp_servers.dot_bridge]\nenv_vars=" + json.dumps(current) + "\n")

    def install():
        return install_mcp.update_codex_config(tmp_path, command="dot_bridge", preserve_settings=True)

    install()
    assert "env_vars" not in tomllib.loads(config.read_text())["mcp_servers"]["dot_bridge"]
    assert not install()["changed"]


def test_version_floor(monkeypatch):
    monkeypatch.setattr(
        runtime_env, "resolve_codex", lambda: SimpleNamespace(candidates=[], notes=[], private=False, version=None)
    )
    info = runtime_env._detect_cli_version_info()
    assert info["source"] == "default" and info["version"] == runtime_env.MIN_CODEX_CLI_VERSION


def test_doctor_info_and_backups(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runtime_env, "codex_desktop_version_info", lambda: {"version": "26.1", "source": "default"})
    monkeypatch.setattr(
        runtime_env, "codex_cli_version_info", lambda: {"version": "0.178.0", "source": "detected", "path": None}
    )
    (tmp_path / "config.toml").write_text('model="demo"')
    install_mcp.switch_default_provider(tmp_path, "openai")

    def doctor():
        cli.main(["doctor", "--local-only", "--codex-home", str(tmp_path), "--json"])
        return json.loads(capsys.readouterr().out)

    data = doctor()
    assert data["backups"]["config.toml"] == 1
    assert "26.1" in str(data["runtime"]["info"]) and "26.1" not in str(data["advisories"])
    (tmp_path / ".dot_bridge/backup-index.json").write_text("{")
    data = doctor()
    assert not data["ok"] and any("backups list" in issue for issue in data["issues"])


def test_desktop_info():
    for _ in range(2):
        assert not runtime_env.version_advisories({"source": "binary"}, {"source": "default", "version": "1"})
    assert runtime_env.version_advisories({"source": "default", "version": "1"}, {"source": "default", "version": "1"})


@pytest.mark.parametrize("flag", ["-V", "--version"])
def test_version_flags(flag, capsys):
    for options in ([], ["--json"]):
        assert cli.main(["version", *options]) == 0
        expected = capsys.readouterr().out
        for argv in ([*options, flag], [flag, *options]):
            assert cli.main(argv) == 0
            assert capsys.readouterr().out == expected


def test_version_argv(tmp_path):
    parser = cli._build_parser()
    child = parser.parse_args(["tailnet", "ssh", "--worker", "demo", "--", "program", "--version"])
    assert child.argv[-1] == "--version"
    with pytest.raises(SystemExit):
        parser.parse_args([])
    assert parser.parse_args(["--codex-home", str(tmp_path), "-V"]).command == "version"


def test_status_screen(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    root = tmp_path / ".dot_bridge"
    (root / "fleet/job").mkdir(parents=True)
    (tmp_path / "settings.json").write_text('{"apiKeyHelper":"dot_bridge claude --key-helper PRIVATE"}')
    (root / "fleet/job/state.json").write_text('{"status":"running"}')
    (root / "managed.json").write_text('{"port":1234,"instance":"PRIVATE"}')
    (root / "managed-container.json").write_text('{"state":"stopping","worker":"PRIVATE"}')
    (tmp_path / "config.toml").write_text(
        '[mcp_servers.dot_bridge]\ncommand="dot_bridge"\nargs=["mcp","--tool-set","full"]'
    )
    (root / "quota-preflight.json").write_text(
        json.dumps(
            dict(
                version=1,
                fetched_at="2001-01-01T00:00:00Z",
                preflight={"primary_used_percent": 12, "secondary_used_percent": 45, "other": "PRIVATE"},
            )
        )
    )
    original = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}
    args = ["status", "--codex-home", str(tmp_path)]
    assert cli.main([*args, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    from dot_bridge.msys_paths import MARKER_ENV
    from dot_bridge.status import quick_status

    monkeypatch.delenv(MARKER_ENV, raising=False)
    assert quick_status(["--codex-home", str(tmp_path), "--json", "status"]) == 0
    assert json.loads(capsys.readouterr().out)["mcp"] == data["mcp"]
    assert quick_status(["gateway", "status"]) is None
    assert "PRIVATE" not in str(data)
    assert data["status"] == "partial" and data["provider"]["backend"] == "codex"
    assert data["claude_code"]["state"] == "bridge helper"
    assert data["gateway"]["port"] == 1234 and data["mcp"]["codex"] == ["full"]
    assert data["fleet"]["count"] == 1 and data["managed_compute"]["profile_slot"] == "stopping"
    assert data["quota"]["Codex"]["state"] == "stale" and data["quota"]["Dot"]["remaining"] is None
    assert cli.main(args) == 0
    text = capsys.readouterr().out
    assert "PRIVATE" not in text and "Dot quota" in text and "Codex quota" in text and len(text.splitlines()) <= 10
    assert original == {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}
    (root / "quota-preflight.json").write_text("broken")
    assert cli.main([*args, "--json"]) == 0
    repaired = json.loads(capsys.readouterr().out)
    assert repaired["status"] == "partial" and repaired["quota"]["Codex"]["state"] == "unknown"


def test_status_missing_and_live(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text("broken[")
    (tmp_path / ".dot_bridge").mkdir()
    (tmp_path / ".dot_bridge/managed.json").write_text('{"port":18426}')
    import socket

    calls = []

    def refuse(*args, **kwargs):
        calls.append(args)
        raise ConnectionRefusedError

    monkeypatch.setattr(socket, "create_connection", refuse)
    args = ["status", "--codex-home", str(tmp_path), "--json"]
    assert cli.main(args) == 0
    data = json.loads(capsys.readouterr().out)
    assert not calls and data["provider"]["state"] == "unknown" and data["status"] == "partial"
    assert cli.main([*args, "--live"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert calls and data["gateway"]["state"] == "stale" and data["gateway"]["listening"] is False


def test_catalog_preview(tmp_path):
    from test_desktop_acceptance import ROW

    cache = tmp_path / "models_cache.json"
    cache.write_text(json.dumps({"models": [ROW]}))
    desktop.use_backend(tmp_path, "dots", gateway_fetch=None)
    assert not desktop.use_backend(tmp_path, "dots", dry_run=True)["changed"]
    cache.write_text(json.dumps({"models": [dict(ROW, slug="new")]}))
    preview = desktop.use_backend(tmp_path, "dots", dry_run=True)
    change = preview["changes"][0]
    assert preview["changed"] and change["catalog_changed"] and not change["config_changed"]
    assert not change["local_catalog"]["written"]
    assert desktop.use_backend(tmp_path, "dots", gateway_fetch=None)["changed"]


def test_backup_rotation(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('model="demo"')
    fake = tmp_path / "config.toml.dot_bridge-backup-20010101T000000Z"
    fake.write_text("foreign")
    backups = []
    for n in range(15):
        result = install_mcp.switch_default_provider(tmp_path, f"demo{n}")
        backups.append(result["backup_path"])
    assert fake.read_text() == "foreign"
    assert [p for p in backups if Path(p).exists()] == [backups[0], *backups[-5:]]


def test_backup_policy(tmp_path, capsys):
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": [{"slug": "demo", "visibility": "list"}]}))
    config = tmp_path / "config.toml"
    config.write_text('model="demo"')
    args = ["--codex-home", str(tmp_path), "--json"]
    for n in range(9):
        assert cli.main([*args, "use", ("codex", "dots")[n % 2], "--keep-backups", "0"]) == 0
        capsys.readouterr()

    def copies():
        return set(tmp_path.glob("config.toml.dot_bridge-backup-*"))

    original = copies()
    assert len(original) == 9
    assert cli.main([*args, "backups", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)["targets"]["config.toml"]["files"]
    foreign = tmp_path / listed[2]
    foreign.write_text("user edit")
    prune = [*args, "backups", "prune", "--keep-backups", "1"]
    assert cli.main([*prune, "--dry-run"]) == 0
    assert copies() == original
    assert cli.main(prune) == 0
    assert copies() == {tmp_path / listed[0], tmp_path / listed[-1], foreign}
    assert foreign.read_text() == "user edit"


def test_failed_write_keeps_history(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text("model='demo'")
    for n in range(6):
        install_mcp.switch_default_provider(tmp_path, f"demo{n}")
    original = set(tmp_path.glob("config.toml.dot_bridge-backup-*"))

    def refuse(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr(install_mcp, "_write_config_text", refuse)
    with pytest.raises(PermissionError):
        install_mcp.switch_default_provider(tmp_path, "other")
    assert original.issubset(tmp_path.glob("config.toml.dot_bridge-backup-*"))
    report = install_mcp.backup_report(tmp_path)["targets"]["config.toml"]
    assert report["count"] == 7 and len(report["would_remove"]) == 1


def test_catalog_retention(tmp_path):
    for n in range(10):
        install_mcp.update_codex_provider_config(tmp_path, set_default=True, catalog_models=[{"slug": f"test{n}"}])
    files = list((tmp_path / ".dot_bridge").glob("catalog.json.dot_bridge-backup-*"))
    assert len(files) == 6
    assert {json.loads(p.read_text())["models"][0]["slug"] for p in files} == {
        "test0",
        *(f"test{i}" for i in range(4, 9)),
    }


def test_command_reference():
    parser = cli._build_parser()
    commands = {
        k: doc_spec.Command(k, "operator", summary, k, branch, tuple(doc_spec.parameters(branch)))
        for k, branch, summary in doc_spec.walk(parser)
        if k in ("", "fleet run", "fleet send")
    }
    rendered = docs.cli_text(SimpleNamespace(cli=commands))
    assert "--brief FILE" in rendered and "default xhigh" in rendered and "inherits saved value" in rendered
    assert "Store" not in rendered and "arity" not in rendered and "default None" not in rendered
    assert "arity" in str(commands["fleet run"].options)


@pytest.mark.parametrize("kind", ["api_key", "oauth"])
def test_tailnet_cause_first(kind):
    exc = tn.TailnetJoinFailed("up", "Registration timed out")
    tn.explain_error(exc, kind)
    tn.explain_error(exc, kind)
    assert str(exc).startswith("Registration timed out. Credential: ")
    assert str(exc).count("Run dot_bridge") == 1 and exc.step == "up"


def test_setup_scope(monkeypatch, capsys):
    config = SimpleNamespace(credentials=lambda: (), tag="tag:demo", control_relay=None)
    monkeypatch.setattr(tn.TailnetConfig, "from_env", lambda *a: config)
    api = object.__new__(tn.TailscaleApi)
    api.kind = "api_key"
    monkeypatch.setattr(api, "_send", lambda *a: (200, {}, b'{"tagOwners":{"tag:demo":[]}}'))
    monkeypatch.setattr(tn, "TailscaleApi", lambda: api)
    assert cli.main(["tailnet", "setup", "--dry-run", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["scope"] == "tag_policy" and report["registration"] == "unverified"
    assert report["control_relay_configured"] is False


def test_missing_node():
    exc = tn.TailnetUnavailable("not_joined", "That worker has no joined tailnet node.")
    tn.explain_error(exc, "api_key")
    assert str(exc).startswith("That worker") and "tailnet join --worker" in str(exc)


def test_control_cleanup(rig, monkeypatch):
    worker = seed_worker(rig.home, rig.asb)
    original = rig.workers._exec
    rig.asb.up_rc = 1

    def execute(env, script, *args, **kwargs):
        code, text = original(env, script, *args, **kwargs)
        return code, ("CONTROL=register_403\n" + text if script == tn.JOIN_SCRIPT else text)

    monkeypatch.setattr(rig.workers, "_exec", execute)
    with pytest.raises(tn.TailnetJoinFailed) as exc:
        rig.workers.join(worker)
    assert exc.value.step == "control_plane_blocked"
    assert "HTTP 403" in str(exc.value) and "DOT_BRIDGE_TS_CONTROL_RELAY" in str(exc.value)
    assert rig.api.revoked and LEAVE_SCRIPT in rig.asb.scripts
    assert rig.workers.status(worker)["workers"][0]["reason"] == "control_plane_blocked"


@pytest.mark.skipif(not shutil.which("sh"), reason="worker script requires POSIX sh")
def test_register_403(tmp_path):
    script = r"""
set -u
export HOME="$PWD"
mkdir -p .dtn/bin .dtn/logs .dtn-k
# The real script also schedules an independent cleanup in a new session.
setsid() { :; }
touch .dtn-k/key
echo 'register request: /machine/register HTTP response: 403 Forbidden STALE' >> .dtn/logs/daemon.log
cat >.dtn/bin/tailscale <<'END'
#!/bin/sh
if [ "$1" = status ]; then echo '{}'; exit; fi
echo 'unrelated HTTP response: 403 Forbidden' >> .dtn/logs/daemon.log
echo 'register request: /machine/register HTTP response: 403 Forbidden PRIVATE' >> .dtn/logs/daemon.log
if [ "$2" ]; then sleep 2; fi
if [ "$BLOCK" = 1 ]; then
    echo 'register request: /machine/register HTTP response: 403 Forbidden PRIVATE' >> .dtn/logs/daemon.log
    exec sleep 12
fi
END
chmod +x .dtn/bin/tailscale
set -- demo tag
"""
    for block in (0, 1):
        result = subprocess.run(
            ["sh", "-c", f"export BLOCK={block}\n" + script + tn.JOIN_SCRIPT],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=9,
        )
        assert "KEYFILE=removed" in result.stdout and "PRIVATE" not in result.stdout
        assert ("CONTROL=register_403" in result.stdout) == bool(block)
        assert ("UP=0" in result.stdout) == (not block)
