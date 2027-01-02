# SPDX-License-Identifier: 0BSD
"""Local, bounded change journals. Sequence numbers belong to a stream in one home, across rotations."""

import atexit
import base64
import hashlib
import heapq
import json
import math
import os
import re
import sys
import threading
import time
from collections import deque
from datetime import UTC, datetime
from functools import lru_cache
from ipaddress import ip_address
from pathlib import Path


from .windows_console import BACKGROUND
from . import compute_replace_gate
from .profile_locks import FileLock
from .profile_paths import make_directory
from .errors import BridgeError, ProfileIsolationError, ValidationError, redact_text
from .fileio import atomic_replace, retry_sharing_violation
from .registry import process as bridge_env

LIMIT = 512 * 1024
MAX_LINE = 4096
CONTRACT_EVENTS = ("service.contract_changed", "service.contract_restored")
ROUTE_EVENTS = ("machine.route_fallback", "machine.route_restored")
MESSAGES = {
    "service.contract_changed": "renewal contract changed",
    "service.contract_restored": "renewal contract restored",
    "machine.route_fallback": "guest route failed",
    "machine.route_restored": "guest route restored",
    "machine.unfit": "machine is unfit",
    "machine.fit": "machine is fit again",
    "machine.replaced_has_changes": "previous machine renewed once for work or an incomplete check. Inspect it before expiry",
    "machine.lost": "lost contact with the machine",
    "machine.back": "machine answers again",
    "machine.restarted": "machine restarted (count {})",
    "machine.replaced": "machine was replaced",
    "machine.new_disk": "NEW DISK: everything that was on it is gone",
    "machine.disk_unknown": "the disk may be new: it has no mark to compare. The lease is renewed as before",
    "service.outage": "the service restarts machines, {} of them until now. The lease timer repairs each one again and "
    "again",
    "service.outage_ended": "the service restarted no machine for 30 minutes",
    "lease.quiet": "machine visits paused until Unix time {}. Lease renewal continues",
    "lease.quiet_ended": "quiet period ended",
    "lease.journal_failed": "could not record the renewal (OS error {}). Check the lease journal volume",
    "lease.renewed": "lease was renewed",
    "lease.checks_failed": "lease checks failed after first login became available",
    "lease.renewal_failed": "lease could not be renewed",
    "lease.closing": "its owner ends the lease. No answer from the machine is expected now",
    "lease.ended": "the service confirmed the lease ended",
    "lease.revived": "its ended machine ran again at the service. The bridge ends it again",
    "lease.ending": "lease ends within 30 minutes",
    "disk.high": "disk is {}% full",
    "memory.high": "memory is {}% in use",
    "job.finished": "job ended with exit {}",
    "job.lost": "job was lost: the machine restarted, or the keeper of the job was ended",
    "worker.finished": "worker finished",
    "worker.failed": "worker failed",
    "worker.question": "worker asks for input",
    "quota.estimate80": "Dot worker usage estimate reached 80%",
    "quota.estimate95": "Dot worker usage estimate reached 95%",
    "gateway.started": "gateway started",
    "gateway.stopped": "gateway stopped",
    "gateway.limited": "gateway refused a request at a limit",
    "gateway.credit_change": "gateway changed the credit for a model",
    "gateway.open": "gateway accepts requests again",
    "signin.ending": "sign-in ends within 30 minutes",
    "signin.ended": "the service ended the sign-in",
}
# These have a journal of their own: a program of an earlier version reads the other one.
FITNESS = ("machine.unfit", "machine.fit", "machine.replaced_has_changes")


# Share the auxiliary journal introduced in 0.2.5. Older processes never open it.
AUXILIARY = (*ROUTE_EVENTS, "lease.revived", "lease.journal_failed")


def journal(home, fitness=False):
    # Older readers reject unknown event kinds, even while appending. Keep their sequence readable.
    if fitness == "contract":
        return Path(home) / ".dot_bridge" / "events-contract.jsonl"
    if fitness == "route":
        return Path(home) / ".dot_bridge" / "events-route.jsonl"
    return Path(home) / ".dot_bridge" / ("events-fitness.jsonl" if fitness else "events.jsonl")


