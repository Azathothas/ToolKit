# SPDX-License-Identifier: 0BSD
"""Route local MCP calls. Account credentials and worker records stay in their own homes."""

import hashlib
import json
import re
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, CancelledError, Future, wait
from contextlib import ExitStack, contextmanager
from contextvars import copy_context
from dataclasses import replace
from pathlib import Path

from filelock import Timeout

from .profile_locks import FileLock
from . import agent_spec, dot_limits, lock_holder, machine_workers
from .agents import ACTIVE, MEMBER_DONE, AgentTeam, AdmissionLimit, batch_name, wait_delivery
from .auth import load_auth_file, revoked_sign_in
from .container_lock import ContainerLock
from .errors import BridgeError, SignInMissing, ValidationError
from .fileio import _ensure_private_dir, atomic_write_text, read_shared
from .slot_holders import local_holders


# MCP ToolAnnotations defaults apply when a hint is omitted from discovery.
_HINT_DEFAULTS = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True}
# One home that hangs must not hold up the others: they set the pace. It gets this time, or three times that of the
# first answer. While no home has answered, the computer itself is slow, and all of them get the longer limit.
PROFILE_READ_SECONDS = 0.35
PROFILE_SLOW_SECONDS = 5
# A listing that asks the service needs network time. Local reads keep the short limit.
PROFILE_LIST_SECONDS = 20
ADMISSION_LOCK_SECONDS = 5


def _admission_lock(path):
    lock = FileLock(str(path))
    try:
        return lock.acquire(timeout=ADMISSION_LOCK_SECONDS)
    except Timeout:
        raise BridgeError(f"Worker admission is busy. {lock_holder.refusal(path)}", code="busy") from None


def _tag(result, profile):
    result = dict(result, profile=profile)
    for group in ("agents", "ready", "pending", "activity", "workers"):
        if isinstance(result.get(group), list):
            result[group] = [dict(row, profile=profile) if isinstance(row, dict) else row for row in result[group]]
    return result


def _records(home, pattern, *, strict=False):
    """Read atomically replaced rows without starting a team or opening credentials."""
    root = home / ".dot_bridge" / "agents"
    try:
        for path in root.iterdir():
            if not path.match(pattern):
                continue
            try:
                row = json.loads(read_shared(path))
            except FileNotFoundError:
                continue  # Closed while listing.
            except (ValueError, OSError):
                row = None
            if isinstance(row, dict) and isinstance(row.get("name"), str):
                yield row
            elif strict:
                raise BridgeError(
                    "Cannot verify worker ownership. Check the profile registry.", code="invalid_registry"
                )
    except FileNotFoundError:
        return
    except OSError:
        if strict:
            raise BridgeError("Cannot read the worker registry to verify ownership.", code="invalid_registry") from None


def _claims(row):
    yield row["name"]
    released = row.get("released_names") or ()
    helpers = row.get("helpers")
    if not isinstance(helpers, list) or not isinstance(released, (list, dict, tuple)):
        return
    for member in helpers:
        if isinstance(member, str) and member not in released:
            yield member


def _patience(first):
    """Seconds that a read of several homes may take, when the first answer came after `first` seconds."""
    return PROFILE_SLOW_SECONDS if first is None else max(PROFILE_READ_SECONDS, 3 * first)


