# SPDX-License-Identifier: 0BSD
"""Route local MCP calls. Account credentials and worker records stay in their own homes."""

import hashlib
import json
import threading
import time
from collections import defaultdict
from concurrent.futures import CancelledError
from contextlib import nullcontext
from dataclasses import replace

from filelock import FileLock

from . import agent_spec, dot_limits, machine_workers
from .agents import ACTIVE, batch_name
from .container_lock import ContainerLock
from .errors import BridgeError, SignInMissing, ValidationError
from .fileio import atomic_write_text


def _tag(result, profile):
    result = dict(result, profile=profile)
    for group in ("agents", "ready", "pending", "activity", "workers"):
        if isinstance(result.get(group), list):
            result[group] = [dict(row, profile=profile) if isinstance(row, dict) else row for row in result[group]]
    return result


class ProfileRouter:
    def __init__(self, profiles, agent_team, max_wait):
        self.profiles = profiles
        self.agent_team = agent_team
        self.max_wait = max_wait
        self.first = next(iter(profiles))
        self.lock = threading.Lock()
        self.last_used = dict.fromkeys(profiles, 0)
        self.starting = dict.fromkeys(profiles, 0)

    def tools(self, specs):
        listing = {}
        for name, spec in specs.items():
            if name.startswith(("env_", "compute_")):
                continue
            if name == "bridge_capabilities":
                spec = replace(
                    spec,
                    description=spec.description
                    + " Profiles report local capacity. compute_* and env_* require a single-profile server.",
                )
            elif agent_spec.is_worker_tool(name):
                selector = dict(type="string", enum=list(self.profiles))
                if name == "worker_spawn":
                    selector.update(enum=["auto", *self.profiles], default="auto")
                spec = replace(spec, properties={**spec.properties, "profile": selector})
            listing[name] = spec
        return listing

    def _registry_team(self, profile, ctx):
        home = profile.codex_home
        if (home / ".dot_bridge" / "agents").is_dir() or machine_workers._root(home).is_dir():
            return self.agent_team(replace(ctx, profile_ctx=profile))
        return None

    def owners(self, names, ctx, *, closed=False):
        owners = defaultdict(list)
        previous = defaultdict(list)
        for label, profile in self.profiles.items():
            team = self._registry_team(profile, ctx)
            if team is None:
                continue
            mine = machine_workers.MachineWorkers.of(team)
            for name in names:
                if team._path(name).is_file() or team._batch_of(name) or mine.find(name):
                    owners[name].append(label)
                elif closed and (
                    name in team.closed_names or team._tombstone(name) or machine_workers._closed(mine, team, name)
                ):
                    previous[name].append(label)
        return {name: owners[name] or previous[name] for name in names}

    def observation(self, profile, ctx, managed):
        home = profile.codex_home
        row = dict(
            profile=profile.name, ready=False, limited_until=None, estimate=None, running=0, queued=0, managed_free=True
        )
        try:
            if not home.is_dir():
                return dict(row, error="missing_home")
            worker, usage = dot_limits.worker_window(home, verify_login=bool(self.last_used[profile.name]))
            limited = dot_limits.blocked(worker)
            row.update(
                ready=(home / "auth.json").is_file() and not limited,
                limited=limited,
                limited_until=worker.get("reset_at") or worker.get("retry_after") if limited else None,
                estimate=usage["estimated_percent"],
            )
            team = self._registry_team(profile, ctx)
            if team:
                for worker in team._rows(scheduling=True):
                    if worker["status"] in ACTIVE and not team._absent(worker):
                        row["queued" if worker["status"] == "queued" else "running"] += len(
                            worker.get("helpers") or [None]
                        )
                row["running"] += sum(
                    bool(machine_workers._active(item)) for item in machine_workers.MachineWorkers.of(team).rows()
                )
            if managed:
                if team:
                    row["managed_free"] = team._managed_slot(team._pool)["free"]
                else:
                    slot = ContainerLock(home)
                    row["managed_free"] = not slot.holder() and slot.cooldown_left() <= 0
        except (BridgeError, ValueError, OSError) as exc:
            row.update(ready=False, error=getattr(exc, "code", "unavailable"))
        return row

    def _choose(self, candidates, args, ctx):
        managed = args.get("environment") == "managed"
        dots = args.get("backend", "dots") == "dots"
        observed = [self.observation(self.profiles[name], ctx, managed) for name in candidates]

        def score(row):
            name = row["profile"]
            return (
                bool(row.get("error")),
                dots and not row["ready"] and not (args.get("force") and row.get("limited")),
                managed and not row["managed_free"],
                row["queued"] + row["running"] + self.starting[name],
                (row["estimate"] or 0) if dots else 0,
                self.last_used[name],
            )

        ordered = sorted(observed, key=score)
        reasons = (
            "available home",
            "account ready",
            "free managed slot",
            "fewer running or queued workers",
            "more estimated Dot window remaining",
            "longest idle",
        )
        reason = "longest idle"
        if len(ordered) > 1:
            reason = next((why for a, b, why in zip(score(ordered[0]), score(ordered[1]), reasons) if a != b), reason)
        return ordered[0]["profile"], reason

    def _pin(self, key):
        # Scope pins to this configured set, independent of order or aliases.
        homes = sorted(str(profile.codex_home) for profile in self.profiles.values())
        digest = hashlib.sha256(json.dumps([homes, key]).encode()).hexdigest()
        profile = self.profiles[self.first]
        root = profile.config_path.parent if profile.config_path else profile.codex_home.parent
        folder = root / ".dot_bridge" / "mcp-routes"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        return folder / digest

    def spawn(self, args, ctx, handler, selected):
        names = [args.get("name") or batch_name(args), *(item["name"] for item in args.get("assignments", ()))]
        owners = self.owners(names, ctx)
        occupied = set().union(*owners.values())
        if len(occupied) > 1 or (occupied and selected != "auto" and selected not in occupied):
            raise BridgeError("Worker name already in use on " + ", ".join(sorted(occupied)), code="name_in_use")
        candidates = list(occupied) or (list(self.profiles) if selected == "auto" else [selected])
        key = args.get("request_key")
        pin = self._pin(key) if key else None
        with FileLock(str(pin) + ".lock") if pin else nullcontext():
            replay = False
            if pin and pin.exists():
                saved_home = pin.read_text(encoding="utf8")
                saved = next((label for label, p in self.profiles.items() if str(p.codex_home) == saved_home), None)
                if saved not in candidates:
                    raise ValidationError("The original request_key belongs to a different profile.")
                candidates, replay = [saved], True
            while candidates:
                with self.lock:
                    if replay or occupied or selected != "auto":
                        label = candidates[0]
                        reason = "request_key" if replay else "existing worker" if occupied else "explicit profile"
                    else:
                        label, reason = self._choose(candidates, args, ctx)
                    self.starting[label] += 1
                    self.last_used[label] = time.monotonic_ns()
                ctx.profile_ctx = self.profiles[label]
                try:
                    if pin and not replay:
                        atomic_write_text(pin, str(ctx.profile_ctx.codex_home), private=True)
                    if not ctx.profile_ctx.codex_home.is_dir():
                        raise SignInMissing("Profile home is missing.")
                    if not (occupied or replay or args.get("force")) and args.get("backend", "dots") == "dots":
                        dot_limits.admit(ctx.profile_ctx.codex_home)
                    return dict(_tag(handler(args, ctx), label), profile_reason=reason)
                except BridgeError as exc:
                    safe = isinstance(exc, SignInMissing) or (
                        exc.code == dot_limits.WORKER and getattr(exc, "before_dispatch", False)
                    )
                    candidates.remove(label)
                    if not safe or replay or occupied or selected != "auto" or not candidates:
                        raise
                finally:
                    with self.lock:
                        self.starting[label] -= 1

    def _owner(self, name, owners, selected):
        choices = owners[name]
        if selected is not None:
            if choices and selected not in choices:
                raise ValidationError(f"{name!r} belongs to {', '.join(choices)}.")
            return selected
        if len(choices) > 1:
            raise ValidationError(f"{name!r} exists on {', '.join(choices)}. Supply profile.")
        if not choices:
            raise BridgeError(f"Unknown worker {name!r}. Check worker_list.", code="unknown_id")
        return choices[0]

    def call(self, tool, arguments, ctx, handler):
        args = arguments.copy()
        selected = args.pop("profile", None)
        if tool == "worker_spawn":
            return self.spawn(args, ctx, handler, selected or "auto")
        if tool == "bridge_capabilities":
            rows = [self.observation(p, ctx, True) for p in self.profiles.values()]
            try:
                result = handler(args, ctx) if ctx.profile_ctx.codex_home.is_dir() else {"error": "missing_home"}
            except (BridgeError, OSError) as exc:
                result = {"error": getattr(exc, "code", "unavailable")}
            return dict(result, profiles=rows)
        if name := args.get("name"):
            owners = self.owners([name], ctx, closed=True)
            selected = self._owner(name, owners, selected)
        if selected:
            ctx.profile_ctx = self.profiles[selected]
            return _tag(handler(args, ctx), selected)
        groups = {p: [] for p in self.profiles}
        if names := args.get("names"):
            groups = defaultdict(list)
            owners = self.owners(names, ctx, closed=True)
            for name in names:
                groups[self._owner(name, owners, None)].append(name)
        if len(groups) == 1:
            label = next(iter(groups))
            ctx.profile_ctx = self.profiles[label]
            return _tag(handler(args, ctx), label)
        return self.observe(tool, args, ctx, handler, groups)

    def observe(self, tool, args, ctx, handler, groups):
        waiting = tool == "worker_wait"
        deadline = (ctx.received_at or time.monotonic()) + args.get("timeout", self.max_wait)
        ready, activity = [], []
        while True:
            out = dict(agents=[], next_wait_hint_seconds=0)
            if waiting:
                out.update(ready=ready, pending=[], unknown=[], closed=[])
            for label, names in groups.items():
                profile = self.profiles[label]
                call = dict(args, timeout=0) if waiting else args.copy()
                if names:
                    call["names"] = names
                try:
                    if not profile.codex_home.is_dir():
                        raise SignInMissing("Profile home is missing.")
                    part = _tag(handler(call, replace(ctx, profile_ctx=profile)), label)
                except (BridgeError, OSError) as exc:
                    out.setdefault("profile_errors", {})[label] = getattr(exc, "code", "unavailable")
                    continue
                for field in ("agents", "pending", "ready", "unknown", "closed"):
                    if field in part:
                        out.setdefault(field, []).extend(part[field])
                activity.extend(part.get("activity", []))
                out["next_wait_hint_seconds"] = max(
                    out["next_wait_hint_seconds"], part.get("next_wait_hint_seconds", 0)
                )
            if activity:
                out["activity"] = activity
            if (
                not waiting
                or activity
                or (ready and (not args.get("all") or any(r.get("status") == "needs_input" for r in ready)))
            ):
                return out
            left = deadline - time.monotonic()
            if left <= 0 or not (out["pending"] or any(r.get("status") in ACTIVE for r in out["agents"])):
                return out
            if ctx.cancel_event.wait(min(left, 0.1)):
                raise CancelledError
