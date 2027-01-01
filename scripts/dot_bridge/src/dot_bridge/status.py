# SPDX-License-Identifier: 0BSD
"""Bounded local overview. Keep network clients and server imports off the CLI startup path."""

import json
import os
import sys
import tomllib
from pathlib import Path

from .errors import BridgeError, ProfileIsolationError, ValidationError
from .fileio import READ_ATTEMPTS, read_shared, retry_sharing_violation
from .new_names import TOOL_SETS
from .registry import process as bridge_env


def _local_record(path):
    def read():
        with path.open("rb") as stream:
            return stream.read(2_000_001)

    try:
        raw = retry_sharing_violation(read, attempts=READ_ATTEMPTS)
    except FileNotFoundError:
        return {}
    if len(raw) > 2_000_000:
        raise ValueError
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError
    return data


def _mcp_sets(servers):
    sets = []
    for name, entry in servers.items():
        if not isinstance(entry, dict):
            raise ValueError
        args = entry.get("args", [])
        if name != "dot_bridge" and not ("mcp" in args and Path(entry.get("command", "")).stem == "dot_bridge"):
            continue
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            raise ValueError
        words = iter(args)
        selection = "workers"
        for arg in words:
            if arg == "--tool-set":
                selection = next(words, "")
            elif arg.startswith("--tool-set="):
                selection = arg.partition("=")[2]
        selection = TOOL_SETS.get(selection, selection)
        if selection not in ("workers", "full", "compute"):
            raise ValueError
        sets.append("disabled" if entry.get("enabled") is False else "remote" if "url" in entry else selection)
    return sorted(sets)


def _claude_mcp():
    directory = Path(bridge_env.get("CLAUDE_CONFIG_DIR") or Path.home()).expanduser()
    doc = _local_record(directory / ".claude.json")
    projects = doc.get("projects", {})
    local = projects.get(Path.cwd().as_posix(), projects.get(str(Path.cwd()), {}))
    return {
        "user": _mcp_sets(doc.get("mcpServers", {})),
        "local": _mcp_sets(local.get("mcpServers", {})),
        "project": _mcp_sets(_local_record(Path.cwd() / ".mcp.json").get("mcpServers", {})),
    }


