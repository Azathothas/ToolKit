# SPDX-License-Identifier: 0BSD
"""Profile inventory. Only local snapshots and read-only service methods are used."""

import base64
import hashlib
import json
import math
import os
import re
import shlex
import time
from collections import Counter
from functools import cache

from .fileio import read_shared
from .cloud_worker_env import (
    SHARE_PRIVATE,
    ConfigService,
    _field,
    _pending_record,
    _publication_exit,
    _snapshot_pending,
    compute_journals,
    configured_uses,
    is_ready,
    publication_state,
    publication_way,
    publishing_facts,
    publishing_text,
    read_selection,
)
from .compute_errors import ConfirmedRefusal
from .container_lock import ContainerLock, compute_root, workspace_root
from .dots_workers import worker_key
from .env_access import Environments, cleanup_report, create_unknown
from .errors import BridgeError
from .fork_ledger import ForkLedger
from .gateway import _saved_settings
from .install_mcp import launcher_command
from .profiles import _pool_entries, validate_pool_name
from .slot_holders import holder as slot_holder
from .slot_holders import reservation_facts, holder_profile, profile_holder, shared_holder, unknown_holder
from .status import _local_record
from .worker_plane import WorkerRegistry, _parse_registry, key_hash, managed_worker_block, standalone_blocks_managed


def _display_command(argv):
    if os.name != "nt":
        return dict(action=shlex.join(argv), action_shell="sh")
    # Windows drive and share roots end in a backslash. A final dot names the same
    # directory and keeps a quoted backslash from consuming the closing quote in native argv.
    argv = [word + "." if word.endswith("\\") else word for word in argv]
    plain = re.compile(r"[a-zA-Z0-9_./:-]+").fullmatch
    powershell = " ".join(
        word if plain(word) else "'" + re.sub(r"['\u2018-\u201b]", lambda m: "'" + m[0], word) + "'" for word in argv
    )
    if not plain(argv[0]):
        powershell = "& " + powershell
    if any(any(ch in word for ch in '%!"\r\n') for word in argv):
        # cmd expands percent variables even inside double quotes. Keep these literals in PowerShell.
        encoded = base64.b64encode(powershell.encode("utf-16-le")).decode("ascii")
        cmd = "powershell.exe -NoProfile -EncodedCommand " + encoded
    else:
        cmd = " ".join(word if plain(word) else '"' + word + '"' for word in argv)
    return dict(action=powershell, action_shell="powershell", action_cmd=cmd)


def _lease_status(manager, handle, lease):
    from .compute_admission import AdmissionEvidence, authority_check

    with authority_check(manager, handle, lease, locked=False):
        status = manager.service.status(lease["environment_id"], timeout=10)
    if "admission" in lease.get("compute", {}) and status.get("phase") == "deleted":
        refusal = ConfirmedRefusal("Original compute draft was deleted.")
        AdmissionEvidence.failed(lease["compute"], refusal).commit_read(manager, handle, lease)
    return status


def _configuration_ownership(manager, handle, lease, configs):
    """Whether a listing says that this lease is not ours any more. That ends its stored proof."""
    from .compute_admission import AdmissionEvidence
    from .compute_draft import check_binding, field, require

    config, env, draft = (lease.get(k) for k in ("environment_config_id", "environment_id", "draft_id"))
    version = lease["compute"]["publication"].get("version")
    for cfg in configs:
        if cfg.get("id") != config:
            continue
        try:
            require(
                field(cfg, "is_owner", True) is True and field(cfg, "share_settings", SHARE_PRIVATE) == SHARE_PRIVATE,
                "Configuration ownership changed.",
            )
            # A new revision, or the draft of another machine, says nothing about this machine.
            current = cfg.get("draft")
            if current is not None and field(current, "id") == draft:
                check_binding(cfg, config, env, draft)
                check_binding(current, config, env, draft)
                require(field(current, "base_version_id", version) == version, "Configuration draft changed.")
        except BridgeError as refusal:
            AdmissionEvidence.failed(lease["compute"], refusal).commit_read(manager, handle, lease)
            return True
    return False


EXTERNAL_LEASE = "leased by another program, not managed here"
NOT_OURS = "No lease of this profile holds it. compute up can use the configuration when its holder has ended."


