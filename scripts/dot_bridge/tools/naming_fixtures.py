# SPDX-License-Identifier: 0BSD
"""Render the released CLI and MCP contracts in an isolated child process."""

import argparse
import copy
import datetime as dt
import io
import json
import os
import re
import sys
import tempfile
from contextlib import ExitStack, chdir, nullcontext, redirect_stdout
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dot_bridge import cli, mcp_stdio, remote_mcp
from dot_bridge.analytics import AnalyticsLedger, QuotaInspector
from dot_bridge.delegate import DelegationManager, DelegationRecord
from dot_bridge.env_access import EnvAccess, Target
from dot_bridge.profile_paths import make_directory
from dot_bridge.profiles import ProfileContext, ProfileInfo
from dot_bridge.sessions import ProjectSessionManager, ProjectSessionRegistry

DOT = {"id": "dot-1", "display_name": "Example", "scope": "personal", "is_primary": True, "messaging_room_id": "room-1"}
THREAD = {"id": "thread-1", "room_id": "room-1"}
BACKEND = {
    "close": None,
    "list_dots": [DOT],
    "get_wham_models": {"models": [{"slug": "sample", "title": "Sample model"}]},
    "read_messages_page": {"messages": [{"id": "message-1", "text": "Hello"}], "cursor": None},
    "get_elicitation": {"message_id": "message-1", "status": "pending"},
    "list_threads": {"threads": [THREAD], "cursor": None},
    "get_dot_by_thread": DOT,
    "get_root_thread": THREAD,
    "list_computers": {"computers": [{"id": "pc-1", "display_name": "Example", "connected": True}]},
    "environment_status": {"phase": "running", "status": "connected"},
    "list_automations": {"automations": [{"id": "automation-1", "enabled": True}]},
    "list_activity_topics": {"topics": [{"id": "topic-1"}]},
    "list_activity_items": {"items": [{"id": "item-1"}]},
    "list_plugins": {"plugins": [{"id": "plugin-1", "enabled": False}]},
    "get_usage": {"plan_type": "pro", "rate_limit": {"allowed": True, "primary_window": {"used_percent": 20}}},
    "get_rate_limit_reset_credits": {"credits": 2},
    "get_plan_limit_history": {"items": [{"used_percent": 20}]},
    "get_daily_workspace_user_token_usage_breakdown": {"items": [{"tokens": 12}]},
    "get_account_plan_flags": {"plan_type": "pro"},
}
FIXTURE_LEASE = "env-00000000000000000000000000000001"  # PinnedRef: synthetic dry-run lease.
CLI = f"""
version
profiles
backups list
backups prune --dry-run --include-unindexed
recovery status
replay status
logs review
dot list
dot read
dot elicitation message-1
dot threads
dot threads --thread-id thread-1
dot threads --root-only
dot computers
dot cloud-computer status
dot automations
dot activity
dot activity --topic-id topic-1
dot plugins
project list
project status project-1
delegate list
delegate status job-1
delegate wait job-1
env history
env read --target dot-workspace /workspace/example.txt
env ls --target dot-workspace /workspace
env info --target pc
env status --target pc
exec agents
exec activity thread-1
exec output call-1
exec proxy --print-wiring
exec wrap --print-wiring
exec-recorder --print-wiring
pool list
fleet list
fleet watch --once
models defaults
models defaults --dry-run --reset
compute list --offline
configuration list
status
dot watch --max-events 1
watch-codex --once events.jsonl
usage --offline
analytics --offline
stats --offline
models
quota
quota --history
quota --breakdown
exec kill thread-1 --dry-run
exec watch --all --max-events 1 --timeout 1
tailnet status
env gc --forget {FIXTURE_LEASE} --dry-run
env preflight --target pc
dot-worker list
dot-worker gc --dry-run
configuration show
configuration verify
configuration offline show
use status
use claude --status
gateway status --port 18426
remote-mcp example --port 18426
install --dry-run
install-mcp --dry-run
install-provider --dry-run
install-skill --target codex --dry-run
setup-profile --codex-home profile --dry-run
use codex --dry-run
post-install --dry-run
gateway autostart status
gateway autostart enable --dry-run
gateway autostart disable --dry-run
doctor --local-only
doctor --docs-only
doctor
contract
mcp-probe --url https://fixture.invalid/mcp --token-file probe-token
local-work status
tailnet setup --dry-run
tailnet reap --dry-run
update --dry-run
""".strip().splitlines()
MCP = {
    "dot_delegate_wait_any": {"ids": ["job-1"]},
    "dot_models": {},
    "dot_quota": {},
    "worker_list": {},
    "worker_wait": {"names": ["sample"], "timeout_s": 0},
    "worker_result": {"name": "sample"},
    "bridge_capabilities": {},
    "dot_list": {},
    "dot_read": {},
    "dot_threads": {},
    "dot_cloud_computer_status": {},
    "dot_elicitation_get": {"message_id": "message-1"},
    "dot_computers": {},
    "dot_automations": {},
    "dot_activity": {},
    "dot_plugins": {},
    "dot_project_list": {},
    "dot_project_status": {"project_id": "project-1"},
    "dot_delegate_list": {},
    "dot_delegate_status": {"id": "job-1"},
    "dot_usage": {},
    "dot_analytics": {},
    "dot_exec_agents": {},
    "dot_exec_activity": {"thread_id": "thread-1"},
    "dot_exec_command_output": {"tool_call_id": "call-1"},
    "env_status": {"target": "pc"},
    "env_read": {"target": "dot-workspace", "path": "/workspace/example.txt"},
}


