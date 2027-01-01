# SPDX-License-Identifier: 0BSD
"""Inspect the disks, commit the alias transfer, and retire only the verified original generation."""

import math
import time
from contextlib import ExitStack, contextmanager
from pathlib import PurePosixPath

from . import compute_draft, compute_fleet_end, compute_job, compute_lifecycle, compute_replace_work as work
from . import compute_fitness, compute_group, compute_session, compute_unsaved, compute_writers
from .errors import BridgeError


def refuse(reason, detail):
    raise BridgeError(detail, code=reason)


def eligible(member):
    note = member.get("group") or {}
    from .compute_share import shares, is_open

    shared = any(
        not isinstance(entry, dict) or not entry.get("cleared") or is_open(entry) for entry in shares(member).values()
    )
    if shared:
        refuse(
            "replacement_access_in_use",
            "Close the share with dot_bridge compute share NAME --off, replace the lease, then share it again.",
        )
    if note and (not note.get("name") or note.get("leaving")):
        refuse(
            "replacement_access_in_use", "The group is changing membership. Finish leaving before replacing this lease."
        )
    if "direct_tailnet" in member:
        refuse(
            "replacement_access_in_use",
            "The service binds its direct tailnet node to one container start and provides no name transfer. Keep this lease.",
        )


def group_intent(note):
    return {k: note[k] for k in ("name", "since", "by", "leaving", "replacement_label") if k in note} if note else None


def setup_digest(member):
    requests = member.get("setup_requests", {})
    if not requests:
        return None
    # A corrected script replaces its failed attempts. An attempt without an exit code stays unclear.
    codes = {digest: req.get("result", {}).get("exit_code") for digest, req in requests.items()}
    good = [digest for digest, code in codes.items() if code == 0]
    if len(good) != 1 or None in codes.values():
        refuse(
            "setup_unverified",
            "The original setup has no unique successful receipt. Inspect the setup job before replacing this lease.",
        )
    return good[0]


def identity(row, handle, disk, *, source=True):
    row = row or {}
    m = row.get("compute") or {}
    if (
        row.get("state") != "running"
        or m.get("generation") != handle
        or compute_job.disk_mark(m)[1] != disk
        or not disk
        or m.get("replaced")
        or m.get("restart")
    ):
        refuse(
            "replacement_disk_changed",
            "The recorded lease or disk changed. See both leases in dot_bridge compute list.",
        )
    if source:
        eligible(m)
    return m


def require_fit(member):
    if compute_fitness.verdict(member, time.time()):
        refuse(
            "conflict",
            "The selected replacement is now unfit. Both leases remain. See them in dot_bridge compute list.",
        )


