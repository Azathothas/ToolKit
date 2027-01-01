# SPDX-License-Identifier: 0BSD
"""`compute group`: leased machines of one owner reach each other by name over SSH, also while this PC is off.

Each machine of a group holds a door (group_door): an OpenSSH server behind `podnet relay node`. The others come over
the public relay, which sees only SSH. This PC writes the list of who belongs to the group and with which keys, and is
in no connection. The lease timers bring news: a new machine, one that ended, a new pair at the relay.

A group is known by its name on this PC, over all profiles. The records of the leases are the only truth: whoever is
`running` there with this name is in the list, so a lease that ends or is replaced leaves it by itself. Each profile
looks after its own machines and only reads the records of the others.

What the relay asks of those who connect is a secret (`pair`). It is in the private key folder of the lease and goes to
the machines in a private file. Records, reports, arguments and logs have only the name of the pair."""

import hashlib
import json
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path

from . import compute_keys, share_folder
from .catalog import read_home_config
from .compute_draft import check_row, grant_ended, local, other_build, require, state
from .compute_errors import NO_ACTIVE_RECORD, ConfirmedRefusal, stderr_detail
from .compute_lifecycle import _refused, projection, result, utc
from .errors import BridgeError

NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
NONE = "none"
LOOK_S, RETRY_S = 240, 60
UNREAD_S = 600  # So long do the machines of a profile whose records cannot be read stay in the list.
AHEAD = 10**6  # As in share_door, which runs on Linux only.
SEND_S = 240  # The first time a machine downloads podnet.
PAIR = "group-pair"  # In the private key folder of the lease.
FAILURES = (Exception,)
PLACE = "~/.local/state/dot-bridge-group"
PRIVATE = 'umask 077; set -C; f="${1:-$HOME/$2}/$3"; : > "$f" && printf %s "$f"'
GIVEN = "import os\nf=os.open({path!r},os.O_RDONLY); os.unlink({path!r}); os.dup2(f,0)\n"
BOOT = """
import json,os,sys
from pathlib import Path
os.umask(0o077)
spec,top=json.load(sys.stdin),Path.home()/".local/state/dot-bridge-group"
top.mkdir(parents=True,exist_ok=True)
top.chmod(0o700)
for name,text in spec.pop("programs").items():
    new=top/f"{name}.{os.getpid()}"  # Two lists can come at the same time.
    new.write_text(text)
    os.replace(new,top/name)
sys.path.append(str(top))
import group_door
group_door.main("apply",spec)
"""
RUN = f'f={PLACE}/group_door.py; [ -e "$f" ] || exit "$2"; exec /usr/bin/python3 -IB "$f" "$1"'
_unread = {}


def valid(name):
    if not NAME.fullmatch(name or "") or name == NONE:
        raise BridgeError(
            "Name the group with 1 to 40 lowercase letters, digits and hyphens, for example team.", code="invalid_input"
        )
    return name


def asked(home, option):
    """`compute up --group`, or the setting of the profile. Read before anything is allocated."""
    if option is None:
        config = (read_home_config(home).get("dot_bridge") or {}).get("compute") or {}
        option = config.get("group", NONE)
        require(isinstance(option, str), "dot_bridge.compute.group must be a name.")
    return None if option == NONE else valid(option)


def label_of(worker, row):
    from .compute_session import alias_of

    member = row["compute"]
    if original := (member.get("group") or {}).get("replacement_label"):
        require(
            isinstance(original, str) and re.fullmatch(r"env-[0-9a-f]{32}", original), "Invalid original group handle."
        )
        return original
    return alias_of(member) or worker


# --- the list ------------------------------------------------------------------------------------------------


def leases(home):
    """(profile folder, handle, record) of each lease of every profile on this PC, and whether all could be read."""
    from .compute_top import homes
    from .env_access import Environments

    found, whole = [], True
    for place in homes(home):
        errors = {}
        try:
            present = (place / ".dot_bridge" / "env" / "leases.json").is_file()
            rows = Environments(place, None, None).records(errors=errors) if present else {}
        except FAILURES:
            rows, errors = {}, {"leases": "unread"}
        if errors:
            whole = whole and time.monotonic() - _unread.setdefault(place, time.monotonic()) > UNREAD_S
        else:
            _unread.pop(place, None)
        found += [(place, w, r) for w, r in rows.items() if isinstance(r.get("compute"), dict) and not other_build(r)]
    return found, whole


