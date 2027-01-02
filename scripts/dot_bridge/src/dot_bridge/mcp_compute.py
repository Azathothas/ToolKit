# SPDX-License-Identifier: 0BSD
"""MCP tool set `compute`: compute_* tools beside env_*, for agents without a shell.

Every compute_* handler calls the compute CLI's own code through compute_calls, so admission, evidence, error
classification and refusals are the CLI's. Results are the CLI's compute/1 report, compacted: no null fields, check
and route verdicts as booleans, and the next step as an MCP call instead of a command line (verbose=true keeps the
full report on stdio). env_ls, env_push, env_pull, env_info and env_history call the env CLI's EnvAccess verbs.

Error policy. A requested operation (compute_up, compute_extend, compute_down, compute_checkpoint, compute_reap)
that the CLI ends with a nonzero
exit code is an MCP error: a short grant, a degraded admission or pending cleanup all name the effective deadline and
the next step. A read (compute_status, compute_list) is an error only when it is refused; a degraded lease or a
partial inventory is a usable observation, reported with its exit code (and `status: partial` for the inventory).

Ownership. Stdio control uses the local profile. Its views identify profile launches and leases of this session. Over
HTTP the tools need an initialized MCP session (Mcp-Session-Id), and a session reaches only the leases it created:
the name it gave is resolved once, checked, and the action receives that canonical handle. HTTP replies carry an
explicit field list at every level: no profile paths, command lines, audit rows or errors of other sessions.
"""

import hashlib
import json
import re
import shlex

from . import compute_calls, compute_clone, compute_job, compute_lifecycle, compute_replace_gate
from .compute_errors import with_codes
from .errors import GATEWAY_SIGN_IN_TEXT, BridgeError, ValidationError
from .redaction import without_profile

INSTRUCTIONS = (
    "For compute only: leases you drive yourself, with no Dot worker and no model turn, so no model tokens. "
    "Whether container time counts against a quota is not measured. Bridge limits: one draft per configuration, "
    "and one container fork per workspace member for the bridge host's OS user. "
    "compute_up creates a lease (a draft, with a guest by default); compute_exec, compute_job, compute_push and "
    "compute_pull use it; compute_down removes it. env_start(draft=true) gives a lease without SSH; env_stop removes it. "
    "Stop every lease you start."
)
# Mirrored in mcp_stdio.DESTRUCTIVE_GATED_TOOLS: on by default on stdio, HTTP needs --enable-destructive-tools.
DESTRUCTIVE = frozenset(
    {
        "compute_up",
        "compute_replace",
        "compute_clone",
        "compute_exec",
        "compute_job",
        "compute_push",
        "compute_pull",
        "compute_away",
        "compute_extend",
        "compute_down",
        "compute_checkpoint",
        "compute_reap",
        "env_push",
        "env_pull",
    }
)
TOOLS = (
    "compute_up",
    *(("compute_clone",) if compute_clone.OFFERED else ()),
    *(("compute_replace",) if compute_replace_gate.OFFERED else ()),
    "compute_list",
    "compute_status",
    "compute_exec",
    "compute_job",
    "compute_push",
    "compute_pull",
    "compute_back",
    "compute_away",
    "compute_extend",
    "compute_down",
    "compute_checkpoint",
    "compute_reap",
)
ENV_PARITY = ("env_ls", "env_push", "env_pull", "env_info", "env_history")
OPERATIONS = ("compute_up", "compute_extend", "compute_down", "compute_checkpoint", "compute_reap")
ARGV_KEYS = ("ssh_argv", "attach_argv", "recovery_argv", "worker_action_argv", "next_argv")
NEXT_TOOLS = {
    "list": "compute_list",
    "status": "compute_status",
    "ssh": "compute_exec",
    "attach": "compute_exec",
    "extend": "compute_extend",
    "grow": "compute_extend",
    "down": "compute_down",
    "checkpoint": "compute_checkpoint",
    "reap": "compute_reap",
}
FAILED_STATES = ("refused", "pending")
# The only compute/1 fields an HTTP client receives, and the only keys of their nested objects.
HTTP_FIELDS = (
    "schema",
    "state",
    "reason",
    "handle",
    "name",
    "lease_class",
    "capacity",
    "route_requested",
    "route_chosen",
    "route_reason",
    "routes",
    "checks",
    "core_checks",
    "tool_checks",
    "allocated_at",
    "requested_expires_at",
    "service_expires_at",
    "expires_at",
    "observed_at",
    "quiet_until",
    *(name + "_local" for name in compute_lifecycle.STATUS_TIMES),
    "remaining_seconds",
    "lifetime",
    "kept_until",
    "age_seconds",
    "platform_up_seconds",
    "condition",
    "unfit",
    "network_day",
    "download",
    "machine",
    "direct_tailnet",
    "group",
    "restarted",
    "short_grant",
    "retry_after_s",
    "timer",
    "setup",
    "checkpoint",
    "retirement",
    "detail",
    "warning",
    "error_class",
    "cause",
    "guest_end",
    "guest_fetch",
    "guest_fetch_failed",
    "advice",
    "unsaved",
    "disk",
)
HTTP_NESTED = {
    "network_day": ("since", "at", "asked", "failed", "slow", "worst_ms", "codes", "http_bytes", "byte_samples"),
    "capacity": ("profile", "recorded_leases", "partial"),
    "setup": ("state", "exit_code", "timeout_s", "reason", "signal"),
    "timer": ("last_tick", "next_due", "live"),
    "checkpoint": ("sha256", "bytes", "files", "copied_at"),
    "retirement": ("phase", "lease_absent"),
    "guest_end": ("at", "lived_s", "cause", "console", "evidence"),
    "guest_fetch": ("at", "files", "megabytes", "seconds"),
    "guest_fetch_failed": ("at", "detail"),
    "disk": ("before_bytes", "bytes", "most_bytes", "file_system_before_bytes", "file_system_bytes"),
    "machine": (
        "size",
        "cpus",
        "memory_bytes",
        "disk_bytes",
        "disk_used_percent",
        "processes",
        "process_limit",
        "process_percent",
        "kernel",
        "observed_at",
        "observed_seconds_ago",
        "load",
        "cpu_percent",
        "memory_used_percent",
        "disk_free_bytes",
        "disk_full_in_seconds",
        "missed_looks",
    ),
    "restarted": ("at", "count", "detail"),
    "group": ("name", "state"),
}
HTTP_ROW_FIELDS = ("kind", "name", "state", "lease_class", "service_unreachable")
HTTP_HISTORY_FIELDS = (
    "ts",
    "verb",
    "target_kind",
    "ok",
    "error_code",
    "duration_ms",
    "exit_code",
    "bytes",
    "parts",
    "truncated",
)
TEXT_FIELDS = ("detail", "warning", "error")
# Verdict groups: each check reduced to its boolean `ok` (core_checks gate READY; tool_checks gate single commands).
VERDICT_FIELDS = ("routes", "checks", "core_checks", "tool_checks")