def transfer(rows, item):
    old, new = item["handle"], work.candidate(item)
    from .compute_replace_candidates import same_kind

    slot = item["candidates"][item["winner"]]
    source = identity(rows[old], old, item["disk"])
    dest = identity(rows[new], new, slot["disk"], source=False)
    clone = item.get("operation") == "clone"
    fork = item.get("destination") if clone else None
    if clone and (item.get("activation") != {"state": "verified", "name_moved": False} or item.get("end_old")):
        refuse(
            "clone_activation_unverified",
            "The clone has no verified activation. Repeat the clone before moving its name.",
        )
    if dest.get("replacement_receipt") == item["id"] and (
        source.get("replacement_retire") == item["id"]
        or fork
        and compute_session.alias_of(dest) == fork
        and compute_session.alias_of(source) == item["alias"]
    ):
        return False
    if clone and source.get("replacement_source_claim") != item["id"]:
        refuse("conflict", "The source reservation changed. Check compute list.")
    if clone and (
        not isinstance(item.get("keep_source"), dict)
        or item["keep_source"].get("until", 1) is not None
        or not isinstance(item["keep_source"].get("set_at"), (int, float))
        or source.get("keep") != item.get("previous_keep")
        or source.get("clone_source_receipt") != item.get("previous_clone")
    ):
        refuse("conflict", "The source keep setting changed. Repeat the clone before moving its name.")
    if fork and (fork in rows or any(fork in compute_session.lease_names(row) for row in rows.values())):
        refuse("conflict", "Another lease has the requested clone name. Inspect compute list.")
    require_fit(dest)
    if item.get("target") == "--unfit":
        fault = compute_fitness.verdict(source, time.time())
        if not fault or sorted(fault["causes"]) != item.get("measured_causes", sorted(item.get("causes", []))):
            refuse(
                "conflict",
                "The unfit verdict changed before handover. Both leases remain. See them in dot_bridge compute list.",
            )
    if (
        compute_session.alias_of(source) != item["alias"]
        or compute_session.alias_of(dest) != item["winner"]
        or dest.get("fleet") != item["id"]
        or dest.get("replacement_id") != item["id"]
        or not same_kind(source, dest)
        or source.get("replacement_source_claim") not in (None, item["id"])
        or source.get("fleet")
        or dest.get("fleet_ending")
        or dest.get("assigned_to")
        or dest.get("group")
        or dest.get("shares")
        or group_intent(source.get("group")) != group_intent(item.get("group"))
        or dest.get("keep")
        or setup_digest(source) != item.get("setup")
    ):
        refuse(
            "conflict",
            "The source or candidate changed ownership or setup. See both leases in dot_bridge compute list.",
        )
    from .compute_replace_tailnet import binding

    for m, key in ((source, "tailnet"), (dest, "candidate_node")):
        if item.get(key) or m is source and m.get("guest_node"):
            saved = item.get(key) or {}
            if any(saved.get(k) != v for k, v in binding(m).items()):
                refuse("conflict", "The enrollment changed before alias handover. Inspect the recorded devices.")
    deadline = compute_lifecycle.renewal_target(rows[old])
    duration = max(1, math.floor(deadline - compute_lifecycle.allocation_time(rows[new])))
    dest["replacement_lifetime"] = {"until": deadline, "ttl_seconds": duration}
    if clone:
        dest["clone_receipt"] = item["id"]
    for key in ("machine_spec", "machine_spec_created"):
        if key in source:
            dest[key] = source[key]
    if fork:
        dest.update(
            alias=fork,
            replacement_receipt=item["id"],
            ttl_seconds=duration,
            schema=compute_draft.REPLACEMENT_DESTINATION,
        )
        dest.pop("fleet")
        source.pop("replacement_source_claim")
        source.update(keep=item["keep_source"], clone_source_receipt=item["id"])
        return True
    # Every write until this point was only to the journal. These two rows enter one atomic registry replacement.
    if note := source.pop("group", None):
        dest["group"] = group_intent(note)
        if not item["alias"]:
            dest["group"].setdefault("replacement_label", old)
        if note.get("revision") or note.get("client"):
            source["replacement_door"] = {
                k: note[k] for k in ("expires", "others", "host", "client", "pair", "login_pair") if k in note
            }
    for key in ("notes", "assigned_to", "quiet_until", "keep", "probe_urls", "download_url"):
        if key in source:
            dest[key] = source[key]
            if key in ("assigned_to", "group"):
                source.pop(key)
    old_name, new_name = (compute_session.guest_ssh_name(m) for m in (source, dest))
    if old_name and new_name:
        source["replacement_ssh_name"], dest["replacement_ssh_name"] = new_name, old_name
    if item.get("tailnet") or source.get("replacement_door"):
        source.update(
            schema=compute_draft.REPLACEMENT_SOURCE, replacement_access=item.get("target") or item["alias"] or old
        )
    source.pop("replacement_source_claim", None)
    source.update(alias=item["winner"], replacement_retire=item["id"])
    dest.update(alias=item["alias"] or item["winner"], ttl_seconds=duration, replacement_receipt=item["id"])
    if clone:
        from .compute_replace_old import old_name

        source.update(alias=old_name(rows, item), keep=item["keep_source"], clone_source_receipt=item["id"])
    elif not item.get("end_old"):
        from .compute_replace_old import retain

        retain(rows, item, source)
    elif not item["alias"]:
        source.pop("alias")
    dest["schema"] = compute_draft.REPLACEMENT_DESTINATION
    dest.pop("fleet")
    return True