def members(home, name):
    """{name of the machine: its public part} for the machines that belong to the group now."""
    crew, (rows, whole) = {}, leases(home)
    for place, worker, row in rows:
        note = row["compute"].get("group") or {}
        if (
            note.get("name") != name
            or note.get("leaving")
            or not note.get("client")
            or row.get("state") != "running"
            or row["compute"].get("replaced")
            or grant_ended(row)
        ):
            continue
        one = {**{k: note[k] for k in ("client", "host", "pair", "expires", "since")}, "place": place, "worker": worker}
        label = label_of(worker, row)
        if label not in crew or one["since"] < crew[label]["since"]:  # The first one has the name.
            crew[label] = one
    return crew, whole


def digest(crew):
    """What a machine has to be told again when it changes: the list, our programs and the pinned podnet."""
    lines = [[label, one["client"], one["host"], one["pair"]] for label, one in sorted(crew.items())]
    return hashlib.sha256(json.dumps([lines, programs(), podnet()], sort_keys=True).encode()).hexdigest()


def programs():
    # Install the matching helper before publishing the door. Older clients still write share_door.py.
    return {
        "group_helper_v2.py": Path(__file__).with_name("share_door.py").read_text(encoding="utf8"),
        "group_door.py": Path(__file__).with_name("group_door.py").read_text(encoding="utf8"),
    }


def podnet():
    """The router of a guest, which holds the way to the relay here. One pin for both."""
    from .guest_kit.release_cache import router_sources
    from .guest_kit.verify import read_pins

    pinned = read_pins()["PIN_PODNET"]
    manifest = (Path(__file__).with_name("guest_kit") / "vm/kit.pin").read_text(encoding="utf8")
    return {"sha256": pinned, "sources": [url for digest, url in router_sources(manifest) if digest == pinned]}


def pair_of(home, worker):
    with compute_keys.directory(home, worker) as folder, open(folder.open_file(PAIR), "rb") as file:
        folder.verify_file(PAIR, file.fileno(), folder.inspect(PAIR), single_link=True)
        return json.loads(file.read(65_536))


def list_for(home, label, note, crew):
    """Everything that one machine needs, and the part of the list that it really has."""
    pairs = {}
    for name, one in crew.items():
        with suppress(BridgeError, OSError, ValueError):
            pair = pair_of(one["place"], one["worker"])
            if pair["name"] == one["pair"]:
                pairs[name] = pair
    crew = {name: one for name, one in sorted(crew.items()) if name in pairs}
    mark, told = share_folder.owner_mark(home), f"in the group {note['name']}"
    blocks = [
        share_folder.block(
            name,
            mark,
            told,
            key=f"{PLACE}/client",
            where=[
                f"ProxyCommand /usr/bin/python3 -IB {PLACE}/group_door.py dial {name}"
                + (" login" if "login" in pairs[name] else "")
            ],
            known=f"{PLACE}/known_hosts",
        )
        for name in crew
    ]
    return {
        "revision": note["revision"],
        "name": label,
        "authorized_keys": "".join(f"restrict,pty {one['client']}\n" for one in crew.values()),
        "known_hosts": "".join(f"{name} {one['host']}\n" for name, one in crew.items()),
        "ssh_config": "# Written by dot_bridge: the other machines of this group.\n" + "\n".join(blocks),
        "pairs": pairs,
        "podnet": podnet(),
        "programs": programs(),
    }, crew


# --- one machine ---------------------------------------------------------------------------------------------


def edit(manager, worker, change):
    """One change of the group's part of a record, under its short lock. Returns the stored record."""
    with state(manager, worker):
        row = manager.record(worker)
        if row is None:
            raise BridgeError("No active compute lease.", code=NO_ACTIVE_RECORD)
        local(manager, worker, row)
        change(row["compute"])
        manager._store(worker, row)
        return row


def on_machine(manager, row, argv, **options):
    from .compute_share import on_machine as run

    return run(manager, row, argv, what="its group", **options)