LOCAL = {"type": "string", "description": "Below --allowed-file-root. Use /."}
LEASE = {"type": "string", "description": "Handle or name."}
VERBOSE = {"type": "boolean", "description": "Full report."}
TIMEOUT = {"type": "integer", "minimum": 1000, "maximum": compute_calls.MAX_TIMEOUT_MS}


def environments(dispatcher, ctx):
    """The CLI's lease manager for the calling profile."""
    from .env_access import Environments

    bundle = dispatcher._get_clients(ctx.profile_ctx)
    return Environments(ctx.profile_ctx.codex_home, bundle.backend, bundle.asb)


def _owners(dispatcher, home=None):
    if home is not None and getattr(dispatcher, "profiles", None):
        return dispatcher.__dict__.setdefault("_profile_compute_owners", {}).setdefault(home, {})
    return dispatcher.__dict__.setdefault("_compute_owners", {})


def http_owner(dispatcher, ctx):
    """None on stdio. Over HTTP the session scope, refused unless the request belongs to an initialized session."""
    if ctx.http_client is None:
        return None
    scope = dispatcher._env_owner(ctx)
    try:
        parts = json.loads(scope)
    except (TypeError, ValueError):
        return scope  # An opaque scope from an embedding caller names its own session.
    session = parts[1] if isinstance(parts, list) and len(parts) == 2 else None
    if not isinstance(session, str) or not session:
        # The HTTP transport builds [principal, Mcp-Session-Id]; an uninitialized headerless request has none.
        raise BridgeError(
            "Compute and env lease tools over HTTP need an initialized MCP session. Call initialize and send its "
            "Mcp-Session-Id header with every request.",
            code="session_not_found",
        )
    return scope


def visible_leases(dispatcher, ctx, *, home=None):
    """Use the request scope, never the identity of a cached diagnostics team."""
    from .slot_holders import profile_visible_leases

    http = ctx.http_client is not None
    try:
        owner = http_owner(dispatcher, ctx) if http else dispatcher._stdio_owner
    except BridgeError:
        return set()
    home = home or ctx.profile_ctx.codex_home
    handles = set() if http else profile_visible_leases(home)
    with dispatcher._team_lock:
        owners = _owners(dispatcher, home)
        handles.difference_update(h for h, o in owners.items() if o != owner)
        handles.update(h for h, o in owners.items() if o == owner)
        handles.update(
            lease.worker
            for lease in dispatcher._standalone.values()
            if lease.owner == owner and lease.manager.home == home
        )
    return handles


NAME_TAKEN = "The name belongs to a lease that this session does not manage. Choose another name."
SLOT_TAKEN = (
    "The configuration already has a lease that this session does not manage. "
    "Name another configuration or wait for the reservation to clear."
)


def scope_slot_refusal(dispatcher, ctx, manager, report):
    """A session sees the holder of a taken configuration or name only if it may see that lease in its listing."""
    from .slot_holders import unknown_holder, visible_holder

    label = report.get("holder") or {}
    if (
        not label.get("handle")
        or not visible_holder(label, visible_leases(dispatcher, ctx), http=ctx.http_client is not None)["handle"]
    ):
        listing = compute_lifecycle.result(manager.home)["next_argv"]
        detail = SLOT_TAKEN if report["reason"] == "compute_slot_held" else NAME_TAKEN
        report.update(holder=unknown_holder(), detail=detail, next_argv=listing)


def scope_capability_holders(dispatcher, ctx, result):
    from .slot_holders import scoped_quota, visible_holder

    http = ctx.http_client is not None
    owned = visible_leases(dispatcher, ctx)
    slot = result.get("managed_slot", {})
    if "holder" in slot:
        slot["holder"] = visible_holder(slot["holder"], owned, http=http)
    if "quota" in result:
        result["quota"] = scoped_quota(result["quota"], owned, http=http)


def require_http_session(dispatcher, handler):
    """Wrap an env_* handler: over HTTP it runs only inside an initialized MCP session (0.2.0)."""

    def run(args, ctx):
        http_owner(dispatcher, ctx)
        return handler(args, ctx)

    return run


def _authorize(dispatcher, ctx, manager, lease):
    """The name the action receives: as given on stdio, the checked canonical handle over HTTP."""
    owner = http_owner(dispatcher, ctx)
    if owner is None:
        return lease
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
    return handle


def _remember(dispatcher, ctx, report, handle=None):
    owner = http_owner(dispatcher, ctx) or dispatcher._stdio_owner
    handle = handle or report.get("handle")
    if owner is not None and handle:
        with dispatcher._team_lock:
            if report.get("state") == "released":
                _owners(dispatcher, ctx.profile_ctx.codex_home).pop(handle, None)
            else:
                _owners(dispatcher, ctx.profile_ctx.codex_home)[handle] = owner


def remember_candidates(owners, owner, candidates):
    for candidate in candidates:
        handle = candidate.get("handle")
        if not handle or candidate.get("kept") or candidate.get("unconfirmed"):
            continue
        if candidate.get("ended"):
            if owners.get(handle) == owner:
                owners.pop(handle)
        else:
            owners.setdefault(handle, owner)


def detach_compute(dispatcher, scope, *, ending):
    """Session eviction and finalization, under the dispatcher's team lock.

    A session that still owns a compute lease is not evicted for capacity (False). When it ends, its ownership is
    forgotten (True): the lease keeps running under its own timer and TTL, and the compute CLI still reaches it."""
    owners = _owners(dispatcher)
    held = [handle for handle, owner in owners.items() if owner == scope]
    if held and not ending:
        return False
    for handle in held:
        del owners[handle]
    return True


