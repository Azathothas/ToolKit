# SPDX-License-Identifier: 0BSD
"""`compute up PREFIX --count N`: lease more machines than wanted, measure them, and give out only the best good ones.

Hosts of the service differ by a factor of six, and a host shows it only after the lease. So this leases some more at
the same time, measures all at the same time, sets up and checks the fastest, and ends the rest.

The list of one call is in D/compute-fleets/ID.json, but the leases themselves say what is true: each one carries the
ID in its record from its first moment, and giving a machine out takes the ID away in the same write that starts its
renewals. So whatever ends this program, `--continue ID` goes on and `--cancel ID` ends what was never given out.

Only a machine that still carries the ID can be ended here, and only after a look that found nothing on it. In doubt
it stays: a machine too many costs a little, and a wrong end costs somebody's work."""

import hashlib
import json
import math
import os
import re
import signal
import sys
import threading
import time
from contextlib import contextmanager, suppress
from copy import copy
from pathlib import Path
from uuid import uuid4

from filelock import Timeout

from .profile_locks import FileLock
from .profile_paths import make_directory
from . import compute_fleet_look as look
from .compute_errors import Outcome, printable
from .compute_fleet_mark import USED, unmark
from .compute_unsaved import plural
from .errors import BridgeError, ValidationError
from .fileio import read_shared, read_shared_bytes

MOST = 200
OVER = 1.6  # Told by users on 27 December: of 28 machines 8 were 1.5 to 6 times slower than the best.
STARTS_AT_ONCE = 24
ENDS_AT_ONCE = 8
AGAIN_S = 10  # Before a measurement that failed is repeated.
PAUSES = (20, 60)  # Before a start that met a fault of the moment goes on, on the same machine.
KEEP_LISTS = 20
LEAVE = os._exit  # After Ctrl-C the starts still wait for the service. Their records hold what the next command needs.
# What a call for several machines passes on to each start, and stores for `--continue`.
OPTIONS = (
    *("net", "size", "ram_percent", "persistent_tailnet", "tailscale_credential_file", "plain", "direct_tailnet"),
    *("ttl", "keep", "output", "route", "group", "no_autostart", "add_configuration"),
)


def folder(home):
    return Path(home) / ".dot_bridge" / "compute-fleets"


class Fleet:
    """The list of one call."""

    def __init__(self, home, ident, data):
        self.home, self.ident, self.data = home, ident, data
        self._write_lock = threading.RLock()

    @property
    def path(self):
        return folder(self.home) / f"{self.ident}.json"

    @classmethod
    def new(cls, home, prefix, data):
        fleet = cls(home, f"{prefix[:40]}-{uuid4().hex}", data)
        make_directory(fleet.path.parent, parents=True, exist_ok=True)
        lists = []
        for path in fleet.path.parent.glob("*.json"):
            with suppress(OSError):
                lists.append((path.stat().st_mtime, path))
        lists.sort()
        for _, old in lists[:-KEEP_LISTS]:
            with suppress(OSError, ValueError):
                data = json.loads(read_shared(old))
                if isinstance(data, dict) and data.get("state") in ("cancelled", "done"):
                    old.unlink()
        return fleet

    @staticmethod
    def valid_open(data):
        from .compute_session import valid_alias

        names, giving, options = (data.get(key) for key in ("names", "giving", "options"))
        return (
            type(data.get("count")) is int
            and type(data.get("total")) is int
            and 1 <= data["count"] <= MOST
            and data["count"] <= data["total"] <= 2 * MOST
            and isinstance(names, list)
            and len(names) == data["total"]
            and all(valid_alias(n) for n in names)
            and len(set(names)) == len(names)
            and isinstance(giving, dict)
            and giving.keys() <= set(names)
            and all(isinstance(h, str) and re.fullmatch(r"env-[0-9a-f]{32}", h) for h in giving.values())
            and len(set(giving.values())) == len(giving)
            and isinstance(options, dict)
            and {"keep", "group", "ttl", "plain", "persistent_tailnet", "tailscale_credential_file"} <= options.keys()
            and isinstance(data.get("rejecting", {}), dict)
            and data.get("rejecting", {}).keys() <= set(names)
            and all(
                isinstance(h, str) and re.fullmatch(r"env-[0-9a-f]{32}", h) for h in data.get("rejecting", {}).values()
            )
            and isinstance(data.get("joining", {}), dict)
            and data.get("joining", {}).keys() <= giving.keys()
            and all(isinstance(group, str) for group in data.get("joining", {}).values())
            and isinstance(data.get("setup_done"), dict)
            and all(code is None or type(code) is int and 0 <= code <= 255 for code in data["setup_done"].values())
            and isinstance(data.get("setup_requests", {}), dict)
            and all(
                isinstance(entry, dict)
                and re.fullmatch("[0-9a-f]{64}", str(entry.get("digest")))
                and "request_id" in entry
                and (entry["request_id"] is None or re.fullmatch("[0-9a-f]{32}", str(entry["request_id"])))
                for entry in data.get("setup_requests", {}).values()
            )
            and "setup" in data
            and (data["setup"] is None or isinstance(data["setup"], str))
            and all(
                isinstance(data.get(key), list) and all(isinstance(s, str) for s in data[key])
                for key in ("cpu", "tools")
            )
        )

    @classmethod
    def read(cls, home, ident):
        """An unfinished list."""
        try:
            if not re.fullmatch(r"[a-z][a-z0-9-]{0,80}", ident):
                raise ValueError
            text = read_shared_bytes(folder(home) / f"{ident}.json")
        except (FileNotFoundError, ValueError, TypeError) as exc:
            known = ", ".join(open_lists(home)) or "none"
            raise ValidationError(f"There is no list {printable(ident)} in this profile. Unfinished: {known}.") from exc
        try:
            data = json.loads(text)
            state = data["state"]
            if isinstance(setup := data.get("setup"), dict):
                if set(setup) != {"file", "timeout"}:
                    raise ValueError
                data["setup"], data["setup_timeout"] = setup["file"], setup["timeout"]
                if not isinstance(setup["file"], str) or not setup["file"] or not isinstance(setup["timeout"], str):
                    raise ValueError
                from .compute_job import seconds_of

                seconds_of(setup["timeout"])
            if state not in ("open", "cancelled", "done") or state == "open" and not cls.valid_open(data):
                raise ValueError
        except (ValueError, KeyError, TypeError) as exc:
            raise ValidationError(
                f"The list {ident} is damaged or unsupported. Preserve it and restore a verified copy."
            ) from exc
        if state != "open":
            raise ValidationError(
                f"The list {ident} is {state}. Its machines were given out or ended. To end one that was given out, "
                "use dot_bridge compute down NAME."
            )
        return cls(home, ident, data)

    def save(self, **changes):
        with self._write_lock:
            self.data.update(changes)
            from .sessions import _atomic_write_json

            record = self.data
            if limit := record.get("setup_timeout"):
                # Older fleet readers require a string path. They must refuse a script whose limit they cannot enforce.
                record = {**record, "setup": {"file": record["setup"], "timeout": limit}}
                del record["setup_timeout"]
            _atomic_write_json(self.path, record, require_private=look.network.has_custom_endpoint(record))

    def migrate_setup(self, manager, script):
        """Older lists cannot distinguish a script never started from one that ended before the PC saved."""
        if "setup_requests" in self.data:
            return
        requests = {}
        digest = hashlib.sha256(script).hexdigest()
        for handle, _ in mine(manager, self.ident).values():
            code = self.data["setup_done"].get(handle)

            def migrate(member):
                attempts = member.setdefault("setup_requests", {})
                if digest not in attempts and (code is None or code == 0):
                    attempt = {"phase": "legacy"}
                    if code == 0:
                        attempt["result"] = {"state": "ended", "exit_code": 0}
                    attempts[digest] = attempt

            member = look.change(manager, handle, migrate)["compute"]
            prior = member["setup_requests"].get(digest, {})
            requests[handle] = {"digest": digest, "request_id": prior.get("request_id")}
        self.save(setup_requests=requests)

    def bind_setup(self, handle, digest, request):
        with self._write_lock:
            entry = {"digest": digest, "request_id": request}
            if self.data["setup_requests"].get(handle) != entry:
                self.data["setup_requests"][handle] = entry
                self.data["setup_done"].pop(handle, None)
                self.save()

    def record_setup(self, handle, code):
        with self._write_lock:
            self.data["setup_done"][handle] = code
            self.save()

    @contextmanager
    def alone(self):
        lock = FileLock(str(self.path) + ".lock")
        try:
            lock.acquire(timeout=0)
        except Timeout as exc:
            raise BridgeError(f"Another command still works on {self.ident}. Wait for its end.", code="busy") from exc
        try:
            yield
        finally:
            lock.release()


