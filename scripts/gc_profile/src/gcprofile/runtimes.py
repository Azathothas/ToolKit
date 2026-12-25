"""Runtime lifecycle: up, ps, down, exec, sh, ssh, ssh-config, put, get, keep-alive.

Runtimes created here are written into the profile's own copy of the
official CLI's sessions.json, so `gc_profile colab -- exec -s NAME` and every
other official command work on them unchanged. Every assignment is announced
in the ledger before it is requested (`runtime.assigning`, keyed by its nbh)
and recorded the moment Colab returns it, so even a process killed mid-assign
leaves a trace that `ps` and `down --all` reconcile: nothing can be created
and forgotten.
"""

from __future__ import annotations

import base64
import contextlib
import os
import re
import shlex
import socket
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from .config import NAME_RE, Config, Profile, config_path, device_name, profile_home, sessions_path
from .errors import GcError, UsageError
from .fsutil import find_tool, no_window
from .kernel import _raw_activity, activity, forget_activity, note_activity, remember_proxy, take_back_activity
from .keepalive import MAX_INTERVAL
from .output import Output, kv, rows_error, table

SHAPE_ALIASES = {"standard": "standard", "std": "standard", "highmem": "highmem", "high-mem": "highmem",
                 "hm": "highmem", "high-ram": "highmem"}
UPSTREAM_SHAPE = {"standard": "STANDARD", "highmem": "HIGH_RAM"}
KEEPALIVE_MINUTES = (1.0, MAX_INTERVAL)
UPLOAD_CHUNK = 8 << 20
# put/get in parallel (measured 2026-12-10 from a PC with a ~46 Mbit/s uplink to a us-west3 runtime, RTT ~260 ms:
# one stream of 4 MiB contents-API parts 0.75 MB/s, eight 6.0 MB/s, the uplink itself). Each part is one request
# through Colab's proxy, whose round trip, not the line, limits a single stream.
TRANSFER_STREAMS = 8
TRANSFER_PART = 4 << 20
PART_RETRIES = 3
# Observed on Colab Pro: the 4th concurrent CPU runtime is refused with 412. The default of the local
# check (runtime_cap): a profile's `maxRuntimes` or GC_PROFILE_MAX_RUNTIMES moves it, 0 turns it off.
RUNTIME_CAP = 3
MAX_RUNTIMES_ENV = "GC_PROFILE_MAX_RUNTIMES"
# An assign intent of a live process younger than this is still in progress: reconciling leaves it alone.
STALE_INTENT = timedelta(minutes=30)
# An assign whose outcome is unknown (network error, 5xx, a killed process) may still complete on
# Colab's side (the public API's operation runs up to 10 min): until its intent is this old, an
# empty `find` does not close it.
ASSIGN_GRACE = timedelta(minutes=15)
# An intent Colab cannot be asked about (its backend fails or refuses to answer) is closed at this
# age: past STALE_INTENT and the public API's 10-minute create operation, nothing is in flight.
INTENT_MAX = timedelta(minutes=45)
# `up NAME` with an assign of NAME in doubt asks Colab this many more times, this far apart, before refusing.
IN_DOUBT_POLLS, IN_DOUBT_POLL_SECONDS = 3, 5
# Observed (measurements/README.md): Colab reclaims a CPU runtime about 3 h after its kernel last ran
# something (the earliest reclaim measured: between minute 176.3 and 181.4); keep-alive pings do not
# count, kernel executions do. `expectedReclaimAt` is this past the last activity gc_profile knows of
# (or the assignment): just before the earliest measured reclaim, for planning, not a promise.
IDLE_RECLAIM = timedelta(minutes=175)
# No measurement runs longer (lifetime's --max-hours is at most 168): one whose start is older is over,
# whatever process now has its pid.
MEASURE_MAX = timedelta(hours=170)
# A runtime whose only "gone" signal is the meter (no session, so no proxy to ask, or a proxy that cannot be asked) is
# taken for gone only when the listing missed it, the meter agreeing, at a check this much earlier too: about the
# proxy's measured linger after an unassign, past one glitch of the listing and meter (one Colab service).
ORPHAN_DEBOUNCE = timedelta(minutes=3)
# A first miss older than this says nothing about now: the next one starts the wait again.
MISS_STALE = timedelta(minutes=30)
# judge_gone's answer for a runtime missing at one check only: reported "missing (unconfirmed)", nothing pruned.
UNCONFIRMED = "unconfirmed"
# Answers after which nothing can land under the nbh, once `find` confirms nothing did.
REFUSALS = ("throttled", "too_many_assignments", "rate_limited")
LABEL_RE = re.compile(r"[A-Za-z0-9_.-]{1,63}\Z")