def next_call(argv):
    """The MCP form of a compute/1 next_argv. An MCP call that needs more input names it in `missing`; a step with
    no MCP tool is the command without the launcher and profile path."""
    if not argv:
        return None
    if "compute" in argv:
        at = argv.index("compute")
        verb, rest = argv[at + 1] if len(argv) > at + 1 else "", argv[at + 2 :]
        remote = rest[rest.index("--") + 1 :] if "--" in rest else []
        rest = rest[: rest.index("--")] if "--" in rest else rest
        if verb == "replace" and rest and rest[1:] in ([], ["--end-old"]):
            options = {"unfit": True} if rest[0] == "--unfit" else {"lease": rest[0]}
            if rest[1:]:
                options["end_old"] = True
            return {"tool": "compute_replace", "arguments": options}
        if verb == "up" and "--resume" in rest[:-1]:
            return {"tool": "compute_up", "arguments": {"resume": rest[rest.index("--resume") + 1]}}
        if verb == "job" and rest[:1] in (["list"], ["wait"], ["log"]):
            named = zip(("action", "lease", "name"), (word for word in rest if not word.startswith("-")))
            return {"tool": "compute_job", "arguments": dict(named)}
        tool = NEXT_TOOLS.get(verb)
        if tool and "--ssh-target" not in rest:
            args = {}
            words = iter(rest)
            for word in words:
                if word == "--route":
                    args["route"] = next(words, "auto")
                elif not word.startswith("-") and "lease" not in args:
                    args["lease"] = word
            if tool == "compute_list":
                return {"tool": tool, "arguments": {}}
            step = {"tool": tool, "arguments": {"lease": args.get("lease")}}
            if tool == "compute_exec":
                if args.get("route"):
                    step["arguments"]["route"] = args["route"]
                if remote:
                    step["arguments"]["argv"] = remote
                else:
                    # `compute ssh` opens a shell and `attach` joins tmux main: an MCP caller names the command.
                    step["missing"] = ["argv"]
            if verb == "grow":
                step["arguments"]["disk"] = rest[-1]
            elif tool == "compute_extend" and "--ttl" in rest[:-1]:
                step["arguments"]["ttl"] = rest[rest.index("--ttl") + 1]
            elif tool == "compute_extend":
                step["missing"] = ["ttl"]
            if tool == "compute_down" and "--yes" in rest and "--skip-copy" not in rest:
                step["arguments"]["yes"] = True
            if tool == "compute_down" and "--skip-copy" in rest:
                step["arguments"]["skip_copy"] = True
            if tool == "compute_reap" and "--dry-run" in rest:
                step["arguments"]["dry_run"] = True
            if tool == "compute_reap" and step["arguments"]["lease"] is None:
                del step["arguments"]["lease"]
            return step
        argv = argv[at:]
    else:
        argv = argv[1:]
        if argv[:1] == ["--codex-home"]:
            argv = argv[2:]
    return {"command": shlex.join(["dot_bridge", *argv])}


def _verdicts(group, nested=False):
    """Booleans for a verdict group. A nested group without `ok` (checks.tool_tls) keeps its members' verdicts."""
    if not isinstance(group, dict):
        return group
    return {
        k: (v.get("ok") if "ok" in v else _verdicts(v, True)) if isinstance(v, dict) else v
        for k, v in group.items()
        if isinstance(v, dict) or not nested
    }


def _tool_warning(report):
    """Render the CLI's lease warnings for display only. Structured steps still come from next_argv."""
    text = report["warning"]
    if "dot_bridge compute " not in text:
        return text
    for lease in (report.get("handle"), report.get("name")):
        if not lease:
            continue
        quoted = json.dumps(lease)
        text = text.replace(f"dot_bridge compute up --resume {lease}", f"compute_up(resume={quoted})")
        text = text.replace(f"dot_bridge compute replace {lease}", f"compute_replace(lease={quoted})")
        text = text.replace(f"dot_bridge compute checkpoint {lease}", f"compute_checkpoint(lease={quoted})")
        for verb, option, field in (("extend", "--ttl ", "ttl"), ("keep", "--for ", "keep"), ("grow", "", "disk")):
            prefix = f"dot_bridge compute {verb} {lease} {option}"
            text = re.sub(
                re.escape(prefix) + r"([0-9]+[smhd]?)\b",
                lambda m: f'compute_extend(lease={quoted}, {field}="{m[1]}")',
                text,
            )
    return text


def _http_project(out):
    """Explicit HTTP fields at every level."""
    kept = {}
    for key in HTTP_FIELDS:
        value = out.get(key)
        if value in (None, {}, [], ""):
            continue
        if key == "warning" and isinstance(value, str):
            from .compute_switch import TEXT

            value = _tool_warning(out).replace(TEXT, "Connections are off. Ask the gateway operator to enable them.")
        elif key == "download":
            transfer = {k: value[k] for k in ("at", "bytes", "seconds", "state", "code", "mb_s") if k in value}
            if comparison := value.get("comparison"):
                transfer["comparison"] = {
                    k: comparison[k]
                    for k in ("median_mb_s", "machines", "scope", "outage", "failed")
                    if k in comparison
                }
            value = transfer
        elif key == "unfit":
            causes = value.get("causes", {})
            value = {
                "since": value["since"],
                "causes": {
                    name: {k: causes[name][k] for k in keys if k in causes[name]}
                    for name, keys in (
                        ("slow", ("seconds", "ratio", "at", "since")),
                        ("download", ("at", "since", "looks", "mb_s", "median_mb_s", "machines", "scope")),
                        ("network", ("failed", "asked", "slow", "affected", "since", "until", "window_s", "witness")),
                    )
                    if name in causes
                },
            }
        elif key in VERDICT_FIELDS:
            value = _verdicts(value)
        elif key in HTTP_NESTED:
            value = {k: value[k] for k in HTTP_NESTED[key] if isinstance(value, dict) and k in value} or None
            if value is None:
                continue
        kept[key] = value
    # HTTP has already scoped this lease to the session. Never copy profile or peer metadata.
    label = out.get("holder") or {}
    if kept.get("handle") and label.get("handle") == kept["handle"] and label.get("kind") in ("draft", "fork"):
        kept["holder"] = dict(handle=kept["handle"], profile="current", kind=label["kind"])
    elif out.get("holder"):
        from .slot_holders import unknown_holder

        kept["holder"] = unknown_holder()
    return kept


def compact(report, code, *, verbose=False, http=False, operation=False):
    """The compute/1 report without nulls, with booleans for verdicts and an MCP next step (see the error policy)."""
    step = next_call(report.get("next_argv"))
    operator_step = http and step and "command" in step
    if http:
        out = _http_project(report)
        if isinstance(out.get("detail"), str):
            out["detail"] = without_profile(out["detail"])
        if operator_step:
            step = None
            reason = out.get("reason") or "compute"
            out["detail"] = f"The next step for {reason} requires local access. Ask the gateway operator to continue."
        if out.get("reason") in GATEWAY_SIGN_IN_TEXT:
            out["detail"] = GATEWAY_SIGN_IN_TEXT[out["reason"]]
    else:
        out = dict(report)
        if isinstance(out.get("warning"), str):
            out["warning"] = _tool_warning(report)
        if not verbose:
            out.pop("profile", None)
            for key in ARGV_KEYS:
                out.pop(key, None)
            out = {k: v for k, v in out.items() if v not in (None, {}, [], "")}
            for key in VERDICT_FIELDS:
                if key in out:
                    out[key] = _verdicts(out[key])
            if isinstance(out.get("results"), list):
                # compute_reap without a lease: one compact report per reconciled lease.
                out["results"] = [compact(item, 0) for item in out["results"] if isinstance(item, dict)]
                for item in out["results"]:
                    item.pop("exit_code", None)
    for key in TEXT_FIELDS:
        if isinstance(out.get(key), str):
            out[key] = compute_calls.scrub(out[key])
    if step:
        out["next"] = step
    out["exit_code"] = code
    failed = out.get("state") in FAILED_STATES or code == 2 or (operation and code != 0)
    if failed:
        reason = out.get("reason") or "compute_refused"
        message = out.get("detail") or f"compute refused: {reason}."
        if operation and out.get("state") not in FAILED_STATES:
            # The lease exists but the requested operation is incomplete: name the deadline that now applies.
            deadline = out.get("expires_at") or out.get("service_expires_at")
            message = f"The requested operation is incomplete ({reason})." + (
                f" The lease now expires at {deadline}." if deadline else ""
            )
            if operator_step:
                message += " " + out["detail"]
            elif step:
                message += " Next: " + (step.get("command") or step["tool"]) + "."
        out.update(error=compute_calls.scrub(message), code=reason, error_code=reason)
    return out