class ProfileRouter:
    def __init__(self, profiles, agent_team, max_wait, route_context):
        self.profiles = profiles
        self.agent_team = agent_team
        self.max_wait = max_wait
        self.route_context = route_context
        self.lock = threading.Lock()
        self.last_used = dict.fromkeys(profiles, 0)
        self.starting = dict.fromkeys(profiles, 0)
        self.inspected = set()
        self.reading = Counter()
        self.capacity_reads = {}
        self.read_lock = threading.Lock()

    def _sample(self, labels, operation, read, *, concurrency=1, seconds=None):
        """Bound aggregate reads. A late wait rolls back only its own reservations."""
        changed = threading.Condition()
        values, errors = {}, {}
        accepting = True
        began, first = time.monotonic(), None

        def run(label):
            nonlocal first
            try:
                with ExitStack() as stack:
                    include = stack.enter_context(wait_delivery(partial=True))
                    value = read(label)
                    with changed:
                        if accepting:
                            include()
                            stack.close()  # Transfer to the caller's flush before publishing.
                            values[label] = value
            except Exception as exc:
                with changed:
                    errors[label] = exc
            finally:
                with self.read_lock:
                    self.reading[operation, label] -= 1
                with changed:
                    if first is None:
                        first = time.monotonic() - began
                    changed.notify_all()

        busy = {}
        for label in labels:
            with self.read_lock:
                if self.reading[operation, label] >= concurrency:
                    busy[label] = BridgeError("Profile is busy.", code="busy")
                    continue
                self.reading[operation, label] += 1
            threading.Thread(target=copy_context().run, args=(run, label), daemon=True).start()
        with changed:
            errors.update(busy)
            while len(values) + len(errors) < len(labels):
                left = began + (_patience(first) if seconds is None else seconds) - time.monotonic()
                if left <= 0:
                    break
                changed.wait(left)
            accepting = False
            for label in labels:
                if label not in values:
                    exc = errors.get(label)
                    if exc and not isinstance(exc, (BridgeError, OSError)):
                        raise exc
                    errors[label] = getattr(exc, "code", "unavailable" if exc else "busy")
            return values, errors.copy()

    def tools(self, specs):
        listing = {}
        for name, spec in specs.items():
            if name == "bridge_capabilities":
                spec = replace(spec, description=spec.description + " Profiles report local capacity.")
            elif agent_spec.is_worker_tool(name) or name.startswith(("env_", "compute_")):
                selector = dict(type="string", enum=list(self.profiles))
                if name in ("worker_spawn", "env_start", "compute_up"):
                    selector.update(enum=["auto", *self.profiles], default="auto")
                if name == "compute_reap":
                    selector["description"] = "Required for profile-wide reap."
                elif name.startswith("env_") and name not in ("env_start", "env_stop"):
                    selector["description"] = "Required without a worker."
                properties = {**spec.properties, "profile": selector}
                if name.startswith("env_") and "target" in properties:
                    properties["target"] = {
                        **properties["target"],
                        "description": "Opt in to the Dot workspace. pc: status only.",
                    }
                if name in ("compute_up", "env_start"):
                    properties["request_key"] = {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "description": "Replay the original start receipt.",
                    }
                spec = replace(spec, properties=properties)
            elif "profile" in spec.properties:
                spec = replace(
                    spec, properties={**spec.properties, "profile": dict(type="string", enum=list(self.profiles))}
                )
            listing[name] = replace(
                spec,
                annotations={key: value for key, value in spec.annotations.items() if value != _HINT_DEFAULTS.get(key)},
            )
        return listing

    def _registry_team(self, profile, ctx, names, closed):
        home = profile.codex_home
        if any(names.intersection(_claims(r)) for r in _records(home, "*.json", strict=True)):
            return self.agent_team(replace(ctx, profile_ctx=profile))
        if closed and any(r["name"] in names for r in _records(home, "*.closed")):
            return self.agent_team(replace(ctx, profile_ctx=profile))
        for name in names:
            filename = hashlib.sha256(name.encode()).hexdigest() + ".json"
            if (machine_workers._root(home) / filename).is_file():
                return self.agent_team(replace(ctx, profile_ctx=profile))
        return None

    def owners(self, names, ctx, *, closed=False):
        def inspect(label):
            team = self._registry_team(self.profiles[label], ctx, set(names), closed)
            live, prior = set(), set()
            if team is None:
                return live, prior
            mine = machine_workers.MachineWorkers.of(team)
            for name in names:
                machine = machine_workers._read(mine._path(name), strict=True) or {}
                local_machine = machine.get("custody") == mine._custody()
                if (
                    team._path(name).is_file()
                    or team._batch_of(name)
                    or (local_machine and not machine.get("closed_at"))
                ):
                    live.add(name)
                elif closed and (
                    name in team.closed_names or team._tombstone(name) or (local_machine and machine.get("closed_at"))
                ):
                    prior.add(name)
            return live, prior

        found, errors = self._sample(self.profiles, "owners", inspect, concurrency=agent_spec.MAX_RUNNING_WORKERS)
        if errors:
            label = next(label for label in self.profiles if label in errors)
            raise BridgeError(
                f"Cannot verify worker ownership on {label}. Check its registry and retry.", code=errors[label]
            )
        owners, previous = defaultdict(list), defaultdict(list)
        for label in self.profiles:
            live, prior = found[label]
            for name in live:
                owners[name].append(label)
            for name in prior:
                previous[name].append(label)
        return {name: owners[name] or previous[name] for name in names}

    def observation(self, profile, ctx, managed, *, verify_login=False):
        home = profile.codex_home
        row = dict(
            profile=profile.name, ready=False, limited_until=None, estimate=None, running=0, queued=0, managed_free=True
        )
        try:
            if not home.is_dir():
                return dict(row, error="missing_home")
            signed_in = (home / "auth.json").is_file()
            if signed_in and revoked_sign_in(home):
                signed_in = False
                row["error"] = "auth_error"
            if verify_login:
                self.inspected.add(profile.name)
            known_login = profile.name in self.inspected or bool(self.last_used[profile.name])
            if known_login and signed_in:
                try:
                    load_auth_file(home)
                except BridgeError as exc:
                    row["error"] = exc.code
                    signed_in = False
            worker, usage = dot_limits.worker_window(home, verify_login=known_login)
            limited = dot_limits.blocked(worker)
            row.update(
                signed_in=signed_in,
                ready=signed_in and not limited,
                limited=limited,
                limited_until=worker.get("reset_at") or worker.get("retry_after") if limited else None,
                estimate=usage["estimated_percent"],
            )
            root = home / ".dot_bridge" / "agents"
            lock_path = root / "team.lock"
            if lock_path.is_file():
                try:
                    with FileLock(str(lock_path), timeout=0):
                        pass
                except Timeout:
                    row["registry_busy"] = True
            for worker in _records(home, "*.json"):
                owner = worker.get("owner")
                if (
                    worker.get("status") not in ACTIVE
                    or not isinstance(owner, str)
                    or not re.fullmatch("[0-9a-f]{32}", owner)
                ):
                    continue
                if not AgentTeam.owner_present(root, owner):
                    continue
                inflight = worker.get("inflight")
                if inflight is None:  # Older rows only recorded the batch status.
                    row["queued" if worker["status"] == "queued" else "running"] += len(worker.get("helpers") or [None])
                else:
                    for turn, targets in inflight.items():
                        for target in AgentTeam._waiting(worker, turn, targets):
                            state = AgentTeam._worker_state(worker, target)
                            if state.get("status") in MEMBER_DONE:
                                continue
                            queued = state.get("stage") == "queue" or state.get("status", worker["status"]) == "queued"
                            row["queued" if queued else "running"] += 1
                row["queued"] += sum(len(members) for members in worker.get("pending_turns", {}).values())
                if (worker.get("environment") or {}).get("mode") == "managed":
                    row["managed_free"] = False
            row["running"] += sum(bool(machine_workers._active(item)) for item in machine_workers._rows(home))
            if managed:
                slot = ContainerLock(home)
                row["managed_free"] &= not slot.holder() and slot.cooldown_left() <= 0
                # The pool can reconcile a remote container. Selection only reads local holders.
                if any(holder["kind"] != "draft" for holder in local_holders(home)):
                    row["managed_free"] = False
        except (BridgeError, ValueError, KeyError, AttributeError, TypeError, OSError) as exc:
            row.update(ready=False, error=getattr(exc, "code", "unavailable"))
        return row

    def _capacity(self, candidates, args, ctx):
        managed = args.get("environment") == "managed"
        observed, incomplete = self.sample_capacity(
            candidates, ("worker", managed), lambda label: self.observation(self.profiles[label], ctx, managed)
        )
        return list(observed.values()), incomplete

    def sample_capacity(self, candidates, kind, inspect, *, seconds=None):
        """Share identical in-flight observations. Limit outstanding reads per home."""
        began = time.monotonic()
        reads = {}

        def read(label, key, future):
            try:
                value = inspect(label)
            except Exception as exc:
                future.finished_at = time.monotonic()
                future.set_exception(exc)
            else:
                future.finished_at = time.monotonic()
                future.set_result(value)
            finally:
                with self.read_lock:
                    del self.capacity_reads[key]

        with self.read_lock:
            for label in candidates:
                key = (label, kind)
                future = self.capacity_reads.get(key)
                if future is None:
                    if sum(home == label for home, _ in self.capacity_reads) >= agent_spec.MAX_RUNNING_WORKERS:
                        continue
                    self.capacity_reads[key] = future = Future()
                    threading.Thread(target=copy_context().run, args=(read, label, key, future), daemon=True).start()
                reads[label] = future
        limit = _patience(None) if seconds is None else seconds
        left = max(0, began + limit - time.monotonic())
        done, late = wait(reads.values(), timeout=left, return_when=FIRST_COMPLETED)
        if done and late:
            # A read may finish during dispatch, or before this caller joins a shared observation.
            first = max(0, min(f.finished_at for f in done) - began)
            left = max(0, began + _patience(min(first, limit)) - time.monotonic())
            done, _ = wait(reads.values(), timeout=left)
        if not done:
            raise BridgeError("Profile capacity is busy. Retry the same request.", code="busy")
        return {label: f.result() for label, f in reads.items() if f in done}, len(done) < len(candidates)

    def _choose(self, candidates, args, ctx, capacity=None):
        managed = args.get("environment") == "managed"
        dots = args.get("backend", "dots") == "dots"
        observed, errors = capacity or self._capacity(candidates, args, ctx)

        def score(row):
            name = row["profile"]
            return (
                bool(row.get("error")),
                bool(row.get("registry_busy")),
                dots and not row["ready"] and not (args.get("force") and row.get("signed_in") and row.get("limited")),
                managed and not row["managed_free"],
                row["queued"] + row["running"] + self.starting[name],
                (row["estimate"] or 0) if dots else 0,
                self.last_used[name],
            )

        ordered = sorted(observed, key=score)
        if ordered[0].get("registry_busy"):
            raise BridgeError("Worker registry is busy. Retry the same request.", code="busy")
        reasons = (
            "available home",
            "registry available",
            "account ready",
            "free managed slot",
            "fewer running or queued workers",
            "more estimated Dot window remaining",
            "longest idle",
        )
        reason = "profile order" if len(ordered) > 1 else "only candidate"
        if len(ordered) > 1:
            reason = next((why for a, b, why in zip(score(ordered[0]), score(ordered[1]), reasons) if a != b), reason)
        if reason == "more estimated Dot window remaining" and ordered[0]["estimate"] is None:
            reason = "no current usage estimate"
        if errors and len(ordered) == 1:
            reason = "only responding profile"
        return ordered[0]["profile"], reason

    @staticmethod
    def check_bound_login(record, home):
        if "login" not in record:
            raise BridgeError(
                "This older request key records only the profile directory. Inspect the original submission in that profile.",
                code="submission_unresolved",
            )
        if dot_limits.scope(home) != record["login"]:
            raise BridgeError(
                "The sign-in for this request key has changed. Restore the original sign-in before retrying.",
                code="request_key_conflict",
            )

    @contextmanager
    def _binding(self, key, name):
        if not key:
            yield None, None
            return

        def digest(value):
            return hashlib.sha256(json.dumps(value).encode()).hexdigest()

        folder = Path.home() / ".dot_bridge" / "mcp-routes"
        _ensure_private_dir(folder)
        # Keep the entry anchor across configuration changes. Entries serving the same
        # homes share a binding even if their launch homes or profile order differ.
        entry = folder / digest([str(self.route_context.codex_home), key])
        homes = sorted(str(profile.codex_home) for profile in self.profiles.values())
        shared = "set-" + digest([homes, key])
        with _admission_lock(str(entry) + ".lock"):
            legacy = None
            if entry.exists():
                previous = read_shared(entry)
                if re.fullmatch(r"set-[0-9a-f]{64}", previous):
                    shared = previous
                else:
                    legacy = previous  # Older pins held the absolute home directly.
            route = folder / shared
            with _admission_lock(str(route) + ".lock"):
                record = json.loads(read_shared(route)) if route.exists() else {}
                worker = digest(name)
                if record and (record["worker"] != worker or (legacy and record["home"] != legacy)):
                    raise BridgeError("This request_key belongs to another submission.", code="request_key_conflict")

                def save(home, **details):
                    atomic_write_text(route, json.dumps(dict(home=home, worker=worker, **details)), private=True)

                if legacy and not record:
                    save(legacy)
                if legacy or not entry.exists():
                    atomic_write_text(entry, shared, private=True)
                yield save, {**record, "home": record.get("home") or legacy}

    def spawn(self, args, ctx, handler, selected):
        names = [args.get("name") or batch_name(args), *(item["name"] for item in args.get("assignments", ()))]
        with self.name_locks(names):
            return self._spawn_locked(args, ctx, handler, selected, names)

    @contextmanager
    def name_locks(self, names):
        """Serialize overlapping admissions across servers in a consistent order."""
        folder = Path.home() / ".dot_bridge" / "mcp-routes"
        _ensure_private_dir(folder)
        stripes = sorted({hashlib.sha256(name.encode()).hexdigest()[:3] for name in names})
        with ExitStack() as locks:
            for stripe in stripes:
                locks.enter_context(_admission_lock(folder / f"name-{stripe}.lock"))
            yield

    def _spawn_locked(self, args, ctx, handler, selected, names):
        owners = self.owners(names, ctx)
        occupied = set().union(*owners.values())
        if len(occupied) > 1 or (occupied and selected != "auto" and selected not in occupied):
            raise BridgeError("Worker name already in use on " + ", ".join(sorted(occupied)), code="name_in_use")
        candidates = list(occupied) or (list(self.profiles) if selected == "auto" else [selected])
        key = args.get("request_key")
        with self._binding(key, names[0]) as (save, record):
            saved_home = record and record["home"]
            replay = False
            if saved_home:
                saved = next((label for label, p in self.profiles.items() if str(p.codex_home) == saved_home), None)
                if saved not in candidates:
                    raise ValidationError("The original request_key belongs to a different profile.")
                self.check_bound_login(record, self.profiles[saved].codex_home)
                candidates, replay = [saved], True
            refused = []
            while candidates:
                if ctx.cancel_event.is_set():
                    raise CancelledError
                choose = not replay and not occupied and selected == "auto"
                capacity = self._capacity(candidates, args, ctx) if choose else None
                with self.lock:
                    if replay or occupied or selected != "auto":
                        label = candidates[0]
                        reason = "request_key" if replay else "existing worker" if occupied else "explicit profile"
                    else:
                        label, reason = self._choose(candidates, args, ctx, capacity)
                    self.starting[label] += 1
                    self.last_used[label] = time.monotonic_ns()
                if refused:
                    reason += " after pre-admission refusal on " + ", ".join(refused)
                ctx.profile_ctx = self.profiles[label]
                ctx.routed_profile = label
                ctx.profile_reason = reason
                try:
                    if save and not replay:
                        home = ctx.profile_ctx.codex_home
                        save(str(home), login=dot_limits.scope(home))
                    if not ctx.profile_ctx.codex_home.is_dir():
                        raise SignInMissing("Profile home is missing.")
                    if not (occupied or replay or args.get("force")) and args.get("backend", "dots") == "dots":
                        evidence = dot_limits.member_evidence(ctx.profile_ctx.codex_home)
                        if dot_limits.blocked(evidence):
                            raise dot_limits.refusal(evidence)
                    return dict(_tag(handler(args, ctx), label), profile_reason=reason)
                except BridgeError as exc:
                    safe = isinstance(exc, (SignInMissing, AdmissionLimit)) or (
                        exc.code == dot_limits.WORKER and getattr(exc, "before_dispatch", False)
                    )
                    if save and safe and not (replay or occupied) and selected == "auto":
                        # No dispatch happened on this attempt. Keep the worker binding but
                        # allow a fresh choice even if the server stops before the next admission.
                        save(None)
                    candidates.remove(label)
                    if not safe or replay or occupied or selected != "auto" or not candidates:
                        raise
                    refused.append(label)
                finally:
                    with self.lock:
                        self.starting[label] -= 1

    def _owner(self, name, owners):
        choices = owners[name]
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
            rows = [self.observation(p, ctx, True, verify_login=True) for p in self.profiles.values()]
            try:
                result = handler(args, ctx) if ctx.profile_ctx.codex_home.is_dir() else {"error": "missing_home"}
            except (BridgeError, OSError) as exc:
                result = {"error": getattr(exc, "code", "unavailable")}
            return dict(result, profiles=rows)
        if not selected and (name := args.get("name")):
            owners = self.owners([name], ctx, closed=True)
            selected = self._owner(name, owners)
        if selected:
            ctx.profile_ctx = self.profiles[selected]
            ctx.routed_profile = selected
            if not ctx.profile_ctx.codex_home.is_dir():
                raise SignInMissing("Profile home is missing.")
            return _tag(handler(args, ctx), selected)
        groups = {p: [] for p in self.profiles}
        if names := args.get("names"):
            groups = defaultdict(list)
            owners = self.owners(names, ctx, closed=True)
            for name in names:
                groups[self._owner(name, owners)].append(name)
        if len(groups) == 1:
            label = next(iter(groups))
            ctx.profile_ctx = self.profiles[label]
            ctx.routed_profile = label
            return _tag(handler(args, ctx), label)
        return self.observe(tool, args, ctx, handler, groups)

    def observe(self, tool, args, ctx, handler, groups):
        waiting = tool == "worker_wait"
        deadline = (ctx.received_at or time.monotonic()) + args.get("timeout", self.max_wait)
        ready, activity = [], []
        while True:
            out = dict(agents=[], next_wait_hint_seconds=0)
            if args.get("names"):
                out["worker_profiles"] = {name: label for label, names in groups.items() for name in names}
            if waiting:
                out.update(ready=ready, pending=[], unknown=[], closed=[])

            def poll(label):
                profile = self.profiles[label]
                if not profile.codex_home.is_dir():
                    raise SignInMissing("Profile home is missing.")
                call = dict(args, timeout=0) if waiting else args.copy()
                if groups[label]:
                    call["names"] = groups[label]
                return _tag(handler(call, replace(ctx, profile_ctx=profile)), label)

            parts, errors = self._sample(groups, tool, poll)
            if errors:
                out["profile_errors"] = errors
            for label in groups:
                if label not in parts:
                    continue
                part = parts[label]
                if "server_version" in part:
                    out["server_version"] = part["server_version"]
                merged = {
                    "profile",
                    "server_version",
                    "agents",
                    "pending",
                    "ready",
                    "unknown",
                    "closed",
                    "activity",
                    "next_wait_hint_seconds",
                    "next_cursor",
                    "registry_note",
                    "registry_busy",
                    "registry_incomplete",
                }
                details = {key: value for key, value in part.items() if key not in merged}
                if details:
                    out.setdefault("profile_details", {})[label] = details
                if "next_cursor" in part:
                    out.setdefault("profile_cursors", {})[label] = part["next_cursor"]
                if part.get("registry_incomplete") or part.get("registry_busy"):
                    out.setdefault("profile_notes", {})[label] = part.get("registry_note")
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
            # A profile that did not answer in time can hold a result. Its next sample tells.
            slow = "busy" in errors.values()
            if left <= 0 or not (slow or out["pending"] or any(r.get("status") in ACTIVE for r in out["agents"])):
                return out
            if ctx.cancel_event.wait(min(left, 0.1)):
                raise CancelledError
