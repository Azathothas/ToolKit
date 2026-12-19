# SPDX-License-Identifier: 0BSD
"""MCP tool set `compute`: compute_* tools beside env_*, for agents without a shell.

Every compute_* handler calls the compute CLI's own code through compute_calls, so admission, evidence, error
classification and refusals are the CLI's. Results are the CLI's compute/1 report, compacted: no null fields, check
and route verdicts as booleans, and the next step as an MCP call instead of a command line (verbose=true keeps the
full report). env_ls, env_push, env_pull, env_info and env_history call the env CLI's EnvAccess verbs.

Over stdio the user owns the profile, so every lease of the profile is reachable, as on the CLI. Over HTTP a session
reaches only the leases it created, as env_* does.
"""

import shlex

from . import compute_calls
from .errors import BridgeError, ValidationError

INSTRUCTIONS = (
    "For compute only: leases you drive yourself, with no Dot worker and no model turn, so no model tokens. "
    "Whether container time counts against a quota is not measured. Bridge limits: one draft per configuration, "
    "and one container fork at a time per workspace on this Windows user. "
    "compute_up creates a lease (a draft, with a guest by default); compute_exec, compute_push and compute_pull use "
    "it; compute_down removes it. env_start(draft=true) gives a lease without SSH; env_stop removes it. "
    "Stop every lease you start."
)
# Mirrored in mcp_stdio.DESTRUCTIVE_GATED_TOOLS: on by default on stdio, HTTP needs --enable-destructive-tools.
DESTRUCTIVE = frozenset(
    {
        "compute_up",
        "compute_exec",
        "compute_push",
        "compute_pull",
        "compute_extend",
        "compute_down",
        "env_push",
        "env_pull",
    }
)
TOOLS = (
    "compute_up",
    "compute_list",
    "compute_status",
    "compute_exec",
    "compute_push",
    "compute_pull",
    "compute_extend",
    "compute_down",
)
ENV_PARITY = ("env_ls", "env_push", "env_pull", "env_info", "env_history")
ARGV_KEYS = ("ssh_argv", "attach_argv", "recovery_argv", "worker_action_argv", "next_argv")
NEXT_TOOLS = {
    "ls": "compute_list",
    "list": "compute_list",
    "status": "compute_status",
    "ssh": "compute_exec",
    "attach": "compute_exec",
    "extend": "compute_extend",
    "down": "compute_down",
}
FAILED_STATES = ("refused", "pending")

LEASE = {"type": "string", "description": "Lease handle, guest name or NAME.dbr."}
VERBOSE = {"type": "boolean", "description": "Return the whole report."}
TIMEOUT = {"type": "integer", "minimum": 1000, "maximum": compute_calls.MAX_TIMEOUT_MS}


def environments(dispatcher, ctx):
    """The CLI's lease manager for the calling profile."""
    from .env_access import Environments

    bundle = dispatcher._get_clients(ctx.profile_ctx)
    return Environments(ctx.profile_ctx.codex_home, bundle.backend, bundle.asb)


def _owners(dispatcher):
    return dispatcher.__dict__.setdefault("_compute_owners", {})


def _http_owner(dispatcher, ctx):
    return None if ctx.http_client is None else dispatcher._env_owner(ctx)


def _require_owned(dispatcher, ctx, manager, lease):
    owner = _http_owner(dispatcher, ctx)
    if owner is None:
        return
    from .compute_session import resolve_handle

    try:
        handle = resolve_handle(manager, lease)
    except BridgeError:
        handle = None
    with dispatcher._team_lock:
        if handle is None or _owners(dispatcher).get(handle) != owner:
            raise BridgeError(
                "Unknown compute lease in this session. Use the MCP session that created it, or the compute CLI "
                "on the gateway host.",
                code="unknown_id",
            )


def _remember(dispatcher, ctx, report):
    owner, handle = _http_owner(dispatcher, ctx), report.get("handle")
    if owner is not None and handle:
        with dispatcher._team_lock:
            if report.get("state") == "released":
                _owners(dispatcher).pop(handle, None)
            else:
                _owners(dispatcher)[handle] = owner