def _stdio_inventory(report, rows, owned):
    from .slot_holders import unknown_holder

    hidden = {r["name"] for r in rows if r.get("kind") == "lease" and r.get("name") not in owned}
    visible = []
    occupied = []
    for row in rows:
        if row.get("kind") in ("lease", "environment", "fork", "draft") and row.get("name") in hidden:
            continue
        label = row.get("holder") or {}
        if row.get("kind") == "slot":
            private = label.get("kind") in ("draft", "fork") and label.get("handle") not in owned
            if private or row.get("owner") in hidden or hidden.intersection(row.get("action_argv") or ()):
                name = row["name"] if row.get("name") in ("profile", "account") else "draft"
                row = dict(kind="slot", name=name, state=row.get("state"), holder=unknown_holder())
            if row.get("holder"):
                occupied.append(dict(state=row.get("state"), holder=row["holder"]))
        visible.append(row)
    from .compute_disturbance import contract_summary

    out = dict(report)
    if "previous_reservations" in out:
        out["previous_reservations"] = [
            item
            for item in out["previous_reservations"]
            if item["holder"]["kind"] == "worker" or item["holder"]["handle"] in owned
        ]
    out.pop("service_drift", None)
    out.update(contract_summary(visible))
    if not any(r.get("service_unreachable") for r in visible):
        out.pop("disturbance", None)
    for key in ("errors", "error_classes"):
        if isinstance(out.get(key), dict):
            out[key] = {
                k: v
                for k, v in out[key].items()
                if not (k.startswith(("lease ", "configuration ownership ")) and k.rsplit(" ", 1)[-1] not in owned)
            }
    if hidden or visible != rows:
        out.update(hidden_count=len(rows) - len(visible), error_count=len(report.get("errors") or {}))
        if occupied:
            out["occupied_slots"] = occupied
    return out, visible


def _listing(report, code, *, verbose, http, owned, scope_stdio=False):
    from .owned_compute import EXTERNAL_LEASE

    rows = report.get("resources", [])
    if http:
        # Only this session's leases, only listed fields; profile-wide errors become a count.
        kept = [r for r in rows if r.get("kind") == "lease" and r.get("name") in owned]
        out = {
            "status": report.get("status"),
            "coverage": {k: v for k, v in (report.get("coverage") or {}).items() if k == "requested"},
            "resources": [
                {
                    **{k: r[k] for k in HTTP_ROW_FIELDS if r.get(k) is not None},
                    **({"managed_here": False, "reason": EXTERNAL_LEASE} if r.get("managed_here") is False else {}),
                    **({"compute": _http_project(r["compute"])} if isinstance(r.get("compute"), dict) else {}),
                }
                for r in kept
            ],
            "error_count": len(report.get("errors") or {}),
        }
        from .compute_disturbance import contract_summary

        out.update(contract_summary(kept))
        if report.get("disturbance") and any(r.get("service_unreachable") for r in kept):
            out["disturbance"] = report["disturbance"]
        if report.get("sign_in"):
            out["detail"] = GATEWAY_SIGN_IN_TEXT["reauth_required"]
        from .slot_holders import visible_holder

        occupied = []
        for row in rows:
            if row.get("kind") != "slot" or not row.get("holder"):
                continue
            occupied.append(dict(state=row.get("state"), holder=visible_holder(row["holder"], owned, http=True)))
        if occupied:
            out["occupied_slots"] = occupied
        hidden = len(rows) - len(kept)
        if hidden:
            out["hidden_count"] = hidden
    else:
        if scope_stdio:
            report, rows = _stdio_inventory(report, rows, owned)
        if not verbose:
            rows = [
                {
                    **{
                        k: r[k]
                        for k in (
                            "kind",
                            "name",
                            "state",
                            "holder",
                            "service_unreachable",
                            "acquired_at",
                            "owner_liveness",
                            "inspect_command",
                            "reservation_command",
                        )
                        if r.get(k) is not None
                    },
                    **({"managed_here": False, "reason": r["reason"]} if r.get("managed_here") is False else {}),
                    **({"reason": r["reason"]} if r["kind"] == "ended_machine" else {}),
                    **({"compute": compact(r["compute"], 0)} if isinstance(r.get("compute"), dict) else {}),
                }
                for r in rows
            ]
            for row in rows:
                row.get("compute", {}).pop("exit_code", None)
        out = {k: v for k, v in report.items() if k != "resources" and (verbose or v not in (None, {}, []))}
        out["resources"] = rows
    out.update(count=len(out["resources"]), exit_code=code)
    causes = set((report.get("errors") or {}).values())
    if code and causes and causes <= {"auth_error", "reauth_required"}:
        cause = "reauth_required" if "reauth_required" in causes else "auth_error"
        step = "Run dot_bridge doctor on the gateway." if http else "Run dot_bridge doctor for this profile."
        out.update(
            code=cause,
            error_code=cause,
            error="Inventory sign-in failed. " + step,
            next_call={"command": "dot_bridge doctor"},
        )
    return out


def _local(dispatcher, ctx, tool, path, *, create=False):
    from .workspace_path import checked_path

    root = dispatcher._require_file_root(tool, ctx)
    try:
        return checked_path(root, path, create=create)
    except (OSError, ValueError, TypeError) as exc:
        if ctx.http_client is not None:
            raise ValidationError("local must be a relative path with / under the server file root.") from exc
        raise ValidationError(
            f"local must be a relative path with / under the server file root {root} (--allowed-file-root)."
        ) from exc