class Replies:
    """Only explicitly scripted acquisition calls are available to the handlers."""

    def __init__(self, rows):
        self.rows = rows

    def __getattr__(self, name):
        if name not in self.rows:
            raise AttributeError(name)
        return lambda *args, **kwargs: copy.deepcopy(self.rows[name])


def configured(stack):
    # Serialize scratch paths in a stable namespace. File operations retain the native path.
    path_type = type(Path())
    physical = path_type.__str__
    root = os.path.normcase(os.getcwd())

    def display(path):
        native = physical(path)
        canonical = os.path.normcase(native)
        if canonical == root:
            return "."
        if canonical.startswith(root + os.sep):
            native = native[len(root) + 1 :]
        return native.replace(os.sep, "/")

    stack.enter_context(patch.object(path_type, "__fspath__", physical))
    stack.enter_context(patch.object(path_type, "__str__", display))
    home = Path("profile")
    home.mkdir(mode=0o700)  # As the program makes it, whatever the umask of the machine is.
    ctx = ProfileContext("sample", home, "fixture")
    from dot_bridge.exec_recorder import default_exec_log_dir

    logs = default_exec_log_dir(home)
    make_directory(logs, parents=True)  # As the program makes it, whatever the umask of the machine is.
    events = [
        {"kind": "exec", "tool_call": "call-1", "argv": ["echo", "hello"], "cwd": "/project"},
        {"kind": "exit", "exit_code": 0},
    ]
    (logs / "exec-events-2024-01-02.jsonl").write_text(
        "".join(
            json.dumps(dict(row, thread="thread-1", process="p1", session="s1", ts="2024-01-02T12:00:00Z")) + "\n"
            for row in events
        ),
        encoding="utf-8",
    )
    fleet = home / ".dot_bridge/fleet/sample"
    make_directory(fleet, parents=True)
    (fleet / "state.json").write_text(
        json.dumps(
            dict(
                name="sample",
                status="stopped",
                sequence=1,
                events=[[1, "stopped"]],
                checkpoint="checkpoint.txt",
                admission="unsent",
            )
        ),
        encoding="utf-8",
    )
    for day in range(1, 9):
        (home / f"config.toml.dot_bridge-backup-202401{day:02d}T120000Z").write_bytes(b"# example\n")
    pools = [
        {"id": "sample", "members": ["sample"], "member_key": "account"},
        {"id": "team", "members": ["sample", "peer"], "member_key": "workspace_user"},
    ]
    (home / ".dot_bridge/dot-pools.json").write_text(json.dumps(pools), encoding="utf-8")
    Path("events.jsonl").write_text('{"type":"turn.completed"}\n', encoding="utf-8")
    Path("probe-token").write_text("fixture-only", encoding="utf-8")
    backend = Replies(BACKEND)
    bundle = SimpleNamespace(
        backend=backend,
        asb=Replies(
            {
                "close": None,
                "read_account_rate_limits": {"rateLimits": {"primary": {"usedPercent": 20}}},
                "list_threads": {"data": [], "nextCursor": None},
                "list_models": {"models": [{"id": "sample", "displayName": "Sample model"}]},
            }
        ),
        ledger=AnalyticsLedger(home),
        profile_name=ctx.name,
    )

    def opened(target):
        access = EnvAccess(home, bundle.asb, Target(target, "fixture-env"), clock=lambda: 1.0)
        access.service = Replies(
            {
                "read_file": b"Hello",
                "execute": {"exit_code": 0, "stdout": "5"},
                "read_directory": [{"name": "example.txt", "type": "file"}],
                "status": {"phase": "running", "status": "connected"},
                "info": {"cwd": "/project", "shell": "sh"},
            }
        )
        return access

    from dot_bridge import cloud_worker_env as cwe
    from dot_bridge import contract, documentation
    from dot_bridge.usage_report import run_usage

    configs = []
    fixed_spec = cwe.ConfigSpec(install_script="echo ready", start_skill="Show the current directory.")
    for build in (fixed_spec, cwe.offline_spec()):
        configs.append(
            dict(
                id="asenvcfg_" + build.network,
                name=build.name,
                is_owner=True,
                provider=cwe.PROVIDER,
                share_settings=cwe.SHARE_PRIVATE,
                status="ready",
                version_id="rev-1",
                latest_ready_version_id="rev-1",
                cwd=build.cwd,
                network_policy={build.network: {}},
                secrets={},
                install_script=build.install_script,
                start_skill=build.start_skill,
                # The compute line publishes the portals its spec asks for; the released spec has none.
                **getattr(build, "portal_fields", dict)(),
            )
        )
    launcher = Path("launcher")
    launcher.touch()
    skill = Path("SKILL.md")
    skill.write_bytes(b"<!-- agent_spec:begin stamp -->\r\nTool spec `aabbcc`")
    from dot_bridge.updater import VERSIONS

    inactive = Path("tool") / VERSIONS / "dot-bridge-v0.9.0"
    inactive.mkdir(parents=True)
    (inactive / "lease").touch()  # Every complete release has one.
    (Path("tool") / "uv-receipt.toml").touch()  # The updater leaves a tool without a receipt to its own installer.
    os.utime(inactive, (1704196000, 1704196000))
    spec = {"home": "profile", "name": "sample", "helper": "check.py"}
    version = {"version": "1.0", "source": "fixture", "path": "codex"}
    reconcile = documentation.reconcile
    assert remote_mcp.reconcile is reconcile
    abspath = os.path.abspath

    def preview_documents(home, documents, *args, **kwargs):
        # Keep the real document names and reconciliation. Only the packaged text
        # (and hence its expected digest) varies with documentation edits.
        documents = {
            key: documentation.stamped(f"<!-- dot_bridge:begin -->\n{key}\n<!-- dot_bridge:end -->\n")
            for key in documents
        }

        def document_path(path):
            result = abspath(path)
            if os.path.normcase(result).startswith(root + os.sep):
                return result[len(root) + 1 :].replace(os.sep, "/")
            return result

        with patch("os.path.abspath", document_path):
            return reconcile(home, documents, *args, **kwargs)

    class FixedDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz) if tz else clock.replace(tzinfo=None)

    selection = SimpleNamespace(
        path="codex",
        version="1.0",
        source="fixture",
        private=None,
        compatible=True,
        to_dict=lambda: dict(path="codex", version="1.0", source="fixture", reason="pinned", compatible=True),
    )
    event = SimpleNamespace(event_type="notice", topic="example", offset=1, room_id="room-1", payload={"text": "hello"})
    checks = [contract.Check("dots.list", "room", lambda client: client.backend.list_dots())]

    clock = dt.datetime(2024, 1, 2, 12, tzinfo=dt.UTC)
    quota = QuotaInspector(backend, bundle.asb, bundle.ledger)
    bundle.quota = quota
    registry = ProjectSessionRegistry(home)
    bundle.sessions = ProjectSessionManager(
        backend,
        bundle.asb,
        registry=registry,
        ledger=bundle.ledger,
        profile_name=ctx.name,
        quota=quota,
        ws_client=object(),
    )
    bundle.delegates = DelegationManager(backend, bundle.asb, ledger=bundle.ledger, profile_name=ctx.name)
    completed = DelegationRecord(
        id="job-1",
        mode="room",
        task="Sample task",
        dot="Example",
        model="sample",
        background=True,
        status="completed",
        created_at=1704196700,
        finished_at=1704196800,
        name="sample",
        result_text="Done.",
    )
    completed.generation = "generation-1"
    completed.done_event.set()
    bundle.delegates._records[completed.id] = completed
    # These snapshots describe the Windows client. Select its command formatting
    # in the three formatters without changing pathlib or the host filesystem.
    client_os = SimpleNamespace(**(vars(os) | {"name": "nt"}))
    for target, value in {
        "dot_bridge.owned_compute.os": client_os,
        "dot_bridge.remote_mcp.os": client_os,
        "dot_bridge.install_mcp.os": client_os,
        "dot_bridge.profiles.resolve_profile": lambda **kw: ctx,
        "dot_bridge.cli.run_usage": partial(run_usage, now=clock, tz=dt.UTC),
        "socket.gethostname": lambda: "fixture-host",
        "dot_bridge.cli.QuotaInspector": lambda *a, **kw: quota,
        "dot_bridge.exec_store._scan_windows_proc_env": lambda *a: [4200],
        "dot_bridge.exec_store._scan_linux_proc_env": lambda *a: [4200],
        "dot_bridge.exec_proxy.control_request": lambda *a: {"processes": []},
        "dot_bridge.owned_compute.compute_root": lambda *a: Path("slot"),
        "dot_bridge.owned_compute.ConfigService.list": lambda *a, **kw: configs,
        "dot_bridge.owned_compute.read_selection": lambda home: configs[0]["id"],
        "dot_bridge.mcp_probe.httpx.Client": lambda **kw: nullcontext(SimpleNamespace(headers={})),
        "dot_bridge.mcp_probe.Peer.request": lambda self, method, params: {
            "initialize": {"protocolVersion": "2025-06-18"},
            "notifications/initialized": {},
            "tools/list": {"tools": [{"name": "dot_list"}]},
        }[method],
        "dot_bridge.cloud_worker_env.ConfigService.read": lambda self, key: next(c for c in configs if c["id"] == key),
        "dot_bridge.gateway._port_free": lambda *a: True,
        "dot_bridge.gateway._probe": lambda *a: None,
        "dot_bridge.tailnet_worker.TailscaleApi.tagged_devices": lambda *a: [],
        "dot_bridge.post_install.resolve_codex": lambda: selection,
        "dot_bridge.updater.install_version": lambda *_: None,
        "dot_bridge.updater.verify": lambda *_: None,
        "dot_bridge.updater.clients": lambda py, homes, *a, **kw: {str(h): {"changed": False} for h in homes},
        "dot_bridge.updater.gateway_info": lambda *a: {"running": False},
        "dot_bridge.watch.DotsWsClient": lambda backend: Replies({"stream_events": [event]}),
        "dot_bridge.watch._utc_now": lambda: "2024-01-02T12:00:00Z",
        "datetime.datetime": FixedDateTime,
        "dot_bridge.agents._utc_now_iso": lambda: "2024-01-02T12:00:00Z",
        "dot_bridge.documentation.reconcile": preview_documents,
        "dot_bridge.install_mcp.CHECKOUT": {"root": "tool"},
        "dot_bridge.cloud_worker_env.load_sources": lambda *a: SimpleNamespace(
            pins=[{"name": "sample", "version": "1.0"}]
        ),
        "dot_bridge.cloud_worker_env.SOURCE_DIR": Path("cloud_worker"),
        "dot_bridge.cloud_worker_env.build_spec": lambda *a, **kw: fixed_spec,
        "time.time": lambda: 1704196800.0,
        "secrets.token_hex": lambda n=16: "ac" * n,
        "shutil.which": lambda name, *a, **kw: name if name in ("uv", "codex") else None,
        "dot_bridge.updater.release": lambda tag: "dot-bridge-v0.9.2",
        "dot_bridge.updater.install_root": lambda: Path("tool").resolve(),
        "dot_bridge.updater.public_launcher": lambda root: launcher,
        "dot_bridge.updater.base_version": lambda *a: ("0.9.1", None),
        "dot_bridge.updater.path_launcher": lambda: launcher,
        "dot_bridge.updater.resolve_profile": lambda **kw: ctx,
        "dot_bridge.autostart.installed_command": lambda: launcher,
        "dot_bridge.autostart.scheduler.settings": lambda *a: spec,
        "dot_bridge.autostart.scheduler.inspect": lambda *a: (False, False),
        "dot_bridge.autostart.scheduler.windows_gateway": lambda *a: False,
        "dot_bridge.autostart._saved_settings": lambda home: {"port": 18426},
        "dot_bridge.autostart._wired": lambda *a: True,
        "dot_bridge.autostart.gateway_info": lambda *a: {"running": False},
        "dot_bridge.remote_mcp._port_free": lambda port: True,
        "dot_bridge.remote_mcp.SKILL_PATH": skill,
        "dot_bridge.remote_mcp.launcher_command": lambda: "dot_bridge",
        "dot_bridge.remote_mcp.documentation_payload": lambda: ({}, "abcdef", [], ""),
        "dot_bridge.env_access.computer_environment": lambda *a: "pc-1",
        "dot_bridge.env_access.EnvService.status": lambda *a: {"status": "connected", "phase": "running"},
        "dot_bridge.tailnet_worker.TailnetConfig.credentials": lambda self: ("api_token", "fixture"),
        "dot_bridge.tailnet_worker.TailscaleApi._send": lambda *a, **kw: (
            200,
            {"content-type": "application/hujson", "etag": "fixture"},
            b'{"tagOwners":{"tag:dot-cloud-workers":[]}}',
        ),
        "dot_bridge.headless.DotsBackendClient": lambda *a, **kw: nullcontext(backend),
        "dot_bridge.headless._sandbox": lambda: "bwrap",
        "dot_bridge.runtime_env.codex_cli_version_info": lambda: version,
        "dot_bridge.runtime_env.codex_desktop_version_info": lambda: version,
        "dot_bridge.runtime_env.clock_skew_report": lambda: {"status": "ok"},
        "dot_bridge.cli.resolve_iana_timezone": lambda: "UTC",
        "dot_bridge.contract.default_checks": lambda: checks,
        # A check of the stand-in takes a millisecond now and then.
        "dot_bridge.contract.run_checks": partial(contract.run_checks, clock=lambda: 1.0),
        "dot_bridge.worker_plane.WorkerPool.janitor_pass": lambda self: None,
        # Pin build inputs before formatting, including MCP's text and structured copies.
        "dot_bridge.__version__": "1.2.3",
        "dot_bridge.cli.__version__": "1.2.3",
        "dot_bridge.distribution.__version__": "1.2.3",
        "dot_bridge.distribution.source_commit": lambda *a: "c0" * 6,
        "dot_bridge.gateway._code_version": lambda: "1.2.3+" + "ab" * 32,
        # A loaded machine needs longer for the first capability read than a client may wait.
        "dot_bridge.capability_cache.COLD_WAIT_S": 60,
        "dot_bridge.agents.spec_hash": lambda: "ab" * 6,
        "dot_bridge.agent_spec.skill_stamp": lambda: "ab" * 6,
        "dot_bridge.distribution.DIST": Mock(read_text=lambda name: "{}"),
        "dot_bridge.cli.resolve_profile": lambda **kw: ctx,
        "dot_bridge.cli.discover_profiles": lambda *a, **kw: [ProfileInfo(ctx.name, home)],
        "dot_bridge.cli.AuthManager": lambda *a, **kw: object(),
        "dot_bridge.cli.DotsBackendClient": lambda *a, **kw: nullcontext(backend),
        "dot_bridge.cli.AsbClient": lambda *a, **kw: nullcontext(bundle.asb),
        "dot_bridge.cli.ProjectSessionManager": lambda *a, **kw: bundle.sessions,
        "dot_bridge.cli.DelegationManager": lambda *a, **kw: bundle.delegates,
        "dot_bridge.env_access.open_target": lambda *a, **kw: opened(kw["target"]),
        "dot_bridge.mcp_stdio._env_access": lambda dispatcher, args, ctx: opened(args["target"]),
    }.items():
        stack.enter_context(patch(target, value))
    registry.upsert("project-1", {"thread_id": "thread-1", "status": "active", "turn_count": 1, "total_tokens": 17})
    bundle.ledger.record_turn(
        profile=ctx.name,
        plane="worker",
        status="completed",
        project_id="project-1",
        turn_id="turn-1",
        model="sample",
        effort="high",
        wall_ms=240,
        account="member-1",
        pool="team",
        surface="messages",
        client="sample",
        ts="2024-01-02T11:00:00Z",
        usage={"input_tokens": 12, "output_tokens": 5},
    )
    server = mcp_stdio.McpDispatcher(ctx, client_factory=lambda _: bundle, tool_set="full")
    stack.callback(server.close)
    team = server.team
    transport, principal = team._custody()
    team._save(
        dict(
            v=1,
            name="sample",
            id="generation-1",
            helpers=["sample"],
            created_at="2024-01-02T12:00:00Z",
            owner=team.session,
            owner_transport=transport,
            owner_principal=principal,
            status="completed",
            turn=1,
            backend="dots",
            environment={"mode": "none"},
            workspace="off",
            timeout=100,
            requests=[],
            turns=[dict(turn=1, status="completed", text="Done.", settings={})],
        )
    )
    return server