def open_lists(home):
    found = []
    for path in sorted(folder(home).glob("*.json")):
        with suppress(OSError, ValueError):
            data = json.loads(read_shared(path))
            if isinstance(data, dict) and data.get("state") == "open":
                found.append(path.stem)
    return found


def mine(manager, ident):
    """{name: (handle, record)} of the leases that this call made and did not give out."""
    from .compute_session import alias_of

    return {
        alias_of(row["compute"]) or handle: (handle, row)
        for handle, row in manager.records().items()
        if isinstance(row.get("compute"), dict) and row["compute"].get("fleet") == ident
    }


def given(manager, fleet):
    """The names that were given out. The list knows whom it meant to give out, and the record whether it happened."""
    rows = manager.records()
    delivered = []
    for name, handle in fleet.data["giving"].items():
        member = (rows.get(handle) or {}).get("compute") or {}
        taken = member.get("fleet_was") or {}
        if member.get("fleet") != fleet.ident and taken.get("list") != fleet.ident:
            delivered.append(name)
    return delivered


def claimed(manager, fleet):
    """{name: handle} of the machines of this list that somebody uses by name.

    Such a machine is no delivery: `given` leaves it out, and a good spare one still fills the order. But the user has
    it, and its name is not free. So where the list has nothing better to give, it counts as given out. Otherwise a
    list without spare machines could never end."""
    from .compute_session import alias_of

    found = {}
    for handle, row in manager.records().items():
        member = row.get("compute") if isinstance(row.get("compute"), dict) else {}
        was = member.get("fleet_was") or {}
        if row.get("state") == "running" and was.get("list") == fleet.ident and was.get("why") == USED:
            found[alias_of(member) or handle] = handle
    return found


# --- before the start -------------------------------------------------------------------------------------------------


def places(manager):
    """(free, all) configurations of this profile, by the records of this PC, or None. One holds one lease."""
    from . import compute_configurations as configurations

    try:
        names = configurations.published(manager)
        return len(configurations.free(manager, names, {})), len(names)
    except Exception:  # noqa: BLE001 - only a forecast: the starts report what is wrong
        return None


def plan(manager, args, say, options=None):
    """How many machines to lease, or a refusal before anything starts."""
    count, most = args.count, args.over
    if not 1 <= count <= MOST:
        raise ValidationError(f"--count takes 1 to {MOST}.")
    most = math.ceil(count * OVER) if most is None else most
    if not count <= most <= 2 * MOST:
        raise ValidationError(f"--over is the number of machines to lease in all: {count} to {2 * MOST}.")
    if options is not None:
        from .compute_up import check_start

        check_start(manager, args)
        check_key(manager, options)
    if (seen := places(manager)) is None:
        say(f"The free configurations could not be counted. Leasing {count_text(most)} to give out the best {count}.")
        return most
    free, known = seen
    text = (
        f"{count_text(count)} {'is' if count == 1 else 'are'} wanted, and {free} of {plural(known, 'configuration')} "
        f"{'is' if free == 1 else 'are'} free, one for each lease."
    )
    if free < count and not args.add_configuration:
        error = BridgeError(
            f"{text} Nothing was started. "
            + (f"Take --count {free}, or let" if free else "Let")
            + " --add-configuration make the missing ones first. Those stay until you delete them.",
            code="compute_slot_held",
        )
        error.free = free
        raise error
    total = max(count, min(most, free))  # Nobody gets a configuration that stays, only for a machine that is spare.
    new = f" {plural(count - free, 'configuration')} will be made first." if free < count else ""
    spare = f"{total - count} more than wanted" if total > count else "and no spare one, so there is no choice"
    say(f"{text}{new} Leasing {total}, {spare}.")
    return total


def count_text(count):
    return plural(count, "machine")