def send(manager, worker, row, spec):
    from .compute_session import LEASE_DIR, shell, write_guest

    folder = f"/workspace/{worker}" if "guest_options" in row["compute"] else ""
    leaf = f"group-{secrets.token_hex(12)}"
    path = shell(manager, row, ["sh", "-c", PRIVATE, "_", folder, f"{LEASE_DIR}/{worker}", leaf]).strip()
    require(re.fullmatch(r"/[A-Za-z0-9_/.-]+", path) and ".." not in path, "Invalid home of the lease.")
    try:
        write_guest(manager, row, path, json.dumps(spec).encode())
        argv = ["/usr/bin/python3", "-IB", "-c", BOOT]
        return on_machine(manager, row, argv, given=GIVEN.format(path=path), timeout=SEND_S)
    except BaseException:
        with suppress(*FAILURES):
            shell(manager, row, ["rm", "-f", "--", path])
        raise


def checked(said):
    """What a machine says about itself goes to the others, so nothing in it can be more than a key and a secret."""
    keys = {name: " ".join(str(said[name]).split()) for name in ("client", "host")}
    for key in keys.values():
        compute_keys.fingerprint(key)
    name, token, expires = (said["pair"][k] for k in ("name", "token", "expires"))
    pair_name = r"[A-Za-z0-9][A-Za-z0-9-]{7,79}"
    require(
        isinstance(name, str)
        and re.fullmatch(pair_name, name)
        and isinstance(token, str)
        and re.fullmatch(r"[A-Za-z0-9_.~+/=-]{16,512}|layer-ways1\+\n[A-Za-z0-9_-]{16,64000}", token),
        "The lease gave no usable answer about its group.",
    )
    pair = {"name": name, "token": token, "expires": max(0, min(int(expires), int(time.time()) + 90 * 86_400))}
    if "login" in said["pair"]:
        login = said["pair"]["login"]
        require(
            "\n" in token
            and isinstance(login, dict)
            and isinstance(login.get("name"), str)
            and re.fullmatch(pair_name, login["name"])
            and login["name"] != name
            and isinstance(login.get("token"), str)
            and re.fullmatch(r"[A-Za-z0-9_.~+/=-]{16,512}", login["token"]),
            "The lease gave no usable answer about its group.",
        )
        pair["login"] = {"name": login["name"], "token": login["token"]}
    why = None if said["up"] is True else stderr_detail(str(said.get("why")))[:200]
    return keys, pair, why


def heard(manager, worker, said, name, number=None, **told):
    """Store what a machine said about itself. If it has left meanwhile, a late list must not bring it back. If it got a
    later list meanwhile, `told` is not what it has."""
    keys, pair, why = checked(json.loads(said))
    data, left = json.dumps(pair).encode(), []

    def store(member):
        note = member.get("group") or {}
        if note.get("name") != name or note.get("leaving"):
            left.append(worker)
            return
        with compute_keys.directory(manager.home, worker) as folder, folder.stage(PAIR, data, overwrite=True) as staged:
            staged[0]()
        facts = {**keys, "pair": pair["name"], "expires": pair["expires"], "why": why, "at": time.time()}
        if login := pair.get("login"):
            facts["login_pair"] = login["name"]
        else:
            note.pop("login_pair", None)
        note.update(facts, failed=None, **(told if note.get("revision") == number else {}))

    row = edit(manager, worker, store)
    if left:
        if (door := row["compute"].get("replacement_door")) and not door.get("withdrawing"):
            return row  # The replacement owns withdrawal after the peers have learned the new keys.
        current = row["compute"].get("group")
        if current and not current.get("leaving"):
            # An old application may have arrived after the new one. Restore the current group.
            return sync(manager, worker)
        on_machine(manager, row, ["sh", "-c", RUN, "_", "leave", "0"])
    return row