def _claude_settings():
    directory = Path(bridge_env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    settings = _local_record(directory / "settings.json")
    helper = settings.get("apiKeyHelper")
    if not isinstance(helper, str) or not helper:
        return {"state": "no user helper"}
    return {"state": "bridge helper" if "dot_bridge" in helper and "--key-helper" in helper else "other helper"}


def gateway_lease_active(root: Path) -> bool:
    """Probe an existing lease without FileLock's create, truncate or unlink behavior."""
    return lease_active(root / "gateway.owner")


def lease_active(path: Path) -> bool:
    """Observe a FileLock without creating, truncating or unlinking it."""
    try:
        lease = path.open("rb")
    except FileNotFoundError:
        return False
    with lease:
        # Match FileLock's byte range on Windows and its whole-file flock on Unix.
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
            except PermissionError:
                return True
            msvcrt.locking(lease.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False


def _pool_waits(root):
    """Count only summaries owned by the same live gateway process that wrote them."""
    from datetime import UTC, datetime

    count, checks = 0, []
    for path in (root / "pool-waits").glob("*.json"):
        import psutil

        try:
            row = _local_record(path)
            pid, waiting = row["pid"], row["waiting"]
            if type(pid) is not int or pid <= 0 or type(waiting) is not int or waiting <= 0:
                continue
            if psutil.Process(pid).create_time() != row["started"]:
                continue
            if row.get("next_try"):
                stamp = datetime.fromisoformat(row["next_try"])
                if not stamp.tzinfo:
                    continue
                checks.append(stamp.astimezone(UTC))
            count += waiting
        except (psutil.Error, OSError, ValueError, KeyError, TypeError, OverflowError):
            continue
    return dict(limit_wait=dict(waiting=count, next_try=min(checks).isoformat() if checks else None)) if count else {}


def _gateway_summary(root, live):
    record = _local_record(root / "managed.json")
    running = gateway_lease_active(root)
    if not record:
        return {
            "state": "unknown" if running else "no record",
            "running": running,
            "healthy": None,
            **_pool_waits(root),
        }
    port = record["port"]
    if type(port) is not int or not 0 < port < 65536:
        raise ValueError
    # A held lease or listening port alone cannot prove health. Do not read secrets or clean stale records.
    result = {"state": "running" if running else "stale", "port": port, "running": running, "healthy": None}
    if running:
        result.update(running_version=record.get("code_version"), install_launcher=record.get("install_launcher"))
    if live:
        import socket

        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                result["listening"] = True
        except ConnectionRefusedError:
            result.update(state="stale", listening=False)
        except OSError:
            result["listening"] = None
    return result | _pool_waits(root)


def _codex_summary(home):
    from datetime import UTC, datetime

    from .analytics import quota_window
    from .credits import workspace_credits
    from .quota_cache import load_preflight

    cached = load_preflight(home)
    if not cached:
        return {"state": "unknown"}
    stamp = datetime.fromisoformat(cached["fetched_at"]).astimezone(UTC)
    age = int((datetime.now(UTC) - stamp).total_seconds())
    if age < 0:
        raise ValueError
    info = cached["preflight"]
    result = {"state": "cached", "fetched_at": stamp.isoformat(), "age_s": age}
    result["limit_reached"] = info.get("limit_reached") if isinstance(info.get("limit_reached"), bool) else None
    result["asb_nulls"] = info.get("asb_nulls") is True
    result["workspace_credits"] = workspace_credits(info)
    stale = age >= 3600
    data = {**info, **(info.get("diagnostic_windows") or {})}
    for slot in ("five_hour", "weekly"):
        window = quota_window(data, slot)
        pct = window.get("used_percent")
        if type(pct) not in (int, float) or not 0 <= pct <= 100:
            pct = None
            result["state"] = "partial"
        reset = window.get("reset_at")
        if reset is not None:
            when = datetime.fromisoformat(reset).astimezone(UTC)
            reset = when.isoformat()
            if when <= datetime.now(UTC):
                stale = True
        result[slot] = {
            "used_percent": pct,
            "reset_at": reset or None,
            "source": window.get("source"),
        }
    if stale:
        result["state"] = "stale"
    return result


def _model_summary(home):
    from .model_health import overview

    return overview(home)


def _dot_summary(home):
    root = home / ".dot_bridge"
    from . import dot_limits

    if not dot_limits.health(home) and not any(
        (root / name).exists() for name in ("analytics.jsonl", "dot_worker_limit.json", "orbit_daily_limit.json")
    ):
        return {"state": "unknown", "remaining": None, "worker_turns_24h": None}
    from .analytics import AnalyticsLedger
    from .dot_limits import snapshot

    scope = {}
    rows = AnalyticsLedger(home).read_records(since="7d", max_bytes=1_000_000, max_records=1000, scope=scope)
    data = snapshot(home, records=rows)
    gaps = [k for k in ("malformed", "read_error", "truncated_rows", "truncated_bytes") if scope.get(k)]
    if not (root / "analytics.jsonl").is_file():
        gaps.append("missing")
    return dict(
        state=data["state"],
        worker=data["planes"]["worker"]["state"],
        room=data["planes"]["room"]["state"],
        worker_turns_24h=data["activity"]["worker_completions"],
        remaining=None,
        gaps=gaps,
        partial=data["partial"] or bool(gaps),
    )


def _count_records(paths, key, states):
    count = 0
    for i, path in enumerate(paths):
        if i >= 200:
            return {"state": "partial", "count": count}
        record = _local_record(path)
        if not isinstance(record[key], str):
            raise ValueError
        count += record[key] in states
    return {"state": "recorded", "count": count}


def _managed_summary(root):
    from .slot_holders import journal_holders

    gate = _local_record(root / "managed-container.json")
    slot = gate.get("state", "no record")
    if slot not in ("held", "stopping", "no record"):
        raise ValueError
    leases = _local_record(root / "env" / "leases.json")
    workers = _local_record(root / "workers" / "registry.json").get("workers", {})
    holders = journal_holders(root.parent, gate, leases, workers)
    return dict(
        profile_slot=slot,
        **({"holders": holders} if holders else {}),
        leases=len(leases),
        cleanup_pending=sum(
            r["state"] in ("cleanup_pending", "unverified_stopped") and not r.get("reservation_released")
            for r in leases.values()
        ),
        active_forks=sum(r.get("origin") == "fork" and r["status"] == "active" for r in workers.values()),
        account_slot="unverified",
        account_slot_reason="Run dot_bridge compute list to check the account reservation.",
    )


def add_profile_arguments(parent, d_bool=False, d_val=None):
    """Share profile and output flags with the full parser without importing the gateway."""
    parent.add_argument("--json", action="store_true", dest="as_json", default=d_bool, help="Emit JSON output.")
    parent.add_argument("--profile", default=d_val, help="Target cg_profile name or alias.")
    parent.add_argument(
        "--codex-home",
        default=d_val,
        help="Explicit CODEX_HOME directory (never falls back if missing).",
    )
    parent.add_argument("--config", dest="cg_config", default=d_val, help="Override ~/.cg_profiles.json path.")


def add_status_arguments(status):
    status.add_argument("--live", action="store_true", help="Check the recorded local gateway port.")


def quick_status(argv):
    """Recognize only the overview. Defer help, errors and other commands to the complete parser."""
    import argparse

    from .msys_paths import MARKER_ENV

    if "--" in argv or bridge_env.get(MARKER_ENV):
        return None
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("command", nargs="?")
    add_profile_arguments(parser)
    add_status_arguments(parser)
    try:
        args, extra = parser.parse_known_args(argv)
    except argparse.ArgumentError:
        return None
    if args.command != "status" or extra:
        return None
    return run_status(args)


def first_setup(home):
    """Say that the profile home is absent, which is not the same as empty, and give the setup command."""
    if home.is_dir():
        return {}
    from .post_install import sign_in_step

    return {"profile_home": "missing", "next_command": sign_in_step(home, None).command}


def wants_json(argv):
    """`--json` of this program. Behind the dashes it is a word of the command that the user runs."""
    words = list(argv)
    return "--json" in (words[: words.index("--")] if "--" in words else words)


def cli_failure(exc, **fields):
    """Keep the machine-readable reason alongside the human diagnostic."""
    return {**fields, "error": str(exc), "code": getattr(exc, "code", "unexpected_error")}


def step_after(exc, prog):
    """What a program does after a refused argument, in the form of `next` in an MCP answer. None without advice."""
    if command := getattr(exc, "next_command", None):
        return {"command": command}
    if isinstance(exc, ProfileIsolationError) and str(exc).startswith("Unknown profile "):
        return {"command": "dot_bridge profiles"}
    # A kind of its own, such as a file that is too large, is no wrong argument of this command line.
    return {"command": f"{prog} --help"} if type(exc) is ValidationError else None


def run_status(args):
    from .profiles import resolve_profile

    try:
        home = resolve_profile(
            codex_home=args.codex_home,
            profile=args.profile,
            config_path=args.cg_config,
            require_existing_codex_home=False,
        ).codex_home
    except (BridgeError, OSError, ValueError) as exc:
        error = str(exc) if isinstance(exc, BridgeError) else "Cannot select the profile. Run dot_bridge profiles."
        payload = cli_failure(exc, status="unknown")
        payload["error"] = error
        if step := step_after(exc, "dot_bridge status"):
            payload["next"] = step
        print(json.dumps(payload) if args.as_json else error, file=sys.stdout if args.as_json else sys.stderr)
        return 1
    screen = status_screen(home, live=args.live)
    print(json.dumps(screen, indent=2) if args.as_json else status_text(screen))
    return 0


def status_screen(home, *, live=False):
    """Return allowlisted observations only. Never open credentials, acquire leases or run a repair."""

    from .diagnostic_state import gateway_log_path, last_sample, log_path, reported_log_path, revoked_sign_in

    def pending_paths(root):
        if (root / "replay").is_dir():
            from .replay import _pending_paths

            yield from _pending_paths(home)

    root = home / ".dot_bridge"

    def read(fn):
        try:
            return fn()
        except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError, BridgeError, RecursionError):
            return {"state": "unknown"}

    def config():
        try:
            return tomllib.loads(read_shared(home / "config.toml", encoding="utf-8-sig"))
        except FileNotFoundError:
            return {}

    try:
        cfg = config()
    except (OSError, ValueError, RecursionError):
        cfg = None

    def provider():
        if cfg is None:
            raise ValueError
        key = cfg.get("model_provider", "openai")
        label = {"openai": "codex", "dot_bridge": "dots"}.get(key, "other")
        result = {"backend": label, "summary": label}
        if label == "dots":
            entry = cfg.get("model_providers", {}).get("dot_bridge")
            if not entry:
                result["summary"] = "dots (missing provider settings)"
            else:
                mode = "signed in" if entry.get("requires_openai_auth") else "own token"
                summary = [mode]
                if entry.get("usage_url"):
                    summary.append("usage_url")
                if cfg.get("model_catalog_json"):
                    summary.append("local catalog")
                result["summary"] = "dots (" + ", ".join(summary) + ")"
        return result

    from .ledger_sync import current as ledger_sync

    compute = read(lambda: _managed_summary(root))
    dot = read(lambda: _dot_summary(home))
    if compute.get("holders"):
        dot["holders"] = compute["holders"]
    sign_in = {}
    if mark := revoked_sign_in(home):
        from .errors import SignInRevoked

        sign_in["sign_in"] = dict(
            state="revoked", since=mark.get("since"), detail=str(SignInRevoked(home, mark["code"]))
        )
    return {
        "log_file": str(reported_log_path(home)),
        "gateway_log_file": str(gateway_log_path(home)),
        "mcp_log_file": str(log_path(home)),
        # Requests are here, one in each line. The three above hold diagnostics.
        "gateway_access_log_file": str(root / "gateway-access.jsonl"),
        **last_sample(home),
        **sign_in,
        **first_setup(home),
        **({"ledger_sync": warning} if (warning := ledger_sync(home)) else {}),
        # Account-wide slots and gateway ownership require authenticated checks outside this command.
        "status": "partial",
        "scope": "local records",
        "live": live,
        "provider": read(provider),
        "claude_code": read(_claude_settings),
        "gateway": read(lambda: _gateway_summary(root, live)),
        "quota": {"Dot": dot, "Codex": read(lambda: _codex_summary(home))},
        "mcp": {
            "codex": read(lambda: _mcp_sets(cfg.get("mcp_servers", {}))) if cfg is not None else {"state": "unknown"},
            "claude_code": read(_claude_mcp),
        },
        "fleet": read(
            lambda: _count_records((root / "fleet").glob("*/state.json"), "status", ("starting", "running", "backoff"))
        ),
        "replay": read(lambda: _count_records(pending_paths(root), "state", ("submitting", "active"))),
        "managed_compute": compute,
        "worker_models": read(lambda: _model_summary(home)),
    }


def status_text(screen):
    gateway = screen["gateway"]
    dot, codex = screen["quota"]["Dot"], screen["quota"]["Codex"]
    managed = screen["managed_compute"]

    from .analytics import codex_summary, codex_text

    windows = codex_summary(dict(codex, five_hour_window=codex.get("five_hour"), weekly_window=codex.get("weekly")))

    def sets(values):
        if not isinstance(values, list):
            return "unknown"
        return ", ".join(sorted(set(values))) or "none"

    def count(name):
        row = screen[name]
        return str(row.get("count", "?")) + ("+" if row["state"] == "partial" else "")

    claude = screen["mcp"]["claude_code"]
    hosts = " ".join(f"{scope} {sets(values)}" for scope, values in claude.items() if values) or "none"
    if "state" in claude:
        hosts = "unknown"
    age = f" {codex['age_s']}s ago" if "age_s" in codex else ""
    turns = dot.get("worker_turns_24h")
    if turns is not None and dot.get("partial"):
        turns = f"{turns}+"
    holders = "".join(f", {h['kind']} {h['handle'] or '?'} ({h['profile'] or '?'})" for h in managed.get("holders", []))
    from .model_health import notices

    models = screen["worker_models"]
    sign_in = screen.get("sign_in")
    return "\n".join(
        [
            "Partial local snapshot. Gateway health and account capacity remain unverified. "
            f"Diagnostic log {screen.get('log_file')}",
            *([f"Setup          {screen['next_command']}"] if "next_command" in screen else []),
            *([f"Sign-in        {sign_in['detail']} (since {sign_in['since']})"] if sign_in else []),
            *([screen["ledger_sync"]["message"]] if "ledger_sync" in screen else []),
            f"Provider       {screen['provider'].get('summary', 'unknown')}  [use status]",
            f"Claude Code    {screen['claude_code']['state']}  [use claude --status]",
            f"Gateway        {gateway['state']}  port {gateway.get('port', '?')}"
            + (
                f"  {gateway['running_version']} ({gateway.get('install_launcher') or 'unknown launcher'})"
                if gateway.get("running_version")
                else ""
            )
            + (f" listening {gateway['listening']}" if "listening" in gateway else "")
            + f"  upstream {screen.get('upstream_reachable')}, TCP ms {screen.get('connect_ms', {})}  [gateway status]",
            *(
                [f"Pool wait      {waits['waiting']} waiting, next check {waits['next_try'] or 'unknown'}"]
                if (waits := gateway.get("limit_wait"))
                else []
            ),
            f"Dot quota      {dot['state']}, {turns if turns is not None else '?'}"
            " worker completions in 24h, balance unknown  [quota]",
            f"Codex quota    {codex['state']}{age}, {codex_text(windows)}  [quota]",
            f"MCP            Codex {sets(screen['mcp']['codex'])}, Claude Code {hosts}  [doctor]",
            f"Replay         {count('replay')} pending  [replay status]",
            f"Fleet          {count('fleet')} active records  [fleet list]",
            f"Managed        slot {managed.get('profile_slot', '?')}, {managed.get('active_forks', '?')} forks, "
            f"{managed.get('leases', '?')} leases, {managed.get('cleanup_pending', '?')} pending{holders}"
            "  [env preflight]",
            *(notices(models) if "refused" in models else ()),
        ]
    )
