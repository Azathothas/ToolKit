"""Command-line interface and `doctor` diagnostics for dot_bridge.

Supports global flags (`--json`, `--profile`, `--codex-home`, `--config`,
`--allow-cross-profile`, `--allow-direct-refresh`, `--base-url`, `--asb-url`)
both BEFORE and AFTER any subcommand.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import re
import sys
import threading
import tomllib
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stdout, suppress
from contextvars import ContextVar
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from filelock import Timeout

from .fileio import SettingsFile, read_shared
from . import __version__, dot_limits, lock_holder, wire
from . import network as transport
from .acp import AcpAdapter, run_acp_stdio
from .analytics import AnalyticsLedger, QuotaInspector, client_context, discover_unified_models
from .asb import DEFAULT_APPROVAL_POLICY, DEFAULT_SANDBOX_MODE, AsbClient, _validate_effort
from .auth import AuthManager, hide_identity, load_auth_file
from .backend import DotsBackendClient, dot_display_label
from . import credit_order
from .credits import describe as describe_codex_credits
from .credits import refuse_codex_fallback, require_codex_credits
from .delegate import DelegationManager
from .errors import BridgeError, SignInMissing, ValidationError, redact_text, require_sign_in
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
    DEFAULT_WORKER_MAX,
    WORKER_TOOL_DEADLINE_S,
    WORKER_TURN_TIMEOUT_S,
    GatewayServer,
    HttpGatewayConfig,
    create_http_server,
    load_token_file,
    parse_token_specs,
)
from .install_mcp import (
    DEFAULT_MODEL_PROVIDER_ENV_KEY,
    DEFAULT_MODEL_PROVIDER_ID,
    DEFAULT_MODEL_PROVIDER_NAME,
    MCP_SERVER_NAME,
    inspect_server,
    install_launchers,
    install_mcp_for_targets,
    install_provider_for_targets,
    validate_worker_effort,
    validate_worker_model,
)
from .mcp_stdio import MAX_RESULT_CHARS, McpDispatcher, run_stdio_server
from .profiles import ProfileContext, discover_profiles, resolve_profile, selected_profiles
from .provider_bridge import DEFAULT_TRANSCRIPT_WINDOW_SHARE
from .registry import process as bridge_env
from .runtime_env import (
    find_codex_binary,
    is_http2_available,
    resolve_iana_timezone,
)
from .sessions import DEFAULT_FANOUT_WORKERS, ProjectSessionManager, cli_window, parse_context_window_arg
from .status import add_profile_arguments, add_status_arguments, cli_failure, first_setup, step_after, wants_json
from .usage_report import (
    DEFAULT_SESSION_LIMIT,
    GROUP_BY_CHOICES,
    SOURCE_CHOICES,
    USAGE_EPILOG,
    redact_server_payload,
    run_usage,
)
from .watch import watch_events
from .ws import DotsWsClient, wait_for_dot_reply


NEW_DISK_EXIT = 79  # Every compute command that meets a machine that came back with an empty disk (compute_new_disk).
SAVE_WRITER_WARNING = "Stop writers before saving because work written after the final check can still be lost."


def _make_global_parent(*, suppress_defaults: bool, diagnostic_file=True) -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    d_bool = argparse.SUPPRESS if suppress_defaults else False
    d_val = argparse.SUPPRESS if suppress_defaults else None
    add_profile_arguments(parent, d_bool, d_val)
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
    parent.add_argument(
        "--address-family", choices=("auto", "4", "6", "system"), default=d_val, help="Select the TCP address family."
    )
    parent.add_argument(
        "--log-level",
        choices=("error", "warning", "info", "debug", "trace"),
        default=d_val,
        help="Diagnostic verbosity.",
    )
    if diagnostic_file:
        parent.add_argument(
            "--log-file", dest="diagnostic_log_file", default=d_val, help="Rotating diagnostic log path."
        )
    parent.add_argument("--base-url", default=d_val, help="Override Plane 1 ChatGPT backend-api URL.")
    parent.add_argument("--asb-url", default=d_val, help="Override Plane 2 Codex Cloud ASB gRPC URL.")
    return parent


CODEX_CREDITS_HELP = (
    "Allow Codex credits for this command (plane or mode subagent). Without it only Dot credits are used: "
    "Dot credits are the default and Codex credits are never a fallback."
)


RENEW_SIGN_IN_HELP = "Renew this profile's sign-in now, while its access token still works."
RENEW_SIGN_IN_TEXT = (
    "Renew this profile's sign-in now and show the end of the old access token and of the new one. Running work goes "
    "on. If another program renews the sign-in at the same time, this command waits for it and asks nothing. It shows "
    "no token. Exit codes: 0 renewed, here or by another program. 1 not renewed. "
    "3 sign in again."
)


# A client shows the end of stderr, if anything, so the refusal of a server line is one line without the usage.
SERVER_REPAIR = "correct the arguments of its client entry (see dot_bridge mcp --help)."


def server_line(parser, refusing) -> bool:
    """The refused command line would start the MCP server."""
    from .new_names import COMMANDS

    known = {*COMMANDS, *next(a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction))}
    return refusing.prog == "dot_bridge mcp" or next((w for w in parser._tokens if w in known), None) == "mcp"


def server_cause(issue: dict, message: str) -> str:
    argument, rejected, expected = issue["argument"], issue["rejected_value"], issue["expected"]
    if argument == "unknown option":
        return f"unknown option {rejected}"
    if argument == "extra positional argument":
        return f"extra argument {rejected!r}"
    if isinstance(expected, dict) and expected.get("choices"):
        *first, last = expected["choices"]
        return f"{argument} does not accept {rejected!r}, use {', '.join(first)} or {last}"
    if isinstance(expected, dict):
        return f"{argument} expected {expected.get('type', 'value')}, not {rejected!r}"
    return message if argument == "arguments" else f"{argument} {expected}"


def _build_parser(*, json_errors=False, asb_window_limit=None, closed_too=False) -> argparse.ArgumentParser:
    from . import compute_clone, compute_replace_gate
    from .new_names import command_hint, current_words

    class ArgumentParser(argparse.ArgumentParser):
        issue = None
        _up_options = frozenset()

        def _issue(self, option, value, expected):
            # Only short CLI labels and numeric literals belong in parser diagnostics.
            raw = str(value)
            harmless = r"[a-zA-Z0-9_+-]{0,40}|[+-]?\d{1,20}\.\d{0,20}"  # An empty word says more than a hidden one.
            shown = redact_text(raw) if re.fullmatch(harmless, raw) else "[redacted]"
            if re.fullmatch(r"--[a-z][a-z-]{1,40}=.*", raw, re.S):
                shown = raw.partition("=")[0] + "=[redacted]"
            if re.search("secret|token|password|credential|api.key", option, re.I) or re.search(
                r"(?:[a-f0-9]{12,}|^(?:sk-|env-|thread-|asenv|asb_|dot-|acct))", raw.lstrip("-"), re.I
            ):
                shown = "[redacted]"
            self.issue = dict(argument=option, rejected_value=shown, expected=expected)

        def _input_error(self, action, value, expected):
            option = next(iter(action.option_strings), action.dest)
            self._issue("action" if option == argparse.SUPPRESS else option, value, expected)

        def _extra(self, token):
            kind = "unknown option" if token.startswith("-") else "extra positional argument"
            self._issue(kind, token, "see --help")

        def _check_value(self, action, value):
            try:
                return super()._check_value(action, value)
            except argparse.ArgumentError:
                if (self.prog, value) == ("dot_bridge compute", "replace"):
                    compute_replace_gate.refuse_line(parser._tokens, _build_parser(json_errors=True, closed_too=True))
                if isinstance(action, argparse._SubParsersAction):
                    for token in self._tokens:
                        if token in (value, "--"):
                            break
                        if (
                            len(token) > 1
                            and token.startswith("-")
                            and not self._negative_number_matcher.match(token)
                            and token.partition("=")[0] not in self._option_string_actions
                            and not self._get_option_tuples(token)
                        ):
                            self._extra(token)
                            raise
                self._input_error(action, value, {"choices": list(action.choices)})
                raise

        def _get_values(self, action, arg_strings):
            if action.option_strings and self.prog == "dot_bridge compute up":
                self._up_options |= {action.dest}
            options = None if isinstance(action, argparse._SubParsersAction) else action.option_strings
            words, note = current_words(self.prog, options, arg_strings)
            if note and note not in parser.old_names:
                parser.old_names.append(note)
            return super()._get_values(action, words)

        def _get_value(self, action, arg_string):
            try:
                return super()._get_value(action, arg_string)
            except argparse.ArgumentError:
                expected = {"type": getattr(action.type, "__name__", "value")}
                if action.type is cli_window:
                    expected["type"] = "integer or default"
                if self.prog == "dot_bridge dot-worker" and action.dest == "context_window":
                    expected.update(minimum=DOTS_CONTEXT_WINDOW_MIN, maximum="model-specific")
                self._input_error(action, arg_string, expected)
                raise

        def parse_known_args(self, args=None, namespace=None):
            self.issue = None
            if self.prog == "dot_bridge compute up":
                self._up_options = frozenset()
            parser.named = self.prog  # The parser of a subcommand comes after the one above it.
            self._tokens = list(sys.argv[1:] if args is None else args)
            if self is parser:
                parser.old_names = []
            if self.prog in (
                "dot_bridge compute up",
                "dot_bridge compute ssh",
                "dot_bridge compute proxy",
                "dot_bridge compute known-host",
                "dot_bridge compute ssh-config",
                "dot_bridge compute attach",
                "dot_bridge compute status",
                "dot_bridge compute reap",
                "dot_bridge compute repair",
                "dot_bridge compute down",
                "dot_bridge compute checkpoint",
                "dot_bridge compute save",
                "dot_bridge compute extend",
                "dot_bridge compute keep",
            ):
                parser.compute_request = True
                parser.fleet_request = self.prog == "dot_bridge compute up" and any(
                    word.partition("=")[0] == "--count" for word in self._tokens
                )
            remote = None
            if self.prog == "dot_bridge compute ssh":
                remote = []
                if "--" in self._tokens:
                    split = self._tokens.index("--")
                    args, remote = self._tokens[:split], self._tokens[split + 1 :]
            job_args = None
            if self.prog == "dot_bridge compute job start" and "--" in self._tokens:
                split = self._tokens.index("--")
                job_args = self._tokens[split + 1 :]
                args = self._tokens[:split]
            parsed, extra = super().parse_known_args(args, namespace)
            if self.prog == "dot_bridge compute extend":
                if parsed.all and (parsed.handle or not parsed.to_most):
                    self.error("Use --all with --to-most and omit lease names.")
                if not parsed.all and not parsed.handle:
                    self.error("the following arguments are required: handle")
            if self.prog == "dot_bridge compute up" and getattr(parsed, "spec", None):
                parsed.spec_explicit = sorted(self._up_options)
            if self.prog == "dot_bridge compute job start":
                if job_args is not None:
                    parsed.argv.extend(job_args)
                if not parsed.argv:
                    self.error("A job needs a command after --.")
            if remote is not None:
                parsed.remote_command = remote
            if self is parser:
                if extra:
                    self._extra(extra[0])
                if parsed.version:
                    if parsed.command is not None:
                        self.error("Use --version without a command.")
                    parsed.command = "version"
                elif parsed.command is None:
                    self.error("the following arguments are required: command")
                if getattr(parsed, "compute_action", None) == "up" and str(parsed.cg_config).startswith("dot-bridge "):
                    self.error("--config names the profiles file. Name the configuration with --compute-configuration")
            return parsed, extra

        def error(self, message):
            issue = self.issue
            if issue is None:
                # argparse repeats the value here, and it can be a password.
                message = re.sub(
                    r"argument ([\w/-]+): ignored explicit argument .*", r"\1 takes no value", message, flags=re.S
                )
                required = message.partition("the following arguments are required: ")[2]
                matched = re.search(r"argument ([\w/-]+): (expected .+|not allowed with argument [\w/-]+)", message)
                option = required or (matched[1] if matched else "arguments")
                if required:
                    actions = {s: a for a in self._actions for s in [a.dest, a.metavar, *a.option_strings] if s}
                    missing = actions.get(option)
                    expected = {"required": True, "type": getattr(getattr(missing, "type", None), "__name__", "string")}
                    if missing and missing.choices:
                        expected["choices"] = list(missing.choices)
                else:
                    expected = matched[2] if matched else message
                issue = dict(argument=option, rejected_value=None, expected=expected)
            expected = issue["expected"]
            # The first parser refuses what no parser knew. The help of the command that got the word says more.
            leftover = self is parser and issue["argument"] in ("unknown option", "extra positional argument")
            help_line = f"{parser.named if leftover else self.prog} --help"
            argument, rejected = issue["argument"], issue["rejected_value"]
            branch = self._subparsers._group_actions[0] if self._subparsers else None
            # As the usage line has it.
            label = argument if argument.startswith(("-", "arguments")) else argument.upper()
            absent = f"{label} {'are' if ', ' in label else 'is'} missing"
            missing = isinstance(expected, dict) and expected.get("required")
            if isinstance(expected, dict) and "choices" in expected:
                names = "one of " + ", ".join(expected["choices"])
                if branch and argument in (branch.dest, branch.metavar):
                    text = f"Add a command, {names}" if missing else f"Unknown command {rejected!r}. Use {names}"
                else:
                    text = f"{absent}. Use {names}" if missing else f"{label} takes {names}"
            elif leftover:
                text = f"{argument.capitalize()} {rejected!r}. See {help_line}"
            elif missing:
                text = absent
            elif isinstance(expected, dict):
                text = f"{label} expected {expected.get('type', 'value')}"
                if "minimum" in expected:
                    text += f" in range {expected['minimum']} to {expected['maximum']}"
            else:
                text = message if argument == "arguments" and expected == message else f"{label} {expected}"
            if issue["argument"] in ("pool_action", "configuration_action", "compute_action"):
                text += f". Run {self.prog} list to inspect saved entries"
            if hint := command_hint(self.prog, self._tokens, issue):
                text = hint
            elif issue["argument"] == "command" and isinstance(expected, dict) and "choices" in expected:
                rejected = issue["rejected_value"]
                what = "No command given" if rejected is None else f"Unknown command {rejected!r}"
                text = f"{what}. Run `dot_bridge --help` to list commands"
            elif rejected is not None and repr(rejected) not in text:
                text += f". Rejected value {issue['rejected_value']!r}"
            if not json_errors and server_line(parser, self):
                self.exit(2, f"dot_bridge mcp cannot start: {server_cause(issue, message)}; {SERVER_REPAIR}\n")
            text = text.rstrip(".") + ". No work was admitted."
            # Keep the compute/1 missing-argument fields from before --to-most.
            if json_errors and self.prog == "dot_bridge compute extend":
                if message == "one of the arguments --ttl --to-most is required":
                    issue.update(argument="--ttl", expected={"required": True, "type": "string"})
                    if all(t in ("--json",) for t in self._tokens):
                        issue["argument"] = "handle, --ttl"
                        text = "Supply a lease and either --ttl DURATION or --to-most. No work was admitted."
                elif message == "the following arguments are required: handle" and not any(
                    t in ("--ttl", "--to-most") or t.startswith("--ttl=") for t in self._tokens
                ):
                    issue["argument"] = "handle, --ttl"
                    text = "Supply a lease and either --ttl DURATION or --to-most. No work was admitted."
            if json_errors:
                raise ValidationError(text, details=dict(issue, pre_admission=True, next={"command": help_line}))
            super().error(text)

    class UseHelp(argparse._HelpAction):
        def __call__(self, parser, namespace, values, option_string=None):
            if not getattr(namespace, "backend", None):
                return super().__call__(parser, namespace, values, option_string)
            scoped = argparse.ArgumentParser(
                prog=f"{parser.prog} {namespace.backend}",
                parents=[sub_globals],
                description="Manage profile model and effort with dot_bridge models defaults --help.",
            )
            common = {"dry_run", "keep_backups"}
            options = {
                "dots": {"signed_in", "port", "no_max_models"},
                "claude": {
                    "model",
                    "haiku_model",
                    "scope",
                    "rollback",
                    "status",
                    "claude_aliases",
                    "claude_config_dir",
                },
            }.get(namespace.backend, set())
            for action in parser._actions:
                if action.dest in common | options:
                    scoped._add_action(copy.copy(action))
            scoped.print_help()
            parser.exit()

    from .agent_spec import DOTS_CONTEXT_WINDOW_MIN
    from .asb import MIN_MODEL_CONTEXT_WINDOW, max_context_window

    if asb_window_limit is None:
        asb_window_limit = max_context_window()
    window_help = (
        "Room delegation uses the room-managed window. "
        f"ASB overrides range from {MIN_MODEL_CONTEXT_WINDOW} to {asb_window_limit}. "
        f"Dot workers: {DOTS_CONTEXT_WINDOW_MIN} to the model-specific maximum (models --workers)."
    )
    root_globals = _make_global_parent(suppress_defaults=False)
    sub_globals = _make_global_parent(suppress_defaults=True)

    parser = ArgumentParser(
        prog="dot_bridge",
        description="Connect agents to ChatGPT Dots over MCP or a gateway (/v1 and /mcp). Use Dot workers, room "
        "turns, env access without a model turn, or opt-in Codex workers.",
        parents=[root_globals],
    )
    parser.old_names = []  # What the command line still calls by a name from 0.1.x.

    parser.add_argument("-V", "--version", action="store_true", help="Print dot_bridge version and exit.")
    sub = parser.add_subparsers(dest="command")

    def _add(name: str, help_text: str, *, aliases: list[str] | None = None) -> argparse.ArgumentParser:
        # 'serve --log-file' predates the global option and selects the access log.
        parent = _make_global_parent(suppress_defaults=True, diagnostic_file=False) if name == "serve" else sub_globals
        return sub.add_parser(name, aliases=aliases or [], help=help_text, parents=[parent])

    from . import fleet

    fleet.add_parser(_add("fleet", "Run and monitor local Codex sessions on Dot credits."), sub_globals)
    from . import machines

    machines.add_parser(_add("machine", "Register Linux machines on which workers run natively."), sub_globals)
    _add("version", "Print dot_bridge version. The aliases are --version and -V.")
    status = _add("status", "Summarize local configuration, cached quota and activity without changing state.")
    add_status_arguments(status)
    backups = _add("backups", "Manage this home's config and catalog backups.")
    backup_actions = backups.add_subparsers(dest="backup_action", required=True)
    listing = backup_actions.add_parser(
        "list", parents=[sub_globals], help="List backup names and rotation candidates."
    )
    prune = backup_actions.add_parser("prune", parents=[sub_globals], help="Remove only verified older backups.")
    prune.add_argument(
        "--include-unindexed",
        action="store_true",
        help="Review legacy backups too. Confirm the listed removals separately.",
    )
    prune.add_argument("--confirm", help="Confirmation code from the reviewed backup list.")
    prune.add_argument("--dry-run", action="store_true", help="Preview removals without changing files.")
    repair = _add("recovery", "Inspect local blockers and recheck one generation.")
    actions = repair.add_subparsers(dest="recovery_action", required=True)
    actions.add_parser("status", parents=[sub_globals], help="Show local recovery evidence without changing it.")
    clear = actions.add_parser("clear", parents=[sub_globals], help="Preview removal of one recorded Codex limit.")
    clear.add_argument("ref", help="Codex limit reference from recovery status.")
    clear.add_argument("--apply", action="store_true", help="Remove this refusal if it has not changed.")
    recheck = actions.add_parser(
        "reconcile", parents=[sub_globals], help="Recheck one blocker and preserve uncertain work."
    )
    recheck.add_argument("ref", help="Generation reference from recovery status.")
    recovery = _add("replay", "Check pending submissions and request recovery.")
    actions = recovery.add_subparsers(dest="replay_action", required=True)
    actions.add_parser("status", parents=[sub_globals], help="List pending submissions and remote evidence.")
    resolve = actions.add_parser("resolve", parents=[sub_globals], help="Request recovery or clear a verified refusal.")
    stop = actions.add_parser("stop", parents=[sub_globals], help="Preview stopping an earlier environment turn.")
    stop.add_argument("ref", help="Reference from the warning or replay status.")
    stop.add_argument("--yes", action="store_true", help="Ask the service to stop this turn.")
    resolve.add_argument("ref", help="Redacted reference from dot_bridge replay status.")
    resolve.add_argument(
        "--confirm-not-admitted",
        action="store_true",
        help="Require verified non-admission. This flag cannot override uncertain evidence.",
    )
    _add("renew-sign-in", RENEW_SIGN_IN_HELP).description = RENEW_SIGN_IN_TEXT
    update = _add("update", "Install a verified bridge release and refresh profile setup.")
    update.add_argument("--to", metavar="TAG", help="Pin a stable dot-bridge-vX.Y.Z release.")
    update.add_argument("--dry-run", action="store_true", help="Show the install and repair plan.")
    update.add_argument(
        "--keep-gateways",
        action="store_true",
        help="Leave gateways running and list profiles still using an older version.",
    )
    update.add_argument("--unattended", action="store_true", help="Require idle workers, gateways and unedited skills.")
    update.add_argument(
        "--yes", action="store_true", help="Accept the guest kit warning when selecting an older release."
    )
    update.add_argument("--force", action="store_true", help="Back up and refresh edited documents.")
    post = _add("post-install", "Set up MCP for one CLI home, then run local doctor.")
    post.add_argument(
        "--yes",
        action="store_true",
        help="Accept the private Codex CLI install or cleanup. The cloud worker configuration stays as it is.",
    )
    post.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview local setup only. Exit 11 if CLI installation needs confirmation.",
    )
    post.add_argument("--uninstall", action="store_true", help="Detach this command from the selected home.")
    post.add_argument("--force", action="store_true", help="Back up and replace edited managed documents during setup.")
    from .events import add_arguments as add_event_arguments

    add_event_arguments(_add("events", "Read changes already recorded by this profile."))
    p_profiles = _add("profiles", "List discovered cg_profile entries.")
    p_profiles.add_argument("--show-ids", action="store_true", help="Print e-mail addresses in full.")

    watch = _add("watch-codex", "Follow codex exec --json files.")
    watch.add_argument("log_file", type=Path, nargs="+", metavar="FILE")
    watch.add_argument("--once", action="store_true", help="Read existing events and exit.")

    probe = _add("mcp-probe", "Inspect a Streamable HTTP MCP server.")
    probe.add_argument("--url", required=True)
    probe.add_argument("--token-file", required=True, type=Path)
    probe.add_argument("--spawn", action="store_true", help="Run and close one real Dot worker. Spends Dot credits.")

    remote = _add("remote-mcp", "Print a loopback gateway, reverse SSH tunnel and remote Codex setup.")
    remote.add_argument(
        "target", nargs="?", default="tailnet-host", help="SSH destination [user@]host[:port] (default tailnet-host)."
    )
    remote.add_argument(
        "--windows-host",
        action="store_true",
        help="Generate PowerShell steps for a Windows PC and a Windows SSH host with Python.",
    )
    remote.add_argument("--ssh-config", metavar="FILE", help="OpenSSH client configuration file for this host.")
    remote.add_argument("--ssh-port", type=int, help="SSH port of the host.")
    remote.add_argument(
        "--ssh-option",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="OpenSSH option, repeatable. Options that start a program work only from --ssh-config.",
    )
    remote.add_argument(
        "--connect-timeout", type=int, metavar="SECONDS", help="SSH connect timeout (default 60 for the tunnel)."
    )
    remote.add_argument("--port", type=int, help="Free loopback port (default: first available from 18441).")
    remote.add_argument("--prepare", action="store_true", help="Create or reuse the dedicated local token.")

    logs = _add("logs", "Summarize gateway, ChatGPT Desktop and Codex CLI logs.")
    logs.add_argument("action", choices=["review"])
    logs.add_argument("--since", help="Window start, e.g. 30m, 24h, 7d or ISO-8601 UTC.")

    dot = _add("dot", "Read and act on this profile's Dots: messages, threads, computers, automations and runtime.")
    dot_actions = dot.add_subparsers(dest="dot_action", required=True)

    def _dot(name: str, help_text: str) -> argparse.ArgumentParser:
        return dot_actions.add_parser(name, help=help_text, parents=[sub_globals])

    p_list = _dot("list", "List the Dots of the member this profile is signed in as.")
    p_list.add_argument("--refresh", action="store_true", help="Bypass TTL cache.")

    p_send = _dot("send", "Send a message to a Dot room.")
    p_send.add_argument("text", help="Message text to send.")
    p_send.add_argument("--dot", help="Dot display name or id.")
    p_send.add_argument("--reply-to", help="Message id to reply to.")
    p_send.add_argument("--idempotency-token", help="Caller-supplied idempotency token.")

    p_read = _dot("read", "Read messages from a Dot room.")
    p_read.add_argument("--dot", help="Dot display name or id.")
    p_read.add_argument("--limit", type=int, default=20)
    p_read.add_argument("--after", help="Return messages newer than this message id.")
    p_read.add_argument("--before", help="Return messages older than this message id.")
    p_read.add_argument("--around", help="Return messages around this message id.")
    p_read.add_argument("--reply-root", help="Filter by reply_root_message_id.")
    p_read.add_argument("--wait", type=float, default=0.0, help="Wait up to N seconds for a Dot reply.")

    p_react = _dot("react", "Add or remove a reaction on a message.")
    p_react.add_argument("message_id")
    p_react.add_argument("reaction")
    p_react.add_argument("--dot")
    p_react.add_argument("--remove", action="store_true")

    p_mark = _dot("mark-read", "Mark a Dot room read.")
    p_mark.add_argument("--dot")
    p_mark.add_argument(
        "--last-read-at", help="Time in UTC up to which it is read, like 2030-12-31T18:00:00Z (default: now)."
    )

    p_up = _dot("upload", "Upload a file to a Dot room.")
    p_up.add_argument("path")
    p_up.add_argument("--dot")

    p_down = _dot("download", "Download a file from a Dot room.")
    p_down.add_argument("file_id")
    p_down.add_argument("dest")
    p_down.add_argument("--dot")

    p_elic = _dot("elicitation", "Inspect or respond to a message elicitation.")
    p_elic.add_argument("message_id")
    p_elic.add_argument("--dot")
    p_elic.add_argument("--respond-json", help="JSON object payload to submit as elicitation response.")

    p_threads = _dot("threads", "List a Dot's threads, or start a new thread owned by the Dot.")
    p_threads.add_argument("--dot")
    p_threads.add_argument("--thread-id", help="Reverse-lookup Dot by thread id.")
    p_threads.add_argument(
        "--root-only", action="store_true", help="Show the one root thread of the Dot and not the list."
    )
    p_threads.add_argument("--start", action="store_true")
    p_threads.add_argument("--limit", type=int, default=100)

    p_comp = _dot(
        "computers", "List or act on a Dot's computers: linked PCs, the Dot cloud computer and Local Work hosts."
    )
    p_comp.add_argument("--dot")
    p_comp.add_argument(
        "--include-cloud", action="store_true", help="Also list computers in the cloud, not only linked ones."
    )
    p_comp.add_argument(
        "--action",
        choices=["connect", "connect-and-replace", "disconnect"],
        help="Attach the computer of --environment-id, attach it in place of the attached ones, or detach it.",
    )
    p_comp.add_argument("--environment-id")

    computer = _add("local-work", "Serve Local Work from this Linux computer for a Dot, without a desktop app.")
    computer.description = (
        "Headless Local Work is opt-in. Sign in on this host with codex login as the same ChatGPT user. "
        "Linux needs working Bubblewrap and user namespaces. The bridge refuses registration, "
        "serving and attachment on Windows. "
        "The sandbox shares host networking for the local forwarder. Only share work directories without secrets. "
        "Your profile stores the registration in .dot_bridge/computer.json. "
        "Run register first. Run serve from a dedicated work directory. Run attach in another terminal. "
        "Use the same profile and Dot throughout. Run detach before stopping serve. On exit, "
        "serve also tries to detach. Only the ChatGPT UI can delete a registration."
    )
    commands = computer.add_subparsers(dest="computer_command", required=True)
    for name, help_text in (
        ("register", "Register this host or update its name."),
        ("serve", "Run in the foreground. By default, the executor shares the current directory read-only at /work."),
        ("attach", "Add this computer beside the desktop."),
        ("detach", "Disconnect this computer only."),
        ("status", "Check registration, connection, attachment, usability and sandbox."),
    ):
        command = commands.add_parser(
            name, help=help_text, description=help_text, parents=[sub_globals], allow_abbrev=False
        )
        if name == "register":
            command.add_argument("--display-name", help="Computer name in ChatGPT. Defaults to the host name.")
        else:
            command.add_argument("--dot", help="Dot name. Defaults to the primary Dot.")
        if name == "serve":
            command.add_argument(
                "--allow-unsandboxed",
                action="store_true",
                help="Allow commands with your full host permissions for this run. The sandbox check still applies.",
            )
        if name == "attach":
            command.add_argument("--replace", action="store_true", help="Replace existing attachments on this Dot.")

    p_env = _dot("cloud-computer", "Show, wake or recreate the Dot cloud computer.")
    p_env.add_argument("--dot")
    p_env.add_argument("action", nargs="?", choices=["status", "wake", "recreate"], default="status")

    p_rt = _dot("runtime", "Pause or resume a Dot runtime.")
    p_rt.add_argument("action", choices=["pause", "resume"])
    p_rt.add_argument("--dot")

    p_auto = _dot("automations", "List or act on Dot automations.")
    p_auto.add_argument("--dot")
    p_auto.add_argument(
        "--action",
        choices=["set_status", "remove"],
        help="Change the status of one automation, or delete it. --payload-json names the automation.",
    )
    p_auto.add_argument("--payload-json")

    p_act = _dot("activity", "List Dot activity topics or items.")
    p_act.add_argument("--dot")
    p_act.add_argument(
        "--topic-id", help="List the items of this topic. Without it the command lists the topics with their ids."
    )

    p_plug = _dot("plugins", "List installed plugins visible to this profile's sign-in.")
    p_plug.add_argument("--dot", help="Validate this Dot before listing account plugins. The list covers every Dot.")

    p_usage = _add("usage", "Review token usage, API costs, activity and failures.")
    p_an = _add("analytics", "Review usage and bridge telemetry.", aliases=["stats"])
    p_usage.add_argument(
        "--managed",
        action="store_true",
        help="Show locally recorded standalone managed lease time by UTC day. Filter with --since and --until.",
    )
    for report in (p_usage, p_an):
        report.formatter_class = argparse.RawDescriptionHelpFormatter
        report.epilog = USAGE_EPILOG
        display = report.add_mutually_exclusive_group()
        display.add_argument("--by", choices=GROUP_BY_CHOICES, help="Show a detailed table grouped by this key.")
        display.add_argument(
            "--view", choices=("overview", "activity", "health"), help="Select a report (default: overview)."
        )
        report.add_argument(
            "--then-by",
            action="append",
            choices=("window", "payer", "model", "profile", "account"),
            help="Add a grouping level to one of these keys (repeatable).",
        )
        report.add_argument("--window", help="Fixed window length, e.g. 5h, 12h (default), 24h or 30m.")
        report.add_argument(
            "--align",
            choices=("fixed", "quota"),
            help="End at --until or now, or align each member's report to Codex credit resets "
            "and Dot worker recoveries.",
        )
        report.add_argument("--payer", choices=("dot", "codex", "claude"), help="Filter by estimated payer.")
        report.add_argument("--notes", action="store_true", help="Expand data notes, ledger limits and quota details.")
        report.add_argument("--since", help="Window start: 24h, 7d, 30m, 2026-12-01 (local day) or ISO-8601.")
        report.add_argument("--until", help="Window end (exclusive; a date includes that whole local day).")
        report.add_argument(
            "--source", choices=SOURCE_CHOICES, help="Sources (default: codex rollouts + bridge ledger)."
        )
        report.add_argument("--include-claude", action="store_true", help="Also read Claude Code transcripts.")
        report.add_argument(
            "--wire",
            choices=("messages",),
            help="Filter bridge usage by wire. Session grouping uses Claude transcripts.",
        )
        report.add_argument(
            "--claude-dir", action="append", help="Claude config or projects dir (repeatable; default: auto-discover)."
        )
        report.add_argument(
            "--all-profiles", action="store_true", help="Combine discovered profiles and show member totals."
        )
        report.add_argument("--offline", action="store_true", help="No network: no quota panel, no pricing refresh.")
        report.add_argument("--refresh-pricing", action="store_true", help="Re-fetch the LiteLLM price list now.")
        report.add_argument("--server", action="store_true", help="Show the /wham daily per-model usage breakdown.")
        report.add_argument("--raw", action="store_true", help="Print the redacted /wham/usage JSON (old behaviour).")
        report.add_argument("--no-color", action="store_true", help="Disable ANSI colour.")
        report.add_argument("--limit", type=int, default=DEFAULT_SESSION_LIMIT, help="Rows shown for --by session.")
        report.add_argument("--history", action="store_true", help="Attach redacted /wham/usage/plan_limit_history.")
        report.add_argument("--breakdown", action="store_true", help="Attach redacted daily workspace token breakdown.")
        report.add_argument("--credits", action="store_true", help="Attach redacted /wham/rate-limit-reset-credits.")

    compute = _add(
        "compute",
        "Run leases without a Dot worker, and list this profile's leases and the other cloud resources and bridge "
        "records it can see.",
    )
    compute_actions = compute.add_subparsers(dest="compute_action", required=True)
    from copy import deepcopy

    # Tailnet requires a certified guest enrollment. Exec-tunnel remains reserved.
    routes = ("auto", "portal", "tailnet")
    lease_help = "The name or the handle of a compute lease."
    target_help = "The SSH server to reach: the guest (default), or the container that runs it."
    raw_id_help = "Add the raw id of the container, for tools that open their own connection to it."
    up = compute_actions.add_parser(
        "up",
        parents=[deepcopy(sub_globals)],
        conflict_handler="resolve",
        help="Allocate an owned draft and verify its SSH routes.",
        description="The bridge keeps one local reservation per configuration, so one machine at a time. That is a rule "
        "of the bridge in this version, not of the service: on 2 January 2027, 30 machines ran at once on one "
        "configuration.",
    )
    up.add_argument(
        "lease_name",
        nargs="?",
        metavar="NAME",
        help="A name for the lease, for example dev. Every compute command takes it, and ssh takes dev.dbr.",
    )
    up.add_argument(
        "more_names",
        nargs="*",
        metavar="NAME",
        help="Additional leases to start in parallel with the same settings and setup script.",
    )
    up.add_argument(
        "--compute-configuration",
        dest="config_name",
        metavar="NAME",
        help="Exact owned configuration name. Default: the first one of this profile without a lease.",
    )
    up.add_argument("--name", help="The same as NAME.")
    up.add_argument(
        "--add-configuration",
        action="store_true",
        help="If no configuration is free, create one more and prepare its image, usually 6 to 10 minutes. Bridge "
        "limit (fixed): 30 minutes. Several names make theirs side by side. "
        "A configuration stays until you delete it with dot_bridge configuration delete.",
    )
    up.add_argument(
        "--net", choices=("passt", "podnet"), help="UML guest network (default: podnet, with automatic passt fallback)."
    )
    up.add_argument(
        "--via",
        choices=("warp", "out"),
        help="New guest route. Default out uses the platform proxy. warp: that proxy cannot read headers or body. "
        "Everyday work is as fast as with out, large downloads are three to four times slower.",
    )
    up.add_argument(
        "--no-fallback",
        action="store_true",
        help="Keep only the selected guest route. If it fails the guest loses network access.",
    )
    up.add_argument("--size", help="Explicit UML allocation such as 4v24g53d.")
    up.add_argument("--ram-percent", type=int, choices=(80, 90), help="UML guest RAM share (default: 80).")
    enrollment = up.add_mutually_exclusive_group()
    enrollment.add_argument(
        "--persistent-tailnet", action="store_true", default=None, help="Require persistent tagged UML enrollment."
    )
    enrollment.add_argument(
        "--ephemeral-tailnet",
        dest="persistent_tailnet",
        action="store_false",
        default=None,
        help="Select ephemeral tagged UML enrollment.",
    )
    credential_help = "Local Tailscale credential file (overrides DOT_BRIDGE_TS_CREDENTIAL_FILE)."
    up.add_argument("--tailscale-credential-file", metavar="FILE", help=credential_help)
    up.add_argument(
        "--usable",
        action="store_true",
        help="Return when a verified guest SSH route is usable. Remaining checks continue on this PC.",
    )
    up.add_argument("--plain", action="store_true", help="Use the existing container SSH mode.")
    up.add_argument(
        "--direct-tailnet",
        action="store_true",
        help="Let the container reach your tailnet over direct UDP, through a node that the service runs beside it. "
        "Faster than its own Tailscale, but the whole internet of the container then depends on that node.",
    )
    up.add_argument(
        "--ttl",
        default="2h",
        help="Lifetime to ask the service for, from allocation, for example 90m. The timer renews the service grant "
        "up to then. The lease ends with the last grant, which can be later.",
    )
    up.add_argument(
        "--keep",
        nargs="?",
        const=True,
        metavar="DURATION",
        help="Renew the lease for this long, for example 48h. Without a value: until compute keep --off.",
    )
    up.add_argument(
        "--output", action="append", help="Workspace-relative checkpoint output. Repeat for multiple paths."
    )
    up.add_argument("--route", choices=routes, default="auto", help="Preferred SSH route.")
    up.add_argument(
        "--group",
        metavar="TEAM",
        help="Let the leases of this group reach each other by name with ssh, scp and rsync, also while this PC is "
        "off. Default: dot_bridge.compute.group of the profile. none: no group.",
    )
    up.add_argument("--resume", metavar="LEASE", help="Verify an existing compute allocation again.")
    up.add_argument(
        "--setup",
        dest="setup_file",
        type=Path,
        metavar="FILE",
        help="Run a nonblank script of at most 1 MiB without NUL bytes. When the lease is ready, start job setup and wait for it.",
    )
    up.add_argument(
        "--setup-timeout",
        metavar="DURATION",
        help="Limit each setup script on its lease, for example 10m. The default has no limit.",
    )
    up.add_argument(
        "--count",
        type=int,
        metavar="N",
        help="Give out the best N machines (1 to 200), named NAME-1, NAME-2 and so on. "
        "Screen the hosts before starting their guests. Run setup and checks on selected machines, then end unused leases.",
    )
    up.add_argument(
        "--over",
        type=int,
        metavar="M",
        help="Target N to 400 machines. Default: 1.6 times N, rounded up. Spares need free configurations.",
    )
    up.add_argument(
        "--cpu",
        action="append",
        metavar="TEXT",
        help="With --count: give out only machines whose processor has TEXT in its name, for example 9V74. Repeat it "
        "to allow several.",
    )
    up.add_argument("--tools", metavar="A,B", help="With --count: the programs that the check asks for.")
    unfinished = up.add_mutually_exclusive_group()
    unfinished.add_argument(
        "--continue",
        dest="continue_fleet",
        metavar="LIST",
        help="Go on with an unfinished --count, by the name of its list.",
    )
    unfinished.add_argument(
        "--cancel",
        dest="cancel_fleet",
        metavar="LIST",
        help="End the machines of an unfinished --count that were not given out. One with anything on it stays and "
        "is named.",
    )
    up.add_argument(
        "--no-autostart",
        action="store_true",
        help="For all machines of this profile, until compute autostart enable: never let the scheduler of this PC "
        "start the lease timer after a sign-in or a crash.",
    )
    up.add_argument("--spec", metavar="FILE", help="Allocate and configure from a machine file or saved name.")
    up.add_argument("--dry-run", action="store_true", help="Show machine-file parts before allocation.")
    apply = compute_actions.add_parser("apply", parents=[sub_globals], help="Check and apply a lease's machine file.")
    apply.add_argument("handle", metavar="NAME")
    apply.add_argument("--spec", metavar="FILE", help="Use a different machine file.")
    apply.add_argument("--only", metavar="PART", help="Select a part or a group such as repo.")
    apply.add_argument("--dry-run", action="store_true", help="Inspect the lease without applying changes.")

    spec = compute_actions.add_parser("spec", parents=[sub_globals], help="Inspect machine files.")
    spec_actions = spec.add_subparsers(dest="spec_action", required=True)
    for verb, target, summary in (
        ("check", "source", "Validate a machine file and its local inputs."),
        ("list", None, "List named machine files in this profile."),
        ("show", "handle", "Show the lease's saved machine file and whether its source differs."),
        ("from", "handle", "Export a running lease as TOML."),
    ):
        item = spec_actions.add_parser(verb, parents=[sub_globals], help=summary)
        if verb == "show":
            item.add_argument(
                "--file", action="store_true", help="Print a reusable machine file with its saved inputs."
            )
        if target:
            item.add_argument(
                target,
                metavar="FILE|NAME" if target == "source" else "NAME",
                help="Machine file or saved name." if target == "source" else lease_help,
            )

    if compute_clone.OFFERED:
        clone = compute_actions.add_parser(
            "clone", parents=[sub_globals], help="Copy a lease onto a verified candidate."
        )
        clone.add_argument("handle", metavar="OLD", help=lease_help)
        clone.add_argument(
            "--with-secrets",
            action="store_true",
            help="Include eligible credential files in the copy. Preserve each machine's own identity.",
        )
        clone.add_argument("--via", metavar="LEASE", help="Also compare the path through this lease after allocation.")
        clone.add_argument(
            "--compare-to", metavar="FRESH", help="Compare with a fresh lease of the same publication and kind."
        )
        clone.add_argument(
            "--full", action="store_true", help="Show all rows instead of samples and a local report file."
        )
        clone.add_argument("--yes", action="store_true", help="Buy four candidates and run or resume the clone.")
        clone.add_argument("--cancel", action="store_true", help="Cancel the open clone and end its candidates.")
        clone.add_argument(
            "--cancel-handle", metavar="HANDLE", help="Confirm discarding this published clone and all later work."
        )
        clone.add_argument("--name", metavar="NEW", help="Name for the new lease.")
        clone.add_argument("--dry-run", action="store_true", help="Show the source inventory before buying a lease.")
    if compute_replace_gate.OFFERED or closed_too:
        replace = compute_actions.add_parser(
            "replace",
            parents=[sub_globals],
            help="Try four same-kind candidates and replace the lease after a verified copy.",
        )
        replace.add_argument(
            "--dry-run", action="store_true", help="Preview name transfers, group notifications and access blockers."
        )
        replace.add_argument(
            "--yes",
            action="store_true",
            help="Authorize paid candidates and the reviewed handover.",
        )
        replace.add_argument(
            "--end-old",
            action="store_true",
            help="End the old lease after final checks. A file saved in the last seconds can be lost.",
        )

        replace.add_argument(
            "--setup",
            dest="setup_file",
            type=Path,
            metavar="FILE",
            help="Run this script on the copied candidate before moving the name.",
        )
        replace.add_argument("--setup-timeout", metavar="DURATION", help="Limit replacement setup, for example 10m.")

        def replacement_name(value):
            if not value or value == "--unfit":
                raise argparse.ArgumentTypeError("Give a lease name or use the --unfit option.")
            return value

        replace_target = replace.add_mutually_exclusive_group(required=True)
        replace_target.add_argument("handle", type=replacement_name, nargs="?", metavar="NAME", help=lease_help)
        replace_target.add_argument(
            "--unfit", action="store_true", help="Replace the leases currently measured as unfit."
        )
        replace.add_argument(
            "--trial",
            metavar="PROGRAM",
            help="Run this workspace-relative executable on the candidate and require exit zero.",
        )
        replace.add_argument(
            "--input",
            action="append",
            metavar="NAME",
            help="Copy this top-level workspace entry and the trial program first. Repeat for additional inputs.",
        )
        replace.add_argument(
            "--expect",
            action="append",
            metavar="FILE",
            help="Require this workspace-relative trial output. Repeat for multiple files.",
        )
    guest = compute_actions.add_parser(
        "guest", parents=[sub_globals], help="Start, stop or inspect the guest of a lease."
    )
    guest.add_argument("guest_action", choices=("up", "stop", "restart", "kill", "status", "ident"))
    guest.add_argument("handle", metavar="LEASE", help=lease_help)
    guest.add_argument("--net", choices=("passt", "podnet"), help="Guest network selected on first boot.")
    guest.add_argument("--ram-percent", type=int, choices=(80, 90), help="Guest share of the container memory limit.")
    guest.add_argument("--size", help="Explicit allocation such as 4v24g53d.")
    for verb, description in (("ssh", "Open SSH or run the command after --."), ("attach", "Attach to tmux main.")):
        session = compute_actions.add_parser(verb, parents=[sub_globals], help=description)
        if verb == "ssh":
            session.add_argument("--ssh-target", choices=("guest", "container"), default="guest", help=target_help)
            session.add_argument(
                "--ssh-backend", choices=("openssh", "podssh"), help="Choose the SSH client for this command."
            )
        session.add_argument("handle", help=lease_help)
        if verb == "ssh":
            for flag, name, text in (
                ("-L", "local_forward", "Forward a local port to the lease, as in ssh: PORT:HOST:HOSTPORT."),
                ("-R", "remote_forward", "Forward a port of the lease to this PC, as in ssh: PORT:HOST:HOSTPORT."),
                ("-D", "dynamic_forward", "Open a local SOCKS port through the lease, as in ssh."),
            ):
                session.add_argument(flag, dest=name, action="append", metavar="SPEC", help=text)
            session.add_argument(
                "-N", dest="no_command", action="store_true", help="Run no command, only forward ports."
            )
        session.add_argument(
            "--route",
            choices=(*routes, "platform", "rendezvous"),
            default="auto",
            help="Select an SSH route. auto takes the portal, and the platform's own tunnel if the portal is slow or "
            "fails, then the tailnet.",
        )
    proxy = compute_actions.add_parser(
        "proxy",
        parents=[sub_globals],
        help="OpenSSH ProxyCommand for a lease: the owner portal, the platform's own tunnel or the rendezvous route.",
    )
    proxy.add_argument("--ssh-target", choices=("guest", "container"), default="guest", help=target_help)
    proxy.add_argument(
        "--route",
        choices=("auto", "portal", "platform", "rendezvous"),
        default="auto",
        help="auto takes the portal, and the platform's own tunnel if the portal is slow or fails.",
    )
    proxy.add_argument("--replacement-copy", nargs=2, help=argparse.SUPPRESS)
    proxy.add_argument("--share", metavar="WHO", help="Carry the login of a receiver of compute share.")
    proxy.add_argument("handle", help=f"{lease_help} LEASE.dbr and NAME.dbr work too.")
    known = compute_actions.add_parser(
        "known-host",
        parents=[sub_globals],
        help="OpenSSH KnownHostsCommand: print the lease's pinned host key, or nothing.",
    )
    known.add_argument("handle", help=f"{lease_help} LEASE.dbr and NAME.dbr work too.")
    copy_parser = compute_actions.add_parser(
        "copy", parents=[sub_globals], help="Copy a file or tree over concurrent verified streams."
    )
    copy_parser.add_argument("source", metavar="SRC")
    copy_parser.add_argument("destination", metavar="DST")
    copy_parser.add_argument(
        "--to",
        dest="copy_to",
        action="append",
        metavar="DST",
        help="Copy to this place too. Repeat it. Up to four copies run at once.",
    )
    copy_parser.add_argument(
        "--via",
        choices=("relay", "rendezvous", "pc"),
        help="The way between two other machines. Without it: the relay, and rendezvous if the relay does not work.",
    )
    copy_parser.add_argument(
        "--streams",
        type=int,
        choices=range(1, 17),
        help="Connections at once. Without it: up to 16 over the relay, else 1.",
    )
    ssh_config_parser = compute_actions.add_parser(
        "ssh-config",
        parents=[sub_globals],
        help="Print an ssh_config stanza so ssh, scp and rsync reach a lease as NAME.dbr or LEASE.dbr. Once is "
        "enough for this form: later leases need no new stanza. A file from --all-profiles must be written again after "
        "leases change.",
    )
    ssh_config_parser.add_argument("name", nargs="?", metavar="NAME", help="Print only this lease's SSH stanza.")
    ssh_config_parser.add_argument(
        "--all-profiles",
        action="store_true",
        help="Write one Host block per running lease across profiles. Repeat after changing leases.",
    )
    ssh_config_parser.add_argument(
        "--route",
        choices=(*routes, "platform", "rendezvous"),
        default="auto",
        help="Way of the connections. A file cannot use tailnet: connect with compute ssh LEASE --route tailnet.",
    )
    ssh_config_parser.add_argument("--output", type=Path, help="Write an owner-only OpenSSH config file.")
    inventory_parser = compute_actions.add_parser(
        "list",
        parents=[sub_globals],
        help="List this profile's leases, Dot workers, held slots, configurations and gateway pools with their "
        "management commands. Inspect the gateway with gateway status.",
    )
    inventory_parser.add_argument("--offline", action="store_true", help="Only inspect local records.")
    reservations = compute_actions.add_parser(
        "reservations",
        parents=[sub_globals],
        help="Inspect local reservations and release one whose container cannot be checked.",
    )
    reservations.add_argument(
        "--release", metavar="REF", help="Show this exact reservation and how to confirm release."
    )
    reservations.add_argument(
        "--yes", action="store_true", help="Confirm the container is gone and return only its local slot."
    )
    assign = compute_actions.add_parser(
        "assign", parents=[sub_globals], help="Record who uses a lease in compute top. Grants no access."
    )
    assign.add_argument("lease", metavar="LEASE")
    assignment = assign.add_mutually_exclusive_group(required=True)
    assignment.add_argument("who", nargs="?", metavar="WHO", help="A local label of up to 80 printable characters.")
    assignment.add_argument("--clear", action="store_true", help="Remove the assignment.")
    each = compute_actions.add_parser(
        "each",
        parents=[sub_globals],
        help="Run a command on each leased machine of every profile and print the results as JSON.",
        description="Runs up to four commands at once. Each result has its profile, handle, exit code and bounded "
        "output, or a reason the command could not run. A failed machine makes the command exit unsuccessfully.",
    )
    each.add_argument("--this-profile", action="store_true", help="Only the leases of the selected profile.")
    each.add_argument("argv", nargs="+", metavar="ARG", help="Use -- before the remote command and its arguments.")
    measure = compute_actions.add_parser(
        "measure",
        parents=[sub_globals],
        help="Measure CPU speed, disk writes and HTTPS responses on the named leases at the same time.",
        description="It loads each machine for some seconds, so it asks for names. The result, the processor and the "
        "write speed of the disk stay in the record of the lease. After a restart by the service a machine can be on "
        "another host, so measure it again.",
    )
    for command_parser in (up, measure):
        command_parser.add_argument(
            "--download-url",
            metavar="HTTPS_URL",
            help="Measure the first 1 MB of an HTTPS object. On up, use with --count.",
        )
        command_parser.add_argument(
            "--probe-url",
            action="append",
            metavar="HTTPS_URL",
            help="Choose an HTTPS endpoint without credentials, query or fragment. Repeat for up to four endpoints. On up, use with --count.",
        )
    measure.add_argument("leases", nargs="+", metavar="LEASE", help=lease_help)
    check = compute_actions.add_parser(
        "check",
        parents=[sub_globals],
        help="Check machines before you use them or hand them out, one line for each.",
        description="It logs in to each machine and looks at programs, free disk and memory, the limit of open files, "
        "the way to GitHub and PyPI, Docker, and whether the disk is still the same. The exit code is 0 only if all "
        "are good.",
    )
    check.add_argument(
        "leases", nargs="*", metavar="LEASE", help="Names or handles (default: all running leases of this profile)."
    )
    check.add_argument(
        "--tools", metavar="A,B", help="Programs that must be there (default: git,curl,python3,jq,tmux,rsync)."
    )
    left = compute_actions.add_parser(
        "unsaved",
        parents=[sub_globals],
        help="Show in one table what only exists on machines, before you end them.",
        description="Containers that run, volumes, Git work that no remote has, files outside the outputs and large "
        "new files by name. It only looks.",
    )
    left.add_argument(
        "leases", nargs="*", metavar="LEASE", help="Names or handles (default: all running leases of this profile)."
    )
    job = compute_actions.add_parser(
        "job",
        help="Run a long command on a lease that goes on when this PC sleeps, and read its output and exit code later.",
    )
    job_actions = job.add_subparsers(dest="job_action", required=True)
    job_name = "Name of the job, as compute job list shows it."
    for verb, description in (
        ("start", "Start a command after -- and return at once."),
        ("list", "Show jobs on one lease or on the running, unreplaced leases of this profile."),
        ("log", "Print the end of the output of a job."),
        ("wait", "Wait until a job ends, and exit with its exit code."),
        ("stop", "End a job and the processes it started."),
    ):
        action = job_actions.add_parser(verb, parents=[sub_globals], help=description)
        action.add_argument(
            "lease", metavar="LEASE", help=lease_help, **({"nargs": "?"} if verb in ("list", "start") else {})
        )
        if verb == "start":
            action.description = (
                "The job runs until its first process ends. Its output is kept on the machine, the newest 100 to 200 "
                "MB. The name of a job that has ended can be used again. The earlier one is then called NAME.1."
            )
            action.add_argument("--name", help="Name of the job (default: job-1, job-2 and so on).")
            action.add_argument(
                "--request-id",
                help="With an explicit lease, reuse these 32 lowercase hexadecimal digits for retries of one start.",
            )
            action.add_argument(
                "--cpu",
                metavar="TEXT",
                help="Without LEASE: choose only among machines whose processor has this text, for example 9V74.",
            )
            action.add_argument(
                "--dir",
                dest="machine_folder",
                metavar="DIR",
                help="Working directory on the lease. Defaults to /workspace when present, otherwise the login user's home.",
            )
            action.add_argument("argv", nargs="*", metavar="ARG", help="Use -- before the command and its arguments.")
        elif verb != "list":
            action.add_argument("name", metavar="JOB", help=job_name)
        if verb == "log":
            action.add_argument("--follow", action="store_true", help="Print new output until the job ends.")
            action.add_argument(
                "--since-last", action="store_true", help="Go on where the last compute job log of this PC stopped."
            )
        if verb == "wait":
            action.description = (
                "Exits with the exit code of the job, 70 if the job was lost, for example by a restart of the machine, "
                "and 75 if the wait expires without a final status. A connection that breaks is made again."
            )
            action.add_argument(
                "--timeout",
                metavar="DURATION",
                help="Wait limit: 1 to 9,999,999, optionally followed by s, m, h or d. Bare numbers mean seconds. Default: no timeout.",
            )
    history = compute_actions.add_parser(
        "history", parents=[sub_globals], help="Show the recorded history of compute leases."
    )
    history.add_argument("name", nargs="?")
    history.add_argument("--markdown", action="store_true")
    history.add_argument("--since", metavar="DURATION")
    find = compute_actions.add_parser(
        "find", parents=[sub_globals], help="Find living and ended machines across profiles."
    )
    find.add_argument("words", nargs="+", metavar="WORD")
    for report_parser in (history, find):
        report_parser.add_argument("--show-ids", action="store_true")
    note = compute_actions.add_parser(
        "note", parents=[sub_globals], help="Read or set a machine's purpose, rules and guide."
    )
    note.add_argument("name")
    note.add_argument("text", nargs="?")
    note.add_argument("--machine", action="store_true")
    for field in ("purpose", "rules", "guide"):
        note.add_argument("--" + field)
    compute_actions.add_parser("health", parents=[sub_globals], help="Report faults from every profile on this PC.")
    top = compute_actions.add_parser(
        "top",
        parents=[sub_globals],
        help="Show load, memory, disk, processes and network of every lease of every profile on this PC, with the "
        "reasons to act before one fails.",
        description="It shows what the lease timers saw at their last look, with its age, and opens no connection. "
        "They look every 4 minutes, and every minute at a lease that has a warning.",
    )
    top.add_argument(
        "--watch",
        nargs="?",
        type=float,
        const=10,
        metavar="SECONDS",
        help="Show it again and again until Ctrl-C (default: every 10 seconds). With --json one line for each.",
    )
    top.add_argument("--this-profile", action="store_true", help="Only the leases of the selected profile.")
    for verb, description in (
        ("extend", "Extend an owned compute lease and verify the service deadline."),
        ("status", "Inspect the creation receipt and service deadline for an owned compute draft."),
        ("reap", "Reconcile pending cleanup for one compute draft."),
        ("save", "Save unsaved lease work to this PC."),
        ("checkpoint", "Copy verified workspace outputs to the profile."),
        ("down", "Checkpoint and retire one owned compute draft."),
    ):
        action = compute_actions.add_parser(verb, parents=[sub_globals], help=description)
        action.add_argument(
            "handle",
            **({"nargs": "?"} if verb in ("reap", "extend") else {}),
            help=lease_help,
        )
        if verb == "save":
            action.add_argument("directory", nargs="?", metavar="DIR", help="Local recovery directory.")
            action.add_argument(
                "--include-outputs", action="store_true", help="Include declared outputs under the save limits."
            )
        if verb in ("save", "down"):
            action.add_argument(
                "--include-credentials",
                action="store_true",
                help="Include credential-like files, Git objects without a name and all values of Git settings in the save.",
            )
        if verb == "status":
            action.add_argument("--show-ids", action="store_true", help=raw_id_help)
        if verb in ("extend", "reap", "down"):
            action.add_argument("--tailscale-credential-file", metavar="FILE", help=credential_help)
        if verb == "extend":
            from .compute_lifecycle import CLOCK_CHECK_SCOPE

            action.description = (
                f"{CLOCK_CHECK_SCOPE} Several names give one table of the ends. During a quiet period it asks only the "
                "service and not the machine."
            )
            action.add_argument("more_handles", nargs="*", metavar="LEASE", help="More leases. Four run at once.")
            action.add_argument(
                "--all", action="store_true", help="Extend every kept lease across profiles with --to-most."
            )
            wish = action.add_mutually_exclusive_group(required=True)
            wish.add_argument("--ttl", help="Requested lifetime from now, for example 90m.")
            wish.add_argument(
                "--to-most",
                action="store_true",
                help="Renew now up to the most that the service grants, whatever is left (seen: 6 hours).",
            )
        if verb == "down":
            action.add_argument(
                "more_handles",
                nargs="*",
                metavar="LEASE",
                help="More leases to end with it, after one table and one question.",
            )
            action.add_argument(
                "--save",
                nargs="?",
                const="",
                metavar="DIR",
                help="Save work and recheck it before retiring. " + SAVE_WRITER_WARNING,
            )
            action.description = (
                "It first looks in the lease for uncommitted files, commits that no remote has, stashes and files "
                "outside the declared outputs. Bridge limit (fixed): 45 seconds. It lists what would be lost and asks "
                "in a terminal. Elsewhere it then stops nothing without --yes. The same holds if the look was not "
                "complete or nothing answers. Only a lease that is proven to be gone needs no --yes."
            )
            action.add_argument(
                "--yes",
                action="store_true",
                help="Stop without a question. One look of at most 15 seconds, for all named leases together, still "
                "says at the end what was not saved.",
            )
            action.add_argument(
                "--skip-copy",
                action="store_true",
                help="End the lease without a final copy of its outputs. Files that no checkpoint holds are lost.",
            )
        if verb == "reap":
            action.add_argument("--dry-run", action="store_true", help="Inspect the pending lease without changes.")
    share_parser = compute_actions.add_parser(
        "share",
        parents=[sub_globals],
        help="Hand leases to another agent, tool or person for ordinary SSH, and take them back.",
        description="The receiver gets a folder with a key of its own and an ssh_config, and needs nothing else than "
        "ssh. The key opens only these leases, until the end that you set. The receiver cannot move the end, reach "
        "another lease or end this one. Without --to it lists what is shared. The same command again moves the end, "
        "and after you replaced a lease it points the name at the new one.",
    )
    share_parser.add_argument("leases", nargs="*", metavar="NAME", help="Names or handles of leases.")
    share_parser.add_argument("--to", metavar="WHO", help="The receiver, for example bob. One key and folder for each.")
    share_parser.add_argument(
        "--for",
        dest="share_for",
        metavar="DURATION",
        help="How long, from now (default: 24h). Bridge limit (fixed): 30 days.",
    )
    share_parser.add_argument("--as", dest="share_name", metavar="NAME", help="The name that the receiver uses.")
    share_parser.add_argument(
        "--key",
        metavar="FILE",
        help="The receiver's own Ed25519 public key. Then no private key is made or handed over.",
    )
    share_parser.add_argument(
        "--out", metavar="DIR", help="The folder for the receiver (default: dot-bridge-shares/WHO in your home)."
    )
    share_parser.add_argument(
        "--tailnet",
        action="store_true",
        help="For a receiver on another PC of your tailnet. Needs a guest that has joined the tailnet.",
    )
    share_parser.add_argument(
        "--off", action="store_true", help="Take it back now, with all connections and programs of the receiver."
    )
    group_parser = compute_actions.add_parser(
        "group",
        parents=[sub_globals],
        help="Let leases reach each other by name with ssh, scp and rsync, also while this PC is off.",
        description="Without an option it lists the groups of all profiles on this PC. Whoever controls one lease of a "
        "group can log in to all others there. So a lease in a group cannot be shared.",
    )
    group_parser.add_argument("leases", nargs="*", metavar="NAME", help="Names or handles of leases.")
    group_change = group_parser.add_mutually_exclusive_group()
    group_change.add_argument("--join", metavar="TEAM", help="Take the leases into this group. The first one makes it.")
    group_change.add_argument("--leave", action="store_true", help="Take the leases out of their group.")
    grow_parser = compute_actions.add_parser(
        "grow",
        parents=[sub_globals],
        help="Give the guest of a lease a larger disk while it runs.",
        description="It ends no program and changes no file. A disk cannot get smaller. The container keeps 2 GB for "
        "itself, and a size that it has no room for is refused with the largest one that fits.",
    )
    grow_parser.add_argument("handle", help=lease_help)
    grow_parser.add_argument("size", metavar="SIZE", help="The new size of the whole disk in GB, for example 80.")
    grow_parser.add_argument(
        "--at-restart",
        action="store_true",
        help="For a guest on an older kernel: make the disk longer now. The guest takes it at its next start.",
    )
    repair_parser = compute_actions.add_parser(
        "repair",
        parents=[sub_globals],
        help="Compare the bridge's own programs on a lease with their bake and restore them. Works while SSH refuses.",
    )
    repair_parser.add_argument("handle", help=lease_help)
    repair_parser.add_argument("--apply", action="store_true", help="Restore the programs. Default: only show them.")
    repair_parser.add_argument(
        "--restart",
        action="store_true",
        help="Only for a container that lost its internet with its tailnet node: start it again without that node. "
        "This ends every program in it.",
    )
    connections_parser = compute_actions.add_parser(
        "connections",
        parents=[sub_globals],
        help="Switch the SSH connections to all leases of this profile off or on, for example for a new sign-in.",
        description="off ends the open ones and keeps new ones away until you say on. A client that keeps its "
        "connection then comes back by itself. Other profiles go on, and the lease timer too.",
    )
    connections_parser.add_argument("connections_action", choices=("off", "on", "status"))
    autostart_parser = compute_actions.add_parser(
        "autostart",
        parents=[sub_globals],
        help="Show, turn off or turn on the start of the lease timer after a sign-in or a crash.",
        description="The first compute up on the command line registers a check in your user's scheduler and says so "
        "on stderr: at every sign-in and every 5 minutes it starts the lease timer if it is missing. It opens no "
        "window and needs no administrator. The end of the last lease removes it. disable removes it now and for good.",
    )
    autostart_parser.add_argument(
        "autostart_action",
        choices=("enable", "disable", "status", "check", "stop"),
        help="stop ends this home's running timer. check starts it again when leases need it.",
    )
    autostart_parser.add_argument("--dry-run", action="store_true", help="Show what would change and change nothing.")
    compute_actions.add_parser(
        "back", parents=[sub_globals], help="Read lease changes and completed jobs since the timer last ran."
    )
    away = compute_actions.add_parser(
        "away", parents=[sub_globals], help="Renew running leases across profiles and check work before switching off."
    )
    away_mode = away.add_mutually_exclusive_group()
    away_mode.add_argument(
        "--test", metavar="DURATION", help="Pause renewal for this long, then report changes. Leases can expire."
    )
    away_mode.add_argument("--until", metavar="TIME", help="Check whether every grant reaches this ISO time.")
    quiet = compute_actions.add_parser(
        "quiet", parents=[sub_globals], help="Pause machine visits and keep renewing the lease until TIME."
    )
    quiet.add_argument("handle", help=lease_help)
    quiet.add_argument("more_handles", nargs="*", metavar="LEASE", help="More leases for the same quiet period.")
    quiet.add_argument(
        "--until", required=True, metavar="TIME", help="End of the quiet period, in local time or with a UTC offset."
    )
    keep = compute_actions.add_parser(
        "keep",
        parents=[sub_globals],
        help="Renew a lease until a time you name, or until you turn it off.",
        description="The lease timer renews the service grant. It runs without this terminal, and comes back by "
        "itself after a restart of the PC (see compute autostart). Any compute up, keep, extend or ssh command starts "
        "it, too.",
    )
    keep.add_argument("handle", help=lease_help)
    keep.add_argument("--renew-below", metavar="DURATION", help="Renew this lease with 30m to 330m left (default: 3h).")
    span = keep.add_mutually_exclusive_group()
    span.add_argument("--for", dest="keep_for", metavar="DURATION", help="Keep it from now, for example 48h.")
    span.add_argument(
        "--until",
        metavar="TIME",
        help="Keep it until a time such as 2030-12-31T18:00 (local) or 2030-12-31T18:00Z (UTC).",
    )
    span.add_argument("--off", action="store_true", help="Stop renewing. The lease ends with its service grant.")
    p_models = _add(
        "models",
        "List the models advertised in the ASB API and model catalog, their context windows and Messages family aliases.",
    )
    p_models.add_argument(
        "--workers",
        action="store_true",
        help="Compare catalog limits, worker policy, account observations and pre-job costs.",
    )
    defaults = p_models.add_subparsers(dest="model_action").add_parser(
        "defaults",
        parents=[sub_globals],
        help="Show, set or reset this profile's Codex client model and effort.",
        description="With no options, show the profile defaults. Set either value or reset both. "
        "Fleet uses its spawn flags and inherits on send. MCP uses its worker default and server effort. "
        "Gateway requests use the gateway's configured default when they omit a model.",
    )
    defaults.add_argument("--model", help="Profile model slug.")
    defaults.add_argument("--effort", help="Profile reasoning effort.")
    defaults.add_argument(
        "--reset",
        nargs="?",
        choices=("model", "effort", "both"),
        const="both",
        help="Remove one override or both (default).",
    )
    defaults.add_argument("--dry-run", action="store_true", help="Show the proposed defaults.")
    p_models.add_argument("--include-hidden", action="store_true", help="Include hidden models from /wham/models.")

    p_quota = _add(
        "quota",
        "Show reported Codex credit windows from backend-api usage, ASB or response headers, and "
        "locally observed Dot worker and room signals for this profile. Member or workspace "
        "scope is not measured.",
    )
    p_quota.add_argument(
        "--all-profiles",
        action="store_true",
        help="Show Dot usage estimates and Codex windows for every discovered profile.",
    )
    p_quota.add_argument("--history", action="store_true", help="Include plan limit history.")
    p_quota.add_argument("--breakdown", action="store_true", help="Include daily token breakdown.")
    p_quota.add_argument("--flags", action="store_true", help="Include non-PII account plan flags.")

    p_an.add_argument("--project", help="Filter telemetry to one project_id.")
    p_an.add_argument(
        "--client", choices=("codex", "claude", "dot_bridge", "unknown"), help="Filter by advisory client family."
    )
    p_an.add_argument("--surface", help="Filter by ledger surface, such as responses, messages, mcp or cli.")
    p_an.add_argument(
        "--group-by",
        help="Group by one of the listed keys. Member and profile pool groups both use digests.",
        choices=[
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
        ],
    )
    p_an.add_argument("--table", action="store_true", help="Print the plain usage table (by route by default).")

    p_proj = _add("project", "Manage room or subagent project sessions and parallel fanout.")
    psub = p_proj.add_subparsers(dest="project_command", required=True)

    p_prun = psub.add_parser("run", help="Run a turn in a shared room or a subagent session.", parents=[sub_globals])
    p_prun.add_argument("project_id", help="Project identifier (1-64 chars matching [A-Za-z0-9._-]).")
    p_prun.add_argument("prompt", help="Prompt text for this project turn.")
    p_prun.add_argument(
        "--plane",
        choices=["room", "subagent"],
        default="room",
        help="room: the Dot room, Dot credits (default). subagent: Codex credits, needs --allow-codex-credits.",
    )
    p_prun.add_argument("--dot", help="Dot display name or id (when plane=room or fallback-plane=room).")
    p_prun.add_argument("--model", help="Override model slug.")
    p_prun.add_argument(
        "--effort",
        help="Reasoning effort, if the model offers it: low, medium, high, xhigh, max, ultra, persistent. "
        "Bridge limit: the bridge refuses ultra and persistent for Dot workers. Room turns carry no "
        "effort.",
    )
    p_prun.add_argument("--service-tier", help="Optional service tier (e.g. fast).")
    p_prun.add_argument(
        "--context-window",
        help="Context window in tokens, or 'default'. Bridge limit: 32000 through the largest "
        "catalog or configured maximum (872000 if neither is set), subject to the selected model's limit. "
        "Room turns validate this value but omit it from the request.",
    )
    p_prun.add_argument("--fallback-plane", choices=["none", "room"], default="none")
    p_prun.add_argument("--ephemeral", action="store_true", help="Do not persist a remote thread.")
    p_prun.add_argument("--timeout", type=float, default=240.0)
    p_prun.add_argument("--sandbox-mode", default=DEFAULT_SANDBOX_MODE)
    p_prun.add_argument("--approval-policy", default=DEFAULT_APPROVAL_POLICY)
    p_prun.add_argument("--allow-danger-sandbox", action="store_true")

    p_pfan = psub.add_parser("fanout", help="Run turns across multiple projects in parallel.", parents=[sub_globals])
    p_pfan.add_argument("--tasks-json", help="JSON array of {project_id, prompt, ...} objects.")
    p_pfan.add_argument("--tasks-file", help="Path to JSON file containing an array of fanout tasks.")
    p_pfan.add_argument("--max-workers", type=int, default=DEFAULT_FANOUT_WORKERS)
    p_pfan.add_argument(
        "--plane",
        choices=["room", "subagent"],
        default="room",
        help="Default plane of each task: room (Dot credits, default) or subagent (needs --allow-codex-credits).",
    )
    p_pfan.add_argument("--model")
    p_pfan.add_argument("--effort")
    p_pfan.add_argument("--fallback-plane", choices=["none", "room"], default="none")
    p_pfan.add_argument("--timeout", type=float, default=240.0)
    p_pfan.add_argument("--allow-danger-sandbox", action="store_true")
    for command in (p_prun, p_pfan):
        command.add_argument("--allow-codex-credits", action="store_true", help=CODEX_CREDITS_HELP)
        command.add_argument("--workspace", choices=("off", "read", "write"), default="off")
        command.add_argument("--workspace-root", type=Path, default=bridge_env.get("DOT_BRIDGE_WORKSPACE_ROOT"))

    psub.add_parser("list", help="List project sessions for this profile.", parents=[sub_globals])

    p_pstat = psub.add_parser(
        "status", help="Show session metadata and analytics for one project.", parents=[sub_globals]
    )
    p_pstat.add_argument("project_id")

    p_prst = psub.add_parser("reset", help="Reset a project's remote thread binding.", parents=[sub_globals])
    p_prst.add_argument("project_id")
    p_prst.add_argument(
        "--no-archive-remote",
        action="store_true",
        help="Forget the session here only. Its thread stays open at the service instead of being archived.",
    )

    p_parc = psub.add_parser("archive", help="Archive a project's remote thread.", parents=[sub_globals])
    p_parc.add_argument("project_id")
    p_parc.add_argument("--remove", action="store_true", help="Remove project record from sessions.json.")

    p_pgc = psub.add_parser("gc", help="Archive and prune stale project sessions.", parents=[sub_globals])
    p_pgc.add_argument("--max-age-hours", type=float, default=168.0)
    p_pgc.add_argument(
        "--no-archive-remote",
        action="store_true",
        help="Forget the session here only. Its thread stays open at the service instead of being archived.",
    )

    p_del = _add("delegate", "Delegate a task to the Dot room (Dot credits) or an aeon_child subagent (opt-in).")
    p_del.add_argument("task", help="Task text, list, or status/wait/cancel followed by a delegation ID.")
    p_del.add_argument("delegation_id", nargs="?")
    p_del.add_argument(
        "--no-wait",
        action="store_true",
        help="Return at once. Requires --mode subagent --allow-codex-credits. For a Dot worker use "
        "worker_spawn over MCP.",
    )
    p_del.add_argument("--name", help="Optional delegation label.")
    p_del.add_argument(
        "--queue-timeout",
        type=float,
        help="Maximum seconds a delegation waits in the delegation queue before it starts.",
    )
    p_del.add_argument(
        "--mode",
        choices=["room", "subagent"],
        default="room",
        help="room: the Dot room, Dot credits (default). subagent: Codex credits, needs --allow-codex-credits.",
    )
    p_del.add_argument("--allow-codex-credits", action="store_true", help=CODEX_CREDITS_HELP)
    p_del.add_argument("--ephemeral", action="store_true", help="Use an ephemeral subagent thread.")
    p_del.add_argument("--dot")
    p_del.add_argument("--model")
    p_del.add_argument("--effort", help="Reasoning effort override.")
    p_del.add_argument(
        "--context-window",
        help=window_help + " Use default for the standard window.",
    )
    p_del.add_argument("--service-tier", help="Optional service tier (e.g. fast).")
    p_del.add_argument("--timeout", type=float, default=240.0)
    p_del.add_argument("--sandbox-mode", default=DEFAULT_SANDBOX_MODE)
    p_del.add_argument("--approval-policy", default=DEFAULT_APPROVAL_POLICY)
    p_del.add_argument("--allow-danger-sandbox", action="store_true")

    p_watch = _dot("watch", "Watch real-time Dot WebSocket events.")
    p_watch.add_argument("--dot")
    p_watch.add_argument("--route-to-thread", help="Deliver Dot replies into a local Codex thread id.")
    p_watch.add_argument("--timeout", type=float, help="Stop watching after N seconds.")
    p_watch.add_argument(
        "--heartbeat",
        type=float,
        default=30.0,
        help="Seconds without an event after which one line says that the watch lives (default: 30, 0: never).",
    )
    p_watch.add_argument("--max-events", type=int)

    p_doc = _add(
        "doctor",
        "Check auth, profile isolation, bridge wiring, gateways, configuration readiness and slots. "
        "Use --network or --live to check the network. With --live it also runs short Dot worker turns "
        "(spends Dot credits).",
    )
    p_doc.add_argument(
        "--local-only", action="store_true", help="Report pending environments without running remote cleanup."
    )
    p_doc.add_argument(
        "--network", action="store_true", help="Sample fresh TCP and TLS connections per address family."
    )
    p_doc.add_argument("--wire-test", action="store_true", help="Exercise installed clients on offline loopback echo.")
    p_doc.add_argument(
        "--probe-mcp", action="store_true", help="Probe the pinned bridge with initialize and tools/list."
    )
    p_doc.add_argument(
        "--claude-config-dir", action="append", type=Path, help="Claude Code folder to inspect (repeatable)."
    )
    p_doc.add_argument(
        "--claude-desktop-dir", type=Path, help="Chat-tab folder opened by Edit Config in Claude Desktop."
    )
    p_doc.add_argument(
        "--all-claude-profiles",
        action="store_true",
        help="Also inspect ~/.claude and every ~/claude-profiles/*/.claude.",
    )
    p_doc.add_argument(
        "--show-ids", action="store_true", help="Print the e-mail address and the IDs of the login in full."
    )
    p_doc.add_argument("--docs-only", action="store_true", help="Inspect installed documents without login or probes.")
    p_doc.add_argument(
        "--live",
        action="store_true",
        help="Ping the backend and test MCP and gateway instructions with short Dot-credit turns.",
    )
    p_doc.add_argument(
        "--probe-worker", action="store_true", help="With --live, create one Dot worker, run a marker turn, archive."
    )
    worker_strategy_help = (
        "Worker creation strategy, repeatable, tried in order (default: bounded forks). "
        "Both forks require empty history or one verified seed turn. prewarm_orbit is opt-in "
        "only: its Dot quota admission rests on a client-supplied service label, recorded per worker as "
        "billing_basis=client_service_label. Also DOT_BRIDGE_WORKER_STRATEGIES (comma list)."
    )
    p_doc.add_argument(
        "--worker-strategy",
        action="append",
        choices=("prewarm_orbit", "fork", "fork_full", "direct_source", "worker_tool_create"),
        help=worker_strategy_help,
    )

    p_doc.add_argument(
        "--contract",
        action="store_true",
        help="Also run the live backend contract canary (same report as `dot_bridge contract`).",
    )
    contract = _add("contract", "Live canary: check the shapes of the undocumented backends (keys only, read-only).")
    contract.add_argument("--slow-limit", type=int, help="Fail after this many slow checks. Zero disables this limit.")

    p_envd = _add(
        "env",
        "Run commands and move files without a model turn. Use --worker for a lease or container Dot "
        "worker, or --target dot-workspace for the Dot cloud computer. For linked PC status and info "
        "use --target pc. See env history for the local audit.",
    )
    envsub = p_envd.add_subparsers(dest="env_verb", required=True)
    from .env_access import add_env_commands

    from . import env_docker

    env_docker.add_commands(envsub, sub_globals)
    add_env_commands(envsub, sub_globals)
    env_target = argparse.ArgumentParser(add_help=False)
    env_target.add_argument(
        "--worker",
        help="Lease handle from env start, or a container Dot worker's worker_spawn name, worker key or "
        "key-hash prefix from dot-worker list.",
    )
    env_target.add_argument(
        "--target",
        choices=("dot-workspace", "pc"),
        help="dot-workspace: the Dot cloud computer (explicit opt-in, all verbs). pc: linked PC status "
        "and info only. The bridge refuses exec, read and write because the relay is outside the "
        "desktop guard and exec recorder.",
    )
    from .env_access import DEFAULT_OUTPUT_CAP, DEFAULT_TIMEOUT_MS, MAX_TIMEOUT_MS

    env_cap = argparse.ArgumentParser(add_help=False)
    env_cap.add_argument(
        "--output-bytes-cap",
        type=int,
        help=f"Bytes of stdout/stderr or file data returned (default {DEFAULT_OUTPUT_CAP}).",
    )
    env_status = envsub.add_parser("status", help="Connection status and phase.", parents=[sub_globals, env_target])
    env_status.add_argument("--show-ids", action="store_true", help=raw_id_help)
    info = envsub.add_parser("info", help="Shell and working directory.", parents=[sub_globals, env_target])
    info.add_argument(
        "--docker", action="store_true", help="Probe daemon driver, disk usage and available workspace space."
    )
    info.add_argument("--docker-context", choices=("dot-bridge",), help="Probe the separate rootless daemon.")
    p_eexec = envsub.add_parser(
        "exec", help="Run one argv (after --) with no agent.", parents=[sub_globals, env_target, env_cap]
    )
    p_eexec.add_argument("--cwd", help="Absolute working directory (worker default /workspace).")
    p_eexec.add_argument(
        "--timeout-ms", type=int, help=f"Command timeout, 1000..{MAX_TIMEOUT_MS} (default {DEFAULT_TIMEOUT_MS})."
    )
    p_eexec.add_argument("argv", nargs=argparse.REMAINDER, help="-- COMMAND ARGS...")
    p_eread = envsub.add_parser("read", help="Read one file.", parents=[sub_globals, env_target, env_cap])
    p_eread.add_argument("path")
    p_eread.add_argument("--out", help="Download the whole file. Omit --output-bytes-cap in this mode.")
    p_eread.add_argument("--force", action="store_true", help="Replace an existing --out file.")
    p_ewrite = envsub.add_parser(
        "write", help="Write one file (verified by sha256).", parents=[sub_globals, env_target]
    )
    p_ewrite.add_argument("path")
    src = p_ewrite.add_mutually_exclusive_group(required=True)
    src.add_argument("--from", dest="from_file", help="Local file to upload.")
    src.add_argument("--text", help="Text to write (UTF-8).")
    p_els = envsub.add_parser("ls", help="List a directory.", parents=[sub_globals, env_target])
    p_els.add_argument("path")
    p_epush = envsub.add_parser(
        "push", help="Upload a local file (chunked, sha256-verified).", parents=[sub_globals, env_target]
    )
    p_epush.add_argument("local")
    p_epush.add_argument("remote")
    p_epull = envsub.add_parser(
        "pull", help="Download a remote file (chunked, sha256-verified).", parents=[sub_globals, env_target]
    )
    p_epull.add_argument("remote")
    p_epull.add_argument("local")
    p_epull.add_argument("--force", action="store_true", help="Replace an existing local file.")
    p_ehist = envsub.add_parser("history", help="Recent direct calls from the local audit log.", parents=[sub_globals])
    p_ehist.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Maximum entries from the end of the local audit log. Values below 1 select one.",
    )

    p_work = _add(
        "dot-worker",
        "List, probe, clean up or close Dot workers tracked across processes for this profile. Use "
        "worker_list for the named workers in one MCP session.",
    )
    for command in (p_work, p_doc, probe):
        command.add_argument("--force", action="store_true", help="Try one worker probe despite a recorded Dot limit.")
    p_work.add_argument("dot_worker_action", choices=("list", "probe", "gc", "close"))
    p_work.add_argument("key", nargs="?", help="close: the worker key, or a key-hash prefix from `dot-worker list`.")
    p_work.add_argument("--model", default="gpt-6.2-sol", help="probe: requested model.")
    p_work.add_argument("--effort", default="low", help="probe: requested reasoning effort.")
    p_work.add_argument("--context-window", type=cli_window, help=window_help + " Use default for the standard window.")
    p_work.add_argument("--dry-run", action="store_true", help="gc: preview cleanup without applying it.")
    p_work.add_argument("--older-than", type=float, default=None, help="gc: idle seconds before archiving.")
    p_work.add_argument("--refresh", action="store_true", help="list: rescan Dot threads instead of the cache.")
    p_work.add_argument("--show-ids", action="store_true", help="Print raw thread ids and key hashes.")
    p_work.add_argument(
        "--worker-strategy",
        action="append",
        choices=("prewarm_orbit", "fork", "fork_full", "direct_source", "worker_tool_create"),
        help=worker_strategy_help,
    )

    # --- tailnet (opt-in nodes for managed-container workers) ---
    p_tn = _add(
        "tailnet",
        "Manage tagged Tailscale nodes for managed workers. Keep the API access token or OAuth "
        "client on the operator PC.",
    )
    tnsub = p_tn.add_subparsers(dest="tailnet_verb", required=True)
    tn_cfg = argparse.ArgumentParser(add_help=False)
    tn_cfg.add_argument(
        "--tailscale-oauth-file",
        "--tailscale-credential-file",
        metavar="FILE",
        help="Local UTF-8 file with one API access token (optional api_key= prefix) or "
        "client_id= and client_secret= lines. "
        "Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.",
    )
    setup_help = (
        "Check the local credential and preview the tagOwners entry. "
        "In Tailscale Settings, open Keys, then Generate access token. Choose 1 to 90 days. "
        "The token grants your role's full API permissions. You may revoke it after setup. "
        "Keep a valid credential for join, leave and reap. "
        "For least privilege, open Trust credentials, then Credential, then OAuth, then Generate credential. "
        "Grant auth_keys and devices:core write access only for tag:dot-cloud-workers. "
        "OAuth setup needs policy_file access to inspect or edit policy. "
        "Ready confirms policy access and the tag definition. Join and cleanup still need the worker scopes. "
        "The bridge uses either credential locally. Workers receive only single-use, ephemeral, preauthorized keys."
    )
    setup = tnsub.add_parser("setup", help=setup_help, description=setup_help, parents=[sub_globals, tn_cfg])
    mode = setup.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Validate without saving changes (default).")
    mode.add_argument("--yes", action="store_true", help="Apply the validated change if the policy still matches.")
    tn_worker = argparse.ArgumentParser(add_help=False)
    tn_worker.add_argument("--worker", required=True, help="A worker_spawn name, a worker key, or a key-hash prefix.")
    p_tnst = tnsub.add_parser("status", help="Safe tailnet fields per worker.", parents=[sub_globals, tn_cfg])
    p_tnst.add_argument("--worker", help="Only this worker.")
    p_tnst.add_argument("--live", action="store_true", help="Also check the node, this PC's view and a ping.")
    tnsub.add_parser("join", help="Join a managed worker's container.", parents=[sub_globals, tn_cfg, tn_worker])
    tnsub.add_parser("leave", help="Remove the node and verify it is gone.", parents=[sub_globals, tn_cfg, tn_worker])
    p_tnreap = tnsub.add_parser(
        "reap", help="Remove verified offline nodes of closed workers.", parents=[sub_globals, tn_cfg]
    )
    p_tnreap.add_argument("--dry-run", action="store_true", help="Count only.")
    p_tnssh = tnsub.add_parser(
        "ssh",
        help="Open OpenSSH to the container Dot worker's worker node as the agent login (pass OpenSSH "
        "arguments after --).",
        parents=[sub_globals, tn_cfg, tn_worker],
    )
    p_tnssh.add_argument("argv", nargs=argparse.REMAINDER, help="-- [SSH OPTIONS] [COMMAND]")
    p_tnscp = tnsub.add_parser(
        "scp", help="scp with :/remote/path for the node side.", parents=[sub_globals, tn_cfg, tn_worker]
    )
    p_tnscp.add_argument("argv", nargs=argparse.REMAINDER, help="-- SRC DST (remote side as :/path)")

    # --- configuration (the "dot-bridge cloud worker" environment config; cloud_worker_env.py) ---
    p_ce = _add(
        "configuration",
        "Manage worker configurations, including offline and numbered configurations. Inspect local "
        "sources in scripts/dot_bridge/cloud_worker/.",
    )
    cesub = p_ce.add_subparsers(dest="configuration_action", required=True)
    cesub.add_parser(
        "list",
        parents=[sub_globals],
        help="List every configuration that you own and mark those linked to this profile.",
    )
    pool_warning = (
        "Create N numbered worker configurations, each with its own draft slot. They stay until you "
        "delete them with configuration delete. Use env stop to release a lease."
    )
    pool_text = (
        "Add numbered worker configurations or update their setup. Use configuration select default to clear a "
        "selection and configuration delete to remove a configuration."
    )
    ce_pool = cesub.add_parser("pool", parents=[sub_globals], help=pool_text, description=pool_text).add_subparsers(
        dest="slots_action", required=True
    )
    ce_add = ce_pool.add_parser("add", parents=[sub_globals], help=pool_warning, description=pool_warning)
    ce_add.add_argument("selection", type=int, metavar="N", help="Number of configurations to add.")

    def cloud_timeout(raw):
        value = float(raw)
        if not math.isfinite(value) or value <= 0:
            raise argparse.ArgumentTypeError("Use a positive finite timeout in seconds.")
        return value

    ce_timeout = argparse.ArgumentParser(add_help=False)
    ce_timeout.add_argument(
        "--timeout",
        type=cloud_timeout,
        default=1800.0,
        help="Maximum seconds for one build. The wait for another build before it has a limit of its own, 4 hours.",
    )
    ce_renew = ce_pool.add_parser(
        "update",
        parents=[sub_globals, ce_timeout],
        help="Give numbered worker configurations the setup of this version, one after the other. Each one usually "
        "takes 2 to 4 minutes. Only configurations that this computer made are changed, because the service does not "
        "show the machines of other computers (see --not-in-use). One with a draft, a lease or a setup of an unknown "
        "version is left "
        "alone. Run it again after a break. Earlier releases cannot use an updated configuration.",
    )
    ce_renew.add_argument(
        "names",
        nargs="*",
        metavar="NAME",
        help="Only these. Without a name, every one with an older setup that this computer made.",
    )
    ce_renew.add_argument("--yes", action="store_true", help="Update without a question.")
    ce_renew.add_argument(
        "--not-in-use",
        action="store_true",
        help="I know that no other computer runs a machine on the named ones. Update them although this computer has "
        "no record that it made them. A machine that runs there all the same keeps the setup of its start.",
    )
    ce_renew.add_argument("--dry-run", action="store_true", help="Show what the update would do. Change nothing.")
    ce_delete = cesub.add_parser(
        "delete",
        parents=[sub_globals],
        help="Delete worker configurations for good. Only one that this computer made can go, or any with "
        "--not-in-use. One that has a draft, a lease or a selection stays, and then none is deleted.",
    )
    ce_delete.add_argument("names", nargs="+", metavar="NAME", help="The full name, such as 'dot-bridge vm-pool 2'.")
    ce_delete.add_argument(
        "--default-configuration",
        action="store_true",
        help="Allow the name of a default configuration.",
    )
    ce_delete.add_argument("--dry-run", action="store_true", help="Show what would be deleted. Delete nothing.")
    ce_delete.add_argument("--yes", action="store_true", help="Delete without a question.")
    ce_delete.add_argument(
        "--not-in-use",
        action="store_true",
        help="I know that no other computer runs a machine on it. Delete it although this computer has no record that "
        "it made it. A machine that runs there all the same can no longer be used or stopped.",
    )
    ce_wait = argparse.ArgumentParser(add_help=False, parents=[ce_timeout])
    ce_wait.add_argument("--no-wait", action="store_true", help="Return before the new version is ready.")
    ce_ids = argparse.ArgumentParser(add_help=False)
    ce_ids.add_argument("--show-ids", action="store_true", help="Print raw config and version ids.")
    p_ceshow = cesub.add_parser(
        "show",
        help="Show local sources, the published configuration revision and how the worker configuration "
        "resolves, including its base configuration fallback.",
        parents=[sub_globals, ce_ids],
    )
    p_ceshow.add_argument("--script", action="store_true", help="Print the rendered install script only (offline).")
    p_ceshow.add_argument("--start-skill", action="store_true", help="Print the start skill only (offline).")
    ce_create = cesub.add_parser(
        "create", help="Create the config once and wait for a ready version.", parents=[sub_globals, ce_wait, ce_ids]
    )
    ce_create.add_argument(
        "--compute-configuration",
        dest="config_name",
        metavar="NAME",
        help="Create and publish compute's own configuration ('dot-bridge compute'); never the shared one.",
    )
    ce_create.add_argument(
        "--count",
        type=int,
        metavar="N",
        help="Make N more compute configurations side by side, one for each machine, 6 to 10 minutes each. An addition that was interrupted "
        "is finished first and counts as one. They stay until you delete them. It does not go with "
        "--compute-configuration or --no-wait.",
    )
    ce_create.add_argument(
        "--at-once", type=int, metavar="N", help="With --count: how many images are made at a time (default: 8)."
    )
    ce_update = cesub.add_parser(
        "update",
        help="Upload the current sources as a new configuration revision and publish it. Machines and workers of "
        "other computers can run on the configuration. What runs keeps its setup.",
        parents=[sub_globals, ce_wait, ce_ids],
    )
    ce_update.add_argument(
        "--compute-configuration",
        dest="config_name",
        metavar="NAME",
        help="Update compute's own configuration ('dot-bridge compute'); never the shared one.",
    )
    ce_update.add_argument(
        "--guest-inbox", help="Override the packaged guest bake inputs for the dedicated compute configuration."
    )
    ce_update.add_argument("--if-release", help="Require the published revision offered by configuration verify.")
    cesub.add_parser(
        "build", help="Run the install in an onboarding environment and snapshot it.", parents=[sub_globals, ce_timeout]
    )
    ce_verify = cesub.add_parser(
        "verify", help="Check the live config against the sources (exit 1 when not).", parents=[sub_globals]
    )
    ce_verify.add_argument("--guest-inbox", help="Compare this inbox to the dedicated compute publication.")
    ce_verify.add_argument(
        "--compute-configuration",
        dest="config_name",
        metavar="NAME",
        help="Verify compute's own configuration ('dot-bridge compute').",
    )
    p_ceoff = cesub.add_parser(
        "offline",
        help="The network-disabled config worker_spawn network=false forks onto: show it, or create it once.",
        parents=[sub_globals, ce_ids],
    )
    p_ceoff.add_argument("selection", nargs="?", choices=["show", "create"], default="show")
    p_cesel = cesub.add_parser(
        "select",
        help="Choose the worker configuration by name or asenvcfg_ id. Use base for the base configuration or "
        "default to clear the choice.",
        parents=[sub_globals],
    )
    p_cesel.add_argument(
        "selection", metavar="CONFIG", help="A config name, an asenvcfg_ id, `base`, or `default` (clear the choice)."
    )

    p_imcp = _add("install-mcp", "Wire [mcp_servers.dot_bridge] into Codex config.toml.")
    p_imcp.add_argument("--profiles", metavar="NAME,...", help="Serve the listed profiles together over local stdio.")
    p_imcp.add_argument("--target", choices=("codex", "claude-code", "claude-desktop"), default="codex")
    p_imcp.add_argument("--claude-config-dir", type=Path, help="Claude Code folder (CLAUDE_CONFIG_DIR).")
    p_imcp.add_argument(
        "--claude-desktop-dir",
        type=Path,
        help="Chat-tab folder opened by Edit Config in Claude Desktop (claude-desktop).",
    )
    p_imcp.add_argument(
        "--scope",
        choices=("user", "project", "local"),
        default="user",
        help="Local scope requires the Claude CLI. Use --claude-cli PATH if needed.",
    )
    p_imcp.add_argument(
        "--claude-cli",
        type=Path,
        help="Claude CLI to run for claude-code (default: PATH, then the Claude desktop app's bundled CLI).",
    )
    p_imcp.add_argument(
        "--tool-set",
        choices=("workers", "full", "compute"),
        help="Keep an existing Claude tool set by default. New entries use workers. compute pins the env_* and "
        "compute_* tools only, for compute without a Dot worker.",
    )
    p_imcp.add_argument("--default-effort", help="Default reasoning effort for workers started with worker_spawn.")
    p_imcp.add_argument("--default-model", help="Default Dot worker model for worker_spawn.")
    p_imcp.add_argument(
        "--required",
        action=argparse.BooleanOptionalAction,
        help="Codex exec and remote use need required = true (default) to wait for MCP startup. "
        "Otherwise: startup still pending; omitted from this turn.",
    )
    p_imcp.add_argument("--all-profiles", action="store_true")
    p_imcp.add_argument("--uninstall", action="store_true")
    p_imcp.add_argument("--dry-run", action="store_true")

    setup = _add(
        "setup-profile",
        "Update one profile's MCP entry, skills and instructions. Configure the model provider only "
        "when the profile uses the Dot gateway. Check cloud configurations in the background when due. "
        "If a fork has no source thread, use env start --draft.",
    )
    setup.add_argument(
        "--tool-set",
        choices=("workers", "full"),
        default="workers",
        help="Default for profiles without a tool-set pin.",
    )
    setup.add_argument("--port", type=int, help="Managed gateway port for a dots profile.")
    setup.add_argument("--default-effort", default="xhigh")
    setup.add_argument("--no-max-models", action="store_true")
    setup.add_argument("--dry-run", action="store_true")
    for installer in (post, setup):
        installer.add_argument(
            "--no-agents-md",
            action="store_true",
            help="Remove or omit the managed AGENTS.md block and remember this preference.",
        )
    setup.add_argument("--background", action="store_true", help=argparse.SUPPRESS)

    p_iprov = _add("install-provider", "Wire [model_providers.dot_bridge] into Codex config.toml.")
    p_iprov.add_argument("--provider-id", default=DEFAULT_MODEL_PROVIDER_ID, help="Custom model_providers table id.")
    p_iprov.add_argument(
        "--provider-name", help=f"Display name in Codex. New providers default to {DEFAULT_MODEL_PROVIDER_NAME}."
    )
    p_iprov.add_argument("--port", type=int, default=DEFAULT_BIND_PORT, help="Local gateway port (default 18426).")
    p_iprov.add_argument("--provider-base-url", help="Override provider base_url (default http://127.0.0.1:PORT/v1).")
    p_iprov.add_argument(
        "--local-catalog",
        action="store_true",
        default=None,
        help="Insist on the managed model_catalog_json (the default whenever the provider is the default).",
    )
    p_iprov.add_argument(
        "--no-local-catalog",
        dest="local_catalog",
        action="store_false",
        help="Skip writing the bridge's model catalog and preserve any existing model_catalog_json setting.",
    )
    p_iprov.add_argument(
        "--usage-url", help="Override usage_url (own-token mode adds BASE_URL/codex/usage automatically)."
    )
    p_iprov.add_argument("--no-usage-url", action="store_true", help="Do not add usage_url in own-token mode.")
    p_iprov.add_argument("--catalog-url", help="Override model_catalog_url (default BASE_URL/codex/models).")
    p_iprov.add_argument(
        "--env-key",
        metavar="NAME",
        help="Let the client read the gateway bearer token from the environment variable NAME, for example for "
        "dot_bridge serve. The local provider uses dot_bridge gateway token by default.",
    )
    p_iprov.add_argument(
        "--bearer-token",
        help="Write experimental_bearer_token directly to config.toml instead of env_key (local testing only).",
    )
    p_iprov.add_argument(
        "--requires-openai-auth",
        action="store_true",
        help="Set requires_openai_auth = true on the custom provider.",
    )
    p_iprov.add_argument(
        "--expose-hidden-models",
        action="store_true",
        help="Use the query-free /codex/models/all catalog path.",
    )
    p_iprov.add_argument(
        "--set-default",
        action="store_true",
        help="Also set top-level model_provider to this provider id.",
    )
    p_iprov.add_argument("--all-profiles", action="store_true")
    p_iprov.add_argument("--uninstall", action="store_true")
    p_iprov.add_argument("--dry-run", action="store_true")

    use_help = argparse.ArgumentParser(add_help=False)
    use_help.add_argument(
        "-h", "--help", action=UseHelp, default=argparse.SUPPRESS, help="show this help message and exit"
    )
    p_use = sub.add_parser(
        "use",
        parents=[use_help, sub_globals],
        add_help=False,
        help="Choose a model provider. dots uses the profile gateway (Dot credits by default). codex uses "
        "the client's own provider. claude configures Claude Code for Dot credits. status shows the "
        "choice. Restart the client to apply. Claude Code displays list prices. Use dot_bridge usage "
        "--source bridge --wire messages --by session for bridge estimates.",
    )
    from . import claude

    claude.add_arguments(_add("claude", "Run Claude Code on Dot credits. Pass client arguments after --."), p_use)
    p_use.add_argument("backend", choices=("dots", "codex", "status", "claude"))
    p_use.add_argument(
        "--signed-in",
        action="store_true",
        help="dots: keep ChatGPT Desktop signed in. Usage passthrough is experimental and off by default.",
    )
    p_use.add_argument("--port", type=int, help="dots: gateway port (default: the provider's port, else 18426).")
    p_use.add_argument("--dry-run", action="store_true")
    p_use.add_argument("--no-max-models", action="store_true", default=None)
    from .install_mcp import DEFAULT_KEEP_BACKUPS

    for branch in (post, p_imcp, setup, p_iprov, p_use, listing, prune):
        branch.add_argument(
            "--keep-backups",
            type=int,
            metavar="N",
            default=DEFAULT_KEEP_BACKUPS,
            help="Keep the oldest and N newest verified backups per target. Zero keeps all.",
        )

    p_acc = _add(
        "acceptance",
        "Test the clients: ChatGPT Desktop's bundled codex app-server, codex exec, a stdio MCP "
        "client and an OpenAI-compatible request. Pass/fail JSON per check; --live spends a few Dot-credit turns.",
    )
    p_acc.add_argument(
        "--clients",
        default="desktop,codex-cli,mcp,openai",
        help="Comma list of desktop, codex-cli, mcp, openai (default all).",
    )
    p_acc.add_argument("--live", action="store_true", help="Also run real turns (Dot credits, a few small turns).")
    p_acc.add_argument("--model", help="Model for live turns (default: config.toml model).")
    p_acc.add_argument(
        "--effort",
        help="Override live effort. MCP uses the server default, other clients use model_reasoning_effort or low.",
    )
    p_acc.add_argument("--port", type=int, help="Gateway port (default: the provider's base_url).")
    p_acc.add_argument("--codex-bin", help="codex binary for the desktop and codex-cli clients (default: the app's).")
    p_acc.add_argument("--timeout", type=float, default=240.0, help="Seconds per live turn (default 240).")

    skill = _add("install-skill", "Install client skills and managed instructions for one host.")
    skill.add_argument(
        "--target",
        choices=("codex", "claude-code", "agents"),
        required=True,
        help="Install for Codex CLI, Claude Code or the shared ~/.agents/skills folder (agents).",
    )
    skill.add_argument("--claude-config-dir", type=Path)
    skill.add_argument("--dry-run", action="store_true")
    skill.add_argument(
        "--detach-link", action="store_true", help="Back up a shared skill link and install a local copy."
    )
    skill.add_argument("--uninstall", action="store_true")
    skill.add_argument(
        "--force",
        action="store_true",
        help="Back up and replace (or with --uninstall remove) a differing copy; refresh a shared link target.",
    )

    p_inst = _add("install", "Install launcher shims into ~/bin without editing PATH.")
    p_inst.add_argument("--dest", help="Destination directory (default: ~/bin).")
    p_inst.add_argument("--dry-run", action="store_true")
    p_inst.add_argument("--setup-plan", type=json.loads, help=argparse.SUPPRESS)

    from .gateway import add_gateway_arguments

    gateway = _add(
        "gateway", "Start, stop, configure and inspect this profile's profile gateway on its fixed loopback port."
    )
    gateway.epilog = "With --account, --max 0 closes new Dot admissions. Use gateway share pause to stop returning conversations on both credit types."
    add_gateway_arguments(gateway)

    from .profiles import POOL_CONSENT

    pools = _add(
        "pool",
        "Create, list and remove profile pools: consented sets of profiles one gateway may use to create Dot workers.",
    )
    pool_actions = pools.add_subparsers(dest="pool_action", required=True)
    pool_actions.add_parser("list", parents=[sub_globals], help="List saved gateway pools and the selected pool.")
    remove = pool_actions.add_parser("remove", parents=[sub_globals], help="Remove a saved gateway pool.")
    remove.add_argument("name")
    create = pool_actions.add_parser("create", parents=[sub_globals], description=POOL_CONSENT, allow_abbrev=False)
    create.add_argument("name")
    create.add_argument("--members", required=True, help="Comma-separated cg_profile names or aliases.")
    create.add_argument("--same-workspace", action="store_true", help="Require distinct users of one workspace.")
    create.add_argument("--share-history", action="store_true", help=POOL_CONSENT)

    p_mcp = _add("mcp", "Run the stdio MCP server.")
    p_mcp.add_argument("--profiles", metavar="NAME,...", help="Serve the listed profiles together over local stdio.")
    p_mcp.add_argument(
        "--tool-set",
        choices=("workers", "full", "compute"),
        default="workers",
        help="workers (worker_* and bridge_capabilities, default), full (workers plus dot_*, env_* and compute_*) or "
        "compute (env_* and "
        "compute_* only, for compute without a Dot worker).",
    )
    p_mcp.add_argument("--default-effort", help="Worker effort when omitted (DOT_BRIDGE_DEFAULT_EFFORT, then catalog).")
    p_mcp.add_argument(
        "--default-model", help="Dot worker model when omitted (DOT_BRIDGE_DEFAULT_MODEL, then built-in)."
    )
    p_mcp.add_argument(
        "--fork-seed",
        choices=("auto", "room", "prewarm", "off"),
        help="Missing source policy (DOT_BRIDGE_FORK_SEED, default auto: prewarm then room).",
    )
    from .agent_spec import DEFAULT_WAIT_S, WAIT_CAP_LIMIT_S

    p_mcp.add_argument(
        "--max-wait-seconds",
        type=int,
        default=DEFAULT_WAIT_S,
        help=f"Bridge limit for worker_wait: accept 1 to {WAIT_CAP_LIMIT_S} seconds, cap each wait at "
        f"{DEFAULT_WAIT_S}.",
    )
    p_mcp.add_argument(
        "--max-result-chars",
        type=int,
        default=6000,
        help=f"Characters of one worker_result page, 1 to {MAX_RESULT_CHARS} (default: 6000).",
    )
    p_mcp.add_argument(
        "--allow-workspace-write",
        action="store_true",
        help="Allow Codex workers to write in the absolute workspace_root from the request "
        "or DOT_BRIDGE_WORKSPACE_ROOT.",
    )
    p_mcp.add_argument(
        "--allow-codex-credits",
        action="store_true",
        help="Allow tools to spend Codex credits (worker_spawn backend=codex, dot_delegate mode=subagent, project "
        "plane=subagent). Without it every tool uses Dot credits only.",
    )
    p_mcp.add_argument(
        "--allowed-file-root", help="Root directory permitted for dot_upload_file/dot_download_file (default: CWD)."
    )
    p_mcp.add_argument(
        "--result-root",
        help="Root for agent files when the client has no MCP roots capability (default: current directory). "
        "Output paths must be relative. Links and '..' are refused.",
    )
    p_mcp.add_argument("--disable-file-tools", action="store_true", help="Disable file upload/download MCP tools.")
    p_mcp.add_argument(
        "--disable-destructive-tools", action="store_true", help="Disable destructive MCP mutation tools."
    )
    p_mcp.add_argument(
        "--allow-danger-sandbox", action="store_true", help="Allow dangerous sandbox policies on aeon_child."
    )

    p_acp = _add("acp", "Run the ACP stdio adapter.")
    p_acp.add_argument(
        "--mode",
        choices=["room", "subagent"],
        default="room",
        help="room: the Dot room, Dot credits (default). subagent: Codex credits, needs --allow-codex-credits.",
    )
    p_acp.add_argument("--allow-codex-credits", action="store_true", help=CODEX_CREDITS_HELP)
    p_acp.add_argument("--dot")
    p_acp.add_argument("--model")
    p_acp.add_argument("--effort")
    p_acp.add_argument(
        "--context-window",
        help="Context window in tokens, or 'default'. Bridge limit: 32000 through the largest "
        "catalog or configured maximum (872000 if neither is set), subject to the selected model's limit. "
        "Room turns validate this value but omit it from the request.",
    )

    p_serve = _add(
        "serve",
        "Run a gateway in the foreground: a model API at /v1 (Responses, Chat Completions, Anthropic "
        "Messages) and an MCP endpoint at /mcp. Spends the credits of its turn route (Dot credits by "
        "default). Stop it with Ctrl-C or Ctrl-Break. Idle workers stay for the next server of this profile.",
    )
    for alias_parser, help_text in (
        (p_use, "Pin the catalog-backed family preset in client settings for use claude."),
        (
            p_serve,
            "Use the family preset for Messages, Responses and Chat Completions. Messages has built-in family aliases by default.",
        ),
    ):
        alias_parser.add_argument("--claude-aliases", choices=["recommended"], help=help_text)
    p_serve.add_argument(
        "--log-model-name",
        action="append",
        default=[],
        help="Allow this exact diagnostic label in access logs. Other unknown models retain only a SHA-256 prefix.",
    )
    from .gateway import (
        DEFAULT_LIMIT_WAIT,
        add_confirm_wait_argument,
        add_idle_refresh_argument,
        add_limit_wait_argument,
        add_older_release_argument,
        add_pool_fallback,
    )

    add_pool_fallback(p_serve)
    add_idle_refresh_argument(p_serve)
    add_confirm_wait_argument(p_serve, managed=False)
    credit_order.add_arguments(p_serve)
    add_limit_wait_argument(p_serve, default=DEFAULT_LIMIT_WAIT)
    add_older_release_argument(p_serve)
    p_serve.add_argument(
        "--pool-slots",
        type=int,
        help="Concurrent requests per pool member and credit type (default 8, or the places you open with gateway share).",
    )
    pool_source = p_serve.add_mutually_exclusive_group()
    pool_source.add_argument("--dot-pool", help="Profile pool this gateway may use to create Dot workers.")
    pool_source.add_argument(
        "--pool-profiles",
        metavar="A,B",
        help="Serve these profiles with --share-history and one unbound bearer. For separate client bearers use --dot-pool NAME.",
    )
    p_serve.add_argument(
        "--share-history",
        action="store_true",
        help="Allow portable conversation history to follow a request across the named pool profiles.",
    )
    p_serve.add_argument(
        "--codex-model",
        action="append",
        default=[],
        metavar="MODEL",
        help="In a pool: this model spends Codex credits of the members. Needs --allow-codex-credits. It stays closed "
        "until gateway share set --codex --max N. Use --dot-model-member to assign Dot credits on specific members.",
    )
    p_serve.add_argument(
        "--codex-accounts",
        metavar="DIGESTS",
        help="Pool accounts whose Codex credits were allowed, or none. The managed gateway passes this. Without it, "
        "--allow-codex-credits holds for every member, also for one that joins later.",
    )
    p_serve.add_argument(
        "--dot-model-member",
        action="append",
        metavar="MODEL=PROFILE",
        default=[],
        help="For a --codex-model, allow this member to serve the same model on Dot credits. Other members use Codex credits.",
    )
    p_serve.add_argument(
        "--hedge-first-output",
        type=float,
        help="Reserve a spare after N silent seconds. Submit only after a confirmed terminal overload.",
    )
    p_serve.add_argument(
        "--echo-fixture",
        choices=["text", "tool", "media", "summary", "error", "rate-limit", "unavailable"],
        help="Fixed offline response for --force-plane echo.",
    )
    p_serve.add_argument("--host", default=DEFAULT_BIND_HOST)
    p_serve.add_argument("--port", type=int, default=DEFAULT_BIND_PORT)
    p_serve.add_argument(
        "--token-file",
        action="append",
        default=[],
        help="File containing newline-separated bearer tokens or sha256:HEX. For client limits, repeat this option with one unbound bearer per file. The filename stem is the client name.",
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
    p_serve.add_argument(
        "--rate-limit-per-minute",
        "--rate-limit",
        dest="rate_limit",
        type=int,
        default=600,
        help="Max requests per minute per principal (--rate-limit is the old spelling).",
    )
    p_serve.add_argument(
        "--default-plane",
        choices=["worker", "room", "subagent"],
        default="worker",
        help="Plane for requests without a dot: slug or x-dot-bridge-plane header (default worker, Dot credits; "
        "subagent spends Codex credits and needs --allow-codex-credits).",
    )
    p_serve.add_argument(
        "--force-plane",
        choices=["worker", "room", "subagent", "echo"],
        help="Order: cloud alias, x-dot-bridge-plane, forced plane, dot: slug, default. "
        "Clients can select the persistent room. Subagent needs --allow-codex-credits.",
    )
    p_serve.add_argument(
        "--allow-codex-credits",
        action="store_true",
        help="Allow the subagent plane (Codex credits): as --default-plane/--force-plane, in the "
        "x-dot-bridge-plane header, in explicit credit orders, with --codex-fallback-model and in /mcp tools. "
        "Off by default.",
    )
    p_serve.add_argument(
        "--dots-only",
        action="store_true",
        help="Same as --force-plane room. A cloud alias or request header takes priority.",
    )
    p_serve.add_argument(
        "--fallback-plane",
        # subagent stays a choice so its refusal can explain the ruling instead of argparse's "invalid choice".
        choices=["none", "room", "subagent"],
        default="none",
        help="Plane tried when the chosen one refuses admission (quota, no worker): none (default, fail closed) "
        "or room (Dot credits). Use --credits to order payers. Plane fallback is reported in "
        "the x-dot-bridge-route and x-dot-bridge-fallback-from headers.",
    )
    p_serve.add_argument("--default-model", help="Model for requests that name none.")
    p_serve.add_argument("--default-effort", help="Reasoning effort for requests that name none.")
    p_serve.add_argument(
        "--mcp-tool-set",
        choices=("workers", "full", "legacy", "compute"),
        default="workers",
        help="Tools on /mcp: workers (worker_* and bridge_capabilities, default: safe for remote clients), full "
        "(workers plus dot_* "
        "tools that act on this PC and the Dot account), legacy, or compute (env_* and compute_* only).",
    )
    p_serve.add_argument(
        "--mcp-result-root",
        help="Folder on THIS host for path inputs and result writes over /mcp. Without it, send files as "
        "{path, content} objects and use extract_files for client-side writes. save_to requires a root.",
    )
    p_serve.add_argument(
        "--default-context-window",
        type=cli_window,
        help="Default and advertised window. Use a token count of at least 32000 or default for the standard window.",
    )
    p_serve.add_argument(
        "--standard-context-window",
        action="store_true",
        help="Advertise each model's standard catalog window instead of its max (room plane only).",
    )
    p_serve.add_argument(
        "--worker-strategy",
        action="append",
        choices=("prewarm_orbit", "fork", "fork_full", "direct_source", "worker_tool_create"),
        help=worker_strategy_help,
    )
    p_serve.add_argument(
        "--worker-max",
        type=int,
        help="Worker turns running at once per profile; turns paused on client tools and warm spares are not "
        f"counted, and live workers stay under twice this (default {DEFAULT_WORKER_MAX}, and more for more places).",
    )
    p_serve.add_argument(
        "--worker-turn-timeout",
        type=float,
        default=WORKER_TURN_TIMEOUT_S,
        help="Seconds of server time one worker turn may use; time waiting on client tools is not counted "
        f"(default {int(WORKER_TURN_TIMEOUT_S)}).",
    )
    p_serve.add_argument(
        "--tool-deadline",
        type=float,
        default=WORKER_TOOL_DEADLINE_S,
        help=f"Seconds a paused worker turn waits for one client tool result (default {int(WORKER_TOOL_DEADLINE_S)}).",
    )
    p_serve.add_argument(
        "--transcript-window-share",
        type=float,
        default=DEFAULT_TRANSCRIPT_WINDOW_SHARE,
        help="Share of the worker's token window a rebuilt conversation transcript may fill "
        f"(0.05..0.9, default {DEFAULT_TRANSCRIPT_WINDOW_SHARE}).",
    )
    p_serve.add_argument(
        "--worker-environment",
        choices=("none", "managed", "pc_readonly"),
        default="none",
        help="none: client tools only. managed: Dot worker tools in its own container, client tools off. "
        "Bridge limit: one container fork per workspace member for the bridge host's OS user. The profile gate also "
        "applies. pc_readonly: read-only access through the ChatGPT Desktop exec relay outside the "
        "exec recorder. Set the root with --worker-pc-root or DOT_BRIDGE_PC_ROOT. "
        "The Dot cloud computer cannot host workers.",
    )
    p_serve.add_argument(
        "--worker-pc-root",
        default=bridge_env.get("DOT_BRIDGE_PC_ROOT") or None,
        help="pc_readonly only (required there): the one project folder a remote worker may read on this PC. "
        "Never the home folder, a drive root, or a folder holding CODEX_HOME or ~/.ssh "
        "(default: DOT_BRIDGE_PC_ROOT).",
    )
    p_serve.add_argument(
        "--allow-environment-header",
        action="store_true",
        help="Honour x-dot-bridge-environment: managed per request. The value none needs no permission.",
    )
    p_serve.add_argument(
        "--environment-allow-writes",
        action="store_true",
        help="Managed containers: make /workspace writable on every turn (default read-only).",
    )
    p_serve.add_argument(
        "--environment-network",
        action="store_true",
        help="Set network access for the turn sandbox. The proxy can work with this flag off. "
        "For isolation use MCP worker_spawn with environment=managed and network=false.",
    )
    p_serve.add_argument("--no-max-models", action="store_true", help="Hide -max picker entries.")
    p_serve.add_argument(
        "--usage-passthrough",
        action="store_true",
        help="Relay signed-in /backend-api/* requests and patch the usage response.",
    )
    p_serve.add_argument(
        "--desktop-upstream",
        default="https://chatgpt.com/backend-api",
        help="Base URL for signed-in requests to backend-api.",
    )
    p_serve.add_argument(
        "--expose-cloud-models",
        action="store_true",
        help="Add `<slug>-cloud` entries to /v1/codex/models: the same model in a managed container.",
    )
    p_serve.add_argument(
        "--no-reasoning-summaries",
        action="store_true",
        help="Drop worker reasoning summaries instead of streaming them as reasoning items.",
    )
    p_serve.add_argument("--dot", help="Default Dot when using room plane.")
    p_serve.add_argument(
        "--max-body-mib",
        "--max-body-mb",
        dest="max_body_mib",
        type=int,
        default=64,
        help="Max HTTP JSON request body size in MiB (1..256, default 64; --max-body-mb is deprecated).",
    )
    p_serve.add_argument(
        "--expose-hidden-models",
        action="store_true",
        help="Mark hidden models visible in GET /v1/codex/models.",
    )
    p_serve.add_argument(
        "--log-requests",
        action="store_true",
        help="Emit zero-PII JSONL request and turn logs to stderr.",
    )
    p_serve.add_argument(
        "--log-file",
        "--access-log-file",
        help="Append zero-PII JSONL logs here (default: CODEX_HOME/.dot_bridge/gateway-access.jsonl).",
    )

    p_exec = _add("exec", "Exec recorder: record, proxy, wrap and control Codex CLI exec-server threads.")
    esub = p_exec.add_subparsers(dest="exec_command", required=True)

    p_ewrap = esub.add_parser(
        "wrap",
        help="Run as CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH wrapper around stock codex exec-server.",
        parents=[sub_globals],
    )
    p_ewrap.add_argument("--codex-bin", help="Explicit path to real codex binary.")
    p_ewrap.add_argument("--log-dir", help="Override daily JSONL log directory.")
    p_ewrap.add_argument(
        "--read-only-fs",
        action="store_true",
        help="Advisory: block mutating fs/* exec-server RPCs (shell commands can still write).",
    )
    p_ewrap.add_argument(
        "--read-only-mode",
        choices=("strict", "advisory"),
        default="strict",
        help="Unclassified methods under --read-only-fs: strict denies, advisory logs and allows.",
    )
    p_ewrap.add_argument(
        "--deny-cmd-regex", action="append", default=[], help="Regex blocking matching process/start commands."
    )
    p_ewrap.add_argument(
        "--print-wiring", action="store_true", help="Print stock codex exec-server wiring commands and exit."
    )
    p_ewrap.add_argument("exec_args", nargs=argparse.REMAINDER, help="Arguments passed from ChatGPT Desktop.")

    p_eproxy = esub.add_parser(
        "proxy", help="Run standalone loopback WebSocket recording & guardrail proxy.", parents=[sub_globals]
    )
    p_eproxy.add_argument(
        "--listen", default="127.0.0.1:18427", help="Loopback bind HOST:PORT (default 127.0.0.1:18427)."
    )
    p_eproxy.add_argument("--upstream", default="ws://127.0.0.1:18428", help="Upstream loopback exec-server ws:// URL.")
    p_eproxy.add_argument("--log-dir", help="Override daily JSONL log directory.")
    p_eproxy.add_argument(
        "--read-only-fs",
        action="store_true",
        help="Advisory: block mutating fs/* exec-server RPCs (shell commands can still write).",
    )
    p_eproxy.add_argument(
        "--read-only-mode",
        choices=("strict", "advisory"),
        default="strict",
        help="Unclassified methods under --read-only-fs: strict denies, advisory logs and allows.",
    )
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

    p_eagents = esub.add_parser("agents", help="Summarize the recorded threads.", parents=[sub_globals])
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
    p_ekill.add_argument("--log-dir", help="Exec log directory whose running proxy is asked to terminate first.")

    p_erec = _add("exec-recorder", "Alias for `dot_bridge exec proxy` (loopback exec-server recorder & guardrails).")
    p_erec.add_argument("--listen", default="127.0.0.1:18427", help="Loopback bind HOST:PORT.")
    p_erec.add_argument("--upstream", default="ws://127.0.0.1:18428", help="Upstream loopback exec-server ws:// URL.")
    p_erec.add_argument("--log-dir", help="Override daily JSONL log directory.")
    p_erec.add_argument(
        "--read-only-fs",
        action="store_true",
        help="Advisory: block mutating fs/* exec-server RPCs (shell commands can still write).",
    )
    p_erec.add_argument(
        "--read-only-mode",
        choices=("strict", "advisory"),
        default="strict",
        help="Unclassified methods under --read-only-fs: strict denies, advisory logs and allows.",
    )
    p_erec.add_argument(
        "--deny-cmd-regex", action="append", default=[], help="Regex blocking matching process/start commands."
    )
    p_erec.add_argument(
        "--print-wiring", action="store_true", help="Print stock codex exec-server wiring commands and exit."
    )

    return parser


@contextmanager
def _defer_json(enabled):
    """Publish a single response only after the pool and both clients have closed."""
    if not enabled:
        yield None
        return
    after_flush = []
    with redirect_stdout(StringIO()) as output:
        yield after_flush.append
    sys.stdout.write(output.getvalue())
    sys.stdout.flush()
    for callback in after_flush:
        callback()


def _emit(payload: Any, *, as_json: bool, ascii_only: bool = False) -> None:
    if as_json or not isinstance(payload, str):
        # POSIX filenames may contain surrogate-escaped bytes. Keep them round-trippable in JSON.
        payload = (
            json.dumps(payload, ensure_ascii=ascii_only, indent=2).encode("utf-8", "backslashreplace").decode("utf-8")
        )
    sys.stdout.write(payload + "\n")
    sys.stdout.flush()


def _emit_listing(report, *, as_json):
    """A table for a person at a terminal. A program that reads the output gets the JSON as before."""
    if as_json or not sys.stdout.isatty():
        _emit(report, as_json=True)
        return
    from .machine_rules import printable

    if "profiles" in report:
        header = ("PROFILE", "CODEX HOME", "EMAIL", "ALIASES")
        rows = [
            (p["name"], p["codex_home"], p.get("email") or "-", ", ".join(p["aliases"]) or "-")
            for p in report["profiles"]
        ]
    elif "machines" in report:
        header = ("MACHINE", "TUNNEL", "DETAIL")
        rows = [
            (m["name"], m["tunnel"]["state"], m.get("problem") or m.get("lease") or m.get("host") or "-")
            for m in report["machines"]
        ]
    else:
        header = ("WORKER", "STATUS", "DETAIL")
        rows = [(a["name"], a["status"], a.get("error") or a.get("last_activity") or "-") for a in report["agents"]]
    cells = [header, *(tuple(map(printable, row)) for row in rows)]
    widths = [max(map(len, column)) for column in zip(*cells, strict=True)]
    for row in cells:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths, strict=True)).rstrip())
    if not rows:
        print("(none)")


def _profile_quotas(pctx, args):
    from .analytics import codex_text
    from .gateway_share import Shares

    shares = Shares(pctx.codex_home)
    profiles = {p.name: p.codex_home for p in pctx.discovered}
    profiles[pctx.name] = pctx.codex_home
    rows = []
    for name, home in profiles.items():
        next_command = None
        auth = AuthManager(home, allow_direct_refresh=args.allow_direct_refresh)
        try:
            shares.require_usage_read(name)
            with (
                DotsBackendClient(auth, base_url=args.base_url) as backend,
                AsbClient(auth, asb_url=args.asb_url) as asb,
            ):
                require_sign_in(backend, home)
                report = QuotaInspector(backend, asb, AnalyticsLedger(home)).snapshot(
                    include_history=args.history, include_breakdown=args.breakdown, include_flags=args.flags
                )
        except (BridgeError, OSError) as exc:
            if isinstance(exc, SignInMissing):
                next_command = exc.next_command
            report = {"dot": dot_limits.snapshot(home), "codex_error": getattr(exc, "code", "unavailable")}
        usage = report["dot"]["worker_usage"]
        usage["new_warnings"] = dot_limits.new_warnings(home, usage, "quota")
        if report.get("codex_error") == "auth_error":
            from .post_install import partial_sign_in

            partial_sign_in(name, home, report, as_json=args.as_json, command=next_command)
        from .managed_usage import quota as managed_quota

        report["managed_compute"] = managed_quota(home)
        rows.append({"profile": name, **report})
        if not args.as_json:
            dot = report["dot"]
            worker, usage = dot["planes"]["worker"], dot["worker_usage"]
            state = worker.get("availability") or {"refused": "used up", "served": "open"}.get(
                worker["state"], worker["state"]
            )
            when = worker.get("reset_at") or worker.get("retry_after")
            print(
                f"{name}  Dot {state}"
                + (f"  {'reset' if worker.get('reset_at') else 'recheck'} {when}" if when else "")
            )
            print(_worker_estimate_text(usage))
            print("  " + _policy_refusal_text(dot["policy_refusals"]))
            print("  Codex " + (codex_text(report["codex"]) if "codex" in report else report["codex_error"]))
    if args.as_json:
        _emit({"profiles": rows}, as_json=True)
    return 0


def _worker_estimate_text(usage):
    level = usage["estimated_percent"]
    percent = "unknown" if level is None else f"{level:g}%"
    estimated = usage.get("estimated_tokens", 0)
    tokens = f"{usage['tokens'] - estimated:,} observed"
    if estimated:
        tokens += f" + {estimated:,} estimated"
    warnings = "".join(f"  WARNING ({n}%)" for n in usage.get("new_warnings", []))
    return (
        f"  Dot worker window estimate {usage['since'] or 'unknown'} to {usage['estimated_end_at'] or 'unknown'}. "
        f"{tokens} tokens of about {usage['estimated_limit_tokens']:,} ({usage['limit_basis']}), "
        f"{usage['requests']} requests, {usage['unmeasured']} unmeasured. Estimated level {percent}{warnings}. "
        f"{dot_limits.pace_text(usage)}"
    )


def _policy_refusal_text(summary):
    count = summary["count"]
    last = f", last at {summary['last_at']}" if summary["last_at"] else ""
    return f"Refused by policy {count} {'time' if count == 1 else 'times'} in the last 7 days{last}."


def _emit_quota_report(report, as_json, *, summary_only=False):
    from .analytics import codex_text

    if not as_json:
        if managed := report.get("managed_compute"):
            if "total_s" in managed:
                print(f"Recorded managed lease hours: {managed['total_s'] / 3600:.3f}. Service allowance unknown.")
            if refusal := managed.get("last_refusal"):
                print(
                    f"Last managed refusal at {refusal['ts']}: {refusal['error_code']}. Retry delay then: {refusal['retry_after_s']} s."
                )
        cached = report.get("codex_quota", {})
        when = f" (cached {cached['fetched_at']})" if cached.get("cached") else ""
        print(f"Codex quota{when}  {codex_text(report['codex'])}")
        dot = report.get("dot") or report.get("dot_quota") or {}
        if summary := dot.get("policy_refusals"):
            print(_policy_refusal_text(summary))
        if workspace := dot.get("workspace"):
            print(workspace["message"])
        worker = dot.get("planes", {}).get("worker", {})
        if worker.get("availability"):
            print(f"Dot worker {worker['availability']} after its named reset at {worker['reset_at']}.")
        if worker.get("probe_due"):
            print(f"Dot worker probe due. Run {worker['probe_command']} for this profile.")
    if not summary_only:
        _emit(report, as_json=as_json)


def _codex_credit_status(home: Path, hosts: dict[str, Any], policies=None) -> str:
    """Summarize installed and saved policies without granting permission to this invocation."""
    from .desktop import gateway_policies

    where = [f"mcp:{name}" for name, row in hosts.items() if isinstance(row, dict) and row.get("allow_codex_credits")]
    policies = policies or gateway_policies(home)
    if policies["active"] == "codex_enabled" or policies["saved"] == "codex_enabled":
        where.append("gateway")
    if "unknown" in policies.values():
        return "unknown"
    return describe_codex_credits(bool(where), ",".join(where))


def _requested_checks(args, checks, issues):
    results = {}

    def add(name, performed, ok, hint):
        results[name] = {"performed": performed, "ok": bool(performed and ok)}
        if not results[name]["ok"]:
            issues.append(hint)

    if args.live:
        plane = checks.get("worker_plane", {})
        add(
            "live",
            "live_ping" in checks,
            checks.get("live_ping", {}).get("ok"),
            "Live ping failed. Check sign-in and retry dot_bridge doctor --live.",
        )
        add(
            "worker_plane",
            bool(plane),
            type(plane.get("source_count")) is int
            and plane["source_count"] >= 0
            and not plane.get("error")
            and not plane.get("source_error")
            and not plane.get("scan", {}).get("degraded"),
            "Worker discovery failed or degraded. Check worker_plane and retry dot_bridge doctor --live.",
        )
    if args.probe_worker:
        probe = checks.get("worker_plane", {}).get("probe", {})
        add(
            "probe_worker",
            bool(probe),
            probe.get("ok") is True,
            "Worker probe lacks a pass. Check worker_plane before running dot_bridge doctor --live --probe-worker.",
        )
    if args.contract:
        add(
            "contract",
            "contract" in checks,
            checks.get("contract", {}).get("ok") is True,
            "Backend contract failed. Check contract.checks before running dot_bridge doctor --contract.",
        )
    if args.probe_mcp:
        probes = [h.get("reachable") for h in checks["hosts"].values() if h.get("configured") or h.get("command")]
        add(
            "probe_mcp",
            any(v is not None for v in probes),
            all(v is True for v in probes),
            "MCP probe lacks a pass. Check the pinned launcher and run dot_bridge doctor --probe-mcp."
            if probes
            else "This home has no MCP entry to probe. Run dot_bridge install-mcp first.",
        )
    if results:
        checks["requested_checks"] = results


def _run_doctor(args: argparse.Namespace, pctx: ProfileContext) -> dict[str, Any]:
    from .auth import doctor_snapshot
    from .runtime_env import codex_cli_version_info

    cli_info = codex_cli_version_info()
    binary = find_codex_binary() if cli_info["source"] == "env" else cli_info["path"]
    local = not args.live and not getattr(args, "contract", False)
    with doctor_snapshot(pctx.codex_home, binary) if local else nullcontext():
        return _doctor_report(args, pctx, cli_info, binary)


def _doctor_report(args, pctx, cli_info, binary):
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
    from .updater import old_base_advice

    if os.name == "posix":
        from .posix_install import staging_advice
        from .release_layout import install_root

        advisories.extend(staging_advice(install_root()))
    if advice := old_base_advice():
        advisories.append(advice)

    from .auth import load_refresh_report
    from .distribution import build_commit
    from .runtime_env import clock_skew_report, codex_desktop_version_info, version_advisories

    desktop_info = codex_desktop_version_info()

    def shown(data):
        return data if getattr(args, "show_ids", False) else hide_identity(data)

    checks: dict[str, Any] = {
        "version": __version__,
        **({"commit": commit} if (commit := build_commit()) else {}),
        "profile": {
            "name": pctx.name,
            "codex_home": str(pctx.codex_home),
            "source": pctx.source,
            "exists": pctx.codex_home.is_dir(),
            "allow_cross_profile": pctx.allow_cross_profile,
        },
        "runtime": {
            "http2_available": is_http2_available(),
            "codex_cli_version": cli_info["version"],
            "codex_cli": cli_info,
            "codex_desktop": desktop_info,
            "server_clock": clock_skew_report(),
            "codex_desktop_version": desktop_info["version"],
            "iana_timezone": resolve_iana_timezone(),
        },
        "discovered_profiles": shown([p.to_dict() for p in pctx.discovered]),
        "codex_binary": binary,
    }
    from .dot_limits import snapshot as dot_snapshot
    from .errors import FORBIDDEN_MESSAGES
    from .upstream import circuits, last_edge_block

    if desktop_info["source"] == "default":
        checks["runtime"]["info"] = [
            f"The worker plane sends ASB client version {desktop_info['version']}. "
            "The bridge uses this built-in version when it cannot detect ChatGPT Desktop."
        ]
    from .install_mcp import backup_report

    issues: list[str] = []
    try:
        checks["backups"] = {key: row["count"] for key, row in backup_report(pctx.codex_home)["targets"].items()}
    except (OSError, BridgeError):
        checks["backups"] = {"status": "unknown"}
        issues.append("Cannot verify backups. Run dot_bridge backups list.")
    from .managed_usage import quota as managed_quota

    checks["managed_compute"] = managed_quota(pctx.codex_home)
    checks["dot_quota"] = dot_snapshot(pctx.codex_home)
    checks["upstream_circuits"] = circuits(pctx.codex_home)
    checks["token_refresh_last"] = load_refresh_report(pctx.codex_home)
    from . import replay

    try:
        checks["replay"] = replay.status(pctx.codex_home, None)
        if checks["replay"]["pending"]:
            advisories.append("Provider requests remain pending. Run dot_bridge replay status to check their progress.")
    except (OSError, BridgeError, ValueError, TypeError):
        checks["replay"] = {"status": "unknown"}
        issues.append("Cannot inspect provider receipts. Run dot_bridge replay status.")
    if last_edge_block(pctx.codex_home):
        checks["upstream_last_failure"] = "edge_blocked"
        advisories.append(FORBIDDEN_MESSAGES["edge_blocked"])
    advisories.extend(version_advisories(cli_info, desktop_info))
    if not pctx.codex_home.is_dir():
        issues.append(f"CODEX_HOME does not exist: {pctx.codex_home}")
    wire.bind_home(pctx.codex_home)
    checks["wire"] = wire.reload().describe()
    if checks["wire"].get("error"):
        issues.append(f"wire.json refused, measured defaults in force: {checks['wire']['error']}")
    elif checks["wire"]["overrides"]:
        advisories.append("wire.json overrides active: " + ", ".join(checks["wire"]["overrides"]))

    try:
        creds = load_auth_file(pctx.codex_home)
        checks["auth"] = shown(creds.to_safe_dict())
        advisories.append(creds.last_refresh_advisory)
        if creds.claims.is_expired():
            from .post_install import sign_in_step

            step = sign_in_step(pctx.codex_home, binary)
            issues.append(f"access_token is expired. Run `{step.command}` or let refresh run.")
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
    provider_status: dict[str, Any] = {
        "configured": False,
        "default_provider": None,
    }
    prov_entry = None
    if config_toml.is_file() or config_toml.is_symlink():
        try:
            parsed = tomllib.loads(read_shared(SettingsFile(config_toml).target, encoding="utf-8-sig"))
            entry = (parsed.get("mcp_servers") or {}).get(MCP_SERVER_NAME)
            if isinstance(entry, dict):
                mcp_status["configured"] = True
                mcp_status.update(
                    inspect_server(entry, pctx.codex_home, probe=args.probe_mcp, profile_config=pctx.config_path)
                )
                if mcp_status.get("effort_error"):
                    issues.append(mcp_status["effort_error"])
                if mcp_status["reachable"] is False:
                    if not mcp_status["command_resolves"]:
                        reason = f"MCP launcher {mcp_status['command']} unavailable."
                    else:
                        reason = mcp_status.get("probe_skipped") or "The MCP launcher failed its protocol check."
                    issues.append(f"{reason} Run dot_bridge install-mcp.")
                mcp_status["has_codex_home_arg"] = "--codex-home" in (entry.get("args") or [])
                mcp_status["has_env_vars_codex_home"] = "CODEX_HOME" in (entry.get("env_vars") or [])
                if missing := mcp_status.get("missing_generated_env_vars"):
                    from .post_install import _shell_path

                    issues.append(
                        f"The MCP launcher requests unset variables ({', '.join(missing)}). "
                        f"Run dot_bridge --codex-home {_shell_path(pctx.codex_home)} post-install."
                    )
                mcp_status["tool_timeout_sec"] = entry.get("tool_timeout_sec")
            provider_status["default_provider"] = parsed.get("model_provider")
            prov_entry = (parsed.get("model_providers") or {}).get(DEFAULT_MODEL_PROVIDER_ID)
            if isinstance(prov_entry, dict):
                provider_status["configured"] = True
                from .install_mcp import public_url

                provider_status["base_url"] = public_url(prov_entry.get("base_url"))
                provider_status["model_catalog_url"] = public_url(prov_entry.get("model_catalog_url"))
                provider_status["wire_api"] = prov_entry.get("wire_api")
                provider_status["has_env_key"] = bool(prov_entry.get("env_key"))
                provider_status["has_bearer_token"] = bool(prov_entry.get("experimental_bearer_token"))
        except (OSError, ValidationError, tomllib.TOMLDecodeError) as exc:
            mcp_status["error"] = str(exc)
            issues.append(f"Invalid config.toml: {exc}")
    from .install_mcp import provider_name_advice

    if advice := provider_name_advice(pctx.codex_home, prov_entry):
        (issues if isinstance(prov_entry, dict) else advisories).append(advice)
    from .documentation import inspect_docs
    from .agents import spec_hash
    from .hosts import host_skill_advisories, inspect_hosts, skill_advisories, skill_repair, skill_status

    mcp_status["documents"] = inspect_docs(pctx.codex_home)
    checks["user_skills"] = inspect_docs(Path.home() / ".agents", "agents")
    checks["remote_documents"] = {"status": "unverified", "repair": "Repeat remote-mcp and check the receipt."}
    mcp_status.update(skill_status(pctx.codex_home / "skills" / "dot-bridge" / "SKILL.md"))
    mcp_status["skill_repair"] = skill_repair("codex", home=pctx.codex_home)
    hosts = inspect_hosts(
        pctx.codex_home,
        args.claude_config_dir,
        args.claude_desktop_dir,
        args.probe_mcp,
        all_claude_profiles=args.all_claude_profiles,
        profile_config=pctx.config_path,
    )
    for host, details in hosts.items():
        if details.get("reachable") is False:
            issues.append(f"{host} unavailable. Run {details['repair']}.")
    checks["hosts"] = {"codex": mcp_status, **hosts}
    for host, details in checks["hosts"].items():
        if details.get("different_install"):
            advisories.append(f"{host} MCP points to a different installation at {details['command']}.")
    foreign_skills = {
        Path(row["skill_path"]).parents[2].resolve()
        for row in checks["hosts"].values()
        if row.get("different_install") and row.get("skill_path")
    }
    for host, details in checks["hosts"].items():
        if details.get("old_name") and not details.get("different_install"):
            what = f"The MCP entry of {host} still starts. It has the old name {details['old_name']}."
            advisories.append(f"{what} Run dot_bridge update to repair it.")
    advisories.extend(host_skill_advisories(pctx.codex_home, spec_hash(), skip=foreign_skills))
    advisories.extend(skill_advisories(checks["hosts"]))
    from .client_entries import advice, repair_known
    from .install_mcp import launcher_command

    homes = list(dict.fromkeys([pctx.codex_home, *(p.codex_home for p in pctx.discovered)]))
    checked = {str(config_toml), *(str(row.get("config_path")) for row in hosts.values())}
    checks["client_entries"] = {
        path: rows
        for path, found in repair_known(homes, launcher_command(), apply=False).items()
        # The checks above have already named these.
        if (rows := [r for r in found if r["name"] not in (None, MCP_SERVER_NAME) or path not in checked])
    }
    advisories.extend(advice(checks["client_entries"]))
    from . import gateway_lines

    checks["serve_gateways"] = gateway_lines.check(homes)
    advisories.extend(gateway_lines.advice(checks["serve_gateways"]))
    from .post_install import sign_in_step
    from .profiles import signed_out_pool_members

    with suppress(BridgeError, OSError):
        for name, home in signed_out_pool_members(pctx).items():
            advisories.append(
                f"Pool member {name} is signed out. Run `{sign_in_step(home, binary).command}` to bring it back."
            )
    checks["mcp_config"] = mcp_status
    checks["model_provider_config"] = provider_status
    from .claude import inspect_providers

    claude_provider = inspect_providers(pctx.codex_home, args.claude_config_dir, args.all_claude_profiles)
    checks["claude_provider"] = claude_provider
    if not claude_provider["ok"]:
        issues.append(claude_provider["error"])
    from .desktop import gateway_policies

    from .gateway_share import Shares, pause_report

    try:
        checks.update(pause_report(pctx.codex_home))
        advisories.extend(row["summary"] for row in checks.get("gateway_pauses", ()))
    except BridgeError as exc:
        issues.append(str(exc))
    from .gateway import pool_models

    with suppress(BridgeError, OSError):
        if any((models := pool_models(pctx.codex_home)).values()):
            checks["gateway_codex_models"] = models
    checks["gateway_credit_policy"] = gateway_policies(pctx.codex_home)
    checks["codex_credits"] = _codex_credit_status(pctx.codex_home, checks["hosts"], checks["gateway_credit_policy"])
    if "unknown" in checks["gateway_credit_policy"].values():
        issues.append("Unknown gateway credit policy. Run dot_bridge gateway status.")

    from .agents import require_quota
    from .quota_cache import load_preflight, reset_passed, store_preflight

    checks["instruction_canaries"] = {"mcp": "not run", "gateway": "not run"}
    if getattr(args, "network", False) or args.live:
        from .network_health import endpoints, sample

        network = sample(
            endpoints(args.base_url, args.asb_url, include_scheme=True),
            timeout=3 if getattr(args, "network", False) else 1.5,
        )
        checks["network"] = network
        (advisories if args.live else issues).extend(network["issues"])
        advisories.extend(network["advisories"])
    if args.live:
        try:
            Shares(pctx.codex_home).require_usage_read(pctx.name)
            auth = AuthManager(pctx.codex_home, allow_direct_refresh=args.allow_direct_refresh)
            with DotsBackendClient(auth, base_url=args.base_url) as backend:
                dots = backend.list_dots(use_cache=False)
                with AsbClient(auth, asb_url=args.asb_url) as asb:
                    preflight = QuotaInspector(backend, asb, AnalyticsLedger(pctx.codex_home)).preflight()
                    checks["codex_quota"] = dict(preflight, cached=False)
                    if preflight.get("source") != "none":
                        store_preflight(pctx.codex_home, preflight)
                    from .worker_plane import ORBIT_ORIGINATORS, WorkerPool, doctor_section, pool_options_from_env

                    try:
                        pool = WorkerPool(
                            pctx.codex_home,
                            backend,
                            asb,
                            source_originators=ORBIT_ORIGINATORS,
                            **pool_options_from_env(strategies=args.worker_strategy, spares=0),
                        )
                        try:
                            with dot_limits.request(force=getattr(args, "force", False)):
                                checks["worker_plane"], worker_advice = doctor_section(pool, probe=args.probe_worker)
                            advisories.extend(worker_advice)
                        finally:
                            pool.close()
                    except BridgeError as exc:
                        checks["worker_plane"] = {"error": exc.code}

                checks["live_ping"] = {
                    "ok": True,
                    "dot_count": len(dots),
                    "dots": [d.get("display_name") for d in dots],
                }
        except (BridgeError, OSError) as exc:
            from .errors import classify_upstream, redact_text

            failure = classify_upstream(exc, vars(args)) if isinstance(exc, BridgeError) else exc
            code = getattr(failure, "code", type(failure).__name__)
            checks.update(code=code, error=redact_text(str(failure)), **transport.failure(exc))
            checks["live_ping"] = {
                "ok": False,
                "error": getattr(exc, "code", code),
                "code": code,
                "message": checks["error"],
            }
            checks.setdefault("worker_plane", {"error": code})
            issues.append(f"Live upstream check failed ({code}). {checks['error']}")
        if "error" not in checks["worker_plane"]:
            from .acceptance import run_acceptance

            try:
                result = run_acceptance(
                    pctx.codex_home, clients="mcp,openai", live=True, effort="low", canary_only=True
                )
                checks["instruction_canaries"] = result["instruction_canaries"]
            except (BridgeError, OSError, ValueError) as exc:
                advisories.append(f"Instruction canaries could not finish ({type(exc).__name__}).")
            for route, status in checks["instruction_canaries"].items():
                if status == "fail":
                    client = "mcp" if route == "mcp" else "openai"
                    issues.append(f"{route} instruction canary failed. Check acceptance --live --clients {client}.")
                elif status == "not run":
                    advisories.append(f"{route} instruction canary did not run.")
    else:
        cached = load_preflight(pctx.codex_home)
        if cached is not None:
            checks["codex_quota"] = dict(cached["preflight"], cached=True, fetched_at=cached["fetched_at"])
    if getattr(args, "contract", False):
        from .contract import run_checks

        auth = AuthManager(pctx.codex_home, allow_direct_refresh=args.allow_direct_refresh)
        with DotsBackendClient(auth, base_url=args.base_url) as backend, AsbClient(auth, asb_url=args.asb_url) as asb:
            checks["contract"] = run_checks(SimpleNamespace(backend=backend, asb=asb), pctx.codex_home)

    from .analytics import add_workspace_history, codex_summary

    checks["codex"] = codex_summary(checks.get("codex_quota", {}))
    add_workspace_history(checks["codex"], pctx.codex_home)
    # Exhausted Codex credits are advice, never a failed check: Dots and rooms still operate.
    if "codex_quota" in checks:
        try:
            require_quota(checks["codex_quota"])
        except BridgeError as exc:
            reset = exc.details.get("reset_at")
            if checks["codex_quota"]["cached"]:
                when = f"Cached quota from {checks['codex_quota']['fetched_at']}: "
                if reset_passed(reset):
                    advisories.append(when + f"exhausted until {reset}, which has passed. Run doctor --live.")
                else:
                    advisories.append(when + str(exc))
            else:
                advisories.append(str(exc))
    # The Desktop's view: backend, the picker's catalog file, and whether Send is enabled.
    from .desktop import doctor_section as desktop_section

    checks["desktop"], desktop_issues, desktop_advice = desktop_section(
        pctx.codex_home, checks.get("codex_quota"), profile=pctx.name
    )
    issues.extend(desktop_issues)
    advisories.extend(desktop_advice)

    from .doctor import (
        approval_advisories,
        profile_permissions,
        source_discovery,
        ssh_path_advisory,
        unconfigured_gateway,
    )

    advisories.extend(approval_advisories(args.claude_config_dir, args.all_claude_profiles))
    checks["profile_permissions"] = profile_permissions(pctx.codex_home)
    advisories.extend(checks["profile_permissions"])
    if advice := ssh_path_advisory(pctx.codex_home):
        advisories.append(advice)

    try:
        stale = unconfigured_gateway(pctx)
        if stale:
            issues.append(stale)
    except (BridgeError, OSError, ValueError) as exc:
        issues.append(f"Could not verify the managed gateway: {exc}")
    from .drift import drift_details, read_drift

    if labels := drift_details(pctx.codex_home / ".dot_bridge" / "workers"):
        checks.setdefault("worker_plane", {})["drift_labels"] = labels

    if "drift" not in checks.get("worker_plane", {}):
        drift = read_drift(pctx.codex_home / ".dot_bridge" / "workers")
        if drift:
            checks.setdefault("worker_plane", {})["drift"] = drift
            advisories.append("ASB or room wire drift seen. See worker_plane.drift.")
    discovery = source_discovery(pctx.codex_home, checks.get("worker_plane"))
    checks["worker_source_discovery"] = discovery
    if discovery["state"] == "empty":
        advisories.append(discovery["next_step"])
    elif discovery["severity"] == "warning" and discovery["source"] == "cache":
        advisories.append(f"Dot worker source cache is {discovery['state']}. Run doctor --live to check discovery.")
    from .env_access import doctor_cleanup
    from .model_health import notices, overview
    from .tailnet_worker import TailnetConfig

    checks["worker_models"] = overview(pctx.codex_home)
    advisories.extend(notices(checks["worker_models"]))
    checks["tailnet"] = {"credential_kind": TailnetConfig(TailnetConfig.credential_path()).credential_kind()}

    checks["environments"] = doctor_cleanup(pctx.codex_home, args)
    advisories.extend(item["detail"] for item in checks["environments"].get("previous_reservations", ()))
    fork = checks["environments"].get("managed_slot", {})
    if fork.get("recovery") and fork["owner_liveness"] != "alive":
        issues.append(f"Managed fork owner status is {fork['owner_liveness']}. Run {fork['recovery']}.")
    elif checks["environments"].get("pending") is True:
        # The check itself failed. Without a sign-in that is one of the issues above, and nothing is known to be left.
        if (code := checks["environments"].get("error_code")) not in ("auth_error", "reauth_required"):
            issues.append(f"The check of leases and cloud machines failed ({code}). Run dot_bridge doctor again.")
    elif checks["environments"].get("pending"):
        issues.append(checks["environments"].get("recovery", "Environment cleanup pending. Retry dot_bridge env gc."))
    from .compute_autostart import hint, timer_health

    timer = checks["lease_timer"] = timer_health(pctx.codex_home)
    if timer.get("autostart") == "registered":
        from .user_scheduler import last_task_result
        from subprocess import TimeoutExpired

        try:
            result = last_task_result(pctx.codex_home)
        except (OSError, ValueError, TimeoutExpired):
            advisories.append("Could not read the lease timer task result. Check its history in Task Scheduler.")
        else:
            if result is not None:
                timer["last_task_result"] = result
                if result:
                    advisories.append(f"Lease timer task last result: {result}. Run {hint(pctx.codex_home, 'check')}")
    advisories.extend(item["detail"] for item in timer.get("service_drift", []))
    advisories.extend(timer.get("uptime_warnings", []))
    advisories.extend(timer.get("unfit", []))
    from .updater import old_kernels_line

    if text := old_kernels_line(pctx.codex_home):
        advisories.append(text)
    if count := timer.get("readable_tls"):
        advisories.append(
            f"The platform proxy can read TLS on {count} leased machine{'s' if count != 1 else ''}. "
            "Start a guest with dot_bridge compute up --via warp --no-fallback."
        )
    advisories.extend(timer.get("setting_warnings", []))
    if timer["leases"] and not timer["running"]:
        issues.append(
            f"The lease timer does not run, so nothing renews {timer['leases']} lease(s) or copies their outputs. "
            f"Start it: {hint(pctx.codex_home, 'check')}"
        )
    elif timer.get("held"):
        issues.append(timer["held"])
    from .analytics import start_failure_advisory
    from .diagnostic_state import gateway_log_path, log_path, reported_log_path

    if failure := start_failure_advisory(pctx.codex_home):
        checks["start_failures"] = failure
        advisories.append(
            f"Worker starts failed before admission during {failure['phase']} ({failure['count']} starts)."
        )
    from .ledger_sync import current as ledger_sync

    if warning := ledger_sync(pctx.codex_home):
        checks["ledger_sync"] = warning
        advisories.append(warning["message"])
    checks["log_file"] = str(reported_log_path(pctx.codex_home))
    checks["gateway_log_file"] = str(gateway_log_path(pctx.codex_home))
    checks["mcp_log_file"] = str(log_path(pctx.codex_home))
    _requested_checks(args, checks, issues)
    # Last, because a live check asks the service again.
    if (line := _sign_in_line(pctx.codex_home)) and not any(line in issue for issue in issues):
        issues.insert(0, line)
    checks["ok"] = len(issues) == 0
    checks["issues"] = issues
    checks["advisories"] = advisories
    return checks


def _run_env(args: argparse.Namespace, pctx: ProfileContext, backend: Any, asb: Any) -> int:
    from .env_access import allow, env_command, open_target

    if args.env_verb in ("start", "stop", "gc", "preflight"):
        with ExitStack() as until_end:
            if args.env_verb == "stop":
                from .compute_unsaved import guard, terminal_question
                from .env_access import Environments

                def say(message):
                    print(message, file=sys.stderr, flush=True)

                # Only a compute lease is looked at. It is the same machine, whichever command ends it.
                manager = Environments(pctx.codex_home, backend, asb)
                if refused := guard(
                    manager, args.worker, yes=args.yes, ask=terminal_question(), say=say, until_end=until_end
                ):
                    _emit(refused[0], as_json=args.as_json)
                    return refused[1]
            result = env_command(args, pctx.codex_home, backend, asb)
        if result.get("error_code"):
            result.setdefault("code", result["error_code"])
        if result.get("pending") and result.get("command"):
            result["recovery"] = result["command"]
        if result.get("pending") and not result.get("recovery"):
            result["recovery"] = result.get("managed_slot", {}).get(
                "recovery", "Cleanup remains pending. Retry dot_bridge env gc and check pending."
            )
        _emit(result, as_json=args.as_json)
        return int(bool(result.get("pending")) or result.get("ready") is False)

    if args.env_verb == "read":
        if args.out and args.output_bytes_cap is not None:
            raise ValidationError(
                "--out downloads the whole file. Omit --out for capped reads or omit --output-bytes-cap for downloads."
            )
        if args.force and not args.out:
            raise ValidationError("--force requires a destination. Run dot_bridge env read with --out PATH.")
    if args.env_verb == "status" and args.worker and not args.target:
        from .env_access import Environments

        manager = Environments(pctx.codex_home, backend, asb)
        if released := manager.released_status(args.worker):
            _emit(released, as_json=args.as_json)
            return 0
        if pending := manager.pending_status(args.worker):
            _emit(pending, as_json=args.as_json)
            return 1
    verb = args.env_verb
    allow(args.target, verb)
    access = open_target(pctx.codex_home, backend, asb, worker=args.worker, target=args.target)
    if verb == "status":
        res = access.status()
        if args.show_ids:
            res["environment_id"] = access.target.env_id
    elif verb == "docker":
        from . import env_docker
        from .agents import require_inputs_ready

        require_inputs_ready(access)
        res = env_docker.start(access, args) if args.docker_verb == "start" else env_docker.login(access, args)
    elif verb == "info":
        res = access.info(docker=args.docker, docker_context=args.docker_context)
    elif verb == "exec":
        from .agents import require_inputs_ready

        require_inputs_ready(access)
        argv = list(args.argv)
        if argv and argv[0] == "--":
            argv = argv[1:]
        res = access.exec(argv, cwd=args.cwd, timeout_ms=args.timeout_ms, output_bytes_cap=args.output_bytes_cap)
        if args.as_json:
            _emit(res, as_json=True)
        else:
            sys.stdout.write(res["stdout"])
            sys.stderr.write(res["stderr"])
        code = res["exit_code"]
        if code is None:
            sys.stderr.write("dot_bridge: no exit code (exit_code_missing). Check command effects before retrying.\n")
            return 1
        return int(code) if 0 <= int(code) <= 255 else 1
    elif verb == "read":
        if args.out:
            res = access.pull(args.path, Path(args.out), force=args.force)
        else:
            res = access.read(args.path, output_bytes_cap=args.output_bytes_cap)
            if not args.as_json and res.get("encoding") == "utf-8":
                sys.stdout.write(res["text"])
                if res.get("truncated"):
                    sys.stderr.write(
                        "Output reached the byte cap. Repeat env read with --out PATH for the whole file.\n"
                    )
                    return 2
                return 0
    elif verb == "write":
        data = Path(args.from_file).read_bytes() if args.from_file else str(args.text).encode("utf-8")
        res = access.write(args.path, data)
    elif verb == "ls":
        res = access.ls(args.path)
    elif verb == "push":
        res = access.push(Path(args.local), args.remote)
    elif verb == "pull":
        res = access.pull(args.remote, Path(args.local), force=args.force)
    else:
        raise ValidationError(f"Unknown env verb {verb!r}.")
    _emit(res, as_json=args.as_json)
    return 0


def _run_tailnet(args: argparse.Namespace, pctx: ProfileContext | None, asb: Any, backend: Any = None) -> int:
    from .tailnet_worker import TailnetConfig, TailnetWorkers, explain_error

    try:
        config = TailnetConfig.from_env(args.tailscale_oauth_file)
        if args.tailnet_verb == "setup":
            from .tailnet_worker import TailscaleApi

            result = TailscaleApi(*config.credentials()).setup(config.tag, yes=args.yes)
            result["control_relay_configured"] = bool(config.control_relay)
            _emit(result, as_json=args.as_json)
            return 0
        assert pctx is not None
        workers = TailnetWorkers(pctx.codex_home, asb, config, backend=backend)
        return _tailnet_action(args, pctx, workers)
    except BridgeError as exc:
        explain_error(exc, TailnetConfig(TailnetConfig.credential_path(args.tailscale_oauth_file)))
        raise


def _tailnet_action(args, pctx, workers) -> int:
    from . import ssh_family
    from .env_access import resolve_worker_row

    verb = args.tailnet_verb
    if verb in ("join", "leave"):
        # Reject unusable files before looking up a worker or contacting its container.
        workers.require_api()
    khash = resolve_worker_row(pctx.codex_home, args.worker)[0] if getattr(args, "worker", None) else None
    if verb == "status":
        res = workers.status(khash, live=args.live)
    elif verb == "join":
        res = workers.join(str(khash))
    elif verb == "leave":
        try:
            env_id = workers.env_for(str(khash))
        except BridgeError:
            env_id = None
        res = workers.leave(str(khash), env_id)
    elif verb == "reap":
        from . import direct_tailnet

        roads = direct_tailnet.reap(workers, dry_run=args.dry_run)  # First: its nodes have the same tag.
        res = {**workers.reap(dry_run=args.dry_run), "direct_tailnet": roads}
    elif verb in ("ssh", "scp"):
        argv = list(args.argv)
        if argv and argv[0] == "--":
            argv = argv[1:]
        # The resolved address stays in this process's memory; only the exit code is reported.
        return ssh_family.run(workers.ssh_argv(str(khash), argv, scp=verb == "scp")).returncode
    else:
        raise ValidationError(f"Unknown tailnet verb {verb!r}.")
    _emit(res, as_json=args.as_json)
    return int(verb == "reap" and bool(res["failed"] or res.get("unknown") or res["direct_tailnet"]["failed"]))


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


def _sign_in_line(home: Path) -> str | None:
    from .diagnostic_state import revoked_sign_in
    from .errors import SignInRevoked

    mark = revoked_sign_in(home)
    return str(SignInRevoked(home, mark["code"])) if mark else None


def _used_leases(args, manager):
    """The leases that this command names to use them. A look, such as status, check or job log, is no use."""
    action = args.compute_action
    if action in ("ssh", "attach", "keep", "extend", "quiet", "grow", "save", "checkpoint"):
        return [args.handle, *(getattr(args, "more_handles", None) or ())]
    if action == "guest" and args.guest_action not in ("status", "ident"):
        return [args.handle]
    if action == "share" or action == "group" and args.join:
        return args.leases
    if action == "job" and args.job_action == "start":
        return [args.lease] if args.lease else []
    if action == "copy":
        from .compute_copy import endpoint

        try:
            ends = [endpoint(place, manager) for place in (args.source, args.destination, *(args.copy_to or ()))]
        except (ValueError, OSError):
            return []  # The copy itself says what is wrong.
        return [end.host for end in ends if end.kind == "lease"]
    return []


@contextmanager
def _sign_in_note(home: Path):
    """A report that goes on without the service says once, on stderr, that the sign-in was revoked."""
    yield
    if line := _sign_in_line(home):
        sys.stderr.write(f"dot_bridge: {line}\n")
        sys.stderr.flush()


# Set by the entry points of a process. Code that calls main itself keeps `serve` in its own process.
_SUPERVISED = ContextVar("dot_bridge_supervise_serve", default=False)


@contextmanager
def supervised_serve():
    """`serve` below this runs in a child that a graceful restart can replace."""
    token = _SUPERVISED.set(True)
    try:
        yield
    finally:
        _SUPERVISED.reset(token)


def tell_listening(host, port, **more):
    """One line on stdout for the program that started this server, above all when --port 0 chose the port.

    The server goes on whatever becomes of the line: after the first one nobody may read any more, and a graceful
    restart says it again. So it is written past Python, which would try once more at its end, and beside the server,
    which a full pipe would hold."""
    url = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
    line = json.dumps({"status": "listening", "url": url, "host": host, "port": port, **more}) + "\n"

    def tell():
        with suppress(OSError, ValueError, AttributeError):  # Closed, without a reader, or no stream at all.
            os.write(sys.stdout.fileno(), line.encode())

    threading.Thread(target=tell, daemon=True, name="tell-listening").start()


def _no_folder(path) -> str | None:
    place = Path(path).expanduser()
    return None if place.is_dir() else "is no folder" if place.exists() else "does not exist"


def _result_root(option, path):
    """Checked here, where its option has a name. The server looks again before each use."""
    if path and (why := _no_folder(path)):
        raise ValidationError(f"{option}: {path} {why}. Name an existing folder.", code="result_file_refused")
    return Path(path) if path else None


def _file_root(path):
    """A server with a wrong folder for files still does everything else, so it says so and starts."""
    if why := _no_folder(path):
        sys.stderr.write(
            f"dot_bridge: --allowed-file-root: {path} {why}. The file tools refuse until it is a folder.\n"
        )
        sys.stderr.flush()
    return Path(path)


def refuse_line(parser, argv, exc):
    """The one answer to a command line with --json that the parser refused, for every command and entry point."""
    if getattr(parser, "compute_request", False):
        from .compute_lifecycle import input_failure

        failure = input_failure(argv, exc)
        if parser.fleet_request:
            failure.update(schema="compute-fleet/1", machines=[], given_out=[])
    else:
        failure = cli_failure(exc, **exc.details)
    _emit(failure, as_json=True)
    return 2


@client_context("dot_bridge")
def main(argv: list[str] | None = None) -> int:
    # Direct argv[0] dispatch when invoked via a `dot_executor` / `dot-executor` symlink or shim.
    if argv is None and Path(sys.argv[0]).stem.lower() in ("dot_executor", "dot-executor"):
        try:
            return run_exec_wrapper(sys.argv[1:])
        except BridgeError as exc:
            sys.stderr.write(f"dot_executor: {exc}\n")
            sys.stderr.flush()
            return 1

    from .compute_replace_gate import NotOffered

    raw_args = sys.argv[1:] if argv is None else argv
    parser = _build_parser(json_errors=wants_json(raw_args))
    try:
        args = parser.parse_args(raw_args)
        # The process that a supervised gateway starts gets the same words again.
        alone = getattr(sys.modules.get("dot_bridge.gateway_restart"), "answers_alone", False)
        if parser.old_names and (args.command != "serve" or _SUPERVISED.get() or alone):
            sys.stderr.write(f"dot_bridge: {'. '.join(parser.old_names)}. The old name still works.\n")
            sys.stderr.flush()
    except NotOffered as exc:
        if wants_json(raw_args):
            _emit(cli_failure(exc, **exc.details), as_json=True)
        else:
            sys.stderr.write(f"dot_bridge: {exc}\n")
        return 2
    except ValidationError as exc:
        return refuse_line(parser, raw_args, exc)

    if args.command == "dot":
        args.command = f"dot {args.dot_action}"

    from .install_mcp import DEFAULT_KEEP_BACKUPS, keep_backups

    resources = vars(args)
    previous_env = {}
    restore_log = None
    backup_token = keep_backups.set(getattr(args, "keep_backups", DEFAULT_KEEP_BACKUPS))
    try:
        from . import rpc_log

        for value, key in (
            (args.address_family, "DOT_BRIDGE_ADDRESS_FAMILY"),
            (args.log_level, "DOT_BRIDGE_LOG_LEVEL"),
            (args.diagnostic_log_file, "DOT_BRIDGE_LOG_FILE"),
        ):
            if value is not None:
                previous_env[key] = bridge_env.get(key)
                bridge_env.set(key, value)
        if args.command not in ("serve", "mcp", "gateway"):
            restore_log = rpc_log.configure(args.log_level, bridge_env.get("DOT_BRIDGE_LOG_FILE"))
        if keep_backups.get() < 0:
            raise ValidationError("Negative backup count. Retry with --keep-backups 0 for unlimited copies.")
        if args.command == "events":
            from . import events

            return events.run(args)
        if args.command == "status":
            from .status import run_status

            return run_status(args)
        if args.command == "recovery":
            from . import recovery

            home = resolve_profile(
                codex_home=args.codex_home,
                profile=args.profile,
                config_path=args.cg_config,
                require_existing_codex_home=False,
            ).codex_home
            if args.recovery_action == "status":
                result = recovery.status(home)
            elif args.recovery_action == "clear":
                from . import codex_limits

                result = codex_limits.clear(args.ref, args.apply)
            else:
                result = recovery.reconcile(
                    home,
                    args.ref,
                    base_url=args.base_url,
                    asb_url=args.asb_url,
                    allow_direct_refresh=args.allow_direct_refresh,
                )
            if result.get("status") in ("stale", "still_fenced"):
                result.setdefault("next_command", "dot_bridge recovery status")
            _emit(result, as_json=args.as_json)
            return int(
                result.get("status") in ("blocked", "stale", "still_fenced")
                or bool(result.get("managed_recovery_error"))
            )
        if args.command == "renew-sign-in":
            from . import renewal

            chosen = resolve_profile(codex_home=args.codex_home, profile=args.profile, config_path=args.cg_config)
            report, code = renewal.renew_now(chosen.codex_home, chosen.name)
            _emit(report if args.as_json else renewal.words(report), as_json=args.as_json)
            return code

        if args.command == "backups":
            from .install_mcp import backup_report, config_lock

            home = resolve_profile(
                codex_home=args.codex_home,
                profile=args.profile,
                config_path=args.cg_config,
                require_existing_codex_home=False,
            ).codex_home
            review = dict(
                include_unindexed=getattr(args, "include_unindexed", False), confirm=getattr(args, "confirm", None)
            )
            if args.backup_action == "prune" and not args.dry_run:
                with config_lock(home):
                    _emit(backup_report(home, prune=True, **review), as_json=args.as_json)
            else:
                report = backup_report(home, dry_run=getattr(args, "dry_run", False), **review)
                _emit({**report, **first_setup(home)}, as_json=args.as_json)
            return 0
        if args.command in ("install-mcp", "setup-profile", "mcp") and args.default_effort is not None:
            args.default_effort = validate_worker_effort(args.default_effort)
        if args.command in ("install-mcp", "mcp") and args.default_model is not None:
            args.default_model = validate_worker_model(args.default_model)
        if args.command in ("analytics", "stats") and args.as_json and args.table:
            raise ValidationError("--table conflicts with --json. Omit --table for JSON output.")
        if args.command == "serve":
            if not 0 <= args.port <= 65535:
                raise ValidationError("Invalid --port. Choose a port from 0 to 65535 (0 selects a free port).")
            if args.hedge_first_output is not None and not 0 < args.hedge_first_output < math.inf:
                raise ValidationError("--hedge-first-output requires positive finite seconds.")
            if args.force_plane == "echo":
                from .echo import serve_echo

                return serve_echo(args)
            if args.echo_fixture:
                raise ValidationError("--echo-fixture requires --force-plane echo.")
        if (
            args.command == "doctor"
            and args.local_only
            and (args.network or args.live or args.contract or args.probe_worker or args.probe_mcp or args.wire_test)
        ):
            raise ValidationError("Remote probes conflict with --local-only. Run dot_bridge doctor --local-only alone.")
        if args.command == "doctor":
            if args.docs_only and (args.network or args.live or args.contract or args.probe_worker or args.probe_mcp):
                raise ValidationError("Documentation mode skips probes. Run dot_bridge doctor --docs-only alone.")
            if args.probe_worker and not args.live:
                raise ValidationError("Worker probes need --live. Run dot_bridge doctor --live --probe-worker.")
        if args.command == "doctor" and args.wire_test:
            if args.network or args.live or args.contract or args.probe_worker or args.probe_mcp or args.docs_only:
                raise ValidationError("Use --wire-test independently of other doctor modes.")
            from .acceptance import run_wire_test

            report = run_wire_test()
            _emit(report, as_json=args.as_json)
            return 0 if report["ok"] else 1
        if args.command == "tailnet" and args.tailnet_verb == "setup":
            # Policy setup needs only Tailscale. It can precede Dot profile creation.
            return _run_tailnet(args, None, None)
        if args.command == "version":
            from .distribution import version_info

            info = version_info()
            commit = f"commit {info['commit'][:12]}, " if "commit" in info else ""
            if info.get("commit", "").endswith("+changes"):
                commit = commit[:-2] + " with local changes, "
            text = f"{info['version']} ({commit}{info['install']}, {info['source']})"
            if message := info.get("first_installation", {}).get("message"):
                text += f"\n{message}"
            _emit(info if args.as_json else text, as_json=args.as_json)
            return 0

        if args.command == "update":
            from .compute_unsaved import terminal_question
            from .updater import update_release

            ask = None if args.as_json or args.unattended else terminal_question()
            result = update_release(args, ask=ask)
            if not args.as_json and result.get("status") == "unsupported_installation":
                print(result["error"], file=sys.stderr)
                return 1
            terminal = not args.as_json and sys.stdout.isatty()
            if (
                terminal
                and result.get("finished")
                and not result["install_required"]
                and result["previous_version"] == result["tag"]
                and "first_installation" not in result
            ):
                print(f"Already at {result['path_version']}.")
            _emit(result, as_json=args.as_json)
            if terminal and result.get("older_gateways"):
                from .gateway_lines import advice

                for line in advice(result["older_gateways"]):
                    print(line)
            if terminal and "publication" in result:
                print(result["publication"]["message"])
            if "path_version" in result and not result["finished"]:
                return 13
            return int("error" in result)

        if args.command == "post-install":
            from .post_install import post_install

            ctx = resolve_profile(
                codex_home=args.codex_home,
                profile=args.profile,
                config_path=args.cg_config,
                require_existing_codex_home=False,
            )
            return post_install(
                ctx.codex_home,
                yes=args.yes,
                dry_run=args.dry_run,
                uninstall=args.uninstall,
                as_json=args.as_json,
                no_agents_md=args.no_agents_md,
                force=args.force,
            )

        if args.command == "profiles":
            profs = [
                p.to_dict() for p in discover_profiles(args.cg_config, require_config_exists=args.cg_config is not None)
            ]
            _emit_listing({"profiles": profs if args.show_ids else hide_identity(profs)}, as_json=args.as_json)
            return 0

        if args.command == "watch-codex":
            from .watch_codex import watch

            watch(args.log_file, once=args.once, as_json=args.as_json)
            return 0

        if args.command == "mcp-probe":
            from .mcp_probe import probe

            with dot_limits.request(force=args.force):
                _emit(probe(args.url, args.token_file, spawn=args.spawn), as_json=args.as_json)
            return 0

        if args.command == "install":
            from .hosts import checkout_moves
            from .install_mcp import project_root

            moves = checkout_moves(args.setup_plan, project_root()) if args.setup_plan is not None else []
            res = install_launchers(dest_dir=args.dest, dry_run=args.dry_run)
            res["checkout_moves"] = moves
            if args.codex_home:
                from .documentation import refresh
                from .fileio import make_profile_home

                home = Path(args.codex_home).expanduser()
                if not args.dry_run:
                    make_profile_home(home)
                res["documents"] = refresh(home, preview=args.dry_run)
            _emit(res, as_json=args.as_json)
            return 0

        if args.command == "setup-profile":
            from .install_mcp import setup_profile

            if not args.codex_home or args.profile:
                raise ValidationError("setup-profile requires one explicit --codex-home.")
            result = setup_profile(
                Path(args.codex_home),
                tool_set=args.tool_set,
                port=args.port,
                effort=args.default_effort,
                max_models=not args.no_max_models,
                dry_run=args.dry_run,
                background=args.background,
                no_agents_md=args.no_agents_md,
            )
            _emit(result, as_json=args.as_json)
            return int(result.get("status") == "partial")

        if args.command == "install-mcp":

            def with_known_files(report, results):
                """The saved entries of the other accounts, in every client file that this computer is known to use."""
                from .client_entries import repair_known
                from .install_mcp import launcher_command

                if not args.uninstall:
                    homes = [row["codex_home"] for row in results if row.get("codex_home")]
                    homes += [str(p.codex_home) for p in discover_profiles(args.cg_config)]
                    done = [row["config_path"] for row in results if row.get("config_path")]
                    files = repair_known(dict.fromkeys(homes), launcher_command(), apply=not args.dry_run, skip=done)
                    if files:
                        report["client_entries"] = files
                return report

            explicit_home = Path(args.codex_home).expanduser() if args.codex_home else None
            if args.target != "codex":
                from .hosts import claude_host_dir, install_claude

                if args.required is not None:
                    raise ValidationError("--[no-]required applies only to Codex.")
                if args.claude_cli and args.target != "claude-code":
                    raise ValidationError("--claude-cli applies only to --target claude-code.")
                if args.all_profiles or args.allow_direct_refresh or args.allow_cross_profile:
                    raise ValidationError("Claude requires one pinned profile and no fallback options.")
                folder, deprecations = claude_host_dir(args.target, args.claude_config_dir, args.claude_desktop_dir)
                ctx = resolve_profile(
                    codex_home=explicit_home,
                    profile=args.profile,
                    config_path=args.cg_config,
                )
                result = install_claude(
                    ctx,
                    args.target,
                    folder,
                    args.scope,
                    args.tool_set,
                    args.uninstall,
                    args.dry_run,
                    default_effort=args.default_effort,
                    default_model=args.default_model,
                    claude_cli=args.claude_cli,
                    profiles=args.profiles,
                )
                if args.target == "claude-code" and not args.uninstall:
                    from .documentation import refresh
                    from .hosts import _skill_root

                    root = (
                        _skill_root(ctx.codex_home, args.target, folder)
                        if args.scope == "user"
                        else Path.cwd() / ".claude"
                    )
                    result["documents"] = refresh(root, args.target, preview=args.dry_run)
                if deprecations:
                    result["deprecations"] = deprecations
                _emit(with_known_files({"results": [result]}, [result]), as_json=args.as_json)
                return 0
            if args.claude_config_dir or args.claude_desktop_dir or args.claude_cli or args.scope != "user":
                raise ValidationError("Select a Claude target for Claude settings.")
            results = install_mcp_for_targets(
                profiles=args.profiles,
                required=args.required,
                tool_set=args.tool_set or "workers",
                default_effort=args.default_effort,
                default_model=args.default_model,
                codex_home=explicit_home,
                profile_name=args.profile,
                all_profiles=args.all_profiles,
                config_path=Path(args.cg_config) if args.cg_config else None,
                allow_cross_profile=args.allow_cross_profile,
                allow_direct_refresh=args.allow_direct_refresh,
                uninstall=args.uninstall,
                dry_run=args.dry_run,
            )
            partial = any(r.get("status") == "partial" for r in results)
            report = {"results": results, **({"status": "partial"} if partial else {})}
            _emit(with_known_files(report, results), as_json=args.as_json)
            return int(partial)

        if args.command == "install-provider":
            explicit_home = Path(args.codex_home).expanduser() if args.codex_home else None
            prov_base = args.provider_base_url or f"http://{DEFAULT_BIND_HOST}:{args.port}/v1"
            results = install_provider_for_targets(
                codex_home=explicit_home,
                profile_name=args.profile,
                all_profiles=args.all_profiles,
                config_path=Path(args.cg_config) if args.cg_config else None,
                provider_id=args.provider_id,
                name=args.provider_name,
                base_url=prov_base,
                model_catalog_url=args.catalog_url,
                env_key=None if args.bearer_token else args.env_key or DEFAULT_MODEL_PROVIDER_ENV_KEY,
                own_env_key=bool(args.env_key),
                bearer_token=args.bearer_token,
                requires_openai_auth=args.requires_openai_auth,
                expose_hidden_models=args.expose_hidden_models,
                local_catalog=args.local_catalog,
                usage_url=False if args.no_usage_url else args.usage_url,
                set_default=args.set_default,
                uninstall=args.uninstall,
                dry_run=args.dry_run,
            )
            partial = any(r.get("status") == "partial" for r in results)
            _emit({"results": results, **({"status": "partial"} if partial else {})}, as_json=args.as_json)
            return int(partial)

        if args.command in ("use", "acceptance"):
            from .desktop import use_backend

            explicit_home = Path(args.codex_home).expanduser() if args.codex_home else None
            uctx = resolve_profile(
                codex_home=explicit_home,
                profile=args.profile,
                require_existing_codex_home=True,
                config_path=args.cg_config,
            )
            label = "explicit-home" if explicit_home else uctx.name
            if args.command == "use":
                if args.backend == "claude":
                    from .claude import setup

                    result = setup(uctx.codex_home, args)
                    _emit(result, as_json=args.as_json)
                    return int(not result["ok"])
                claude_options = (
                    args.model,
                    args.haiku_model,
                    args.rollback,
                    args.status,
                    args.claude_config_dir,
                    args.claude_aliases,
                )
                if args.model and args.backend == "dots":
                    raise ValidationError("Run dot_bridge models defaults --model MODEL. Add --dry-run to preview.")
                if any(claude_options) or args.scope != "user":
                    raise ValidationError("These options configure Claude Code. Run dot_bridge use claude --help.")
                result = use_backend(
                    uctx.codex_home,
                    args.backend,
                    signed_in=args.signed_in,
                    max_models=False if args.no_max_models else None,
                    port=args.port,
                    dry_run=args.dry_run,
                    profile=label,
                )
                _emit(result, as_json=args.as_json)
                return int(result.get("status") == "partial")
            from .acceptance import run_acceptance

            report = run_acceptance(
                uctx.codex_home,
                profile_context=uctx,
                clients=args.clients,
                live=args.live,
                model=args.model,
                effort=args.effort,
                port=args.port,
                codex_bin=args.codex_bin,
                timeout=args.timeout,
            )
            _emit(report, as_json=True)
            return 0 if report["ok"] else 1

        strict_mode = args.command in ("mcp", "serve", "acp")
        require_exists = args.command not in ("doctor", "exec", "exec-recorder") and not (
            args.command == "gateway" and args.action in ("configure", "autostart")
        )
        pctx = resolve_profile(
            codex_home=args.codex_home,
            profile=args.profile,
            allow_cross_profile=args.allow_cross_profile,
            require_existing_codex_home=require_exists and not (args.command == "mcp" and args.profiles is not None),
            strict_profile_mode=strict_mode,
            config_path=args.cg_config,
        )
        if args.command in ("serve", "mcp", "gateway"):
            path = (
                bridge_env.get("DOT_BRIDGE_LOG_FILE")
                if args.command == "mcp" and args.profiles is not None
                else rpc_log.log_path(pctx.codex_home)
            )
            restore_log = rpc_log.configure(args.log_level, path)
        if args.command == "models" and args.model_action == "defaults":
            from .install_mcp import set_profile_defaults

            show = not args.reset and args.model is None and args.effort is None

            def discover():
                auth = AuthManager(pctx.codex_home, allow_direct_refresh=args.allow_direct_refresh)
                with (
                    DotsBackendClient(auth, base_url=args.base_url) as backend,
                    AsbClient(auth, asb_url=args.asb_url) as asb,
                ):
                    rows = []
                    catalog = discover_unified_models(backend, asb, worker_rows=rows)
                return catalog, rows

            result = set_profile_defaults(
                pctx.codex_home,
                model=args.model,
                effort=args.effort,
                reset=args.reset,
                dry_run=args.dry_run or show,
                discover=discover,
            )
            result.update(operation="show" if show else "reset" if args.reset else "set", dry_run=args.dry_run)
            _emit(result, as_json=args.as_json)
            return 0
        if args.command == "pool":
            from .profiles import create_pool, list_pools, remove_pool

            if args.pool_action == "list":
                _emit(list_pools(pctx), as_json=args.as_json)
                return 0

            if args.pool_action == "remove":
                _emit(remove_pool(pctx, args.name), as_json=args.as_json)
                return 0

            result = create_pool(
                pctx,
                args.name,
                [label.strip() for label in args.members.split(",")],
                same_workspace=args.same_workspace,
                share_history=args.share_history,
            )
            _emit(result, as_json=args.as_json)
            return 0
        if args.command == "claude":
            from .claude import launch

            return launch(pctx.codex_home, args)
        if args.command == "replay":
            from . import replay

            auth = AuthManager(pctx.codex_home, allow_direct_refresh=args.allow_direct_refresh)
            with AsbClient(auth, asb_url=args.asb_url) as asb:
                if args.replay_action == "status":
                    report = replay.status(pctx.codex_home, asb)
                    if pools := replay.pool_status(pctx):
                        report["pools"] = pools
                else:
                    try:
                        if args.replay_action == "stop":
                            report = replay.stop(pctx.codex_home, args.ref, asb, yes=args.yes)
                        else:
                            report = replay.resolve(
                                pctx.codex_home, args.ref, asb, confirm_not_admitted=args.confirm_not_admitted
                            )
                    except ValueError as exc:
                        raise ValidationError(str(exc)) from exc
            _emit(report, as_json=args.as_json)
            return int(
                report.get("status") == "stop_unconfirmed"
                or args.replay_action == "resolve"
                and report.get("status") == "blocked"
            )
        if args.command == "fleet":
            from . import fleet

            return fleet.run(args, pctx.codex_home, _emit_listing if args.fleet_action == "list" else _emit)
        if args.command == "machine":
            from . import machines

            return machines.run(args, pctx.codex_home, _emit_listing if args.machine_action == "list" else _emit)
        if args.command == "remote-mcp":
            from .remote_mcp import instructions, plan

            data = plan(
                pctx.codex_home,
                args.target,
                args.port,
                prepare=args.prepare,
                ssh_config=args.ssh_config,
                ssh_port=args.ssh_port,
                ssh_options=args.ssh_option,
                connect_timeout=args.connect_timeout,
                script_files=not args.as_json,
                windows_host=args.windows_host,
            )
            _emit(data if args.as_json else instructions(data), as_json=args.as_json)
            return 0

        if args.command == "logs":
            wire.bind_home(pctx.codex_home)
            from .log_review import review

            _emit(review(pctx.codex_home, args.since), as_json=args.as_json)
            return 0

        if args.command != "mcp" or args.profiles is None:
            wire.bind_home(pctx.codex_home)

        if args.command == "local-work":
            from .headless import computer_command

            _emit(computer_command(args, pctx.codex_home), as_json=args.as_json)
            return 0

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
                    read_only_mode=getattr(args, "read_only_mode", None),
                )
                _emit({"wiring": text} if args.as_json else text, as_json=args.as_json)
                return 0
            log_dir = (
                Path(args.log_dir).expanduser().resolve() if args.log_dir else default_exec_log_dir(pctx.codex_home)
            )
            policy = ExecPolicyGuard.from_options(
                read_only_fs=args.read_only_fs,
                deny_cmd_regexes=args.deny_cmd_regex,
                read_only_mode=args.read_only_mode,
            )
            proxy = ExecWsProxy(
                upstream_url=args.upstream,
                listen_host=host,
                listen_port=port,
                log_dir=log_dir,
                policy=policy,
            )

            def announce():
                print(
                    f"dot_bridge exec proxy listening on {proxy.listen_url} -> {proxy.upstream_url}",
                    file=sys.stderr,
                    flush=True,
                )

            proxy.serve_forever(on_ready=announce)
            return 0

        if args.command == "exec":
            ecmd = args.exec_command
            if ecmd == "wrap":
                if getattr(args, "print_wiring", False):
                    text = format_wiring_instructions(
                        read_only_fs=args.read_only_fs, read_only_mode=getattr(args, "read_only_mode", None)
                    )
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
                    read_only_mode=args.read_only_mode,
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
                log_dir = (
                    Path(args.log_dir).expanduser().resolve() if args.log_dir else default_exec_log_dir(pctx.codex_home)
                )
                _emit(
                    find_and_kill_dot_processes(
                        args.thread_id, tool_call_id=args.tool_call_id, dry_run=args.dry_run, log_dir=log_dir
                    ),
                    as_json=args.as_json,
                )
                return 0

        if args.command == "install-skill":
            from .hosts import install_skill

            _emit(
                install_skill(
                    pctx.codex_home,
                    args.target,
                    args.claude_config_dir,
                    args.dry_run,
                    uninstall=args.uninstall,
                    detach_link=args.detach_link,
                    force=args.force,
                ),
                as_json=args.as_json,
            )
            return 0

        if args.command == "gateway":
            from .gateway import run_gateway_command

            if args.action == "share" and args.registration in ("pause", "resume") and args.account:
                # A pool may be configured with aliases, but admission uses the resolved profile name.
                matches = [
                    p.name
                    for p in pctx.discovered
                    if any(args.account.casefold() == label.casefold() for label in (p.name, *p.aliases))
                ]
                if len(matches) > 1:
                    raise ValidationError("Ambiguous account. Use a unique profile name from dot_bridge profiles.")
                if matches:
                    args.account = matches[0]
                if args.registration == "pause":
                    from .gateway_share import member_pools

                    args.member_pools = member_pools(pctx, args.account)
            result = run_gateway_command(pctx.codex_home, args)
            if args.action == "token":
                _emit(result["token"], as_json=False)
            else:
                _emit(result, as_json=args.as_json)
            return int(bool(result.get("refused")))

        if args.command == "doctor" and args.docs_only:
            from .documentation import inspect_docs

            _emit(inspect_docs(pctx.codex_home), as_json=args.as_json)
            return 0
        if args.command == "doctor":
            report = _run_doctor(args, pctx)
            if not args.as_json and report.get("auth", {}).get("error"):
                from .post_install import sign_in_step

                step = sign_in_step(pctx.codex_home, report.get("codex_binary"))
                command = step.command
                if os.name == "nt" and report.get("codex_binary"):
                    command = (
                        "& { $oldHome=$env:CODEX_HOME; try { "
                        + step.argv[-1]
                        + " } finally { $env:CODEX_HOME=$oldHome } }"
                    )
                shell = " in PowerShell" if os.name == "nt" else ""
                print(f"No usable sign-in found for this profile. Run{shell} `{command}`.", file=sys.stderr)
                if report.get("codex"):
                    _emit_quota_report(report, False, summary_only=True)
                for issue in report.get("issues", []):
                    if issue != report["auth"]["error"]:
                        print(issue)
                if pause := report.get("lease_timer", {}).get("before_pause"):
                    print(pause)
                for item in report.get("lease_timer", {}).get("service_drift", []):
                    print(item["detail"])
                for warning in report.get("lease_timer", {}).get("setting_warnings", []):
                    print(warning)
                from .gateway_lines import advice

                rows = [*advice(report.get("serve_gateways", [])), *report.get("profile_permissions", [])]
                for row in rows[:10]:
                    print(row)
                if len(rows) > 10:
                    print(f"{len(rows) - 10} more lines of this kind are in the full report.")
                print("Repeat this command with --json for the full report.")
                return 1
            _emit_quota_report(report, args.as_json)
            return 0 if report["ok"] else 1

        if args.command == "mcp":
            file_root: Path | None
            if args.disable_file_tools:
                file_root = None
            elif args.allowed_file_root:
                file_root = _file_root(args.allowed_file_root)
            else:
                file_root = Path.cwd()
            profiles = selected_profiles(pctx, args.profiles) if args.profiles is not None else None
            with wire.shared_profile_wire(p.codex_home for p in profiles.values()) if profiles else nullcontext():
                dispatcher = McpDispatcher(
                    pctx,
                    profiles=profiles,
                    allow_direct_refresh=args.allow_direct_refresh,
                    base_url=args.base_url,
                    asb_url=args.asb_url,
                    allowed_file_root=file_root,
                    tool_set=args.tool_set,
                    max_wait_seconds=args.max_wait_seconds,
                    max_result_chars=args.max_result_chars,
                    allow_workspace_write=args.allow_workspace_write,
                    enable_destructive_tools=not args.disable_destructive_tools,
                    allow_danger_sandbox=args.allow_danger_sandbox,
                    allow_codex_credits=args.allow_codex_credits,
                    result_root=_result_root("--result-root", args.result_root) or Path.cwd(),
                    default_effort=args.default_effort,
                    default_model=args.default_model,
                    fork_seed=args.fork_seed,
                )
                return run_stdio_server(dispatcher)

        if args.command == "acp":
            if args.mode == "subagent":
                require_codex_credits(args.allow_codex_credits, "ACP --mode subagent")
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
                allow_codex_credits=args.allow_codex_credits,
            )
            return run_acp_stdio(adapter)

        if args.command == "serve":
            # Refuse a Codex-credit plane before anything starts (create_http_server checks again).
            credit_order.parse(args.credits, args.credits_for, args.allow_codex_credits)
            refuse_codex_fallback(args.fallback_plane, "--fallback-plane")
            for flag, plane in (("--default-plane", args.default_plane), ("--force-plane", args.force_plane)):
                if plane == "subagent":
                    require_codex_credits(args.allow_codex_credits, f"{flag} subagent")
            if _SUPERVISED.get():
                from .clean_stop import clean_stop
                from .gateway_restart import supervise

                with clean_stop():
                    return supervise(raw_args)
            env_token = bridge_env.get("DOT_BRIDGE_HTTP_TOKEN")
            raw_tokens = list(args.token)
            if env_token and env_token.strip():
                raw_tokens.append(env_token.strip())
            principals_list = list(parse_token_specs(raw_tokens, already_hashed=False))
            principals_list.extend(parse_token_specs(list(args.token_sha256), already_hashed=True))
            for token_file in args.token_file:
                principals_list.extend(load_token_file(token_file))

            if args.pool_profiles is not None or args.share_history:
                if not args.pool_profiles or not args.share_history:
                    raise ValidationError("Use --pool-profiles A,B together with --share-history.")

            # Gateway chat accepts additional efforts. Only forward defaults that Dot workers can run.
            from .dots_workers import worker_efforts

            worker_default = _validate_effort(args.default_effort) if args.default_effort is not None else None
            if worker_default and not worker_efforts([worker_default]):
                worker_default = None

            # HTTP gateway disables file tools and destructive tools by default unless explicitly opted in.
            serve_file_root = _file_root(args.allowed_file_root) if args.allowed_file_root else None
            force_plane = "room" if args.dots_only else args.force_plane
            if not 1 <= int(args.max_body_mib) <= 256:
                raise ValidationError("--max-body-mib must be between 1 and 256.")
            if args.rate_limit < 1:
                raise ValidationError("--rate-limit-per-minute must be at least 1.")
            if args.worker_max is not None and args.worker_max < 1:
                raise ValidationError("--worker-max must be at least 1.")
            if isinstance(args.default_context_window, int) and args.default_context_window < 32000:
                raise ValidationError("--default-context-window must be at least 32000.")
            cfg = HttpGatewayConfig(
                host=args.host,
                port=args.port,
                principals=tuple(principals_list),
                allowed_hosts=tuple(args.allowed_host),
                max_body_bytes=int(args.max_body_mib) * 1024 * 1024,
                rate_limit_per_min=args.rate_limit,
                default_plane=args.default_plane,
                force_plane=force_plane,
                dot_pool=args.dot_pool,
                pool_slots=args.pool_slots,
                codex_cap=args.codex_cap,
                credits=args.credits,
                credits_for=tuple(args.credits_for or ()),
                codex_models=tuple(args.codex_model),
                codex_fallback_model=args.codex_fallback_model,
                codex_daily_limit=None if args.codex_daily_limit == "none" else args.codex_daily_limit,
                codex_accounts=tuple(args.codex_accounts.split(",")) if args.codex_accounts else None,
                dot_model_members=tuple(args.dot_model_member),
                pool_profiles=tuple(s.strip() for s in args.pool_profiles.split(",")) if args.pool_profiles else (),
                hedge_first_output=args.hedge_first_output or 0,
                confirm_wait_seconds=args.confirm_wait_seconds,
                limit_wait_seconds=args.limit_wait,
                fallback_plane=args.fallback_plane,
                allow_codex_credits=args.allow_codex_credits,
                default_dot=args.dot,
                default_model=args.default_model,
                default_effort=args.default_effort.strip().lower() if args.default_effort else None,
                default_context_window=args.default_context_window,
                standard_context_window=args.standard_context_window,
                worker_strategies=tuple(args.worker_strategy or ()),
                worker_max=args.worker_max,
                worker_turn_timeout_s=args.worker_turn_timeout,
                worker_tool_deadline_s=args.tool_deadline,
                transcript_window_share=args.transcript_window_share,
                worker_environment=args.worker_environment,
                worker_pc_root=args.worker_pc_root,
                allow_environment_header=args.allow_environment_header,
                environment_allow_writes=args.environment_allow_writes,
                environment_network=args.environment_network,
                expose_cloud_models=args.expose_cloud_models,
                claude_aliases=args.claude_aliases,
                log_model_names=tuple(args.log_model_name),
                expose_max_models=not args.no_max_models,
                usage_passthrough=args.usage_passthrough,
                desktop_upstream=args.desktop_upstream,
                reasoning_summaries=not args.no_reasoning_summaries,
                expose_hidden_models=args.expose_hidden_models,
                log_requests=args.log_requests,
                log_file=Path(args.log_file).expanduser()
                if args.log_file
                else pctx.codex_home / ".dot_bridge" / "gateway-access.jsonl",
            )
            from .gateway import already_serving, claim_release, clean_stop, listener_started, serving
            from .idle_refresh import IdleRefresh

            with ExitStack() as stack:
                stack.enter_context(clean_stop())
                try:
                    listener = GatewayServer((cfg.host, cfg.port), None)
                except BridgeError as exc:
                    raise already_serving(pctx.codex_home, cfg.port, exc) from exc
                stack.callback(listener.socket.close)
                claim_release(pctx.codex_home, allow_older=args.allow_older_release)
                dispatcher = McpDispatcher(
                    pctx,
                    allow_direct_refresh=args.allow_direct_refresh,
                    base_url=args.base_url,
                    asb_url=args.asb_url,
                    allowed_file_root=serve_file_root,
                    enable_destructive_tools=args.enable_destructive_tools,
                    allow_danger_sandbox=args.allow_danger_sandbox,
                    allow_codex_credits=args.allow_codex_credits,
                    tool_set=args.mcp_tool_set,
                    result_root=_result_root("--mcp-result-root", args.mcp_result_root),
                    default_effort=worker_default,
                    codex_default_effort=args.default_effort.strip().lower() if args.default_effort else None,
                    default_model=args.default_model,
                    fork_seed=getattr(args, "fork_seed", None),
                )
                stack.callback(dispatcher.close)
                server = create_http_server(dispatcher, cfg, listener=listener)
                stack.callback(server.server_close)
                if args.idle_refresh_days:
                    pool = server.state.dot_pool
                    homes = [m.profile.codex_home for m in pool.config.members] if pool else [pctx.codex_home]
                    for home in homes:
                        stack.enter_context(
                            IdleRefresh(
                                AuthManager(home, allow_direct_refresh=args.allow_direct_refresh),
                                args.idle_refresh_days,
                                activity=None if pool else server.gateway_activity,
                            )
                        )
                from .network_health import endpoints, monitor

                pool = server.state.dot_pool if cfg.dot_pool or cfg.pool_profiles else None
                if pool is None:
                    from .limit_wait import local_report

                    server.state.limit_waits.report = local_report(
                        server.state.limit_waits, pctx.codex_home / ".dot_bridge", server.server_port
                    )
                homes = [m.profile.codex_home for m in pool.config.members] if pool else [pctx.codex_home]
                stack.callback(monitor(homes, endpoints(args.base_url, args.asb_url, include_scheme=True)))
                server.prime_local_catalog()
                from . import gateway_restart

                gateway_restart.ready(server)
                if server.gateway_activity is None:
                    stack.enter_context(
                        serving(pctx.codex_home, server.server_port, config=cfg, token_files=args.token_file)
                    )
                from .events import publish

                listener_started(pctx.codex_home, server.server_port, managed=server.gateway_activity is not None)
                if server.gateway_activity is None:

                    def stopped():
                        if not getattr(server, "retiring", None) or not server.retiring.is_set():
                            publish(pctx.codex_home, "gateway.stopped", server.server_port)

                    stack.callback(stopped)
                sys.stderr.write(f"dot_bridge HTTP gateway listening on http://{cfg.host}:{server.server_port}\n")
                sys.stderr.flush()
                if args.as_json:
                    tell_listening(cfg.host, server.server_port)
                try:
                    gateway_restart.serve(server)
                except KeyboardInterrupt:
                    pass
            return 0

        if (
            args.command == "configuration"
            and args.configuration_action == "show"
            and (args.script or args.start_skill)
        ):
            if args.as_json:
                raise ValidationError("--script and --start-skill produce plain text. Omit --json for these options.")
            from .cloud_worker_env import build_spec

            spec = build_spec()
            sys.stdout.write(spec.install_script if args.script else spec.start_skill)
            sys.stdout.flush()
            return 0

        if args.command == "env" and args.env_verb == "history":
            from .env_access import history

            _emit(history(pctx.codex_home, args.limit), as_json=args.as_json)
            return 0

        if args.command == "usage":
            if args.managed:
                from .managed_usage import render, report

                if any(
                    getattr(args, k, None)
                    for k in (
                        "by",
                        "view",
                        "then_by",
                        "window",
                        "align",
                        "payer",
                        "notes",
                        "source",
                        "wire",
                        "include_claude",
                        "claude_dir",
                        "all_profiles",
                        "refresh_pricing",
                        "server",
                        "raw",
                        "history",
                        "breakdown",
                        "credits",
                    )
                ):
                    raise ValidationError(
                        "Managed usage covers one profile. Select its period with --since and --until."
                    )
                data = report(pctx.codex_home, since=args.since, until=args.until)
                _emit(data if args.as_json else render(data), as_json=args.as_json)
                return 0
            return run_usage(args, pctx)

        if args.command in ("analytics", "stats") and not (
            args.as_json and (args.history or args.breakdown) and not args.offline
        ):
            return run_usage(args, pctx)

        if args.command == "tailnet" and (
            args.tailnet_verb in ("ssh", "scp") or (args.tailnet_verb == "status" and not args.live)
        ):
            return _run_tailnet(args, pctx, None)

        if args.command == "compute" and args.compute_action == "connections":
            from .compute_switch import command as switch_connections

            _emit(switch_connections(pctx.codex_home, args.connections_action), as_json=args.as_json)
            return 0
        if args.command == "compute" and args.compute_action == "autostart":
            from .compute_autostart import command as autostart_command

            def tell(text):
                print(text, file=sys.stderr, flush=True)

            report = autostart_command(pctx.codex_home, args.autostart_action, dry_run=args.dry_run, say=tell)
            _emit(report, as_json=args.as_json)
            return int(bool(report.get("refused")))

        if args.command == "compute" and args.compute_action == "assign":
            from .compute_top import assign

            _emit(assign(pctx.codex_home, args.lease, args.who), as_json=args.as_json)
            return 0

        if args.command == "compute" and args.compute_action == "each":
            from .compute_each import each
            from .compute_errors import with_codes
            from .compute_machine import NO_SELECTION, wants_table

            report, code = each(pctx, args)
            if not code and not report["machines"] and wants_table(args):
                print(NO_SELECTION)
                return code
            _emit(with_codes(report, code, "each"), as_json=True)
            return NEW_DISK_EXIT if any(row.get("state") == "new disk" for row in report["machines"]) else code

        if args.command == "compute" and args.compute_action == "ssh-config" and args.all_profiles:
            from .compute_ssh_profiles import combined

            _emit(combined(pctx.codex_home, args), as_json=args.as_json)
            return 0

        if args.command == "compute" and args.compute_action == "back":
            from .compute_back import back, back_text

            report = back(pctx, args)
            _emit(report if args.as_json else back_text(report), as_json=args.as_json)
            return report["exit_code"]

        if args.command == "compute" and args.compute_action == "away":
            from .compute_away import away, away_text

            from .compute_back import back_text

            report = away(pctx, args, args.until, test=args.test)
            show = back_text if args.test is not None else away_text
            _emit(report if args.as_json else show(report), as_json=args.as_json)
            return report["exit_code"]

        if args.command == "compute" and args.compute_action == "extend" and args.all:
            from .compute_errors import with_codes
            from .compute_extend_all import extend_kept
            from .compute_lifecycle import ends_table

            report, code = extend_kept(pctx, args)
            with_codes(report, code, "extend")
            if not args.as_json:
                report = ends_table(report) if report["machines"] else "No kept leases on this PC."
            _emit(report, as_json=args.as_json)
            return code
        if args.command == "compute" and args.compute_action in ("history", "find", "note"):
            from . import compute_history

            if args.compute_action == "note":
                _emit(compute_history.note(pctx.codex_home, args), as_json=args.as_json)
                return 0
            return compute_history.inspect(pctx.codex_home, args)

        if args.command == "compute" and args.compute_action == "health":
            from .compute_health import show

            return show(pctx.codex_home, args.as_json)

        if args.command == "compute" and args.compute_action == "top":
            from .compute_top import show

            if args.watch is not None and not 1 <= args.watch <= 3600:
                raise ValidationError("--watch takes 1 to 3600 seconds.")
            return show(pctx.codex_home, only=args.this_profile, as_json=args.as_json, every=args.watch)

        if args.command == "quota" and args.all_profiles:
            return _profile_quotas(pctx, args)

        # Standard CLI commands
        auth = AuthManager(pctx.codex_home, allow_direct_refresh=args.allow_direct_refresh)
        # A watch, a session and the OpenSSH helpers write to stdout while they run. Everything else prints one result.
        streams = args.command == "dot watch" or getattr(args, "compute_action", None) in (
            "ssh",
            "attach",
            "proxy",
            "known-host",
        )
        budget = nullcontext()
        if args.command == "compute" and getattr(args, "job_action", None) == "wait" and args.timeout:
            from .compute_job import seconds_of, wait_budget

            budget = wait_budget(seconds_of(args.timeout))
        with (
            budget,
            nullcontext() if streams else _sign_in_note(pctx.codex_home),
            _defer_json(args.as_json and not streams) as after_json,
            DotsBackendClient(auth, base_url=args.base_url) as backend,
            AsbClient(auth, asb_url=args.asb_url) as asb,
        ):
            if args.command == "compute" and args.compute_action != "list":
                from .compute_errors import with_codes
                from .compute_lifecycle import command
                from .env_access import Environments

                manager = Environments(pctx.codex_home, backend, asb)
                if args.compute_action == "reservations":
                    from .reservations import command as reservations_command

                    report, code = reservations_command(manager, args.release, yes=args.yes)
                    _emit(report, as_json=args.as_json)
                    return code
                if path := getattr(args, "tailscale_credential_file", None):
                    manager.tailscale_credential_file = str(Path(path).expanduser().resolve())
                if args.compute_action in (
                    "extend",
                    "ssh",
                    "attach",
                    "proxy",
                    "checkpoint",
                    "grow",
                    "share",
                    "group",
                    "job",
                ):
                    from .compute_maintenance import ensure_for_leases

                    ensure_for_leases(manager)
                from . import compute_new_disk

                new_disks = compute_new_disk.before(manager, args)
                if used := _used_leases(args, manager):
                    from .compute_fleet_mark import take

                    take(manager, used, lambda text: print(f"dot_bridge compute: {text}", file=sys.stderr, flush=True))
                if args.compute_action == "up":
                    from .compute_up import command as up_command

                    report, code = up_command(manager, args)
                elif args.compute_action == "apply":
                    from .compute_spec_apply import apply

                    report, code = apply(manager, args)
                elif args.compute_action == "spec":
                    from .compute_spec import command as spec_command

                    report, code = spec_command(manager, args)
                elif args.compute_action == "clone":
                    from . import compute_clone

                    report, code = compute_clone.command(
                        manager,
                        args.handle,
                        name=args.name,
                        dry_run=args.dry_run,
                        with_secrets=args.with_secrets,
                        yes=args.yes,
                        cancel=args.cancel,
                        cancel_handle=args.cancel_handle,
                        say=lambda text: print(text, file=sys.stderr, flush=True),
                        compare_to=args.compare_to,
                        via=args.via,
                    )
                    if not args.full:
                        report = compute_clone.summary(report)
                    if not args.as_json:
                        report = compute_clone.display(report)
                elif args.compute_action == "replace":
                    from . import compute_replace

                    report, code = compute_replace.command(
                        manager,
                        "--unfit" if args.unfit else args.handle,
                        trial=args.trial,
                        expect=args.expect or [],
                        inputs=args.input or [],
                        **({"setup_file": args.setup_file} if args.setup_file else {}),
                        **({"setup_timeout": args.setup_timeout} if args.setup_timeout is not None else {}),
                        end_old=args.end_old,
                        yes=args.yes,
                        dry_run=args.dry_run,
                        say=lambda text: print(f"dot_bridge compute replace: {text}", file=sys.stderr, flush=True),
                    )
                    if not args.as_json:
                        report = compute_replace.display(report)
                elif args.compute_action == "extend":
                    from .compute_lifecycle import compute_extend, ends_table, for_each
                    from .compute_machine import wants_table

                    if args.more_handles:
                        report, code = for_each(
                            manager,
                            [args.handle, *args.more_handles],
                            lambda own, name: compute_extend(own, name, args.ttl),
                        )
                        report = ends_table(report) if wants_table(args) else report
                    else:
                        report, code = compute_extend(manager, args.handle, args.ttl)
                elif args.compute_action == "quiet":
                    from .compute_lifecycle import ends_table, for_each, quiet
                    from .compute_machine import wants_table

                    if args.more_handles:
                        report, code = for_each(
                            manager, [args.handle, *args.more_handles], lambda own, name: quiet(own, name, args.until)
                        )
                        report = ends_table(report) if wants_table(args) else report
                    else:
                        report, code = quiet(manager, args.handle, args.until)
                elif args.compute_action == "keep":
                    from .compute_lifecycle import keep as keep_lease

                    report, code = keep_lease(
                        manager,
                        args.handle,
                        duration=args.keep_for,
                        until=args.until,
                        off=args.off,
                        renew_below=args.renew_below,
                    )
                elif args.compute_action == "save":
                    from .compute_save import save

                    report, code = save(
                        manager,
                        args.handle,
                        args.directory,
                        credentials=args.include_credentials,
                        skip_copy=args.include_outputs,
                    )
                elif args.compute_action in ("measure", "check"):
                    from . import compute_fleet_look

                    run_look = getattr(compute_fleet_look, f"{args.compute_action}_command")
                    report, code = run_look(manager, args)
                elif args.compute_action == "unsaved":
                    from .compute_fleet_end import command as unsaved_command

                    report, code = unsaved_command(manager, args)
                elif args.compute_action == "down" and args.more_handles:
                    from .compute_autostart import settle_quietly
                    from .compute_fleet_end import down_several
                    from .compute_unsaved import terminal_question

                    def say(message):
                        print(message, file=sys.stderr, flush=True)

                    from .compute_writers import end_sessions

                    with end_sessions() if args.yes else nullcontext():
                        report, code = down_several(manager, args, ask=terminal_question(), say=say)
                    settle_quietly(manager.home)
                elif args.compute_action == "down":
                    from .compute_fleet_end import handle_of, look_at, lost_text
                    from .compute_lifecycle import down
                    from .compute_unsaved import guard, terminal_question

                    def say(message):
                        print(message, file=sys.stderr, flush=True)

                    from .compute_share import tell_before_end

                    tell_before_end(manager, args.handle, say)
                    options = {"skip_copy": True} if args.skip_copy else {}
                    if args.save is not None:
                        from .compute_save import save

                        say(SAVE_WRITER_WARNING)

                        report, code = save(
                            manager,
                            args.handle,
                            args.save,
                            credentials=args.include_credentials,
                            for_retirement=True,
                            **({"allow_job_loss": True} if args.yes else {}),
                            **options,
                        )
                        if not code:
                            receipt = report
                            report, code = down(
                                manager, receipt["handle"], say, saved_source=receipt.pop("saved_source"), **options
                            )
                            report["save"] = receipt
                    else:
                        if args.include_credentials:
                            raise ValidationError("--include-credentials requires --save.")
                        # The question can stand for an hour. Only the lease that it was about ends, never another
                        # one that has the name by then.
                        seen, ask, worker = {}, terminal_question(), handle_of(manager, args.handle)
                        with ExitStack() as until_end:
                            refused = guard(
                                manager,
                                args.handle,
                                yes=args.yes,
                                ask=ask,
                                say=say,
                                seen=seen,
                                until_end=until_end,
                                **options,
                            )
                            worker = seen.get("handle") or worker
                            if args.yes and worker:
                                seen = look_at(manager, {args.handle: worker}, skip_copy=args.skip_copy, quick=True)
                                seen = seen[args.handle]
                            report, code = refused or down(manager, worker or args.handle, say, **options)
                        if not code and (text := lost_text(seen)):
                            report["not_saved"] = text
                            say(text)
                    if report.get("reason") in (
                        "lease_writer_active",
                        "ssh_command_active",
                        "saved_job_changed",
                        "start_unconfirmed",
                    ):
                        again = report.get("next_argv") or []
                        if "compute" in again and again[again.index("compute") + 1 :][:1] == ["down"]:
                            continuing = report["reason"] == "ssh_command_active" and report.get("state") == "pending"
                            if args.save is not None and not continuing:
                                if "--save" not in again:
                                    again.append("--save")
                                if args.save:
                                    again.insert(again.index("--save") + 1, args.save)
                            for flag, selected in (
                                ("--include-credentials", args.include_credentials and not continuing),
                                ("--skip-copy", args.skip_copy),
                                ("--yes", args.yes),
                            ):
                                if selected and flag not in again:
                                    again.append(flag)
                    if not code:
                        from .compute_autostart import settle_quietly

                        settle_quietly(manager.home)
                elif args.compute_action == "job":
                    from .compute_job import command as job_command

                    report, code = job_command(manager, args, after_json=after_json)
                elif args.compute_action == "copy":
                    from .compute_copy import command as copy_command

                    report, code = copy_command(manager, args)
                elif args.compute_action == "share":
                    from .compute_machine import wants_table
                    from .compute_share import command as share_command
                    from .compute_share import table as share_table

                    report, code = share_command(manager, args)
                    if "shares" in report and "schema" in report and "handle" not in report and wants_table(args):
                        report = share_table(report)
                elif args.compute_action == "group":
                    from .compute_group import command as group_command
                    from .compute_group import table as group_table
                    from .compute_machine import wants_table

                    report, code = group_command(manager, args)
                    if "members" in report and wants_table(args):
                        report = group_table(report)
                elif args.compute_action == "grow":
                    from .compute_grow import grow, tell

                    report, code = grow(manager, args.handle, args.size, at_restart=args.at_restart, say=tell)
                elif args.compute_action == "repair":
                    from .compute_host import repair

                    report, code = repair(manager, args.handle, apply=args.apply, restart=args.restart)
                elif args.compute_action == "guest":
                    from .compute_guest import command as guest_command

                    report, code = guest_command(manager, args)
                elif args.compute_action == "proxy":
                    from .compute_session import run_proxy

                    chosen = args.handle, args.route
                    if args.share:
                        from .compute_share import run_carry

                        code = run_carry(manager, args.handle, args.share)
                    elif args.ssh_target == "container":
                        code = run_proxy(manager, *chosen, host_plane=True)
                    else:
                        options = {"replacement_copy": args.replacement_copy} if args.replacement_copy else {}
                        code = run_proxy(manager, *chosen, **options)
                    report = None
                elif args.compute_action == "known-host":
                    from .compute_session import run_known_host

                    report, code = None, run_known_host(manager, args.handle)
                elif args.compute_action == "ssh-config":
                    from .compute_session import (
                        SUFFIX,
                        guest_aliases,
                        include_line,
                        resolve_handle,
                        ssh_config,
                        write_ssh_names,
                    )
                    from .fileio import atomic_write_bytes

                    host = args.name.removesuffix(SUFFIX) if args.name else None
                    worker = resolve_handle(manager, args.name) if args.name is not None else None
                    config = ssh_config(pctx.codex_home, route=args.route, host=host, worker=worker)
                    try:
                        if host is None:
                            rows = write_ssh_names(pctx.codex_home, manager.records)
                        if args.output is not None:
                            atomic_write_bytes(args.output, config.encode("utf-8"), require_private=True)
                    except OSError as exc:
                        raise ValidationError(f"Could not write private SSH configuration: {exc}") from exc
                    report, code = None, 0
                    if host:
                        hosts = [dict(host=host + SUFFIX, handle=worker)]
                    else:
                        running = {k: v for k, v in rows.items() if v.get("state") == "running" and v.get("compute")}
                        names = {**{k: k for k in running}, **guest_aliases(running)}
                        hosts = [dict(host=n + SUFFIX, handle=k) for n, k in sorted(names.items())]
                    if args.output is None:
                        if args.as_json:
                            report = dict(hosts=hosts, route=args.route, config=config)
                        else:
                            sys.stdout.write(config)
                    else:  # In two forms on Windows: Git's own ssh silently leaves out the first one.
                        line = include_line(args.output.resolve())
                        if args.as_json:
                            report = dict(file=str(args.output.resolve()), hosts=hosts, route=args.route, include=line)
                        else:
                            print(
                                f"{len(hosts)} hosts. Put this line at the top of ~/.ssh/config:\n{line}",
                                file=sys.stderr,
                            )
                elif args.compute_action in ("ssh", "attach"):
                    from .compute_admission import connect

                    report, code = connect(manager, args)
                    if report is not None and code:
                        # The user of a terminal or of `compute ssh LEASE -- CMD` reads one line on stderr.
                        why = " ".join((report.get("detail") or "The lease refused the session.").split())
                        if not args.as_json and (next_step := report.get("next_argv")):
                            from .owned_compute import _display_command

                            why += " Run " + _display_command(next_step)["action"]
                        sys.stderr.write(f"dot_bridge compute {args.compute_action}: {report['reason']}: {why}\n")
                        from .podssh_login import owns_stdout

                        if owns_stdout(pctx.codex_home, args):
                            report = None
                else:
                    report, code = command(
                        manager, args.compute_action, args.handle, dry_run=getattr(args, "dry_run", False)
                    )
                    if getattr(args, "show_ids", False):
                        row = manager.record(report["handle"]) if report["handle"] else None
                        if row is None and report["handle"]:
                            from .compute_revive import machine

                            row = machine(manager.home, report["handle"])
                            if row:
                                report["ended_machine"] = row
                        report["environment_id"] = (row or {}).get("environment_id")
                code = compute_new_disk.after(
                    new_disks, report, code, lambda text: print(text, file=sys.stderr, flush=True)
                )
                if code and isinstance(report, dict) and report.get("reason") == "new_disk":
                    code = NEW_DISK_EXIT  # Found out by this command itself.
                if args.compute_action == "status" and report.get("reason") == "no_active_record":
                    from .compute_session import missing_lease_text
                    from .compute_machine import wants_table

                    if wants_table(args):
                        print(missing_lease_text(args.handle))
                        return code
                with_codes(report, code, args.compute_action)
                if report is not None:
                    if args.compute_action == "job" or (args.compute_action == "up" and args.setup_file):
                        _emit(report, as_json=args.as_json, ascii_only=True)
                    else:
                        _emit(report, as_json=args.as_json)
                return code
            if args.command == "compute" or (args.command == "configuration" and args.configuration_action == "list"):
                from .compute_errors import with_codes
                from .compute_machine import table, wants_table
                from .owned_compute import inventory

                report = inventory(
                    pctx.codex_home,
                    backend,
                    asb,
                    offline=getattr(args, "offline", False),
                    configurations_only=args.command == "configuration",
                )
                if "auth_error" in report["errors"].values():
                    from .post_install import partial_sign_in

                    partial_sign_in(pctx.name, pctx.codex_home, report, as_json=args.as_json)
                with_codes(report, bool(report["errors"]), "list")
                _emit(
                    table(report) if args.command == "compute" and wants_table(args) else report, as_json=args.as_json
                )
                return int(bool(report["errors"]))
            if args.command == "contract":
                from .contract import run_checks

                options = {"slow_limit": args.slow_limit} if args.slow_limit is not None else {}
                report = run_checks(SimpleNamespace(backend=backend, asb=asb), pctx.codex_home, **options)
                if any(check.get("error_code") == "auth_error" for check in report.get("checks", [])):
                    from .post_install import sign_in_step

                    report["next_command"] = sign_in_step(pctx.codex_home).command
                    if not args.as_json:
                        print(f"No sign-in for {pctx.name}. Run `{report['next_command']}`.", file=sys.stderr)
                _emit(report, as_json=args.as_json)
                return 0 if report["ok"] else 1
            if args.command == "env":
                return _run_env(args, pctx, backend, asb)
            if args.command == "tailnet":
                return _run_tailnet(args, pctx, asb, backend)
            if args.command == "configuration":
                from . import cloud_slots
                from .cloud_worker_env import OTHERS_RUN, cloudenv_command
                from .compute_guest_bake import requested
                from .compute_repeat import minutes
                from .compute_unsaved import terminal_question

                def say(text):
                    print(text, file=sys.stderr, flush=True)

                if args.configuration_action == "delete":
                    payload, code = cloud_slots.delete(
                        asb,
                        pctx.codex_home,
                        args.names,
                        backend=backend,
                        default=args.default_configuration,
                        dry_run=args.dry_run,
                        yes=args.yes,
                        ask=None if args.as_json else terminal_question(),
                        not_in_use=args.not_in_use,
                    )
                    _emit(payload, as_json=args.as_json)
                    return code
                if getattr(args, "slots_action", None) == "update":
                    with minutes(say):
                        payload, code = cloud_slots.update(
                            asb,
                            pctx.codex_home,
                            args.names,
                            backend=backend,
                            dry_run=args.dry_run,
                            yes=args.yes,
                            ask=None if args.as_json else terminal_question(),
                            timeout_s=args.timeout,
                            say=say,
                            not_in_use=args.not_in_use,
                        )
                    _emit(payload, as_json=args.as_json)
                    return code

                if (count := getattr(args, "count", None)) is not None:
                    from .compute_configurations import BUILDS_AT_ONCE, create_many
                    from .env_access import Environments

                    if args.config_name or args.no_wait:
                        other = "--compute-configuration" if args.config_name else "--no-wait"
                        raise ValidationError(f"--count does not go with {other}. It chooses the names and waits.")
                    side = BUILDS_AT_ONCE if args.at_once is None else args.at_once
                    with minutes(say):
                        payload, code = create_many(
                            Environments(pctx.codex_home, backend, asb), count, say, at_once=side, limit_s=args.timeout
                        )
                    _emit(payload, as_json=args.as_json)
                    return code
                if getattr(args, "at_once", None) is not None:
                    raise ValidationError("--at-once needs --count.")
                if args.configuration_action == "update" and not args.as_json:
                    say(OTHERS_RUN)
                with requested(args), minutes(say):
                    payload, code = cloudenv_command(
                        asb,
                        pctx.codex_home,
                        args.configuration_action,
                        expected_upgrade=getattr(args, "if_release", None),
                        config_name=getattr(args, "config_name", None),
                        value=getattr(args, "selection", None),
                        wait=not getattr(args, "no_wait", False),
                        timeout_s=float(getattr(args, "timeout", 1800.0)),
                        show_ids=bool(getattr(args, "show_ids", False)),
                    )
                _emit(payload, as_json=args.as_json)
                return code
            if args.command == "dot-worker":
                from .worker_plane import (
                    ORBIT_ORIGINATORS,
                    WorkerPool,
                    pool_options_from_env,
                    workers_command,
                )

                if args.dry_run and args.dot_worker_action != "gc":
                    raise ValidationError("Use --dry-run with dot-worker gc.")

                # Only an explicit --context-window (an integer or "default") is validated and resolved here.
                # A plain probe keeps its released behaviour: no window is sent and model and effort pass through.
                if args.dot_worker_action == "probe" and args.context_window is not None:
                    from .catalog import ModelCatalog, cached_models
                    from .dots_workers import validate_dots

                    def probe_catalog():
                        return cached_models(pctx.codex_home) or ModelCatalog().rows(backend, pctx.codex_home, None)[0]

                    raw = args.context_window
                    try:
                        args.model, args.effort, args.context_window, _ = validate_dots(
                            dict(model=args.model, effort=args.effort, context_window=raw),
                            pctx.codex_home,
                            probe_catalog,
                        )
                    except ValidationError as exc:
                        if "minimum" in exc.details:
                            expected = {"type": "int", **{k: exc.details[k] for k in ("minimum", "maximum")}}
                            raise ValidationError(
                                f"--context-window rejected {raw}. {exc} No work was admitted.",
                                code=exc.code,
                                details=dict(
                                    argument="--context-window",
                                    rejected_value=raw,
                                    expected=expected,
                                    pre_admission=True,
                                ),
                            ) from exc
                        raise
                pool = WorkerPool(
                    pctx.codex_home,
                    backend,
                    asb,
                    source_originators=ORBIT_ORIGINATORS,
                    diagnostics_only=args.dry_run,
                    **pool_options_from_env(strategies=args.worker_strategy, spares=0),
                )
                try:
                    if args.dot_worker_action == "probe" and not args.force:
                        dot_limits.admit(pctx.codex_home)
                    if args.dot_worker_action != "gc":
                        # Every CLI start sweeps stale workers of dead processes (bounded; never fails the command).
                        pool.janitor_pass()
                    with dot_limits.request(force=args.force):
                        report = workers_command(
                            pool,
                            args.dot_worker_action,
                            show_ids=args.show_ids,
                            refresh=args.refresh,
                            model=args.model,
                            effort=args.effort,
                            context_window=args.context_window,
                            older_than_s=args.older_than,
                            dry_run=args.dry_run,
                            key=args.key,
                        )
                        if report.get("sources_error") == "auth_error" or report.get("error_code") == "auth_error":
                            from .post_install import partial_sign_in

                            partial_sign_in(pctx.name, pctx.codex_home, report, as_json=args.as_json)
                        _emit(report, as_json=args.as_json)
                finally:
                    pool.close()
                return 0
            if args.command == "dot list":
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

            if args.command == "dot send":
                resources = {"dot": args.dot, "message_id": args.reply_to}
                res = backend.send_message(
                    args.text,
                    dot_name=args.dot,
                    reply_to=args.reply_to,
                    idempotency_token=args.idempotency_token,
                )
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "dot read":
                if args.wait > 0 and not args.after:
                    raise ValidationError("--wait requires --after MSG_ID.")
                if args.after and args.wait > 0:
                    resources = {"dot": args.dot}
                    dot_obj, room_id = backend.resolve_dot(args.dot)
                    resources = {"message_id": args.after}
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
                    resources = {
                        "dot": args.dot,
                        "message_id": args.after or args.before or args.around or args.reply_root,
                    }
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

            if args.command == "dot react":
                if args.remove:
                    res = backend.remove_reaction(args.message_id, args.reaction, dot_name=args.dot)
                else:
                    res = backend.add_reaction(args.message_id, args.reaction, dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "dot mark-read":
                res = backend.mark_read(dot_name=args.dot, last_read_at=args.last_read_at)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "dot upload":
                res = backend.upload_file(args.path, dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "dot download":
                res = backend.download_file(args.file_id, args.dest, dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "dot elicitation":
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

            if args.command == "dot threads":
                resources = {"dot": args.dot}
                if args.start:
                    res = backend.start_dot_thread(dot_name=args.dot)
                elif args.thread_id:
                    resources = {"thread_id": args.thread_id}
                    res = backend.get_dot_by_thread(args.thread_id)
                elif args.root_only:
                    res = backend.get_root_thread(dot_name=args.dot)
                else:
                    res = backend.list_threads(dot_name=args.dot, limit=args.limit)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "dot computers":
                if args.action:
                    if not args.environment_id:
                        raise ValidationError("--environment-id is required with --action.")
                    res = backend.computer_action(args.environment_id, args.action, dot_name=args.dot)
                else:
                    resources = {"dot": args.dot}
                    res = backend.list_computers(dot_name=args.dot, include_cloud=args.include_cloud)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "dot cloud-computer":
                if args.action == "status":
                    res = backend.environment_status(dot_name=args.dot)
                else:
                    res = backend.environment_action(args.action, dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "dot runtime":
                res = backend.runtime_action(args.action, dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "dot automations":
                if args.action:
                    try:
                        payload = json.loads(args.payload_json or "{}")
                    except ValueError as exc:
                        raise ValidationError(f"Invalid --payload-json: {exc}") from exc
                    resources = {
                        "dot": args.dot,
                        "automation_id": payload.get("automation_id") if isinstance(payload, dict) else None,
                    }
                    res = backend.automation_action(args.action, payload, dot_name=args.dot)
                else:
                    res = backend.list_automations(dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "dot activity":
                if args.topic_id:
                    res = backend.list_activity_items(args.topic_id, dot_name=args.dot)
                else:
                    res = backend.list_activity_topics(dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "dot plugins":
                res = backend.list_plugins(dot_name=args.dot)
                _emit(res, as_json=args.as_json)
                return 0

            if args.command == "models":
                from .catalog import read_home_config
                from .model_aliases import project_aliases
                from .model_cli import render_models, worker_view
                from .model_health import refused_last
                from .post_install import sign_in_step

                worker_rows = []
                view = discover_unified_models(
                    backend,
                    asb,
                    include_hidden=args.include_hidden,
                    worker_rows=worker_rows,
                )
                if view.get("next_command"):
                    step = sign_in_step(pctx.codex_home)
                    view.update(next_command=step.command, next_command_shell="powershell" if os.name == "nt" else "sh")
                    if os.name == "nt":
                        view["next_command_sh"] = step.sh
                    if args.workers and not args.as_json and view["status"] == "failed":
                        render_models(view, guidance=sys.stderr)
                        return 1
                view["models"] = refused_last(pctx.codex_home, view["models"], lambda row: row["id"])
                default = read_home_config(pctx.codex_home).get("model")
                _, patterns = project_aliases(
                    pctx.codex_home,
                    worker_rows,
                    builtin_rows=worker_rows,
                    default=default if isinstance(default, str) else None,
                )
                if patterns:
                    view["alias_patterns"] = patterns
                if args.workers:
                    view = worker_view(pctx.codex_home, view, worker_rows)
                _emit(view if args.as_json else render_models(view, guidance=sys.stderr), as_json=args.as_json)
                return int(view["status"] == "failed")

            if args.command == "quota":
                from .gateway_share import Shares, AccountPaused
                from .analytics import codex_summary
                from .managed_usage import quota as managed_quota

                try:
                    Shares(pctx.codex_home).require_usage_read(pctx.name)
                except AccountPaused as exc:
                    local = dict(
                        dot=dot_limits.snapshot(pctx.codex_home),
                        codex=codex_summary({}),
                        managed_compute=managed_quota(pctx.codex_home),
                        codex_error=exc.code,
                        message=str(exc),
                    )
                    if not args.as_json:
                        print(str(exc))
                        print(_worker_estimate_text(local["dot"]["worker_usage"]))
                    _emit_quota_report(local, args.as_json)
                    return 0
                ledger = AnalyticsLedger(pctx.codex_home)
                require_sign_in(backend, pctx.codex_home)
                inspector = QuotaInspector(backend, asb, ledger)
                cost_rows = []
                snap = inspector.snapshot(
                    cost_rows=cost_rows,
                    include_history=args.history,
                    include_breakdown=args.breakdown,
                    include_flags=args.flags,
                )
                from .model_cli import cost_evidence
                from .usage_sources import monthly_dot_estimate

                snap["cost"] = cost_evidence(pctx.codex_home, balance=(snap.get("dot") or {}).get("remaining"))
                snap["cost"]["historical_estimate"].update(monthly_dot_estimate(pctx.codex_home, records=cost_rows))
                if usage := (snap.get("dot") or {}).get("worker_usage"):
                    usage["new_warnings"] = dot_limits.new_warnings(pctx.codex_home, usage, "quota")
                    if not args.as_json:
                        print(_worker_estimate_text(usage))
                snap["managed_compute"] = managed_quota(pctx.codex_home)
                _emit_quota_report(snap, args.as_json)
                return 0

            if args.command in ("analytics", "stats"):
                from .analytics import attach_usage_sources

                summary = {}
                attach_usage_sources(
                    summary,
                    backend,
                    history=args.history,
                    breakdown=args.breakdown,
                    prefix="server_",
                    redact=redact_server_payload,
                )
                return run_usage(args, pctx, legacy_server=summary)

            if args.command == "project":
                ledger = AnalyticsLedger(pctx.codex_home)
                quota = QuotaInspector(backend, asb, ledger)
                smgr = ProjectSessionManager(
                    backend,
                    asb,
                    profile_name=pctx.name,
                    ledger=ledger,
                    quota=quota,
                    list_hint="Run `dot_bridge project list`.",
                    # Only run and fanout take the opt-in; the other project verbs start no turn.
                    allow_codex_credits=getattr(args, "allow_codex_credits", False),
                )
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
                        workspace=args.workspace,
                        workspace_base=args.workspace_root,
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
                        try:
                            raw_json = Path(args.tasks_file).expanduser().read_text(encoding="utf-8-sig")
                        except (OSError, UnicodeError) as exc:
                            raise ValidationError("Cannot read --tasks-file as UTF-8.") from exc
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
                        workspace=args.workspace,
                        workspace_base=args.workspace_root,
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
                    return 0 if res["outcome"] == "completed" else 1

            if args.command == "delegate":
                mgr = DelegationManager(
                    backend,
                    asb,
                    ledger=AnalyticsLedger(pctx.codex_home),
                    profile_name=pctx.name,
                    allow_codex_credits=args.allow_codex_credits,
                )
                mgr.sweeps = not (args.no_wait or args.task in ("status", "wait", "cancel", "list"))
                mgr.results_root = pctx.codex_home / ".dot_bridge" / "delegations"
                if args.task in ("status", "wait", "cancel", "list") and not args.no_wait:
                    if args.task == "list" and not args.delegation_id:
                        _emit({"workers": mgr.recent()}, as_json=args.as_json)
                        return 0
                    if not args.delegation_id or args.task == "list":
                        raise ValidationError("Use delegate list or delegate status|wait|cancel ID.")
                    resources = {"delegation_id": args.delegation_id}
                    res = mgr.status(args.delegation_id, wait=args.task == "wait", timeout=args.timeout)
                    if args.task == "cancel" and res["status"] in ("running", "queued"):
                        res = mgr.request_stop(args.delegation_id)
                    _emit(res, as_json=args.as_json)
                    return 0
                if args.delegation_id:
                    raise ValidationError("Unexpected delegation ID. Quote multi-word tasks.")
                if args.ephemeral and args.mode != "subagent":
                    raise ValidationError("--ephemeral requires --mode subagent.")
                if args.no_wait:
                    from .async_cli import submit

                    res = submit(args, pctx.codex_home)
                    _emit(res, as_json=args.as_json)
                    return 0
                res = mgr.delegate(
                    args.task,
                    name=args.name,
                    queue_timeout=args.queue_timeout,
                    dot=args.dot,
                    ephemeral=args.ephemeral,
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
                if res["status"] in ("running", "queued"):
                    stopped = mgr.cancel(res["id"])
                    if stopped["status"] == "completed":
                        res = stopped
                    else:
                        res = {
                            **stopped,
                            "status": "timeout",
                            "reason": "execution_deadline",
                            "remote_cancel": "unknown",
                            "retry_advice": "Check remote activity before retrying.",
                        }
                _emit(res, as_json=args.as_json)
                return 0 if res.get("status") == "completed" else 1

            if args.command == "dot watch":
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
    except (BridgeError, Timeout) as exc:
        if isinstance(exc, Timeout):
            exc = lock_holder.error(exc)
        if args.as_json and getattr(parser, "compute_request", False):
            from .compute_lifecycle import input_failure

            failure = input_failure(raw_args, exc)
            if step := step_after(exc, parser.named):
                failure.setdefault("next", step)
            if args.compute_action == "ssh-config" and exc.details.get("argument") == "--route":
                failure.update(error_class="local_precondition", next_argv=exc.details["next_argv"])
            if isinstance(exc, ValidationError) and exc.details.get("argument") == "--setup":
                failure.update(error_class="local_precondition", next_argv=None)
            if args.compute_action == "up" and args.count is not None:
                failure.update(schema="compute-fleet/1", wanted=args.count, machines=[], given_out=[])
            _emit(failure, as_json=True)
            return NEW_DISK_EXIT if exc.code == "new_disk" else 1
        from .errors import classify_upstream

        # The same status classifier as the MCP tools: a 404 names the id argument, a 4xx is not retryable.
        cleanup = exc.details.get("cleanup")
        pending = exc.code == "cleanup_pending" or (
            isinstance(cleanup, dict) and cleanup.get("state") == "cleanup_pending"
        )
        fault = transport.failure(exc)
        exc = classify_upstream(exc, resources)
        payload = cli_failure(exc)
        if (
            args.command == "machine"
            and args.machine_action == "remove"
            and exc.code == "machine_unknown"
            and "valid_names" in exc.details
        ):
            payload["error"] = f"Machine {args.name!r} is already absent. Run dot_bridge machine list."
        if args.command == "machine" and args.machine_action in ("run", "send"):
            from .machine_rules import limit_times

            payload.update(limit_times(dot_limits.retry_fields(exc), dot_limits.time.time()))
        if fault:
            payload.update(ok=False, **fault)
        elif step := step_after(exc, parser.named):
            payload["next"] = step
        if exc.details.get("pre_admission"):
            payload.update(
                {
                    k: exc.details[k]
                    for k in ("pre_admission", "argument", "rejected_value", "expected")
                    if k in exc.details
                }
            )
        if exc.code == "cloud_env_busy" and args.command == "env" and args.env_verb == "start":
            from .agent_spec import ENV_DRAFT_HINT, MACHINE_HINT

            if not args.draft:
                payload["error"] += " " + ENV_DRAFT_HINT
            payload["error"] += " " + MACHINE_HINT
        if exc.code == "tailnet_join_failed":
            payload["reason"] = exc.details.get("step")
        if pending and isinstance(cleanup, dict) and cleanup.get("recovery"):
            payload.update(status="cleanup_pending", cleanup=cleanup, suggested_action=cleanup["recovery"])
            if cleanup["recovery"] not in payload["error"]:
                payload["error"] += " " + cleanup["recovery"]
        elif pending:
            payload["cleanup"] = {"state": "cleanup_pending", "next_call": "dot_bridge env gc"}
            payload["error"] += (
                " Environment cleanup remains pending (cleanup_pending). Run dot_bridge env gc and check pending."
            )
        if args.as_json:
            sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        else:
            sys.stderr.write(f"dot_bridge: {payload['error']}\n")
            sys.stderr.flush()
        return NEW_DISK_EXIT if exc.code == "new_disk" else 1
    except Exception as exc:
        import subprocess

        from .compute_errors import said, told

        msg = said(exc)
        if isinstance(exc, subprocess.SubprocessError) and getattr(args, "command", None) == "compute":
            name = getattr(args, "handle", None)
            msg = told(exc, name=name if isinstance(name, str) else None)
        if args.as_json:
            payload = cli_failure(exc)
            payload["error"] = msg
            if fault := transport.failure(exc):
                payload.update(ok=False, code=fault["fault_code"], **fault)
            print(json.dumps(payload, ensure_ascii=False), flush=True)
        else:
            kind = "" if isinstance(exc, subprocess.SubprocessError) else "unexpected error: "
            sys.stderr.write(f"dot_bridge: {kind}{msg}\n")
            sys.stderr.flush()
        return 2
    finally:
        if restore_log:
            restore_log()
        for key, value in previous_env.items():
            if value is None:
                bridge_env.pop(key, None)
            else:
                bridge_env.set(key, value)
        keep_backups.reset(backup_token)