def sync(manager, worker, again=False):
    """Bring one machine in line with the list. A list that was read later has a higher number."""
    crew = {}

    def number(member):
        note = member.get("group") or {}
        require(note and not note.get("leaving"), "The lease is not in a group.")
        found, whole = members(manager.home, note["name"])
        # A first list can be short of them. A later one would end the sessions of the machines that are missing.
        require(whole or not note.get("told"), "The leases of another profile on this PC cannot be read now.")
        crew.update(found)
        note["revision"] = max(note.get("revision", 0) + 1, int(time.time()))

    row = edit(manager, worker, number)
    note, label = row["compute"]["group"], label_of(worker, row)
    spec, crew = list_for(manager.home, label, note, crew)
    said = send(manager, worker, row, spec)
    if known := json.loads(said).get("older"):
        row = manager.record(worker)
        if (row["compute"].get("group") or {}).get("revision", 0) > spec["revision"]:
            return row  # Another command or timer brought a later list in the meantime.
        # A member can write a number there that holds back each list without it. Go past it, once.
        require(not again and 0 < int(known) - spec["revision"] <= AHEAD, "The lease has a newer list already.")
        edit(manager, worker, lambda member: member["group"].update(revision=int(known)))
        return sync(manager, worker, again=True)
    others = sorted(set(crew) - {label})
    return heard(manager, worker, said, note["name"], spec["revision"], told=digest(crew), others=others)


def look(manager, worker):
    """Start again what has ended there, and learn a new pair. A machine that lost its files gets the whole list."""
    row = manager.record(worker)
    try:
        said = on_machine(manager, row, ["sh", "-c", RUN, "_", "look", "3"], timeout=90)
    except BridgeError as exc:
        if exc.code != "environment_unverified":
            raise
        return sync(manager, worker)
    return heard(manager, worker, said, row["compute"]["group"]["name"])


def depart(manager, worker):
    row = manager.record(worker)
    on_machine(manager, row, ["sh", "-c", RUN, "_", "leave", "0"])
    try:
        with compute_keys.directory(manager.home, worker) as folder:
            (folder.path / PAIR).unlink()
    except FileNotFoundError:
        pass
    except FAILURES as exc:
        raise BridgeError(
            "The machine confirmed leave. Its local group pair could not be removed. Check the lease directory on the PC.",
            code="lease_group_local_cleanup",
        ) from exc
    return edit(manager, worker, lambda member: member.pop("group", None))


def attempt(work, manager, worker):
    """What kept a machine from its part is stored, and the lease timer tries it again."""
    try:
        return work(manager, worker)
    except FAILURES as exc:
        why = stderr_detail(str(exc))[:200] if isinstance(exc, BridgeError) else type(exc).__name__

        def failed(member):
            if "group" in member:
                member["group"].update(failed=why, tried=time.time())

        with suppress(*FAILURES):
            edit(manager, worker, failed)
        raise


def spread(manager, name):
    """Tell the machines of this profile at once. The timers of the other profiles tell theirs, and repeat a failure."""
    from .env_access import Environments

    crew, whole = members(manager.home, name)
    now = digest(crew)

    def tell(worker):
        own = Environments(manager.home, manager.backend, manager.asb)
        with suppress(*FAILURES):
            if own.record(worker)["compute"]["group"].get("told") != now:
                attempt(sync, own, worker)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(tell, [one["worker"] for one in crew.values() if whole and one["place"] == manager.home]))


def tend(manager, worker, row):
    """Part of a timer visit whose lease was proven. It never fails the visit, and the next one tries it again."""
    from .compute_maintenance import time_for_repair

    member = row["compute"]
    note, now = member["group"], time.time()
    if member.get("guest_stopped") or not time_for_repair():
        return
    if note.get("failed") and 0 <= now - note.get("tried", 0) < RETRY_S:
        return
    with suppress(*FAILURES):
        if note.get("leaving"):
            attempt(depart, manager, worker)
            return
        crew, whole = members(manager.home, note["name"])
        seen = note.get("at", 0)
        if whole and digest(crew) != note.get("told"):
            attempt(sync, manager, worker)
        elif not 0 <= now - seen < LOOK_S or (member.get("restarted") or {}).get("at", 0) > seen:
            attempt(look, manager, worker)


def new_disk(member):
    """Its key and its door were on the disk. `members` leaves it out, and here the owner sees why."""
    from .compute_session import NewDisk, require_same_disk

    try:
        require_same_disk(member)
    except NewDisk as exc:
        return str(exc)


# --- the owner's commands ------------------------------------------------------------------------------------


