# SPDX-License-Identifier: 0BSD
"""Profile diagnostics shared by the offline and live doctor paths."""

import json
import sys
import time
from pathlib import Path
from typing import Any

from .fileio import read_shared
from .errors import BridgeError
from .gateway import managed_owner
from .profiles import ProfileContext


def unconfigured_gateway(profile: ProfileContext) -> str | None:
    """Only a cg_profile home has an expectation about the presence of a gateway."""
    home = profile.codex_home
    path = profile.config_path
    owners = [p for p in profile.discovered if p.codex_home == home and not p.share_codex_home]
    if not owners or not path or not path.is_file() or not (home / ".dot_bridge" / "managed.json").is_file():
        return None
    registry = json.loads(read_shared(path, encoding="utf-8-sig")).get("profiles") or {}
    if not isinstance(registry, dict):
        return None
    if path != (Path.home() / ".cg_profiles.json").resolve() and not any(p.name in registry for p in owners):
        return None
    if any((registry.get(p.name) or {}).get("gateway") is not None for p in owners):
        return None
    owner = managed_owner(home)
    if owner["running"]:
        message = f"Managed gateway on port {owner['port']} has no gateway entry."
        if owner.get("in_use"):
            message += " The active provider uses this gateway."
        from .remote_mcp import _quote

        return f"{message} Run dot_bridge --codex-home {_quote(str(home))} gateway stop --if-unused"
    return None


def source_discovery(home: Path, live: dict[str, Any] | None) -> dict[str, Any]:
    """Report a scan when available. Offline, only the last good list is persisted."""
    from .worker_plane import FIRST_SOURCE, SOURCE_TTL_S, WorkerPool, _iso

    if live is not None:
        scan = live.get("scan", {})
        error = live.get("source_error") or live.get("error")
        reasons = list(scan.get("degraded_reasons") or [])
        if scan.get("degraded") and scan.get("stale_reason"):
            reasons.append(scan["stale_reason"])
        if error:
            return {"source": "live", "state": "unavailable", "severity": "warning", "reason": error}
        count = live.get("source_count", 0)
        state = "degraded" if scan.get("degraded") else "ready" if count else "empty"
        return {
            "source": "live",
            "state": state,
            "severity": "ok" if state == "ready" else "warning",
            "count": count,
            "reasons": reasons,
            "stale_since": scan.get("stale_since"),
            **({"next_step": FIRST_SOURCE} if state == "empty" else {}),
        }

    empty = {"source": "cache", "state": "empty", "severity": "warning", "count": 0, "next_step": FIRST_SOURCE}
    if not (home / ".dot_bridge" / "workers" / "sources.json").is_file():
        # An empty scan leaves no list. The last fork outcome still says that nothing was there to fork.
        if not (home / ".dot_bridge" / "workers" / "strategies.json").is_file():
            return {"source": "cache", "state": "missing", "severity": "info"}
        chain = WorkerPool(home, None, None, diagnostics_only=True).strategy_status()["chain"]
        if any(s["name"].startswith("fork") and (s["last"] or {}).get("code") == "no_source" for s in chain):
            return empty
        return {"source": "cache", "state": "missing", "severity": "info"}
    now = time.time()
    try:
        pool = WorkerPool(home, None, None, diagnostics_only=True)
        cached = pool._read_source_cache()
    except (BridgeError, OSError, TypeError, ValueError, OverflowError):
        cached = None
    if not cached:
        return {"source": "cache", "state": "invalid", "severity": "warning"}
    sources, stamp, originators = cached
    if originators != pool.source_originators:
        from . import wire

        if originators != tuple(wire.value("worker.source_originators")):
            return {"source": "cache", "state": "different_originators", "severity": "info"}
    age = now - stamp
    state = "fresh" if 0 <= age < SOURCE_TTL_S else "stale"
    if not sources:
        state = "empty"
    return {
        "source": "cache",
        "state": state,
        "severity": "ok" if state == "fresh" else "warning",
        "count": len(sources),
        "refreshed_at": _iso(stamp),
        "age_seconds": int(age),
        **({"next_step": FIRST_SOURCE} if state == "empty" else {}),
    }


