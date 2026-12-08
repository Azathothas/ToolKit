"""Runtime lifecycle: up, ps, down, exec, sh, ssh, ssh-config, put, get, keep-alive.

Runtimes created here are written into the profile's own copy of the
official CLI's sessions.json, so `gc_profile colab -- exec -s NAME` and every
other official command work on them unchanged. Every assignment is written to
the ledger the moment Colab returns it (and an interrupted one is reconciled
and released), so nothing can be created and forgotten.
"""

from __future__ import annotations

import base64
import os
import re
import shlex
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from .config import NAME_RE, Config, Profile, config_path, profile_home, sessions_path
from .errors import GcError, UsageError
from .fsutil import atomic_write, no_window
from .output import Output, kv, table

SHAPE_ALIASES = {"standard": "standard", "std": "standard", "highmem": "highmem", "high-mem": "highmem",
                 "hm": "highmem", "high-ram": "highmem"}
UPSTREAM_SHAPE = {"standard": "STANDARD", "highmem": "HIGH_RAM"}
KEEPALIVE_MINUTES = (1.0, 240.0)
UPLOAD_CHUNK = 8 << 20


def add_commands(add) -> None:
    p = add("up", "assign a CPU runtime (idempotent per name)", ("start", "new"))
    p.add_argument("name_pos", nargs="?", metavar="NAME", help="session name (same as --name)")
    p.add_argument("--name", help="session name (default: random 6 hex)")
    p.add_argument("--shape", default="standard", help="standard | highmem (default standard)")
    p.add_argument("--high-mem", action="store_true", help="same as --shape highmem")
    p.add_argument("--keepalive", type=float, nargs="?", const=20.0, metavar="MIN",
                   help="start a keep-alive supervisor (default every 20 min)")
    p.add_argument("--wait", action="store_true", help="also start the kernel and wait until it answers")
    p.add_argument("--cpu", metavar="REGEX",
                   help="re-roll until /proc/cpuinfo's model matches (e.g. EPYC); rejected runtimes are released")
    p.add_argument("--max-tries", type=int, default=6, help="with --cpu: allocations to try (default 6)")
    p.add_argument("--profiles", help="failover list: the first of these profiles that can assign now "
                                      "(not throttled, under budget and the 3-runtime cap) gets the runtime")
    p.add_argument("--force", action="store_true", help="ignore the local assign budget and cooldown")

    p = add("adopt", "give a runtime gc_profile did not start a local name (e.g. one opened in a browser)")
    p.add_argument("endpoint", help="endpoint from gc_profile ps")
    p.add_argument("--name", required=True)

    p = add("ps", "list runtimes on the server, with local names and age", ("sessions",))
    p.add_argument("--all", action="store_true", help="every signed-in profile")
    p.add_argument("--repair", action="store_true",
                   help="re-create lost local sessions for live runtimes the ledger knows by name")

    p = add("down", "release a runtime (unassign) and stop its keep-alive", ("stop",))
    p.add_argument("target", nargs="?", help="session name or endpoint (default: the only one)")
    p.add_argument("--all", action="store_true", help="every runtime gc_profile knows for the profile")
    p.add_argument("--include-foreign", action="store_true",
                   help="with --all: also runtimes gc_profile did not create (browser notebooks, GPUs)")

    p = add("exec", "run Python on a runtime's kernel: -- CODE, -f FILE, or stdin")
    p.add_argument("target", nargs="?", help="session name (default: the only one)")
    p.add_argument("code", nargs="*", help=argparse_hidden())
    p.add_argument("-f", "--file")
    p.add_argument("--timeout", type=float, default=0, help="idle timeout in seconds (0: none)")

    p = add("sh", "run a bash command on a runtime through its kernel (no SSH needed)", ("shell",))
    p.add_argument("target", nargs="?")
    p.add_argument("cmd", nargs="*", help=argparse_hidden())
    p.add_argument("--timeout", type=float, default=0, help="idle timeout in seconds (0: none)")

    p = add("ssh", "Colab's own SSH into a runtime: interactive, or one command after --")
    p.add_argument("target", nargs="?")
    p.add_argument("cmd", nargs="*", help=argparse_hidden())
    p.add_argument("--force", action="store_true", help="kill a stale sshd session first")

    p = add("proxy", "internal: the ProxyCommand ssh-config writes (stdio <-> runtime SSH)")
    p.add_argument("target")
    p.add_argument("--endpoint", help="refuse unless the session is still this runtime")

    p = add("ssh-config", "print (or --write) an OpenSSH Host block for VS Code / ssh")
    p.add_argument("target", nargs="?")
    p.add_argument("--host", help="Host alias (default gc-PROFILE-NAME)")
    p.add_argument("--write", action="store_true",
                   help="write ~/.gc_profiles.d/ssh_config (Include it from ~/.ssh/config)")

    p = add("put", "upload a local file (default destination /content/NAME)")
    p.add_argument("target")
    p.add_argument("local")
    p.add_argument("remote", nargs="?")

    p = add("get", "download a file from a runtime (default: into the current directory)")
    p.add_argument("target")
    p.add_argument("remote")
    p.add_argument("local", nargs="?")

    p = add("keepalive", "keep a runtime from being reclaimed while idle")
    p.add_argument("action", choices=("start", "stop", "status", "resume", "run"),
                   help="resume restarts supervisors that died (reboot, crash) for runtimes still up")
    p.add_argument("target", nargs="?")
    p.add_argument("--interval", type=float, default=20.0, help="minutes between pings (default 20)")
    p.add_argument("--mode", choices=("ping", "exec", "both"), default="both",
                   help="ping: keep-alive route; exec: no-op kernel execution; both (default)")
    p.add_argument("--max-hours", type=float, default=24.0, help="stop after this long (default 24, max 168)")

    from . import measure, tailscale

    measure.add_commands(add)
    tailscale.add_commands(add)