def _published_drafts(home, root, read):
    """The configurations that this profile published, by the folder of their draft reservation.

    `compute up` can start only these here. The name says which one a reservation or a pause blocks."""
    published = read(
        "publications", lambda: _local_record(home / ".dot_bridge" / "cloud-readiness.json").get("publications"), None
    )
    return {
        ContainerLock.compute(root, config).dir.name: {"configuration": receipt["name"]} if receipt.get("name") else {}
        for config, receipt in sorted((published if isinstance(published, dict) else {}).items())
        if isinstance(receipt, dict)
    }


def _paused_drafts(workspace, published, shown, read):
    """The local pauses that stand in the way of `compute up`. A held reservation has its own row already."""
    for name, facts in published.items():
        folder = workspace / name
        if name in shown or folder.is_symlink():
            continue
        left = read("local draft cooldown", ContainerLock(folder, durable=True).cooldown_left, 0)
        if not left:
            continue
        yield dict(
            name=name[:14],
            state="cooldown",
            source="local draft reservation",
            **facts,
            retry_after_s=math.ceil(left),
            reason="The bridge waits on this PC after the service refused capacity. It ends by itself and is not a "
            "limit of the service.",
        )


def inventory(home, backend, asb, *, offline=False, configurations_only=False):
    root = home / ".dot_bridge"
    rows = []
    errors = {}
    error_classes = {}
    sign_in = {}
    contacts = {}
    from .compute_disturbance import contract_findings, contract_summary, detect, kind

    def read(source, load, default):
        try:
            return load()
        except Exception as exc:
            from .compute_errors import classify_failure

            if source.startswith("lease "):
                contacts[source[6:]] = kind(exc)
            error_classes[source] = classify_failure(exc, scope="inventory").value
            errors[source] = getattr(exc, "code", "unreadable")
            if errors[source] == "reauth_required":
                sign_in["sign_in"] = str(exc)
            return default

    launcher = launcher_command()

    @cache
    def timer_state(home):
        from .compute_autostart import state

        return state(home)

    def entry(kind, name, state, command=None, **extra):
        argv = [launcher, "--codex-home", str(home), *command] if command else None
        row = dict(kind=kind, name=name, state=state, action=None, action_argv=argv, **extra)
        rows.append(row)
        return row

    manager = Environments(home, backend, asb)

    def lease_version():
        # Registry writers replace the map. A live status check can itself invalidate admission.
        try:
            info = manager.path.stat()
        except (AttributeError, OSError):
            return None
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size

    version = lease_version()
    leases = read("leases", lambda: manager.records(errors=errors), {})
    account = read("account_slot", lambda: compute_root(home, asb), None)
    if not offline and account:
        from .reservations import reconcile

        # A previous call may have committed a local release just before a cut.
        pending = {key: row for key, row in leases.items() if row.get("slot_release")}
        reconcile(
            manager,
            account,
            workers_only=not pending,
            leases=pending,
            ask=not configurations_only,
            listing=True,
        )
        if configurations_only and version != lease_version():
            leases = read("leases", lambda: manager.records(errors=errors), {})

    from .reservations import account_warnings

    from .compute_record import env_names

    ended = None
    if not configurations_only and ((names := env_names(home)) is None or "ended" in names):
        from .compute_revive import Listing

        ended = Listing(manager, account, leases, offline=offline)

    receipts_here = set()

    def add_configurations():
        selection = read("profile selection", lambda: read_selection(home), None)
        pending = read("snapshot journal", lambda: _pending_record(_snapshot_pending(home)), {})
        local_ids = {
            lease.get("environment_config_id")
            for lease in leases.values()
            if account and lease.get("account") == account.name
        }
        from .compute_configurations import published

        receipts = set(read("profile publications", lambda: published(manager), {}).values()) if account else set()
        local_ids.update(receipts)
        selected_id = selection
        local_ids.add(pending.get("config"))
        samples = leases
        if version is None or version != lease_version() or "leases" in errors:
            samples = read("leases", lambda: manager.records(errors=errors), {})
        candidates = {
            handle: lease
            for handle, lease in samples.items()
            if account
            and lease.get("account") == account.name
            and "admission" in lease.get("compute", {})
            and lease.get("environment_config_id")
        }

        def observe(page):
            for handle, lease in tuple(candidates.items()):
                if read(
                    "configuration ownership " + handle,
                    lambda handle=handle, lease=lease: _configuration_ownership(manager, handle, lease, page),
                    False,
                ):
                    del candidates[handle]

        configs = read("configurations", lambda: ConfigService(asb).list(on_page=observe), [])
        observe(configs)
        owned_matches = [
            cfg for cfg in configs if selection and selection == cfg.get("name") and _field(cfg, "is_owner") is True
        ]
        if len(owned_matches) == 1 and not any(cfg.get("id") == selection for cfg in configs):
            selected_id = owned_matches[0].get("id")
        local_ids.add(selected_id)
        # configuration list only: the profile also uses its defaults and the configurations of its forks.
        uses = configured_uses() if configurations_only else {}
        for name, _, record in compute_journals(home) if configurations_only else ():
            uses[record.get("config") or name] = "A snapshot of it is pending."
        unknown = bool(errors)
        for handle, lease in leases.items() if configurations_only and account else ():
            if lease.get("account") != account.name:
                continue
            ident = lease.get("environment_config_id") or lease.get("fork_config_id")
            source = str((lease.get("configuration") or {}).get("source"))
            if ident:
                uses[ident] = f"Lease {handle} is on record ({lease.get('state') or 'unverified'})."
            elif source != "default:named" and not source.endswith(":base"):
                unknown = True
        images, program = {}, None
        if receipts:
            from .compute_guest_bake import Program, older_image

            history = read("publications", lambda: _pending_record(home / ".dot_bridge" / "cloud-readiness.json"), {})
            published_here = history.get("publications")
            images = published_here if isinstance(published_here, dict) else {}
            program = Program()
        for cfg in configs:
            if _field(cfg, "is_owner") is not True:
                continue
            ident = cfg.get("id")
            recorded = isinstance(ident, str) and bool(ident) and ident in local_ids
            use = next((uses[k] for k in (ident, cfg.get("name")) if isinstance(k, str) and k in uses), None)
            linked = recorded or bool(use)
            if not linked and not configurations_only:
                continue
            name = cfg.get("name") or "(unnamed)"
            selected = recorded and ident == selected_id
            making = account and read(
                "configuration publication",
                lambda name=name, ident=ident: publication_state(asb, home, name, ident, receipt=ident in receipts),
                None,
            )
            if not use and recorded:
                use = "It stays until you delete it. Run dot_bridge configuration delete with its name."
            elif not use and unknown:
                use = "Unknown. A local record is unreadable or a lease does not name its configuration."
            state = "ready" if is_ready(cfg) else "present"
            command, effect = (["configuration", "select", "default"], "Clear selection") if selected else (None, None)
            extra = {}
            if ident in receipts and isinstance(images.get(ident), dict):
                receipts_here.add(ident)
                if older := older_image(images[ident], program):
                    extra["guest_image"] = older
            if making:
                state, found = making
                linked = True
                if state == "publishing":
                    use, extra = publishing_text(name, found), {"publishing": publishing_facts(name, found)}
                elif _publication_exit(found, home)[1]:
                    use = "Its image is not finished, and no command makes it now. Run the action of this row to finish it."
                    command, effect = ["configuration", *publication_way(name)], "Finish the image"
            entry(
                "configuration",
                name,
                state,
                command,
                linked=True if linked else None if unknown else False,
                selected=selected,
                action_effect=effect,
                reason=use or "No lease, selection, default or pending snapshot of this profile uses it.",
                **extra,
            )

    if configurations_only:
        add_configurations()
        for row in rows:
            if row["action_argv"]:
                row.update(_display_command(row["action_argv"]))
        marks = Counter(row["linked"] for row in rows)
        if "configurations" in errors:
            summary = "The configuration listing of the service could not be read."
        else:
            summary = f"{marks[True]} linked, {marks[False]} more owned at the service."
            if marks[None]:
                summary += f" {marks[None]} with an unknown link."
        older = {row["name"]: row["guest_image"] for row in rows if "guest_image" in row}
        images = {}
        if older:
            from .compute_guest_bake import count_older, older_images_text

            found = count_older(older, len(receipts_here))
            argv = [launcher, "--codex-home", str(home), "configuration", "update", "--compute-configuration"]
            first = (found["refused"] or found["names"])[0]
            images = {"older_images": {**found, "update_argv": [*argv, first]}}
            summary += " " + older_images_text(found, lambda name: _display_command([*argv, name])["action"])
        return dict(
            status="partial" if errors else "complete",
            summary=summary,
            configurations=rows,
            count=len(rows),
            linked_count=marks[True],
            unlinked_count=marks[False],
            unknown_link_count=marks[None],
            errors=errors,
            error_classes=error_classes,
            **images,
            **account_warnings(manager, account, leases),
            **sign_in,
        )

    bindings = {}
    agents = {}
    unconfirmed_generations = set()
    named_slots = {}
    for path in sorted((root / "agents").glob("*.json")):
        if not re.fullmatch(r"[a-f0-9]{64}", path.stem) or path.is_symlink():
            continue
        record = read("agent journal", lambda path=path: _local_record(path), {})
        name = record.get("name")
        generation = record.get("id")
        if not isinstance(name, str) or hashlib.sha256(name.encode()).hexdigest() != path.stem or not generation:
            continue
        if record.get("status") == "closed":
            continue
        close = dict(tool="worker_close", arguments=dict(name=name, expected_generation_id=generation))
        action = "worker_close(" + json.dumps(close["arguments"], separators=(",", ":")) + ")"
        agent = entry(
            "agent", name, record.get("status", "unverified"), source="MCP generation", reason="Profile agent journal."
        )
        agent.update(action=action, action_tool=close)
        if record.get("slot_id") and record.get("slot_owner"):
            named_slots[name, generation, record["slot_id"], record["slot_owner"]] = agent
        for member in record.get("helpers", ()):
            agents[key_hash(worker_key(record, member))] = agent

    def registry_snapshot():
        path = WorkerRegistry(root / "workers").path
        try:
            return _parse_registry(read_shared(path))
        except FileNotFoundError:
            backup = path.with_suffix(".json.bak")
            return _parse_registry(read_shared(backup)) if backup.exists() else {}

    registry = read("workers", registry_snapshot, {})
    warnings = account_warnings(manager, account, leases, registry)

    prefixes = Counter(key[:12] for key in registry)
    for key, worker in registry.items():
        if not re.fullmatch("[a-f0-9]{64}", key) or not isinstance(worker, dict):
            errors["workers"] = "invalid_registry"
            continue
        if worker.get("status") in ("closed", "archived") and worker.get("container") in (
            None,
            "stopped",
            "not_provisioned",
        ):
            continue
        handle = key[:12] if prefixes[key[:12]] == 1 else key
        action = ["dot-worker", "close", handle]
        item = entry(
            "worker",
            handle,
            worker.get("status") or "unverified",
            action,
            source="profile registry",
            strategy=worker.get("strategy"),
            route=worker.get("route"),
        )
        if item["state"] == "unverified":
            item["reason"] = "Missing worker status."
        if (
            worker.get("compute_account")
            and account
            and (
                worker["compute_account"] != account.name
                or any(item["holder"]["handle"] == key[:12] for item in warnings.get("previous_reservations", ()))
            )
        ):
            item.update(
                action_argv=None, reason="Worker belongs to a previous sign-in. Run dot_bridge compute reservations."
            )
        elif not offline and not worker.get("slot_release") and (thread := worker.get("thread_id")):
            reply = read("worker " + handle, lambda: asb.read_thread(thread), {})
            info = reply.get("thread") if isinstance(reply, dict) else None
            if isinstance(info, dict) and info.get("id") == thread:
                item["remote_state"] = "archived" if info.get("archived") else "present"
            else:
                errors.setdefault("worker " + handle, "thread_binding_unconfirmed")
                if key in agents:
                    unconfirmed_generations.add(agents[key]["action_tool"]["arguments"]["expected_generation_id"])
                item.update(
                    remote_state="unverified",
                    complete=False,
                    action_argv=None,
                    reason="Thread lookup did not confirm this binding.",
                )
        if item["action_argv"] and (agent := agents.get(key)):
            item.update(action=agent["action"], action_tool=agent["action_tool"], action_argv=None)
        bindings[key] = item
        if worker.get("strategy") in ("fork", "fork_full") or worker.get("origin") == "fork":
            fork = entry(
                "fork",
                handle,
                item["state"],
                source="worker binding",
                worker=handle,
                **{k: item[k] for k in ("remote_state", "reason") if k in item},
            )

            fork.update({k: item[k] for k in ("action", "action_argv", "action_tool", "complete") if k in item})

    journal = read("fork journal", ForkLedger(root / "workers", time.time)._load, {})
    for ref, attempt in journal.get("uncertain", {}).items():
        if attempt.get("state") not in ("open", "unknown", "ambiguous"):
            continue
        reservation = attempt.get("reservation") or {}
        key = reservation.get("worker")
        worker = registry.get(key, {})
        bound = (
            bindings.get(key)
            if (
                account
                and reservation.get("compute_owner")
                and reservation.get("compute_owner") == worker.get("compute_owner")
                and reservation.get("compute_account") == worker.get("compute_account") == account.name
                and not worker.get("compute_released")
            )
            else None
        )
        attempt_row = entry("fork_attempt", ref, attempt["state"], reason="Fork admission is unresolved.")
        if bound:
            attempt_row.update({k: bound[k] for k in ("action", "action_argv", "action_tool") if k in bound})
        else:
            attempt_row["reason"] = (
                "Nobody confirmed this fork. dot_bridge dot-worker gc checks it again. Add --dry-run to list it there."
            )
    from .compute_replace_plan import pending_clone_notice

    clone_lookup = cache(pending_clone_notice)
    profile = holder_profile(home) if leases else None
    from .compute_lifecycle import profile_lead
    from .compute_maintenance import living, waiting_launcher
    from .compute_switch import is_off

    # Once for all leases: no lease asks again for what is the same for each of them.
    runs, waiting = living(home), cache(waiting_launcher)
    setting, names = (profile_lead(home), env_names(home)) if leases else (None, None)
    folder, off = str(home.resolve()), is_off(home)
    for handle, lease in leases.items():
        state = lease.get("state") or "unverified"
        command = ["env", "stop", "--worker", handle]
        if lease.get("owner"):
            command += ["--recover"]
        elif isinstance(lease.get("compute"), dict):
            command = ["compute", "down", handle]  # It asks before it ends work that exists only there.
        if state == "cleanup_pending" or create_unknown(lease):
            command = ["env", "gc", "--recheck", handle]
        elif state == "unverified_stopped":
            command = ["env", "gc", "--forget", handle]
        custody = {}
        if lease.get("owner") and state == "running":
            custody = dict(
                action_tool=dict(tool="env_stop", arguments=dict(worker=handle)),
                action_condition="CLI recovery requires owner exit. Use env_stop in the owning MCP session.",
            )
        external = state == "running" and not lease.get("snapshot") and not isinstance(lease.get("compute"), dict)
        if external:
            command = ["env", "status", "--worker", handle]
            custody = {"managed_here": False}
        item = entry(
            "lease",
            handle,
            state,
            command,
            lease_class="build_draft" if lease.get("snapshot") else lease["mode"],
            source="profile journal",
            **custody,
        )
        if isinstance(lease.get("compute"), dict) and lease["compute"].get("class") == "dot_draft":
            from .compute_draft import other_build
            from .compute_lifecycle import projection

            view = read(
                "record " + handle,
                lambda handle=handle, lease=lease: projection(
                    home,
                    handle,
                    lease,
                    launcher=launcher,
                    timer_state=timer_state,
                    holder_profile=profile,
                    living=runs,
                    setting=setting,
                    names=names,
                    waiting=waiting,
                    folder=folder,
                    off=off,
                    clone_lookup=clone_lookup,
                ),
                None,
            )
            item["profile"] = profile or "current"
            if view is not None:
                item["compute"] = view
            else:  # A damaged value costs only the facts of this lease, not the list of all others.
                item["reason"] = "A value in the record of this lease could not be read."
            if other_build(lease):
                command = None
                item.update(action_argv=None, reason="Made by another build of dot_bridge. Manage it with that build.")
        if state == "unverified":
            item["reason"] = "Lease journal omitted state."
        elif create_unknown(lease):
            item["reason"] = cleanup_report(lease, handle)["recovery"]
        phase = lease.get("last_phase")
        current = False
        if (
            not offline
            and not item.get("compute", {}).get("quiet_until")
            and lease.get("environment_id")
            and account
            and lease.get("account") == account.name
            and lease.get("member_digest") in (None, account.parent.name)
        ):
            status = read(
                "lease " + handle, lambda handle=handle, lease=lease: _lease_status(manager, handle, lease), {}
            )
            contacts.setdefault(handle, None)
            if status.get("phase") == "deleted" and not status.get("inferred"):
                from .reservations import observed_deleted

                if observed_deleted(manager, account, handle, lease):
                    leases[handle] = dict(lease, reservation_released=True, state="unverified_stopped")
                    item.update(state="released", action_argv=None)
                    command = None
            current = bool(status.get("phase"))
            phase = status.get("phase") or phase
        evidence = "live" if current else "last_known" if phase else "unverified"
        why = (
            {}
            if current
            else dict(reason="Offline snapshot." if offline else "No current matching environment observation.")
        )
        if external:
            why["reason"] = " ".join(filter(None, (EXTERNAL_LEASE, why.get("reason"))))
            item["reason"] = EXTERNAL_LEASE
        if "compute" in item:
            why["compute"] = item["compute"]
        env = entry("environment", handle, phase or "unverified", command, source=evidence, **why, **custody)
        entry(lease["mode"], handle, env["state"], command, source=evidence, **why, **custody)
        bindings[handle] = env

    def slot(scope, lock):
        if lock is None:
            entry("slot", scope, "unverified", reason="Cannot identify this profile's compute account.")
            return
        holder = read(scope + " reservation", lock.holder, None)
        cooldown = read(scope + " cooldown", lock.cooldown_left, None)
        if scope + " reservation" in errors or cooldown is None:
            entry("slot", scope, "unverified", reason="Reservation or cooldown record could not be read.")
        elif holder:
            key = holder.get("worker")
            session = holder.get("session")
            owned = None
            if scope == "profile":
                owned = named_slots.get((key, holder.get("generation_id"), holder.get("slot_id"), session))
            lease = leases.get(key, {})
            worker = registry.get(key, {})
            if key == session and lease and not lease.get("reservation_released"):
                if (scope == "profile" and "account" not in lease) or (
                    scope == "account" and lease.get("account") == account.name and lease.get("mode") == "fork"
                ):
                    owned = bindings.get(key)
            elif (
                scope == "account"
                and session
                and worker.get("compute_owner") == session
                and worker.get("compute_account") == account.name
                and not worker.get("compute_released")
            ):
                owned = bindings.get(key)
                if (
                    key in agents
                    and holder.get("generation_id") != agents[key]["action_tool"]["arguments"]["expected_generation_id"]
                ):
                    owned = None
            item = entry(
                "slot",
                scope,
                holder.get("state") or "held",
                source="reservation",
                holder=profile_holder(home, holder) if scope == "profile" else shared_holder(home, lock.dir, holder),
                reason="Held by a profile binding." if owned else "No matching owner in this profile.",
            )
            item.update(reservation_facts(home, lock, holder, item["holder"]))
            if scope == "account":
                item["reservation_command"] = (
                    item["inspect_command"]
                    if "--profile" in item["inspect_command"]
                    else "dot_bridge compute reservations"
                )
            if owned:
                item.update(action=owned["action"], action_argv=owned["action_argv"], owner=owned["name"])
                if owned.get("action_tool"):
                    item["action_tool"] = owned["action_tool"]
                item["owner_state"] = owned.get("remote_state", owned["state"])
        elif scope == "account" and (worker := managed_worker_block(registry)):
            keys = [k for k in registry if k.startswith(worker["holder"])]
            bound = bindings.get(keys[0], {}) if len(keys) == 1 else {}
            item = entry("slot", scope, worker["state"], source="managed worker registry", reason=worker["reason"])
            item["holder"] = (
                slot_holder(home, keys[0], "worker", profile=profile) if len(keys) == 1 else unknown_holder()
            )
            item.update({k: bound[k] for k in ("action", "action_argv", "action_tool", "remote_state") if k in bound})
        elif scope == "account" and (
            lease_handle := next(
                (
                    h
                    for h, lease in leases.items()
                    if lease.get("mode") == "fork"
                    and lease.get("account") == account.name
                    and standalone_blocks_managed(lease)
                    and not lease.get("reservation_released")
                ),
                None,
            )
        ):
            bound = bindings[lease_handle]
            item = entry("slot", scope, "held", source="standalone fork lease", owner_state=bound["state"])
            item.update(
                action=bound["action"],
                action_argv=bound["action_argv"],
                holder=slot_holder(home, lease_handle, "fork", profile=profile),
            )
        elif scope == "account" and (
            blocking := next((h for h, v in leases.items() if standalone_blocks_managed(v)), None)
        ):
            lease = leases[blocking]
            entry(
                "slot",
                scope,
                "held",
                source="standalone lease",
                reason="Standalone lease blocks managed startup.",
                holder=unknown_holder()
                if lease.get("reservation_released")
                else slot_holder(home, blocking, lease["mode"], profile=profile),
            )
        elif failed := [k for k in ("workers", "leases") if k in errors]:
            entry("slot", scope, "unverified", reason="Could not verify " + ", ".join(failed) + ".")
        else:
            entry("slot", scope, "cooldown" if cooldown else "free", source="reservation", retry_after_s=cooldown)

    slot("profile", manager.legacy_slot)
    slot("account", ContainerLock.compute(account) if account else None)
    if account:
        published = _published_drafts(home, account, read)
        shown = set()
        workspace = workspace_root(account)
        folders = read("draft reservations", lambda: sorted(workspace.glob("draft-*")), [])
        for folder in folders:
            if not re.fullmatch("draft-[0-9a-f]{64}", folder.name) or folder.is_symlink() or folder.resolve() != folder:
                continue
            lock = ContainerLock(folder, durable=True)
            held = read("local draft reservation", lock.holder, None)
            if not held:
                continue
            shown.add(folder.name)
            label = shared_holder(home, folder, held, member_root=account)
            if label["handle"] and manager._matches_draft(lock.dir, held, leases):
                bound = bindings[held["worker"]]
                item = entry(
                    "slot",
                    lock.dir.name[:14],
                    held.get("state") or "held",
                    source="profile draft reservation",
                    holder=label,
                    owner_state=bound["state"],
                )
                item.update({k: bound[k] for k in ("action", "action_argv", "action_tool") if k in bound})
            else:
                item = entry(
                    "slot",
                    lock.dir.name[:14] if label["handle"] else "draft",
                    held.get("state") or "held",
                    source="draft reservation",
                    holder=label,
                )
                if lock.dir.name in published:
                    item.update(published[lock.dir.name], managed_here=False, reason=EXTERNAL_LEASE + ". " + NOT_OURS)
            item.update(
                reservation_facts(home, lock, held, label), reservation_command="dot_bridge compute reservations"
            )
        for paused in _paused_drafts(workspace, published, shown, read):
            entry("slot", **paused)
    pools = read("gateway_pools", lambda: _pool_entries(root / "dot-pools.json", creating=True), [])
    settings = read("gateway selection", lambda: _saved_settings(home), {}) if pools else {}
    for pool in pools:
        name = pool.get("id") if isinstance(pool, dict) else None
        if not isinstance(name, str) or not read(
            "pool name", lambda name=name: validate_pool_name(name) or True, False
        ):
            continue
        selected = name.casefold() == (settings.get("dot_pool") or "").casefold()
        command = ["gateway", "configure", "--no-dot-pool"] if selected else ["pool", "remove", name]
        entry(
            "gateway_pool",
            name,
            "configured",
            command if "gateway selection" not in errors else None,
            selected=selected,
            member_count=len(pool.get("members", [])),
        )
    if not offline:
        add_configurations()
    again = ended.running() if ended else []
    for handle, name in again:
        entry(
            "ended_machine",
            handle,
            "running_again",
            ["compute", "down", handle],
            reason=f"The machine of the ended lease {name} runs again and costs. compute down {handle} ends it.",
        )
    for row in rows:
        control = row.get("action_tool", {})
        if control.get("arguments", {}).get("expected_generation_id") in unconfirmed_generations:
            row.update(action=None, action_argv=None, complete=False, reason="Worker thread binding unconfirmed.")
            row.pop("action_tool", None)
        if argv := row["action_argv"]:
            row.update(_display_command(argv))
    incident, affected = (
        detect(leases, contacts, offline=offline or not contacts) if not configurations_only else ({}, set())
    )
    findings = contract_findings(leases) if not configurations_only else {}
    for item in rows:
        if item["kind"] == "lease" and (finding := findings.get(leases.get(item["name"], {}).get("account"))):
            item["service_drift"] = finding
        if item["kind"] == "lease" and item["name"] in affected:
            item["service_unreachable"] = True
    return dict(
        **incident,
        **warnings,
        **contract_summary(rows),
        status="partial" if offline or errors else "complete",
        coverage=dict(
            requested="offline" if offline else "live",
            skipped_resource_classes=["configuration"] if offline else [],
            skipped_observations=["live worker history", "live environment status"] if offline else [],
        ),
        resources=rows,
        errors=errors,
        error_classes=error_classes,
        **sign_in,
        **(
            {"warning": "Machines of ended leases run again and cost: " + ", ".join(h for h, _ in again)}
            if again
            else {}
        ),
        configurations_source="skipped_offline" if offline else "profile-linked service configurations",
    )