def check_key(manager, options):
    """A guest joins the tailnet of the user, and each start asks for the key. Without one all of them would be refused
    in the same words, so ask once and before anything starts."""
    from .tailnet_worker import TailnetConfig

    if options["plain"] or options["persistent_tailnet"] is False:
        return
    given = options["tailscale_credential_file"] or getattr(manager, "tailscale_credential_file", None)
    try:
        TailnetConfig.from_env(TailnetConfig.credential_path(given)).credentials()
    except BridgeError as exc:
        raise BridgeError(
            "Nothing was started. Add --ephemeral-tailnet, or --plain for machines without a guest: by default a guest "
            "joins your tailnet for good, and no usable Tailscale key was found. If you have one, name its file with "
            "--tailscale-credential-file or DOT_BRIDGE_TS_CREDENTIAL_FILE.",
            code="invalid_input",
        ) from exc


def new_names(manager, prefix, total, reserved=()):
    """PREFIX-1, PREFIX-2 and so on, without the names that a lease of this profile has."""
    from .compute_session import alias_of, lease_name

    rows = manager.records().values()
    taken = {alias_of(row["compute"]) for row in rows if isinstance(row.get("compute"), dict)}
    taken.update(reserved)
    names, number = [], 0
    while len(names) < total:
        number += 1
        if (name := lease_name(f"{prefix}-{number}")) not in taken:
            names.append(name)
    return names


# --- one machine ------------------------------------------------------------------------------------------------------


def bring_up(manager, args, fleet, name, handle, note, stop, *, screen_host=True):
    """One machine through `compute up`. After a fault of the moment, such as a broken upload, it goes on with the same
    machine: `--resume` repeats the steps that did not end, and leases nothing."""
    from .compute_up import start
    from .work_placement import manager_for

    member = copy(args)
    member.screen_host = screen_host
    for key, value in fleet.data["options"].items():
        setattr(member, key, value)
    # Renewals and the group begin when a machine is given out. Most of the others end in some minutes.
    member.keep, member.group = None, "none"
    member.name = member.config_name = member.setup_file = None
    member.more_names, member.progress, member.fleet = [], lambda text: note(name, text), fleet.ident
    member.lease_name, member.resume = (None, handle) if handle else (name, None)
    if handle:
        member.add_configuration = False
    with manager_for(manager.home, member) as target:
        if path := member.tailscale_credential_file:
            target.tailscale_credential_file = path
        report, code = start(target, member, None)
        for pause in PAUSES:
            again = code and report.get("handle") and report.get("error_class") == Outcome.TRANSIENT.value
            if not again or stop.wait(pause):
                break
            note(name, f"again on the same machine after {report.get('reason')}")
            member.lease_name, member.resume = None, report["handle"]
            member.add_configuration = False
            report, code = start(target, member, None)
    return report, code


def finish(manager, fleet, name, handle, script, note):
    """The setup script of the user, if there is one, and then the check. Returns the check."""
    saved = fleet.data.get("setup_requests", {}).get(handle, {})
    if script and (
        fleet.data["setup_done"].get(handle) != 0 or saved.get("digest") != hashlib.sha256(script).hexdigest()
    ):
        from . import compute_job

        note(name, "setup")
        options = {"timeout": fleet.data["setup_timeout"]} if fleet.data.get("setup_timeout") else {}
        done = compute_job.setup(manager, handle, Path(fleet.data["setup"]).name, script, fleet=fleet, **options)
        fleet.record_setup(handle, done.get("exit_code"))
        if done.get("exit_code") != 0:
            why = f"exit {done['exit_code']}" if "exit_code" in done else done.get("detail") or done.get("state")
            fault = f"its setup did not end well: {printable(why)}"
            if "exit_code" in done:
                fault += f". Inspect with dot_bridge compute job log {name} setup"
            return {"name": name, "handle": handle, "ok": False, "setup_failed": True, "faults": [fault]}
    note(name, "check")
    options = {"urls": urls} if (urls := fleet.data.get("probe_urls")) else {}
    return {**look.check(manager, handle, fleet.data["tools"], **options), "name": name}


def hand_over(manager, fleet, handle):
    """Give one machine out: from this write on it is the user's, and the lease timer renews it as the user asked."""
    from .compute_lifecycle import keep_request
    from .compute_fitness import verdict, description
    from .compute_session import alias_of

    keep = fleet.data["options"]["keep"]
    request = None if keep is None else keep_request(None if keep is True else keep)

    def edit(member):
        if member.get("fleet") != fleet.ident:
            raise BridgeError("This machine is not part of the call any more.", code="conflict")
        if fault := verdict(member, time.time()):
            planned = fleet.data.get("unfit", {}).get(alias_of(member), {}).get("causes", {})
            if any(
                cause not in planned or planned[cause]["since"] != value["since"]
                for cause, value in fault["causes"].items()
            ):
                raise BridgeError(
                    description(fault) + ". Check another candidate.", code="lease_unfit", details={"unfit": fault}
                )
        del member["fleet"]
        if request:
            member["keep"] = request

    look.change(manager, handle, edit)


class Kept(BridgeError):
    """A machine that this call does not end."""


# Nobody sets one of these on a machine that is only spare.
IN_USE = {
    "keep": "somebody renews it",
    "shares": "it is shared",
    "assigned_to": "it is assigned",
    "group": "it is in a group",
}


def end_one(manager, fleet, handle, *, request_only=False):
    """End a machine that this call made and never gave out, if it is proven that nothing is on it."""
    from contextlib import nullcontext

    from .compute_writers import activity

    row = manager.record(handle)
    if row is None:
        return
    running = row.get("state") == "running"
    inspection = activity(manager, handle, "inspection") if running else nullcontext()
    with inspection:
        row = manager.record(handle)
        if row is None:
            return
        if not running and row.get("state") == "running":
            raise BridgeError("The host finished starting. Repeat its release to inspect it.", code="conflict")
        member = row.get("compute") or {}
        if member.get("fleet") != fleet.ident:
            raise BridgeError("This machine was given out, so it was not ended.", code="conflict")
        _end_spare(manager, fleet, handle, row, member, request_only=request_only)


def before_first_guest(member):
    from .compute_admission import was_admitted

    return "guest_options" in member and not member.get("uml_identity") and not was_admitted({"compute": member})


