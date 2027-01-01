# SPDX-License-Identifier: 0BSD
"""`compute share`: hand a machine to another agent, tool or person as an ordinary SSH machine, and take it back.

The receiver gets a key of its own, an ssh_config block and an end (share_folder). The key opens one door on one machine
(share_door): an SSH server for one connection at a time, beside the server of the lease, whose own key nobody else
gets. There are two ways to it.

- On this PC the receiver's ssh starts `compute proxy --share WHO NAME`. That carries its bytes through a login of the
  owner, over any way that `compute ssh` has. The owner's record on this PC decides about each connection and is looked
  at while it runs, so the end does not depend on the machine.
- From another PC the receiver comes over the tailnet, straight to the guest. Then the machine alone enforces the end.

The record is the truth, and every change of it gets a new revision. The machine is brought in line with the whole list
(`sync`), at once and again at each look of the lease timer until it has confirmed."""

import json
import re
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

from . import ssh_family
from .compute_exchange import host_command
from . import share_folder
from .compute_draft import check_row, local, require, service_time, state
from .compute_errors import NO_ACTIVE_RECORD, ConfirmedRefusal, stderr_detail
from .compute_lifecycle import _refused, projection, result, utc
from .compute_machine import OBSERVE_S, number, span
from .errors import BridgeError

DEFAULT_FOR = "24h"
LONGEST_S = 30 * 86_400
RECEIVER = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
PORTS = range(20_000, 30_000)
WATCH_S = 2  # How soon a running connection of a receiver ends after the owner's word.
UNREAD_S = 15  # So long it goes on while nobody can read what the owner says.
OVER = "lease_share_ended"
PROGRAM = Path(__file__).with_name("share_door.py")
SERVE = 'exec /usr/bin/python3 -IB "$HOME/.local/state/dot-bridge-shares/door.py" serve "$1"'
PC, TAILNET = "this PC", "tailnet"
AHEAD = 10**6  # As in share_door, which runs on Linux only.
PLAIN = "This lease has no guest, so the receiver has everything on it, also what you left there."
GUEST = "The receiver has the whole guest, with sudo, and nothing around it."
UNASKED = "The guest was not asked yet whether it is kept away from its container. compute up --resume does that."
NODE = "It is in your tailnet: the receiver can use its node, so your tailnet policy must give its tag no access."


def shares(member):
    found = member.get("shares")
    return found if isinstance(found, dict) else {}


def is_open(entry, now=None):
    return not entry.get("ended") and entry["until"] > (service_time() if now is None else now)


def views(member):
    """What the owner sees, without keys, addresses and folders. A share that is over and confirmed is gone."""
    now, out = service_time(), []
    for to, entry in sorted(shares(member).items()):
        if entry.get("cleared"):
            continue
        seen = entry.get("seen") or {}
        ready = "open" if entry.get("host_key") and not entry.get("failed") else "not ready"
        out.append(
            {
                "to": to,
                "name": entry["as"],
                "way": entry["way"],
                "state": ready if is_open(entry, now) else "ending",
                "until": utc(entry["until"]),
                "sessions": seen.get("sessions", 0),
                "logins": seen.get("logins", 0),
                "last_login_at": utc(seen["last_login"]) if seen.get("last_login") else None,
            }
        )
    return out


def line(view):
    """`shared with bob until 2026-12-26T16:00:00Z, 2 sessions now, last login 5m ago`."""
    if view["state"] == "new disk":
        return f"The share with {view['to']} does not work any more. {view['detail']}"
    if view["state"] == "ending":
        return f"The share with {view['to']} is over. The machine has not confirmed that yet."
    if view["state"] == "not ready":
        return (
            f"Shared with {view['to']} until {view['until']}, but its door is not open. The lease timer tries it again."
        )
    from .compute_lifecycle import timestamp

    last = view["last_login_at"]
    used = f"last login {span(service_time() - timestamp(last))} ago" if last else "no login yet"
    now = f"{view['sessions']} {'session' if view['sessions'] == 1 else 'sessions'} now, " if view["sessions"] else ""
    return f"Shared with {view['to']} until {view['until']}: {now}{used}."


def apart(member):
    """A receiver is the same user on the machine and could read the key that opens the others of its group."""
    if group := member.get("group"):
        raise ConfirmedRefusal(
            f"It is in the group {group['name']}, and a receiver could log in to the other leases there. Take it out "
            "first: dot_bridge compute group NAME --leave.",
            code="lease_share_in_group",
        )


