# SPDX-License-Identifier: 0BSD
"""Read declarations only. No client creation, profile dispatch, credentials or requests."""

import argparse
import ast
import json
import shlex
import subprocess
from dataclasses import dataclass
from itertools import product
from pathlib import Path

from .windows_console import BACKGROUND
from . import agent_spec, cli, faults, msys_paths, registry
from .arguments import check
from .capabilities import CAPABILITIES
from .mcp_stdio import FILE_TOOLS, McpDispatcher, advertisements
from .profiles import ProfileContext
from .recipes import ARGUMENTS, OWNERS
from .routes import ROUTES

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
PROFILE = ROOT / "scripts/cg_profile/cg_profile.ps1"
PRIVATE = {
    "--replacement-copy": "Internal destination handle and batch ID for a reserved replacement copy.",
    "--key-helper": "Internal Claude Code key helper for the managed gateway origin.",
    "--background": "Internal profile setup in the background.",
    "--setup-plan": "Internal profile migration plan in JSON.",
}


@dataclass(frozen=True)
class Command:
    path: str
    owner: str
    summary: str
    example: str
    parser: argparse.ArgumentParser
    options: tuple


@dataclass(frozen=True)
class Tool:
    name: str
    owner: str
    variants: dict
    example: dict


def parameters(parser):
    for a in parser._actions:
        if isinstance(a, argparse._SubParsersAction):
            continue
        names = " ".join(a.option_strings) or a.dest
        groups = [
            f"group {i}" + (" required" if g.required else " optional")
            for i, g in enumerate(parser._mutually_exclusive_groups, 1)
            if a in g._group_actions
        ]
        purpose = a.help or a.dest.replace("_", " ")
        if purpose == argparse.SUPPRESS:
            if names not in PRIVATE:
                raise ValueError(f"Undocumented private option {names}")
            purpose = PRIVATE[names]
        default = a.default
        if default == argparse.SUPPRESS:
            default = "inherited or absent"
        arity = 1 if a.nargs is None else a.nargs
        kind = type(a).__name__.strip("_").removesuffix("Action")
        if a.type:
            kind += "/" + getattr(a.type, "__name__", str(a.type))
        detail = f"{a.dest} {kind} arity {arity}, default {default!r}"
        if a.dest in msys_paths.LOCAL_PATH_DESTS:
            detail += ", local path"
        if a.required:
            detail += ", required"
        if a.choices:
            detail += ", choices " + ", ".join(map(str, a.choices))
        if groups:
            detail += ", " + ", ".join(groups)
        yield names, detail, purpose


def usage_rows(command, shared):
    """Human forms are separate from the audited parser contract."""
    parser = command.parser
    actions = (a for a in parser._actions if not isinstance(a, argparse._SubParsersAction))
    for action, (names, detail, purpose) in zip(actions, command.options, strict=True):
        if command.path and any(names == n and ("inherited" in detail or detail == v) for n, v, _ in shared):
            continue
        spelling = ", ".join(action.option_strings)
        value = action.metavar or ("N" if action.type in (int, float) else action.dest.upper())
        if isinstance(value, tuple):
            value = " ".join(value)
        if action.choices:
            value = "{" + ",".join(map(str, action.choices)) + "}"
        if action.nargs != 0:
            if action.nargs == "?":
                value = f"[{value}]"
            elif action.nargs == "*":
                value = f"[{value} ...]"
            elif action.nargs == "+":
                value = f"{value} ..."
            elif action.nargs == argparse.REMAINDER:
                value = f"-- {value} ..."
            elif isinstance(action.nargs, int) and not isinstance(action.metavar, tuple):
                value = " ".join([value] * action.nargs)
            spelling = (spelling + " " + value).strip()
        required = action.required and (action.option_strings or action.nargs not in ("?", "*", argparse.REMAINDER))
        # These commands validate required input after argparse collects it.
        if command.path == "pool create" and action.dest in ("same_workspace", "share_history"):
            required = True
        if command.path == "compute job start" and action.dest == "argv":
            required = True
            spelling = f"{action.metavar} ..."
        notes = ["required" if required else "optional"]
        for i, group in enumerate(parser._mutually_exclusive_groups, 1):
            if action in group._group_actions:
                notes = [f"{'choose one' if group.required else 'at most one'} in group {i}"]
        if isinstance(action, (argparse._AppendAction, argparse._CountAction)):
            notes.append("repeatable")
        default = action.default
        if command.path in ("fleet run", "fleet send") and action.dest in ("model", "effort"):
            notes.append(
                "inherits saved value"
                if command.path == "fleet send"
                else "default " + {"effort": "xhigh", "model": agent_spec.DEFAULT_MODEL}[action.dest]
            )
            purpose = purpose.split("Default")[0].strip() or "Select the worker " + action.dest + "."
        elif action.dest in ("workspace_root", "pc_root"):
            notes.append("uses DOT_BRIDGE_" + action.dest.upper() + " when set")
        elif action.dest == "codex_home":
            notes.append("profile, then CODEX_HOME, then ~/.codex")
        elif action.dest == "default_effort" and command.path == "mcp":
            notes.append("environment, then model catalog")
        elif action.dest == "default_model" and command.path == "mcp":
            notes.append("environment, then built-in default")
        elif command.path == "gateway" and action.dest in ("mode", "port"):
            notes.append("uses saved settings when available")
        elif not required and default not in (None, argparse.SUPPRESS, []) and not isinstance(default, bool):
            notes.append("default " + str(default))
        if action.dest == "raw" and command.path in ("usage", "stats", "analytics"):
            purpose = "Print the redacted /wham/usage JSON."
        yield spelling, ", ".join(notes), purpose