def handover(manager, item, *, change=None):
    from .compute_record import for_released_timers
    from .fileio import _ensure_private_dir, atomic_write_bytes
    from .profile_locks import FileLock

    path = compute_session.names_file(manager.home)
    _ensure_private_dir(path.parent)
    handles = sorted([item["handle"], work.candidate(item)])
    with ExitStack() as stack:
        for handle in handles:
            stack.enter_context(compute_draft.state(manager, handle))
        with FileLock(str(path) + ".lock", timeout=compute_session.NAMES_WAIT_S), manager.lock:
            rows = manager.records()
            before = compute_session.ssh_names(manager.home, rows)
            for handle in handles:
                if handle not in rows:
                    refuse(
                        "replacement_disk_changed",
                        "A lease disappeared before handover. Inspect the recorded handles with dot_bridge compute list.",
                    )
                compute_draft.local(manager, handle, rows[handle])
            if (change or transfer)(rows, item):
                compute_session.guest_aliases(rows)
                # Both keys are usable across the registry rename. ProxyCommand and
                # KnownHostsCommand still use the single current registry mapping.
                moved = compute_session.ssh_names(manager.home, {handle: rows[handle] for handle in handles})
                atomic_write_bytes(path, (before + moved).encode(), private=True, require_private=True)
                # `rows` lacks what each write reserves for released timers. The other leases keep their stored form.
                stored = manager._read_lease_map()
                prior = {handle: stored.get(handle) for handle in handles}
                stored.update({handle: for_released_timers(rows[handle]) for handle in handles})
                manager._save(stored)
                from .compute_history import capture

                for handle in handles:
                    capture(manager.home, handle, rows[handle], before=prior[handle])


@contextmanager
def exclusion(manager, item, *, clone_seconds=None):
    with ExitStack() as stack:
        for worker in sorted([item["handle"], work.candidate(item)]):
            stack.enter_context(
                compute_writers.activity(manager, worker, "inspection", exclusive=True, clone_seconds=clone_seconds)
            )
        yield


def holdings(manager, row, files, *, kept=False):
    seen, why = compute_fleet_end.holdings(manager, row)
    if why or seen is None or seen.get("missed"):
        refuse(
            "unsaved_unknown", "The holdings scan was incomplete. Inspect the source with dot_bridge compute unsaved."
        )
    jobs = [name for name, running in seen["jobs"] if running]
    if jobs:
        worker = row["compute"]["generation"]
        raise BridgeError(
            "These jobs still run: " + ", ".join(jobs) + f". Wait with dot_bridge compute job wait {worker} {jobs[0]}.",
            code="job_runs",
            details={"wait": ["job", "wait", worker, jobs[0]]},
        )
    if files is None:  # Before leasing candidates, files still have to be copied.
        if seen["containers"] or seen["volumes"]:
            refuse(
                "unsaved_work", "The source has containers or volumes. Inspect them with dot_bridge compute unsaved."
            )
        return
    extra = []
    for path, _ in seen["files"]:
        parts = PurePosixPath(path).parts
        if len(parts) < 3 or parts[:2] != ("/", "workspace") or parts[2] not in files:
            extra.append(path)
    # The previous disk stays, and with it every file outside the copy. inspect() names those.
    elsewhere = not kept and (extra or seen["large_files"] > len(seen["files"]))
    if elsewhere or seen["containers"] or seen["volumes"]:
        refuse(
            "unsaved_work",
            "The source has holdings outside the verified copy. Inspect them with dot_bridge compute unsaved.",
        )