def change(manager, worker, edit, check=None):
    """One change of the stored list under the state lock, with a new revision. Returns the stored record."""
    with state(manager, worker):
        row = manager.record(worker)
        if row is None:
            raise BridgeError("No active compute lease.", code=NO_ACTIVE_RECORD)
        local(manager, worker, row)
        member = row["compute"]
        if check:
            check(member)
        member["shares"] = json.loads(json.dumps(shares(member)))
        changed, revision = edit(member["shares"]), member.get("shares_revision", 0)
        if changed is not False:
            member["shares_revision"] = max(revision, changed if type(changed) is int else 0) + 1
        manager._store(worker, row)
        return row


# --- the machine --------------------------------------------------------------------------------------------


def on_machine(manager, row, argv, timeout=90, *, given="", what="its shares"):
    """Run a program as the user of the machine, inside the guest for a guest. `given` is Python that gives it a stdin
    (compute_group)."""
    options = {"output_bytes_cap": 65_536, "timeout_ms": timeout * 1000}
    if "guest_options" in row["compute"]:
        from .compute_guest import direct

        reply = direct(manager, row, argv, given=given, **options)
    else:
        if given:
            argv = [*argv[:-1], given + argv[-1]]
        reply = host_command(manager, row, argv, cwd="/tmp", **options)
    if reply.get("exit_code") is None:
        raise BridgeError("The lease is busy and did not answer in time.", code="cloud_env_busy")
    if reply["exit_code"] != 0:
        why = stderr_detail(reply.get("stderr"), child=True)
        raise BridgeError(
            f"The lease could not bring {what} in line. " + (why or "It needs python3 and an OpenSSH server."),
            code="environment_unverified",
            details={"reason": "check_unfinished"},
        )
    return reply["stdout"]


def checked(said):
    """What a machine says about a door. Its receiver can have changed the program there, so nothing is believed."""
    from .compute_keys import fingerprint

    key, last = " ".join(str(said["host_key"]).split()), said["last_login"]
    fingerprint(key)
    seen = {name: max(0, min(int(said[name]), 10**9)) for name in ("sessions", "logins")}
    # int() refuses NaN and infinity. A time that cannot be shown would break every report of the lease, and its end.
    return key, {**seen, "last_login": max(0, min(int(last), int(service_time()))) if last else None}


class Outdated(Exception):
    """The owner changed the list while the machine answered to the one of before."""


def sync(manager, worker):
    """Bring the doors of the machine in line with the record, and store what the machine says about them."""
    for _ in range(3):
        row = manager.record(worker)
        require(row and row.get("state") == "running", "Compute lease is unavailable.")
        member = row["compute"]
        now, revision = service_time(), member.get("shares_revision", 0)
        wanted = {
            entry["id"]: {"key": entry["key"], "until": entry["until"], "port": entry.get("port")}
            for entry in shares(member).values()
            if is_open(entry, now)
        }
        argv = ["/usr/bin/python3", "-IB", "-c", PROGRAM.read_text(encoding="utf8"), "apply"]
        ending = [
            entry["id"] for entry in shares(member).values() if entry["id"] not in wanted and not entry.get("cleared")
        ]
        spec = {"revision": revision, "shares": wanted, "ending": ending}
        answer = json.loads(on_machine(manager, row, [*argv, json.dumps(spec)]))
        if answer.get("older"):
            # Somebody changed the list meanwhile, or this PC has an old copy of its record. Its next list is newer. A
            # number without an end would keep every later change out of the record, also the one that ends a share.
            older = number(answer["older"])
            require(older - revision <= AHEAD, "The lease gave no usable answer about its shares.")
            change(manager, worker, lambda found, seen=older: seen)
            continue

        said, failed = {}, dict(answer["failed"])
        for ident in wanted.keys() & answer["shares"].keys():
            try:
                said[ident] = checked(answer["shares"][ident])
            except Exception:  # noqa: BLE001 - one door that lies holds back no other
                failed[ident] = "The lease gave no usable answer about it."

        def store(found, failed=failed, wanted=wanted, said=said, at=now):
            for entry in found.values():
                if entry["id"] in said:
                    key, seen = said[entry["id"]]
                    entry.update(host_key=key, seen={**seen, "at": at}, failed=None)
                elif entry["id"] in failed:
                    entry["failed"] = stderr_detail(str(failed[entry["id"]]))[:200]
                elif entry["id"] not in wanted and not is_open(entry):
                    entry.update(ended=entry.get("ended") or entry["until"], cleared=True)
            return False  # The list that the machine has did not change.

        def same(member, revision=revision):
            """The answer says nothing about a door that was opened or taken back since. Its end was never sent."""
            if member.get("shares_revision", 0) != revision:
                raise Outdated

        with suppress(Outdated):
            return change(manager, worker, store, same)
    raise BridgeError("The shares changed while they were stored. Try again.", code="lease_busy")