def walk(parser, path="", summary="Global controls"):
    yield path, parser, summary
    for sub in parser._actions:
        if not isinstance(sub, argparse._SubParsersAction):
            continue
        descriptions = {a.dest: a.help for a in sub._choices_actions}
        for key, child in sub.choices.items():
            help_text = descriptions.get(key) or descriptions.get(child.prog.split()[-1]) or child.description
            yield from walk(child, (path + " " + key).strip(), help_text or f"Select {key} operations.")


def parse(parser, argv):
    if "--help" in argv or "-h" in argv:
        # argparse exits before checking trailing input. Check help paths independently.
        if argv[-1] not in ("-h", "--help") or " ".join(argv[:-1]) not in {k for k, _, _ in walk(parser)}:
            raise ValueError(f"Unknown help example {argv}")
        return
    try:
        ns = parser.parse_args(argv)
    except (SystemExit, argparse.ArgumentError) as exc:
        raise ValueError(f"Invalid CLI example {argv}") from exc
    if ns.command == "tailnet" and ns.tailnet_verb == "scp":
        sides = [x for x in ns.argv if x != "--"]
        if len(sides) < 2 or sum(x.startswith(":") for x in sides) != 1:
            raise ValueError("tailnet scp requires one colon operand")
    if ns.command == "gateway":
        if ns.fallback == "subagent" or (ns.mode == "subagent" and not ns.allow_codex_credits):
            raise ValueError("Invalid gateway credit or fallback policy")
        if (ns.if_unused and ns.action != "stop") or (ns.owner_only and ns.action != "status"):
            raise ValueError("gateway action restriction")
        if (
            ns.dot_pool
            or ns.no_dot_pool
            or ns.codex_model
            or ns.no_codex_models
            or ns.codex_fallback_model
            or ns.no_codex_fallback
            or ns.codex_daily_limit is not None
        ) and ns.action != "configure":
            raise ValueError("gateway pool settings require configure")
        if (
            ns.action == "configure"
            and ns.port is None
            and not (
                ns.dot_pool
                or ns.no_dot_pool
                or ns.codex_model
                or ns.no_codex_models
                or ns.codex_fallback_model
                or ns.no_codex_fallback
                or ns.codex_daily_limit is not None
            )
        ):
            raise ValueError("gateway configure requires port")
    if ns.command == "dot-worker" and ns.dot_worker_action == "close" and not ns.key:
        raise ValueError("dot-worker close requires key")
    if ns.command == "project" and ns.project_command in ("run", "fanout"):
        if ns.plane == "subagent" and not ns.allow_codex_credits:
            raise ValueError("Subagent projects require explicit Codex credits")
        if getattr(ns, "ephemeral", False) and (ns.plane == "room" or ns.fallback_plane == "room"):
            raise ValueError("Ephemeral projects cannot use rooms")
    if ns.command == "project" and getattr(ns, "workspace", "off") != "off":
        if (
            ns.plane != "subagent"
            or not ns.allow_codex_credits
            or ns.fallback_plane != "none"
            or ns.allow_cross_profile
        ):
            raise ValueError("Workspace requires subagent credits and no fallback or cross-profile access")
        if not ns.workspace_root:
            raise ValueError("Missing workspace root")
        if getattr(ns, "tasks_json", None):
            if not all(t.get("ephemeral") is True for t in json.loads(ns.tasks_json)):
                raise ValueError("Ephemeral tasks required")
        elif not getattr(ns, "ephemeral", False):
            raise ValueError("Workspace requires --ephemeral")
    if ns.command == "delegate" and ns.task in ("status", "wait", "cancel") and not ns.delegation_id:
        raise ValueError("Missing delegation ID")
    if ns.command == "project" and ns.project_command == "fanout":
        if not (ns.tasks_json or ns.tasks_file):
            raise ValueError("Missing project tasks")
        if ns.tasks_json:
            from .arguments import TASK

            tasks = json.loads(ns.tasks_json)
            if not isinstance(tasks, list) or not tasks:
                raise ValueError("Expected a nonempty task array")
            for task in tasks:
                check(task, TASK)
                room = task.get("plane", ns.plane) == "room" or task.get("fallback_plane", ns.fallback_plane) == "room"
                if room and task.get("ephemeral"):
                    raise ValueError("Ephemeral tasks cannot use rooms")
                if task.get("plane") == "subagent" and not ns.allow_codex_credits:
                    raise ValueError("Task requires explicit Codex credits")
    return ns