def require_outside_scan(outside):
    if outside.get("stopped"):
        refuse("unsaved_work", "A stopped container remains. Save its work and remove it before retrying.")
    if not outside["complete"] or outside["more"]:
        refuse(
            "unsaved_unknown", "The scan outside /workspace was incomplete. Inspect the previous disk before retrying."
        )


def left_behind(manager, row, item):
    """Record what stays on the previous disk before the name moves."""
    from . import compute_replace_left as left

    found = left.look(manager, item["handle"], work.candidate(item))
    if item.get("end_old") and item.get("stage") == "handover":
        # Only the comparison reported before publishing the aliases can authorize retirement.
        require_outside_scan(found)
        item["outside_at_handover"] = found["fingerprints"]
    if not item.get("end_old") and item.get("stage") == "handover":
        item["received_outside"] = found.get("received", [])
    path = None if item.get("end_old") or not found["paths"] else left.pack(manager, item, found)
    return dict(
        paths=left.short(found),
        count=len(found["paths"]) + found["more"],
        more=found["more"],
        stopped=len(found.get("stopped", [])),
        complete=found["complete"],
        home=found["home"],
        archive=path,
    )


def inspect(manager, item):
    old = item["handle"]
    row = manager.record(old)
    identity(row, old, item["disk"])
    if setup_digest(row["compute"]) != item.get("setup"):
        refuse("setup_unverified", "The source setup changed. Inspect the setup job before resuming.")
    kept = not item.get("end_old")
    holdings(manager, row, item["files"], kept=kept)
    item["left_behind"] = left_behind(manager, row, item)
    if not kept and (refused := compute_unsaved.guard(manager, old, verified_outputs=list(item["files"]))):
        report, _ = refused
        raise BridgeError(
            f"The shutdown guard kept {old}. Inspect the work outside the verified copy.",
            code=report["reason"],
            details={"next_argv": report["next_argv"]},
        )
    work.workspace_idle(manager, item)
    work.verify(manager, item)
    work.workspace_idle(manager, item)


GROUP_WAIT_S = compute_group.LOOK_S


def confirm_group(manager, item, *, publish=False):
    if not (intent := item.get("group")):
        return
    name, worker = intent["name"], work.candidate(item)
    note = (manager.record(worker) or {}).get("compute", {}).get("group") or {}
    if note.get("name") != name or note.get("leaving") or note.get("by") != intent.get("by"):
        refuse("conflict", "The group membership changed after handover. Inspect the candidate group.")
    if publish:
        compute_group.sync(manager, worker)
        compute_group.spread(manager, name)
        deadline = time.monotonic() + GROUP_WAIT_S
        while True:
            try:
                return confirm_group(manager, item)
            except BridgeError as exc:
                remaining = deadline - time.monotonic()
                if exc.code != "replacement_group_pending" or remaining <= 0:
                    raise
                time.sleep(min(3, remaining))
    crew, whole = compute_group.members(manager.home, name)
    rows, read = compute_group.leases(manager.home)
    notes = {(place, h): r.get("compute", {}).get("group") or {} for place, h, r in rows}
    own = crew.get(note.get("replacement_label") or item.get("alias") or item["winner"]) or {}
    wanted = compute_group.digest(crew)
    source = manager.record(item["handle"])
    door = ((source or {}).get("compute") or {}).get("replacement_door", {})
    previous_pairs = {door.get("pair"), door.get("login_pair")} - {None}
    if previous_pairs.intersection((note.get("pair"), note.get("login_pair"))) or any(
        door.get(k) and door[k] == note.get(k) for k in ("client", "host")
    ):
        refuse(
            "replacement_unverified",
            "The replacement door must publish its own keys and pair. Check the candidate group.",
        )
    from .runtime_env import recent_service_time

    observed = recent_service_time(300)
    expired = bool(door.get("expires") and observed is not None and observed >= door["expires"])
    if not (
        whole
        and read
        and own.get("worker") == worker
        and own.get("host")
        and note.get("told") == wanted
        and not note.get("why")
        and not note.get("failed")
        and (
            expired
            or source is None
            and released(manager, item)
            or set(door.get("others", [])) <= set(crew)
            and all(
                (n := notes.get((one["place"], one["worker"]), {})).get("told") == wanted
                and n.get("host") == one["host"]
                and not n.get("failed")
                and not n.get("why")
                for one in crew.values()
            )
        )
    ):
        refuse(
            "replacement_group_pending",
            "The group has not confirmed its list with the new host key. Resume the replacement after the group syncs.",
        )