def due(member, now):
    """The machine still has a door that is over, or a restart ended a listener, or nobody has looked for a while."""
    started = (member.get("restarted") or {}).get("at", 0)
    return any(
        not entry.get("cleared")
        and (
            not is_open(entry, now)
            or not 0 <= now - (at := (entry.get("seen") or {}).get("at", 0)) < OBSERVE_S
            or (entry.get("port") and at < started)
        )
        for entry in shares(member).values()
    )


def tend(manager, worker, row):
    """Part of a timer visit whose lease was proven. It never fails the visit, and the next one tries it again."""
    from .compute_admission import FAILURES
    from .compute_maintenance import time_for_repair

    if row["compute"].get("guest_stopped") or not due(row["compute"], service_time()) or not time_for_repair():
        return
    with suppress(*FAILURES):
        sync(manager, worker)


# --- the owner's commands -----------------------------------------------------------------------------------


def described(out):
    seen = out.get("machine") or {}
    if not seen:
        return "Linux."
    memory, disk = round(seen["memory_bytes"] / 2**30), round(seen["disk_bytes"] / 10**9)
    return f"Linux, {seen['cpus']} processors, {memory} GB memory, {disk} GB disk."


def way_to(manager, row, worker, to, entry, folder, key):
    """The lines of the ssh_config that lead to the door, and how the files are named there."""
    if entry["way"] == TAILNET:
        from .compute_guest_tailnet import ssh_target

        # This folder goes to another PC, so its files are named as seen from inside it.
        own = share_folder.key_name(entry["id"]) if key is None else None
        return [f"HostName {ssh_target(manager, row['compute'])}", f"Port {entry['port']}"], own, "known_hosts"
    from .compute_session import alias_of, command_text, installed_argv

    host = alias_of(row["compute"]) or worker
    argv = [*installed_argv(manager.home), "compute", "proxy", "--share", to, host]
    ours = (folder / share_folder.key_name(entry["id"])).resolve().as_posix()
    own = ours if key is None else share_folder.key_beside(key)
    known = (folder / "known_hosts").resolve().as_posix()
    return ["ProxyCommand " + command_text(argv).replace("%", "%%")], own, known


def in_tailnet(member):
    """Can programs in this lease reach the tailnet, over the guest's own node or over the one beside the container?"""
    guest = "guest_options" in member and (member.get("guest_node") or {}).get("node_sha")
    return bool(guest or (member.get("direct_tailnet") or {}).get("state") == "on")