def argparse_hidden():
    import argparse

    return argparse.SUPPRESS


# ---- shared helpers -----------------------------------------------------------------------------

def _resolve_profile(args) -> Profile:
    return Config.load().resolve(getattr(args, "profile", None))


def _api(profile: Profile, **kwargs):
    from .colab import api_for

    return api_for(profile, **kwargs)


def _store(profile: Profile):
    from colab_cli.state import StateStore

    path = sessions_path(profile.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    return StateStore(str(path))


def _local_sessions(profile: Profile) -> dict:
    return _store(profile).list()


def _pick(profile: Profile, target: str | None, *, assignments=None):
    """Resolve a name or endpoint to (name, SessionState | None, endpoint)."""
    sessions = _local_sessions(profile)
    if target is None:
        if len(sessions) == 1:
            name, state = next(iter(sessions.items()))
            return name, state, state.endpoint
        if not sessions:
            raise GcError("no_session", f"Profile '{profile.name}' has no local runtime.",
                          hint="Start one with: gc_profile up dev")
        raise UsageError(f"Several runtimes exist ({', '.join(sessions)}); name one.")
    if target in sessions:
        return target, sessions[target], sessions[target].endpoint
    for name, state in sessions.items():
        if state.endpoint == target:
            return name, state, target
    if assignments is not None and any(a.endpoint == target for a in assignments):
        return None, None, target
    if re.match(r"^m-[a-z0-9]+-", target):
        return None, None, target
    raise GcError("session_not_found", f"No runtime named '{target}' in profile '{profile.name}'.",
                  hint="See: gc_profile ps")


def _named(profile: Profile, target: str | None):
    """Like _pick, but the command needs a local session (it talks to the kernel)."""
    name, state, endpoint = _pick(profile, target)
    if name is None:
        raise GcError("session_unnamed", f"{endpoint} has no local session in profile '{profile.name}'.",
                      hint="Only runtimes started with `gc_profile up` (or the official `colab new` inside "
                           "this profile) have the connection details this command needs.")
    return name, state, endpoint


def _ledger_create_at(endpoint: str, records=None) -> str | None:
    from . import ledger

    for item in reversed(records if records is not None else ledger.entries()):
        if item.get("event") == "runtime.create" and item.get("endpoint") == endpoint:
            return item.get("at")
    return None


def _age(at: str | None) -> str | None:
    if not at:
        return None
    try:
        start = datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    seconds = int((datetime.now(timezone.utc) - start).total_seconds())
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def _write_session(profile: Profile, name: str, response: dict, shape: str):
    from colab_cli.state import SessionState

    proxy = response.get("runtimeProxyInfo") or {}
    expires = None
    if proxy.get("tokenExpiresInSeconds"):
        expires = datetime.now(timezone.utc) + timedelta(seconds=int(proxy["tokenExpiresInSeconds"]))
    state = SessionState(
        name=name, token=proxy.get("token", ""), url=proxy.get("url", ""), endpoint=response["endpoint"],
        token_expires_at=expires, variant="DEFAULT", accelerator=str(response.get("accelerator") or "NONE"),
        machine_shape=UPSTREAM_SHAPE[shape],
    )
    _store(profile).add(state)
    return state


def assign_tracked(api, profile: Profile, *, shape: str, name: str | None, purpose: str,
                   run: str | None = None, force: bool = False) -> tuple[dict, str, float]:
    """Assign a runtime and put it in the ledger before anything else can fail.

    Refuses locally while the account is cooling down or over its assign
    budget (see throttle.py). On an interruption or error mid-assign, the same
    `nbh` is re-read: a runtime that landed anyway is released and recorded;
    if that release fails it stays open in the ledger, loudly.
    Returns (response, nbh, seconds).
    """
    from . import ledger, throttle
    from .colab import notebook_hash

    if not force:
        throttle.check(profile)
    nbh = notebook_hash()
    started = datetime.now(timezone.utc)
    try:
        response, nbh = api.assign(shape=shape, nbh=nbh)
    except BaseException as error:
        landed = None
        try:
            landed = api.find(nbh, shape=shape)
        except BaseException:  # best effort; the original error is what matters
            pass
        if landed:
            ledger.record("runtime.create", profile=profile.name, email=profile.email, name=name,
                          endpoint=landed["endpoint"], key=landed["endpoint"], shape=shape, nbh=nbh,
                          runtimeId=landed.get("runtimeId"), backend=api.backend, purpose=purpose, run=run,
                          note="landed during a failed or interrupted assign")
            try:
                if api.unassign(landed["endpoint"], runtime_id=landed.get("runtimeId")):
                    ledger.record("runtime.release", profile=profile.name, name=name, endpoint=landed["endpoint"],
                                  key=landed["endpoint"], run=run, note="released after a failed assign")
            except BaseException:
                import sys as _sys

                print(f"warn: runtime {landed['endpoint']} landed during a failed assign and could not be "
                      f"released; it stays open in the ledger (gc_profile -p {profile.name} down "
                      f"{landed['endpoint']})", file=_sys.stderr)
        reason = error.reason if isinstance(error, GcError) else type(error).__name__
        if reason == "throttled":
            throttle.note_throttled(profile)
        ledger.record("runtime.create_failed", profile=profile.name, name=name, shape=shape, nbh=nbh,
                      reason=reason, status=getattr(error, "details", {}).get("status") if isinstance(error, GcError)
                      else None, backend=getattr(api, "backend", None), run=run)
        raise
    throttle.note_success(profile)
    seconds = round((datetime.now(timezone.utc) - started).total_seconds(), 2)
    endpoint = response["endpoint"]
    ledger.record("runtime.create", profile=profile.name, email=profile.email, name=name, endpoint=endpoint,
                  key=endpoint, shape=shape, serverShape=response.get("machineShape"), nbh=nbh,
                  runtimeId=response.get("runtimeId"), backend=api.backend, seconds=seconds, purpose=purpose, run=run)
    return response, nbh, seconds


def verify_gone(api, *, endpoint: str, released: bool | None, url: str | None = None,
                token: str | None = None, runtime_id: str | None = None, wait: float = 30.0) -> bool | None:
    """True only with two signals: a successful unassign (or the runtime's own
    proxy no longer answering, or the meter agreeing) AND absence from the
    listing. None when the signals disagree after `wait` seconds."""
    import time as _time

    deadline = _time.monotonic() + wait
    while True:
        try:
            live = api.assignments()
        except GcError:
            return None
        present = any(item.matches(endpoint, url, runtime_id) for item in live)
        if not present:
            if released is True:
                return True
            alive = api.proxy_alive(url, token)
            if alive is False:
                return True
            if alive is None:
                try:
                    count = api.ccu_info().get("assignmentsCount")
                except GcError:
                    count = None
                if isinstance(count, int) and count <= len(live):
                    return True
        if _time.monotonic() >= deadline:
            return False if present else None
        _time.sleep(5)


def release_tracked(api, profile: Profile, endpoint: str, *, name: str | None, run: str | None = None,
                    state=None, runtime_id: str | None = None) -> dict:
    """Unassign, verify with two signals, record. The ledger closes only on proof."""
    from . import ledger

    url = getattr(state, "url", None)
    token = getattr(state, "token", None)
    runtime_id = runtime_id or _ledger_runtime_id(endpoint)
    error = None
    released: bool | None = None
    try:
        released = api.unassign(endpoint, runtime_id=runtime_id)
    except GcError as failure:
        error = failure.as_dict()
    gone = verify_gone(api, endpoint=endpoint, released=released, url=url, token=token, runtime_id=runtime_id,
                       wait=30 if error is None else 5)
    tracked = any(i.get("endpoint") == endpoint for i in ledger.open_items())
    if gone is True and (released or tracked):
        ledger.record("runtime.release" if released else "runtime.gone", profile=profile.name, name=name,
                      endpoint=endpoint, key=endpoint, verifiedGone=True, run=run)
    if error is None and gone is not True:
        error = {"reason": "release_unverified",
                 "message": f"{endpoint}: the release could not be confirmed (still listed, or the signals disagree); "
                            "it stays open in the ledger.",
                 "hint": f"Check with gc_profile -p {profile.name} ps, then retry gc_profile -p {profile.name} down {endpoint}."}
    return {"name": name, "endpoint": endpoint, "released": bool(released), "verifiedGone": gone, "error": error}


def _ledger_runtime_id(endpoint: str) -> str | None:
    from . import ledger

    for item in reversed(ledger.entries()):
        if item.get("event") == "runtime.create" and item.get("endpoint") == endpoint:
            return item.get("runtimeId")
    return None


def _check_interval(minutes: float | None) -> None:
    if minutes is not None and not KEEPALIVE_MINUTES[0] <= minutes <= KEEPALIVE_MINUTES[1]:
        raise UsageError(f"Keep-alive interval must be {KEEPALIVE_MINUTES[0]:g}-{KEEPALIVE_MINUTES[1]:g} minutes.")


# ---- up / ps / down ----------------------------------------------------------------------------

def cmd_up(args, out: Output):
    config = Config.load()
    shape = "highmem" if args.high_mem else SHAPE_ALIASES.get(args.shape.lower())
    if shape is None:
        raise UsageError(f"Unknown shape '{args.shape}'. Use standard or highmem.")
    name = args.name or args.name_pos or uuid.uuid4().hex[:6]
    if not NAME_RE.match(name):
        raise UsageError(f"'{name}' is not a valid session name.")
    _check_interval(args.keepalive)
    if args.profiles:
        candidates = [config.resolve(word.strip()) for word in args.profiles.split(",") if word.strip()]
    else:
        candidates = [config.resolve(getattr(args, "profile", None))]
    skipped: list[dict] = []
    for index, profile in enumerate(candidates):
        try:
            data = _up_one(profile, name, shape, args, out)
        except GcError as error:
            failover = error.reason in ("throttled", "assign_budget_exhausted", "too_many_assignments",
                                        "unavailable", "auth_required", "token_revoked", "account_mismatch")
            if not failover or index == len(candidates) - 1:
                if skipped:
                    error.details = {**error.details, "skippedProfiles": skipped}
                raise
            skipped.append({"profile": profile.name, "reason": error.reason})
            out.warn(f"{profile.name}: {error.reason}; trying {candidates[index + 1].name}.")
            continue
        if skipped:
            data["skippedProfiles"] = skipped
        break
    profile_used = config.resolve(data["profile"])
    if args.wait:
        out.info("Starting the kernel...")
        result = _exec_capture(profile_used, name, "import platform, os; print(platform.node(), os.cpu_count())", 300)
        data["kernel"] = {"ok": result.exit_code == 0, "output": result.stdout.strip()[-400:]}
    if args.keepalive:
        data["keepalive"] = _keepalive_start(profile_used, name, interval=args.keepalive, mode="both", max_hours=24,
                                             out=out)

    def human(d):
        rows = [("profile", d["profile"]), ("name", name), ("endpoint", d.get("endpoint")), ("shape", d.get("shape")),
                ("state", "assigned" if d["changed"] else "already running")]
        if d.get("secondsToAssign") is not None:
            rows.append(("assigned in", f"{d['secondsToAssign']}s"))
        if d.get("ratePerHour") is not None:
            rows.append(("account rate", f"{d['ratePerHour']} CU/h"))
        if d.get("cpuModel"):
            rows.append(("cpu", f"{d['cpuModel']} (after {len(d['cpuAttempts'])} tries)"))
        if d.get("kernel"):
            rows.append(("kernel", d["kernel"]["output"] or ("ok" if d["kernel"]["ok"] else "FAILED")))
        if d.get("keepalive"):
            rows.append(("keep-alive", f"{d['keepalive'].get('state')} every {d['keepalive'].get('intervalMinutes')} min"))
        if d.get("skippedProfiles"):
            rows.append(("skipped", ", ".join(f"{s['profile']} ({s['reason']})" for s in d["skippedProfiles"])))
        p = d["profile"]
        rows.append(("next", f"gc_profile -p {p} sh {name} -- uname -a   |   gc_profile -p {p} ssh {name}   |   "
                             f"gc_profile -p {p} down {name}"))
        print(kv(rows))

    out.result(data, human)


def _up_one(profile: Profile, name: str, shape: str, args, out: Output) -> dict:
    from .config import profile_dir
    from .fsutil import locked

    # One `up NAME` at a time per profile: two concurrent ones would both assign.
    with locked(profile_dir(profile.name) / "locks" / f"up-{name}.lock", timeout=600):
        with _api(profile) as api:
            existing = _local_sessions(profile).get(name)
            if existing is not None:
                live = api.refresh_proxy(existing.endpoint, url=existing.url)
                if live is not None:
                    out.info(f"'{name}' is already up ({live.endpoint}, {live.shape}).")
                    return {"profile": profile.name, "name": name, "changed": False, **live.public()}
                if not api.confirm_gone(endpoint=existing.endpoint, url=existing.url, token=existing.token):
                    raise GcError("listing_inconsistent",
                                  f"'{name}' ({existing.endpoint}) is missing from Colab's listing but still answers.",
                                  hint="Refusing to assign a duplicate; retry in a minute, or down it first.")
                from . import ledger

                _store(profile).remove(name)
                ledger.record("runtime.gone", profile=profile.name, name=name, endpoint=existing.endpoint,
                              key=existing.endpoint, note="confirmed gone at up")
            response, seconds, attempts = _assign_matching(api, profile, name, shape, args, out)
            meter = _safe_meter(api) or {}
    data = {"profile": profile.name, "name": name, "changed": True, "endpoint": response["endpoint"],
            "shape": shape, "secondsToAssign": seconds, "backend": api.backend,
            "url": (response.get("runtimeProxyInfo") or {}).get("url"),
            "ratePerHour": meter.get("consumptionRateHourly"), "balance": meter.get("currentBalance")}
    if attempts:
        data["cpuAttempts"] = attempts
        data["cpuModel"] = attempts[-1]["cpu"]
    return data


CPU_PROBE = ("import re\n"
             "_m = re.search(r'^model name\\s*:\\s*(.+)$', open('/proc/cpuinfo').read(), re.M)\n"
             "print('GC_CPU', _m.group(1).strip() if _m else 'unknown')\n")


def _cpu_model(profile: Profile, name: str) -> str:
    result = _exec_capture(profile, name, CPU_PROBE, 300, prelude=False, history=False)
    for line in result.stdout.splitlines():
        if line.startswith("GC_CPU "):
            return line[len("GC_CPU "):].strip()
    return "unknown"


def _assign_matching(api, profile: Profile, name: str, shape: str, args, out: Output):
    """Assign; with --cpu, keep re-rolling (release + assign) until the CPU model matches."""
    pattern = None
    if args.cpu:
        try:
            pattern = re.compile(args.cpu, re.I)
        except re.error as error:
            raise UsageError(f"--cpu is not a valid regular expression: {error}") from None
        if not 1 <= args.max_tries <= 20:
            raise UsageError("--max-tries must be 1-20.")
    tries = args.max_tries if pattern else 1
    attempts: list[dict] = []
    for attempt in range(1, tries + 1):
        out.info(f"Assigning a {shape} CPU runtime for '{profile.name}' as '{name}'"
                 + (f" (try {attempt}/{tries}, want CPU /{args.cpu}/)" if pattern else "") + "...")
        response, _nbh, seconds = assign_tracked(api, profile, shape=shape, name=name, purpose="up",
                                                 force=getattr(args, "force", False))
        _write_session(profile, name, response, shape)
        if pattern is None:
            return response, seconds, attempts
        try:
            model = _cpu_model(profile, name)
        except GcError as error:
            model = f"unknown ({error.reason})"
        attempts.append({"endpoint": response["endpoint"], "cpu": model})
        if pattern.search(model):
            out.info(f"Got {model}.")
            return response, seconds, attempts
        out.info(f"Got {model}; releasing and trying again.")
        release_tracked(api, profile, response["endpoint"], name=name, runtime_id=response.get("runtimeId"))
        _store(profile).remove(name)
    raise GcError("cpu_not_matched", f"No {shape} runtime with a CPU matching /{args.cpu}/ in {tries} tries.",
                  hint="Raise --max-tries, loosen --cpu, or try later; see `measure summarize` for what Colab hands out.",
                  details={"attempts": attempts})


def cmd_adopt(args, out: Output):
    from . import ledger

    profile = _resolve_profile(args)
    if not NAME_RE.match(args.name):
        raise UsageError(f"'{args.name}' is not a valid session name.")
    if args.name in _local_sessions(profile):
        raise GcError("session_exists", f"'{args.name}' already names a runtime in '{profile.name}'.")
    with _api(profile) as api:
        item = next((a for a in api.assignments() if a.endpoint == args.endpoint), None)
    if item is None:
        raise GcError("runtime_not_found", f"{args.endpoint} is not among '{profile.name}''s runtimes.",
                      hint="See: gc_profile ps")
    if item.shape not in UPSTREAM_SHAPE or not item.url or not item.token:
        raise GcError("not_adoptable", f"{args.endpoint} ({item.variant}/{item.shape}) cannot be adopted.")
    _write_session(profile, args.name, item.response(), item.shape)
    if not any(i.get("endpoint") == item.endpoint for i in ledger.open_items()):
        ledger.record("runtime.create", profile=profile.name, email=profile.email, name=args.name,
                      endpoint=item.endpoint, key=item.endpoint, shape=item.shape, purpose="adopt")
    out.result({"profile": profile.name, "name": args.name, **item.public()},
               lambda d: print(f"adopted {d['endpoint']} as '{d['name']}'"))


def _safe_meter(api) -> dict | None:
    try:
        return api.ccu_info()
    except GcError:
        return None


def _ps_rows(profile: Profile, out: Output, *, repair: bool = False) -> list[dict]:
    from . import keepalive, ledger

    with _api(profile) as api:
        live = api.assignments()
        sessions = _local_sessions(profile)
        records = ledger.entries()
        for name, state in sessions.items():
            if any(item.matches(state.endpoint, state.url) for item in live):
                continue
            # Missing from the listing: prune only when a second signal agrees.
            if api.confirm_gone(endpoint=state.endpoint, url=state.url, token=state.token):
                _store(profile).remove(name)
                keepalive.stop(profile, name, quiet=True)
                ledger.record("runtime.gone", profile=profile.name, name=name, endpoint=state.endpoint,
                              key=state.endpoint, note="confirmed gone at ps (reclaimed or released elsewhere)")
                out.warn(f"'{name}' ({state.endpoint}) is gone from the server; pruned it locally.")
            else:
                out.warn(f"'{name}' ({state.endpoint}) is missing from Colab's listing but still answers; kept.")
        sessions = _local_sessions(profile)
        live_endpoints = {a.endpoint for a in live}
        open_runtimes = {i.get("endpoint"): i for i in ledger.open_items(ledger.entries())
                         if i.get("event") == "runtime.create" and i.get("profile") == profile.name}
        orphans = [e for e in open_runtimes if e and e not in live_endpoints
                   and e not in {s.endpoint for s in sessions.values()}]
        if orphans:
            try:
                count = api.ccu_info().get("assignmentsCount")
            except GcError:
                count = None
            if isinstance(count, int) and count <= len(live):
                for endpoint in orphans:
                    ledger.record("runtime.gone", profile=profile.name, name=open_runtimes[endpoint].get("name"),
                                  endpoint=endpoint, key=endpoint,
                                  note="not listed and the meter agrees (reclaimed or released elsewhere)")
            else:
                out.warn(f"{len(orphans)} ledger runtime(s) are not listed but the meter disagrees; kept open.")
        if repair:
            for item in live:
                known = next((i for i in reversed(records) if i.get("event") == "runtime.create"
                              and i.get("endpoint") == item.endpoint and i.get("name")), None)
                if known and known["name"] not in sessions and item.url and item.token:
                    _write_session(profile, known["name"], item.response(), item.shape if item.shape in UPSTREAM_SHAPE
                                   else "standard")
                    out.info(f"repaired local session '{known['name']}' -> {item.endpoint}")
            sessions = _local_sessions(profile)
    by_endpoint = {s.endpoint: name for name, s in sessions.items()}
    rows = []
    for item in live:
        name = by_endpoint.get(item.endpoint)
        created = _ledger_create_at(item.endpoint, records)
        rows.append({"profile": profile.name, "name": name, **item.public(), "createdAt": created,
                     "age": _age(created), "managed": created is not None,
                     "keepalive": keepalive.status(profile, name) if name else None})
    return rows


def cmd_ps(args, out: Output):
    from .cli import _signed_in

    config = Config.load()
    targets = ([p for p in config.all_profiles() if _signed_in(p.name)] if args.all
               else [config.resolve(getattr(args, "profile", None))])
    rows, problems = [], []
    for profile in targets:
        try:
            rows.extend(_ps_rows(profile, out, repair=args.repair))
        except GcError as error:
            problems.append({"profile": profile.name, "error": error.as_dict()})

    def human(d):
        if not d["runtimes"]:
            print("No runtimes.")
        else:
            print(table([[r["profile"], r["name"] or ("?" if r["managed"] else "(foreign)"), r["endpoint"], r["variant"],
                          r["shape"], r["age"] or "-", (r["keepalive"] or {}).get("state", "-")] for r in d["runtimes"]],
                        ["PROFILE", "NAME", "ENDPOINT", "KIND", "SHAPE", "AGE", "KEEPALIVE"]))
        for p in d["problems"]:
            print(f"{p['profile']}: {p['error']['message']}", file=sys.stderr)

    out.result({"runtimes": rows, "problems": problems, "partial": bool(problems) and bool(rows)}, human)
    return 1 if problems else 0


def cmd_down(args, out: Output):
    from . import keepalive, ledger

    if args.include_foreign and not args.all:
        raise UsageError("--include-foreign only makes sense with --all.")
    profile = _resolve_profile(args)
    with _api(profile) as api:
        live = api.assignments()
        sessions = _local_sessions(profile)
        by_endpoint = {s.endpoint: n for n, s in sessions.items()}
        if args.all:
            known = {i.get("endpoint") for i in ledger.entries()
                     if i.get("event") == "runtime.create" and i.get("profile") == profile.name}
            targets = [(by_endpoint.get(a.endpoint), a.endpoint) for a in live
                       if args.include_foreign or a.endpoint in by_endpoint or a.endpoint in known]
            skipped = [a.endpoint for a in live if (by_endpoint.get(a.endpoint), a.endpoint) not in targets]
        else:
            name, _state, endpoint = _pick(profile, args.target, assignments=live)
            targets, skipped = [(name, endpoint)], []
        results = []
        for name, endpoint in targets:
            if name:
                keepalive.stop(profile, name, quiet=True)
                from .tailscale import leave_before_release

                leave_before_release(profile, name, endpoint, out)
            out.info(f"Releasing {name or endpoint}...")
            result = release_tracked(api, profile, endpoint, name=name, state=sessions.get(name) if name else None)
            if name and result["error"] is None:
                _store(profile).remove(name)
            results.append(result)
        meter = _safe_meter(api) or {}
    data = {"profile": profile.name, "runtimes": results, "skippedForeign": skipped,
            "ratePerHour": meter.get("consumptionRateHourly"), "balance": meter.get("currentBalance")}

    def human(d):
        if not d["runtimes"]:
            print("Nothing to release.")
        for r in d["runtimes"]:
            if r["error"]:
                print(f"{r['name'] or r['endpoint']}: FAILED: {r['error']['message']}")
            else:
                state = "released" if r["released"] else "was already gone"
                print(f"{r['name'] or r['endpoint']}: {state}" + ("" if r["verifiedGone"] else " (still listed!)"))
        if d["skippedForeign"]:
            print(f"left alone (not created by gc_profile): {', '.join(d['skippedForeign'])}  "
                  "(add --include-foreign to release them too)")
        if d["balance"] is not None:
            print(f"balance {d['balance']} CU, account rate now {d['ratePerHour']} CU/h")

    out.result(data, human)
    return 0 if all(r["error"] is None and r["verifiedGone"] for r in results) else 1


# ---- exec / sh -----------------------------------------------------------------------------------

def _exec_capture(profile: Profile, name: str, code: str, idle_timeout: float = 600, **kwargs):
    """Run code on the kernel without echoing it; returns kernel.ExecResult."""
    from . import kernel

    return kernel.execute(profile, name, code, timeout=idle_timeout, **kwargs)


def _words(args, field: str) -> list[str]:
    tail = getattr(args, "tail", None)
    return list(tail) if tail is not None else list(getattr(args, field, None) or [])


def _code_from(args) -> str:
    words = _words(args, "code")
    if args.file:
        if words:
            raise UsageError("Give code either with -f FILE or after --, not both.")
        try:
            return Path(args.file).read_text(encoding="utf-8")
        except OSError as error:
            raise UsageError(f"Cannot read {args.file}: {error}") from None
    if words:
        return " ".join(words)
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise UsageError("Give code after --, a file with -f, or pipe it on stdin.",
                     hint="PowerShell drops a bare --; quote it: gc_profile exec dev '--' 'print(1)'")


def _shell_wrapper(command: str) -> str:
    """Kernel code that runs `command` under bash and streams it back.

    A child writes to the kernel process's own fd 1/2, which never reaches the
    cell's output, so both pipes are pumped (by threads, into a queue drained
    on the kernel's main thread) into sys.stdout/sys.stderr as they arrive.
    The exit status becomes SystemExit, which gc_profile turns into its own.
    """
    return f"""import codecs as _cd, queue as _q, subprocess as _sp, sys as _sys, threading as _th
_p = _sp.Popen(['bash', '-lc', {command!r}], stdin=_sp.DEVNULL, stdout=_sp.PIPE, stderr=_sp.PIPE)
_box = _q.Queue()
def _pump(_src, _name):
    for _chunk in iter(lambda: _src.read1(65536), b''):
        _box.put((_name, _chunk))
    _box.put((_name, None))
for _src, _name in ((_p.stdout, 'out'), (_p.stderr, 'err')):
    _th.Thread(target=_pump, args=(_src, _name), daemon=True).start()
_dec = {{'out': _cd.getincrementaldecoder('utf-8')('replace'), 'err': _cd.getincrementaldecoder('utf-8')('replace')}}
_open = 2
while _open:
    _name, _chunk = _box.get()
    _dst = _sys.stdout if _name == 'out' else _sys.stderr
    if _chunk is None:
        _open -= 1
        _dst.write(_dec[_name].decode(b'', final=True))
        continue
    _dst.write(_dec[_name].decode(_chunk))
    _dst.flush()
_rc = _p.wait()
if _rc:
    raise SystemExit(_rc)
"""


def _run_code(args, out: Output, code: str):
    from . import kernel

    profile = _resolve_profile(args)
    name, _state, _endpoint = _named(profile, args.target)
    if out.json:
        result = kernel.execute(profile, name, code, timeout=args.timeout)
        out.result({"profile": profile.name, "name": name, "remoteExitCode": result.exit_code,
                    "stdout": result.stdout, "stderr": result.stderr})
    else:
        result = kernel.execute(profile, name, code, timeout=args.timeout,
                                on_stdout=kernel.stream_to_console, on_stderr=kernel.stream_to_stderr)
    # The process exit code is the remote code's, as with ssh; JSON says so explicitly.
    return result.exit_code


def cmd_exec(args, out: Output):
    return _run_code(args, out, _code_from(args))


def cmd_sh(args, out: Output):
    words = _words(args, "cmd")
    if not words:
        raise UsageError("Give the command after --, e.g. gc_profile sh dev -- uname -a",
                         hint="PowerShell drops a bare --; quote it: gc_profile sh dev '--' uname -a")
    text = words[0] if len(words) == 1 else shlex.join(words)
    return _run_code(args, out, _shell_wrapper(text))


# ---- ssh ------------------------------------------------------------------------------------------

def _system_tool(name: str) -> str | None:
    """Find a tool on PATH without ever picking one from the current directory."""
    path = os.environ.get("PATH", "")
    if os.name == "nt":
        cwd = os.path.normcase(os.path.abspath(os.getcwd()))
        path = os.pathsep.join(p for p in path.split(os.pathsep)
                               if p and os.path.normcase(os.path.abspath(p)) != cwd)
    return shutil.which(name, path=path)


def ssh_key(profile: Profile) -> Path:
    """A per-profile ed25519 key (Colab refuses RSA), made on first use."""
    key = profile_home(profile.name) / ".ssh" / "id_ed25519"
    if not key.exists():
        key.parent.mkdir(parents=True, exist_ok=True)
        keygen = _system_tool("ssh-keygen")
        if not keygen:
            raise GcError("ssh_missing", "ssh-keygen is not on PATH.",
                          hint="Install the OpenSSH client (Windows: Settings > Optional features > OpenSSH Client).",
                          exit_code=2)
        try:
            subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-C", f"gc_profile-{profile.name}", "-f", str(key)],
                           check=True, stdin=subprocess.DEVNULL, capture_output=True, creationflags=no_window())
        except subprocess.CalledProcessError as error:
            raise GcError("ssh_keygen_failed", f"ssh-keygen failed: {(error.stderr or b'').decode(errors='replace')[-300:]}")
    return key