ABSENT = "env-" + "0" * 31 + "2"
PENDING = "env-" + "0" * 31 + "3"
# Compute-line read-only commands (0.2.0). Each runs against one seeded lease that waits for cleanup and one
# handle with no record; the value is the exit code the command returns for that state.
COMPUTE_CLI = {
    f"compute status {ABSENT}": 0,
    f"compute status {PENDING}": 1,
    "compute reap --dry-run": 0,
    f"compute reap {PENDING} --dry-run": 0,
    # The guest control reply comes from a running guest; without a running lease both refuse the same way.
    f"compute guest status {ABSENT}": 1,
    f"compute guest ident {ABSENT}": 1,
}
COMPUTE_MCP = {
    "compute_list": ({"offline": True}, []),
    "compute_status": ({"lease": ABSENT}, [{"lease": PENDING}]),
    "compute_reap": ({"dry_run": True}, [{"lease": PENDING, "dry_run": True}]),
}


def compute_line():
    """True for a tree whose package has the compute lease commands (the 0.2.0 line)."""
    import importlib.util

    return importlib.util.find_spec("dot_bridge.compute_lifecycle") is not None


def seeded_compute(stack):
    """One lease row that waits for cleanup, written through the lease store, with the profile principal pinned at
    its source (the auth file is never read)."""
    import hashlib

    from dot_bridge.compute_draft import SCHEMA
    from dot_bridge.env_access import Environments

    class LocalTime(dt.datetime):
        def astimezone(self, tz=None):
            return super().astimezone(tz or dt.UTC)

    stack.enter_context(patch("dot_bridge.compute_lifecycle.datetime", LocalTime))
    account = hashlib.sha256(b"account").hexdigest()
    principal = {
        "profile": str(Path("profile").resolve()),
        "principal": hashlib.sha256(b"principal").hexdigest(),
        "account": account,
    }
    stack.enter_context(patch("dot_bridge.compute_draft.context", lambda manager: principal))
    row = dict(
        mode="draft",
        created=1704196000,
        create_at=1704196000,
        state="cleanup_pending",
        account=account,
        owner=None,
        create_intent=True,
        environment_config_id="asenvcfg_unrestricted",
        environment_id="environment-1",
        draft_id="draft-1",
        compute={
            "schema": SCHEMA,
            "class": "dot_draft",
            "generation": PENDING,
            "session_bound": False,
            "reservation": {"session": PENDING, "worker": PENDING},
            "context": principal,
            "ttl_seconds": 3600,
            "grant": 1704200000,
            "guest_options": {"net": "passt"},
            "uml_identity": {"name": "fixture"},
            "guest_net": "passt",
            "guest_engine": "inproc",
            "checkpoint": None,
        },
    )
    store = Environments(Path("profile"), None, None)
    store._store(PENDING, row)
    stack.callback(store._store, PENDING, None)