def compute_tool_specs(dispatcher, tool_spec, ro, destructive):
    """The compute_* tools. Each calls the same compute_calls entry point as its CLI command."""
    write = {**destructive, "destructiveHint": False}

    def target(args, ctx, field="lease", *, use=False):
        """The lease manager, and the name the action receives (checked and canonical over HTTP). `use`: work goes to
        this machine, so a spare one of `compute up --count` is kept from now on."""
        http_owner(dispatcher, ctx)
        m = environments(dispatcher, ctx)
        lease = _authorize(dispatcher, ctx, m, args[field]) if args.get(field) else args.get(field)
        if use and lease:
            from .compute_fleet_mark import take

            take(m, [lease])
        return m, lease

    def draft_hint(handler, env_tool):
        def run(args, ctx):
            owner = dispatcher._env_owner(ctx)
            worker = args.get("lease") or args.get("resume")
            with dispatcher._team_lock:
                lease = dispatcher._standalone.get(dispatcher._lease_key(ctx, worker))
            if lease and lease.owner == owner and lease.manager.home == ctx.profile_ctx.codex_home:
                row = lease.manager.record(worker)
                if row and row.get("mode") == "draft" and "compute" not in row:
                    fields = {
                        "env_exec": ("argv", "timeout_ms", "output_bytes_cap"),
                        "env_push": ("local", "remote"),
                        "env_pull": ("local", "remote", "force"),
                    }
                    target_tool = "env_status" if env_tool == "env_exec" and not args.get("argv") else env_tool
                    params = {k: args[k] for k in fields.get(target_tool, ()) if k in args}
                    return {
                        "schema": "compute/1",
                        "state": "refused",
                        "code": "env_draft",
                        "reason": "env_draft",
                        "error_code": "env_draft",
                        "exit_code": 1,
                        "error": f"This is an env draft. Use {target_tool}.",
                        "next": {"tool": target_tool, "arguments": {"worker": worker, **params}},
                    }
            return handler(args, ctx)

        return run

    def finish(name, args, ctx, report, code, handle=None):
        if isinstance(report, dict) and report.get("schema") == "compute/1":
            if ctx.http_client is not None or (name == "compute_up" and not args.get("resume")):
                _remember(dispatcher, ctx, report, handle)
            elif report.get("state") == "released":
                with dispatcher._team_lock:
                    _owners(dispatcher, ctx.profile_ctx.codex_home).pop(report.get("handle"), None)
            return compact(
                report,
                code,
                verbose=bool(args.get("verbose")),
                http=ctx.http_client is not None,
                operation=name in OPERATIONS,
            )
        return with_codes(report, code, name.removeprefix("compute_"))

    def h_up(args, ctx):
        m, resume = target(args, ctx, "resume")
        setup = None
        timeout = args.get("setup_timeout")
        if timeout is not None:
            if "setup" not in args:
                raise ValidationError("setup_timeout needs a setup file.")
            compute_job.seconds_of(timeout)
        if "setup" in args:
            if resume and ctx.http_client is None:
                visible_target(m, resume, visible_leases(dispatcher, ctx))
            path = _local(dispatcher, ctx, "compute_up", args["setup"])
            try:
                setup = compute_job.setup_script(path)
            except ValidationError:
                raise ValidationError(
                    "Choose a readable, nonblank setup script of at most 1 MiB without NUL bytes."
                ) from None
        if group := args.get("group"):
            from .compute_group import only_own

            by = hashlib.sha256((http_owner(dispatcher, ctx) or dispatcher._stdio_owner).encode()).hexdigest()[:16]
            only_own(m, group, visible_leases(dispatcher, ctx), by)
        tailnet = {"persistent": True, "ephemeral": False}.get(args.get("tailnet"))
        report, code = compute_calls.up(
            m,
            resume=resume,
            session_bound=True,
            **({"profile_routing": True} if dispatcher.profiles else {}),
            config_name=args.get("compute_configuration"),
            name=args.get("name"),
            net=args.get("net"),
            via=args.get("via"),
            no_fallback=args.get("no_fallback", False),
            size=args.get("size"),
            ram_percent=args.get("ram_percent"),
            persistent_tailnet=tailnet,
            plain=args.get("plain"),
            ttl=args.get("ttl"),
            keep=True if args.get("keep") == "on" else args.get("keep"),
            output=args.get("outputs"),
            route=args.get("route"),
            group=group,
            group_by=by if group else None,
        )
        if setup is not None and not code and report.get("state") == "ready":
            handle = report["handle"]
            from .compute_admission import prefix
            from .compute_fleet_mark import take

            if resume:
                take(m, [handle])
            else:
                _remember(dispatcher, ctx, report, handle)
            try:
                job = compute_job.setup(m, handle, path.name, setup, timeout=timeout)
            except BridgeError as exc:
                job = {
                    "state": "not_started" if exc.code in compute_job.SETUP_NOT_STARTED else "unknown",
                    "reason": exc.code,
                }
            report["setup"] = {key: job[key] for key in HTTP_NESTED["setup"] if key in job}
            if job.get("exit_code") == 0 and job.get("detail"):
                report.setdefault("detail", job["detail"])  # It ran before, for example, and not now.
            if job.get("exit_code") != 0:
                code = 1
                ended = "exit_code" in job
                detail = f"Setup exited {job['exit_code']}." if ended else "The setup result was not confirmed."
                if job.get("state") == "not_started":
                    detail = "Setup did not start."
                if job.get("reason") == "setup_superseded" and job.get("current_digest"):
                    detail = (
                        f"Setup did not start. The machine accepted a newer setup (SHA-256 {job['current_digest']})."
                    )
                report.update(
                    reason=job.get("reason", "job_failed"),
                    detail=detail,
                    next_argv=[*prefix(m), "job", "log" if ended else "list", handle],
                )
                if ended:
                    report["next_argv"].append("setup")
        if report.get("reason") in ("compute_slot_held", "compute_name_taken"):
            scope_slot_refusal(dispatcher, ctx, m, report)
        if report.get("reason") in ("compute_slot_held", "cloud_env_capacity") or (
            report.get("reason") == "cloud_env_busy" and not report.get("handle")
        ):
            from .compute_capacity import explain

            profiles = (
                {p.codex_home: label for label, p in dispatcher.profiles.items()} if ctx.http_client is None else {}
            )
            profiles.setdefault(m.home, ctx.profile_ctx.name if ctx.http_client is None else "current")
            explain(m, report, profiles=profiles)
        return finish("compute_up", args, ctx, report, code, resume)

    def h_list(args, ctx):
        owner = http_owner(dispatcher, ctx)
        report, code = compute_calls.inventory(environments(dispatcher, ctx), offline=bool(args.get("offline")))
        owned = visible_leases(dispatcher, ctx)
        out = _listing(
            report,
            code,
            verbose=bool(args.get("verbose")),
            http=owner is not None,
            owned=owned,
            scope_stdio=owner is None,
        )
        if dispatcher.tool_set == "compute" and owner is None:
            # This set has no bridge_capabilities, and compute_push needs a path below this folder.
            out["file_root"] = str(dispatcher.allowed_file_root) if dispatcher.allowed_file_root else None
        return out

    def visible_target(m, lease, owned):
        from .compute_session import resolve_handle

        try:
            handle = resolve_handle(m, lease)
        except BridgeError:
            return lease
        if handle not in owned and m.record(handle) is not None:
            raise BridgeError("Unknown compute lease in this session.", code="unknown_id")
        return handle

    def h_status(args, ctx):
        m, lease = target(args, ctx)
        if ctx.http_client is None:
            lease = visible_target(m, lease, visible_leases(dispatcher, ctx))
        report, code = compute_calls.status(m, lease)
        return finish("compute_status", args, ctx, report, code, lease)

    def h_exec(args, ctx):
        m, lease = target(args, ctx, use=True)
        report, code = compute_calls.run(
            m,
            lease,
            args.get("argv"),
            route=args.get("route", "auto"),
            timeout_ms=args.get("timeout_ms"),
            output_bytes_cap=args.get("output_bytes_cap"),
        )
        return finish("compute_exec", args, ctx, report, code, lease)

    def h_job(args, ctx):
        m, lease = target(args, ctx, use=args.get("action") == "start")
        picked = {k: args[k] for k in ("argv", "name", "since", "timeout_s", "id", "request_id") if k in args}
        report, code = compute_job.tool(m, lease, args["action"], directory=args.get("cwd"), **picked)
        if ctx.http_client is not None and report.get("reason") == "start_unconfirmed":
            report.pop("next_argv", None)  # The session already has a compute_job list call.
        return finish("compute_job", args, ctx, report, code, lease)

    job_with_hint = draft_hint(h_job, "env_exec")

    def job_request(args, ctx):
        if args.get("action") == "wait":
            with compute_job.wait_budget(args.get("timeout_s", compute_job.WAIT_S)):
                return job_with_hint(args, ctx)
        return job_with_hint(args, ctx)

    def h_push(args, ctx):
        m, lease = target(args, ctx, use=True)
        local = _local(dispatcher, ctx, "compute_push", args["local"])
        report, code = compute_calls.push(
            m, lease, local, args["remote"], route=args.get("route", "auto"), timeout_ms=args.get("timeout_ms")
        )
        return finish("compute_push", args, ctx, report, code, lease)

    def h_pull(args, ctx):
        m, lease = target(args, ctx, use=True)
        local = _local(dispatcher, ctx, "compute_pull", args["local"], create=True)
        report, code = compute_calls.pull(
            m,
            lease,
            args["remote"],
            local,
            force=bool(args.get("force")),
            route=args.get("route", "auto"),
            timeout_ms=args.get("timeout_ms"),
        )
        return finish("compute_pull", args, ctx, report, code, lease)

    def h_back(args, ctx):
        from .compute_back import back

        http_owner(dispatcher, ctx)
        report = back(
            ctx.profile_ctx, None, manager=environments(dispatcher, ctx), visible=visible_leases(dispatcher, ctx)
        )
        if report["exit_code"]:
            report["error"] = "Some leases could not be checked. Call compute_list."
        return report

    def h_away(args, ctx):
        from .compute_away import away

        http = http_owner(dispatcher, ctx) is not None
        report = away(
            ctx.profile_ctx,
            None,
            args.get("until"),
            test=args.get("test"),
            cancel=ctx.cancel_event,
            manager=environments(dispatcher, ctx),
            visible=visible_leases(dispatcher, ctx),
            http=http,
        )
        if report["exit_code"]:
            report["error"] = report.get("summary", "Some leases could not be checked. Call compute_list.")
        return report

    def h_extend(args, ctx):
        m, lease = target(args, ctx, use=True)
        if sum(bool(args.get(name)) for name in ("ttl", "keep", "disk")) != 1:
            raise ValidationError("compute_extend needs one of ttl, keep and disk.")
        if args.get("disk"):
            report, code = compute_calls.grow(m, lease, args["disk"])
        elif args.get("keep"):
            report, code = compute_calls.keep(m, lease, args["keep"])
        else:
            report, code = compute_calls.extend(m, lease, args["ttl"])
        return finish("compute_extend", args, ctx, report, code, lease)

    def h_checkpoint(args, ctx):
        m, lease = target(args, ctx, use=True)
        report, code = compute_calls.checkpoint(m, lease)
        return finish("compute_checkpoint", args, ctx, report, code, lease)

    def h_reap(args, ctx):
        if ctx.http_client is not None and not args.get("lease"):
            raise ValidationError("Over HTTP compute_reap needs the lease of this session to reconcile.")
        m, lease = target(args, ctx)
        owned = visible_leases(dispatcher, ctx) if ctx.http_client is None else None
        if owned is not None and lease:
            lease = visible_target(m, lease, owned)
        report, code = compute_calls.reap(m, lease, dry_run=bool(args.get("dry_run")), visible=owned)
        return finish("compute_reap", args, ctx, report, code, lease)

    def check_candidate_purchases(handler):
        def call(args, ctx):
            shares = getattr(dispatcher, "gateway_shares", None)
            if (
                not shares
                or ctx.http_client is None
                or not args.get("yes")
                or args.get("dry_run")
                or args.get("cancel")
            ):
                return handler(args, ctx)
            from .compute_replace_candidates import purchase_check

            def check():
                if refusal := shares.paused(ctx.profile_ctx.name, "both"):
                    raise refusal

            token = purchase_check.set(check)
            try:
                return handler(args, ctx)
            finally:
                purchase_check.reset(token)

        return call

    @check_candidate_purchases
    def h_replace(args, ctx):
        from .compute_replace import command

        if bool(args.get("lease")) == bool(args.get("unfit")) or args.get("lease") == "--unfit":
            raise ValidationError("Choose a lease or set unfit to true.")
        owner = http_owner(dispatcher, ctx) or dispatcher._stdio_owner
        manager = environments(dispatcher, ctx)
        visible = visible_leases(dispatcher, ctx)
        handle = (args.get("lease") or "").removesuffix(".dbr")
        if handle not in visible and re.fullmatch("env-[0-9a-f]{32}", handle):
            receipt = manager.released_status(handle, owner=owner, include_profile=ctx.http_client is None)
            if receipt and receipt.get("replacement_template"):
                visible.add(handle)
        report, code = command(
            manager,
            args.get("lease") or "--unfit",
            trial=args.get("trial"),
            dry_run=bool(args.get("dry_run")),
            expect=args.get("expect", []),
            inputs=args.get("inputs", []),
            end_old=args.get("end_old") is True,
            yes=args.get("yes") is True,
            visible=visible,
            scope=hashlib.sha256(owner.encode()).hexdigest(),
        )
        for machine in report["machines"]:
            with dispatcher._team_lock:
                owners = _owners(dispatcher, ctx.profile_ctx.codex_home)
                remember_candidates(owners, owner, machine["candidates"])
                if (
                    machine["state"] == "replaced"
                    and not machine.get("source_retained")
                    and owners.get(machine["source"]) == owner
                ):
                    owners.pop(machine["source"])
            if argv := machine.pop("next_argv", None):
                machine["next"] = next_call(argv)
        if code:
            reason = next(m for m in report["machines"] if m.get("reason"))
            report.update(error=reason["detail"], code=reason["reason"], exit_code=code)
        return report

    def h_down(args, ctx):
        m, lease = target(args, ctx)
        if hasattr(m, "compute_release_owners"):
            with dispatcher._team_lock:
                m.compute_release_owners = _owners(dispatcher, ctx.profile_ctx.codex_home).copy()
        steps = [0]

        def progress(message):
            steps[0] += 1
            message = message if ctx.http_client is None else without_profile(message)
            ctx.emit_progress(steps[0], None, compute_calls.scrub(message))

        report, code = compute_calls.down(
            m,
            lease,
            progress,
            yes=bool(args.get("yes")) and not args.get("skip_copy", False),
            skip_copy=bool(args.get("skip_copy")),
            show_copy_destinations=ctx.http_client is None,
        )
        if args.get("skip_copy") and not code:
            warning = "Retired without a final copy of the outputs. Files without a checkpoint may be lost."
            report["warning"] = " ".join(filter(None, (report.get("warning"), warning)))
        return finish("compute_down", args, ctx, report, code, lease)

    route = {"type": "string", "enum": list(compute_calls.ROUTES), "default": "auto"}
    specs = [
        tool_spec(
            "compute_up",
            "Lease a draft with a guest and verify SSH. No model turn. resume rechecks. compute_down removes it.",
            {
                "compute_configuration": {"type": "string", "description": "Name."},
                "name": {"type": "string", "description": "dev gives dev.dbr."},
                "plain": {"type": "boolean", "description": "No guest."},
                "net": {"type": "string", "enum": ["passt", "podnet"]},
                "via": {"type": "string", "enum": ["warp", "out"]},
                "no_fallback": {"type": "boolean"},
                "size": {"type": "string", "description": "Like 4v24g53d."},
                "ram_percent": {"type": "integer", "enum": [80, 90]},
                "tailnet": {"type": "string", "enum": ["persistent", "ephemeral"]},
                "ttl": {"type": "string", "default": "2h"},
                "keep": {"type": "string", "description": "Auto-renew: 48h or on."},
                "outputs": {"type": "array", "items": {"type": "string"}, "description": "Checkpoint paths."},
                "route": {**route, "enum": ["auto", "portal", "tailnet"]},
                "group": {"type": "string", "description": "ssh NAME among its leases."},
                "resume": LEASE,
                "setup": {**LOCAL, "description": "Setup script below the server file root."},
                "setup_timeout": {
                    "type": "string",
                    "description": "Setup time limit, e.g. 10m. Default unlimited.",
                },
                "verbose": VERBOSE,
            },
            (),
            destructive,
            draft_hint(h_up, "env_status"),
        ),
        tool_spec(
            "compute_replace",
            "Preview replacement of one lease or the unfit leases. Set yes after review. The original stays until expiry unless end_old is true.",
            {
                "lease": LEASE,
                "unfit": {"type": "boolean"},
                "end_old": {"type": "boolean"},
                "yes": {"type": "boolean"},
                "dry_run": {"type": "boolean", "description": "Preview access handover without leasing candidates."},
                "trial": {"type": "string"},
                "inputs": {"type": "array", "items": {"type": "string"}},
                "expect": {"type": "array", "items": {"type": "string"}},
            },
            (),
            destructive,
            h_replace,
        ),
        tool_spec(
            "compute_list",
            "List profile leases, cloud resources and bridge records.",
            {"offline": {"type": "boolean", "description": "Local records only."}, "verbose": VERBOSE},
            (),
            ro,
            h_list,
        ),
        tool_spec(
            "compute_status",
            "Live proof, routes, checks, deadline and next step of a lease.",
            {"lease": LEASE, "verbose": VERBOSE},
            ("lease",),
            ro,
            draft_hint(h_status, "env_status"),
        ),
        tool_spec(
            "compute_exec",
            "Run argv in a lease over SSH. Returns exit_code, stdout, stderr (capped).",
            {
                "lease": LEASE,
                "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "route": route,
                "timeout_ms": TIMEOUT,
                "output_bytes_cap": {"type": "integer", "minimum": 1, "maximum": compute_calls.MAX_OUTPUT_CAP},
            },
            ("lease", "argv"),
            destructive,
            draft_hint(h_exec, "env_exec"),
        ),
        tool_spec(
            "compute_job",
            "Lease jobs: start, list, log, wait, stop. Follow next for the same run.",
            {
                "lease": LEASE,
                "action": {"type": "string", "enum": ["start", "list", "log", "wait", "stop"]},
                "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1, "description": "For start."},
                "cwd": {"type": "string", "description": "For start."},
                "name": {"type": "string", "description": "Job."},
                "request_id": {
                    "type": "string",
                    "pattern": "^[0-9a-f]{32}$",
                    "description": "For start retries.",
                },
                "id": {"type": "string", "pattern": "^[0-9a-f]{8}$"},
                "since": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Log: next_since.",
                },
                "timeout_s": {"type": "integer", "minimum": 1, "maximum": 120, "default": compute_job.WAIT_S},
            },
            ("lease", "action"),
            destructive,
            job_request,
        ),
        tool_spec(
            "compute_push",
            "Upload to the lease and verify SHA-256.",
            {
                "lease": LEASE,
                "local": LOCAL,
                "remote": {"type": "string"},
                "route": route,
                "timeout_ms": TIMEOUT,
            },
            ("lease", "local", "remote"),
            destructive,
            draft_hint(h_push, "env_push"),
        ),
        tool_spec(
            "compute_pull",
            "Download from the lease and verify SHA-256.",
            {
                "lease": LEASE,
                "remote": {"type": "string"},
                "local": LOCAL,
                "force": {"type": "boolean"},
                "route": route,
                "timeout_ms": TIMEOUT,
            },
            ("lease", "remote", "local"),
            destructive,
            draft_hint(h_pull, "env_pull"),
        ),
        tool_spec("compute_back", "Lease changes and job exits since timer pass.", {}, (), ro, h_back),
        tool_spec(
            "compute_away",
            "Renew visible leases to maximum and check work.",
            {
                "until": {"type": "string", "description": "ISO time."},
                "test": {
                    "type": "string",
                    "description": "Pause renewals, for example 10m, and report. Leases can expire.",
                },
            },
            (),
            destructive,
            h_away,
        ),
        tool_spec(
            "compute_extend",
            "Extend to ttl from now, keep renewed, or grow the guest disk.",
            {
                "lease": LEASE,
                "ttl": {"type": "string", "description": "Like 90m."},
                "keep": {"type": "string", "description": "48h, ISO time, on or off."},
                "disk": {"type": "string", "description": "New size in GB."},
                "verbose": VERBOSE,
            },
            ("lease",),
            write,
            draft_hint(h_extend, "env_status"),
        ),
        tool_spec(
            "compute_down",
            "Copy the outputs and end the lease. Unsaved work needs yes.",
            {
                "lease": LEASE,
                "yes": {"type": "boolean", "description": "Stop anyway."},
                "skip_copy": {
                    "type": "boolean",
                    "description": "Skip the final output copy. Unsaved or unknown work blocks this even with yes. Files without a checkpoint are lost.",
                },
                "verbose": VERBOSE,
            },
            ("lease",),
            destructive,
            draft_hint(h_down, "env_stop"),
        ),
        tool_spec(
            "compute_checkpoint",
            "Copy the outputs to the profile as a verified ZIP.",
            {"lease": LEASE, "verbose": VERBOSE},
            ("lease",),
            destructive,
            draft_hint(h_checkpoint, "env_status"),
        ),
        tool_spec(
            "compute_reap",
            "Finish pending cleanup of one lease (stdio, no lease: of all).",
            {"lease": LEASE, "dry_run": {"type": "boolean"}, "verbose": VERBOSE},
            (),
            destructive,
            draft_hint(h_reap, "env_status"),
        ),
    ]
    if compute_clone.OFFERED:

        @check_candidate_purchases
        def h_clone(args, ctx):
            owner = http_owner(dispatcher, ctx)
            paid = args.get("cancel") is True or args.get("yes") is True and not args.get("dry_run")
            manager = environments(dispatcher, ctx)
            # A lost handover reply can leave the new alias outside the HTTP owner map.
            # execute checks the original source and journal scope under lock before any mutation.
            lease = args["lease"] if paid else _authorize(dispatcher, ctx, manager, args["lease"])
            via = _authorize(dispatcher, ctx, manager, args["via"]) if args.get("via") else None
            reference = _authorize(dispatcher, ctx, manager, args["compare_to"]) if args.get("compare_to") else None
            report, _ = compute_clone.command(
                manager,
                lease,
                name=args.get("name"),
                dry_run=bool(args.get("dry_run")),
                with_secrets=args.get("with_secrets") is True,
                compare_to=reference,
                via=via,
                yes=args.get("yes") is True,
                cancel=args.get("cancel") is True,
                cancel_handle=args.get("cancel_handle"),
                scope=hashlib.sha256(owner.encode()).hexdigest() if owner else None,
                visible=visible_leases(dispatcher, ctx) if owner and paid else None,
            )
            if paid and report.get("candidates"):
                with dispatcher._team_lock:
                    owners = _owners(dispatcher, ctx.profile_ctx.codex_home)
                    remember_candidates(owners, owner or dispatcher._stdio_owner, report["candidates"])
            return report if args.get("full") is True else compute_clone.summary(report)

        specs.append(
            tool_spec(
                "compute_clone",
                "Preview or cancel a clone. yes buys four candidates or resumes. full shows all rows.",
                {
                    "lease": LEASE,
                    "compare_to": LEASE,
                    "via": LEASE,
                    "name": {"type": "string"},
                    "yes": {"type": "boolean"},
                    "cancel": {"type": "boolean"},
                    "dry_run": {"type": "boolean"},
                    "cancel_handle": {
                        "type": "string",
                        "description": "Discard this published clone including new work.",
                    },
                    "full": {"type": "boolean"},
                    "with_secrets": {"type": "boolean"},
                },
                ("lease",),
                destructive,
                h_clone,
            )
        )
    return [s for s in specs if compute_replace_gate.OFFERED or s.name != "compute_replace"]