def _ready_for_upstream(profile: Profile) -> None:
    """Fail fast before handing over to the official CLI, which would otherwise
    run its own sign-in (no email check) - on the SSH byte stream, under a ProxyCommand."""
    from . import oauth

    oauth.load_credentials(profile)


def cmd_ssh(args, out: Output):
    from . import upstream

    profile = _resolve_profile(args)
    name, _state, _endpoint = _named(profile, args.target)
    _ready_for_upstream(profile)
    command = _words(args, "cmd")
    argv = ["ssh", "-s", name, "-i", str(ssh_key(profile))]
    if args.force:
        argv.append("--force")
    if command:
        argv += ["--", *command]
    return upstream.exec_passthrough(profile, argv)


def cmd_proxy(args, out: Output):
    """ProxyCommand target for ssh-config: bridges stdio to the runtime's SSH WebSocket.

    Refuses rather than letting the official bridge auto-create a runtime for a
    session that is gone (it would, silently, and outside the ledger).
    """
    from . import upstream

    profile = _resolve_profile(args)
    sessions = _local_sessions(profile)
    state = sessions.get(args.target)
    if state is None:
        raise GcError("session_not_found", f"No runtime '{args.target}' in profile '{profile.name}' (released?).",
                      hint=f"Start it again with gc_profile -p {profile.name} up {args.target}, "
                           "then rerun gc_profile ssh-config --write.")
    if args.endpoint and state.endpoint != args.endpoint:
        raise GcError("session_replaced", f"'{args.target}' is now {state.endpoint}, not {args.endpoint}.",
                      hint=f"Rerun: gc_profile -p {profile.name} ssh-config {args.target} --write")
    _ready_for_upstream(profile)
    return upstream.exec_passthrough(profile, ["ssh", "--proxy-mode", "-s", args.target, "-i", str(ssh_key(profile))])