@lru_cache(maxsize=128)
def _label(text):
    from .compute_errors import redact_addresses

    if text == redact_addresses(redact_text(text)) and text.isprintable():
        try:
            ip_address(text)
        except ValueError:
            return text[:128]
    return "redacted-" + hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def _line(stream):
    line = stream.readline(MAX_LINE + 1)
    if len(line) > MAX_LINE:
        raise ValidationError("Event journal record is too long.")
    return line if line.endswith(b"\n") else b""


def _fitness_evidence(causes):
    fields = {
        "slow": ("at", "since", "seconds", "ratio"),
        "network": ("since", "window_s", "asked", "failed", "slow"),
        "download": ("at", "since", "mb_s", "median_mb_s", "machines", "looks"),
    }
    evidence = {}
    for cause, numeric in fields.items():
        data = causes.get(cause)
        if not isinstance(data, dict) or not all(
            type(data.get(k)) in (int, float) and 0 <= data[k] < 1e16 and math.isfinite(data[k]) for k in numeric
        ):
            continue
        if data["since"] > 253402300799:
            continue
        evidence[cause] = {k: data[k] for k in numeric}
        if cause == "network" and data.get("witness") in ("peers", "addresses"):
            evidence[cause]["witness"] = data["witness"]
        if cause == "download":
            scope = data.get("scope")
            evidence[cause]["scope"] = scope if scope in ("call", "together", "day") else "matched peers"
    return evidence


def _fitness_fields(data):
    fields = _fitness_evidence(data)
    handle = data.get("handle")
    if isinstance(handle, str) and re.fullmatch(r"env-[0-9a-f]{32}", handle):
        fields["handle"] = handle
    return fields


def _ending_fields(seen, handle):
    fields = {}
    if isinstance(handle, str) and re.fullmatch(r"env-[0-9a-f]{32}", handle):
        fields["handle"] = handle
    if (
        not isinstance(seen, dict)
        or not all(type(seen.get(k)) is int and 0 <= seen[k] <= 2**63 for k in ("bytes", "files", "age_seconds"))
        or not all(type(seen.get(k)) is bool for k in ("complete", "other"))
    ):
        return fields
    fields["unsaved"] = {k: seen[k] for k in ("bytes", "files", "age_seconds", "complete", "other")}
    return fields


def _decode(line):
    if len(line) > MAX_LINE:
        raise ValidationError("Event journal record is too long.")
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        raise ValidationError("Cannot read the event journal record.") from None
    if not isinstance(row, dict):
        raise ValidationError("Invalid event journal record.")
    version = row.get("version", 1)
    if type(version) is not int or version != 1 or not isinstance(row.get("kind"), str) or row["kind"] not in MESSAGES:
        raise ValidationError("Unsupported event journal format. Check the bridge version.")
    value = row.get("value")
    if row["kind"] == "gateway.credit_change":
        if not (
            isinstance(value, dict)
            and value.get("billing") in ("dot", "codex")
            and value.get("fallback_from") in ("dot", "codex")
            and isinstance(value.get("fallback_reason"), str)
        ):
            raise ValidationError("Invalid credit change in the event journal.")
        reason = value["fallback_reason"]
        row["value"] = {
            "billing": value["billing"],
            "fallback_from": value["fallback_from"],
            "fallback_reason": reason if re.fullmatch(r"[a-z0-9_]{1,80}", reason) else "model_unavailable",
        }
    elif "value" in row and type(value) is not int:
        raise ValidationError("Invalid event journal record.")
    if (
        type(row.get("seq")) is not int
        or row["seq"] < 1
        or not isinstance(row.get("subject"), str)
        or type(row.get("at")) not in (int, float)
        or not -62135596800 <= row["at"] < 253402300799
    ):
        raise ValidationError("Invalid event journal record.")
    row["subject"] = _label(row["subject"])
    result = {key: row[key] for key in ("seq", "at", "kind", "subject", "value") if key in row}
    if row["kind"] in (*ROUTE_EVENTS, *CONTRACT_EVENTS) and isinstance(row.get("detail"), str):
        result["detail"] = " ".join(redact_text(row["detail"]).split())[:400]
    if row["kind"] == "lease.ending":
        result.update(_ending_fields(row.get("unsaved"), row.get("handle")))
    if row["kind"] in ("machine.unfit", "machine.fit"):
        result.update(_fitness_fields(row))
    return result