def released(manager, item):
    receipt = manager.released_status(item["handle"]) or {}
    return receipt.get("replacement_retire") == item["id"] and receipt.get("status") == "released"


def withdraw(manager, item):
    old = item["handle"]
    row = manager.record(old)
    if row is None and released(manager, item):
        return
    member = identity(row, old, item["disk"])
    if member.get("replacement_retire") != item["id"] or member.get("group"):
        refuse("conflict", "The source membership changed. Inspect its group before resuming.")
    if "replacement_door" in member:
        confirm_group(manager, item)
        from .compute_fleet_look import change

        change(manager, old, lambda m: m["replacement_door"].update(withdrawing=True))
        compute_group.depart(manager, old)

        change(manager, old, lambda m: m["replacement_door"].update(withdrawn=True))


def saved_source(item):
    # Only the portion needed by a later reap. Never store user commands, setup bytes or service credentials.
    winner = item["winner"]
    source = {key: item[key] for key in ("id", "handle", "disk", "winner", "files", "setup")}
    source.update(
        target=item.get("target", item["handle"]),
        group=item.get("group"),
        alias=item.get("alias"),
        trial_outputs=item.get("trial_outputs", {}),
        trial_additions=item.get("trial_additions", []),
        candidates={winner: {k: item["candidates"][winner][k] for k in ("handle", "disk")}},
    )
    source.update({k: item[k] for k in ("tailnet", "candidate_node") if item.get(k)})
    if "outside_at_handover" in item:
        source["outside_at_handover"] = item["outside_at_handover"]
    return {"replacement": source}


def check_stopped(manager, worker):
    from .compute_replace_left import ask
    from .compute_errors import printable

    stopped, complete = ask(manager, worker, "stopped")
    if stopped:
        refuse(
            "unsaved_work",
            f"The stopped container {printable(stopped[0])} would be deleted. Save its work and remove it before retrying.",
        )
    if complete is not True:
        refuse(
            "unsaved_unknown",
            "The stopped container check was incomplete. Inspect the container service before retrying.",
        )