def render_cli(command, expect=0):
    argv = command.split()
    output = io.StringIO()
    with ExitStack() as stack, redirect_stdout(output):
        # Gateways that run on this computer are no input of a fixture.
        stack.enter_context(patch("dot_bridge.gateway_lines.processes", return_value=()))
        stack.enter_context(patch("dot_bridge.updater.serve_gateways", return_value={"gateways": []}))
        if command == "version":
            stack.enter_context(patch("dot_bridge.distribution.CHECKOUT", {"root": "/fixture/source"}))
            launcher = SimpleNamespace(resolve=lambda: "/fixture/bin/dot_bridge")
            stack.enter_context(patch("dot_bridge.distribution.installed_command", return_value=launcher))
        if command.startswith("backups "):
            index = {
                path.name: [idx, 1] for idx, path in enumerate(sorted(Path("profile").glob("*.dot_bridge-backup-*")))
            }
            stack.enter_context(patch("dot_bridge.install_mcp._backup_index", return_value=(Path("index"), index)))
            stack.enter_context(
                patch("dot_bridge.install_mcp._backup_identity", side_effect=lambda path: index[path.name])
            )
        if command.startswith("env gc "):
            handle = argv[argv.index("--forget") + 1]
            stack.enter_context(
                patch(
                    "dot_bridge.env_access.Environments._read_lease_map",
                    return_value={handle: {"mode": "draft", "state": "cleanup_pending", "environment_id": "old-1"}},
                )
            )
            stack.enter_context(patch("dot_bridge.env_access.Environments._reservation", return_value=None))
            stack.enter_context(patch("dot_bridge.env_access.EnvService.status", return_value={"phase": "stopped"}))
        if command.startswith("doctor"):
            # Windows prints another sign-in line. A sample shows the one for a POSIX shell on each system.
            from dot_bridge import post_install

            login = post_install._login_command
            stack.enter_context(
                patch.object(
                    post_install, "_login_command", lambda home, binary, **_: login(home, binary, powershell=False)
                )
            )
        if command.startswith("remote-mcp"):
            stack.enter_context(patch("sys.executable", "/fixture/bin/python"))
        if command.startswith("compute "):
            # The holder of a lease's work lock notes when its process started. Linux reads that outside the inputs.
            stack.enter_context(patch("dot_bridge.worker_plane._process_start", return_value="1"))
        code = cli.main([*argv, "--json"])
    if command.startswith(("fleet watch", "exec watch", "watch-codex", "dot watch --")) and not code:
        return [json.loads(line) for line in output.getvalue().splitlines()]
    payload = json.loads(output.getvalue())
    if command in {"doctor", "doctor --local-only"} and code == 1 and payload.get("ok") is False:
        return payload
    if expect and code == expect:
        return payload
    if code:
        raise ValueError(f"{command} exited {code}: {payload}")
    return payload