def next_call(argv):
    """The MCP form of a compute/1 next_argv, or the command without the launcher and profile path."""
    if not argv:
        return None
    if "compute" in argv:
        at = argv.index("compute")
        verb, rest = argv[at + 1] if len(argv) > at + 1 else "", argv[at + 2 :]
        if verb == "up" and "--resume" in rest[:-1]:
            return {"tool": "compute_up", "arguments": {"resume": rest[rest.index("--resume") + 1]}}
        tool = NEXT_TOOLS.get(verb)
        if tool:
            lease = next((a for a in rest if not a.startswith("-")), None)
            return {"tool": tool, "arguments": {"lease": lease} if lease and tool != "compute_list" else {}}
        argv = argv[at:]
    else:
        argv = argv[1:]
        if argv[:1] == ["--codex-home"]:
            argv = argv[2:]
    return {"command": shlex.join(["dot_bridge", *argv])}


def _verdicts(group):
    return (
        {k: v.get("ok") if isinstance(v, dict) else v for k, v in group.items()} if isinstance(group, dict) else group
    )


def compact(report, code, *, verbose=False, http=False):
    """The compute/1 report without nulls, with booleans for verdicts and an MCP next step."""
    out = dict(report)
    step = next_call(out.get("next_argv"))
    if http or not verbose:
        out.pop("profile", None)
        for key in ARGV_KEYS:
            out.pop(key, None)
    if not verbose:
        out = {k: v for k, v in out.items() if v not in (None, {}, [], "")}
        for key in ("routes", "checks"):
            if key in out:
                out[key] = _verdicts(out[key])
    if step:
        out["next"] = step
    out["exit_code"] = code
    if out.get("state") in FAILED_STATES or code == 2:
        # isError for refusals: the stable reason is the error code, the CLI detail its text.
        reason = out.get("reason") or "compute_refused"
        out.update(error=out.get("detail") or f"compute refused: {reason}.", code=reason, error_code=reason)
    return out


def _listing(report, code, *, verbose, http, owned):
    rows = report.get("resources", [])
    hidden = 0
    if http:
        kept = [r for r in rows if r.get("kind") == "lease" and r.get("name") in owned]
        hidden, rows = len(rows) - len(kept), kept
    if not verbose:
        rows = [
            {
                **{k: r[k] for k in ("kind", "name", "state") if r.get(k) is not None},
                **({"compute": compact(r["compute"], 0, http=http)} if isinstance(r.get("compute"), dict) else {}),
            }
            for r in rows
        ]
        for row in rows:
            row.get("compute", {}).pop("exit_code", None)
    elif http:
        rows = [{k: v for k, v in r.items() if k not in ("action_argv", "action")} for r in rows]
    out = {k: v for k, v in report.items() if k != "resources" and (verbose or v not in (None, {}, []))}
    out.update(resources=rows, count=len(rows), exit_code=code)
    if hidden:
        out["hidden_count"] = hidden
    return out


def _local(dispatcher, tool, path, *, create=False):
    from .workspace_path import checked_path

    root = dispatcher._require_file_root(tool)
    try:
        return checked_path(root, path, create=create)
    except (OSError, ValueError, TypeError) as exc:
        raise ValidationError(
            f"local must name a file by a relative path with / under the server's file root ({type(exc).__name__})."
        ) from exc