def before_discard(manager, worker, row, item):
    if item.get("retained") is True:
        from .compute_replace_finish import last_look

        note = row["compute"].get("replacement_old") or {}
        if (
            worker != item["handle"]
            or not note.get("new_disk")
            or note.get("id") != item["id"]
            or note.get("disk") != item["disk"]
            or note.get("new") != work.candidate(item)
            or note.get("new_disk") != item["candidates"][item["winner"]]["disk"]
        ):
            refuse("replacement_disk_changed", "The retained disks changed. Inspect compute list.")
        holdings(manager, row, note["files"], kept=True)
        work.workspace_idle(manager, note, sessions=True)
        _, only, _, seen = last_look(manager, worker, ending=False, after_handover=True)
        if only:
            paths = ["/workspace/" + path for path in seen["changed_paths"]]
            raise BridgeError(
                "The previous machine holds unverified work. Check compute list.",
                code="saved_source_changed",
                details={"changed_paths": paths, "changed_more": 0},
            )
        work.workspace_idle(manager, note, sessions=True)
        return
    if worker != item["handle"] or row["compute"].get("replacement_retire") != item["id"]:
        refuse("replacement_disk_changed", "The retired generation no longer matches its receipt.")
    dest = manager.record(work.candidate(item)) or {}
    if dest.get("state") != "running" or dest.get("compute", {}).get("replacement_receipt") != item["id"]:
        refuse("replacement_disk_changed", "The candidate is no longer the recorded replacement.")
    from . import compute_replace_tailnet

    require_fit(dest["compute"])
    compute_replace_tailnet.verify(manager, item)
    if (row["compute"].get("guest_node") or {}).get("device_ref") != (item.get("tailnet") or {}).get("device"):
        refuse("conflict", "The source enrollment changed. Inspect the device before retirement.")
    eligible(row["compute"])
    door = row["compute"].get("replacement_door")
    if row["compute"].get("group") or door is not None and not door.get("withdrawn"):
        refuse("replacement_unverified", "The old door has no withdrawal receipt. Resume the replacement.")
    confirm_group(manager, item)
    if setup_digest(row["compute"]) != item.get("setup"):
        refuse("setup_unverified", "The source setup changed during retirement.")
    try:
        found = compute_unsaved.look(manager, row, list(item["files"]))
    except compute_unsaved.Undecided as exc:
        raise BridgeError("The final source scan was inconclusive.", code="unsaved_unknown") from exc
    if not found["complete"] or found["repositories"] or found["data"] or found.get("unfinished_jobs"):
        refuse("unsaved_work", "The final scan found work outside the verified copy.")
    holdings(manager, row, item["files"])
    work.workspace_idle(manager, item)
    work.verify(manager, item)
    if "outside_at_handover" in item:
        from . import compute_replace_left as left

        outside = left.look(manager, worker, work.candidate(item))
        require_outside_scan(outside)
        if set(outside["fingerprints"]) - set(item["outside_at_handover"]):
            refuse(
                "saved_source_changed",
                "Files outside /workspace changed after handover. Recover them from the previous disk before retrying.",
            )
    else:
        check_stopped(manager, worker)
    # Hashing a large tree can outlast a process starting on the guest.
    work.workspace_idle(manager, item)


def retire(manager, item):
    old = item["handle"]
    row = manager.record(old)
    if row is None:
        finish_target(manager, item)
        return
    if row["compute"].get("replacement_retire") != item["id"]:
        refuse("conflict", "The source retirement receipt changed. See both leases in dot_bridge compute list.")
    with ExitStack() as stack:
        if row["state"] == "running":
            stack.enter_context(compute_writers.activity(manager, old, "inspection", exclusive=True))
            with compute_writers.activity(manager, work.candidate(item), "inspection", exclusive=True):
                inspect(manager, item)
        report, code = compute_lifecycle.down(manager, old, lambda _: None, saved_source=saved_source(item))
        if code:
            raise BridgeError(
                report.get("detail") or "Retirement is unconfirmed. Resume the replacement.", code=report["reason"]
            )
    finish_target(manager, item)


def finish_target(manager, item):
    if manager.record(item["handle"]) is not None:
        refuse("cleanup_pending", "The source still has a lease record. Resume the replacement to confirm retirement.")

    if not released(manager, item):
        refuse(
            "cleanup_pending",
            "The source record is gone but this replacement has no confirmed release receipt. See both lease handles in dot_bridge compute list.",
        )

    release_target(manager, item)


def release_target(manager, item):
    from .compute_fleet_look import change

    def release(member):
        if member.get("replacement_receipt") != item["id"] or member.get("schema") not in (
            compute_draft.SCHEMA,
            *compute_draft.DESTINATION_SCHEMAS,
        ):
            refuse("conflict", "The replacement receipt changed. See dot_bridge compute list.")
        member["schema"] = compute_draft.SCHEMA

    change(manager, work.candidate(item), release)