def _tail(path, *, repair=False):
    if not path.exists():
        return 0
    with retry_sharing_violation(lambda: path.open("r+b" if repair else "rb")) as f:
        size = f.seek(0, 2)
        start = max(0, size - 2 * MAX_LINE)
        f.seek(start)
        data = f.read()
        end = data.rfind(b"\n") + 1
        if not end and start:
            raise ValidationError("Incomplete event journal record is too long.")
        seq = _decode(data[:end].splitlines()[-1])["seq"] if end else 0
        if repair and end < len(data):
            f.truncate(start + end)
        return seq


def _already_recorded(path, previous, key):
    # A process can stop after the append and before replacing its stamp.
    suffix = b',"once":"' + key.encode("ascii") + b'"}\n'
    for part in (path, previous):
        if part.exists():
            with retry_sharing_violation(lambda: part.open("rb")) as stream:
                if any(line.endswith(suffix) for line in iter(lambda: _line(stream), b"")):
                    return True
    return False


def _recorded_period(path, previous, kind, start):
    for part in (path, previous):
        if part.exists():
            with retry_sharing_violation(lambda: part.open("rb")) as stream:
                for line in iter(lambda: _line(stream), b""):
                    row = json.loads(line)
                    if isinstance(row, dict) and row.get("kind") == kind:
                        through = row.get("period_through", row["at"])
                        if through >= start.timestamp():
                            return datetime.fromtimestamp(through, UTC)


def _append(home, kind, subject, value=None, *, once=None, since=None, at=None, on_recorded=None):
    path = journal(
        home, fitness="contract" if kind in CONTRACT_EVENTS else "route" if kind in AUXILIARY else kind in FITNESS
    )
    previous = path.with_suffix(".1")
    try:
        make_directory(path.parent, mode=0o700, parents=True, exist_ok=True)
        with FileLock(str(path) + ".lock", timeout=5):
            if once is not None or since is not None:
                # Sign-in warnings can come from several processes reading the same credential.
                from .fileio import atomic_write_text

                marker, last = path.with_name(kind + ".stamp"), b""
                if marker.exists():
                    with retry_sharing_violation(lambda: marker.open("rb")) as stream:
                        last = stream.read(256)
            if since is not None:
                # The estimated start can move a little. The time of the last record decides, not its exact period.
                start = datetime.fromisoformat(since)
                try:
                    if datetime.fromisoformat(last.decode()) >= start:
                        return True
                except (TypeError, ValueError):
                    pass  # No record yet, or a stamp that nobody can read.
                recorded = _recorded_period(path, previous, kind, start)
                if recorded is not None:
                    atomic_write_text(marker, recorded.isoformat())
                    return True
            if once is not None:
                if last == str(once).encode():
                    return True
                key = hashlib.sha256(f"{kind}/{once}".encode()).hexdigest()
                if _already_recorded(path, previous, key):
                    atomic_write_text(marker, str(once))
                    return True
            seq = _tail(path, repair=True) or _tail(previous)
            row = dict(
                version=1, seq=seq + 1, at=time.time() if at is None else at, kind=kind, subject=_label(str(subject))
            )
            if since is not None:
                row["period_through"] = max(start.timestamp(), row["at"])
            if kind in ("machine.unfit", "machine.fit") and isinstance(value, dict):
                row.update(_fitness_fields(value))
            elif kind == "lease.ending" and isinstance(value, dict):
                row.update(_ending_fields(value, value.get("handle")))
            elif kind in (*ROUTE_EVENTS, *CONTRACT_EVENTS):
                row["detail"] = str(value)[:400]
            elif value is not None:
                row["value"] = value
            if once is not None:
                row["once"] = key
            line = (json.dumps(row, separators=(",", ":")) + "\n").encode()
            if path.exists() and path.stat().st_size + len(line) > LIMIT:
                atomic_replace(path, previous)
            flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_BINARY", 0)
            fd = retry_sharing_violation(lambda: os.open(path, flags, 0o600))
            with os.fdopen(fd, "ab") as out:
                out.write(line)
                if once is not None and kind in FITNESS:
                    out.flush()
                    os.fsync(out.fileno())
            if on_recorded is not None:
                on_recorded()
            if since is not None:
                atomic_write_text(marker, max(start, datetime.fromtimestamp(row["at"], UTC)).isoformat())
            elif once is not None:
                atomic_write_text(marker, str(once))
    except (OSError, TypeError, ValueError):
        return False
    if kind == "lease.ending":
        from .compute_copy import command_text

        action = command_text(_ending_argv(home, row))
        notify_ending(row["subject"], f"Lease ends within 30 minutes. {_ending_amount(row)} Run {action}.")
    return True