def compute_tool_specs(dispatcher, tool_spec, ro, destructive):
    """The compute_* tools. Each calls the same compute_calls entry point as its CLI command."""
    write = {**destructive, "destructiveHint": False}

    def manager(args, ctx, lease_field="lease"):
        m = environments(dispatcher, ctx)
        if args.get(lease_field):
            _require_owned(dispatcher, ctx, m, args[lease_field])
        return m

    def finish(args, ctx, report, code):
        if isinstance(report, dict) and report.get("schema") == "compute/1":
            _remember(dispatcher, ctx, report)
            return compact(report, code, verbose=bool(args.get("verbose")), http=ctx.http_client is not None)
        return report

    def h_up(args, ctx):
        m = manager(args, ctx, "resume")
        tailnet = {"persistent": True, "ephemeral": False}.get(args.get("tailnet"))
        report, code = compute_calls.up(
            m,
            resume=args.get("resume"),
            config_name=args.get("config"),
            name=args.get("name"),
            net=args.get("net"),
            size=args.get("size"),
            ram_percent=args.get("ram_percent"),
            persistent_tailnet=tailnet,
            plain=args.get("plain"),
            ttl=args.get("ttl"),
            output=args.get("outputs"),
            route=args.get("route"),
        )
        return finish(args, ctx, report, code)

    def h_list(args, ctx):
        report, code = compute_calls.inventory(environments(dispatcher, ctx), offline=bool(args.get("offline")))
        http = ctx.http_client is not None
        with dispatcher._team_lock:
            owned = {h for h, o in _owners(dispatcher).items() if o == _http_owner(dispatcher, ctx)} if http else set()
        return _listing(report, code, verbose=bool(args.get("verbose")), http=http, owned=owned)

    def h_status(args, ctx):
        report, code = compute_calls.status(manager(args, ctx), args["lease"])
        return finish(args, ctx, report, code)

    def h_exec(args, ctx):
        report, code = compute_calls.run(
            manager(args, ctx),
            args["lease"],
            args.get("argv"),
            route=args.get("route", "auto"),
            timeout_ms=args.get("timeout_ms"),
            output_bytes_cap=args.get("output_bytes_cap"),
        )
        return finish(args, ctx, report, code)

    def h_push(args, ctx):
        local = _local(dispatcher, "compute_push", args["local"])
        report, code = compute_calls.push(
            manager(args, ctx),
            args["lease"],
            local,
            args["remote"],
            route=args.get("route", "auto"),
            timeout_ms=args.get("timeout_ms"),
        )
        return finish(args, ctx, report, code)

    def h_pull(args, ctx):
        local = _local(dispatcher, "compute_pull", args["local"], create=True)
        report, code = compute_calls.pull(
            manager(args, ctx),
            args["lease"],
            args["remote"],
            local,
            force=bool(args.get("force")),
            route=args.get("route", "auto"),
            timeout_ms=args.get("timeout_ms"),
        )
        return finish(args, ctx, report, code)

    def h_extend(args, ctx):
        report, code = compute_calls.extend(manager(args, ctx), args["lease"], args["ttl"])
        return finish(args, ctx, report, code)

    def h_down(args, ctx):
        steps = [0]

        def progress(message):
            steps[0] += 1
            ctx.emit_progress(steps[0], None, message)

        report, code = compute_calls.down(manager(args, ctx), args["lease"], progress)
        return finish(args, ctx, report, code)

    route = {"type": "string", "enum": list(compute_calls.ROUTES), "default": "auto"}
    return [
        tool_spec(
            "compute_up",
            "Create a compute lease: a draft on a compute configuration with a guest (plain=true for none), then "
            "verify SSH routes and admission. No model turn. compute_down removes it. resume re-verifies a lease.",
            {
                "config": {"type": "string", "description": "Owned compute configuration name."},
                "name": {"type": "string", "description": "Alias: dev gives dev.dbr."},
                "plain": {"type": "boolean", "description": "No guest."},
                "net": {"type": "string", "enum": ["passt", "podnet"]},
                "size": {"type": "string", "description": "For example 4v24g53d."},
                "ram_percent": {"type": "integer", "enum": [80, 90]},
                "tailnet": {"type": "string", "enum": ["persistent", "ephemeral"]},
                "ttl": {"type": "string", "default": "2h"},
                "outputs": {"type": "array", "items": {"type": "string"}, "description": "Checkpoint paths."},
                "route": {**route, "enum": ["auto", "portal", "tailnet"]},
                "resume": LEASE,
                "verbose": VERBOSE,
            },
            (),
            destructive,
            h_up,
        ),
        tool_spec(
            "compute_list",
            "List this profile's leases and the other cloud resources and bridge records it can see.",
            {"offline": {"type": "boolean", "description": "Local records only."}, "verbose": VERBOSE},
            (),
            ro,
            h_list,
        ),
        tool_spec(
            "compute_status",
            "Live proof, routes, checks, deadline and next step of one lease.",
            {"lease": LEASE, "verbose": VERBOSE},
            ("lease",),
            ro,
            h_status,
        ),
        tool_spec(
            "compute_exec",
            "Run argv in an admitted lease over SSH (compute ssh). Returns exit_code, stdout and stderr (capped).",
            {
                "lease": LEASE,
                "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "route": route,
                "timeout_ms": TIMEOUT,
                "output_bytes_cap": {"type": "integer", "minimum": 1, "maximum": compute_calls.MAX_OUTPUT_CAP},
            },
            ("lease", "argv"),
            destructive,
            h_exec,
        ),
        tool_spec(
            "compute_push",
            "Upload a file under the server's file root to the lease; sha256 checked on both sides.",
            {
                "lease": LEASE,
                "local": {"type": "string"},
                "remote": {"type": "string"},
                "route": route,
                "timeout_ms": TIMEOUT,
            },
            ("lease", "local", "remote"),
            destructive,
            h_push,
        ),
        tool_spec(
            "compute_pull",
            "Download a lease file under the server's file root; sha256 checked on both sides.",
            {
                "lease": LEASE,
                "remote": {"type": "string"},
                "local": {"type": "string"},
                "force": {"type": "boolean"},
                "route": route,
                "timeout_ms": TIMEOUT,
            },
            ("lease", "remote", "local"),
            destructive,
            h_pull,
        ),
        tool_spec(
            "compute_extend",
            "Extend a lease to ttl from now and verify the service deadline.",
            {"lease": LEASE, "ttl": {"type": "string", "description": "For example 90m."}, "verbose": VERBOSE},
            ("lease", "ttl"),
            write,
            h_extend,
        ),
        tool_spec(
            "compute_down",
            "Checkpoint a lease, delete its draft, guest node and record, and verify they are gone.",
            {"lease": LEASE, "verbose": VERBOSE},
            ("lease",),
            destructive,
            h_down,
        ),
    ]