def _end_spare(manager, fleet, handle, row, member, *, request_only):
    from .compute_fleet_end import everything, remains, unknown
    from .compute_lifecycle import down, request_retirement

    empty_host = before_first_guest(member)
    if request_only and (row.get("state") != "running" or not empty_host):
        return
    if row.get("state") == "running":
        why = next((text for key, text in IN_USE.items() if member.get(key)), None)
        seen = {"state": "empty"}
        if why is None and not empty_host:
            seen = remains(manager, handle, skip_copy=True)  # With the outputs: nothing copies them here.
            why = "; ".join(everything(seen, jobs="all")) or None
        if why:
            keep_for_user(manager, fleet, handle, why)
            raise Kept(f"it is kept, because something is on it: {why}. dot_bridge compute down ends it", code="kept")
        if doubt := unknown(seen):
            raise Kept(f"it was not ended, because {doubt}", code="unsaved_unknown")

        def edit(member):
            if member.get("fleet") != fleet.ident or any(member.get(key) for key in IN_USE):
                raise BridgeError("Somebody uses this machine now, so it was not ended.", code="conflict")
            if empty_host and not before_first_guest(member):
                raise BridgeError(
                    "The guest appeared during inspection. Repeat the release to inspect its disk.", code="conflict"
                )
            member["fleet_ending"] = True  # From here on nobody can take it (compute_fleet_mark.take).

        look.change(manager, handle, edit)
    try:
        if request_only:
            request_retirement(manager, handle, skip_copy=True)
            return
        report, code = down(manager, handle, lambda text: None, skip_copy=True)
        if code:
            raise BridgeError(report.get("detail") or "The end is not confirmed yet.", code=report["reason"])
    except Exception:
        with suppress(BridgeError, Timeout, OSError):  # Only while it runs. An end that has begun goes on by itself.
            look.change(manager, handle, lambda member: member.pop("fleet_ending", None))
        raise


def recover_rejection(manager, handle, row):
    """Move an orphaned screening rejection into ordinary retirement before the timer probes the host."""
    from .compute_session import alias_of

    member = row["compute"]
    ident = member.get("fleet")
    if not ident or row.get("state") != "running" or not before_first_guest(member):
        return
    name = alias_of(member) or handle
    try:
        fleet = Fleet.read(manager.home, ident)
    except (ValidationError, OSError):
        return  # A missing, closed or unreadable journal never authorizes a release.
    if fleet.data.get("rejecting", {}).get(name) != handle:
        return
    try:
        with fleet.alone():
            fleet = Fleet.read(manager.home, ident)
            if fleet.data.get("rejecting", {}).get(name) == handle:
                end_one(manager, fleet, handle, request_only=True)
    except BridgeError as exc:
        if exc.code != "busy":
            raise


def keep_for_user(manager, fleet, handle, why):
    def edit(member):
        if member.get("fleet") == fleet.ident:
            unmark(member, why[:200])

    look.change(manager, handle, edit)


# --- the whole call ---------------------------------------------------------------------------------------------------