def view(member):
    """What the owner sees of the group of one lease."""
    note = member.get("group")
    if not note:
        return None
    waiting = "leaving" if note.get("leaving") else "joining" if not note.get("client") else None
    why = note.get("failed") or note.get("why") or new_disk(member)
    return {
        "name": note["name"],
        "state": waiting or ("not ready" if why else "ready"),
        "with": note.get("others") or [],
        "pair_expires_at": utc(note["expires"]) if note.get("expires") else None,
        "detail": why,
    }


def line(found):
    """`In the group team with box2 and box3.`"""
    if found["state"] == "new disk":
        return f"It is out of the group {found['name']}. {found['detail']}"
    text = {"leaving": "It leaves the group ", "joining": "It joins the group "}.get(found["state"], "In the group ")
    text += found["name"] + (f" with {', '.join(found['with'])}" if found["with"] else "")
    if (found["detail"] or "").startswith("NEW DISK"):
        text += f". {found['detail'].rstrip('.')}"
    elif found["detail"]:
        text += f". Not ready: {found['detail'].rstrip('.')}. The lease timer tries it again"
    return text + "."


def alone(member):
    """A receiver of `compute share` is the same user there and could read the key of the group."""
    from .compute_share import is_open, shares

    if held := sorted(who for who, entry in shares(member).items() if is_open(entry) or not entry.get("cleared")):
        raise ConfirmedRefusal(
            f"It is shared with {', '.join(held)}, who could use its key for the other machines of a group. Take it "
            "back first: dot_bridge compute share NAME --off.",
            code="lease_group_shared",
        )


def enter(manager, worker, name):
    """The entry in the record of a lease that runs."""
    foreign = []

    def store(member):
        require(not member.get("replacement_retire"), "The source is retiring. Join the replacement to the group.")
        alone(member)
        old = member.get("group") or {}
        if old.get("name", name) != name:
            raise ConfirmedRefusal(
                f"It is in the group {old['name']}. dot_bridge compute group NAME --leave takes it out.",
                code="lease_group_other",
            )
        free_label(manager.home, name, label_of(worker, {"compute": member}), worker)
        if old.get("by") and any(note["since"] < old["since"] for note in strangers(manager.home, name, old["by"])):
            member.pop("group")
            foreign.append(name)
            return
        member["group"] = {"since": time.time(), **old, "name": name, "leaving": False, "failed": None}

    row = edit(manager, worker, store)
    if foreign:
        raise not_yours(name)
    return row


def free_label(home, name, label, worker=None):
    one = members(home, name)[0].get(label)
    if one and one["worker"] != worker:
        raise BridgeError(
            f"The group {name} has another lease with the name {label}. Give this one another name.",
            code="lease_group_name_taken",
        )


def join(manager, lease, name):
    """Take one machine into a group. Returns the report and the exit code."""
    from .compute_admission import prove, session_admitted
    from .compute_session import resolve_handle

    out, entered = result(manager.home), False
    try:
        valid(name)
        worker = out["handle"] = resolve_handle(manager, lease)
        row = manager.record(worker)
        if row is None:
            raise BridgeError("No active compute lease.", code=NO_ACTIVE_RECORD)
        check_row(manager, worker, row)
        require(row.get("state") == "running" and session_admitted(row["compute"]), "Lease admission incomplete.")
        prove(manager, worker, row)
        row = enter(manager, worker, name)
        entered = True
        attempt(sync, manager, worker)
        spread(manager, name)
        row = manager.record(worker)
        out = projection(manager.home, worker, row)
        own, found = label_of(worker, row), out["group"]
        where = ", ".join(found["with"])
        detail = f"{own} is in the group {name}. " + (
            f"It reaches {where} with ssh, scp and rsync, and they reach {own}, also while this PC is off."
            if where
            else "It is the first one there. Each lease that joins knows it by its name."
        )
        if row["compute"].get("shares"):
            detail += " It was shared before. What a receiver left there can use the group too."
        out.update(reason="lease_group_joined", detail=" ".join(filter(None, (detail, found["detail"]))))
        return out, int(found["state"] != "ready")
    except Exception as exc:  # noqa: BLE001
        out = _refused(out, exc)
        if entered:
            out.update(state="pending")
            out["detail"] += " The lease timer goes on with it."
        return out, 1