def _launcher_argv() -> list[str]:
    return [Path(sys.executable).as_posix(), "-m", "gcprofile"]


def _ssh_quote(value: str) -> str:
    """Quote one ssh_config value (paths with spaces would break the whole file)."""
    return f'"{value}"' if re.search(r'[\s#"]', value) else value


def cmd_ssh_config(args, out: Output):
    from .config import data_dir
    from .fsutil import atomic_write as write

    profile = _resolve_profile(args)
    name, _state, endpoint = _named(profile, args.target)
    key = ssh_key(profile)
    host = args.host or f"gc-{profile.name}-{name}"
    argv = _launcher_argv() + ["--config", config_path().as_posix(), "-p", profile.name, "-q", "proxy", name,
                               "--endpoint", endpoint]
    proxy = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    known_hosts = (profile_home(profile.name) / ".ssh" / "known_hosts").as_posix()
    # One host-key alias per runtime: the first connection records its key
    # (accept-new) and later ones verify it. A new runtime under the same name
    # gets a new alias when this block is rewritten (proxy refuses until then),
    # so "host key changed" - which also disables the port forwarding VS Code
    # needs - never happens.
    block = "\n".join([
        f"Host {host}",
        "    HostName colab-runtime",
        "    User root",
        f"    HostKeyAlias colab-{endpoint}",
        f"    IdentityFile {_ssh_quote(key.as_posix())}",
        "    IdentitiesOnly yes",
        f"    ProxyCommand {proxy}",
        "    StrictHostKeyChecking accept-new",
        f"    UserKnownHostsFile {_ssh_quote(known_hosts)}",
        "    ServerAliveInterval 30",
        "    ControlMaster no",
        "",
    ])
    written = None
    include_target = (data_dir() / "ssh_config").as_posix()
    if args.write:
        target = data_dir() / "ssh_config"
        existing = target.read_text(encoding="utf-8") if target.exists() else ""
        pattern = re.compile(rf"^Host {re.escape(host)}\n(?:[ \t]+.*\n?)*", re.M)
        updated = pattern.sub(lambda _m: block, existing) if pattern.search(existing) else existing + block
        write(target, updated.encode("utf-8"))
        written = str(target)
    data = {"profile": profile.name, "name": name, "host": host, "config": block, "written": written,
            "include": f"Include {_ssh_quote(include_target)}"}

    def human(d):
        print(d["config"])
        if written:
            print(f"# written to {written}; add this line at the TOP of ~/.ssh/config once:\n# {d['include']}",
                  file=sys.stderr)

    out.result(data, human)