class Call:
    def __init__(self, manager, args, fleet, script, say):
        self.manager, self.args, self.fleet, self.script, self.say = manager, args, fleet, script, say
        self.unfit = dict(fleet.data.get("unfit", {}))
        self.prepared = {}
        self.accounts = {}
        self.steps, self.why, self.speeds, self.checks, self.no_use = {}, {}, {}, {}, []
        self.stop, self.began = threading.Event(), time.monotonic()

    def note(self, name, text):
        self.steps[name] = printable(text)

    def side(self, call, items, at_once, tick=None):
        return look.side_by_side(call, items, at_once, stop=self.stop, tick=tick)

    def speed_of(self, name):
        return (self.speeds.get(name) or {}).get("seconds", math.inf)

    def give_up_starts(self):
        """End what is left of a start that nobody goes on with: `--resume` takes only a machine that runs, and the
        record would hold its name for good. Returns the names that are not free yet."""
        rows = mine(self.manager, self.fleet.ident)
        begun = {name: handle for name, (handle, row) in rows.items() if row.get("state") == "starting"}
        left = {
            name: "another program works on its start" for name, handle in begun.items() if self.manager.busy(handle)
        }
        idle = [name for name in begun if name not in left]
        if idle:
            self.say(f"ending {plural(len(idle), 'start')} that did not finish: {', '.join(idle)}")
        for name, result in self.side(
            lambda name: end_one(self.manager, self.fleet, begun[name]), idle, ENDS_AT_ONCE
        ).items():
            if result is not None:
                left[name] = f"its start did not finish, and it is not free yet: {look.failure(result)['detail']}"
        for name, text in left.items():
            self.why[name] = text
            self.say(f"{name}: {text}")
        return left

    def start_all(self, wanted):
        """Lease what is missing, and go on with a machine whose start did not end."""
        from .compute_admission import was_admitted

        waiting = self.give_up_starts()
        data, there = self.fleet.data, mine(self.manager, self.fleet.ident)
        missing = max(0, math.ceil(wanted * data["total"] / data["count"]) - len(there.keys() - waiting.keys()))
        held = {*there, *data["giving"], *claimed(self.manager, self.fleet)}
        fresh = [name for name in data["names"] if name not in held]
        todo = dict.fromkeys(fresh[:missing])
        for name, (handle, row) in there.items():
            if row.get("state") == "running" and not was_admitted(row):
                todo[name] = handle
        if not todo:
            return
        if None in todo.values():
            check_key(self.manager, data["options"])  # With --continue the key can be gone.
        together = f", {min(STARTS_AT_ONCE, len(todo))} side by side" if len(todo) > 1 else ""
        self.say(f"starting {count_text(len(todo))}{together}")

        def one(name):
            report, code = bring_up(self.manager, self.args, self.fleet, name, todo[name], self.note, self.stop)
            if code:
                raise BridgeError(report.get("detail") or "no detail", code=report.get("reason") or "error")

        def tick(done):
            ready = sum(result is None for result in list(done.values()))
            self.say(
                f"{ready} of {len(todo)} have finished allocation after {(time.monotonic() - self.began) / 60:.0f} min"
            )

        failed = {}
        for name, result in self.side(one, todo, STARTS_AT_ONCE, tick).items():
            if result is not None:
                failed[name] = self.why[name] = "it did not start: " + ": ".join(look.failure(result).values())
        for line in same_words(failed):
            self.say(line)

    def candidates(self):
        """The machines that can be given out, the fastest first, after a measurement of all at the same time."""
        from .compute_admission import was_admitted

        rows = mine(self.manager, self.fleet.ident)
        ready = [
            n
            for n, (_, row) in rows.items()
            if row.get("state") == "running" and (was_admitted(row) or "guest_options" in row["compute"])
        ]
        ready = [name for name in ready if name not in self.why]
        if not ready:
            return []
        self.say(f"measuring {count_text(len(ready))}{' at the same time' * (len(ready) > 1)}, twice each")
        from .compute_repeat import momentary

        failed = self.measure(ready, rows)
        retry = [name for name, exc in failed.items() if momentary(exc)]
        if retry:
            self.say(f"measuring {count_text(len(retry))} again")
            self.stop.wait(AGAIN_S)
            for name in retry:
                del failed[name]
            failed.update(self.measure(retry, rows))
        for name, exc in failed.items():
            self.why[name] = "not measured: " + ": ".join(look.failure(exc).values())
        from .compute_fitness import assess, verdict

        measured = {rows[name][0]: self.speeds[name] for name in ready if self.speeds.get(name)}
        decisions = assess(self.manager, self.manager.records(), measured=measured)
        self.unfit = {
            name: fault
            for name, (handle, row) in rows.items()
            if (fault := decisions.get(handle, verdict(row["compute"], time.time())))
        }
        wanted = [text.casefold() for text in self.fleet.data["cpu"]]
        fits = []
        rejected = []
        for name in ready:
            row = rows[name][1]
            if not was_admitted(row) and "guest_options" in row["compute"]:
                if name in self.unfit:
                    rejected.append(name)
                    continue
                if not self.speeds.get(name):
                    if before_first_guest(row["compute"]):
                        rejected.append(name)
                    continue
            # Without a measurement the last look of the lease timer can have the name, too.
            stored = (rows[name][1]["compute"].get("machine") or {}).get("cpu_model")
            cpu = (self.speeds.get(name) or {}).get("cpu") or look.processor(stored)
            if not wanted or cpu and any(text in cpu.casefold() for text in wanted):
                fits.append(name)
            elif cpu:
                self.why[name] = f"its processor is {cpu}"
                self.no_use.append(name)
                if not was_admitted(row):
                    rejected.append(name)
            else:
                if before_first_guest(row["compute"]):
                    rejected.append(name)
                self.why[name] = "its processor is not known. " + self.why.get(name, "")

        rejecting = {name: rows[name][0] for name in rejected}
        try:
            self.fleet.save(unfit=self.unfit, shared_readiness={}, rejecting=rejecting)
        finally:
            # The lease registry can still accept retirement when writing the separate fleet file failed.
            if rejecting:
                self.end(rejected, expected=rejecting)

        def priority(name):
            measured = (self.speeds.get(name) or {}).get("network") or {}
            return name in self.unfit, not measured.get("asked"), self.speed_of(name)

        return sorted(fits, key=priority)

    def measure(self, names, rows):
        """Exceptions for machines that could not be measured."""
        urls = self.fleet.data.get("probe_urls")
        options = {"urls": urls} if urls else {}
        if download_url := self.fleet.data.get("download_url"):
            options["download_url"] = download_url
        from .compute_admission import was_admitted

        def measure_one(name):
            handle, row = rows[name]
            if "guest_options" in row["compute"] and not was_admitted(row):
                return look.measure(self.manager, handle, host=True, **options)[1]
            return look.measure(self.manager, handle, **options)[1]

        guests = [
            name for name in names if "guest_options" in rows[name][1]["compute"] and not was_admitted(rows[name][1])
        ]
        done = self.side(measure_one, names, len(names))
        if guests:
            from .compute_guest import stage_candidate

            def stage(name):
                handle = rows[name][0]
                prepared = stage_candidate(self.manager, handle, self.fleet.ident)
                if prepared:
                    self.prepared[handle] = prepared

            self.side(stage, guests, STARTS_AT_ONCE)
        # A failed fresh sample must also supersede any older speed when this call builds its comparison.
        self.accounts.update({name: rows[name][1].get("account") for name in names})
        self.speeds.update({name: None if isinstance(speed, Exception) else speed for name, speed in done.items()})
        return {name: result for name, result in done.items() if isinstance(result, Exception)}

    def choose(self, order, wanted):
        """Set up and check the fastest, and take them from `order`. A bad one makes room for the next. Returns the
        good ones."""
        rows, good = mine(self.manager, self.fleet.ident), []
        ranked = list(order)

        def one(name):
            if name not in mine(self.manager, self.fleet.ident):
                raise BridgeError("It ended, or somebody took it.", code="conflict")
            from .compute_admission import was_admitted

            handle, row = rows[name]
            if not was_admitted(row):
                from .compute_guest import staged_inputs

                with staged_inputs(self.prepared.pop(handle, None)):
                    report, code = bring_up(
                        self.manager, self.args, self.fleet, name, handle, self.note, self.stop, screen_host=False
                    )
                if code:
                    raise BridgeError(
                        report.get("detail") or "Guest admission failed.", code=report.get("reason") or "error"
                    )
            return finish(self.manager, self.fleet, name, handle, self.script, self.note)

        while order and len(good) < wanted:
            size = wanted - len(good)
            batch, order[:size] = order[:size], []
            self.say(f"{'setting up and ' if self.script else ''}checking {count_text(len(batch))}")
            for name, result in self.side(one, batch, look.AT_ONCE).items():
                if isinstance(result, Exception):
                    result = {"ok": False, "faults": [": ".join(look.failure(result).values())]}
                self.checks[name] = result
                if result["ok"]:
                    good.append(name)
                else:
                    self.why[name] = "; ".join(result["faults"])
                    if not result.get("only_endpoint_faults"):
                        self.say(f"{name} is not good: {self.why[name]}")
            self.fleet.save()
            if len(batch) > 1 and all(self.checks.get(name, {}).get("setup_failed") for name in batch):
                self.say("The setup failed on each of them, so it is not tried on the others.")
                order.clear()
        if len(good) < wanted and len(self.checks) >= 2:
            common = set.intersection(*(set(r.get("confirmed_endpoints", ())) for r in self.checks.values()))
            if common:
                self.fleet.save(shared_readiness={k: len(self.checks) for k in sorted(common)})
                for name in ranked:
                    check = self.checks.get(name) or {}
                    if check.get("only_endpoint_faults") and common.issuperset(check["confirmed_endpoints"]):
                        check["accepted_shared"] = sorted(common)
                        self.why.pop(name, None)
                        good.append(name)
                        if len(good) == wanted:
                            break
        return sorted(good, key=self.speed_of)

    def give(self, names):
        """Hand out the good machines, then take them into the group of the user."""
        rows, giving = mine(self.manager, self.fleet.ident), self.fleet.data["giving"]
        for name in names:
            if name not in rows:
                self.why[name] = "it ended, or somebody took it, while the others were checked"
        names = [name for name in names if name in rows]
        from .compute_group import asked

        giving.update({name: rows[name][0] for name in names})
        joining = self.fleet.data.setdefault("joining", {})
        group = asked(self.manager.home, self.fleet.data["options"]["group"])
        if group is not None:
            joining.update(dict.fromkeys(names, group))
        self.fleet.save()  # First the intention, then the record of each lease: `given` needs both.
        deferred = []
        for name in names:
            try:
                hand_over(self.manager, self.fleet, rows[name][0])
            except (BridgeError, Timeout, OSError) as exc:
                self.why[name] = "it could not be given out: " + ": ".join(look.failure(exc).values())
                del giving[name]
                joining.pop(name, None)
                if isinstance(exc, BridgeError) and exc.code == "lease_unfit":
                    self.unfit[name] = exc.details["unfit"]
                    deferred.append(name)
        self.fleet.save(unfit=self.unfit)
        self.join()
        return deferred

    def join(self):
        from .compute_group import arrive

        joining = self.fleet.data.get("joining", {})
        for name, group in list(joining.items()):
            handle = self.fleet.data["giving"][name]
            row = self.manager.record(handle)
            member = (row or {}).get("compute") or {}
            if member.get("fleet") == self.fleet.ident:
                continue  # Handover did not commit.
            if row and row.get("state") == "running" and not member.get("fleet_was") and not member.get("group"):
                try:
                    result = {}
                    arrive(self.manager, handle, group, lambda text: None, result)
                    if "group" in result and result["group"] is None:
                        self.why[name] = result["advice"][-1]
                        continue
                except (BridgeError, Timeout, OSError) as exc:
                    self.why[name] = f"not yet in the group {group}: {look.failure(exc)['detail']}"
                    continue
            del joining[name]
            self.fleet.save()

    def end(self, names, *, expected=None):
        """Returns the names whose end failed. A machine that is kept because of what is on it is none of them."""
        rows = mine(self.manager, self.fleet.ident)
        names = [name for name in names if name in rows and (expected is None or rows[name][0] == expected[name])]
        if not names:
            return []
        was = "was" if len(names) == 1 else "were"
        self.say(f"ending {count_text(len(names))} that {was} not given out, after a look at each")
        done = self.side(lambda name: end_one(self.manager, self.fleet, rows[name][0]), names, ENDS_AT_ONCE)
        for name, result in done.items():
            self.steps[name] = "end"
            if isinstance(result, Kept):
                self.why[name] = str(result)
            elif result is not None:
                self.why[name] = f"its end is not confirmed yet: {look.failure(result)['detail']}"
            if result is not None:
                self.say(f"{name}: {self.why[name]}")
        return [name for name, result in done.items() if result is not None and not isinstance(result, Kept)]

    def run(self):
        data = self.fleet.data

        def missing():
            return data["count"] - len(given(self.manager, self.fleet))

        def filled():
            return missing() <= len(claimed(self.manager, self.fleet))

        if rejecting := data.get("rejecting"):
            if self.end(rejecting, expected=rejecting):
                return self.report(), 1
            self.fleet.save(rejecting={})
        self.join()  # A previous process may have stopped just after handover.
        if missing() > 0:
            if not filled():
                self.start_all(missing() - len(claimed(self.manager, self.fleet)))
            order = self.candidates()
            deferred = []
            while order and (wanted := missing()) > 0:
                deferred.extend(self.give(self.choose(order, wanted)))
            # All alternatives were tried. Recheck only candidates refused for a newly observed fitness fault.
            available = mine(self.manager, self.fleet.ident) if deferred else {}
            fallback = [name for name in deferred if name in available]
            for name in fallback:
                self.why.pop(name, None)
            while fallback and (wanted := missing()) > 0:
                self.give(self.choose(fallback, wanted))
        enough = filled()
        # A machine that failed its check can be good in a minute, so it stays while some are missing. One with another
        # processor never fits.
        failed = self.end(list(mine(self.manager, self.fleet.ident)) if enough else self.no_use)
        left = mine(self.manager, self.fleet.ident)
        pending = bool(data.get("joining"))
        self.fleet.save(state="done" if enough and not left and not pending else "open")
        # The lease timer completes an end that has begun. A spare machine that still runs costs until somebody goes on.
        costs = any(name in left and left[name][1].get("state") == "running" for name in failed)
        return self.report(), int(not enough or pending or costs)

    # --- what is true now

    def state_of(self, name, row, out):
        from .compute_admission import was_admitted

        if name in out:
            return "given out" if row else "given out, ended since"
        if row is None:
            return "ended" if name in self.steps or name in self.why else "not leased"
        if row["compute"].get("fleet") != self.fleet.ident:
            return "kept"
        if row.get("state") not in ("starting", "running"):
            return "ending"
        return "ready, not given out" if was_admitted(row) else "starting"

    def not_done(self, name, handle, used):
        """What the list would still have done with a machine before it gave it out."""
        setup = self.fleet.data["setup"]
        if name not in used or not setup or self.fleet.data["setup_done"].get(handle) == 0:
            return ""
        from .compute_admission import prefix

        argv = [*prefix(self.manager), "up", "--resume", name, "--setup", setup]
        if limit := self.fleet.data.get("setup_timeout"):
            argv += ["--setup-timeout", limit]
        return f". Its setup is not confirmed. To run it or see its end, run {command_text(argv)}"

    def report(self):
        """The list, from the records of the leases."""
        from .compute_admission import prefix
        from .compute_lifecycle import lifetime_text, utc
        from .compute_session import alias_of

        data, records = self.fleet.data, self.manager.records(errors={})
        rows, out = mine(self.manager, self.fleet.ident), given(self.manager, self.fleet)
        kept = {}  # By a user who named it, or because of what is on it.
        for handle, row in records.items():
            was = (row.get("compute") or {}).get("fleet_was") if isinstance(row.get("compute"), dict) else None
            if isinstance(was, dict) and was.get("list") == self.fleet.ident:
                kept[alias_of(row["compute"]) or handle] = handle, was.get("why")
        used = claimed(self.manager, self.fleet)
        short = max(0, data["count"] - len(out))
        machines = []
        for name in data["names"]:
            handle = data["giving"].get(name) if name in out else (rows.get(name) or kept.get(name) or (None,))[0]
            row = records.get(handle)
            if name in kept and name not in rows and name not in out:
                self.why.setdefault(name, f"it is kept: {kept[name][1]}{self.not_done(name, handle, used)}")
            one = {"name": name, "handle": handle, "state": self.state_of(name, row, out)}
            if row and (speed := row["compute"].get("speed")):
                self.speeds.setdefault(name, speed)
                self.accounts.setdefault(name, row.get("account"))
            if row and one["state"] != "ending" and isinstance(grant := row["compute"].get("grant"), (int, float)):
                one["expires_at"], one["lifetime"] = utc(grant), lifetime_text(row, grant, time.time())
            if name in self.unfit:
                from .compute_fitness import description

                one["unfit"] = self.unfit[name]
                decision = "Given out after all fit candidates were tried" if name in out else "Left out"
                one["detail"] = f"{decision}. {description(self.unfit[name])}."
            if name in self.why:
                one["detail"] = " ".join(filter(None, (one.get("detail"), self.why[name])))
            elif one["state"] == "starting" and self.steps.get(name):
                one["detail"] = f"last step: {self.steps[name]}"
            if name in self.checks:
                one["check"] = {k: v for k, v in self.checks[name].items() if k not in ("name", "handle")}
            machines.append(one)
        ratio = look.compare(self.speeds)
        for one in machines:
            if speed := self.speeds.get(one["name"]):
                one["speed"] = {**speed, "ratio": ratio[one["name"]], "slow": look.is_slow(ratio[one["name"]])}
        report = {
            "schema": "compute-fleet/1",
            "id": self.fleet.ident,
            "wanted": data["count"],
            "given_out": out,
            "shared_readiness": data.get("shared_readiness", {}),
            "shared_endpoints": look.network.shared_endpoints(
                self.speeds, data.get("probe_urls"), accounts=self.accounts
            ),
            "not_given_out": sorted(rows),
            "kept": sorted(name for name in kept if name not in out),
            "used_by_name": sorted(used),
            "seconds": round(time.monotonic() - self.began),
            "ttl": data["options"]["ttl"],
            "machines": machines,
        }
        up = [*prefix(self.manager), "up"]
        if rows or short > len(used) or data.get("joining"):
            report["continue_argv"] = [*up, "--continue", self.fleet.ident]
        if rows:
            report["cancel_argv"] = [*up, "--cancel", self.fleet.ident]
        return report