def readiness(home: Path, *, catalog_age: int | None, dot_limited: bool, codex_credits: bool) -> dict[str, Any]:
    """Cheap local observations only. A cold cache or an unseeded worker is normal."""
    from .asb import drift_counters
    from .auth import load_auth_file, load_refresh_report, revoked_sign_in
    from .ws import room_drift_counters

    reasons = []
    try:
        creds = load_auth_file(home)
        expired = creds.claims.is_expired(skew_seconds=0)
        auth = "valid" if not expired else "refreshable" if creds.refresh_token else "expired"
        if revoked_sign_in(home):
            auth = "revoked"
    except (BridgeError, ValueError, OSError):
        auth = "unavailable"
    from .network_health import last_sample

    sample = last_sample(home)
    if auth in ("expired", "revoked", "unavailable"):
        reasons.append("auth_" + auth)
    if dot_limited:
        reasons.append("dot_limited")
    local_ready = not reasons
    upstream_reasons = ["upstream_unreachable"] if sample["upstream_reachable"] is False else []
    report = load_refresh_report(home) or {}
    status = report.get("status")
    return {
        **sample,
        "local_ready": local_ready,
        "upstream_reasons": upstream_reasons,
        "ready": not reasons,
        "reasons": reasons,
        "auth": auth,
        "last_refresh": status if status in ("ok", "failed") else None,
        "catalog_age_s": catalog_age,
        "worker_sources": source_discovery(home, None).get("count"),
        "drift": {**drift_counters(home), **room_drift_counters(home)},
        "dot_limited": dot_limited,
        "codex_credits": "enabled" if codex_credits else "disabled",
    }


def ssh_path_advisory(home):
    if sys.platform == "win32" and any(char in str(home) for char in "$&"):
        return "On Windows, use Windows OpenSSH if your profile path contains a dollar sign or an ampersand, because Git’s SSH can misread it."
    return None


def profile_permissions(home):
    """Report legacy profile modes without following links or opening lock files."""
    import os
    import shlex
    import stat
    import sys

    from .owner_only import NAME_OF_ANOTHER, shared

    root = home / ".dot_bridge"
    issues = []

    def inspect(path, wanted):
        try:
            info = path.lstat()
            if getattr(info, "st_reparse_tag", 0) & NAME_OF_ANOTHER:
                return False
            if not (stat.S_ISDIR(info.st_mode) if wanted == 0o700 else stat.S_ISREG(info.st_mode)):
                return False
            if os.name == "nt":
                if shared(path):
                    # Use the installed interpreter and the same protected DACL as an explicit repair.
                    def quote(word):
                        return "'" + str(word).replace("'", "''") + "'"

                    repair = (
                        "import sys; from pathlib import Path; from dot_bridge.fileio import restrict_to_owner; "
                        "sys.exit(not restrict_to_owner(Path(sys.argv[1])))"
                    )
                    command = f"& {quote(sys.executable)} -I -c {quote(repair)} {quote(path)}"
                    issues.append(f"{path} permits shared access. Run in PowerShell: {command}")
            elif (actual := stat.S_IMODE(info.st_mode)) != wanted:
                fix = shlex.join(["chmod", format(wanted, "o"), "--", str(path)])
                issues.append(f"{path} has mode {actual:04o}. Run {fix}")
        except FileNotFoundError:
            return False
        except OSError as exc:
            issues.append(f"Could not inspect {path}: {exc.strerror}")
            return False
        return True

    if not inspect(root, 0o700):
        return issues
    for folder, directories, files in os.walk(root):
        directories[:] = [name for name in directories if inspect(Path(folder) / name, 0o700)]
        for name in files:
            if name.endswith((".lock", ".mutex", ".owner", ".ticket")) or name == "compute-spare.start":
                inspect(Path(folder) / name, 0o600)
    return sorted(issues)


def approval_advisories(code_dirs, all_profiles):
    from .hosts import claude_code_dirs
    from .new_names import TOOLS

    prefix = "mcp__dot_bridge__"
    changes = {prefix + old: prefix + new for old, new in TOOLS.items() if old.startswith("agent_")}
    changes[prefix + "agent_*"] = prefix + "worker_*"
    notes = []
    for folder in claude_code_dirs(code_dirs, all_profiles=all_profiles) or [None]:
        path = (folder or Path.home() / ".claude") / "settings.json"
        try:
            settings = json.loads(read_shared(path, encoding="utf-8-sig"))
        except (ValueError, OSError):
            continue
        permissions = settings.get("permissions") if isinstance(settings, dict) else None
        if not isinstance(permissions, dict):
            continue
        for section in ("allow", "ask", "deny"):
            rules = permissions.get(section)
            if isinstance(rules, list):
                for old, new in changes.items():
                    if old in rules:
                        notes.append(f"Review the obsolete {section} rule {old} in {path}. Current spelling: {new}.")
    return notes