def share(manager, lease, to, *, duration=None, key=None, folder=None, name=None, tailnet=False):
    """Hand one machine to `to`, or move the end of a share that exists. Returns the report and the exit code."""
    from .compute_admission import prove, seconds
    from .compute_session import alias_of, resolve_handle, valid_alias

    out, worker, new, stored = result(manager.home), None, False, False
    ident, before = secrets.token_hex(8), {}
    try:
        if not RECEIVER.fullmatch(to or ""):
            raise BridgeError(
                "Name the receiver with 1 to 40 lowercase letters, digits and hyphens, for example --to bob.",
                code="invalid_input",
            )
        length = seconds(duration or DEFAULT_FOR)
        if length > LONGEST_S:
            raise BridgeError("A share lasts at most 30 days. Share it again to move its end.", code="invalid_input")
        if name is not None and not valid_alias(name):
            raise BridgeError(
                "Use 1 to 63 lowercase letters, digits and hyphens for --as, with a letter first.", code="invalid_input"
            )
        folder = Path(folder).expanduser().absolute() if folder else share_folder.default(to)
        share_folder.usable(folder)
        given = share_folder.given_key(key) if key else None
        worker = resolve_handle(manager, lease)
        out["handle"] = worker
        row = manager.record(worker)
        if row is None:
            raise BridgeError("No active compute lease.", code=NO_ACTIVE_RECORD)
        check_row(manager, worker, row)
        member = row["compute"]
        apart(member)
        guest = "guest_options" in member
        if tailnet and not (guest and (member.get("guest_node") or {}).get("node_sha")):
            raise ConfirmedRefusal(
                "Only a guest that has joined your tailnet can be reached from another PC without your sign-in. Share "
                "it for this PC without --tailnet, or start a guest with --persistent-tailnet.",
                code="lease_share_no_tailnet",
            )
        prove(manager, worker, row)
        mark, before = share_folder.owner_mark(manager.home), shares(member).get(to) or {}
        moves = before and is_open(before) and given is None and before["folder"] == str(folder)
        with share_folder.opened(folder):
            if moves and (folder / share_folder.key_name(before["id"])).exists():
                ident = before["id"]  # Only its end moves, so the receiver goes on with the same key.
            public = given or share_folder.own_key(folder, ident)
            name = share_folder.free_name(folder, name or before.get("as") or alias_of(member), mark)
        require(public != own_client_key(manager, worker), "This is the key of the lease itself. Use another one.")
        until = service_time() + length

        def store(found):
            taken = {entry.get("port") for entry in found.values()}
            old = found.get(to) or {}
            keep = is_open(old) if old else False
            port = old.get("port") if keep else None
            if tailnet and not port:
                port = next(p for p in iter(lambda: secrets.choice(PORTS), None) if p not in taken)
            # Another key is another share: the door of the old one is closed with all its connections.
            same = old if keep and old["key"] == public else {"id": ident}
            # Somebody took it back meanwhile. Its key must not open it again.
            require(keep or ident != old.get("id"), "The share changed meanwhile. Run the command again.")
            found[to] = {
                **same,
                "as": name,
                "key": public,
                "way": TAILNET if tailnet else PC,
                "port": port if tailnet else None,
                "since": old.get("since") if keep else service_time(),
                "until": until,
                "folder": str(folder),
                "ended": None,
            }

        new = not (before and is_open(before))
        change(manager, worker, store, apart)
        stored = True
        row = sync(manager, worker)
        entry = row["compute"]["shares"][to]
        if entry.get("failed") or not entry.get("host_key"):
            raise BridgeError(
                f"The lease did not open its door: {entry.get('failed') or 'no answer'}.",
                code="environment_unverified",
            )
        out = projection(manager.home, worker, row)
        told = f"{described(out)} Yours until {share_folder.day(until)}."
        where, own, known = way_to(manager, row, worker, to, entry, folder, key)
        text = share_folder.block(name, mark, told, key=own, where=where, known=known)
        with share_folder.opened(folder):
            share_folder.put(folder, name, mark, text, entry["host_key"])
        new = False
        if before and (before["folder"], before["as"]) != (str(folder), name):
            share_folder.drop(Path(before["folder"]), before["as"], mark, before.get("host_key"))
        wall = (member.get("checks") or {}).get("guest_wall") or {}
        notes = [
            f"{to} has {name} until {share_folder.day(until)}, or until the machine ends if that is earlier.",
            GUEST if guest else PLAIN,
            *([wall["detail"]] if guest and wall.get("ok") is False and wall.get("detail") else []),
            *([UNASKED] if guest and not wall else []),
            *([NODE] if in_tailnet(member) else []),
            f"Give the folder {folder} to {to}."
            + (" It works from every PC that the rules of your tailnet let through." if tailnet else ""),
        ]
        out.update(
            reason="lease_shared",
            detail=" ".join(notes),
            share={
                **next(view for view in views(row["compute"]) if view["to"] == to),
                "folder": str(folder),
                "command": f'ssh -F "{(folder / "ssh_config").as_posix()}" {name}',
            },
        )
        return out, 0
    except Exception as exc:
        if new:  # Half a share is none: nobody has its folder.
            take_back(manager, worker, to)
        if isinstance(folder, Path) and (new or not stored) and ident != before.get("id"):
            share_folder.forget_key(folder, ident)
        out = _refused(out, exc)
        if stored and not new:
            out["detail"] += " The new end is stored. The lease timer tells the lease when it answers."
        return out, 1


def own_client_key(manager, worker):
    from . import compute_keys

    return " ".join(compute_keys.identity(manager.home, worker).split()[:2])


