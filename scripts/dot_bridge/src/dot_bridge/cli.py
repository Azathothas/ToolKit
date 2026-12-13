"""Command-line interface and `doctor` diagnostics for dot_bridge.

Supports global flags (`--json`, `--profile`, `--codex-home`, `--config`,
`--allow-cross-profile`, `--allow-direct-refresh`, `--base-url`, `--asb-url`)
both BEFORE and AFTER any subcommand.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tomllib
from pathlib import Path
from typing import Any

from . import __version__
from .acp import AcpAdapter, run_acp_stdio
from .analytics import AnalyticsLedger, QuotaInspector, discover_unified_models
from .asb import DEFAULT_APPROVAL_POLICY, DEFAULT_SANDBOX_MODE, AsbClient
from .auth import AuthManager, load_auth_file
from .backend import DotsBackendClient, dot_display_label
from .delegate import DelegationManager
from .errors import BridgeError, ValidationError, redact_text
from .exec_proxy import ExecWsProxy
from .exec_recorder import ExecPolicyGuard, default_exec_log_dir
from .exec_store import (
    find_and_kill_dot_processes,
    get_agent_activity,
    get_command_output,
    summarize_agents,
    watch_exec_events,
)
from .exec_wrapper import format_wiring_instructions, run_exec_wrapper
from .http_server import (
    DEFAULT_BIND_HOST,
    DEFAULT_BIND_PORT,
    HttpGatewayConfig,
    create_http_server,
    load_token_file,
    parse_token_specs,
)
from .install_mcp import MCP_SERVER_NAME, install_launchers, install_mcp_for_targets
from .mcp_stdio import McpDispatcher, run_stdio_server
from .profiles import ProfileContext, discover_profiles, resolve_profile
from .runtime_env import (
    detect_codex_cli_version,
    detect_codex_desktop_version,
    find_codex_binary,
    is_http2_available,
    resolve_iana_timezone,
)
from .sessions import DEFAULT_FANOUT_WORKERS, ProjectSessionManager, parse_context_window_arg
from .watch import watch_events
from .ws import DotsWsClient, wait_for_dot_reply


def _make_global_parent(*, suppress_defaults: bool) -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    d_bool = argparse.SUPPRESS if suppress_defaults else False
    d_val = argparse.SUPPRESS if suppress_defaults else None
    parent.add_argument("--json", action="store_true", dest="as_json", default=d_bool, help="Emit JSON output.")
    parent.add_argument("--profile", default=d_val, help="Target cg_profile name or alias.")
    parent.add_argument(
        "--codex-home",
        default=d_val,
        help="Explicit CODEX_HOME directory (never falls back if missing).",
    )
    parent.add_argument("--config", dest="cg_config", default=d_val, help="Override ~/.cg_profiles.json path.")
    parent.add_argument(
        "--allow-cross-profile",
        action="store_true",
        default=d_bool,
        help="Permit per-call cross-profile access.",
    )
    parent.add_argument(
        "--allow-direct-refresh",
        action="store_true",
        default=d_bool,
        help="Allow auth.lock direct OAuth refresh.",
    )
    parent.add_argument("--base-url", default=d_val, help="Override Plane 1 ChatGPT backend-api URL.")
    parent.add_argument("--asb-url", default=d_val, help="Override Plane 2 Codex Cloud ASB gRPC URL.")
    return parent


def _build_parser() -> argparse.ArgumentParser:
    root_globals = _make_global_parent(suppress_defaults=False)
    sub_globals = _make_global_parent(suppress_defaults=True)

    parser = argparse.ArgumentParser(
        prog="dot_bridge",
        description="Multi-profile bridge for ChatGPT Dots and isolated aeon_child subagents.",
        parents=[root_globals],
    )

    sub = parser.add_subparsers(dest="command", required=True)

    def _add(name: str, help_text: str, *, aliases: list[str] | None = None) -> argparse.ArgumentParser:
        return sub.add_parser(name, aliases=aliases or [], help=help_text, parents=[sub_globals])

    _add("version", "Print dot_bridge version.")
    _add("profiles", "List discovered cg_profile entries.")

    p_list = _add("list", "List Dots on the active account.")
    p_list.add_argument("--refresh", action="store_true", help="Bypass TTL cache.")

    p_send = _add("send", "Send a message to a Dot room.")
    p_send.add_argument("text", help="Message text to send.")
    p_send.add_argument("--dot", help="Dot display name or id.")
    p_send.add_argument("--reply-to", help="Message id to reply to.")
    p_send.add_argument("--idempotency-token", help="Caller-supplied idempotency token.")

    p_read = _add("read", "Read messages from a Dot room.")
    p_read.add_argument("--dot", help="Dot display name or id.")
    p_read.add_argument("--limit", type=int, default=20)
    p_read.add_argument("--after", help="Return messages newer than this message id.")
    p_read.add_argument("--before", help="Return messages older than this message id.")
    p_read.add_argument("--around", help="Return messages around this message id.")
    p_read.add_argument("--reply-root", help="Filter by reply_root_message_id.")
    p_read.add_argument("--wait", type=float, default=0.0, help="Wait up to N seconds for a Dot reply.")

    p_react = _add("react", "Add or remove a reaction on a message.")
    p_react.add_argument("message_id")
    p_react.add_argument("reaction")
    p_react.add_argument("--dot")
    p_react.add_argument("--remove", action="store_true")

    p_mark = _add("mark-read", "Mark a Dot room read.")
    p_mark.add_argument("--dot")
    p_mark.add_argument("--last-read-at")

    p_up = _add("upload", "Upload a file to a Dot room.")
    p_up.add_argument("path")
    p_up.add_argument("--dot")

    p_down = _add("download", "Download a file from a Dot room.")
    p_down.add_argument("file_id")
    p_down.add_argument("dest")
    p_down.add_argument("--dot")

    p_elic = _add("elicitation", "Inspect or respond to a message elicitation.")
    p_elic.add_argument("message_id")
    p_elic.add_argument("--dot")
    p_elic.add_argument("--respond-json", help="JSON object payload to submit as elicitation response.")

    p_threads = _add("threads", "List threads for a Dot or start a new Dot thread.")
    p_threads.add_argument("--dot")
    p_threads.add_argument("--thread-id", help="Reverse-lookup Dot by thread id.")
    p_threads.add_argument("--root-only", action="store_true")
    p_threads.add_argument("--start", action="store_true")
    p_threads.add_argument("--limit", type=int, default=100)

    p_comp = _add("computers", "List or act on computers linked to a Dot.")
    p_comp.add_argument("--dot")
    p_comp.add_argument("--include-cloud", action="store_true")
    p_comp.add_argument("--action", choices=["connect", "connect-and-replace", "disconnect"])
    p_comp.add_argument("--environment-id")

    p_env = _add("environment", "Inspect or act on a Dot environment.")
    p_env.add_argument("--dot")
    p_env.add_argument("--action", choices=["status", "wake", "recreate"], default="status")

    p_rt = _add("runtime", "Pause or resume a Dot runtime.")
    p_rt.add_argument("action", choices=["pause", "resume"])
    p_rt.add_argument("--dot")

    p_auto = _add("automations", "List or act on Dot automations.")
    p_auto.add_argument("--dot")
    p_auto.add_argument("--action", choices=["set_status", "remove"])
    p_auto.add_argument("--payload-json")

    p_act = _add("activity", "List Dot activity topics or items.")
    p_act.add_argument("--dot")
    p_act.add_argument("--topic-id")

    p_plug = _add("plugins", "List installed plugins for a Dot.")
    p_plug.add_argument("--dot")

    p_usage = _add("usage", "Show /wham/usage account quota and optional history/breakdown.")
    p_usage.add_argument("--history", action="store_true", help="Include /wham/usage/plan_limit_history.")
    p_usage.add_argument("--breakdown", action="store_true", help="Include daily workspace user token breakdown.")
    p_usage.add_argument("--credits", action="store_true", help="Include /wham/rate-limit-reset-credits.")

    p_models = _add("models", "List unified Codex Cloud models (ASB + /wham/models context windows).")
    p_models.add_argument("--include-hidden", action="store_true", help="Include hidden models from /wham/models.")

    p_quota = _add("quota", "Show unified Plane 2 + Plane 1 quota and hidden Dot signals.")
    p_quota.add_argument("--history", action="store_true", help="Include plan limit history.")
    p_quota.add_argument("--breakdown", action="store_true", help="Include daily token breakdown.")
    p_quota.add_argument("--flags", action="store_true", help="Include non-PII account plan flags.")

    p_an = _add("analytics", "Summarize local zero-PII token, latency, and quota telemetry.", aliases=["stats"])
    p_an.add_argument("--since", help="Relative window (e.g. 24h, 7d) or ISO-8601 UTC timestamp.")
    p_an.add_argument("--project", help="Filter telemetry to one project_id.")
    p_an.add_argument("--group-by", choices=["model", "project", "profile", "plane", "effort", "day"])
    p_an.add_argument("--history", action="store_true", help="Attach server plan_limit_history.")
    p_an.add_argument("--breakdown", action="store_true", help="Attach server daily token breakdown.")

    p_proj = _add("project", "Manage isolated per-project persistent sessions and parallel fanout.")
    psub = p_proj.add_subparsers(dest="project_command", required=True)

    p_prun = psub.add_parser(
        "run", help="Run a turn inside an isolated persistent project session.", parents=[sub_globals]
    )
    p_prun.add_argument("project_id", help="Project identifier (1-64 chars matching [A-Za-z0-9._-]).")
    p_prun.add_argument("prompt", help="Prompt text for this project turn.")
    p_prun.add_argument("--plane", choices=["subagent", "room"], default="subagent")
    p_prun.add_argument("--dot", help="Dot display name or id (when plane=room or fallback-plane=room).")
    p_prun.add_argument("--model", help="Override model slug.")
    p_prun.add_argument("--effort", help="Reasoning effort (low, medium, high, xhigh, max, ultra, persistent).")
    p_prun.add_argument("--service-tier", help="Optional service tier (e.g. fast).")
    p_prun.add_argument(
        "--context-window",
        help="Context window override (32000..872000 or 'default' to opt out of dynamic max).",
    )
    p_prun.add_argument("--fallback-plane", choices=["none", "room"], default="none")
    p_prun.add_argument("--ephemeral", action="store_true", help="Do not persist a remote thread.")
    p_prun.add_argument("--timeout", type=float, default=240.0)
    p_prun.add_argument("--sandbox-mode", default=DEFAULT_SANDBOX_MODE)
    p_prun.add_argument("--approval-policy", default=DEFAULT_APPROVAL_POLICY)
    p_prun.add_argument("--allow-danger-sandbox", action="store_true")

    p_pfan = psub.add_parser(
        "fanout", help="Run isolated turns across multiple projects in parallel.", parents=[sub_globals]
    )
    p_pfan.add_argument("--tasks-json", help="JSON array of {project_id, prompt, ...} objects.")
    p_pfan.add_argument("--tasks-file", help="Path to JSON file containing an array of fanout tasks.")
    p_pfan.add_argument("--max-workers", type=int, default=DEFAULT_FANOUT_WORKERS)
    p_pfan.add_argument("--plane", choices=["subagent", "room"], default="subagent")
    p_pfan.add_argument("--model")
    p_pfan.add_argument("--effort")
    p_pfan.add_argument("--fallback-plane", choices=["none", "room"], default="none")
    p_pfan.add_argument("--timeout", type=float, default=240.0)
    p_pfan.add_argument("--allow-danger-sandbox", action="store_true")

    psub.add_parser("list", help="List isolated project sessions for this profile.", parents=[sub_globals])

    p_pstat = psub.add_parser(
        "status", help="Show session metadata and analytics for one project.", parents=[sub_globals]
    )
    p_pstat.add_argument("project_id")

    p_prst = psub.add_parser("reset", help="Reset a project's remote thread binding.", parents=[sub_globals])
    p_prst.add_argument("project_id")
    p_prst.add_argument("--no-archive-remote", action="store_true")

    p_parc = psub.add_parser("archive", help="Archive a project's remote thread.", parents=[sub_globals])
    p_parc.add_argument("project_id")
    p_parc.add_argument("--remove", action="store_true", help="Remove project record from sessions.json.")

    p_pgc = psub.add_parser("gc", help="Archive and prune stale project sessions.", parents=[sub_globals])
    p_pgc.add_argument("--max-age-hours", type=float, default=168.0)
    p_pgc.add_argument("--no-archive-remote", action="store_true")

    p_del = _add("delegate", "Delegate a task to an aeon_child subagent or Dot room.")
    p_del.add_argument("task")
    p_del.add_argument("--mode", choices=["subagent", "room"], default="subagent")
    p_del.add_argument("--dot")
    p_del.add_argument("--model")
    p_del.add_argument("--effort", help="Reasoning effort override.")
    p_del.add_argument(
        "--context-window",
        help="Context window override (32000..872000 or 'default' to opt out of dynamic max).",
    )
    p_del.add_argument("--service-tier", help="Optional service tier (e.g. fast).")
    p_del.add_argument("--timeout", type=float, default=240.0)
    p_del.add_argument("--sandbox-mode", default=DEFAULT_SANDBOX_MODE)
    p_del.add_argument("--approval-policy", default=DEFAULT_APPROVAL_POLICY)
    p_del.add_argument("--allow-danger-sandbox", action="store_true")

    p_watch = _add("watch", "Watch real-time Dot WebSocket events.")
    p_watch.add_argument("--dot")
    p_watch.add_argument("--route-to-thread", help="Deliver Dot replies into a local Codex thread id.")
    p_watch.add_argument("--timeout", type=float, help="Stop watching after N seconds.")
    p_watch.add_argument("--heartbeat", type=float, default=30.0)
    p_watch.add_argument("--max-events", type=int)

    p_doc = _add("doctor", "Check auth, profile isolation, MCP config, and codex availability.")
    p_doc.add_argument("--live", action="store_true", help="Also ping ChatGPT backend (/tbo) live.")

    p_imcp = _add("install-mcp", "Wire [mcp_servers.dot_bridge] into Codex config.toml.")
    p_imcp.add_argument("--all-profiles", action="store_true")
    p_imcp.add_argument("--uninstall", action="store_true")
    p_imcp.add_argument("--dry-run", action="store_true")

    p_inst = _add("install", "Install launcher shims into ~/bin without editing PATH.")
    p_inst.add_argument("--dest", help="Destination directory (default: ~/bin).")
    p_inst.add_argument("--dry-run", action="store_true")

    p_mcp = _add("mcp", "Run the stdio MCP server.")
    p_mcp.add_argument(
        "--allowed-file-root", help="Root directory permitted for dot_upload_file/dot_download_file (default: CWD)."
    )
    p_mcp.add_argument("--disable-file-tools", action="store_true", help="Disable file upload/download MCP tools.")
    p_mcp.add_argument(
        "--disable-destructive-tools", action="store_true", help="Disable destructive MCP mutation tools."
    )
    p_mcp.add_argument(
        "--allow-danger-sandbox", action="store_true", help="Allow dangerous sandbox policies on aeon_child."
    )

    p_acp = _add("acp", "Run the ACP stdio adapter.")
    p_acp.add_argument("--mode", choices=["subagent", "room"], default="subagent")
    p_acp.add_argument("--dot")
    p_acp.add_argument("--model")
    p_acp.add_argument("--effort")
    p_acp.add_argument(
        "--context-window",
        help="Context window override (32000..872000 or 'default' to opt out of dynamic max).",
    )

    p_serve = _add("serve", "Run the opt-in Streamable-HTTP /mcp and OpenAI-compat gateway.")
    p_serve.add_argument("--host", default=DEFAULT_BIND_HOST)
    p_serve.add_argument("--port", type=int, default=DEFAULT_BIND_PORT)
    p_serve.add_argument(
        "--token-file",
        action="append",
        default=[],
        help="File containing newline-separated bearer tokens or sha256:HEX.",
    )
    p_serve.add_argument(
        "--token", action="append", default=[], help="Bearer token (or PROFILE=TOKEN). Prefer --token-file."
    )
    p_serve.add_argument(
        "--token-sha256", action="append", default=[], help="Pre-hashed SHA-256 token (or PROFILE=HASH)."
    )
    p_serve.add_argument("--allowed-host", action="append", default=[], help="Additional Host header allowlist entry.")
    p_serve.add_argument(
        "--allowed-file-root", help="Opt-in root directory for /mcp file tools (disabled by default on serve)."
    )
    p_serve.add_argument(
        "--enable-destructive-tools",
        action="store_true",
        help="Enable destructive /mcp tools (disabled by default on serve).",
    )
    p_serve.add_argument(
        "--allow-danger-sandbox", action="store_true", help="Allow dangerous sandbox policies on aeon_child."
    )
    p_serve.add_argument("--rate-limit", type=int, default=120, help="Max requests per minute per principal.")
    p_serve.add_argument("--default-plane", choices=["subagent", "room"], default="subagent")
    p_serve.add_argument("--dot", help="Default Dot when using room plane.")

    p_exec = _add("exec", "Plane 3 codex exec-server recorder, policy proxy, wrapper, and process control.")
    esub = p_exec.add_subparsers(dest="exec_command", required=True)

    p_ewrap = esub.add_parser(
        "wrap",
        help="Run as CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH wrapper around stock codex exec-server.",
        parents=[sub_globals],
    )
    p_ewrap.add_argument("--codex-bin", help="Explicit path to real codex binary.")
    p_ewrap.add_argument("--log-dir", help="Override daily JSONL log directory.")
    p_ewrap.add_argument("--read-only-fs", action="store_true", help="Block mutating fs/* exec-server RPCs.")
    p_ewrap.add_argument(
        "--deny-cmd-regex", action="append", default=[], help="Regex blocking matching process/start commands."
    )
    p_ewrap.add_argument(
        "--print-wiring", action="store_true", help="Print stock codex exec-server wiring commands and exit."
    )
    p_ewrap.add_argument("exec_args", nargs=argparse.REMAINDER, help="Arguments passed from Codex Desktop.")

    p_eproxy = esub.add_parser(
        "proxy", help="Run standalone loopback WebSocket recording & guardrail proxy.", parents=[sub_globals]
    )
    p_eproxy.add_argument(
        "--listen", default="127.0.0.1:18427", help="Loopback bind HOST:PORT (default 127.0.0.1:18427)."
    )
    p_eproxy.add_argument("--upstream", default="ws://127.0.0.1:18428", help="Upstream loopback exec-server ws:// URL.")
    p_eproxy.add_argument("--log-dir", help="Override daily JSONL log directory.")
    p_eproxy.add_argument("--read-only-fs", action="store_true", help="Block mutating fs/* exec-server RPCs.")
    p_eproxy.add_argument(
        "--deny-cmd-regex", action="append", default=[], help="Regex blocking matching process/start commands."
    )
    p_eproxy.add_argument(
        "--print-wiring", action="store_true", help="Print stock codex exec-server wiring commands and exit."
    )

    p_ewatch = esub.add_parser("watch", help="Live tail Plane 3 exec-server daily JSONL events.", parents=[sub_globals])
    p_ewatch.add_argument("--log-dir", help="Override daily JSONL log directory.")
    p_ewatch.add_argument("--output", action="store_true", help="Include process output chunks.")
    p_ewatch.add_argument("--all", action="store_true", dest="show_all", help="Replay today's file from start.")
    p_ewatch.add_argument("--timeout", type=float, help="Stop watching after N seconds.")
    p_ewatch.add_argument("--max-events", type=int, help="Stop after N events.")

    p_eagents = esub.add_parser("agents", help="Summarize Plane 3 recorded agent threads.", parents=[sub_globals])
    p_eagents.add_argument("--log-dir", help="Override daily JSONL log directory.")
    p_eagents.add_argument("--days", type=int, default=3)

    p_eact = esub.add_parser("activity", help="Inspect recent exec-server events for a thread.", parents=[sub_globals])
    p_eact.add_argument("thread_id")
    p_eact.add_argument("--log-dir", help="Override daily JSONL log directory.")
    p_eact.add_argument("--limit", type=int, default=50)
    p_eact.add_argument("--days", type=int, default=3)

    p_eout = esub.add_parser("output", help="Show redacted command output for a tool_call_id.", parents=[sub_globals])
    p_eout.add_argument("tool_call_id")
    p_eout.add_argument("--log-dir", help="Override daily JSONL log directory.")
    p_eout.add_argument("--days", type=int, default=3)
    p_eout.add_argument("--max-chars", type=int, default=32_768)

    p_ekill = esub.add_parser(
        "kill", help="Find/terminate local processes tagged with CODEX_THREAD_ID.", parents=[sub_globals]
    )
    p_ekill.add_argument("thread_id")
    p_ekill.add_argument("--tool-call", dest="tool_call_id", help="Optional CODEX_TOOL_CALL_ID filter.")
    p_ekill.add_argument("--dry-run", action="store_true", help="Report matched PIDs without terminating them.")

    p_erec = _add("exec-recorder", "Alias for `dot_bridge exec proxy` (loopback exec-server recorder & guardrails).")
    p_erec.add_argument("--listen", default="127.0.0.1:18427", help="Loopback bind HOST:PORT.")
    p_erec.add_argument("--upstream", default="ws://127.0.0.1:18428", help="Upstream loopback exec-server ws:// URL.")
    p_erec.add_argument("--log-dir", help="Override daily JSONL log directory.")
    p_erec.add_argument("--read-only-fs", action="store_true", help="Block mutating fs/* exec-server RPCs.")
    p_erec.add_argument(
        "--deny-cmd-regex", action="append", default=[], help="Regex blocking matching process/start commands."
    )
    p_erec.add_argument(
        "--print-wiring", action="store_true", help="Print stock codex exec-server wiring commands and exit."
    )

    return parser


def _emit(payload: Any, *, as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    elif isinstance(payload, str):
        sys.stdout.write(payload + "\n")
    else:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()


def _run_doctor(args: argparse.Namespace, pctx: ProfileContext) -> dict[str, Any]:
    advisories: list[str] = []
    if pctx.allow_cross_profile:
        advisories.append(
            "High-risk opt-in active: --allow-cross-profile permits cross-account access; "
            "keep disabled on paid accounts."
        )
    if args.allow_direct_refresh:
        advisories.append(
            "Opt-in active: --allow-direct-refresh calls auth.openai.com directly; "
            "prefer stock `codex app-server` refresh."
        )

    checks: dict[str, Any] = {
        "version": __version__,
        "profile": {
            "name": pctx.name,
            "codex_home": str(pctx.codex_home),
            "source": pctx.source,
            "exists": pctx.codex_home.is_dir(),
            "allow_cross_profile": pctx.allow_cross_profile,
        },
        "runtime": {
            "http2_available": is_http2_available(),
            "codex_cli_version": detect_codex_cli_version(),
            "codex_desktop_version": detect_codex_desktop_version(),
            "iana_timezone": resolve_iana_timezone(),
        },
        "discovered_profiles": [p.to_dict() for p in pctx.discovered],
        "codex_binary": find_codex_binary() or shutil.which("codex"),
    }

    issues: list[str] = []
    if not pctx.codex_home.is_dir():
        issues.append(f"CODEX_HOME does not exist: {pctx.codex_home}")

    try:
        creds = load_auth_file(pctx.codex_home)
        checks["auth"] = creds.to_safe_dict()
        if creds.claims.is_expired():
            issues.append("access_token is expired (run `codex login` or let refresh run)")
        days_left = creds.claims.plan_days_remaining()
        if days_left is not None and days_left <= 7.0:
            if days_left < 0:
                advisories.append(
                    f"Subscription plan_active_until ({creds.claims.chatgpt_subscription_active_until}) has passed."
                )
            else:
                advisories.append(
                    f"Subscription expires in {days_left:.1f} days ({creds.claims.chatgpt_subscription_active_until})."
                )
    except BridgeError as exc:
        checks["auth"] = {"ok": False, "error": str(exc)}
        issues.append(str(exc))

    config_toml = pctx.codex_home / "config.toml"
    mcp_status: dict[str, Any] = {
        "config_path": str(config_toml),
        "exists": config_toml.is_file(),
        "configured": False,
    }
    if config_toml.is_file():
        try:
            parsed = tomllib.loads(config_toml.read_text(encoding="utf-8-sig"))
            entry = (parsed.get("mcp_servers") or {}).get(MCP_SERVER_NAME)
            if isinstance(entry, dict):
                mcp_status["configured"] = True
                mcp_status["has_codex_home_arg"] = "--codex-home" in (entry.get("args") or [])
                mcp_status["has_env_vars_codex_home"] = "CODEX_HOME" in (entry.get("env_vars") or [])
                mcp_status["tool_timeout_sec"] = entry.get("tool_timeout_sec")
        except (OSError, tomllib.TOMLDecodeError) as exc:
            mcp_status["error"] = str(exc)
            issues.append(f"Invalid config.toml: {exc}")
    checks["mcp_config"] = mcp_status

    if args.live:
        auth = AuthManager(pctx.codex_home, allow_direct_refresh=args.allow_direct_refresh)
        with DotsBackendClient(auth, base_url=args.base_url) as backend:
            dots = backend.list_dots(use_cache=False)
            checks["live_ping"] = {
                "ok": True,
                "dot_count": len(dots),
                "dots": [d.get("display_name") for d in dots],
            }

    checks["ok"] = len(issues) == 0
    checks["issues"] = issues
    checks["advisories"] = advisories
    return checks


def _parse_listen_host_port(spec: str) -> tuple[str, int]:
    raw = (spec or "").strip()
    if raw.startswith("ws://"):
        raw = raw[5:]
    if ":" not in raw:
        raise ValidationError(f"Expected HOST:PORT for --listen (got {spec!r}).")
    host, port_s = raw.rsplit(":", 1)
    if not port_s.isdigit():
        raise ValidationError(f"Invalid port in --listen {spec!r}.")
    return host.strip("[]") or "127.0.0.1", int(port_s)


def main(argv: list[str] | None = None) -> int:
    # Direct argv[0] dispatch when invoked via a `dot_executor` / `dot-executor` symlink or shim.
    if argv is None and Path(sys.argv[0]).stem.lower() in ("dot_executor", "dot-executor"):
        try:
            return run_exec_wrapper(sys.argv[1:])
        except BridgeError as exc:
            sys.stderr.write(f"dot_executor: {exc}\n")
            sys.stderr.flush()
            return 1

    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "version":
            _emit({"version": __version__} if args.as_json else __version__, as_json=args.as_json)
            return 0

        if args.command == "profiles":
            profs = [
                p.to_dict() for p in discover_profiles(args.cg_config, require_config_exists=args.cg_config is not None)
            ]
            _emit({"profiles": profs}, as_json=args.as_json)
            return 0

        if args.command == "install":
            res = install_launchers(dest_dir=args.dest, dry_run=args.dry_run)
            _emit(res, as_json=args.as_json)
            return 0

        if args.command == "install-mcp":
            explicit_home = Path(args.codex_home).expanduser() if args.codex_home else None
            results = install_mcp_for_targets(
                codex_home=explicit_home,
                profile_name=args.profile,
                all_profiles=args.all_profiles,
                config_path=Path(args.cg_config) if args.cg_config else None,
                allow_cross_profile=args.allow_cross_profile,
                allow_direct_refresh=args.allow_direct_refresh,
                uninstall=args.uninstall,
                dry_run=args.dry_run,
            )
            _emit({"results": results}, as_json=args.as_json)
            return 0

        strict_mode = args.command in ("mcp", "serve", "acp")
        require_exists = args.command not in ("doctor", "exec", "exec-recorder")
        pctx = resolve_profile(
            codex_home=args.codex_home,
            profile=args.profile,
            allow_cross_profile=args.allow_cross_profile,
            require_existing_codex_home=require_exists,
            strict_profile_mode=strict_mode,
            config_path=args.cg_config,
        )

        if args.command == "exec-recorder" or (args.command == "exec" and args.exec_command == "proxy"):
            host, port = _parse_listen_host_port(args.listen)
            if args.print_wiring:
                up_port = 18428
                if ":" in args.upstream:
                    tail = args.upstream.rsplit(":", 1)[-1].split("/", 1)[0]
                    if tail.isdigit():
                        up_port = int(tail)
                text = format_wiring_instructions(
                    listen_port=port,
                    upstream_port=up_port,
                    read_only_fs=args.read_only_fs,
                )
                _emit({"wiring": text} if args.as_json else text, as_json=args.as_json)
                return 0
            log_dir = (
                Path(args.log_dir).expanduser().resolve() if args.log_dir else default_exec_log_dir(pctx.codex_home)
            )
            policy = ExecPolicyGuard.from_options(
                read_only_fs=args.read_only_fs,
                deny_cmd_regexes=args.deny_cmd_regex,
            )
            proxy = ExecWsProxy(
                upstream_url=args.upstream,
                listen_host=host,
                listen_port=port,
                log_dir=log_dir,
                policy=policy,
            )
            sys.stderr.write(f"dot_bridge exec proxy listening on {proxy.listen_url} -> {proxy.upstream_url}\n")
            sys.stderr.flush()
            proxy.serve_forever()
            return 0

        if args.command == "exec":
            ecmd = args.exec_command
            if ecmd == "wrap":
                if getattr(args, "print_wiring", False):
                    text = format_wiring_instructions(read_only_fs=args.read_only_fs)
                    _emit({"wiring": text} if args.as_json else text, as_json=args.as_json)
                    return 0
                pass_args = list(args.exec_args)
                if pass_args and pass_args[0] == "--":
                    pass_args = pass_args[1:]
                log_dir = (
                    Path(args.log_dir).expanduser().resolve() if args.log_dir else default_exec_log_dir(pctx.codex_home)
                )
                policy = ExecPolicyGuard.from_options(
                    read_only_fs=args.read_only_fs,
                    deny_cmd_regexes=args.deny_cmd_regex,
                )
                return run_exec_wrapper(
                    pass_args,
                    codex_bin=args.codex_bin,
                    codex_home=pctx.codex_home,
                    log_dir=log_dir,
                    policy=policy,
                )
            if ecmd == "watch":
                log_dir = (
                    Path(args.log_dir).expanduser().resolve() if args.log_dir else default_exec_log_dir(pctx.codex_home)
                )
                return watch_exec_events(
                    log_dir,
                    show_output=args.output,
                    show_all=args.show_all,
                    as_json=args.as_json,
                    timeout_seconds=args.timeout,
                    max_events=args.max_events,
                )
            if ecmd == "agents":
                log_dir = (
                    Path(args.log_dir).expanduser().resolve() if args.log_dir else default_exec_log_dir(pctx.codex_home)
                )
                _emit(summarize_agents(log_dir, days=args.days), as_json=args.as_json)
                return 0
            if ecmd == "activity":
                log_dir = (
                    Path(args.log_dir).expanduser().resolve() if args.log_dir else default_exec_log_dir(pctx.codex_home)
                )
                _emit(
                    get_agent_activity(log_dir, args.thread_id, limit=args.limit, days=args.days), as_json=args.as_json
                )
                return 0
            if ecmd == "output":
                log_dir = (
                    Path(args.log_dir).expanduser().resolve() if args.log_dir else default_exec_log_dir(pctx.codex_home)
                )
                _emit(
                    get_command_output(log_dir, args.tool_call_id, days=args.days, max_chars=args.max_chars),
                    as_json=args.as_json,
                )
                return 0
            if ecmd == "kill":
                _emit(
                    find_and_kill_dot_processes(args.thread_id, tool_call_id=args.tool_call_id, dry_run=args.dry_run),
                    as_json=args.as_json,
                )
                return 0

        if args.command == "doctor":
            report = _run_doctor(args, pctx)
            _emit(report, as_json=args.as_json)
            return 0 if report["ok"] else 1

        if args.command == "mcp":
            file_root: Path | None
            if args.disable_file_tools:
                file_root = None
            elif args.allowed_file_root:
                file_root = Path(args.allowed_file_root)
            else:
                file_root = Path.cwd()
            dispatcher = McpDispatcher(
                pctx,
                allow_direct_refresh=args.allow_direct_refresh,
                base_url=args.base_url,
                asb_url=args.asb_url,
                allowed_file_root=file_root,
                enable_destructive_tools=not args.disable_destructive_tools,
                allow_danger_sandbox=args.allow_danger_sandbox,
            )
            return run_stdio_server(dispatcher)

        if args.command == "acp":
            auth = AuthManager(pctx.codex_home, allow_direct_refresh=args.allow_direct_refresh)
            backend = DotsBackendClient(auth, base_url=args.base_url)
            asb = AsbClient(auth, asb_url=args.asb_url)
            ledger = AnalyticsLedger(pctx.codex_home)
            adapter = AcpAdapter(
                backend,
                asb,
                default_mode=args.mode,
                default_dot=args.dot,
                default_model=args.model,
                default_effort=args.effort,
                default_context_window=parse_context_window_arg(args.context_window),
                profile_name=pctx.name,
                ledger=ledger,
            )
            return run_acp_stdio(adapter)

        if args.command == "serve":
            env_token = os.environ.get("DOT_BRIDGE_HTTP_TOKEN")
            raw_tokens = list(args.token)
            if env_token and env_token.strip():
                raw_tokens.append(env_token.strip())
            principals_list = list(parse_token_specs(raw_tokens, already_hashed=False))
            principals_list.extend(parse_token_specs(list(args.token_sha256), already_hashed=True))
            for token_file in args.token_file:
                principals_list.extend(load_token_file(token_file))

            # HTTP gateway disables file tools and destructive tools by default unless explicitly opted in.
            serve_file_root = Path(args.allowed_file_root) if args.allowed_file_root else None
            dispatcher = McpDispatcher(
                pctx,
                allow_direct_refresh=args.allow_direct_refresh,
                base_url=args.base_url,
                asb_url=args.asb_url,
                allowed_file_root=serve_file_root,
                enable_destructive_tools=args.enable_destructive_tools,
                allow_danger_sandbox=args.allow_danger_sandbox,
            )
            cfg = HttpGatewayConfig(
                host=args.host,
                port=args.port,
                principals=tuple(principals_list),
                allowed_hosts=tuple(args.allowed_host),
                rate_limit_per_min=args.rate_limit,
                default_plane=args.default_plane,
                default_dot=args.dot,
            )
            server = create_http_server(dispatcher, cfg)
            sys.stderr.write(f"dot_bridge HTTP gateway listening on http://{cfg.host}:{cfg.port}\n")
            sys.stderr.flush()
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
                dispatcher.close()
            return 0

        # Standard CLI commands
        auth = AuthManager(pctx.codex_home, allow_direct_refresh=args.allow_direct_refresh)
        with DotsBackendClient(auth, base_url=args.base_url) as backend, AsbClient(auth, asb_url=args.asb_url) as asb:
            if args.command == "list":
                dots = backend.list_dots(use_cache=not args.refresh)
                _emit(
                    {
                        "dots": [
                            {
                                "name": dot_display_label(d),
                                "display_name": d.get("display_name"),
                                "id": d.get("id"),
                                "primary": bool(d.get("is_primary")),
                            }
                            for d in dots
                        ]
                    },
                    as_json=args.as_json,
                )
                return 0

            if args.command == "send":
                res = backend.send_message(
                    args.text,
                    dot_name=args.dot,
                    reply_to=args.reply_to,
                    idempotency_token=args.idempotency_token,
                )
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "read":
                if args.wait > 0 and not args.after:
                    raise ValidationError("--wait requires --after MSG_ID.")
                if args.after and args.wait > 0:
                    dot_obj, room_id = backend.resolve_dot(args.dot)
                    msgs = wait_for_dot_reply(
                        backend,
                        dot=dot_obj,
                        room_id=room_id,
                        after=args.after,
                        wait_seconds=args.wait,
                        ws_client=DotsWsClient(backend),
                    )
                    _emit(
                        {"dot": dot_obj.get("display_name"), "room_id": room_id, "messages": msgs}, as_json=args.as_json
                    )
                else:
                    page = backend.read_messages_page(
                        args.dot,
                        limit=args.limit,
                        after=args.after,
                        before=args.before,
                        around=args.around,
                        reply_root_message_id=args.reply_root,
                    )
                    _emit(page, as_json=args.as_json)
                return 0

            if args.command == "react":
                if args.remove:
                    res = backend.remove_reaction(args.message_id, args.reaction, dot_name=args.dot)
                else:
                    res = backend.add_reaction(args.message_id, args.reaction, dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "mark-read":
                res = backend.mark_read(dot_name=args.dot, last_read_at=args.last_read_at)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "upload":
                res = backend.upload_file(args.path, dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "download":
                res = backend.download_file(args.file_id, args.dest, dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "elicitation":
                if args.respond_json:
                    try:
                        payload = json.loads(args.respond_json)
                    except ValueError as exc:
                        raise ValidationError(f"Invalid --respond-json: {exc}") from exc
                    res = backend.respond_elicitation(args.message_id, payload, dot_name=args.dot)
                else:
                    res = backend.get_elicitation(args.message_id, dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "threads":
                if args.start:
                    res = backend.start_dot_thread(dot_name=args.dot)
                elif args.thread_id:
                    res = backend.get_dot_by_thread(args.thread_id)
                elif args.root_only:
                    res = backend.get_root_thread(dot_name=args.dot)
                else:
                    res = backend.list_threads(dot_name=args.dot, limit=args.limit)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "computers":
                if args.action:
                    if not args.environment_id:
                        raise ValidationError("--environment-id is required with --action.")
                    res = backend.computer_action(args.environment_id, args.action, dot_name=args.dot)
                else:
                    res = backend.list_computers(dot_name=args.dot, include_cloud=args.include_cloud)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "environment":
                if args.action == "status":
                    res = backend.environment_status(dot_name=args.dot)
                else:
                    res = backend.environment_action(args.action, dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "runtime":
                res = backend.runtime_action(args.action, dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "automations":
                if args.action:
                    try:
                        payload = json.loads(args.payload_json or "{}")
                    except ValueError as exc:
                        raise ValidationError(f"Invalid --payload-json: {exc}") from exc
                    res = backend.automation_action(args.action, payload, dot_name=args.dot)
                else:
                    res = backend.list_automations(dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "activity":
                if args.topic_id:
                    res = backend.list_activity_items(args.topic_id, dot_name=args.dot)
                else:
                    res = backend.list_activity_topics(dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "plugins":
                res = backend.list_plugins(dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "usage":
                res = backend.get_usage()
                if args.history or args.breakdown or args.credits:
                    enriched: dict[str, Any] = {"usage": res}
                    if args.history:
                        try:
                            enriched["plan_limit_history"] = backend.get_plan_limit_history()
                        except BridgeError as exc:
                            enriched["plan_limit_history_error"] = str(exc)
                    if args.breakdown:
                        try:
                            enriched["daily_token_breakdown"] = backend.get_daily_workspace_user_token_usage_breakdown()
                        except BridgeError as exc:
                            enriched["daily_token_breakdown_error"] = str(exc)
                    if args.credits:
                        try:
                            enriched["reset_credits"] = backend.get_rate_limit_reset_credits()
                        except BridgeError as exc:
                            enriched["reset_credits_error"] = str(exc)
                    _emit(enriched, as_json=args.as_json)
                else:
                    _emit(res, as_json=args.as_json)
                return 0

            if args.command == "models":
                _emit(
                    discover_unified_models(backend, asb, include_hidden=args.include_hidden),
                    as_json=args.as_json,
                )
                return 0

            if args.command == "quota":
                ledger = AnalyticsLedger(pctx.codex_home)
                inspector = QuotaInspector(backend, asb, ledger)
                snap = inspector.snapshot(
                    include_history=args.history,
                    include_breakdown=args.breakdown,
                    include_flags=args.flags,
                )
                _emit(snap, as_json=args.as_json)
                return 0

            if args.command in ("analytics", "stats"):
                ledger = AnalyticsLedger(pctx.codex_home)
                summary = ledger.summarize(
                    since=args.since,
                    project=args.project,
                    group_by=args.group_by,
                )
                if args.history:
                    try:
                        summary["server_plan_limit_history"] = backend.get_plan_limit_history()
                    except BridgeError as exc:
                        summary["server_plan_limit_history_error"] = str(exc)
                if args.breakdown:
                    try:
                        summary["server_daily_token_breakdown"] = (
                            backend.get_daily_workspace_user_token_usage_breakdown()
                        )
                    except BridgeError as exc:
                        summary["server_daily_token_breakdown_error"] = str(exc)
                _emit(summary, as_json=args.as_json)
                return 0

            if args.command == "project":
                ledger = AnalyticsLedger(pctx.codex_home)
                quota = QuotaInspector(backend, asb, ledger)
                alt_closables: list[Any] = []

                def _find_alternates() -> list[tuple[str, DotsBackendClient, AsbClient, QuotaInspector]]:
                    if not pctx.allow_cross_profile:
                        return []
                    out_alts: list[tuple[str, DotsBackendClient, AsbClient, QuotaInspector]] = []
                    seen = {str(pctx.codex_home)}
                    for entry in pctx.discovered:
                        if str(entry.codex_home) in seen or not entry.codex_home.is_dir():
                            continue
                        seen.add(str(entry.codex_home))
                        try:
                            alt_auth = AuthManager(entry.codex_home, allow_direct_refresh=args.allow_direct_refresh)
                            alt_backend = DotsBackendClient(alt_auth, base_url=args.base_url)
                            alt_asb = AsbClient(alt_auth, asb_url=args.asb_url)
                            alt_ledger = AnalyticsLedger(entry.codex_home)
                            alt_quota = QuotaInspector(alt_backend, alt_asb, alt_ledger)
                            alt_closables.extend([alt_backend, alt_asb])
                            out_alts.append((entry.name, alt_backend, alt_asb, alt_quota))
                        except BridgeError:
                            continue
                    return out_alts

                smgr = ProjectSessionManager(
                    backend,
                    asb,
                    profile_name=pctx.name,
                    ledger=ledger,
                    quota=quota,
                    alternate_profile_finder=_find_alternates if pctx.allow_cross_profile else None,
                )
                try:
                    pcmd = args.project_command
                    if pcmd == "list":
                        items = smgr.list_projects()
                        _emit({"projects": items, "count": len(items)}, as_json=args.as_json)
                        return 0
                    if pcmd == "status":
                        _emit(smgr.status(args.project_id), as_json=args.as_json)
                        return 0
                    if pcmd == "reset":
                        _emit(
                            smgr.reset(args.project_id, archive_remote=not args.no_archive_remote),
                            as_json=args.as_json,
                        )
                        return 0
                    if pcmd == "archive":
                        _emit(smgr.archive(args.project_id, remove_record=args.remove), as_json=args.as_json)
                        return 0
                    if pcmd == "gc":
                        _emit(
                            smgr.gc(
                                max_age_hours=args.max_age_hours,
                                archive_remote=not args.no_archive_remote,
                            ),
                            as_json=args.as_json,
                        )
                        return 0
                    if pcmd == "run":
                        res = smgr.run(
                            args.project_id,
                            args.prompt,
                            plane=args.plane,
                            dot=args.dot,
                            model=args.model,
                            effort=args.effort,
                            service_tier=args.service_tier,
                            context_window=parse_context_window_arg(args.context_window),
                            ephemeral=args.ephemeral,
                            fallback_plane=args.fallback_plane,
                            allow_cross_profile=pctx.allow_cross_profile,
                            timeout=args.timeout,
                            sandbox_mode=args.sandbox_mode,
                            approval_policy=args.approval_policy,
                            allow_danger_sandbox=args.allow_danger_sandbox,
                        )
                        _emit(res, as_json=args.as_json)
                        return 0 if res.get("status") == "completed" else 1
                    if pcmd == "fanout":
                        raw_json: str
                        if args.tasks_file:
                            raw_json = Path(args.tasks_file).expanduser().read_text(encoding="utf-8-sig")
                        elif args.tasks_json:
                            raw_json = args.tasks_json
                        else:
                            raise ValidationError("Pass --tasks-json or --tasks-file for project fanout.")
                        try:
                            tasks = json.loads(raw_json)
                        except ValueError as exc:
                            raise ValidationError(f"Invalid fanout tasks JSON: {exc}") from exc
                        res = smgr.fanout(
                            tasks,
                            max_workers=args.max_workers,
                            default_plane=args.plane,
                            default_model=args.model,
                            default_effort=args.effort,
                            default_fallback_plane=args.fallback_plane,
                            allow_cross_profile=pctx.allow_cross_profile,
                            timeout=args.timeout,
                            allow_danger_sandbox=args.allow_danger_sandbox,
                        )
                        _emit(res, as_json=args.as_json)
                        return 0 if res.get("failed", 0) == 0 else 1
                finally:
                    for obj in alt_closables:
                        try:
                            obj.close()
                        except Exception:
                            pass

            if args.command == "delegate":
                mgr = DelegationManager(
                    backend,
                    asb,
                    ledger=AnalyticsLedger(pctx.codex_home),
                    profile_name=pctx.name,
                )
                res = mgr.delegate(
                    args.task,
                    dot=args.dot,
                    mode=args.mode,
                    wait=True,
                    model=args.model,
                    effort=args.effort,
                    model_context_window=parse_context_window_arg(args.context_window),
                    service_tier=args.service_tier,
                    timeout=args.timeout,
                    sandbox_mode=args.sandbox_mode,
                    approval_policy=args.approval_policy,
                    allow_danger_sandbox=args.allow_danger_sandbox,
                )
                _emit(res, as_json=args.as_json)
                return 0 if res.get("status") == "completed" else 1

            if args.command == "watch":
                return watch_events(
                    backend,
                    dot_name=args.dot,
                    route_to_thread=args.route_to_thread,
                    as_json=args.as_json,
                    timeout_seconds=args.timeout,
                    heartbeat_seconds=args.heartbeat,
                    max_events=args.max_events,
                )

        return 0
    except BridgeError as exc:
        if args.as_json:
            sys.stdout.write(json.dumps({"error": str(exc), "code": exc.code}, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        else:
            sys.stderr.write(f"dot_bridge: {exc}\n")
            sys.stderr.flush()
        return 1
    except Exception as exc:
        msg = redact_text(str(exc))
        if args.as_json:
            sys.stdout.write(json.dumps({"error": msg, "code": "unexpected_error"}, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        else:
            sys.stderr.write(f"dot_bridge: unexpected error: {msg}\n")
            sys.stderr.flush()
        return 2