def command_text(argv):
    from .owned_compute import _display_command

    return _display_command(argv)["action"]


def same_words(texts):
    """One line for all names with the same text: a wrong setting of the user fails for every machine."""
    names = {}
    for name, text in texts.items():
        names.setdefault(text, []).append(name)
    return [f"{', '.join(who)}: {text}" for text, who in names.items()]


ORDER = (
    "given out",
    "given out, ended since",
    "kept",
    "ready, not given out",
    "starting",
    "ending",
    "ended",
    "not leased",
)


def table(report):
    rows, notes = [("NAME", "STATE", *look.SPEED_COLUMNS, "CHECK")], {}
    machines = sorted(
        report["machines"], key=lambda m: (ORDER.index(m["state"]), (m.get("speed") or {}).get("seconds", math.inf))
    )
    for one in machines:
        speed, check = one.get("speed"), one.get("check")
        verdict = (
            "-"
            if check is None
            else "good"
            if check["ok"]
            else "shared outage"
            if check.get("accepted_shared")
            else "NOT GOOD"
        )
        rows.append((one["name"], one["state"], *look.speed_cells(speed, speed and speed["ratio"]), verdict))
        details = [one["detail"]] if one.get("detail") else []
        if speed and (net := speed.get("network")):
            details.append(look.network_text(net))
        if details:
            notes[one["name"]] = printable(" ".join(details))
    out, minutes = report["given_out"], report["seconds"] / 60
    measured = [look.SPEED_NOTE] if any(one.get("speed") for one in machines) else []
    lines = [*look.aligned(rows), *measured, *same_words(notes)]
    shared = report.get("shared_readiness") or {}
    for key, number in shared.items():
        address = look.WEB[key].split("/")[2] if key in look.WEB else "--probe-url " + key.removeprefix("probe_")
        lines.append(
            f"{address} failed readiness on all {number} checked machines. The fleet waived that endpoint check."
        )
    for incident in report.get("shared_endpoints", []):
        n = incident.get("probe")
        if f"probe_{n}" not in shared and not (n and n <= len(look.WEB) and list(look.WEB)[n - 1] in shared):
            lines.append(look.network.shared_text(incident))
    was = "was" if report["wanted"] == 1 else "were"
    lines.append(f"{len(out)} of {count_text(report['wanted'])} {was} given out, after {minutes:.1f} min.")
    if (used := report["used_by_name"]) and len(out) < report["wanted"]:
        what = "counts" if len(used) == 1 else "count"
        lines.append(
            f"{', '.join(used)} {what} as given out, because somebody used {'it' if len(used) == 1 else 'them'} by "
            "name. The --keep and --group of this list do not apply there."
        )
    if ends := sorted((one["expires_at"], one["lifetime"]) for one in machines if "expires_at" in one):
        # A user takes --ttl for the end. It is how long the timer renews, and the first grant is often longer.
        lines.append(
            f"{'Its end' if len(ends) == 1 else 'The first end'}: {ends[0][1]}. The service ends a machine, and --ttl "
            f"{report['ttl']} only says how long it is renewed. dot_bridge compute down NAME ends one earlier."
        )
    if slow := [m["name"] for m in machines if m["name"] in out and (m.get("speed") or {}).get("slow")]:
        lines.append(f"Slow, and no faster one was left: {', '.join(slow)}.")
    if kept := report["kept"]:
        what = "is an ordinary lease now and was" if len(kept) == 1 else "are ordinary leases now and were"
        lines.append(
            f"{count_text(len(kept))} {what} not ended: {', '.join(kept)}. "
            f"dot_bridge compute down {' '.join(kept)} shows what is on them and asks."
        )
    if left := report["not_given_out"]:
        what = "is there and was" if len(left) == 1 else "are there and were"
        lines.append(f"{plural(len(left), 'more lease')} of this call {what} not given out: {', '.join(left)}.")
    if argv := report.get("continue_argv"):
        lines.append(f"Go on:    {command_text(argv)}")
    if argv := report.get("cancel_argv"):
        lines.append(f"Clean up: {command_text(argv)}")
    return "\n".join(lines)


