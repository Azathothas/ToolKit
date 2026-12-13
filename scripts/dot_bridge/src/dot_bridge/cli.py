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
from .asb import DEFAULT_APPROVAL_POLICY, DEFAULT_SANDBOX_MODE, AsbClient
from .auth import AuthManager, load_auth_file
from .backend import DotsBackendClient, dot_display_label
from .delegate import DelegationManager
from .errors import BridgeError, ValidationError, redact_text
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

    def _add(name: str, help_text: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, help=help_text, parents=[sub_globals])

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

    _add("usage", "Show /wham/usage account quota.")
    _add("models", "List Codex Cloud models via ASB DiscoveryService.")

    p_del = _add("delegate", "Delegate a task to an aeon_child subagent or Dot room.")
    p_del.add_argument("task")
    p_del.add_argument("--mode", choices=["subagent", "room"], default="subagent")
    p_del.add_argument("--dot")
    p_del.add_argument("--model")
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
    checks: dict[str, Any] = {
        "version": __version__,
        "profile": {
            "name": pctx.name,
            "codex_home": str(pctx.codex_home),
            "source": pctx.source,
            "exists": pctx.codex_home.is_dir(),
            "allow_cross_profile": pctx.allow_cross_profile,
        },
        "discovered_profiles": [p.to_dict() for p in pctx.discovered],
        "codex_binary": shutil.which("codex"),
    }

    issues: list[str] = []
    if not pctx.codex_home.is_dir():
        issues.append(f"CODEX_HOME does not exist: {pctx.codex_home}")

    try:
        creds = load_auth_file(pctx.codex_home)
        checks["auth"] = creds.to_safe_dict()
        if creds.claims.is_expired():
            issues.append("access_token is expired (run `codex login` or let refresh run)")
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
    return checks


def main(argv: list[str] | None = None) -> int:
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
        require_exists = args.command != "doctor"
        pctx = resolve_profile(
            codex_home=args.codex_home,
            profile=args.profile,
            allow_cross_profile=args.allow_cross_profile,
            require_existing_codex_home=require_exists,
            strict_profile_mode=strict_mode,
            config_path=args.cg_config,
        )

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
            adapter = AcpAdapter(
                backend,
                asb,
                default_mode=args.mode,
                default_dot=args.dot,
                default_model=args.model,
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
                _emit(backend.get_usage(), as_json=args.as_json)
                return 0

            if args.command == "models":
                _emit(asb.list_models(), as_json=args.as_json)
                return 0

            if args.command == "delegate":
                mgr = DelegationManager(backend, asb)
                res = mgr.delegate(
                    args.task,
                    dot=args.dot,
                    mode=args.mode,
                    wait=True,
                    model=args.model,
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