def add_commands(add) -> None:
    p = add("up", "assign a runtime: CPU, or a GPU/TPU with --gpu/--tpu (idempotent per name, across --profiles "
                  "too)", ("start", "new"))
    p.add_argument("name_pos", nargs="?", metavar="NAME", help="session name (same as --name)")
    p.add_argument("--name", help="session name (default: random 6 hex)")
    p.add_argument("--shape", help="standard | highmem (default standard); an existing NAME of another "
                                   "shape is refused")
    p.add_argument("--high-mem", action="store_true", help="same as --shape highmem")
    p.add_argument("--gpu", metavar="LIST",
                   help="a GPU runtime: T4, L4, A100, G4 or H100; a comma list (L4,T4) is tried in order, then the "
                        "next profile of --profiles. One Colab has no capacity for is accelerator_unavailable and backs "
                        "off for 5 min in that profile; the account is not throttled")
    p.add_argument("--tpu", metavar="LIST", help="a TPU runtime: V5E1 or V6E1 (a comma list as --gpu)")
    p.add_argument("--keepalive", type=float, nargs="?", const=20.0, metavar="MIN",
                   help=f"start a keep-alive supervisor (default every 20 min, at most {MAX_INTERVAL:g}; exec mode): "
                        "Colab reclaims a runtime whose kernel ran nothing for about 3 h")
    p.add_argument("--max-hours", type=float, default=24.0,
                   help="with --keepalive: stop the supervisor after this long (default 24, max 168); not a "
                        "promise that the runtime lives that long (see README: Runtimes)")
    p.add_argument("--release-at-end", action="store_true",
                   help="with --keepalive: release the runtime when --max-hours ends, instead of leaving it to bill "
                        "until Colab reclaims it about 3 h later")
    p.add_argument("--drive-token", action="store_true",
                   help=f"write a drive.file token into the runtime ({'/dev/shm/gc_profile/drive-token.json'}); with "
                        "--keepalive, kept fresh by it (see drive setup)")
    p.add_argument("--wait", action="store_true", help="also start the kernel and wait until it answers")
    p.add_argument("--cpu", metavar="REGEX",
                   help="re-roll until /proc/cpuinfo's model matches (e.g. EPYC); rejected runtimes are released")
    p.add_argument("--max-tries", type=int, default=5,
                   help="with --cpu: allocations to try (default 5, never more than the account's assign budget "
                        "has left)")
    p.add_argument("--profiles", help="failover list: the first of these profiles that can assign now "
                                      "(not throttled, under budget and its runtime cap) gets the runtime")
    p.add_argument("--label", action="append", default=[], metavar="K=V",
                   help="tag the runtime in the ledger (repeatable); shown by ps, selectable by down --all --label")
    p.add_argument("--force", action="store_true",
                   help="ignore the local assign budget, cooldown and cap check, and an earlier assign of NAME whose "
                        "outcome is unknown")

    p = add("adopt", "give a runtime gc_profile did not start a local name (e.g. one opened in a browser)")
    p.add_argument("endpoint", nargs="?", help="endpoint from gc_profile ps")
    p.add_argument("--name")
    p.add_argument("--all-unnamed", action="store_true",
                   help="adopt every listed runtime that has no local name (another machine's, a browser's)")

    p = add("ps", "list runtimes on the server, with local names and age", ("sessions",))
    p.add_argument("--all", action="store_true", help="every signed-in profile")
    p.add_argument("--repair", action="store_true",
                   help="re-create lost local sessions for live runtimes the ledger knows by name")
    p.add_argument("--no-prune", action="store_true",
                   help="read-only: change nothing (no pruning of vanished runtimes, no ledger writes, no settling "
                        "of assigns of unknown outcome)")

    p = add("down", "release a runtime (unassign) and stop its keep-alive", ("stop",))
    p.add_argument("target", nargs="?", help="session name or endpoint (default: the only one)")
    p.add_argument("--all", action="store_true", help="every runtime gc_profile knows for the profile")
    p.add_argument("--all-profiles", action="store_true", help="--all, for every signed-in profile")
    p.add_argument("--include-foreign", action="store_true",
                   help="with --all: also runtimes gc_profile did not create (browser notebooks, GPUs)")
    p.add_argument("--label", action="append", default=[], metavar="K=V",
                   help="with --all: only runtimes started with these labels")
    p.add_argument("--forget", action="store_true",
                   help="escape hatch for one NAME that Colab no longer lists but nothing can confirm gone: drop "
                        "its session and close it in the ledger unverified (if it still runs, it bills untracked)")

    p = add("exec", "run Python on a runtime's kernel: -- CODE, -f FILE, or -f - (stdin)")
    p.add_argument("target", nargs="?", help="session name (default: the only one)")
    p.add_argument("code", nargs="*", help=argparse_hidden())
    p.add_argument("-f", "--file", help="file with the code; - reads stdin (--file=- under Windows PowerShell 5.1 "
                                        "-File, which refuses a lone -)")
    p.add_argument("--timeout", type=float, default=0,
                   help="idle timeout in seconds (0: none); on timeout the cell is interrupted")

    p = add("sh", "run a bash command on a runtime through its kernel (no SSH needed)", ("shell",))
    p.add_argument("target", nargs="?")
    p.add_argument("cmd", nargs="*", help=argparse_hidden())
    p.add_argument("--timeout", type=float, default=0,
                   help="idle timeout in seconds (0: none); on timeout the command is interrupted")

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

    p = add("put", "upload a local file (default destination /content/NAME; relative paths are under /content)")
    p.add_argument("target")
    p.add_argument("local")
    p.add_argument("remote", nargs="?")
    p.add_argument("--streams", type=int, default=TRANSFER_STREAMS,
                   help=f"parallel requests (default {TRANSFER_STREAMS}; 1: one sequential stream); a file larger than "
                        f"one part goes up in {TRANSFER_PART >> 20} MiB parts, joined and SHA-256-checked on the runtime")

    p = add("get", "download a file from a runtime (relative paths are under /content; default: into the "
                   "current directory)")
    p.add_argument("target")
    p.add_argument("remote")
    p.add_argument("local", nargs="?")
    p.add_argument("--streams", type=int, default=1,
                   help="parallel ranged requests (default 1: measured, one stream already filled a 90 Mbit/s "
                        "downlink; more help only where one request's round trip is the limit)")

    p = add("fetch", "have the runtime download a URL itself (its own internet path, ~90 MB/s measured; nothing "
                     "passes through this machine or the tailnet)")
    p.add_argument("target", metavar="NAME")
    p.add_argument("url", metavar="URL", help="http(s) URL; a credential in it never reaches output or the kernel's "
                                              "history")
    p.add_argument("remote", nargs="?", metavar="REMOTE", help="destination (default /content/ + the URL's file name)")
    p.add_argument("--sha256", help="refuse (and delete) the file unless its SHA-256 is this")
    p.add_argument("--timeout", type=float, default=3600, help="seconds the download may take (default 3600)")

    p = add("keepalive", "run a no-op on an idle runtime's kernel every N minutes: Colab reclaims a runtime "
                         "whose kernel ran nothing for about 3 h")
    p.add_argument("action", choices=("start", "stop", "status", "resume", "run"), metavar="{start,stop,status,resume}",
                   help="resume restarts supervisors that died (reboot, crash) or gave up after repeated "
                        "failures, for runtimes still up")
    p.add_argument("target", nargs="?")
    p.add_argument("--interval", type=float, default=20.0,
                   help=f"minutes between cycles (default 20, at most {MAX_INTERVAL:g})")
    p.add_argument("--mode", choices=("ping", "exec", "both"), default="exec",
                   help="exec (default): a no-op kernel execution; ping: the keep-alive route (tunnel backend "
                        "only; measured: it alone does not keep a runtime from being reclaimed); both")
    p.add_argument("--max-hours", type=float, default=24.0,
                   help="stop the supervisor after this long (default 24, max 168); not a promise that the "
                        "runtime lives that long")
    p.add_argument("--release-at-end", action="store_true",
                   help="start: release the runtime when --max-hours ends (it would otherwise bill until Colab "
                        "reclaims it, about 3 h later)")
    p.add_argument("--drive-token", action="store_true",
                   help="start: keep a fresh drive.file token in the runtime's /dev/shm (needs drive setup; interval "
                        "at most 30 min, as a token lasts an hour)")
    p.add_argument("--endpoint", help=argparse_hidden())  # run: the runtime the supervisor keeps
    p.add_argument("--spawn-token", help=argparse_hidden())  # run: the start that spawned it (keepalive.record_self)
    p.add_argument("--all-profiles", action="store_true",
                   help="with resume: every signed-in profile (for a boot or logon task)")
    p.add_argument("--history", action="store_true",
                   help="with status and no NAME: also the stopped supervisors of runtimes long gone")

    from . import accounting, drive, install, measure, tailscale

    measure.add_commands(add)
    tailscale.add_commands(add)
    drive.add_commands(add)
    accounting.add_commands(add)
    install.add_commands(add)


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
    from .compat import state_store

    path = sessions_path(profile.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    return state_store(str(path))


def _local_sessions(profile: Profile) -> dict:
    return _store(profile).list()


def sessions_readable(profile: Profile) -> bool:
    """False when the profile's sessions.json (and gc_profile's copy of it) does not parse: its names are unknown, not gone."""
    from .compat import read_sessions

    try:
        return read_sessions(_store(profile)) is not None
    except Exception:  # noqa: BLE001
        return False


def require_sessions(profile: Profile) -> None:
    """Refuse before anything is assigned (or adopted) while the profile's sessions cannot be read: the
    runtime's session could not be written afterwards, and it would bill without a name."""
    if not sessions_readable(profile):
        raise GcError("sessions_unreadable", f"{sessions_path(profile.name)} (and gc_profile's copy of it) does not parse; a new "
                      "runtime's session could not be saved, so nothing was assigned.",
                      hint=f"Fix or remove the file (gc_profile -p {profile.name} ps --repair rebuilds sessions from "
                           "the listing and the ledger), then retry.")


def ledger_new_sessions(profile: Profile, before: set, command: str, *, listed: set | None = None,
                        backend: str | None = None) -> list[str]:
    """Record every session whose endpoint has no open runtime.create in the ledger (a parallel `up` records
    its own; one gc_profile released or saw gone is never new); returns their endpoints. One not in `before`
    (what the official CLI was handed) is the official CLI's (`purpose: colab`); one that was is a session
    whose record was lost, e.g. a pass-through that ended while the ledger could not be read
    (`purpose: reconciled`, `assignedAt: null`: it was assigned at some unknown time before this line).
    `listed`: only these endpoints (ps: what Colab lists)."""
    from . import ledger
    from .upstream import PASSTHROUGH_BACKEND

    known = {i.get("endpoint") for i in ledger.open_items() if i.get("event") == "runtime.create"} \
        | ledger.released_endpoints()
    created = []
    for name, state in _local_sessions(profile).items():
        if not state.endpoint or state.endpoint in known or (listed is not None and state.endpoint not in listed):
            continue
        new = state.endpoint not in before
        ledger.record("runtime.create", profile=profile.name, email=profile.email, name=name,
                      endpoint=state.endpoint, key=state.endpoint, backend=backend or PASSTHROUGH_BACKEND,
                      purpose="colab" if new else "reconciled",
                      shape="highmem" if state.machine_shape == "HIGH_RAM" else "standard",
                      accelerator=state.accelerator, **({} if new else {"assignedAt": None}),
                      note=f"created by the official CLI (colab {command})" if new else
                      f"a session the ledger had no open runtime.create for (found at {command})")
        created.append(state.endpoint)
    return created


def _ended(records: list[dict]) -> dict:
    """endpoint -> the ledger's runtime.release or runtime.gone for it, unless a later runtime.create names it
    again (ledger.ended)."""
    from . import ledger

    return ledger.ended(records)


def missing_sessions(profile: Profile, live, sessions: dict, records: list[dict] | None = None) -> list[dict]:
    """Listed runtimes the ledger knows by a name that has no local session (lost, or a torn file)."""
    from . import ledger

    records = ledger.entries() if records is None else records
    named = {state.endpoint for state in sessions.values()}
    missing = []
    for item in live:
        if item.endpoint in named:
            continue
        known = next((i for i in reversed(records) if i.get("event") == "runtime.create"
                      and i.get("profile") == profile.name and i.get("endpoint") == item.endpoint and i.get("name")),
                     None)
        if known and known["name"] not in sessions:
            missing.append({"name": known["name"], "endpoint": item.endpoint})
    return missing


def _liveness(state) -> dict:
    """What confirm_gone needs from a local session (its proxy is the second signal)."""
    return {"endpoint": state.endpoint, "url": state.url, "token": state.token, "expires": state.token_expires_at}


def forget_gone(profile: Profile, name: str | None, endpoint: str, *, note: str, defer_unminted: bool = False,
                released: bool = False, **fields) -> str | None:
    """A runtime two signals agree is gone: record runtime.gone (first: a sessions file that still names it
    never brings it back), then drop its local session (if NAME is still that runtime), activity file and first
    miss. Its tailnet join is closed too (tailscale.close_gone_join); returns what to add to the caller's
    warning about a node whose key gc_profile did not mint, or None (`defer_unminted`: see close_gone_join).
    `released` (a `colab stop` through the pass-through, confirmed gone; or one Colab still listed after it,
    ledger.stop_requested): runtime.release with verifiedGone instead, and the join closes with reason
    runtime_released. `fields` go into the record."""
    from . import ledger
    from .tailscale import close_gone_join

    released = released or ledger.stop_requested(endpoint)
    ledger.record("runtime.release" if released else "runtime.gone", profile=profile.name, name=name,
                  endpoint=endpoint, key=endpoint, note=note, **({"verifiedGone": True} if released else {}),
                  **fields)
    if name:
        _store(profile).remove_if(name, endpoint)
    forget_activity(profile, endpoint)
    _missed(profile, found=[endpoint])
    return close_gone_join(profile, name, endpoint, defer_unminted=defer_unminted,
                           reason="runtime_released" if released else "runtime_gone")


def close_ended_joins(profile: Profile, records: list[dict] | None = None, *,
                      endpoint: str | None = None) -> dict[str, str]:
    """Each of the profile's open tailscale.join records (only ENDPOINT's, if given) whose runtime the ledger has
    as released or gone (ledger.ended), left open by an older gc_profile or a path that never closed it:
    tailscale.close_gone_join closes it. Returns endpoint -> the warning about a node whose key gc_profile did
    not mint (said once: the join is closed now)."""
    from . import ledger
    from .tailscale import close_gone_join

    records = ledger.entries() if records is None else records
    ended = ledger.ended(records)
    warnings = {}
    for item in ledger.open_items(records):
        at = item.get("endpoint")
        if (item.get("event") == "tailscale.join" and item.get("profile") == profile.name and at in ended
                and endpoint in (None, at)):
            tailnet = close_gone_join(profile, item.get("name"), at, reason="runtime_released"
                                      if ended[at].get("event") == "runtime.release" else "runtime_gone")
            if tailnet:
                warnings[at] = tailnet
    return warnings


def reopen_relisted(profile: Profile, endpoint: str, end: dict, *, name: str | None = None,
                    backend: str | None = None, records: list[dict] | None = None) -> dict:
    """Colab lists ENDPOINT, yet the ledger records its end (END: a runtime.gone or runtime.release, e.g. a wrong
    meter-only verdict): being listed is positive evidence, so a runtime.create with `purpose: relisted` reopens
    it (ledger.ended drops the stale end, `ledger --open` shows it, and it is released or pruned like any other).
    Like a `reconciled` record, `assignedAt: null`: it assigns nothing, so it never counts against the budget."""
    from . import ledger

    created = _created(endpoint, records)
    keep = {k: created.get(k) for k in ("email", "name", "backend", "runtimeId", "shape", "accelerator", "labels",
                                        "run", "unconfirmed")}
    keep.update(email=keep["email"] or profile.email, name=name or keep["name"],
                backend=keep["backend"] or backend)
    return ledger.record("runtime.create", profile=profile.name, endpoint=endpoint, key=endpoint, **keep,
                         purpose="relisted", assignedAt=None,
                         note=f"listed by Colab after the ledger recorded its end ({end.get('event')} at "
                              f"{end.get('at')})")


def judge_gone(api, profile: Profile, liveness: dict):
    """confirm_gone, with a meter verdict debounced like ps's orphans: True (its proxy answered 404/410, or the meter
    agreed at this check and at one at least ORPHAN_DEBOUNCE earlier), UNCONFIRMED (the meter agreed, but no such
    earlier check did: "missing (unconfirmed)", nothing to prune yet), False (listed, answering, or the meter
    counts more) or None (no second signal). `liveness`: endpoint, url, token, expires (_liveness)."""
    signal = api.gone_signal(**liveness)
    endpoint = liveness["endpoint"]
    if signal == "meter":
        first = _missed(profile, missing=[endpoint]).get(endpoint)
        return True if first and datetime.now(timezone.utc) - first >= ORPHAN_DEBOUNCE else UNCONFIRMED
    if signal is False:
        _missed(profile, found=[endpoint])
    return None if signal is None else bool(signal)


def stop_bound_supervisor(profile: Profile, name: str | None, endpoint: str, *, reason: str) -> dict | None:
    """Stop NAME's keep-alive only when it is bound to ENDPOINT (or records no endpoint, and NAME's session
    still names ENDPOINT): never a supervisor of a later runtime that took the name. Its answer, or None."""
    from . import keepalive

    if not name:
        return None
    bound = keepalive.status(profile, name).get("endpoint")
    if bound is None:
        session = _local_sessions(profile).get(name)
        if session is None or session.endpoint != endpoint:
            return None
    elif bound != endpoint:
        return None
    return keepalive.stop(profile, name, reason=reason)


def _owner(profile: Profile, name: str | None, endpoint: str, records: list[dict]) -> str | None:
    """The live process that watches this runtime and records its end itself, if any.

    A running keep-alive supervisor of this very runtime (not one left from an
    earlier runtime of that name), or the measurement (run, lifetime) on this
    host that assigned it and has not finished: the same process, by pid and
    start time, and younger than MEASURE_MAX. `ps` leaves such a runtime to
    its owner: pruning it there would pull the session from under a running
    experiment or supervisor.
    """
    from . import keepalive, ledger

    if name:
        supervisor = keepalive.status(profile, name)
        watched = supervisor.get("endpoint") or getattr(_local_sessions(profile).get(name), "endpoint", None)
        if supervisor.get("state") in keepalive.LIVE and watched == endpoint:
            return f"its keep-alive (pid {supervisor.get('pid')})"
    created = _created(endpoint, records)
    run = created.get("run")
    if not (run and created.get("host") == socket.gethostname()
            and keepalive.same_process(created.get("pid"), created.get("pidStarted"))):
        return None
    now = datetime.now(timezone.utc)
    for item in ledger.open_items(records):
        at = ledger.parse_at(item.get("at"))
        if item.get("event") == "measure.start" and item.get("run") == run and at and now - at < MEASURE_MAX:
            return f"{created.get('purpose') or 'measure'} run {run} (pid {created.get('pid')})"
    return None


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
    _known_end(profile, target)
    raise GcError("session_not_found", f"No runtime named '{target}' in profile '{profile.name}'.",
                  hint="See: gc_profile ps")


def _runtime_rate(created: dict | None, accelerator: str | None, shape: str | None) -> float | None:
    """A runtime's CU/h: what its runtime.create recorded (measured on the meter at assign), else the tables."""
    from .accelerators import rate

    recorded = (created or {}).get("cuPerHour")
    if isinstance(recorded, (int, float)):
        return recorded
    endpoint = (created or {}).get("endpoint")
    if endpoint:
        from . import ledger

        for item in reversed(ledger.entries()):
            if item.get("event") == "runtime.rate" and item.get("endpoint") == endpoint:
                if isinstance(item.get("cuPerHour"), (int, float)):
                    return item["cuPerHour"]
                break
    return rate((created or {}).get("accelerator") or accelerator, shape)


def _shape_rate(shape: str | None) -> float | None:
    from .accounting import SHAPES

    return (SHAPES.get(shape or "standard") or {}).get("cuPerHour")


def _known_end(profile: Profile, name: str) -> None:
    """A NAME with no session that the ledger knows: released or gone (runtime_gone, with when), or an assign of
    it still in doubt (assign_in_doubt). Says nothing for a name the ledger never had."""
    from . import ledger

    pending = _pending_assigns(profile.name, name=name)
    if pending:
        raise _assign_in_doubt(profile, name, pending)
    last = None
    for item in ledger.entries():
        if item.get("profile") == profile.name and item.get("name") == name and item.get("event") in (
                "runtime.create", "runtime.release", "runtime.gone"):
            last = item
    if last and last.get("event") in ("runtime.release", "runtime.gone"):
        how = "released" if last["event"] == "runtime.release" else "gone"
        raise GcError("runtime_gone", f"Runtime '{name}' of profile '{profile.name}' is {how} "
                      f"(at {last.get('at')}).", hint="Start a new one: gc_profile up " + name,
                      details={"name": name, "endpoint": last.get("endpoint"), "end": how, "at": last.get("at")})


def _named(profile: Profile, target: str | None):
    """Like _pick, but the command needs a local session (it talks to the kernel)."""
    name, state, endpoint = _pick(profile, target)
    if name is None:
        raise GcError("session_unnamed", f"{endpoint} has no local session in profile '{profile.name}'.",
                      hint="Only runtimes started with `gc_profile up` (or the official `colab new` inside "
                           "this profile) have the connection details this command needs.")
    return name, state, endpoint


def _created(endpoint: str, records=None) -> dict:
    """The latest runtime.create for an endpoint; {} if gc_profile never recorded one."""
    from . import ledger

    for item in reversed(records if records is not None else ledger.entries()):
        if item.get("event") == "runtime.create" and item.get("endpoint") == endpoint:
            return item
    return {}


def _origin(created: dict) -> str | None:
    """The backend a runtime was created through (lines from before backends existed are tunnel ones)."""
    return (created.get("backend") or "tunnel") if created else None


def _age(at: str | None) -> str | None:
    if not at:
        return None
    try:
        start = datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    seconds = int((datetime.now(timezone.utc) - start).total_seconds())
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def _assigned_at(created: dict) -> str | None:
    """When a runtime was assigned, as far as the ledger knows: its runtime.create's `assignedAt` where the
    record has one (null: unknown, as for a `reconciled` record, written whenever a lost session turned up),
    else that record's own time."""
    return created["assignedAt"] if "assignedAt" in created else created.get("at")


def _timing(at: str | None, last: str | None = None, source: str | None = None) -> dict:
    """When a runtime was assigned (`at`; None: unknown), how old it is, its last known activity and what it
    was (kernel, ssh or proxy), and when Colab is expected to reclaim it if nothing reaches it until then:
    IDLE_RECLAIM after the later of the two, or after the one known (null when neither is).
    `lastKernelActivityAt` is the deprecated name of `lastActivityAt` (it covers SSH too since round 17)."""
    from . import ledger

    start, active = ledger.parse_at(at), ledger.parse_at(last)
    if start is not None and active is not None and active < start:
        active = None  # from before this assignment: not this runtime's
    known = [moment for moment in (start, active) if moment is not None]
    seen = last if active is not None else None
    return {"createdAt": at, "ageMinutes": None if start is None else
            round((datetime.now(timezone.utc) - start).total_seconds() / 60, 1),
            "lastActivityAt": seen, "lastActivitySource": source if seen else None, "lastKernelActivityAt": seen,
            "expectedReclaimAt": (max(known) + IDLE_RECLAIM).strftime("%Y-%m-%dT%H:%M:%SZ") if known else None}


def _runtime_timing(profile: Profile, endpoint: str, created: dict | None = None) -> dict:
    """_timing for a runtime: its ledger record's assignment time and its activity file."""
    created = _created(endpoint) if created is None else created
    return _timing(_assigned_at(created), *activity(profile, endpoint))


def _left(reclaim_at: str | None) -> str | None:
    """Time until expectedReclaimAt, for people ("~1h05m", or "due" once it has passed)."""
    from . import ledger

    at = ledger.parse_at(reclaim_at)
    if at is None:
        return None
    seconds = int((at - datetime.now(timezone.utc)).total_seconds())
    return f"~{seconds // 3600}h{seconds % 3600 // 60:02d}m" if seconds > 0 else "due"


def _ineffective(profile_name: str, status: dict | None) -> str | None:
    """The warning for a running keep-alive that does not keep its runtime (keepalive.ineffective), or None."""
    from . import keepalive

    why = keepalive.ineffective(status)
    if why is None:
        return None
    name = status["name"]
    what = ("only pings, which does not keep Colab from reclaiming it" if why == "ping" else
            f"runs every {float(status['intervalMinutes']):g} min, too seldom to make up a failed cycle before Colab "
            "reclaims it")
    return (f"'{name}': its keep-alive {what} (about 3 h without kernel activity); restart it: gc_profile -p "
            f"{profile_name} keepalive stop {name}, then gc_profile -p {profile_name} keepalive start {name}")


def _check_session_name(name: str) -> None:
    if not NAME_RE.match(name):
        raise UsageError(f"'{name}' is not a valid session name.")
    if device_name(name):
        raise UsageError(f"'{name}' is a Windows device name; its keep-alive files could not be made there.")


def _name_clash(profile: Profile, name: str, sessions: dict | None = None) -> None:
    """Refuse a new session NAME that differs only in case from one the profile has: their keep-alive
    files would be the same files on a case-insensitive filesystem (Windows, macOS)."""
    sessions = _local_sessions(profile) if sessions is None else sessions
    if name in sessions:
        return
    for existing in sessions:
        if existing.casefold() == name.casefold():
            raise GcError("session_exists", f"'{existing}' already names a runtime in '{profile.name}'; '{name}' "
                          "differs only in case.",
                          hint=f"Use '{existing}' or another name: their files would clash on Windows and macOS.")


def refuse_taken_name(profile: Profile, name: str) -> None:
    """Refuse a NAME the profile has (in any case) for a new runtime the official CLI creates (`colab new -s
    NAME`, `colab run -s NAME`): it would be taken back under another name, a second runtime billing."""
    taken = next((other for other in _local_sessions(profile) if other.casefold() == name.casefold()), None)
    if taken is not None:
        raise GcError("session_exists", f"'{taken}' already names a runtime in '{profile.name}'"
                      + ("." if taken == name else f"; '{name}' differs only in case."),
                      hint=f"Use it (gc_profile -p {profile.name} colab -- exec -s {taken} ...), give another name, "
                           f"or release it first: gc_profile -p {profile.name} down {taken}")


def _labels(words: list[str] | None) -> dict | None:
    """--label KEY=VALUE words as a dict. Labels are identifiers, kept as given in the ledger and the output
    (any key, `token` included); a value that looks like a credential is refused: it would be scrubbed there,
    and a label it no longer matches selects nothing."""
    from .errors import redact

    labels = {}
    for word in words or []:
        key, sep, value = word.partition("=")
        if not sep or not LABEL_RE.match(key) or len(value) > 200:
            raise UsageError(f"--label '{word}' is not KEY=VALUE (key: letters, digits, . _ -).")
        if redact(value) != value:
            raise UsageError(f"--label {key}=...: the value looks like a credential; labels are stored in the "
                             "ledger and shown by ps, so use a plain name.")
        labels[key] = value
    return labels or None


def _accelerator_variant(accelerator) -> str:
    from .accelerators import variant

    return variant(str(accelerator or "NONE"))


def _write_session(profile: Profile, name: str, response: dict, shape: str):
    from .compat import session_state

    proxy = response.get("runtimeProxyInfo") or {}
    expires = None
    if proxy.get("tokenExpiresInSeconds"):
        expires = datetime.now(timezone.utc) + timedelta(seconds=int(proxy["tokenExpiresInSeconds"]))
    state = session_state(
        name=name, token=proxy.get("token", ""), url=proxy.get("url", ""), endpoint=response["endpoint"],
        token_expires_at=expires, variant=_accelerator_variant(response.get("accelerator")),
        accelerator=str(response.get("accelerator") or "NONE"),
        machine_shape=UPSTREAM_SHAPE[shape],
    )
    _store(profile).add(state)
    return state


def runtime_cap(profile: Profile) -> int | None:
    """The concurrent-runtime cap the local check uses, or None when it is off.

    The profile's `maxRuntimes` (`gc_profile set NAME --max-runtimes N`), else
    GC_PROFILE_MAX_RUNTIMES, else RUNTIME_CAP (3, observed on Colab Pro). 0
    turns the local check off. Either way Colab's own HTTP 412 is the
    authority: the check only saves a request that would be refused (and
    would count toward the throttle).
    """
    value = (profile.raw or {}).get("maxRuntimes")
    if value is None:
        text = os.environ.get(MAX_RUNTIMES_ENV, "").strip()
        if text:
            try:
                value = int(text)
            except ValueError:
                value = -1
            if value < 0:
                raise UsageError(f"{MAX_RUNTIMES_ENV} must be a whole number, 0 or more (0: no local cap check).")
    if value is None:
        value = RUNTIME_CAP
    return value or None


def _check_cap(api, profile: Profile) -> None:
    """Refuse locally at the account's runtime cap: a refused POST still counts toward the throttle."""
    from .colab import meter_count

    cap = runtime_cap(profile)
    if cap is None:
        return  # turned off: Colab decides
    try:
        count = meter_count(api.ccu_info())
    except GcError:
        return  # no meter: Colab decides
    if count is not None and count >= cap:
        raise GcError("too_many_assignments",
                      f"Profile '{profile.name}' already holds {count} runtime{'' if count == 1 else 's'} (its cap "
                      f"is {cap}).",
                      hint=f"Stop one (gc_profile down) or use another profile (gc_profile up --profiles a,b). If "
                           f"Colab allows this account more, raise the cap (gc_profile set {profile.name} "
                           f"--max-runtimes N, or {MAX_RUNTIMES_ENV}; 0 turns the local check off): Colab's "
                           "own HTTP 412 still decides. --force asks Colab anyway.",
                      details={"assignmentsCount": count, "cap": cap, "local": True})


def assign_tracked(api, profile: Profile, *, shape: str, name: str | None, purpose: str,
                   run: str | None = None, force: bool = False, labels: dict | None = None,
                   accelerator: str | None = None) -> tuple[dict, str, float]:
    """Assign a runtime and put it in the ledger before anything else can fail.

    Per profile and under one lock: refuse locally while the account is
    cooling down, over its assign budget (see throttle.py) or at the runtime
    cap; record `runtime.assigning` (closed by create / create_failed); POST.
    On an interruption or error mid-assign, the same `nbh` is re-read: a
    runtime that landed anyway is released and recorded; if that release
    fails it stays open in the ledger, loudly. The intent is closed as failed
    only when nothing can land any more (the request never reached the POST,
    or Colab refused it and nothing is there); otherwise - a network error, a
    5xx, an interruption - it stays open for `reconcile_intents`, since Colab
    may still complete the assign. Returns (response, nbh, seconds).

    `accelerator` (T4, L4, V5E1, ...): a GPU or TPU runtime. Its capacity
    refusal is `accelerator_unavailable`, which backs that accelerator off in
    this profile and starts no account cooldown (accelerators.py).
    """
    from . import accelerators, ledger, throttle
    from .colab import notebook_hash

    extra = accelerators.assign_kwargs(accelerator)
    with throttle.assign_lock(profile):
        if not force:
            throttle.check(profile)
            if extra:
                accelerators.check(profile, extra["accelerator"])
            _check_cap(api, profile)
        nbh = notebook_hash()
        intent = {"profile": profile.name, "name": name, "shape": shape, "nbh": nbh, "backend": api.backend,
                  "purpose": purpose, "run": run, "labels": labels, **extra}
        # Written before the POST: if this process is killed outright, ps and
        # down --all find the runtime by this nbh.
        ledger.record("runtime.assigning", **intent)
        started = datetime.now(timezone.utc)
        try:
            response, nbh = api.assign(shape=shape, nbh=nbh, **extra)
        except BaseException as error:
            # Nothing can have landed (or fed the throttle) unless the allocating request went out.
            posted = getattr(api, "assign_posted", True)
            landed, checked = None, False
            if posted:
                try:
                    landed = api.find(nbh, shape=shape, **extra)
                    checked = True
                except BaseException:  # best effort; the original error is what matters
                    pass
            if landed:
                ledger.record("runtime.create", **intent, email=profile.email, endpoint=landed["endpoint"],
                              key=landed["endpoint"], runtimeId=landed.get("runtimeId"),
                              note="landed during a failed or interrupted assign")
                try:
                    if api.unassign(landed["endpoint"], runtime_id=landed.get("runtimeId")):
                        ledger.record("runtime.release", profile=profile.name, name=name, endpoint=landed["endpoint"],
                                      key=landed["endpoint"], run=run, note="released after a failed assign")
                except BaseException:
                    print(f"warn: runtime {landed['endpoint']} landed during a failed assign and could not be "
                          f"released; it stays open in the ledger (gc_profile -p {profile.name} down "
                          f"{landed['endpoint']})", file=sys.stderr)
            failure = error if isinstance(error, GcError) else None
            reason = failure.reason if failure else type(error).__name__
            if failure and reason == "throttled":
                cooldown = throttle.note_throttled(profile)
                failure.details = {**failure.details, "retryAfterSeconds": cooldown["seconds"], "perAccount": True}
            elif failure and reason == "accelerator_unavailable" and extra:
                seconds = accelerators.note_unavailable(profile, extra["accelerator"])
                failure.details = {**failure.details, "retryAfterSeconds": seconds, "perAccount": False,
                                   "accelerator": extra["accelerator"]}
            refused = _assign_refused(api, failure, checked)
            if landed:
                pass  # its runtime.create closed the intent
            elif not posted or refused:
                ledger.record("runtime.create_failed", profile=profile.name, name=name, shape=shape, nbh=nbh,
                              reason=reason, status=failure.details.get("status") if failure else None,
                              backend=api.backend, run=run, posted=None if posted else False)
            elif failure is not None:
                # Outcome unknown: the intent stays open, and ps / down --all reconcile it by nbh.
                failure.details = {**failure.details, "assignOutcome": "unknown", "nbh": nbh}
            raise
        throttle.note_success(profile)
        seconds = round((datetime.now(timezone.utc) - started).total_seconds(), 2)
        endpoint = response["endpoint"]
        ledger.record("runtime.create", **intent, email=profile.email, endpoint=endpoint, key=endpoint,
                      serverShape=response.get("machineShape"), runtimeId=response.get("runtimeId"), seconds=seconds)
    return response, nbh, seconds


def _assign_refused(api, failure: GcError | None, checked: bool) -> bool:
    """Whether nothing can land under a failed assign's nbh any more.

    A real API knows (`assign_refused`): only its sole allocating request was
    refused counts, not a refusal after an attempt of unknown outcome, nor a
    408/409 (409 says it was carried out). An object without that attribute
    (a stand-in) gets the same rule from the error, once `find` saw nothing.
    """
    if hasattr(api, "assign_refused"):
        return bool(api.assign_refused)
    if not checked or failure is None:
        return False
    status = failure.details.get("status") or 0
    return (failure.reason in REFUSALS or "code" in failure.details  # a finished public-API operation's error
            or 400 <= status < 500 and status not in (408, 409))


def reconcile_intents(api, profile: Profile, out: Output, *, name: str | None = None) -> list[str]:
    """Settle assigns whose outcome never reached the ledger (a killed process, a lost reply).

    Each intent is asked about through the backend that made it. A runtime
    that landed under the intent's nbh is recorded as created (so it is
    managed and `down --all` releases it); an intent with nothing behind it
    is closed as abandoned once it is older than ASSIGN_GRACE, whether or not
    its process is alive (Colab may still complete it). An intent Colab
    cannot be asked about is closed too: past ASSIGN_GRACE when its backend
    refuses this account outright (a 400/403/404: it could not have created
    anything either), past INTENT_MAX whatever the failure; should a runtime
    have landed after all, `ps` lists it as foreign. Intents of a live
    process younger than STALE_INTENT are still in progress and left alone.
    `name` limits this to one session name. Returns the endpoints found.
    """
    from contextlib import ExitStack

    from . import accelerators, ledger

    found = []
    now = datetime.now(timezone.utc)
    with ExitStack() as stack:
        apis = {api.backend: api}
        for item in ledger.open_items():
            if (item.get("event") != "runtime.assigning" or item.get("profile") != profile.name
                    or not item.get("nbh") or (name is not None and item.get("name") != name)):
                continue
            age = _intent_age(item, now)
            if _intent_in_progress(item, age):
                continue
            backend = item.get("backend") or api.backend
            try:
                if backend not in apis:
                    apis[backend] = stack.enter_context(_api(profile, backend=backend))
                if item.get("passthrough"):
                    landed = _passthrough_landed(apis[backend], profile, item, out)
                else:
                    landed = apis[backend].find(item["nbh"], shape=item.get("shape") or "standard",
                                                **accelerators.assign_kwargs(item.get("accelerator")))
            except GcError as error:
                refuses = (error.details or {}).get("status") in (400, 403, 404)
                if age is None or age >= INTENT_MAX or refuses and age >= ASSIGN_GRACE:
                    ledger.record("runtime.create_failed", profile=profile.name, name=item.get("name"),
                                  shape=item.get("shape"), nbh=item["nbh"], reason="abandoned", backend=backend,
                                  run=item.get("run"), cause=error.reason)
                    out.warn(f"closed an interrupted assign ({item['nbh']}) that Colab cannot be asked about "
                             f"({error.reason}); a runtime it got would show in ps as foreign")
                else:
                    out.warn(f"could not reconcile an interrupted assign ({item['nbh']}): {error.reason}")
                continue
            if landed:
                fields = {k: item.get(k) for k in ("profile", "name", "shape", "nbh", "purpose", "run", "labels",
                                                   "variant", "accelerator")}
                if item.get("passthrough"):
                    fields["name"] = landed.get("name")
                ledger.record("runtime.create", **fields, email=profile.email, endpoint=landed["endpoint"],
                              key=landed["endpoint"], runtimeId=landed.get("runtimeId"), backend=backend,
                              recovered=True, cuPerHour=accelerators.rate(item.get("accelerator"), item.get("shape")),
                              note="reconciled: the assign's reply was lost (a timeout, a 5xx, or the assigning "
                                   "process died) and it landed")
                out.warn(f"found {landed['endpoint']} from an interrupted assign ({fields.get('name') or 'unnamed'}); "
                         "it is in the ledger now")
                found.append(landed["endpoint"])
            elif age is None or age >= _intent_grace(item):
                ledger.record("runtime.create_failed", profile=profile.name, name=item.get("name"),
                              shape=item.get("shape"), nbh=item["nbh"], reason="abandoned", backend=backend,
                              run=item.get("run"))
    return found


def _intent_grace(item: dict) -> timedelta:
    """How long an assign of unknown outcome is waited for: longer for a GPU/TPU (accelerators.ACCELERATOR_GRACE),
    whose allocation was measured landing minutes after its request timed out."""
    from .accelerators import ACCELERATOR_GRACE

    accelerator = item.get("accelerator")
    return max(ASSIGN_GRACE, ACCELERATOR_GRACE) if accelerator and accelerator != "NONE" else ASSIGN_GRACE


def _passthrough_landed(api, profile: Profile, item: dict, out: Output) -> dict | None:
    """The runtime a pass-through `colab new --gpu/--tpu` whose reply was lost got, if it landed since.

    The official CLI chose that assign's nbh, so it cannot be asked by nbh: the listing is read instead. A
    listed runtime of the requested accelerator that no session and no ledger record accounts for is taken
    as it when it is the only one; its session is written under the name the request gave (when that name is
    free). Two or more such runtimes are left to `adopt` (with a warning): which one is which is not known.
    """
    from . import ledger

    accelerator = item.get("accelerator")
    sessions = _local_sessions(profile)
    accounted = ({state.endpoint for state in sessions.values()} | ledger.released_endpoints()
                 | {i.get("endpoint") for i in ledger.open_items() if i.get("event") == "runtime.create"})
    candidates = [a for a in api.assignments() if a.endpoint and a.endpoint not in accounted
                  and a.accelerator.upper() == (accelerator or "").upper()]
    if not candidates:
        return None
    if len(candidates) > 1:
        out.warn(f"{len(candidates)} unnamed {accelerator} runtimes are listed in '{profile.name}' after a "
                 f"pass-through assign of '{item.get('name') or 'unnamed'}' was lost; name one: gc_profile -p "
                 f"{profile.name} adopt ENDPOINT --name NAME")
        return None
    landed = candidates[0]
    name = item.get("name")
    if name and name.casefold() not in {n.casefold() for n in sessions} and landed.url and landed.token:
        _write_session(profile, name, landed.response(), landed.shape if landed.shape in UPSTREAM_SHAPE
                       else "standard")
    else:
        name = None
    return {**landed.response(), "name": name}


def _intent_age(item: dict, now: datetime) -> timedelta | None:
    from . import ledger

    at = ledger.parse_at(item.get("at"))
    return now - at if at is not None else None


def _intent_in_progress(item: dict, age: timedelta | None) -> bool:
    """An intent of a live process on this host, younger than STALE_INTENT: its assign is still running. A
    pass-through's intent is written once its assign has ended (its outcome unknown): never in progress."""
    from .keepalive import same_process

    return (not item.get("passthrough") and age is not None and age < STALE_INTENT and item.get("host") == socket.gethostname()
            and same_process(item.get("pid"), item.get("pidStarted")))


def verify_gone(api, *, endpoint: str, released: bool | None, url: str | None = None,
                token: str | None = None, runtime_id: str | None = None, expires=None,
                wait: float = 30.0, failed: bool = False) -> bool | None:
    """Whether a runtime gc_profile just tried to release is gone; True only with two signals.

    `released`: what its unassign answered: True (2xx: released now), else None (404, or the call failed).
    Signal 1 is always its absence from the listing. Signal 2: the 2xx itself, or its own proxy answering
    404/410, or the meter agreeing (on the tunnel, whose meter it is) even while that proxy still answers
    200: it lingers after an unassign (200 for a minute or more, 404 from about 2.3 min), and `down` waits
    30 s, not minutes. Right after gc_profile's own unassign of this very runtime (answered 2xx or 404), the
    listing and the meter agreeing are enough. `failed`: the unassign raised (a network error, a 5xx, a
    timeout), so nothing says it took effect: confirm_gone's rules then, a proxy that answers is alive and
    the meter stands in only when the proxy cannot be asked. None when the signals disagree after `wait`
    seconds."""
    import time as _time

    deadline = _time.monotonic() + wait
    while True:
        try:
            live = api.assignments()
        except GcError:
            # E.g. an account's last runtime just released: the empty listing waits for
            # a lagging meter to agree. Ask again until the deadline.
            if _time.monotonic() >= deadline:
                return None
            _time.sleep(5)
            continue
        present = any(item.matches(endpoint, url, runtime_id) for item in live)
        if not present:
            if released is True:
                return True
            alive = api.proxy_alive(url, token, expires)
            if alive is False:
                return True
            if not (failed and alive) and api.meter_agrees(len(live)):
                return True
        if _time.monotonic() >= deadline:
            return False if present else None
        _time.sleep(5)


def release_tracked(api, profile: Profile, endpoint: str, *, name: str | None, run: str | None = None,
                    state=None, runtime_id: str | None = None, already_gone: bool = False) -> dict:
    """Unassign, verify with two signals, record. The ledger closes only on proof.

    `already_gone`: the leave before it found the runtime gone, and recorded its runtime.gone then
    (kernel._forget_gone): it is still unassigned and verified, briefly (5 s), but no second end record is written.
    That leave's two signals are the proof: verifiedGone and alreadyGone, and a brief check (or an unassign) that
    does not agree is a `warning`, never an error. The same for any endpoint whose end the ledger records already
    (ledger.ended): it is never reported as open. Only while the check cannot decide (verify_gone: None): one that
    still finds it listed (False) proves that end, or the leave's verdict, wrong. Then it is release_unverified,
    and a recorded end is reopened (reopen_relisted).

    A runtime is released and verified through the backend that created it:
    another backend's "released" or "not listed" says nothing about it.

    Verified gone, its tailnet join is closed (tailscale.close_gone_join, reason runtime_released, or
    runtime_gone when it was gone already); `tailnetWarning` in the result says what to do about a node whose
    key gc_profile did not mint.
    """
    from . import ledger
    from .tailscale import close_gone_join

    created = _created(endpoint)
    origin = _origin(created)
    result = {"name": name, "endpoint": endpoint, "released": False, "verifiedGone": None, "error": None,
              "alreadyGone": False}
    if origin and origin != api.backend:
        result["error"] = {"reason": "backend_mismatch",
                           "message": f"{endpoint} was created through the {origin} backend; this call uses "
                                      f"{api.backend}, which cannot release or verify it.",
                           "hint": f"gc_profile -p {profile.name} down {endpoint} uses the backend that created it."}
        return result
    if api.backend == "public":
        runtime_id = runtime_id or created.get("runtimeId")
    url = getattr(state, "url", None)
    token = getattr(state, "token", None)
    expires = getattr(state, "token_expires_at", None)
    error = None
    released: bool | None = None
    try:
        released = api.unassign(endpoint, runtime_id=runtime_id)
    except GcError as failure:
        error = failure.as_dict()
    gone = verify_gone(api, endpoint=endpoint, released=released, url=url, token=token, runtime_id=runtime_id,
                       expires=expires, wait=30 if error is None and not already_gone else 5,
                       failed=error is not None)
    tracked = any(i.get("endpoint") == endpoint for i in ledger.open_items())
    # A `colab stop` unassigned it first (Colab still listed it then): its end is that release.
    stop_first = ledger.stop_requested(endpoint)
    if gone is True and (released or tracked or name or stop_first) and not already_gone:
        ledger.record("runtime.release" if released or stop_first else "runtime.gone", profile=profile.name,
                      name=name, endpoint=endpoint, key=endpoint, verifiedGone=True, run=run)
    if gone is True:
        forget_activity(profile, endpoint)
        # A leave that ran first (down NAME) closed its join already; a runtime with no session (measure's,
        # a lost one) never had one run: its join closes here, and one not minted by gc_profile is warned about.
        tailnet = close_gone_join(profile, name, endpoint,
                                  reason="runtime_released" if released or stop_first else "runtime_gone")
        if tailnet:
            result["tailnetWarning"] = tailnet
    if gone is True and error is not None:
        # The unassign call failed, yet the runtime is verifiably gone: done, with a warning.
        result["warning"] = error
        error = None
    ended = None if gone is True else ledger.ended().get(endpoint)
    if gone is False and (already_gone or ended is not None):
        # Still listed at the end of the wait: positive evidence that its recorded end (or the leave's verdict)
        # was wrong. It stays open (reopened in the ledger), and nothing that follows a release runs.
        if ended is not None:
            reopen_relisted(profile, endpoint, ended, name=name, backend=api.backend)
        recorded = (f" though the ledger recorded its end ({ended.get('event')} at {ended.get('at')})" if ended
                    else " though the leave found it gone")
        result.update(released=bool(released), verifiedGone=False, error={
            "reason": "release_unverified",
            "message": f"{endpoint}: Colab still lists it,{recorded}; it stays open in the ledger and may bill.",
            "hint": f"Check with gc_profile -p {profile.name} ps, then retry gc_profile -p {profile.name} down "
                    f"{endpoint}.", **({"details": {"unassignError": error}} if error else {})})
        return result
    if gone is None and (already_gone or ended is not None):
        # Its end is recorded already (the leave's two signals: kernel._forget_gone, or another check meanwhile):
        # that is the proof, so it is never reported open. What this brief check found is a warning.
        recorded = f" ({ended.get('event')} at {ended.get('at')})" if ended else ""
        result["warning"] = error or {
            "reason": "release_unverified",
            "message": f"{endpoint}: this check could not confirm it gone again (still listed, or the signals "
                       f"disagree); its end is recorded already{recorded}.",
            "hint": f"Check with gc_profile -p {profile.name} ps."}
        for warning in close_ended_joins(profile, endpoint=endpoint).values():
            result["tailnetWarning"] = warning
        result.update(released=bool(released), verifiedGone=True, error=None, alreadyGone=True)
        return result
    if error is None and gone is not True:
        error = {"reason": "release_unverified",
                 "message": f"{endpoint}: the release could not be confirmed (still listed, or the signals disagree); "
                            "it stays open in the ledger.",
                 "hint": f"Check with gc_profile -p {profile.name} ps, then retry gc_profile -p {profile.name} down {endpoint}."}
    # The unassign route answered 404 and two signals agree it is gone: Colab reclaimed it (or it was
    # released elsewhere) before this call. A failed call is not that: it may have released it.
    result.update(released=bool(released), verifiedGone=gone, error=error,
                  alreadyGone=already_gone or (released is None and result.get("warning") is None and gone is True))
    return result


def _check_interval(minutes: float | None) -> None:
    if minutes is not None and not KEEPALIVE_MINUTES[0] <= minutes <= KEEPALIVE_MINUTES[1]:
        raise UsageError(f"Keep-alive interval must be {KEEPALIVE_MINUTES[0]:g}-{KEEPALIVE_MINUTES[1]:g} minutes.")


# ---- up / ps / down ----------------------------------------------------------------------------

def _cpu_pattern(args):
    if not getattr(args, "cpu", None):
        return None
    try:
        pattern = re.compile(args.cpu, re.I)
    except re.error as error:
        raise UsageError(f"--cpu is not a valid regular expression: {error}") from None
    if not 1 <= args.max_tries <= 20:
        raise UsageError("--max-tries must be 1-20.")
    return pattern


def _candidates(config: Config, args) -> list[Profile]:
    if not args.profiles:
        return [config.resolve(getattr(args, "profile", None))]
    if getattr(args, "profile", None):
        raise UsageError("Give either -p or --profiles, not both.")
    words = [word.strip() for word in args.profiles.split(",") if word.strip()]
    if not words:
        raise UsageError("--profiles needs at least one profile, e.g. --profiles a,b")
    resolved = {}
    for word in words:
        profile = config.resolve(word)
        resolved.setdefault(profile.name, profile)
    return list(resolved.values())


def cmd_up(args, out: Output):
    from contextlib import ExitStack

    from .config import profile_dir
    from .fsutil import locked

    from . import accelerators

    config = Config.load()
    wanted = "highmem" if args.high_mem else (SHAPE_ALIASES.get(args.shape.lower()) if args.shape else None)
    if args.shape and wanted is None:
        raise UsageError(f"Unknown shape '{args.shape}'. Use standard or highmem.")
    shape = wanted or "standard"
    args.accelerators = accelerators.parse(getattr(args, "gpu", None), getattr(args, "tpu", None))
    if args.accelerators and getattr(args, "cpu", None):
        raise UsageError("--cpu re-rolls CPU runtimes; it does not go with --gpu or --tpu.")
    if args.name == "" or args.name_pos == "":
        # An empty $NAME in a script must not assign a billing runtime under a random name.
        raise UsageError("The runtime name is empty.", hint="Give a name (letters, digits, - and _), or none at all "
                                                            "for a random one.")
    name = args.name or args.name_pos or uuid.uuid4().hex[:6]
    _check_session_name(name)
    _check_interval(args.keepalive)
    if not 0 < args.max_hours <= 168:
        raise UsageError("--max-hours must be more than 0 and at most 168.")
    _cpu_pattern(args)
    _labels(args.label)
    candidates = _candidates(config, args)
    for candidate in candidates:
        # Before any lock or POST: a runtime whose session cannot be saved would bill without a name.
        require_sessions(candidate)
        _name_clash(candidate, name)
    # One `up NAME` at a time across every candidate account: two concurrent
    # ones - or a retry that fails over differently - would each assign. The
    # locks are taken in a fixed order, so two calls never deadlock.
    with ExitStack() as stack:
        for profile in sorted(candidates, key=lambda p: p.name):
            stack.enter_context(locked(profile_dir(profile.name) / "locks" / f"up-{name}.lock", timeout=600))
        skipped: list[dict] = []
        tailnet: list[dict] = []  # an earlier NAME found gone: its node's warning goes into the answer too
        try:
            data = _up_existing(candidates, name, wanted, args, out, skipped, tailnet)
            if data is None:
                # An account that could not be checked for NAME is not assigned NAME either (a duplicate).
                unchecked = {s["profile"] for s in skipped}
                data = _up_failover([p for p in candidates if p.name not in unchecked], name, shape, args, out,
                                    skipped)
        except GcError as error:
            if tailnet:
                error.details = {**error.details, "tailnetWarnings": tailnet}
            raise
        if tailnet:
            data["tailnetWarnings"] = tailnet
    profile_used = config.resolve(data["profile"])
    error, error_code = None, 1
    try:
        if args.wait:
            out.info("Starting the kernel...")
            result = _exec_capture(profile_used, name, "import platform, os; print(platform.node(), os.cpu_count())",
                                   300)
            data["kernel"] = {"ok": result.exit_code == 0, "output": result.stdout.strip()[-400:]}
            if result.exit_code != 0:
                raise GcError("kernel_not_ready", f"The kernel of '{name}' answered with exit {result.exit_code}.",
                              details={"stderr": result.stderr[-400:]})
        if getattr(args, "drive_token", False):
            from .drive import push_token

            out.info(f"Writing a drive.file token into '{name}'...")
            data["driveToken"] = push_token(profile_used, name)
        if args.keepalive:
            data["keepalive"] = _keepalive_start(profile_used, name, interval=args.keepalive, mode="exec",
                                                 max_hours=args.max_hours, out=out,
                                                 release_at_end=getattr(args, "release_at_end", False),
                                                 drive_token=getattr(args, "drive_token", False))
    except GcError as failure:
        # The runtime exists and bills: the answer still names it, so it can be released or retried.
        error, error_code = failure.as_dict(), failure.exit_code
        error["details"] = {**error.get("details", {}), "profile": data["profile"], "name": name,
                            "endpoint": data.get("endpoint"), "assigned": True}
    if data.get("endpoint"):
        # Timing as of now: --wait and --cpu ran on the kernel since it was first computed.
        data.update(_timing(data.get("createdAt"), *activity(profile_used, data["endpoint"])))

    def human(d):
        rows = [("profile", d["profile"]), ("name", name), ("endpoint", d.get("endpoint")), ("shape", d.get("shape")),
                ("state", "assigned" if d["changed"] else "already running")]
        if d.get("accelerator") not in (None, "NONE"):
            rows.append(("accelerator", d["accelerator"]))
        if d.get("cuPerHour") is not None:
            rows.append(("runtime rate", f"{d['cuPerHour']} CU/h"))
        if d.get("secondsToAssign") is not None:
            rows.append(("assigned in", f"{d['secondsToAssign']}s"))
        if d.get("createdAt"):
            rows.append(("created", f"{d['createdAt']} (left idle, Colab reclaims it around {d['expectedReclaimAt']}, "
                                    f"{_left(d['expectedReclaimAt'])})"))
        if d.get("ratePerHour") is not None:
            rows.append(("account rate", f"{d['ratePerHour']} CU/h"))
        if d.get("cpuModel"):
            rows.append(("cpu", d["cpuModel"] + (f" (after {len(d['cpuAttempts'])} tries)" if d.get("cpuAttempts")
                                                 else "")))
        if d.get("labels"):
            rows.append(("labels", ", ".join(f"{k}={v}" for k, v in d["labels"].items())))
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

    out.result(data, human, error=error, exit_code=error_code)


def _up_existing(candidates: list[Profile], name: str, shape: str | None, args, out: Output,
                 skipped: list[dict], tailnet: list[dict] | None = None) -> dict | None:
    """The live runtime already called NAME in any candidate account, or None.

    A session missing from the listing is forgotten only when a second signal
    agrees it is gone; otherwise assigning would make a duplicate. With
    several candidates, an account whose ledger records cannot be checked (a
    revoked grant, an outage) is added to `skipped` and left out, unless an
    assign of NAME there is in doubt: then nothing is assigned anywhere. A
    forgotten runtime's tailnet warning is added to `tailnet` ({name, endpoint,
    tailnetWarning}).
    """
    from . import keepalive, ledger

    failure = None
    for profile in candidates:
        existing = _local_sessions(profile).get(name)
        recovered = False
        if existing is None:
            try:
                existing = _recover_session(profile, name, out, force=getattr(args, "force", False))
            except GcError as error:
                if len(candidates) == 1 or error.reason == "assign_in_doubt":
                    raise
                pending = _pending_assigns(profile.name, name=name)
                if pending:
                    raise _assign_in_doubt(profile, name, pending, cause=error) from None
                skipped.append({"profile": profile.name, "reason": "recovery_failed", "cause": error.reason})
                out.warn(f"{profile.name}: cannot check it for an earlier '{name}' ({error.reason}); leaving it out.")
                failure = error
                continue
            if existing is None:
                continue
            recovered = True
        with _api(profile) as api:
            live = api.refresh_proxy(existing.endpoint, url=existing.url)
            meter = _safe_meter(api) or {} if live is not None else {}
            if live is not None:
                remember_proxy(_store(profile), name, existing, live)
            else:
                gone = judge_gone(api, profile, _liveness(existing))
                if gone == UNCONFIRMED:
                    raise GcError("gone_unconfirmed",
                                  f"'{name}' ({existing.endpoint}) is missing (unconfirmed): not listed and the meter "
                                  "agrees, but its proxy cannot be asked, and one check is not enough.",
                                  hint="Refusing to assign a duplicate; retry in 3 min (a second miss confirms it "
                                       "gone), or down it first.")
                if gone is False:
                    raise GcError("listing_inconsistent",
                                  f"'{name}' ({existing.endpoint}) is missing from Colab's listing but still answers.",
                                  hint="Refusing to assign a duplicate; retry in a minute, or down it first.")
                if gone is None:
                    raise GcError("meter_unavailable",
                                  f"'{name}' ({existing.endpoint}) is missing from Colab's listing and nothing "
                                  f"can confirm it is gone ({no_second_signal(api)}).",
                                  hint=f"Refusing to assign a duplicate; retry in a minute, or down it first "
                                       f"(gc_profile -p {profile.name} down {name}; --forget drops it unverified).")
                # Its keep-alive goes with it: it would otherwise hold the runtime assigned next under NAME.
                stop_bound_supervisor(profile, name, existing.endpoint, reason=keepalive.RUNTIME_GONE)
                warning = forget_gone(profile, name, existing.endpoint, note="confirmed gone at up")
                if warning:
                    out.warn(f"'{name}' ({existing.endpoint}) is gone: {warning}")
                    if tailnet is not None:
                        tailnet.append({"name": name, "endpoint": existing.endpoint, "tailnetWarning": warning})
                continue
        details = {"profile": profile.name, "name": name, "endpoint": live.endpoint, "shape": live.shape,
                   "accelerator": live.accelerator}
        wanted_accelerators = getattr(args, "accelerators", None) or []
        if wanted_accelerators and live.accelerator.upper() not in wanted_accelerators:
            raise GcError("session_exists_different_accelerator",
                          f"'{name}' is already up in '{profile.name}' with accelerator {live.accelerator}, not "
                          f"{' or '.join(wanted_accelerators)}.",
                          hint=f"Use another name, or release it first: gc_profile -p {profile.name} down {name}",
                          details=details)
        from .accelerators import HIGH_MEM_ONLY

        if shape and live.shape != shape and live.accelerator.upper() not in HIGH_MEM_ONLY:
            raise GcError("session_exists_different_shape",
                          f"'{name}' is already up in '{profile.name}' as {live.shape}, not {shape}.",
                          hint=f"Use another name, or release it first: gc_profile -p {profile.name} down {name}",
                          details=details)
        data = {"profile": profile.name, "name": name, "changed": False, **live.public(),
                **_runtime_timing(profile, live.endpoint)}
        data["recovered"] = bool(recovered)
        data["cuPerHour"] = _runtime_rate(_created(live.endpoint), live.accelerator, live.shape)
        # As on a fresh assign: the account's meter, so a repeated `up NAME` answers the same shape.
        data["account"] = {"balance": meter.get("currentBalance"), "ratePerHour": meter.get("consumptionRateHourly")}
        pattern = _cpu_pattern(args)
        if pattern is not None:
            model = _cpu_model(profile, name)
            if not pattern.search(model):
                raise GcError("session_exists_different_cpu",
                              f"'{name}' is already up in '{profile.name}' with a {model}, not /{args.cpu}/.",
                              hint=f"Use another name, or release it first: gc_profile -p {profile.name} down {name}",
                              details={**details, "cpuModel": model})
            data["cpuModel"] = model
        out.info(f"'{name}' is already up in '{profile.name}' ({live.endpoint}, {live.shape}).")
        if skipped:
            data["skippedProfiles"] = skipped
        return data
    if failure is not None and len(skipped) == len(candidates):
        failure.details = {**failure.details, "skippedProfiles": skipped}
        raise failure
    return None


def _recover_session(profile: Profile, name: str, out: Output, *, force: bool = False):
    """The runtime an earlier `up NAME` got but never wrote a session for (killed mid-assign).

    Open intents under NAME are reconciled first (by nbh), then the newest
    open runtime.create under NAME that Colab still lists gets its session
    back. Without this, a retried `up NAME` would assign a duplicate. An
    intent that is still in doubt (nothing landed yet, younger than
    ASSIGN_GRACE) is asked about for a few more seconds; if it stays in
    doubt, `assign_in_doubt` (unless `force`): assigning now would leave the
    first one, should it land, billing without a name.
    """
    import time

    from . import ledger

    def ours(item: dict, event: str) -> bool:
        return item.get("event") == event and item.get("profile") == profile.name and item.get("name") == name

    if not any(ours(i, "runtime.assigning") or ours(i, "runtime.create") for i in ledger.open_items()):
        return None
    with _api(profile) as api:
        reconcile_intents(api, profile, out, name=name)
        pending = _pending_assigns(profile.name, name=name)
        if pending and not force:
            out.info(f"An earlier assign of '{name}' in '{profile.name}' is in doubt; asking Colab again...")
            for _ in range(IN_DOUBT_POLLS):
                time.sleep(IN_DOUBT_POLL_SECONDS)
                reconcile_intents(api, profile, out, name=name)
                pending = _pending_assigns(profile.name, name=name)
                if not pending:
                    break
            if pending:
                raise _assign_in_doubt(profile, name, pending)
        endpoints = [i.get("endpoint") for i in ledger.open_items() if ours(i, "runtime.create")]
        if not endpoints:
            return None
        live = api.assignments()
    for endpoint in reversed(endpoints):
        item = next((a for a in live if a.endpoint == endpoint and a.url and a.token), None)
        if item is not None:
            out.warn(f"'{name}' ({endpoint}) was assigned by an earlier, interrupted up; using it.")
            return _write_session(profile, name, item.response(),
                                  item.shape if item.shape in UPSTREAM_SHAPE else "standard")
    return None


def _pending_assigns(profile_name: str, *, name: str | None = None, labels: dict | None = None) -> list[dict]:
    """A profile's assigns whose outcome is not known yet (open intents): Colab may still complete them.

    `inProgress`: its process is still assigning. `settlesInSeconds`: when
    reconciling closes it if nothing landed (ASSIGN_GRACE; INTENT_MAX while
    Colab cannot be asked).
    """
    from . import ledger

    now = datetime.now(timezone.utc)
    rows = []
    for item in ledger.open_items():
        if (item.get("event") != "runtime.assigning" or item.get("profile") != profile_name
                or (name is not None and item.get("name") != name)
                or (labels and not labels.items() <= (item.get("labels") or {}).items())):
            continue
        age = _intent_age(item, now)
        left = 0.0
        grace = _intent_grace(item)
        if age is not None:
            left = (grace - age if age < grace else INTENT_MAX - age).total_seconds()
        rows.append({"profile": profile_name, "name": item.get("name"), "nbh": item.get("nbh"), "at": item.get("at"),
                     "age": _age(item.get("at")), "inProgress": _intent_in_progress(item, age),
                     "settlesInSeconds": max(int(left), 0)})
    return rows


def _assign_in_doubt(profile: Profile, name: str | None, pending: list[dict], cause: GcError | None = None) -> GcError:
    """The refusal while assigns are in doubt: `up NAME` would duplicate, a sweep would miss one that lands."""
    retry = max([p["settlesInSeconds"] for p in pending] + [0]) or 60
    what = f"An earlier assign of '{name}'" if name else f"{len(pending)} assign(s)"
    if cause is not None:
        hint = (f"'{profile.name}' cannot be asked about it ({cause.reason}); fix that first "
                f"(gc_profile -p {profile.name} whoami), then retry.")
    elif name:
        hint = (f"Retry in {retry}s (what landed is then taken over, an empty one closed as failed), use another "
                "name, or add --force to assign anyway (if the first lands too, it bills without a name until "
                "down --all).")
    else:
        hint = f"Retry in {retry}s: what landed is then released, an empty one closed as failed."
    return GcError("assign_in_doubt",
                   f"{what} in '{profile.name}' has an unknown outcome (a network error, a 5xx or a killed process); "
                   "Colab may still complete it.",
                   hint=hint,
                   details={"profile": profile.name, "name": name, "pendingAssigns": pending,
                            "retryAfterSeconds": retry, **({"cause": cause.as_dict()} if cause else {})})


FAILOVER = ("throttled", "assign_budget_exhausted", "too_many_assignments", "unavailable", "auth_required",
            "token_revoked", "account_mismatch", "auth_unavailable")
# The refusals that mean the account's assign budget (local or Colab's) is spent for now.
BUDGET = ("throttled", "assign_budget_exhausted")


ACCELERATOR_REFUSALS = ("accelerator_unavailable", "accelerator_ineligible")


def _up_failover(candidates: list[Profile], name: str, shape: str, args, out: Output, skipped: list[dict]) -> dict:
    wanted = getattr(args, "accelerators", None) or []
    if wanted:
        return _up_accelerated(candidates, name, shape, wanted, args, out, skipped)
    for index, profile in enumerate(candidates):
        try:
            data = _up_one(profile, name, shape, args, out)
        except GcError as error:
            # A --cpu re-roll that has begun ends in this account (see _assign_matching).
            if error.reason not in FAILOVER or index == len(candidates) - 1 or "attempts" in error.details:
                if skipped:
                    error.details = {**error.details, "skippedProfiles": skipped}
                raise
            if error.details.get("assignOutcome") == "unknown":
                # A 5xx or a lost reply: Colab may still complete this assign. Assigning NAME in the next
                # account too could leave two billing runtimes, so this ends like a retried `up NAME`.
                pending = _pending_assigns(profile.name, name=name) or [
                    {"profile": profile.name, "name": name, "nbh": error.details.get("nbh"), "at": None, "age": None,
                     "inProgress": False, "settlesInSeconds": int(ASSIGN_GRACE.total_seconds())}]
                doubt = _assign_in_doubt(profile, name, pending)
                doubt.details = {**doubt.details, "assignError": error.as_dict(),
                                 **({"skippedProfiles": skipped} if skipped else {})}
                raise doubt from None
            skipped.append({"profile": profile.name, "reason": error.reason})
            out.warn(f"{profile.name}: {error.reason}; trying {candidates[index + 1].name}.")
            continue
        if skipped:
            data["skippedProfiles"] = skipped
        return data
    raise AssertionError("unreachable: candidates is never empty")


def _up_accelerated(candidates: list[Profile], name: str, shape: str, wanted: list[str], args, out: Output,
                    skipped: list[dict]) -> dict:
    """`up --gpu A,B` / `--tpu A`: each accelerator in order in the first profile, then in the next one.

    An accelerator Colab has no capacity for (or that the account may not assign) moves on to the next one
    with no account cooldown; an account-wide refusal (throttled, over budget, at its cap, signed out) moves on
    to the next profile, as a CPU `up` does; an assign of unknown outcome stops everything (assign_in_doubt):
    it may still land. When nothing could be had, the answer is the last refusal, with every try in
    `acceleratorAttempts` and the soonest `retryAfterSeconds`.
    """
    tried: list[dict] = []
    last: GcError | None = None
    for index, profile in enumerate(candidates):
        for accelerator in wanted:
            try:
                data = _up_one(profile, name, shape, args, out, accelerator=accelerator)
            except GcError as error:
                tried.append({"profile": profile.name, "accelerator": accelerator, "reason": error.reason,
                              "retryAfterSeconds": error.details.get("retryAfterSeconds")})
                if error.details.get("assignOutcome") == "unknown":
                    pending = _pending_assigns(profile.name, name=name) or [
                        {"profile": profile.name, "name": name, "nbh": error.details.get("nbh"), "at": None,
                         "age": None, "inProgress": False,
                         "settlesInSeconds": int(_intent_grace({"accelerator": accelerator}).total_seconds())}]
                    doubt = _assign_in_doubt(profile, name, pending)
                    doubt.details = {**doubt.details, "assignError": error.as_dict(), "acceleratorAttempts": tried,
                                     **({"skippedProfiles": skipped} if skipped else {})}
                    raise doubt from None
                last = error
                if error.reason in ACCELERATOR_REFUSALS:
                    out.warn(f"{profile.name}: {accelerator} {error.reason}"
                             + (f"; trying {wanted[wanted.index(accelerator) + 1]}."
                                if accelerator != wanted[-1] else "."))
                    continue
                if error.reason not in FAILOVER or "attempts" in error.details:
                    error.details = {**error.details, "acceleratorAttempts": tried,
                                     **({"skippedProfiles": skipped} if skipped else {})}
                    raise
                break  # the account refused: the next profile
            if skipped:
                data["skippedProfiles"] = skipped
            data["acceleratorAttempts"] = tried
            return data
        skipped.append({"profile": profile.name, "reason": last.reason if last else "accelerator_unavailable"})
        if index < len(candidates) - 1:
            out.warn(f"{profile.name}: no {'/'.join(wanted)} assigned; trying {candidates[index + 1].name}.")
    assert last is not None
    waits = [t["retryAfterSeconds"] for t in tried if isinstance(t.get("retryAfterSeconds"), int)]
    last.details = {**last.details, "acceleratorAttempts": tried, "skippedProfiles": skipped,
                    **({"retryAfterSeconds": min(waits)} if waits else {})}
    raise last


def _up_one(profile: Profile, name: str, shape: str, args, out: Output, accelerator: str | None = None) -> dict:
    from . import accelerators

    shape = accelerators.shape_for(accelerator, shape)
    before = None
    with _api(profile) as api:
        if accelerator:
            before = _safe_meter(api)
            if accelerators.eligibility(before, accelerator) is False and not getattr(args, "force", False):
                raise accelerators.ineligible(profile, accelerator, before)
        response, seconds, attempts = _assign_matching(api, profile, name, shape, args, out, accelerator=accelerator)
        meter = _safe_meter(api) or {}
    rate = accelerators.measured_rate(before, meter) if accelerator else None
    source = "meter" if rate is not None else "table"
    if rate is None:
        rate = accelerators.rate(accelerator, shape)
        source = "table" if rate is not None else None
    if accelerator:
        from . import ledger

        # Kept with the runtime, so ps, cost and a repeated up answer the rate measured now.
        ledger.record("runtime.rate", profile=profile.name, name=name, endpoint=response["endpoint"],
                      accelerator=accelerator, cuPerHour=rate, source=source)
    data = {"profile": profile.name, "name": name, "changed": True, "endpoint": response["endpoint"],
            "shape": shape, "variant": accelerators.variant(accelerator).lower() if accelerator else "cpu",
            "accelerator": accelerator or "NONE", "cuPerHourSource": source,
            **_timing(_assigned_at(_created(response["endpoint"]))), "secondsToAssign": seconds,
            "backend": api.backend,
            "url": (response.get("runtimeProxyInfo") or {}).get("url"), "labels": _labels(getattr(args, "label", None)),
            "ratePerHour": meter.get("consumptionRateHourly"), "balance": meter.get("currentBalance"),
            # This runtime's own rate (its shape's, measured), beside the account's meter: ratePerHour above is the
            # account's whole burn rate, every runtime it holds.
            "cuPerHour": rate, "recovered": False,
            "account": {"balance": meter.get("currentBalance"), "ratePerHour": meter.get("consumptionRateHourly")}}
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


def _assign_matching(api, profile: Profile, name: str, shape: str, args, out: Output, accelerator: str | None = None):
    """Assign; with --cpu, keep re-rolling (release + assign) until the CPU model matches.

    A rejected runtime's session is removed only after its release is
    verified; if it is not, re-rolling stops (with the session kept) rather
    than leave a nameless runtime billing. Every try is an assign, so the
    tries stop at the account's remaining assign budget. Once re-rolling has
    begun, a budget refusal (throttled, assign_budget_exhausted) ends it with
    `cpu_not_matched` (budgetLimited), and any other error is raised as
    itself with the attempts so far; neither fails over, which would spend
    the next account's budget too.
    """
    from . import throttle

    pattern = _cpu_pattern(args)
    force = getattr(args, "force", False)
    tries = args.max_tries if pattern else 1
    budget_limited, cause = False, None
    if pattern and not force:
        current = throttle.state(profile)
        left = 0 if current["cooldownUntil"] else current["budget"] - current["recentAssigns"]
        if 0 < left < tries:  # at 0 the first assign is refused as usual (and may fail over)
            tries, budget_limited = left, True
            out.warn(f"{profile.name}: only {left} assign(s) left in its budget; trying {left} time(s), not "
                     f"{args.max_tries}.")
    labels = _labels(getattr(args, "label", None))
    attempts: list[dict] = []
    for attempt in range(1, tries + 1):
        # Said before the account's local checks (budget, cap), which may still refuse with nothing sent.
        out.info(f"Assigning a {accelerator + ' ' if accelerator else ''}{shape} "
                 f"{'GPU/TPU' if accelerator else 'CPU'} runtime for '{profile.name}' as '{name}'"
                 + (f" (try {attempt}/{tries}, want CPU /{args.cpu}/)" if pattern else "") + "...")
        try:
            response, _nbh, seconds = assign_tracked(api, profile, shape=shape, name=name, purpose="up",
                                                     force=force, labels=labels, accelerator=accelerator)
        except GcError as error:
            if not attempts:
                raise
            if error.reason not in BUDGET:
                # Not the budget (a revoked grant, an outage, the cap): that error is the answer, with
                # the tries so far; `attempts` also keeps _up_failover from spending another account.
                error.details = {**error.details, "attempts": attempts}
                raise
            budget_limited, cause = True, error.as_dict()
            break
        try:
            _write_session(profile, name, response, shape)
        except GcError as error:
            # The runtime is assigned and bills, and its runtime.create (with NAME) is in the ledger already.
            error.hint = (f"'{name}' ({response['endpoint']}) is assigned and recorded in the ledger, but its "
                          f"session could not be saved: gc_profile -p {profile.name} ps --repair restores it once "
                          f"the file can be written (or release it: gc_profile -p {profile.name} down "
                          f"{response['endpoint']}).")
            error.details = {**error.details, "profile": profile.name, "name": name,
                             "endpoint": response["endpoint"], "assigned": True}
            raise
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
        released = release_tracked(api, profile, response["endpoint"], name=name,
                                   state=_local_sessions(profile).get(name), runtime_id=response.get("runtimeId"))
        attempts[-1]["release"] = {key: released[key] for key in ("released", "verifiedGone", "error")}
        if released["error"]:
            raise GcError("reroll_release_failed",
                          f"Could not release the rejected runtime {response['endpoint']}; stopped re-rolling.",
                          hint=f"It keeps the name '{name}': gc_profile -p {profile.name} down {name}",
                          details={"profile": profile.name, "name": name, "endpoint": response["endpoint"],
                                   "attempts": attempts})
        _store(profile).remove_if(name, response["endpoint"])
    if budget_limited:
        retry = throttle.state(profile)["retryAfterSeconds"]
        raise GcError("cpu_not_matched",
                      f"No {shape} runtime with a CPU matching /{args.cpu}/ in {len(attempts)} tries; "
                      f"'{profile.name}' has no assigns left in its budget.",
                      hint=f"Retry in {retry}s, on another profile (-p), or loosen --cpu; see `measure summarize` "
                           "for what Colab hands out.",
                      details={"attempts": attempts, "budgetLimited": True, "retryAfterSeconds": retry,
                               "cause": cause})
    raise GcError("cpu_not_matched", f"No {shape} runtime with a CPU matching /{args.cpu}/ in {tries} tries.",
                  hint="Raise --max-tries, loosen --cpu, or try later; see `measure summarize` for what Colab hands out.",
                  details={"attempts": attempts, "budgetLimited": False})


def cmd_adopt(args, out: Output):
    from . import ledger

    profile = _resolve_profile(args)
    if args.all_unnamed:
        if args.endpoint or args.name:
            raise UsageError("--all-unnamed names the runtimes itself; give no ENDPOINT or --name.")
    elif not args.endpoint or not args.name:
        raise UsageError("Give ENDPOINT --name NAME, or --all-unnamed.")
    else:
        _check_session_name(args.name)
    require_sessions(profile)  # unreadable: every runtime would look unnamed, and no session could be written
    sessions = _local_sessions(profile)
    if args.name in sessions:
        raise GcError("session_exists", f"'{args.name}' already names a runtime in '{profile.name}'.")
    if args.name:
        _name_clash(profile, args.name, sessions)
        held = next((name for name, state in sessions.items() if state.endpoint == args.endpoint), None)
        if held is not None:
            raise GcError("session_exists", f"{args.endpoint} already has a session in '{profile.name}': '{held}'.",
                          hint=f"Use '{held}', or release it first: gc_profile -p {profile.name} down {held}")
    with _api(profile) as api:
        live = api.assignments()
        backend = api.backend
    # The backend an earlier record says the runtime was created on (a pass-through's), else the profile's.
    backends = {i.get("endpoint"): i["backend"] for i in ledger.entries()
                if i.get("event") == "runtime.create" and i.get("backend")}
    if args.all_unnamed:
        named = {state.endpoint for state in sessions.values()}
        picks = [item for item in live if item.endpoint not in named]
    else:
        picks = [item for item in live if item.endpoint == args.endpoint]
        if not picks:
            raise GcError("runtime_not_found", f"{args.endpoint} is not among '{profile.name}''s runtimes.",
                          hint="See: gc_profile ps")
    from .sessionstore import free_name

    taken = set(sessions)
    adopted, skipped = [], []
    # An open record that names the runtime and is not `unconfirmed` stays; any other (none, or one recorded
    # unnamed after a cut-short official CLI) gets a named runtime.create, so ps --repair, missing_sessions
    # and down --all treat the runtime as gc_profile's.
    confirmed = {i.get("endpoint") for i in ledger.open_items()
                 if i.get("event") == "runtime.create" and i.get("name") and not i.get("unconfirmed")}
    for item in picks:
        if item.shape not in UPSTREAM_SHAPE or not item.url or not item.token:
            if not args.all_unnamed:
                raise GcError("not_adoptable", f"{item.endpoint} ({item.variant}/{item.shape}) cannot be adopted.")
            skipped.append({"endpoint": item.endpoint, "variant": item.variant, "shape": item.shape})
            continue
        name = args.name or free_name(item.endpoint, taken)
        taken.add(name)
        _write_session(profile, name, item.response(), item.shape)
        if item.endpoint not in confirmed:
            ledger.record("runtime.create", profile=profile.name, email=profile.email, name=name,
                          endpoint=item.endpoint, key=item.endpoint, shape=item.shape,
                          backend=backends.get(item.endpoint, backend), runtimeId=item.runtime_id, purpose="adopt")
        adopted.append({"name": name, **item.public()})
    if not args.all_unnamed:
        out.result({"profile": profile.name, **adopted[0]},
                   lambda d: print(f"adopted {d['endpoint']} as '{d['name']}'"))
        return
    out.result({"profile": profile.name, "adopted": adopted, "skipped": skipped},
               lambda d: print("\n".join(f"adopted {a['endpoint']} as '{a['name']}'" for a in d["adopted"])
                               or "Nothing to adopt."))


def no_second_signal(api) -> str:
    """Why nothing but the listing can say whether a runtime is gone: its proxy cannot be asked, and the meter is
    unavailable (tunnel) or does not exist (the public backend, whose runtimes the tunnel's meter does not count)."""
    return ("no second signal exists on the public backend (its proxy cannot be asked, and it has no meter)"
            if api.backend == "public" else "the meter is unavailable")


_LEGACY_MISSED_CHECKED: set[str] = set()  # the orphans-missed.json paths _missed has deleted (or found absent)


def _missed(profile: Profile, *, missing=(), found=()) -> dict:
    """endpoint -> when a check first found it missing from the listing with the meter agreeing (the only second
    signal there was), kept in <profile>/missed.json: each of `missing` not on record (or on record from over
    MISS_STALE ago) gets this check's time; each of `found` (listed again, answering, the meter disagreeing, gone)
    is forgotten, and so is every record older than MISS_STALE or later than now. Returns the record for `missing`."""
    from . import ledger
    from .config import profile_dir
    from .fsutil import iso, locked, read_json, write_json

    path = profile_dir(profile.name) / "missed.json"
    legacy = path.with_name("orphans-missed.json")  # round 19's name for it: deleted once per process
    if str(legacy) not in _LEGACY_MISSED_CHECKED:
        _LEGACY_MISSED_CHECKED.add(str(legacy))
        with contextlib.suppress(OSError):
            legacy.unlink(missing_ok=True)
    if not missing and not path.exists():
        return {}
    now = datetime.now(timezone.utc)
    try:
        with locked(path.with_name(path.name + ".lock"), timeout=10):
            try:
                known = read_json(path, default={})
            except (GcError, OSError):
                known = None  # unreadable: every miss starts again from now, the safe direction
            known = known if isinstance(known, dict) else {}
            # One from the future (the clock moved back) is no earlier miss either.
            kept = {e: at for e, at in known.items() if e not in found
                    and (when := ledger.parse_at(at)) is not None and timedelta(0) <= now - when < MISS_STALE}
            kept.update({e: iso(now) for e in missing if e not in kept})
            if kept != known:
                with contextlib.suppress(GcError, OSError):
                    if kept:
                        write_json(path, kept)
                    else:
                        path.unlink(missing_ok=True)
    except (GcError, OSError):
        kept = {e: iso(now) for e in missing}  # the lock is held too long: no earlier miss counts
    return {e: ledger.parse_at(kept[e]) for e in missing}


def _safe_meter(api) -> dict | None:
    try:
        return api.ccu_info()
    except GcError:
        return None


def _ps_rows(profile: Profile, out: Output, *, repair: bool = False, prune: bool = True,
             warnings: list | None = None, report: dict | None = None) -> list[dict]:
    """The profile's listed runtimes. Unless `prune` is off, also settle what is known to be over:
    assign intents (reconcile_intents) and runtimes two signals agree are gone, except those a live
    owner (a keep-alive, a measurement) watches and records itself. With `repair`, a listing that fails
    leaves the local repair done: no rows, and its warning appended to `warnings`.

    `report` gets the runtimes gc_profile knows (a session, an open runtime.create) that the listing lacks,
    so absence never has to be read as an answer: report["gone"], those this check found ended (`how` is
    released or gone; `pruned` false under --no-prune, which leaves a session the ledger has as ended as is),
    and report["unconfirmed"], those kept (`reason`: meter_once, with `firstMissAt`; no_second_signal,
    meter_disagrees, still_answers, owner, or not_checked under --no-prune). A `gone` item whose tailnet join
    was closed with a key gc_profile did not mint carries `tailnetWarning`; report["tailnetWarnings"] has such a
    join of a runtime that ended before this check. report["relisted"]: listed runtimes whose end the ledger
    recorded (`end`, `endAt`), reopened (`reopened`; false under --no-prune) with reopen_relisted."""
    from . import keepalive, ledger, throttle
    from .fsutil import iso

    def unlisted(kind: str, name: str | None, endpoint: str, **fields) -> None:
        if report is not None:
            report.setdefault(kind, []).append({"profile": profile.name, "name": name, "endpoint": endpoint,
                                                **fields})

    def gone_item(name: str | None, endpoint: str, tailnet: str | None = None, **fields) -> None:
        early = ended_joins.pop(endpoint, None)  # closed before the loop (close_ended_joins): this item's now
        if early and report is not None:
            report["tailnetWarnings"] = [w for w in report.get("tailnetWarnings", [])
                                         if (w["profile"], w["endpoint"]) != (profile.name, endpoint)]
        tailnet = tailnet or early
        unlisted("gone", name, endpoint, **fields, **({"tailnetWarning": tailnet} if tailnet else {}))

    def first_miss(endpoint: str) -> str | None:
        when = _missed(profile, missing=[endpoint]).get(endpoint)  # judge_gone recorded it: read back as is
        return iso(when) if when else None

    if repair:  # local: before Colab is asked anything, so a listing that fails leaves it done
        done = _store(profile).repair()
        if done:
            out.info(f"{profile.name}: {done}")
    with contextlib.ExitStack() as stack:
        try:
            api = stack.enter_context(_api(profile))
            if prune:
                reconcile_intents(api, profile, out)
            live = api.assignments()
        except GcError as error:
            if not repair:
                raise
            warning = (f"{profile.name}: could not list its runtimes ({error.message}); the local sessions are "
                       "repaired, but restoring lost ones from the ledger needs the listing and was skipped: retry "
                       "ps --repair.")
            out.warn(warning)
            if warnings is not None:
                warnings.append(warning)
            return []
        sessions = _local_sessions(profile)
        readable = sessions_readable(profile)
        if not readable:
            out.warn(f"{profile.name}: sessions.json (and gc_profile's copy of it) does not parse: its local names are unknown "
                     f"(not removed), and no session is written until it is fixed: {sessions_path(profile.name)}")
        records = ledger.entries()
        ended = _ended(records)
        # Listed, yet the ledger records its end (a wrong verdict, e.g. a meter-only one): being listed is positive
        # evidence, so it is reopened before anything below reads that end. The ledger's word on an end (a session
        # pruned without asking the proxy, its join closed) is only for a runtime Colab does not list.
        relisted = [a.endpoint for a in live if a.endpoint in ended
                    and ended[a.endpoint].get("profile") in (None, profile.name)]
        for endpoint in relisted:
            end, name = ended[endpoint], next((n for n, s in sessions.items() if s.endpoint == endpoint), None)
            if prune:
                reopen_relisted(profile, endpoint, end, name=name, backend=api.backend, records=records)
            out.warn(f"{endpoint} is listed by Colab, yet the ledger recorded its end ({end.get('event')} at "
                     f"{end.get('at')}); " + (f"reopened it in the ledger: it bills until released (gc_profile -p "
                                              f"{profile.name} down {endpoint})." if prune else
                                              "left the ledger as is (--no-prune)."))
            if report is not None:
                report.setdefault("relisted", []).append({"profile": profile.name, "name": name, "endpoint": endpoint,
                                                          "end": end.get("event"), "endAt": end.get("at"),
                                                          "reopened": prune})
        if prune and relisted:
            records = ledger.entries()
            ended = _ended(records)
        ended_joins: dict[str, str] = {}
        if prune:  # a first miss of a runtime listed again is forgotten
            _missed(profile, found=[item.endpoint for item in live])
            # Before this check prunes anything (forget_gone warns about those itself).
            ended_joins = close_ended_joins(profile, records)
            for endpoint, warning in ended_joins.items():
                out.warn(f"{endpoint}: {warning}")
            if report is not None:
                # In the report at once (a GcError later in this check must not lose what was said only now);
                # one that lands on a `gone` item below moves there (gone_item).
                names = {i.get("endpoint"): i.get("name") for i in records if i.get("event") == "tailscale.join"}
                report.setdefault("tailnetWarnings", []).extend(
                    {"profile": profile.name, "name": names.get(e), "endpoint": e, "tailnetWarning": w}
                    for e, w in ended_joins.items())
        for name, state in sessions.items():
            listed = next((item for item in live if item.matches(state.endpoint, state.url)), None)
            if listed is not None:
                if prune:  # its token stays fresh without an exec: the proxy check needs it (remember_proxy)
                    remember_proxy(_store(profile), name, state, listed)
                continue
            end = ended.get(state.endpoint)
            how = "released" if end and end["event"] == "runtime.release" else "gone"
            if end and not prune:
                out.info(f"'{name}' ({state.endpoint}) is recorded in the ledger as {how} ({end.get('at')}); left "
                         "its stale local session as is (--no-prune).")
                gone_item(name, state.endpoint, how=how, at=end.get("at"), pruned=False)
                continue
            if end:
                # Released (or seen gone) by gc_profile, yet a session still names it (one an older process left):
                # the ledger decides, not the proxy, which may answer for a minute or more after an unassign.
                stop_bound_supervisor(profile, name, state.endpoint,
                                      reason=keepalive.RUNTIME_RELEASED if end["event"] == "runtime.release"
                                      else keepalive.RUNTIME_GONE)
                _store(profile).remove_if(name, state.endpoint)
                forget_activity(profile, state.endpoint)
                out.warn(f"'{name}' ({state.endpoint}) is recorded in the ledger as {how} ({end.get('at')}); pruned "
                         "its stale local session.")
                gone_item(name, state.endpoint, how=how, at=end.get("at"), pruned=True)
                continue
            owner = _owner(profile, name, state.endpoint, records)
            if not prune or owner:
                out.info(f"'{name}' ({state.endpoint}) is missing from Colab's listing; left "
                         + (f"to {owner}, which records its end." if owner else "as is (--no-prune)."))
                unlisted("unconfirmed", name, state.endpoint, reason="owner" if owner else "not_checked",
                         firstMissAt=None, **({"owner": owner} if owner else {}))
                continue
            # Missing from the listing: prune only when a second signal agrees (the meter: at two checks).
            gone = judge_gone(api, profile, _liveness(state))
            if gone == UNCONFIRMED:
                out.warn(f"'{name}' ({state.endpoint}) is missing (unconfirmed): not listed and the meter agrees, "
                         "but its proxy cannot be asked; pruned once a check at least 3 min later still misses it.")
                unlisted("unconfirmed", name, state.endpoint, reason="meter_once",
                         firstMissAt=first_miss(state.endpoint))
            elif gone:
                # Only a supervisor bound to this very runtime: NAME may name a later one by now.
                stop_bound_supervisor(profile, name, state.endpoint, reason=keepalive.RUNTIME_GONE)
                tailnet = forget_gone(profile, name, state.endpoint,
                                      note="confirmed gone at ps (reclaimed or released elsewhere)")
                out.warn(f"'{name}' ({state.endpoint}) is gone from the server; pruned it locally."
                         + (f" {tailnet}" if tailnet else ""))
                gone_item(name, state.endpoint, tailnet, how="gone", at=iso(), pruned=True)
            elif gone is None:
                out.warn(f"'{name}' ({state.endpoint}) is missing from Colab's listing and {no_second_signal(api)} "
                         f"to confirm it is gone; kept (gc_profile -p {profile.name} down {name} --forget drops it).")
                unlisted("unconfirmed", name, state.endpoint, reason="no_second_signal", firstMissAt=None)
            else:
                out.warn(f"'{name}' ({state.endpoint}) is missing from Colab's listing but still answers; kept.")
                unlisted("unconfirmed", name, state.endpoint, reason="still_answers", firstMissAt=None)
        sessions = _local_sessions(profile)
        live_endpoints = {a.endpoint for a in live}
        open_runtimes = {i.get("endpoint"): i for i in ledger.open_items()
                         if i.get("event") == "runtime.create" and i.get("profile") == profile.name}
        orphans = []
        for e in (e for e in open_runtimes if e and e not in live_endpoints
                  and e not in {s.endpoint for s in sessions.values()}):
            owner = _owner(profile, open_runtimes[e].get("name"), e, records)
            if prune and not owner:
                orphans.append(e)
            else:
                unlisted("unconfirmed", open_runtimes[e].get("name"), e, reason="owner" if owner else "not_checked",
                         firstMissAt=None, **({"owner": owner} if owner else {}))
        if orphans:
            # No session, so no proxy to ask: the meter is the second signal (on the tunnel, whose meter it is),
            # and only for one also missing, the meter agreeing, at a check ORPHAN_DEBOUNCE earlier (one glitch
            # can fool both): the same first-miss record as judge_gone's.
            agrees = api.meter_agrees(len(live))
            missed, due = {}, []
            if agrees is None:
                out.warn(f"{len(orphans)} ledger runtime(s) are not listed and {no_second_signal(api)}; kept open.")
            elif not agrees:
                _missed(profile, found=orphans)
                out.warn(f"{len(orphans)} ledger runtime(s) are not listed but the meter disagrees; kept open.")
            else:
                missed = _missed(profile, missing=orphans)
                now = datetime.now(timezone.utc)
                due = [e for e in orphans if now - missed[e] >= ORPHAN_DEBOUNCE]
                for endpoint in due:
                    tailnet = forget_gone(profile, open_runtimes[endpoint].get("name"), endpoint,
                                          note="not listed and the meter agrees, twice at least 3 min apart "
                                               "(reclaimed or released elsewhere)")
                    if tailnet:
                        out.warn(f"{endpoint}: {tailnet}")
                    gone_item(open_runtimes[endpoint].get("name"), endpoint, tailnet, how="gone", at=iso(),
                              pruned=True)
                if len(due) < len(orphans):
                    out.info(f"{len(orphans) - len(due)} ledger runtime(s) are not listed and the meter agrees; "
                             "closed once a check at least 3 min later (and within 30 min) still misses them.")
            for endpoint in (e for e in orphans if e not in due):
                unlisted("unconfirmed", open_runtimes[endpoint].get("name"), endpoint,
                         reason="meter_once" if agrees else "no_second_signal" if agrees is None else "meter_disagrees",
                         firstMissAt=iso(missed[endpoint]) if endpoint in missed else None)
        if prune and readable and not throttle.assign_busy(profile, out.warn):
            # A listed session the ledger has no open runtime.create for (a pass-through's record lost while
            # the ledger could not be read): recorded now, so it is tracked like every other. Not while the
            # assign lock is held: a `colab new` running now records its own session (`purpose: colab`) when
            # it ends, and an `up` its runtime.
            ledger_new_sessions(profile, {s.endpoint for s in sessions.values()}, "ps", listed=live_endpoints,
                                backend=api.backend)
        records = ledger.entries()
        if repair:
            # Only a runtime with no session, never one released, by this profile's latest record naming it.
            named = {state.endpoint for state in sessions.values()} | ledger.released_endpoints(records)
            taken = {name.casefold() for name in sessions}
            for item in live:
                known = None if item.endpoint in named else next(
                    (i for i in reversed(records) if i.get("event") == "runtime.create" and i.get("name")
                     and i.get("profile") == profile.name and i.get("endpoint") == item.endpoint), None)
                if known and known["name"].casefold() not in taken and item.url and item.token:
                    _write_session(profile, known["name"], item.response(), item.shape if item.shape in UPSTREAM_SHAPE
                                   else "standard")
                    taken.add(known["name"].casefold())
                    out.info(f"repaired local session '{known['name']}' -> {item.endpoint}")
            sessions = _local_sessions(profile)
    by_endpoint = {s.endpoint: name for name, s in sessions.items()}
    lost = {m["endpoint"]: m["name"] for m in missing_sessions(profile, live, sessions, records)} if readable else {}
    for endpoint, lost_name in lost.items():
        out.warn(f"'{lost_name}' ({endpoint}) is still listed but has no local session; "
                 f"gc_profile -p {profile.name} ps --repair restores it.")
    rows = []
    for item in live:
        name = by_endpoint.get(item.endpoint)
        created = _created(item.endpoint, records)
        ka = keepalive.status(profile, name) if name else None
        if ka and not keepalive.watches(ka, sessions):
            ka = None  # left from an earlier runtime of this name: not this one's
        gave_up = keepalive.gave_up(ka)
        rows.append({"profile": profile.name, "name": name, **item.public(), **_runtime_timing(profile, item.endpoint, created),
                     "age": _age(_assigned_at(created)), "managed": bool(created), "labels": created.get("labels"),
                     "cuPerHour": _runtime_rate(created, item.accelerator, item.shape),
                     # listed, but its local name is lost (or unknown: sessions.json does not parse)
                     "sessionMissing": item.endpoint in lost or (not readable and bool(created)),
                     "keepalive": ka, "keepaliveDead": (ka or {}).get("state") == "dead",
                     # stopped by itself (repeated failures) while the runtime is still listed
                     "keepaliveStopped": gave_up, "keepaliveStopReason": ka["stopReason"] if gave_up else None,
                     # running, but pinging only or too seldom: that does not keep Colab from reclaiming it
                     "keepaliveIneffective": keepalive.ineffective(ka) is not None})
    return rows


def cmd_ps(args, out: Output):
    from .cli import print_skipped, signed_in_profiles, unchecked_problems

    if args.repair and args.no_prune:
        raise UsageError("--repair writes local sessions; --no-prune changes nothing. Give one.")
    prune = not args.no_prune
    config = Config.load()
    rows, problems, skipped, pending, warnings = [], [], [], [], []
    report: dict = {"unconfirmed": [], "gone": [], "relisted": [], "tailnetWarnings": []}
    if args.all:
        targets, skipped = signed_in_profiles(config)
        for profile in targets:
            try:
                rows.extend(_ps_rows(profile, out, repair=args.repair, prune=prune, warnings=warnings,
                                     report=report))
                pending += _pending_assigns(profile.name)
            except GcError as error:
                problems.append({"profile": profile.name, "error": error.as_dict()})
    else:
        # One profile: its failure is the answer (never "ok, no runtimes").
        targets = [config.resolve(getattr(args, "profile", None))]
        rows = _ps_rows(targets[0], out, repair=args.repair, prune=prune, warnings=warnings, report=report)
        pending = _pending_assigns(targets[0].name)
    # A skipped profile the ledger says holds runtimes: they may bill unseen.
    unchecked = unchecked_problems(skipped)
    problems += unchecked

    def human(d):
        if not d["runtimes"]:
            print("No runtimes.")
        else:
            print(table([[r["profile"], r["name"] or ("?" if r["managed"] else "(foreign)"), r["endpoint"], r["variant"],
                          r["shape"], r["age"] or "-", _left(r["expectedReclaimAt"]) or "-",
                          (r["keepalive"] or {}).get("state", "-"),
                          ",".join(f"{k}={v}" for k, v in (r["labels"] or {}).items())] for r in d["runtimes"]],
                        ["PROFILE", "NAME", "ENDPOINT", "KIND", "SHAPE", "AGE", "RECLAIM", "KEEPALIVE", "LABELS"]))
        for p in d["problems"]:
            print(f"{p['profile']}: {p['error']['message']}", file=sys.stderr)
        print_skipped(d["skippedProfiles"])
        print_pending(d["pendingAssigns"])
        # keepalive resume works on one profile: one hint per profile that needs it.
        for key, why in (("keepaliveDead", "a keep-alive supervisor died (reboot, logoff, sleep?)"),
                         ("keepaliveStopped", "a keep-alive gave up after repeated failures (or failed to start) "
                                              "while its runtime is still up")):
            for name in dict.fromkeys(r["profile"] for r in d["runtimes"] if r[key]):
                print(f"{name}: {why}: gc_profile -p {name} keepalive resume", file=sys.stderr)
        for r in d["runtimes"]:
            if r["keepaliveIneffective"]:
                print(f"{r['profile']}: {_ineffective(r['profile'], r['keepalive'])}", file=sys.stderr)

    # ps --repair whose listing failed: ok (the local repair stands), but its rows are not the runtimes.
    # `runtimes` holds listed runtimes only; one gc_profile knows that is not listed is in `unconfirmed` (kept:
    # never take it for reclaimed) or `gone` (ended, found at this check).
    out.result({"runtimes": rows, **report, "pendingAssigns": pending, "problems": problems, "partial": bool(problems),
                "skippedProfiles": skipped, "listingFailed": bool(warnings),
                **({"warnings": warnings} if warnings else {})}, human,
               error=rows_error(problems, total=len(targets) + len(unchecked), what="profiles"))


def cmd_down(args, out: Output):
    from .cli import print_skipped, signed_in_profiles, unchecked_problems

    sweep = args.all or args.all_profiles
    if args.include_foreign and not sweep:
        raise UsageError("--include-foreign only makes sense with --all.")
    if args.label and not sweep:
        raise UsageError("--label selects among --all; name one runtime or add --all.")
    if sweep and args.target:
        raise UsageError("Give a NAME or --all, not both.")
    if args.forget and (sweep or not args.target):
        raise UsageError("--forget takes one NAME (or ENDPOINT), never --all.")
    if args.all_profiles and getattr(args, "profile", None):
        raise UsageError("Give either -p or --all-profiles, not both.")
    labels = _labels(args.label)
    config = Config.load()
    profiles, skipped_profiles = (signed_in_profiles(config) if args.all_profiles
                                  else ([config.resolve(getattr(args, "profile", None))], []))
    results, skipped, problems, pending, in_doubt, meter = [], [], [], [], [], {}
    for profile in profiles:
        try:
            released, foreign, meter = _down_profile(profile, args, labels, out)
        except GcError as error:
            if not args.all_profiles:
                raise
            problems.append({"profile": profile.name, "error": error.as_dict()})
            continue
        results += released
        skipped += foreign
        if sweep:
            # Assigns of unknown outcome left after reconciling, among the sweep's labels: one may still
            # land and bill. One another gc_profile is still making is listed, not failed over.
            mine = _pending_assigns(profile.name, labels=labels)
            pending += mine
            doubt = [p for p in mine if not p["inProgress"]]
            if doubt:
                in_doubt.append({"profile": profile.name, "error": _assign_in_doubt(profile, None, doubt).as_dict()})
    problems += unchecked_problems(skipped_profiles)
    single = not args.all_profiles
    data = {"profile": profiles[0].name if single else None, "runtimes": results, "skippedForeign": skipped,
            "pendingAssigns": pending, "problems": problems, "skippedProfiles": skipped_profiles,
            "ratePerHour": meter.get("consumptionRateHourly") if single else None,
            "balance": meter.get("currentBalance") if single else None}
    failed = [r for r in results if r["error"] is not None or (r["verifiedGone"] is not True
                                                               and not r.get("forgotten"))] + problems + in_doubt

    def human(d):
        if not d["runtimes"]:
            print("Nothing to release.")
        for r in d["runtimes"]:
            label = r["name"] or r["endpoint"]
            if r["error"]:
                print(f"{label}: FAILED: {r['error']['message']}")
            elif r.get("forgotten"):
                print(f"{label}: forgotten, not verified gone")
            else:
                state = "released" if r["released"] else "was already gone"
                print(f"{label}: {state}" + (f" (warning: {r['warning']['message']})" if r.get("warning") else ""))
        if d["skippedForeign"]:
            print(f"left alone (not created by gc_profile): {', '.join(d['skippedForeign'])}  "
                  "(add --include-foreign to release them too)")
        for p in d["problems"]:
            print(f"{p['profile']}: {p['error']['message']}", file=sys.stderr)
        print_skipped(d["skippedProfiles"])
        print_pending(d["pendingAssigns"])
        if d["balance"] is not None:
            print(f"balance {d['balance']} CU, account rate now {d['ratePerHour']} CU/h")

    out.result(data, human, error=rows_error(failed, total=len(results) + len(problems) + len(in_doubt),
                                             what="releases"))


def print_pending(pending: list[dict]) -> None:
    for p in pending:
        what = f"{p['profile']}: an assign of {p['name'] or 'an unnamed runtime'} ({p['nbh']}, {p['age'] or '?'} old)"
        if p.get("inProgress"):
            print(f"{what} is in progress in another gc_profile", file=sys.stderr)
            continue
        when = f"in {p['settlesInSeconds']}s or sooner" if p["settlesInSeconds"] else "once Colab answers"
        print(f"{what} has an unknown outcome and may still land; ps or down --all settles it {when}",
              file=sys.stderr)


def _already_gone(profile: Profile, target: str | None, records: list[dict], live) -> dict | None:
    """The ledger's runtime.gone / runtime.release for a name or endpoint that has nothing newer, if any.

    Only when Colab does not list that endpoint: a runtime it still lists is released as usual.
    """
    if not target:
        return None
    for item in reversed(records):
        if item.get("profile") != profile.name or target not in (item.get("name"), item.get("endpoint")):
            continue
        if item.get("event") in ("runtime.gone", "runtime.release"):
            listed = any(a.endpoint == item.get("endpoint") for a in live)
            return None if listed else item
        if item.get("event") in ("runtime.create", "runtime.assigning"):
            return None  # something newer under this name: not settled here
    return None


def _down_profile(profile: Profile, args, labels: dict | None, out: Output):
    """Release one profile's target(s). Returns (results, skipped foreign endpoints, meter)."""
    from contextlib import ExitStack

    from . import keepalive, ledger
    from .tailscale import leave_before_release

    sweep = args.all or args.all_profiles
    with ExitStack() as stack:
        api = stack.enter_context(_api(profile))
        if sweep:
            reconcile_intents(api, profile, out)
        live = api.assignments()
        sessions = _local_sessions(profile)
        records = ledger.entries()
        by_endpoint = {s.endpoint: n for n, s in sessions.items()}
        skipped: list[str] = []
        if sweep:
            # Not one only listed after a cut-short official CLI write (`unconfirmed`): a browser's looks the same.
            created = {i.get("endpoint"): i for i in records
                       if i.get("event") == "runtime.create" and i.get("profile") == profile.name
                       and not i.get("unconfirmed")}
            targets = []
            for item in live:
                ours = item.endpoint in by_endpoint or item.endpoint in created
                if labels:
                    have = (created.get(item.endpoint) or {}).get("labels") or {}
                    if ours and labels.items() <= have.items():
                        targets.append((by_endpoint.get(item.endpoint), item.endpoint))
                elif ours or args.include_foreign:
                    targets.append((by_endpoint.get(item.endpoint), item.endpoint))
                if not ours and not args.include_foreign:
                    skipped.append(item.endpoint)
        else:
            gone = None if args.target in sessions else _already_gone(profile, args.target, records, live)
            if gone is not None:
                # Reclaimed and pruned (ps, keep-alive, exec) or released before: nothing to do, and that is success.
                out.info(f"{args.target} is already gone ({gone['event']} at {gone.get('at')}).")
                result = {"profile": profile.name, "name": gone.get("name"), "endpoint": gone.get("endpoint"),
                          "released": False, "verifiedGone": True, "error": None, "alreadyGone": True}
                # Its own join only (ps closes the others, and reports them).
                for warning in close_ended_joins(profile, records, endpoint=gone.get("endpoint")).values():
                    out.warn(f"{gone.get('endpoint')}: {warning}")
                    result["tailnetWarning"] = warning
                return [result], [], _safe_meter(api) or {}
            name, state, endpoint = _pick(profile, args.target, assignments=live)
            if args.forget:
                # Listed by the backend that created it: still there, so released as usual, never forgotten.
                origin = _origin(_created(endpoint, records)) or api.backend
                origin_api = api if origin == api.backend else stack.enter_context(_api(profile, backend=origin))
                listing = live if origin_api is api else origin_api.assignments()
                return ([_forget(profile, name, state, endpoint, records, listing, origin_api, out)], [],
                        _safe_meter(api) or {})
            targets = [(name, endpoint)]
        apis = {api.backend: api}
        results = []
        for name, endpoint in targets:
            # Release through the backend that created it (see release_tracked).
            origin = _origin(_created(endpoint, records)) or api.backend
            if origin not in apis:
                apis[origin] = stack.enter_context(_api(profile, backend=origin))
            left = None
            known = name or _created(endpoint, records).get("name")
            if name:
                # Stopped and confirmed gone (`exited`) before the leave runs anything on the kernel.
                stopped = keepalive.stop(profile, name, reason=keepalive.RUNTIME_RELEASED)
                left = leave_before_release(profile, name, endpoint, out, supervisor=stopped)
            else:
                # No local session (lost, a torn file): the ledger's name finds its supervisor - only one
                # bound to this very runtime, never a later runtime's that took the name - and the listing's
                # proxy URL and token reach its kernel for the tailnet leave.
                stopped = None
                if known and keepalive.status(profile, known).get("endpoint") == endpoint:
                    stopped = keepalive.stop(profile, known, reason=keepalive.RUNTIME_RELEASED)
                item = next((a for a in live if a.endpoint == endpoint), None)
                if item is not None and item.url and item.token:
                    left = leave_before_release(profile, known, endpoint, out, supervisor=stopped,
                                                direct=(item.url, item.token))
            out.info(f"Releasing {known or endpoint}...")
            # A leave that found it gone recorded its runtime.gone: still unassigned (and verified), no second record.
            result = release_tracked(apis[origin], profile, endpoint, name=known,
                                     state=sessions.get(name) if name else None,
                                     already_gone=any(a.get("reason") == "runtime_gone"
                                                      for a in (left or {}).get("attempts", [])))
            if left is None and result.get("tailnetWarning"):  # a leave that ran warned already
                out.warn(f"{known or endpoint}: {result['tailnetWarning']}")
            if left is not None and left.get("tailnetWarning") and not result.get("tailnetWarning"):
                result["tailnetWarning"] = left["tailnetWarning"]  # the leave found it gone: said once, here
            if name and result["error"] is None:
                _store(profile).remove_if(name, endpoint)
            if any(a.get("reason") == "interrupted" for a in (left or {}).get("attempts", [])):
                # A Ctrl-C during the leave stops the leave only: the release goes ahead (billing stops).
                result["leaveSkipped"] = "interrupted"
            results.append({"profile": profile.name, **result, **({"tailscale": left} if left is not None else {})})
        meter = _safe_meter(api) or {}
    return results, skipped, meter


def _forget(profile: Profile, name: str | None, state, endpoint: str, records: list[dict], live, api,
            out: Output) -> dict:
    """down --forget: the escape hatch for a runtime missing from the listing that nothing can confirm gone (no
    second signal: the public backend, an expired proxy token). Drops its session, stops its keep-alive and
    records runtime.gone with `verified: false`, `forgotten: true` (and closes its tailnet join, as forget_gone
    does: `tailnetWarning` then, for a key gc_profile did not mint). Refused for an endpoint with neither a
    session nor a runtime.create here (session_not_found), while Colab still lists it (by endpoint, the
    session's URL or the runtime ID: still_listed), and while its proxy still answers (still_answers)."""
    from . import keepalive

    created = next((i for i in reversed(records) if i.get("event") == "runtime.create"
                    and i.get("profile") == profile.name and i.get("endpoint") == endpoint), {})
    if state is None and not created:
        raise GcError("session_not_found", f"{endpoint} has neither a session nor a ledger record in profile "
                      f"'{profile.name}'; nothing was forgotten.", hint="See: gc_profile ps")
    known = name or created.get("name")
    url = state.url if state is not None else None
    if any(item.matches(endpoint, url, created.get("runtimeId")) for item in live):
        raise GcError("still_listed",
                      f"{known or endpoint} ({endpoint}) is still listed by Colab; nothing was forgotten.",
                      hint=f"Release it instead: gc_profile -p {profile.name} down {known or endpoint}")
    alive = api.proxy_alive(state.url, state.token, state.token_expires_at) if state is not None else None
    if alive is True:
        raise GcError("still_answers",
                      f"{known or endpoint} ({endpoint}) is not listed, but its proxy still answers; nothing was "
                      "forgotten.", hint=f"Release it instead: gc_profile -p {profile.name} down {known or endpoint}")
    proven = alive is False  # its proxy answered 404/410: not listed and that is proof, as for confirm_gone
    if not proven:
        out.warn(f"Forgetting {known or endpoint} ({endpoint}) WITHOUT proof that it is gone: if it still runs, it "
                 "bills untracked until Colab reclaims it (about 3 h without activity). Check Colab's web UI "
                 "(Runtime > Manage sessions) if in doubt.")
    stop_bound_supervisor(profile, known, endpoint, reason=keepalive.RUNTIME_GONE)
    tailnet = forget_gone(profile, known, endpoint,
                          note=("down --forget: not listed, proxy answered 404" if proven
                                else "down --forget: not listed, not verified gone"),
                          verified=proven, forgotten=True)
    if tailnet:
        out.warn(f"{endpoint}: {tailnet}")
    return {"profile": profile.name, "name": known, "endpoint": endpoint, "released": False,
            "verifiedGone": True if proven else None, "error": None, "alreadyGone": False, "forgotten": True,
            **({"tailnetWarning": tailnet} if tailnet else {})}


# ---- exec / sh -----------------------------------------------------------------------------------

def release_by_name(profile: Profile, name: str, out: Output) -> dict:
    """`down NAME`, as its own command would (keep-alive stopped, tailnet left, release verified), for a caller
    that decided to release: {released, verifiedGone, releaseError}."""
    import argparse

    ns = argparse.Namespace(target=name, all=False, all_profiles=False, include_foreign=False, label=[], forget=False)
    try:
        rows, _skipped, _meter = _down_profile(profile, ns, None, out)
    except GcError as error:
        return {"released": False, "verifiedGone": None, "releaseError": error.as_dict()}
    row = rows[0] if rows else {}
    return {"released": bool(row.get("released") or row.get("alreadyGone")), "verifiedGone": row.get("verifiedGone"),
            "releaseError": row.get("error")}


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
            # UTF-8, stdin as bytes: sys.stdin's own decoding follows the console code page on
            # Windows (cp1252 turns an e-acute, U+00E9, into two characters). utf-8-sig drops the BOM that Windows PowerShell
            # 5.1 writes (Out-File, Set-Content -Encoding UTF8); on the kernel it is a SyntaxError.
            if args.file == "-":
                return sys.stdin.buffer.read().decode("utf-8-sig")
            return Path(args.file).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as error:
            raise UsageError(f"Cannot read {args.file}: {error}", hint="Code must be UTF-8 text.") from None
    if words:
        return " ".join(words)
    # Never read stdin uninvited: an agent's subprocess often has a stdin that never closes.
    raise UsageError("Give code after --, a file with -f FILE, or -f - (--file=-) to read it from stdin.",
                     hint="PowerShell drops a bare --; quote it: gc_profile exec dev '--' 'print(1)'")


def _shell_wrapper(command: str) -> str:
    """Kernel code that runs `command` under bash and streams it back; its exit status becomes SystemExit."""
    return child_cell(["bash", "-lc", command], epilogue="if _rc:\n    raise SystemExit(_rc)\n")


# After the child exits, the cell ends once its pipes have been quiet this long: a background job
# it left inherited them and holds them open, so waiting for EOF would wait for that job. A job that
# keeps writing ends it DRAIN_MAX_SECONDS after the exit.
DRAIN_SECONDS = 1.0
DRAIN_MAX_SECONDS = 10.0
# Chunks (up to 64 KiB each) queued between the pipes and the cell: past this the pumps wait, and so
# does the child, as on a terminal. A slow cell then never holds a backlog it would have to cut.
QUEUED_CHUNKS = 64


def child_cell(argv: list[str], *, cwd: str | None = None, merge_stderr: bool = False, epilogue: str = "") -> str:
    """Kernel code that runs `argv` as a child process and streams its output into the cell.

    A child writes to the kernel process's own fd 1/2, which never reaches the
    cell's output, so its pipes are pumped (by threads, into a bounded queue
    drained on the kernel's main thread) into sys.stdout/sys.stderr as they
    arrive. The cell ends at EOF, or, after the child has exited, once its
    pipes have been quiet for DRAIN_SECONDS (DRAIN_MAX_SECONDS at most): a
    background job (`server &`, `nohup x &`) keeps the pipes open. Whatever
    is queued by then is still written. Then the pumps keep reading and
    discard what comes later, so such a job never blocks on a full pipe and
    never gets SIGPIPE. The child runs in its own process group: when the
    cell is interrupted (--timeout, Ctrl-C) while it still runs, the whole
    group is killed, whatever the kernel's SIGINT reached; a child that has
    exited leaves its background jobs alone. `epilogue` runs after it with
    the exit status in `_rc`.
    """
    stderr, streams = ("_sp.STDOUT", "('out',)") if merge_stderr else ("_sp.PIPE", "('out', 'err')")
    return f"""import codecs as _cd, os as _os, queue as _q, signal as _sg, subprocess as _sp, sys as _sys
import threading as _th, time as _tm
def _pump(_src, _name, _box, _done):
    def _put(_item):
        while not _done.is_set():
            try:
                return _box.put(_item, timeout=0.2)
            except _q.Full:
                pass
    try:
        for _chunk in iter(lambda: _src.read1(65536), b''):
            _put((_name, _chunk))
    except (OSError, ValueError):
        pass
    _put((_name, None))
def _emit(_name, _chunk):
    _dst = _sys.stdout if _name == 'out' else _sys.stderr
    _dst.write(_dec[_name].decode(_chunk))
    _dst.flush()
_p = _sp.Popen({argv!r}, cwd={cwd!r}, stdin=_sp.DEVNULL, stdout=_sp.PIPE, stderr={stderr}, start_new_session=True)
_box, _done, _dec = _q.Queue({QUEUED_CHUNKS!r}), _th.Event(), dict()
try:
    for _name in {streams}:
        _dec[_name] = _cd.getincrementaldecoder('utf-8')('replace')
        _th.Thread(target=_pump, args=(_p.stdout if _name == 'out' else _p.stderr, _name, _box, _done),
                   daemon=True).start()
    _open, _exited, _heard = len(_dec), None, None
    while _open:
        if _exited is None and _p.poll() is not None:
            _exited = _heard = _tm.monotonic()
        _wait = 0.2
        if _exited is not None:
            _wait = min(_heard + {DRAIN_SECONDS!r}, _exited + {DRAIN_MAX_SECONDS!r}) - _tm.monotonic()
        if _wait <= 0:
            break  # the child has exited; what still holds its pipes is a background job
        try:
            _name, _chunk = _box.get(timeout=_wait)
        except _q.Empty:
            continue
        if _chunk is None:
            _open -= 1
            continue
        _emit(_name, _chunk)
        _heard = _tm.monotonic()
    _done.set()
    while True:  # what was queued before the pumps stopped
        try:
            _name, _chunk = _box.get_nowait()
        except _q.Empty:
            break
        if _chunk is not None:
            _emit(_name, _chunk)
    for _name, _d in _dec.items():
        (_sys.stdout if _name == 'out' else _sys.stderr).write(_d.decode(b'', final=True))
    _rc = _p.wait()
except BaseException:
    _done.set()
    if _p.poll() is None:  # still running: kill it and everything it started
        try:
            _os.killpg(_p.pid, _sg.SIGKILL)
        except OSError:
            pass
        _p.wait()
    raise
{epilogue}"""


def _run_code(args, out: Output, code: str):
    from . import kernel

    profile = _resolve_profile(args)
    name, _state, _endpoint = _named(profile, args.target)
    streams = {} if out.json else {"on_stdout": kernel.stream_to_console, "on_stderr": kernel.stream_to_stderr}
    result = kernel.execute(profile, name, code, timeout=args.timeout, **streams)
    # The process exit code is the remote code's, as with ssh; JSON says so
    # explicitly, with "ok": true meaning the code reached the runtime.
    out.result({"profile": profile.name, "name": name, "remoteExitCode": result.exit_code,
                "stdout": result.stdout, "stderr": result.stderr}, remote_exit_code=result.exit_code)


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

def ssh_key(profile: Profile) -> Path:
    """A per-profile ed25519 key (Colab refuses RSA), made on first use."""
    key = profile_home(profile.name) / ".ssh" / "id_ed25519"
    if not key.exists():
        key.parent.mkdir(parents=True, exist_ok=True)
        keygen = find_tool("ssh-keygen")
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
    profile = _resolve_profile(args)
    require_sessions(profile)  # unreadable: the official CLI would create a runtime for the session it lacks
    name, _state, endpoint = _named(profile, args.target)
    _ready_for_upstream(profile)
    command = _words(args, "cmd")
    argv = ["ssh", "-s", name, "-i", str(ssh_key(profile))]
    if args.force:
        argv.append("--force")
    if command:
        argv += ["--", *command]
    return _ssh_session(profile, endpoint, argv, source="ssh")


# How the official CLI (0.8.1) says an SSH session never connected: `colab ssh` returns ssh's own exit code, 255
# for a connection error (its ProxyCommand, the bridge, failed); `colab ssh --proxy-mode` (the bridge itself)
# exits 1 when its WebSocket handshake fails and 2 when it has no key or session, and 0 once it bridged (either
# side closed). A session ended by a signal (ssh ends its ProxyCommand with SIGHUP) is 130 here: it connected.
SSH_NOT_CONNECTED = {"ssh": (255,), "proxy": (1, 2)}


def _ssh_session(profile: Profile, endpoint: str, argv: list[str], *, source: str) -> int:
    """The official CLI's ssh (`source` ssh) or its ProxyCommand bridge (proxy), through Colab's proxy.

    Measured: a runtime that got only short SSH commands was never reclaimed idle, so a connection counts as
    activity. Not measured: whether an open connection with nothing on it does. So the activity file is noted
    as the session starts and as it ends, and not in between: the bridge is the official CLI's code, in a child
    process gc_profile does not see into (and with ssh-config's ServerAliveInterval its bytes never stop, so
    a byte count could not tell an idle session from a busy one). A session that never connected (its exit
    code, SSH_NOT_CONNECTED, or refused before it ran) takes its start note back, and notes nothing at its
    end. The start note carries a nonce: another session's start in the same second is never taken back with it."""
    from . import upstream

    previous = _raw_activity(profile, endpoint)
    noted = note_activity(profile, endpoint, source=source, nonce=True)
    code = None
    try:
        code = upstream.exec_passthrough(profile, argv, command="ssh")
        return code
    finally:
        if code is None or code in SSH_NOT_CONNECTED[source]:  # None: refused before the official CLI ran
            take_back_activity(profile, endpoint, noted, previous)
        else:
            note_activity(profile, endpoint, refresh=True, source=source)  # not for a runtime released meanwhile


def cmd_proxy(args, out: Output):
    """ProxyCommand target for ssh-config: bridges stdio to the runtime's SSH WebSocket.

    Refuses rather than letting the official bridge auto-create a runtime for a
    session that is gone (it would, silently, and outside the ledger).
    """
    profile = _resolve_profile(args)
    require_sessions(profile)  # unreadable: the official CLI would create a runtime for the session it lacks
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
    return _ssh_session(profile, state.endpoint, ["ssh", "--proxy-mode", "-s", args.target, "-i",
                                                  str(ssh_key(profile))], source="proxy")


def _launcher_argv() -> list[str]:
    # -P: ssh runs the ProxyCommand from wherever ssh was started; -m alone would import from there first.
    return [Path(sys.executable).as_posix(), "-P", "-m", "gcprofile"]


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
    """Contents API paths are relative to the runtime's root (`/content/x` -> `content/x`).

    A relative path means /content/..., where exec and sh run, so
    `sh dev -- 'echo x > out.txt'` and `get dev out.txt` name the same file.
    """
    posix = PurePosixPath(path)
    if not posix.is_absolute():
        posix = PurePosixPath("/content") / posix
    return posix.as_posix().lstrip("/")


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
            if not piece and not last:
                raise GcError("upload_source_changed",
                              f"The local file shrank during the upload (expected {size} bytes).",
                              hint="Retry once nothing is writing to it; the remote copy is incomplete.")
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


def _sha256_file(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for piece in iter(lambda: stream.read(1 << 20), b""):
            digest.update(piece)
    return digest.hexdigest()


def _join_parts_code(parts_dir: str, count: int, remote: str, size: int, sha256: str) -> str:
    """A cell that joins the uploaded parts into /remote atomically, checks size and SHA-256, removes the parts."""
    return (
        "import hashlib, json, os, shutil\n"
        f"d, n, dst, size, want = {('/' + parts_dir)!r}, {count}, {('/' + remote)!r}, {size}, {sha256!r}\n"
        "r = {'ok': False}\n"
        "try:\n"
        "    os.makedirs(os.path.dirname(dst) or '/', exist_ok=True)\n"
        "    tmp = dst + '.gc_put'\n"
        "    h = hashlib.sha256()\n"
        "    with open(tmp, 'wb') as out:\n"
        "        for i in range(n):\n"
        "            with open(os.path.join(d, 'p%06d' % i), 'rb') as part:\n"
        "                while True:\n"
        "                    b = part.read(1 << 20)\n"
        "                    if not b: break\n"
        "                    h.update(b); out.write(b)\n"
        "    got = os.path.getsize(tmp)\n"
        "    if got != size or h.hexdigest() != want:\n"
        "        os.unlink(tmp)\n"
        "        r.update(cause='mismatch', bytes=got, sha256=h.hexdigest())\n"
        "    else:\n"
        "        os.replace(tmp, dst)\n"
        "        r.update(ok=True, bytes=got, sha256=want)\n"
        "finally:\n"
        "    shutil.rmtree(d, ignore_errors=True)\n"
        "print('GCP_RESULT ' + json.dumps(r))\n")


def upload_parallel(profile: Profile, name: str, remote: str, local: Path, size: int, *, streams: int,
                    part: int = TRANSFER_PART) -> dict:
    """Upload `local` as parts in parallel through the contents API, then join and verify them on the runtime.

    Each part is one request (its own file under /tmp), retried PART_RETRIES times; the runtime joins them in
    order into a temporary file beside /remote, checks its size and SHA-256 against this file's, and only then
    renames it into place: a cut or mismatched upload never replaces what was there.
    """
    import secrets
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import requests

    from .measure import parse_result

    sha256 = _sha256_file(local)
    count = max(1, -(-size // part))
    parts_dir = f"tmp/gc_put_{secrets.token_hex(6)}"
    local_state = threading.local()

    def client():
        if getattr(local_state, "client", None) is None:
            local_state.client = _contents(profile, name)
        return local_state.client

    def send(index: int) -> None:
        with open(local, "rb") as stream:
            stream.seek(index * part)
            piece = stream.read(part)
        expected = min(part, size - index * part)
        if len(piece) != expected:
            raise GcError("upload_source_changed", f"The local file changed during the upload (part {index}).",
                          hint="Retry once nothing is writing to it; the remote file was not replaced.")
        path = f"{parts_dir}/p{index:06d}"
        payload = {"name": path.rsplit("/", 1)[-1], "path": path, "type": "file", "format": "base64",
                   "content": base64.b64encode(piece).decode("ascii"), "chunk": 1}
        for attempt in range(PART_RETRIES + 1):
            try:
                client()._request("PUT", path, json_data=payload)
                return
            except (requests.RequestException, FileNotFoundError) as error:
                local_state.client = None
                if attempt == PART_RETRIES:
                    raise GcError("upload_failed", f"Part {index} of /{remote} failed {PART_RETRIES + 1} times: "
                                                   f"{error}") from None

    try:
        _contents(profile, name)._request("PUT", parts_dir, json_data={"type": "directory"})
    except (requests.RequestException, FileNotFoundError) as error:
        raise GcError("upload_failed", f"Could not make /{parts_dir} on '{name}': {error}") from None
    try:
        with ThreadPoolExecutor(max_workers=max(1, min(streams, count))) as pool:
            for future in [pool.submit(send, i) for i in range(count)]:
                future.result()
    except BaseException:
        with contextlib.suppress(Exception):
            _exec_capture(profile, name, f"import shutil; shutil.rmtree({('/' + parts_dir)!r}, ignore_errors=True)", 60,
                          history=False)
        raise
    result = _exec_capture(profile, name, _join_parts_code(parts_dir, count, remote, size, sha256), 600,
                           history=False)
    joined = parse_result(result.stdout or "") or {}
    if not joined.get("ok"):
        raise GcError("upload_failed", f"The parts of /{remote} did not join into this file "
                                       f"({joined.get('cause') or 'no answer from the kernel'}); nothing was replaced.",
                      details={"expected": {"bytes": size, "sha256": sha256},
                               "got": {k: joined.get(k) for k in ("bytes", "sha256")},
                               "stderr": (result.stderr or "")[-400:]})
    return {"parts": count, "streams": max(1, min(streams, count)), "sha256": sha256}


def cmd_put(args, out: Output):
    import time

    profile = _resolve_profile(args)
    name, _s, _e = _named(profile, args.target)
    local = Path(args.local)
    if not local.is_file():
        raise UsageError(f"{local} is not a file.")
    if not 1 <= args.streams <= 32:
        raise UsageError("--streams takes 1 to 32.")
    target = args.remote or f"/content/{local.name}"
    remote = _remote(target + local.name if target.endswith("/") else target)
    size = local.stat().st_size
    started = time.monotonic()
    extra: dict = {"streams": 1}
    if args.streams > 1 and size > TRANSFER_PART:
        extra = upload_parallel(profile, name, remote, local, size, streams=args.streams)
    else:
        with open(local, "rb") as stream:
            upload_stream(profile, name, remote, stream, size)
    seconds = time.monotonic() - started
    out.result({"profile": profile.name, "name": name, "local": str(local), "remote": "/" + remote, "bytes": size,
                **extra, "seconds": round(seconds, 2), "mbPerSecond": round(size / seconds / 1e6, 2) if seconds else None},
               lambda d: print(f"uploaded {d['local']} -> {d['remote']} ({d['bytes']} bytes, {d['seconds']} s, "
                               f"{d['mbPerSecond']} MB/s" + (f", {d['streams']} streams" if d.get("streams", 1) > 1 else "")
                               + ")"))


def _local_name(name: str) -> str:
    """A remote file name usable here: Windows refuses < > : " / \\ | ? * and a trailing dot or space."""
    if os.name != "nt":
        return name or "download"
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .") or "download"


def _download(profile: Profile, name: str, remote: str, local: Path) -> int:
    """Stream a remote file into `local` (atomically); returns its size.

    Jupyter's /files route streams any size. It answers 404 for a hidden
    file or a directory as well as a missing one, so the contents API decides
    those (and carries a hidden file's bytes, in memory).
    """
    from urllib.parse import quote

    import requests

    from .colab import CLIENT_AGENT
    from .fsutil import atomic_stream, atomic_write
    from .kernel import _fresh_state

    _store_, state = _fresh_state(profile, name)
    url = f"{state.url.rstrip('/')}/files/{quote(remote, safe='/')}"
    try:
        with requests.get(url, params={"authuser": "0", "colab-runtime-proxy-token": state.token},
                          headers={"X-Colab-Runtime-Proxy-Token": state.token, "X-Colab-Client-Agent": CLIENT_AGENT},
                          stream=True, timeout=(30, 300), allow_redirects=False) as response:
            if response.status_code == 200:
                size = 0
                with atomic_stream(local) as sink:
                    for piece in response.iter_content(1 << 20):
                        sink.write(piece)
                        size += len(piece)
                return size
            if response.status_code != 404:
                raise GcError("download_failed", f"Download of /{remote} failed: HTTP {response.status_code}.")
    except requests.RequestException as error:
        raise GcError("download_failed", f"Download of /{remote} failed: {error}") from None
    try:
        item = _contents(profile, name)._request("GET", remote, params={"format": "base64", "type": "file",
                                                                       "content": "1"})
    except FileNotFoundError:
        raise GcError("remote_not_found", f"/{remote} does not exist on '{name}'.",
                      hint="Relative paths are under /content.") from None
    except requests.RequestException as error:
        raise GcError("download_failed", f"Download of /{remote} failed: {error}") from None
    if item.get("type") != "file":
        raise UsageError(f"/{remote} is a {item.get('type')}, not a file.")
    content = item.get("content") or ""
    data = base64.b64decode(content) if item.get("format") == "base64" else content.encode("utf-8")
    atomic_write(local, data)
    return len(data)


def _download_ranges(profile: Profile, name: str, remote: str, local: Path, streams: int) -> int | None:
    """Download with parallel byte ranges from the /files route. None when it does not apply (no range support,
    a small file, a hidden one): the caller then streams it in one request."""
    import tempfile
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import quote

    import requests

    from .colab import CLIENT_AGENT
    from .fsutil import _replace_with_retry
    from .kernel import _fresh_state

    _store_, state = _fresh_state(profile, name)
    url = f"{state.url.rstrip('/')}/files/{quote(remote, safe='/')}"
    params = {"authuser": "0", "colab-runtime-proxy-token": state.token}
    headers = {"X-Colab-Runtime-Proxy-Token": state.token, "X-Colab-Client-Agent": CLIENT_AGENT}
    try:
        with requests.get(url, params=params, headers={**headers, "Range": "bytes=0-0"}, stream=True,
                          timeout=(30, 60), allow_redirects=False) as probe:
            total_text = (probe.headers.get("Content-Range") or "").rpartition("/")[2]
            if probe.status_code != 206 or not total_text.isdigit():
                return None
    except requests.RequestException:
        return None
    total = int(total_text)
    if total < 2 * TRANSFER_PART:
        return None
    count = -(-total // TRANSFER_PART)
    local.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{local.name}.", suffix=".tmp", dir=local.parent)
    os.close(fd)
    sessions = threading.local()

    def fetch(index: int) -> None:
        start = index * TRANSFER_PART
        end = min(total, start + TRANSFER_PART) - 1
        for attempt in range(PART_RETRIES + 1):
            try:
                session = getattr(sessions, "s", None) or requests.Session()
                sessions.s = session
                response = session.get(url, params=params, headers={**headers, "Range": f"bytes={start}-{end}"},
                                       timeout=(30, 300), allow_redirects=False)
                if response.status_code != 206 or len(response.content) != end - start + 1:
                    raise requests.RequestException(f"HTTP {response.status_code}, {len(response.content)} bytes")
                with open(temp, "r+b") as sink:
                    sink.seek(start)
                    sink.write(response.content)
                return
            except requests.RequestException as error:
                sessions.s = None
                if attempt == PART_RETRIES:
                    raise GcError("download_failed", f"Range {start}-{end} of /{remote} failed: {error}") from None

    try:
        with open(temp, "r+b") as sink:
            sink.truncate(total)
        with ThreadPoolExecutor(max_workers=max(1, min(streams, count))) as pool:
            for future in [pool.submit(fetch, i) for i in range(count)]:
                future.result()
        with open(temp, "r+b") as sink:
            os.fsync(sink.fileno())
        _replace_with_retry(temp, local)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    return total


def cmd_get(args, out: Output):
    import time

    profile = _resolve_profile(args)
    name, _s, _e = _named(profile, args.target)
    if not 1 <= args.streams <= 32:
        raise UsageError("--streams takes 1 to 32.")
    remote = _remote(args.remote)
    local = Path(args.local) if args.local else Path(_local_name(PurePosixPath(remote).name))
    if args.local and args.local.endswith(("/", "\\")) and not local.is_dir():
        # A trailing separator names a directory, as put's REMOTE does: made, never taken for a file name.
        try:
            local.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise GcError("local_write_failed", f"Cannot make {local}: {error}", exit_code=2) from None
    if local.is_dir():
        local = local / _local_name(PurePosixPath(remote).name)
    started = time.monotonic()
    streams = 1
    try:
        size = _download_ranges(profile, name, remote, local, args.streams) if args.streams > 1 else None
        if size is None:
            size = _download(profile, name, remote, local)
        else:
            streams = args.streams
    except OSError as error:
        raise GcError("local_write_failed", f"Cannot write {local}: {error}",
                      hint="Give a LOCAL path this machine accepts.", exit_code=2) from None
    seconds = time.monotonic() - started
    out.result({"profile": profile.name, "name": name, "remote": "/" + remote, "local": str(local), "bytes": size,
                "streams": streams, "seconds": round(seconds, 2),
                "mbPerSecond": round(size / seconds / 1e6, 2) if seconds else None},
               lambda d: print(f"downloaded {d['remote']} -> {d['local']} ({d['bytes']} bytes, {d['seconds']} s, "
                               f"{d['mbPerSecond']} MB/s)"))


def _fetch_code(url: str, remote: str, sha256: str | None, timeout: float) -> str:
    """A cell that downloads URL into /remote on the runtime (curl, else urllib), atomically and checked."""
    return (
        "import hashlib, json, os, shutil, subprocess, time, urllib.request\n"
        f"url, dst, want, limit = {url!r}, {('/' + remote)!r}, {sha256!r}, {timeout!r}\n"
        "os.makedirs(os.path.dirname(dst) or '/', exist_ok=True)\n"
        "tmp = dst + '.gc_fetch'\n"
        "r = {'ok': False}\n"
        "t0 = time.monotonic()\n"
        "try:\n"
        "    curl = shutil.which('curl')\n"
        "    if curl:\n"
        "        p = subprocess.run([curl, '-fsSL', '--retry', '3', '--max-time', str(int(limit)), '-o', tmp, url],\n"
        "                           capture_output=True, text=True)\n"
        "        if p.returncode != 0:\n"
        "            last = [l for l in p.stderr.splitlines() if l.strip()][-1:] or ['']\n"
        "            raise RuntimeError('curl exit %d: %s' % (p.returncode, last[0].strip()[-300:]))\n"
        "    else:\n"
        "        with urllib.request.urlopen(url, timeout=60) as resp, open(tmp, 'wb') as out:\n"
        "            shutil.copyfileobj(resp, out, 1 << 20)\n"
        "    h = hashlib.sha256()\n"
        "    with open(tmp, 'rb') as f:\n"
        "        for b in iter(lambda: f.read(1 << 20), b''): h.update(b)\n"
        "    size = os.path.getsize(tmp)\n"
        "    secs = time.monotonic() - t0\n"
        "    if want and h.hexdigest() != want.lower():\n"
        "        os.unlink(tmp)\n"
        "        r.update(reason='checksum_mismatch', sha256=h.hexdigest(), bytes=size)\n"
        "    else:\n"
        "        os.replace(tmp, dst)\n"
        "        r.update(ok=True, path=dst, bytes=size, sha256=h.hexdigest(), seconds=round(secs, 2),\n"
        "                 mbPerSecond=round(size / secs / 1e6, 2) if secs else None)\n"
        "except Exception as e:\n"
        "    if os.path.exists(tmp): os.unlink(tmp)\n"
        "    r.update(reason='fetch_failed', message='%s: %s' % (type(e).__name__, e))\n"
        "print('GCP_RESULT ' + json.dumps(r))\n")


def cmd_fetch(args, out: Output):
    from urllib.parse import urlsplit

    from .measure import parse_result

    profile = _resolve_profile(args)
    name, _s, _e = _named(profile, args.target)
    parts = urlsplit(args.url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise UsageError("fetch takes an http:// or https:// URL.")
    if args.sha256 and not re.fullmatch(r"[0-9a-fA-F]{64}", args.sha256):
        raise UsageError("--sha256 takes 64 hex digits.")
    base = PurePosixPath(parts.path).name or "download"
    target = args.remote or f"/content/{base}"
    remote = _remote(target + base if target.endswith("/") else target)
    out.info(f"'{name}' is downloading it itself...")
    result = _exec_capture(profile, name, _fetch_code(args.url, remote, args.sha256, args.timeout),
                           args.timeout + 120, history=False)
    data = parse_result(result.stdout or "") or {"reason": "fetch_failed", "message": "no answer from the kernel"}
    ok = data.pop("ok", False)
    error = None
    if not ok:
        reason = data.get("reason") or "fetch_failed"
        error = {"reason": reason, "message": f"'{name}' could not fetch the URL ({reason})"
                 + (f": {data['message']}" if data.get("message") else "") + "; nothing was replaced."}
    out.result({"profile": profile.name, "name": name, "remote": "/" + remote, **data},
               lambda d: print(f"fetched -> {d['remote']} ({d.get('bytes')} bytes, {d.get('mbPerSecond')} MB/s)"),
               error=error)


# ---- keep-alive ---------------------------------------------------------------------------------------

def _keepalive_start(profile: Profile, name: str, *, interval: float, mode: str, max_hours: float, out: Output,
                     release_at_end: bool = False, drive_token: bool = False):
    from . import keepalive

    status = keepalive.start(profile, name, interval_minutes=interval, mode=mode, max_hours=max_hours,
                             release_at_end=release_at_end, drive_token=drive_token)
    state = _local_sessions(profile).get(name)
    reclaim = (_runtime_timing(profile, state.endpoint)["expectedReclaimAt"]
               if state else None)
    # What runs, which for a supervisor that was already running is not necessarily what was asked for.
    actual, every = status.get("mode") or mode, float(status.get("intervalMinutes") or interval)
    out.info(f"Keep-alive for '{name}': {status['state']} (pid {status.get('pid')}, every {every:g} min, {actual}"
             f"{'' if status.get('changed') else ', already running'}). It does not survive a reboot, logoff or "
             f"sleep; gc_profile -p {profile.name} keepalive resume restarts it.")
    if not status.get("changed") and (actual, every) != (mode, interval):
        out.warn(f"'{name}' already has a keep-alive ({actual}, every {every:g} min), left as it is; to change it: "
                 f"gc_profile -p {profile.name} keepalive stop {name}, then start it again.")
    warning = _ineffective(profile.name, {"name": name, **status})
    if warning:
        out.warn(warning + (f" (here around {reclaim})" if reclaim else "") + ".")
    return {**status, "expectedReclaimAt": reclaim}


def _resume_log(line: str) -> None:
    """One line in data_dir()/resume.log: what `keepalive resume` did, for the run nobody watched (a logon task)."""
    from .config import data_dir
    from .errors import redact
    from .fsutil import iso

    try:
        data_dir().mkdir(parents=True, exist_ok=True)
        with open(data_dir() / "resume.log", "a", encoding="utf-8") as log:
            log.write(f"{iso()} pid {os.getpid()} {redact(line)}\n")
    except OSError:
        pass


def _keepalive_resume(profile: Profile | None, out: Output) -> None:
    """`keepalive resume` for one profile, or (None) every signed-in one: per-supervisor rows, never cut short.

    Run as a logon task it gets no launcher, so no `uv sync`: it compares the installed packages with
    uv.lock itself (`environment` in the answer, a warning, and resume.log), and logs what it did.
    """
    from . import envcheck, keepalive
    from .cli import print_skipped, signed_in_profiles

    mismatches = envcheck.lock_mismatches()
    if mismatches:
        out.warn("the installed packages differ from uv.lock (" + "; ".join(mismatches[:5])
                 + (f"; {len(mismatches) - 5} more" if len(mismatches) > 5 else "")
                 + "): run `uv sync --frozen` in the checkout, or any launcher, which syncs.")
        _resume_log("warning: the installed packages differ from uv.lock: " + "; ".join(mismatches))
    skipped: list[dict] = []
    try:
        if profile is None:
            profiles, skipped = signed_in_profiles(Config.load())
        else:
            profiles = [profile]
    except Exception as error:
        _resume_log(f"failed: {type(error).__name__}: {error}")
        raise
    rows = []
    for each in profiles:
        try:
            found = keepalive.resume(each, out=out)
        except GcError as error:
            rows.append({"profile": each.name, "name": None, "resumed": False, "error": error.as_dict()})
            continue
        for row in found:
            rows.append({"profile": each.name, **row})
            warning = _ineffective(each.name, row) if row.get("resumed") else None
            if warning:
                out.warn(warning + ".")
    failed = [r for r in rows if r.get("error")]
    for r in rows:
        who = f"{r['profile']}/{r['name']}" if r.get("name") else r["profile"]
        _resume_log(f"{who}: " + ("resumed, pid " + str(r.get("pid")) + ", spawn " + str(r.get("spawn"))
                                  + (", warning: " + r["spawnWarning"] if r.get("spawnWarning") else "")
                                  if r.get("resumed") else
                                  "FAILED: " + r["error"]["message"] if r.get("error") else
                                  "not resumed: " + str(r.get("skipped"))))
    _resume_log(f"done: {sum(1 for r in rows if r.get('resumed'))} resumed, {len(failed)} failed, "
                f"{len(skipped)} profiles skipped" + (", packages differ from uv.lock" if mismatches else ""))

    def human(d):
        for r in d["resumed"]:
            who = f"{r['profile']}/{r['name']}" if r.get("name") else r["profile"]
            if r.get("resumed"):
                print(f"resumed {who} (pid {r.get('pid')}, until {r.get('deadlineAt')})")
            elif r.get("error"):
                print(f"{who}: FAILED: {r['error']['message']}")
            elif r.get("skipped") == keepalive.MEASUREMENT_GONE:
                print(f"{who}: not resumed: {r['hint']}")
            else:
                print(f"{who}: not resumed, its --max-hours ended at {r.get('deadlineAt')}")
        if not d["resumed"]:
            print("Nothing to resume.")
        print_skipped(d["skippedProfiles"])

    data = {"profile": profile.name if profile else None, "resumed": rows, "skippedProfiles": skipped}
    if mismatches is not None:
        data["environment"] = {"matchesLock": not mismatches, "mismatches": mismatches}
    out.result(data, human, error=rows_error(failed, total=len(rows), what="supervisors"))


def cmd_keepalive(args, out: Output):
    from . import keepalive

    if getattr(args, "all_profiles", False):
        if args.action != "resume":
            raise UsageError("--all-profiles goes with keepalive resume.")
        if getattr(args, "profile", None) or args.target:
            raise UsageError("Give either -p (or a NAME) or --all-profiles, not both.")
        return _keepalive_resume(None, out)
    profile = _resolve_profile(args)
    if args.action == "run":  # the detached supervisor itself
        return keepalive.run(profile, args.target, interval_minutes=args.interval, mode=args.mode,
                             release_at_end=args.release_at_end, drive_token=args.drive_token,
                             max_hours=args.max_hours, endpoint=args.endpoint, spawn_token=args.spawn_token)
    if args.action == "resume":
        return _keepalive_resume(profile, out)
    if args.action == "status" and args.target is None:
        rows = keepalive.all_status(profile)
        if not getattr(args, "history", False):
            # The live ones, and those that stopped on their own while their runtime may still be up: what needs
            # a look. --history lists every record.
            rows = [r for r in rows if r.get("state") not in ("stopped", "none") or keepalive.gave_up(r)]
        out.result({"profile": profile.name, "keepalives": rows, "history": bool(getattr(args, "history", False))},
                   lambda d: print(table([[r["name"], r["state"], r.get("pid"), r.get("spawn") or "-",
                                           r.get("lastOkAt"), r.get("pings")] for r in d["keepalives"]],
                                         ["NAME", "STATE", "PID", "SPAWN", "LAST OK", "PINGS"])
                                   if d["keepalives"] else "No keep-alives."))
        return
    if args.action == "start":
        _check_interval(args.interval)
        if not 0 < args.max_hours <= 168:
            raise UsageError("--max-hours must be more than 0 and at most 168.")
        name, _s, _e = _named(profile, args.target)
        status = _keepalive_start(profile, name, interval=args.interval, mode=args.mode,
                                  release_at_end=args.release_at_end, drive_token=args.drive_token,
                                  max_hours=args.max_hours, out=out)
    else:
        name = args.target if args.target else _named(profile, None)[0]
        status = keepalive.stop(profile, name) if args.action == "stop" else keepalive.status(profile, name)
    def human(d):
        if args.action in ("start", "stop"):
            print(f"{d.get('name')}: {d.get('state')}"
                  + (f", pid {d['pid']}, every {d.get('intervalMinutes'):g} min ({d.get('mode')}), until "
                     f"{d.get('deadlineAt')}" if d.get("state") in ("running", "starting") and d.get("pid") else "")
                  + (", release at end" if d.get("releaseAtEnd") else "") + (", drive token" if d.get("driveToken")
                                                                             else ""))
            for row in d.get("skipped") or ():
                print(f"skipped pid {row['pid']}: its start time was not recorded, so it is not provably the "
                      "supervisor. Look at it, and end it yourself if it is.")
        else:
            print(kv([(k, v) for k, v in d.items() if k != "profile"]))

    out.result({"profile": profile.name, **status}, human)


def register():
    from .cli import HANDLERS

    HANDLERS.update({
        "up": cmd_up, "adopt": cmd_adopt, "ps": cmd_ps, "down": cmd_down, "exec": cmd_exec, "sh": cmd_sh, "ssh": cmd_ssh,
        "proxy": cmd_proxy, "ssh-config": cmd_ssh_config, "put": cmd_put, "get": cmd_get, "fetch": cmd_fetch,
        "keepalive": cmd_keepalive,
    })


register()