def interrupted(call, as_json):
    """Ctrl-C: the list as it is now, and the end of this program. The threads of the starts wait for the service and
    would keep it alive for minutes. Whatever they had begun is in the records, and the lease timer goes on with it."""
    from .compute_maintenance import ensure_for_leases

    call.stop.set()
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    detail = None
    try:
        call.fleet.save()
    except OSError as exc:
        detail = f"The last fleet update was not saved ({exc.strerror}). Check the fleet journal before continuing."
    ensure_for_leases(call.manager)
    report = {**call.report(), "state": "interrupted"}
    if detail:
        report["detail"] = detail
        print(detail, file=sys.stderr)
    print(f"\ndot_bridge compute up: stopped. This is what there is now.\n{table(report)}", file=sys.stderr, flush=True)
    if as_json:
        out = sys.__stdout__  # The command line holds back what goes to stdout until its clients are closed.
        out.write(json.dumps(report, indent=2) + "\n")
        out.flush()
    LEAVE(130)
    return report, 130


def cancel(manager, fleet, args, say):
    """`--cancel ID`: end what was never given out and has nothing on it."""
    from .compute_autostart import settle_quietly

    call = Call(manager, args, fleet, None, say)
    held = mine(manager, fleet.ident)
    # Remove unfinished handovers before ending their leases. Their absence after an end cannot prove delivery.
    giving = {name: handle for name, handle in fleet.data["giving"].items() if name not in held}
    if giving != fleet.data["giving"] or fleet.data.get("joining"):
        fleet.save(giving=giving, joining={})
    call.end(list(held))
    left, code = mine(manager, fleet.ident), int(bool(call.why))
    try:
        fleet.save(state="open" if left else "cancelled")
    except OSError as exc:
        from .compute_admission import prefix

        report = call.report()
        report.pop("continue_argv", None)
        report.update(
            detail=f"The cancellation was not saved ({exc.strerror}). Repeat the cancellation.",
            cancel_argv=[*prefix(manager), "up", "--cancel", fleet.ident],
        )
        say(report["detail"])
        return report, 1
    settle_quietly(manager.home)
    report = call.report()
    report.pop("continue_argv", None)
    return report, code