def leave(manager, lease):
    """Take one machine out: from the first step on it is in no list, and then it deletes its key."""
    from .compute_session import resolve_handle

    out = result(manager.home)
    try:
        worker = out["handle"] = resolve_handle(manager, lease)
        names = []

        def store(member):
            if note := member.get("group"):
                note.update(leaving=True, failed=None)
                names.append(note["name"])

        row = edit(manager, worker, store)
        if not names:
            out = projection(manager.home, worker, row)
            out.update(reason="lease_not_in_group", detail="It is in no group.")
            return out, 0
        why = None
        try:
            attempt(depart, manager, worker)
        except FAILURES as exc:
            if getattr(exc, "code", None) == "lease_group_local_cleanup":
                why = str(exc)
            else:
                why = "The machine did not confirm deletion of its key (" + stderr_detail(str(exc))[:160] + ")."
        spread(manager, names[0])
        out = projection(manager.home, worker, manager.record(worker))
        if why:
            out.update(
                state="pending",
                reason="lease_group_leaving",
                detail=f"The others in {names[0]} get a list without it. {why} The lease timer retries cleanup.",
            )
            return out, 1
        out.update(
            reason="lease_group_left",
            detail=f"It has left the group {names[0]}, and its key is deleted. Programs that were started from it on "
            "the others in the background go on there.",
        )
        return out, 0
    except Exception as exc:  # noqa: BLE001
        return _refused(out, exc), 1


def arrive(manager, worker, name, say, out):
    """The last step of `compute up`, for its report. A group that is not ready costs no lease: the timer goes on."""
    say(f"joining the group {name}")
    detail = join(manager, worker, name)[0]["detail"]
    out.update(group=view(manager.record(worker)["compute"]), advice=[*(out.get("advice") or ()), detail])


def strangers(home, name, by, handles=()):
    """The entries of leases in this group, or on their way into it, that another session started. Without `handles`
    only those that a session asked for: what the user does meanwhile is the user's decision."""
    return [
        note
        for place, worker, row in leases(home)[0]
        if (note := row["compute"].get("group") or {}).get("name") == name
        and note.get("by") != by
        and (handles != () or note.get("by"))
        and not (place == home and worker in handles)
        and row.get("state") in ("starting", "running")
        and not grant_ended(row)
    ]


def not_yours(name):
    return BridgeError(
        f"The group {name} has leases that this session does not manage. Choose another name, or let the user "
        f"run dot_bridge compute group NAME --join {name}.",
        code="lease_group_foreign",
    )


def only_own(manager, name, handles, by):
    """An agent's session must not come to the machines of another session by the name of their group. Two that start
    at the same time see each other when they join (`enter`), and the first one has the name."""
    if strangers(manager.home, name, by, handles):
        raise not_yours(name)


def listing(home):
    from .compute_share import lost
    from .compute_top import homes

    names, (rows, whole) = homes(home), leases(home)
    found = [
        {
            **{"machine": label_of(worker, row), "handle": worker, "profile": names.get(place)},
            **view(row["compute"]),
            **lost(row["compute"]),
        }
        for place, worker, row in rows
        if row["compute"].get("group") and row.get("state") == "running"
    ]
    return {
        "schema": "compute-group/1",
        "complete": whole,
        "members": sorted(found, key=lambda one: (one["name"], one["machine"])),
    }


def table(report):
    if not report["members"]:
        return "No group. dot_bridge compute group NAME --join TEAM takes a lease into one."
    return "\n".join(f"{one['machine']} ({one['profile']}): {line(one)}" for one in report["members"])


def command(manager, args):
    """`compute group`: list, --join or --leave."""
    if not (args.join or args.leave):
        report = listing(manager.home)
        if args.leases:
            report["members"] = [one for one in report["members"] if {one["machine"], one["handle"]} & set(args.leases)]
        return report, 0
    if not args.leases:
        raise BridgeError("Name the lease, for example compute group dev --join team.", code="invalid_input")
    done = [join(manager, one, args.join) if args.join else leave(manager, one) for one in args.leases]
    if len(done) == 1:
        return done[0]
    out = result(manager.home, reason="lease_groups")
    out["results"] = [report for report, _ in done]
    return out, int(any(code for _, code in done))