def take_back(manager, lease, to=None):
    """End the share with `to`, or all of a machine. From the first step on no new connection comes through this PC."""
    from .compute_session import resolve_handle

    out = result(manager.home)
    try:
        worker = resolve_handle(manager, lease)
        out["handle"] = worker
        ended = {}

        def store(found):
            for who, entry in found.items():
                if to in (None, who) and not entry.get("cleared"):
                    entry["ended"] = entry.get("ended") or service_time()
                    ended[who] = dict(entry)
            return bool(ended)

        row = change(manager, worker, store)
        out = projection(manager.home, worker, row)
        if not ended:
            out.update(reason="lease_not_shared", detail=f"It is not shared{f' with {to}' if to else ''}.")
            return out, 0
        mark, names = share_folder.owner_mark(manager.home), ", ".join(sorted(ended))
        for entry in ended.values():
            with suppress(BridgeError, OSError):
                share_folder.drop(Path(entry["folder"]), entry["as"], mark, entry.get("host_key"), ended=True)
        try:
            row = sync(manager, worker)
            held = [found for who, found in shares(row["compute"]).items() if who in ended and not found.get("cleared")]
            require(not held, "It could not close the door. " + str(held and held[0].get("failed") or ""))
        except Exception as exc:  # noqa: BLE001
            out.update(
                state="pending",
                reason="lease_share_ending",
                detail=f"{names}: no login comes through this PC any more, and the running ones end within "
                f"{WATCH_S} seconds. The machine has not confirmed it yet ({stderr_detail(str(exc))[:160]}). The lease "
                "timer repeats it until it does.",
            )
            return out, 1
        out = projection(manager.home, worker, row)
        out.update(
            reason="lease_share_ended",
            detail=f"{names}: the door is closed, and the key opens nothing any more. The machine confirmed that the "
            "connections have ended and that it finds no program of them any more. Files, containers and services that "
            "were made on it stay.",
        )
        return out, 0
    except Exception as exc:
        return _refused(out, exc), 1


def tell_before_end(manager, lease, say):
    """`compute down`: somebody else can be at work on the machine."""
    from .compute_session import resolve_handle

    with suppress(Exception):  # It only informs, and never holds back the end of a lease.
        row = manager.record(resolve_handle(manager, lease))
        for view in views((row or {}).get("compute") or {}):
            if view["state"] != "ending":
                say(f"{lease}: {line(view)}")


def lost(member):
    """The door of a share is a program on the machine. On a new disk there is none."""
    from .compute_session import NewDisk, require_same_disk

    try:
        require_same_disk(member)
        return {}
    except NewDisk as exc:
        return {"state": "new disk", "sessions": 0, "reason": exc.code, "detail": str(exc)}


def listing(home, rows):
    found = [
        {"machine": (row["compute"].get("alias") or handle), "handle": handle, **view, **lost(row["compute"])}
        for handle, row in rows.items()
        if isinstance(row.get("compute"), dict) and row.get("state") == "running"
        for view in views(row["compute"])
    ]
    return {"schema": "compute-share/1", "profile": str(home), "shares": found}


def look(manager, rows):
    """Ask these machines who is there now. The visits of the lease timer ask each OBSERVE_S, which is too old an
    answer for a person who wants to know it. A machine that does not answer keeps the last one."""
    from .compute_admission import FAILURES
    from .env_access import Environments

    def ask(worker):
        with suppress(*FAILURES):
            sync(Environments(manager.home, manager.backend, manager.asb), worker)

    asked = [
        worker
        for worker, row in rows.items()
        if row.get("state") == "running"
        and not (member := row.get("compute") or {}).get("guest_stopped")
        and any(map(is_open, shares(member).values()))
    ]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(ask, asked))


def table(report):
    if not report["shares"]:
        return "Nothing is shared. dot_bridge compute share NAME --to WHO hands a machine over."
    return "\n".join(f"{view['machine']}: {line(view)}" for view in report["shares"])