def command(manager, args):
    """`compute up PREFIX --count N`, `--continue ID` and `--cancel ID`."""
    from .compute_job import setup_script

    lock, told, args = threading.Lock(), set(), copy(args)

    def say(text):
        with lock:
            print(f"dot_bridge compute up: {text}", file=sys.stderr, flush=True)

    def announce(text):  # What each start would tell, for example about the lease timer: once.
        if text not in told:
            told.add(text)
            say(text)

    args.announce = announce
    if args.cancel_fleet:
        fleet = Fleet.read(manager.home, args.cancel_fleet)
        with fleet.alone():
            fleet = Fleet.read(manager.home, args.cancel_fleet)  # As it is now that nobody else works on it.
            report, code = cancel(manager, fleet, args, say)
        return (report if args.as_json else table(report)), code
    if args.continue_fleet:
        fleet = Fleet.read(manager.home, args.continue_fleet)
    else:
        try:
            fleet = begin(manager, args, say)
        except BridgeError as exc:
            if (free := getattr(exc, "free", None)) is None:
                raise
            report = {"schema": "compute-fleet/1", "state": "refused", "reason": exc.code, "detail": str(exc)}
            from .compute_capacity import explain

            explain(manager, report)
            return {**report, "wanted": args.count, "free": free, "given_out": [], "machines": []}, 1
    with fleet.alone():
        # Even a new list was published before this lock. A recovery command may already have finished it.
        fleet = Fleet.read(manager.home, fleet.ident)
        script = setup_script(Path(fleet.data["setup"])) if fleet.data["setup"] else None
        if script:
            fleet.migrate_setup(manager, script)
        call = Call(manager, args, fleet, script, say)
        try:
            report, code = call.run()
        except KeyboardInterrupt:
            return interrupted(call, args.as_json)
        except Exception as exc:  # noqa: BLE001 - whatever it was, the machines are there and the user needs the list
            say(f"This call broke off: {': '.join(look.failure(exc).values())}")
            report, code = {**call.report(), "state": "failed", **look.failure(exc)}, 1
    return (report if args.as_json else table(report)), code


def begin(manager, args, say):
    """Check all that the user gave, before anything is leased, and write the list."""
    from .compute_group import asked
    from .compute_job import setup_script
    from .compute_lifecycle import keep_request

    if args.resume or args.name or args.config_name or args.more_names:
        raise ValidationError(
            "--count takes one NAME, the beginning of all names, and neither --resume, --name nor "
            "--compute-configuration."
        )
    prefix = (args.lease_name or "box").removesuffix(".dbr")
    if args.setup_file:
        setup_script(args.setup_file)
    if args.keep is not None:
        keep_request(None if args.keep is True else args.keep)
    asked(manager.home, args.group)
    tools, _ = look.tool_names(args.tools), new_names(manager, prefix, 1)
    options = {name: getattr(args, name, None) for name in OPTIONS}
    if path := options["tailscale_credential_file"]:
        options["tailscale_credential_file"] = str(Path(path).expanduser().resolve())
    urls = look.network.targets(args.probe_url) if args.probe_url else None
    download_url = look.compute_download.target(getattr(args, "download_url", None))
    total = plan(manager, args, say, options)
    fleet = Fleet.new(
        manager.home,
        prefix,
        {
            "state": "open",
            "began": time.time(),
            "count": args.count,
            "total": total,
            "names": [],
            "cpu": args.cpu or [],
            "probe_urls": urls,
            "download_url": download_url if getattr(args, "download_url", None) else None,
            "tools": tools,
            "setup": str(args.setup_file.expanduser().resolve()) if args.setup_file else None,
            "setup_timeout": getattr(args, "setup_timeout", None),
            "setup_done": {},
            "setup_requests": {},
            "giving": {},
            "options": options,
        },
    )
    # Reserve the names before the first lease exists. A second planner can otherwise see the same free names.
    with FileLock(str(folder(manager.home) / "names.lock")):
        reserved = set()
        for path in folder(manager.home).glob("*.json"):
            with suppress(OSError, ValueError):
                other = json.loads(path.read_bytes())
                if isinstance(other, dict) and other.get("state") == "open" and isinstance(other.get("names"), list):
                    reserved.update(name for name in other["names"] if isinstance(name, str))
        fleet.data["names"] = new_names(manager, prefix, total, reserved)
        fleet.save()
    say(f"the list of this call is {fleet.ident}")
    return fleet