def commands():
    token = registry.inputs.set({})
    try:
        # Published reference uses the bundled limit, independent of catalogs seen in this process.
        parser = faults.executable_parser(cli._build_parser(asb_window_limit=agent_spec.CONTEXT_WINDOW_FALLBACK))
    finally:
        registry.inputs.reset(token)
    result = {}
    owners = {key: (name, example) for name, record in OWNERS.items() for key, example in record["examples"].items()}
    if set(OWNERS) != set(CAPABILITIES):
        raise ValueError("Capabilities index differs from the skill owners")
    for path, branch, summary in walk(parser):
        if path and path not in owners:
            raise ValueError(f"cli._build_parser: missing recipe for {path}")
        owner, example = owners.get(path, ("dot-bridge-operator", "--help"))
        if path and path not in example:
            raise ValueError(f"Wrong example for {path}")
        argv = shlex.split(example)
        parsed = parse(parser, argv)
        if path and parsed and parsed.command != path.split()[0]:
            raise ValueError(f"Recipe selected the wrong parser for {path}")
        result[path] = Command(path, owner, summary, example, branch, tuple(parameters(branch)))
    if set(owners) - result.keys():
        raise ValueError(f"Obsolete recipes {set(owners) - result.keys()}")
    return result


def profile(commands):
    proc = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(HERE / "doc_profile.ps1"), str(PROFILE)],
        check=True,
        capture_output=True,
        encoding="utf8",
        timeout=240,  # Against a hang only. On a full machine the first start took more than 40 s.
        **BACKGROUND,
    )
    ps = json.loads(proc.stdout)
    ps["CommandSpec"] = dict(sorted(ps["CommandSpec"].items()))
    if sorted(ps["CommandSpec"]) != sorted(ps["Dispatch"]) or set(ps["Dispatch"]) != set(ps["CommandMap"].values()):
        raise ValueError("cg_profile CommandMap, CommandSpec and dispatch differ")
    for name in ps["Environment"]:
        registry._checked(name)
    flags = {f for c in commands.values() for names, *_ in c.options for f in names.split()}
    if missing := set(ps["Forward"]) - flags:
        raise ValueError(f"Unknown forwarded options {missing}")
    gateway = commands["gateway"].parser
    for flag in ps["GatewayFlags"].values():
        if flag not in gateway._option_string_actions:
            raise ValueError(f"gateway translation {flag}")
    for key, flag in {
        "Strategies": "--worker-strategy",
        "Subagents": "--worker-subagents",
        "Environments": "--worker-environment",
        "Modes": "--mode",
        "Fallbacks": "--fallback",
    }.items():
        choices = set(gateway._option_string_actions[flag].choices)
        if key == "Modes":
            choices.discard("dots-only")
        if key == "Fallbacks":
            choices.discard("subagent")
        if choices != set(ps["Gateway" + key]):
            raise ValueError(f"gateway choices differ for {flag}")
    # A new parameter must have a consumer, beyond the common binding surface.
    names = set(ps["Parameters"]) - {"Command", "Target", "Rest", "AppExe", "ConfigPath", "InstallProfile"}
    usages = " ".join(v[0] for v in ps["CommandSpec"].values())
    for key in names:
        if "-" + key not in usages:
            raise ValueError(f"Profile parameter without consumer: {key}")
    return ps