def render_call(server, name, args):
    reply = server.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    )
    return reply["result"]


def render():
    with ExitStack() as stack:
        server = configured(stack)
        records = {}
        for command in CLI:
            key = re.sub(r"[^a-z0-9]+", "-", command).strip("-")
            if command.startswith("mcp-probe "):
                key = "mcp-probe"
            if key in records:
                raise ValueError(f"Duplicate fixture name: {key}")
            records[key] = {"command": f"dot_bridge {command} --json", "value": render_cli(command)}
        for name, args in MCP.items():
            success = render_call(server, name, args)
            if success["isError"]:
                raise ValueError(f"{name}: {success}")
            error = render_call(server, name, {**args, "unexpected_fixture_argument": True})
            if not error["isError"]:
                raise ValueError(f"{name} accepted an unexpected argument")
            records[name] = {"command": name, "value": {"success": success, "error": error}}
        for group in (
            "model",
            "project",
            "profile",
            "plane",
            "effort",
            "day",
            "host",
            "account",
            "pool",
            "surface",
            "client",
        ):
            command = "analytics --offline --group-by " + group
            records["analytics-group-" + group] = {
                "command": "dot_bridge " + command + " --json",
                "value": render_cli(command),
            }
        for name, variants in {
            "dot_quota": [{"include_history": True}, {"include_breakdown": True}],
            "dot_usage": [{"include_history": True}, {"include_breakdown": True}],
            "dot_threads": [{"thread_id": "thread-1"}, {"root_only": True}],
            "dot_list": [{"refresh": True}],
            "worker_wait": [{"names": ["sample"], "timeout_s": 0, "include_text": False}],
        }.items():
            responses = [render_call(server, name, arguments) for arguments in variants]
            if any(reply["isError"] for reply in responses):
                raise ValueError(f"Unsuccessful fixture variant: {name} {responses}")
            records[name]["value"]["variants"] = responses
        # PC file reads are refused by the production target policy.
        refusal = render_call(server, "env_read", {"target": "pc", "path": "/workspace/example.txt"})
        if not refusal["isError"]:
            raise ValueError("PC target unexpectedly accepted env_read")
        records["env_read"]["value"]["pc_refusal"] = refusal
        if compute_line():
            with ExitStack() as seeded:
                seeded_compute(seeded)
                for command, expect in COMPUTE_CLI.items():
                    key = re.sub(r"[^a-z0-9]+", "-", command).strip("-")
                    if key in records:
                        raise ValueError(f"Duplicate fixture name: {key}")
                    records[key] = {"command": f"dot_bridge {command} --json", "value": render_cli(command, expect)}
                    if expect:
                        records[key]["exit_code"] = expect
                for name, (args, variants) in COMPUTE_MCP.items():
                    success = render_call(server, name, args)
                    if success["isError"]:
                        raise ValueError(f"{name}: {success}")
                    error = render_call(server, name, {**args, "unexpected_fixture_argument": True})
                    if not error["isError"]:
                        raise ValueError(f"{name} accepted an unexpected argument")
                    records[name] = {"command": name, "value": {"success": success, "error": error}}
                    if variants:
                        records[name]["value"]["variants"] = [render_call(server, name, a) for a in variants]
        records["tools-list"] = {"command": "tools/list", "value": server._handle_tools_list()}
        return records


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    destination = args.out.resolve()
    # The guard below compares resolved paths. The folder for temporary files can be a link or a short name of Windows.
    with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as temp, chdir(temp):
        home = Path(temp)
        tempfile.tempdir = temp  # The preview of an update has a folder of its own, which it also removes.
        for name in tuple(os.environ):
            if name.upper().startswith(("DOT_BRIDGE", "RDV_", "CLAUDE", "CG_PROFILE", "CODEX_")):
                del os.environ[name]
        for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME"):
            os.environ[name] = temp
        os.environ["CODEX_HOME"] = str(home / "profile")
        # The install preview reports the names of forwarded uv settings.
        os.environ.pop("UV_PYTHON_INSTALL_DIR", None)
        os.environ["UV_OFFLINE"] = "1"

        allowed = (
            destination,
            home,
            Path(sys.prefix).resolve(),
            Path(sys.base_prefix).resolve(),
            Path(cli.__file__).resolve().parents[2],
            Path(cli.__file__).resolve().parents[4] / "skills",
        )
        # The name of a remote home holds a mark of this computer and of this folder. A fixture has to be the same everywhere.
        remote_mcp.owner_mark = lambda home: "fixture-home"
        output_path = os.path.normcase(os.path.realpath(destination))

        rendering = True

        def offline(event, args):
            if event.startswith("socket.") or event in {"subprocess.Popen", "os.system", "os.startfile"}:
                raise RuntimeError(f"Unexpected external operation: {event}")
            if rendering and event == "open" and isinstance(args[0], (str, bytes)):
                path = Path(os.fsdecode(args[0]))
                if str(path).lower() == os.devnull:
                    return
                resolved_path = path.resolve()
                if os.path.normcase(os.path.realpath(path)) != output_path and not any(
                    resolved_path.is_relative_to(base) for base in allowed
                ):
                    raise RuntimeError(f"Unexpected file outside the isolated inputs: {path.name}")
                if path.name.lower() == "auth.json" and not path.resolve().is_relative_to(home):
                    raise RuntimeError("Unexpected auth file outside the fixture home")

        sys.addaudithook(offline)
        try:
            records = render()
        finally:
            # POSIX removes the scratch directory with fd-relative opens after restoring cwd.
            rendering = False
    destination.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