# ---- files ------------------------------------------------------------------------------------------

def _contents(profile: Profile, name: str):
    from .compat import contents_client
    from .kernel import _fresh_state

    _store_, state = _fresh_state(profile, name)
    return contents_client(state)


def _remote(path: str) -> str:
    """Contents API paths are relative to the runtime's root (`/content/x` -> `content/x`)."""
    return PurePosixPath(path).as_posix().lstrip("/")


def upload_stream(profile: Profile, name: str, remote: str, stream, size: int) -> None:
    """Upload through the Jupyter contents API in chunks.

    Chunk 1 (re)creates the file, 2..n append, -1 appends and finishes; a
    single piece is just chunk 1, so an existing remote file is replaced,
    never appended to.
    """
    import requests

    client = _contents(profile, name)
    try:
        index = 1
        while True:
            piece = stream.read(UPLOAD_CHUNK)
            last = stream.tell() >= size
            chunk = 1 if index == 1 else (-1 if last else index)
            payload = {"name": remote.rsplit("/", 1)[-1], "path": remote, "type": "file", "format": "base64",
                       "content": base64.b64encode(piece).decode("ascii"), "chunk": chunk}
            client._request("PUT", remote, json_data=payload)
            if last:
                break
            index += 1
    except (requests.RequestException, FileNotFoundError) as error:
        raise GcError("upload_failed", f"Upload to /{remote} failed: {error}") from None