def _history(dispatcher, ctx, limit):
    """The audit tail; over HTTP only this session's env leases, with listed fields."""
    from .env_access import _sha, history

    owner = http_owner(dispatcher, ctx)
    if owner is None:
        return history(ctx.profile_ctx.codex_home, limit)
    with dispatcher._team_lock:
        mine = {_sha(worker) for worker, lease in dispatcher._standalone.items() if lease.owner == owner}
    rows = [
        {k: row[k] for k in HTTP_HISTORY_FIELDS if k in row}
        for row in history(ctx.profile_ctx.codex_home, 1000)["entries"]
        if row.get("worker_hash") in mine
    ][-limit:]
    return {"entries": rows, "count": len(rows)}


def env_parity_specs(dispatcher, tool_spec, ro, destructive):
    """env_ls, env_push, env_pull, env_info and env_history: the env CLI verbs of the same names."""
    from .mcp_stdio import ENV_TARGET_PROPS, _env_access

    def access(args, ctx):
        http_owner(dispatcher, ctx)
        return _env_access(dispatcher, args, ctx)

    def h_ls(args, ctx):
        return access(args, ctx).ls(str(args["path"]))

    def h_info(args, ctx):
        return access(args, ctx).info(docker=bool(args.get("docker")), docker_context=args.get("docker_context"))

    def h_history(args, ctx):
        return _history(dispatcher, ctx, int(args.get("limit", 50)))

    def h_push(args, ctx):
        local = _local(dispatcher, ctx, "env_push", args["local"])
        return access(args, ctx).push(local, str(args["remote"]))

    def h_pull(args, ctx):
        local = _local(dispatcher, ctx, "env_pull", args["local"], create=True)
        return access(args, ctx).pull(str(args["remote"]), local, force=bool(args.get("force")))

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
            "Upload in chunks and verify SHA-256.",
            {**ENV_TARGET_PROPS, "local": LOCAL, "remote": {"type": "string"}},
            ("local", "remote"),
            destructive,
            h_push,
        ),
        tool_spec(
            "env_pull",
            "Download in chunks and verify SHA-256.",
            {
                **ENV_TARGET_PROPS,
                "remote": {"type": "string"},
                "local": LOCAL,
                "force": {"type": "boolean"},
            },
            ("remote", "local"),
            destructive,
            h_pull,
        ),
        tool_spec(
            "env_info",
            "Shell, directory and Docker usage. For separate storage, lease a guest with compute_up.",
            {
                **ENV_TARGET_PROPS,
                "target": {
                    **ENV_TARGET_PROPS["target"],
                    "description": "Dot cloud workspace or linked PC.",
                },
                "docker": {"type": "boolean"},
                "docker_context": {
                    "type": "string",
                    "enum": ["dot-bridge"],
                    "description": "Probe this daemon.",
                },
            },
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