def _ending_argv(home, row):
    verb = "save" if row.get("unsaved") else "status"
    return ["dot_bridge", "--codex-home", str(home), "compute", verb, row.get("handle", row["subject"])]


def _ending_amount(row):
    from .compute_warning import amount

    return amount(row["unsaved"]) if row.get("unsaved") else "Unsaved work has not been measured."


def notify_ending(subject, message):
    """Best effort on the desktop of the signed-in user. No shell interpolation."""
    import subprocess

    if bridge_env.get("DOT_BRIDGE_NO_NOTICES"):
        return

    if os.name == "nt":
        script = """Add-Type -AssemblyName System.Windows.Forms
$notice=ConvertFrom-Json -InputObject ([Console]::In.ReadToEnd())
$n=New-Object System.Windows.Forms.NotifyIcon
$n.Icon=[System.Drawing.SystemIcons]::Warning
$n.Visible=$true
$n.ShowBalloonTip(5000,$notice.title,$notice.message,2)
Start-Sleep -Seconds 6
$n.Dispose()"""
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", script]
    else:
        argv = ["notify-send", "--", subject, message]

    def show():
        try:
            subprocess.run(
                argv,
                input=json.dumps(dict(title=subject, message=message)).encode("ascii") if os.name == "nt" else b"",
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                **BACKGROUND,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    threading.Thread(target=show, daemon=True).start()


# Never do journal I/O while the producer owns a lease, gateway or worker lock.
# One FIFO per process preserves local observation order and bounds memory on a stalled disk.
_pending = deque()
_guard = threading.Lock()
_writer = None


def _after_fork():
    global _pending, _guard, _writer
    _pending, _guard, _writer = deque(), threading.Lock(), None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def _drain():
    global _writer
    while True:
        with _guard:
            if not _pending:
                _writer = None
                return
            function, args, kwargs = _pending.popleft()
        try:
            function(*args, **kwargs)
        except Exception:
            # Malformed local data or an unavailable filesystem affects only this observation.
            pass


def publish(home, kind, subject, value=None, *, once=None, since=None, on_recorded=None):
    """`once` names one occasion. `since` is the start of a period, in ISO form, that gets one record of this kind."""
    _enqueue(
        _append, (home, kind, subject, value), dict(once=once, since=since, at=time.time(), on_recorded=on_recorded)
    )


def _enqueue(function, args, kwargs):
    global _writer
    with _guard:
        if len(_pending) >= 1024:
            return
        _pending.append((function, args, kwargs))
        if _writer is None:
            _writer = threading.Thread(target=_drain, daemon=True, name="event-journal")
            try:
                _writer.start()
            except RuntimeError:
                _pending.clear()
                _writer = None


def _flush(timeout):
    with _guard:
        thread = _writer
    if thread is not None:
        thread.join(timeout)


# Give short-lived commands a bounded opportunity to deliver their last observation.
atexit.register(_flush, 0.2)


def read(home, after, offsets=None, *, fitness=False):
    """Read both generations under one lock. Cache byte offsets by first sequence,
    so a follower can resume the same file after it moves to the previous name."""
    _flush(0.5)
    path = journal(home, fitness)
    previous = path.with_suffix(".1")
    if not path.exists() and not previous.exists():
        if after:
            raise ValidationError("Event cursor expired: the journal is gone.")
        return []
    with FileLock(str(path) + ".lock", timeout=10):
        rows = []
        earliest, latest = None, 0
        ends = {}
        for part in (previous, path):
            if not part.exists():
                continue
            with retry_sharing_violation(lambda: part.open("rb")) as stream:
                first = _line(stream)
                if not first:
                    continue
                begin = _decode(first)["seq"]
                if latest and begin != latest + 1:
                    raise ValidationError("Broken event sequence between journal generations.")
                if earliest is None:
                    earliest = begin
                last, offset = (offsets or {}).get(begin, (begin - 1, 0))
                stream.seek(offset)
                while line := _line(stream):
                    row = _decode(line)
                    if row["seq"] != last + 1:
                        raise ValidationError("Broken event sequence within a journal generation.")
                    last, offset = row["seq"], stream.tell()
                    if after is None or last > after:
                        rows.append(row)
                ends[begin] = last, offset
                latest = last
        if after is not None and (after > latest or earliest is not None and after < earliest - 1):
            raise ValidationError("Event cursor expired: replay retained history with dot_bridge events.")
        if offsets is not None:
            offsets.clear()
            offsets.update(ends)
        return rows


def _stamp(home, fitness=False):
    """Look before acquiring the lock. A racing append may cause an extra read."""
    path = journal(home, fitness)
    stamps = []
    for part in (path, path.with_suffix(".1")):
        try:
            st = part.stat()
            stamps.append((st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        except FileNotFoundError:
            stamps.append(None)
    return stamps


def _cursor(positions):
    positions = {k: v for k, v in positions.items() if v or not k.endswith((".fitness", ".route", ".contract"))}
    return "e1." + base64.urlsafe_b64encode(json.dumps(positions, separators=(",", ":")).encode()).decode().rstrip("=")


def _start(since, homes):
    positions = dict.fromkeys(homes)
    if not since:
        return positions, None
    if match := re.fullmatch(r"(\d{1,10})([smhd])", since):
        return positions, time.time() - int(match[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]
    if since.startswith("e1."):
        try:
            saved = json.loads(base64.urlsafe_b64decode(since[3:] + "==="))
            if (
                isinstance(saved, dict)
                and {k for k in positions if not k.endswith((".fitness", ".route", ".contract"))}
                <= saved.keys()
                <= positions.keys()
                and all(type(v) is int and v >= 0 for v in saved.values())
            ):
                return positions | saved, None
        except (ValueError, RecursionError):
            pass
    raise ValidationError(
        "Use a cursor from the same profiles, or a duration such as 30m or 1d.", details={"argument": "--since"}
    )


def add_arguments(event_feed):
    event_feed.add_argument("--all-profiles", action="store_true", help="Include every discovered profile.")
    event_feed.add_argument("--since", metavar="CURSOR|DURATION", help="Resume after a cursor or look back, e.g. 30m.")
    event_feed.add_argument("--follow", action="store_true", help="Wait for new changes until interrupted.")
    event_feed.add_argument("--until", metavar="KIND[=SUBJECT]", help="Follow through the first matching change.")


def quick(argv):
    """Keep HTTP, MCP and the full command tree out of a long-lived follower."""
    import argparse
    from .msys_paths import MARKER_ENV
    from .registry import process as bridge_env
    from .status import add_profile_arguments

    if "--" in argv or bridge_env.get(MARKER_ENV) or (os.name == "nt" and bridge_env.get("MSYSTEM")):
        return None
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("command", nargs="?")
    add_profile_arguments(parser)
    add_arguments(parser)
    try:
        args, extra = parser.parse_known_args(argv)
    except argparse.ArgumentError:
        return None
    if args.command == "events" and not extra:
        return run(args)
    return None


def run(args):
    try:
        return _run(args)
    except BridgeError as exc:
        if args.as_json:
            failure = dict(error=str(exc), code=exc.code)
            print(json.dumps(failure), file=sys.stderr)
            # An unreadable journal and an expired cursor end the feed on stderr, so that stdout has events only. A
            # refused argument comes before the first event, and its caller reads stdout.
            if "argument" in exc.details or isinstance(exc, ProfileIsolationError):
                from .status import step_after

                print(json.dumps(failure | {"next": step_after(exc, "dot_bridge events")} | exc.details), flush=True)
        else:
            print(str(exc), file=sys.stderr)
        return 1


def _run(args):
    from .profiles import resolve_profile

    ctx = resolve_profile(
        codex_home=args.codex_home, profile=args.profile, config_path=args.cg_config, require_existing_codex_home=False
    )
    if args.all_profiles and (args.profile or args.codex_home):
        raise ValidationError("Choose --all-profiles or an individual home.", details={"argument": "--all-profiles"})
    profiles = (ctx, *ctx.discovered) if args.all_profiles else (ctx,)
    homes = {}
    for profile in profiles:
        home = profile.codex_home.resolve()
        key = hashlib.sha256(os.fsencode(os.path.normcase(str(home)))).hexdigest()[:16]
        homes.setdefault(key, (_label(profile.name), home))
        homes.setdefault(key + ".contract", (_label(profile.name), home))
        homes.setdefault(key + ".route", (_label(profile.name), home))
        homes.setdefault(key + ".fitness", (_label(profile.name), home))
    positions, cutoff = _start(args.since, homes)
    following = args.follow or args.until is not None
    match_kind, qualified, match_subject = (args.until or "").partition("=")
    if args.until is not None and match_kind not in MESSAGES:
        raise ValidationError("Use an event kind or kind=subject with --until.", details={"argument": "--until"})
    first = True
    stamps = {}
    offsets = {key: {} for key in homes}
    try:
        while True:
            batches = []
            for key, (_, home) in homes.items():
                fitness = key.split(".")[1] if key.endswith((".contract", ".route")) else key.endswith(".fitness")
                if fitness and not positions[key] and not any(_stamp(home, fitness)):
                    positions[key] = 0
                    continue
                if following:
                    stamp = _stamp(home, fitness)
                    if not first and stamp == stamps.get(key):
                        continue
                    stamps[key] = stamp
                rows = read(home, positions[key], offsets[key], fitness=fitness)
                if positions[key] is None:
                    positions[key] = rows[0]["seq"] - 1 if rows else 0
                if following and first and not args.since:
                    if rows:
                        positions[key] = rows[-1]["seq"]
                    continue
                if first and cutoff is not None and rows and rows[0]["seq"] > 1 and rows[0]["at"] > cutoff:
                    print(
                        f"dot_bridge events: {homes[key][0]}: older events of this time are gone already. The journal "
                        f"keeps the newest {2 * LIMIT >> 20} MB. The oldest one that is left is of "
                        f"{datetime.fromtimestamp(rows[0]['at'], UTC).isoformat(timespec='seconds')}.",
                        file=sys.stderr,
                        flush=True,
                    )
                batches.append([(r["at"], key, r["seq"], r) for r in rows])
            for _, key, seq, row in heapq.merge(*batches):
                positions[key] = seq
                if cutoff is not None and row["at"] < cutoff:
                    continue
                profile = homes[key][0]
                stamp = datetime.fromtimestamp(row["at"], UTC).isoformat(timespec="seconds")
                cursor = _cursor(positions)
                if key.endswith((".contract", ".route")):
                    row["stream"] = key.split(".")[1]
                if key.endswith(".fitness"):
                    row["stream"] = "fitness"
                if row["kind"] in ("machine.unfit", "machine.replaced_has_changes"):
                    row["next_argv"] = [
                        "dot_bridge",
                        "--codex-home",
                        str(homes[key][1]),
                        "compute",
                        *(
                            ["status", row["subject"]]
                            if row["kind"] == "machine.replaced_has_changes"
                            # By its handle, because another lease can have the name by now.
                            else ["replace" if compute_replace_gate.OFFERED else "status", row["handle"]]
                            if "handle" in row
                            else ["list"]
                        ),
                    ]
                if row["kind"] == "lease.ending":
                    row["next_argv"] = _ending_argv(homes[key][1], row)
                if args.as_json:
                    print(json.dumps(dict(row, profile=profile, cursor=cursor)), flush=True)
                else:
                    message = row.get("detail") or MESSAGES[row["kind"]].format(row.get("value"))
                    if row["kind"] == "machine.unfit" and (causes := _fitness_evidence(row)):
                        from .compute_fitness import description

                        message = description({"since": min(v["since"] for v in causes.values()), "causes": causes})
                    if row["kind"] == "lease.ending":
                        message += ". " + _ending_amount(row).rstrip(".")
                    if "next_argv" in row:
                        from .compute_copy import command_text

                        message += ". Run " + command_text(row["next_argv"])
                    label = " ".join(f"{profile} {row['subject']}".split())
                    label = "".join(c for c in label if c.isprintable())
                    print(f"{stamp} {label} {message} [{cursor}]", flush=True)
                if match_kind == row["kind"] and (not qualified or _label(match_subject) == row["subject"]):
                    return 0
            if not following:
                return 0
            cutoff = None  # --since filters history. New appends follow sequence across clock changes.
            first = False
            time.sleep(5)
    except (KeyboardInterrupt, BrokenPipeError):
        return 0
    except (OSError, ValueError) as exc:
        print(f"Cannot read the event journal: {exc}", file=sys.stderr)
        return 1