def upload_bytes(profile: Profile, name: str, remote: str, data: bytes) -> None:
    import io

    upload_stream(profile, name, remote, io.BytesIO(data), len(data))


def cmd_put(args, out: Output):

    profile = _resolve_profile(args)
    name, _s, _e = _named(profile, args.target)
    local = Path(args.local)
    if not local.is_file():
        raise UsageError(f"{local} is not a file.")
    remote = _remote(args.remote or f"/content/{local.name}")
    if remote.endswith("/"):
        remote += local.name
    size = local.stat().st_size
    with open(local, "rb") as stream:
        upload_stream(profile, name, remote, stream, size)
    out.result({"profile": profile.name, "name": name, "local": str(local), "remote": "/" + remote, "bytes": size},
               lambda d: print(f"uploaded {d['local']} -> {d['remote']} ({d['bytes']} bytes)"))


def cmd_get(args, out: Output):
    import requests

    profile = _resolve_profile(args)
    name, _s, _e = _named(profile, args.target)
    remote = _remote(args.remote)
    local = Path(args.local) if args.local else Path(PurePosixPath(remote).name)
    if local.is_dir():
        local = local / PurePosixPath(remote).name
    client = _contents(profile, name)
    try:
        item = client._request("GET", remote, params={"format": "base64", "type": "file", "content": "1"})
    except FileNotFoundError:
        raise GcError("remote_not_found", f"/{remote} does not exist on '{name}'.") from None
    except requests.RequestException as error:
        raise GcError("download_failed", f"Download of /{remote} failed: {error}") from None
    if item.get("type") != "file":
        raise UsageError(f"/{remote} is a {item.get('type')}, not a file.")
    content = item.get("content") or ""
    data = base64.b64decode(content) if item.get("format") == "base64" else content.encode("utf-8")
    atomic_write(local, data)
    out.result({"profile": profile.name, "name": name, "remote": "/" + remote, "local": str(local), "bytes": len(data)},
               lambda d: print(f"downloaded {d['remote']} -> {d['local']} ({d['bytes']} bytes)"))