def command(manager, args):
    """`compute share`: list, hand over, or take back with --off."""
    if args.off:
        names = args.leases or [
            handle
            for handle, row in manager.records(errors={}).items()
            if args.to and args.to in shares(row.get("compute") or {})
        ]
        if not args.leases and not args.to:
            raise BridgeError("--off needs a lease, or --to WHO for all leases of one receiver.", code="invalid_input")
        done = [take_back(manager, name, args.to) for name in names]
    elif args.to:
        if not args.leases:
            raise BridgeError("Name the lease to share, for example compute share dev --to bob.", code="invalid_input")
        if args.share_name and len(args.leases) > 1:
            raise BridgeError("--as names one lease. Share them one by one.", code="invalid_input")
        options = dict(duration=args.share_for, key=args.key, folder=args.out, name=args.share_name)
        done = [share(manager, name, args.to, **options, tailnet=args.tailnet) for name in args.leases]
    else:
        from .compute_session import resolve_handle

        chosen = {resolve_handle(manager, name) for name in args.leases or ()}

        def rows():
            return {k: row for k, row in manager.records(errors={}).items() if k in chosen or not chosen}

        look(manager, rows())
        return listing(manager.home, rows()), 0
    if len(done) == 1:
        return done[0]
    out = result(manager.home, reason="lease_shares")
    out["results"] = [report for report, _ in done]
    return out, int(any(code for _, code in done))


# --- one connection of a receiver on this PC ----------------------------------------------------------------


def over(to):
    return ConfirmedRefusal(f"This machine is not shared with {to}, or not any more. Ask its owner.", code=OVER)


def permission(manager, worker, to):
    """The open share, or the refusal for the receiver."""
    row = manager.record(worker)
    entry = shares((row or {}).get("compute") or {}).get(to)
    if not entry or entry["way"] != PC or not is_open(entry):
        raise over(to)
    return entry


def run_carry(manager, host, to):
    """`carry` for OpenSSH: a failure is one line on stderr and an exit code, without the owner's commands."""
    from .compute_session import INTERRUPTED, failure, failure_line

    try:
        return carry(manager, host, to)
    except KeyboardInterrupt:
        return INTERRUPTED
    except Exception as exc:  # noqa: BLE001
        print(failure_line("proxy", exc), file=sys.stderr)
        return failure(exc)[2]


def carry(manager, host, to):
    """The body of `compute proxy --share WHO HOST`: this process's stdio is the SSH stream of the receiver."""
    from .compute_admission import authorize, connect
    from .compute_session import RETRY, failure, resolve_handle

    try:
        worker = resolve_handle(manager, host)
    except BridgeError as exc:
        raise over(to) if exc.code == NO_ACTIVE_RECORD else exc from exc
    entry, read = permission(manager, worker, to), 0
    authorize(manager, worker, purpose="proxy")  # Its refusals have their codes, and connect then goes on this proof.

    def ended():
        """Why this connection must end, or None. It is the question of each new login, also about the way."""
        nonlocal read
        try:
            if permission(manager, worker, to)["id"] != entry["id"]:
                return "The owner ended this share."
            read = time.monotonic()
        except (BridgeError, OSError, ValueError) as exc:
            if getattr(exc, "code", None) == OVER:
                return "The owner ended this share."
            if time.monotonic() - read >= UNREAD_S:  # A writer replaces the file, and that takes a moment.
                return "The record of this share cannot be read any more."
        return None

    def run(argv, env):
        nonlocal read
        read = time.monotonic()
        with ssh_family.open_ssh(argv, env=env) as process:
            told = False
            while True:
                try:
                    return subprocess.CompletedProcess(argv, process.wait(WATCH_S))
                except subprocess.TimeoutExpired:
                    if told:
                        ssh_family.stop(process)
                    elif why := ended():
                        print(why, file=sys.stderr)
                        process.terminate()
                        told = True

    command = ["sh", "-c", SERVE, "_", entry["id"]]
    args = SimpleNamespace(handle=worker, compute_action="ssh", route="auto", as_json=False, remote_command=command)
    args.capture, args.standing = run, True
    report, code = connect(manager, args)
    if report is not None:
        why = BridgeError(report.get("detail") or "The lease refused the session.", code=report["reason"])
        print(f"dot_bridge compute proxy: {failure(why)[0]}: {why} Try again.", file=sys.stderr)
        return RETRY
    if code == 0:
        return 0
    if permission(manager, worker, to) and code == 69:
        # The machine lost its list, for example with a new home folder.
        with suppress(Exception):
            sync(manager, worker)
    print("dot_bridge compute proxy: connection_lost: The connection to the lease ended. Try again.", file=sys.stderr)
    return RETRY