def env_parity_specs(dispatcher, tool_spec, ro, destructive):
    """env_ls, env_push, env_pull, env_info and env_history: the env CLI verbs of the same names."""
    from .env_access import history
    from .mcp_stdio import ENV_TARGET_PROPS, _env_access

    def h_ls(args, ctx):
        return _env_access(dispatcher, args, ctx).ls(str(args["path"]))

    def h_info(args, ctx):
        return _env_access(dispatcher, args, ctx).info(docker=bool(args.get("docker")))

    def h_history(args, ctx):
        return history(ctx.profile_ctx.codex_home, int(args.get("limit", 50)))

    def h_push(args, ctx):
        local = _local(dispatcher, "env_push", args["local"])
        return _env_access(dispatcher, args, ctx).push(local, str(args["remote"]))

    def h_pull(args, ctx):
        local = _local(dispatcher, "env_pull", args["local"], create=True)
        return _env_access(dispatcher, args, ctx).pull(str(args["remote"]), local, force=bool(args.get("force")))

    return [
        tool_spec(
            "env_ls",
            "List a directory in a cloud environment.",
            {**ENV_TARGET_PROPS, "path": {"type": "string"}},
            ("path",),
            ro,
            h_ls,
        ),
        tool_spec(
            "env_push",
            "Upload a file under the server's file root (chunked, sha256-verified).",
            {**ENV_TARGET_PROPS, "local": {"type": "string"}, "remote": {"type": "string"}},
            ("local", "remote"),
            destructive,
            h_push,
        ),
        tool_spec(
            "env_pull",
            "Download a remote file under the server's file root (chunked, sha256-verified).",
            {
                **ENV_TARGET_PROPS,
                "remote": {"type": "string"},
                "local": {"type": "string"},
                "force": {"type": "boolean"},
            },
            ("remote", "local"),
            destructive,
            h_pull,
        ),
        tool_spec(
            "env_info",
            "Shell and working directory (docker=true adds daemon and disk use).",
            {**ENV_TARGET_PROPS, "docker": {"type": "boolean"}},
            (),
            ro,
            h_info,
        ),
        tool_spec(
            "env_history",
            "Recent direct calls from the local audit log.",
            {"limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 50}},
            (),
            {**ro, "openWorldHint": False},
            h_history,
        ),
    ]