# ---- keep-alive ---------------------------------------------------------------------------------------

def _keepalive_start(profile: Profile, name: str, *, interval: float, mode: str, max_hours: float, out: Output):
    from . import keepalive

    status = keepalive.start(profile, name, interval_minutes=interval, mode=mode, max_hours=max_hours)
    out.info(f"Keep-alive for '{name}': {status['state']} (pid {status.get('pid')}, every {interval:g} min, {mode}).")
    return status


def cmd_keepalive(args, out: Output):
    from . import keepalive

    profile = _resolve_profile(args)
    if args.action == "run":  # the detached supervisor itself
        return keepalive.run(profile, args.target, interval_minutes=args.interval, mode=args.mode,
                             max_hours=args.max_hours)
    if args.action == "resume":
        resumed = keepalive.resume(profile, out=out)
        out.result({"profile": profile.name, "resumed": resumed},
                   lambda d: print("\n".join(f"resumed {r['name']} (pid {r.get('pid')})" for r in d["resumed"])
                                   or "Nothing to resume."))
        return
    if args.action == "status" and args.target is None:
        rows = keepalive.all_status(profile)
        out.result({"profile": profile.name, "keepalives": rows},
                   lambda d: print(table([[r["name"], r["state"], r.get("pid"), r.get("lastOkAt"), r.get("pings")]
                                          for r in d["keepalives"]], ["NAME", "STATE", "PID", "LAST OK", "PINGS"])
                                   if d["keepalives"] else "No keep-alives."))
        return
    if args.action == "start":
        _check_interval(args.interval)
        if not 0 < args.max_hours <= 168:
            raise UsageError("--max-hours must be more than 0 and at most 168.")
        name, _s, _e = _named(profile, args.target)
        status = _keepalive_start(profile, name, interval=args.interval, mode=args.mode,
                                  max_hours=args.max_hours, out=out)
    else:
        name = args.target if args.target else _named(profile, None)[0]
        status = keepalive.stop(profile, name) if args.action == "stop" else keepalive.status(profile, name)
    out.result({"profile": profile.name, **status},
               lambda d: print(kv([(k, v) for k, v in d.items() if k != "profile"])))


def register():
    from .cli import HANDLERS

    HANDLERS.update({
        "up": cmd_up, "adopt": cmd_adopt, "ps": cmd_ps, "down": cmd_down, "exec": cmd_exec, "sh": cmd_sh, "ssh": cmd_ssh,
        "proxy": cmd_proxy, "ssh-config": cmd_ssh_config, "put": cmd_put, "get": cmd_get,
        "keepalive": cmd_keepalive,
    })


register()