def listings():
    # Use an existing, bounded directory solely for root validation. No skill or account lookup.
    ctx = ProfileContext("docs", HERE, "docs")
    for transport, tool_set in (
        ("stdio", "workers"),
        ("stdio-profiles", "workers"),
        ("stdio-profiles", "full"),
        ("stdio-profiles", "compute"),
        ("stdio", "full"),
        ("http", "workers"),
        ("http", "full"),
        ("http", "legacy"),
        ("stdio", "compute"),
        ("http", "compute"),
    ):
        http = transport == "http"
        for credits, root, files, podman, destructive in product((False, True), repeat=5):
            if not http and (files or not destructive):
                continue
            if http and podman:
                continue
            token = registry.inputs.set({"DOT_BRIDGE_PODMAN": str(int(podman))})
            try:
                server = McpDispatcher(
                    ctx,
                    tool_set=tool_set,
                    profiles={name: ProfileContext(name, HERE / name, "docs") for name in ("a", "b", "c", "d")}
                    if transport == "stdio-profiles"
                    else None,
                    stdio_supervise=not http,
                    allowed_file_root=HERE if root else None,
                    allow_codex_credits=credits,
                    result_root=HERE if files else None,
                    enable_destructive_tools=destructive,
                )
                result = advertisements(
                    server._tools.values(),
                    http=http,
                    workspace=root,
                    remote_files=http and not files and tool_set not in ("legacy", "compute"),
                    supervise=root and not http,
                )
                real = server.handle_message(
                    {"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1},
                    profile_override=ctx if http else None,
                )["result"]
                if real != result:
                    raise ValueError(f"MCP tools/list differs for {transport} {tool_set}")
                mode = (
                    f"{transport}/{tool_set}"
                    + (" +credits" if credits else "")
                    + (" +root" if root else "")
                    + (" +files" if files else "")
                    + (" +podman" if podman else "")
                )
                yield mode, result["tools"]
            finally:
                registry.inputs.reset(token)


def example_arguments(name, args):
    """Substitute a synthetic env_start receipt for the documented handle."""
    field = {"env_stop": "worker", "env_start": "adopt_worker"}.get(name)
    if field and args.get(field) == "HANDLE":
        return {**args, field: "env-" + "0" * 32}
    return args


def tools():
    owners = {k: n for n, item in OWNERS.items() for k in item["tools"]}
    result = {}
    rows = list(listings())
    # A server that moves no files marks its file tools. The manual says what they do where they work.
    working = {
        (mode.split(" ")[0], ad["name"]): ad["description"]
        for mode, listing in rows
        for ad in listing
        if ad["name"] in FILE_TOOLS and " +root" in mode
    }
    for mode, listing in rows:
        if not listing:
            raise ValueError(f"Empty tools/list {mode}")
        for ad in listing:
            name = ad["name"]
            if name not in owners:
                raise ValueError(f"tools/list: missing skill for {name}")
            ad = {**ad, "description": working.get((mode.split(" ")[0], name), ad["description"])}
            tool = result.setdefault(name, Tool(name, owners[name], {}, ARGUMENTS.get(name, {})))
            check(example_arguments(name, tool.example), ad["inputSchema"])
            serialized = json.dumps(ad, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            tool.variants.setdefault(serialized, set()).add(mode)
    if set(owners) - result.keys():
        raise ValueError(f"Missing MCP tools {set(owners) - result.keys()}")
    return result


@dataclass
class Spec:
    cli: dict
    profile: dict
    tools: dict
    routes: tuple
    errors: dict


def http_contract():
    """Check every dispatch target, including pre-dispatch relay and session handling."""
    tree = ast.parse((HERE / "http_server.py").read_text(encoding="utf8"))
    functions = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    special = {"health", "probe", "relay", "usage"}
    if len(set((r.method, r.path) for r in ROUTES)) != len(ROUTES):
        raise ValueError("Duplicate HTTP route")
    if missing := {r.handler for r in ROUTES} - functions - special:
        raise ValueError(f"Missing HTTP handler {missing}")
    if extra := {k for k in functions if k.startswith("do_")} - {f"do_{r.method}" for r in ROUTES}:
        raise ValueError(f"Unknown HTTP method {extra}")
    return ROUTES


def extract():
    tree = commands()
    errors = {k: v.recovery for k, v in registry.FAILURES.items()} | agent_spec.documented_errors()
    token = registry.inputs.set({})
    try:
        return Spec(tree, profile(tree), tools(), http_contract(), errors)
    finally:
        registry.inputs.reset(token)
