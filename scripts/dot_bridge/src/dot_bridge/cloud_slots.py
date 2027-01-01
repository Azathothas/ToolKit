# SPDX-License-Identifier: 0BSD
"""The worker configurations after they were made: update the setup of the numbered ones, delete one for good.

Each configuration is one draft slot. An update writes the setup of this version and builds a snapshot of it, one
configuration after the other. A break costs only the running build: the next call finishes it and goes on.

A machine can run on a configuration that another computer of the account started, and the service does not show it. So
only a configuration that this computer made itself is changed, and only after a question that names this risk. For any
other one the user has to say that nobody uses it (--not-in-use). Everything else that speaks against it still counts.
"""

import json
import re
import time
from dataclasses import replace

import httpx
from filelock import Timeout

from .profile_locks import FileLock
from .profile_paths import make_directory
from . import __version__
from .cloud_worker_env import (
    COMPUTE_CONFIG_NAME,
    CONFIG_NAME,
    IMAGE_MINUTES,
    LINE_WAIT_S,
    OFFLINE_CONFIG_NAME,
    CloudEnvConfigError,
    ConfigService,
    _field,
    _identity_error,
    _pending_record,
    remove_pending,
    _slot_busy,
    _snapshot_pending,
    _some,
    _update_snapshot,
    _upgrade_revision,
    _why_unusable,
    _write_journal,
    build_spec,
    clear_resolution_cache,
    compute_config_name,
    config_view,
    configured_uses,
    made_here,
    name_update_error,
    numbered_config_name,
    publication_lock,
    read_selection,
    verify,
)
from .slot_holders import reservation_info, reservation_text, draft_description
from .container_lock import ContainerLock, compute_root, draft_mutex, workspace_root
from .compute_draft import absent
from .fork_ledger import epoch_of
from .errors import AsbRpcError, BridgeError, CloudEnvBusyError, ValidationError
from .upstream import check_status, request_deadline, require_identity
from .worker_plane import WorkerRegistry, short_hash

BUILD_TIME = f"usually {IMAGE_MINUTES} minutes"
NO_RECORD = (
    "this computer has no record that it made it, and the service does not say whether another computer runs a machine "
    "on it"
)
UNSEEN = "The service does not say whether another computer runs a machine there. Such a machine"
UPDATE = "dot_bridge configuration pool update"
DELETE = "dot_bridge configuration delete"
NEEDS_CONFIRMATION = 11
# They need --default-configuration in `delete`. The next worker or machine makes them again.
DEFAULTS = {CONFIG_NAME: "worker", OFFLINE_CONFIG_NAME: "offline worker", COMPUTE_CONFIG_NAME: "compute"}


def _owned(service):
    """The configurations of this account. One that others shared with it is never listed here."""
    return [cfg for cfg in service.list() if not _identity_error(cfg)]


def _call(command, names, *options):
    return " ".join([command, *(json.dumps(name) for name in names), *options])


def _without_record(command, rows, *options):
    """What helps with the configurations that this computer has no record of, or None."""
    if names := [row["name"] for row in rows if row.get("reason") == NO_RECORD]:
        return (
            f"If you know that no other computer runs a machine on it, run {_call(command, names, *options)} "
            "--not-in-use. Without that it stays as it is and usable."
        )


def _order(name):
    return int(re.search(r"[0-9]+$", name)[0]) if re.search(r"[0-9]+$", name) else 0, name


def _shown(cfg):
    """The machine that the service itself shows. If it shows none, one can run all the same."""
    if _field(cfg, "draft") is not None:
        return "has a draft"
    return "has a machine" if _field(cfg, "environment_id") or _field(cfg, "thread_id") else None


def _decide(asb, home, cfg, spec, not_in_use=False):
    """What an update does with this configuration: (action, reason, revision that the update is bound to)."""
    pending = _snapshot_pending(home, spec.name)
    journal = _pending_record(pending)
    # The journal is found by the name, which a later configuration can have too. Then it says nothing about this one.
    foreign = journal.get("config") not in (None, cfg["id"])
    if foreign:
        journal = {}
    current = verify(cfg, spec)["ok"]
    # This computer has already written the new setup to this configuration. Only the end of its build is missing.
    begun = journal.get("config") == cfg["id"] and (journal.get("generation") or current)
    done = current and (foreign or not pending.exists())
    if not (begun or done or not_in_use or made_here(asb, home, cfg["id"]).exists()):
        # Only if the word of the user would change something. Else the other reason is the one that helps.
        action, reason, _ = _decide(asb, home, cfg, spec, not_in_use=True)
        return "skip", NO_RECORD if action == "update" else reason, None
    if journal.get("generation"):
        return "update", "finishes a build that has begun", None
    if shown := _shown(cfg):
        return "skip", shown, None
    if _slot_busy(asb, home, cfg, cfg["id"]):
        held = (ContainerLock.compute(compute_root(home, asb), cfg["id"]).holder() or {}).get("worker")
        who = f"the lease {held}" if held else "a lease"
        return (
            "skip",
            f"{who} on this computer holds it. dot_bridge env gc checks unfinished leases. "
            + draft_description(home, asb, cfg["id"]),
            None,
        )
    if done:
        return "current", "has the setup of this version", None
    if foreign:
        reason = (
            "a build of an earlier configuration with this name is not finished. If that one is gone, delete the file"
        )
        return "skip", f"{reason} {pending}", None
    if revision := _upgrade_revision(cfg, spec, rebake=current):
        return "update", "repeats a build that was stopped" if current else "has an older setup", revision
    reason = _why_unusable(cfg, spec, None) or "cannot be attributed to a version"
    return "skip", reason, None


def _finish_cleanup(asb, home, backend, idents):
    """The container of a stopped build can be gone by now. Then its slot is free for the next one."""
    from .env_access import Environments

    manager = Environments(home, backend, asb)
    for handle, row in manager.records().items():
        if row.get("environment_config_id") in idents and row.get("state") == "cleanup_pending":
            try:
                manager._recheck("lease", handle, row, force=True)
            except (BridgeError, Timeout, OSError):
                continue


def update(
    asb,
    home,
    names=(),
    *,
    backend=None,
    dry_run=False,
    yes=False,
    ask=None,
    timeout_s=1800.0,
    say=lambda text: None,
    not_in_use=False,
):
    """Give numbered configurations the setup of this version, after a question: the named ones, or every one with an
    older setup that this computer made and nothing uses. `not_in_use`: the user knows that no other computer runs a
    machine on the named ones. Returns (report, exit code)."""
    names = list(dict.fromkeys(names))
    if not_in_use and not names:
        raise ValidationError("Name the configurations that --not-in-use is about.")
    for name in names:
        if name == CONFIG_NAME:
            raise ValidationError(f"{name!r} is the default configuration. Run dot_bridge configuration update.")
        if not numbered_config_name(name):
            raise ValidationError(f"{name!r} is no numbered configuration such as 'dot-bridge vm-pool 2'.")
    service = ConfigService(asb)
    owned = [cfg for cfg in _owned(service) if numbered_config_name(cfg.get("name"))]
    found = [cfg["name"] for cfg in owned]
    if missing := [name for name in names if name not in found]:
        raise CloudEnvConfigError(f"No numbered configuration of yours is named {_some(missing)}.")
    chosen = sorted((cfg for cfg in owned if not names or cfg["name"] in names), key=lambda cfg: _order(cfg["name"]))
    if not dry_run:
        _finish_cleanup(asb, home, backend, {cfg["id"] for cfg in chosen})
    rows = []
    for cfg in chosen:
        spec = replace(build_spec(), name=cfg["name"])
        if found.count(cfg["name"]) > 1:
            action, reason = "skip", "another configuration has the same name"
        else:
            action, reason, _ = _decide(asb, home, cfg, spec, not_in_use)
        rows.append({"name": cfg["name"], "action": action, "reason": reason})
    todo = [row for row in rows if row["action"] == "update"]
    report = {"dry_run": dry_run, "configurations": rows, "to_update": len(todo)}
    if todo:
        report.update(
            build_time=f"{BUILD_TIME} for each",
            warning=f"{UNSEEN} keeps the setup of its start. Releases before {__version__} cannot use a configuration "
            "after its update.",
        )
    if helps := _without_record(UPDATE, rows):
        report["suggested_action"] = helps
    if dry_run:
        return report, 0
    confirmed = _call(UPDATE, names, *(["--not-in-use"] if not_in_use else []), "--yes")
    if todo and not yes:
        if ask is None:
            return {**report, "status": "needs_confirmation", "next_call": confirmed}, NEEDS_CONFIRMATION
        listed = ", ".join(repr(row["name"]) for row in todo)
        if not ask(f"Update {listed}? Time: {report['build_time']}. {report['warning']}"):
            return {**report, "status": "declined", "detail": "Nothing was changed."}, 1
    by_name = {cfg["name"]: cfg["id"] for cfg in chosen}
    code = failures = 0
    for index, row in enumerate(todo, 1):
        name = row["name"]
        say(f"{index} of {len(todo)}: {name!r}, {BUILD_TIME}")
        started = time.monotonic()
        try:
            _update_one(asb, home, service, by_name[name], name, row, timeout_s, not_in_use)
        except KeyboardInterrupt:
            row.update(action="stopped", reason="The next call finishes this build.")
            code = 130
        except CloudEnvBusyError as exc:
            row.update(action="skip", reason=str(exc))
            if _pending_record(_snapshot_pending(home, name)).get("config") == by_name[name]:
                # The setup is written before the image is built, and only the build needs the slot.
                said = "Its new setup is written, so older releases cannot use it. Its image is not built yet"
                row.update(action="unfinished", reason=f"{said}: {exc} Run the same command again.")
                code = 1
        except (BridgeError, Timeout, OSError, httpx.HTTPError) as exc:
            exc = name_update_error(exc, name)
            row.update(action="failed", reason=str(exc), error_code=getattr(exc, "code", type(exc).__name__))
            code = 1
        row["seconds"] = round(time.monotonic() - started, 1)
        # One configuration that fails each time must not keep the others from their update.
        failures = failures + 1 if row["action"] == "failed" else 0
        if code == 130 or failures == 2:
            for later in todo[index:]:
                later.update(action="not started", reason="The run stopped before it.")
            break
    report["updated"] = sum(row["action"] == "updated" for row in rows)
    if code:
        report.update(status="stopped" if code == 130 else "failed", next_call=confirmed)
    elif names and any(row["action"] == "skip" for row in rows):
        code = 1
    return report, code


def _update_one(asb, home, service, ident, name, row, timeout_s, not_in_use=False):
    spec = replace(build_spec(), name=name)
    pending = _snapshot_pending(home, name)
    make_directory(pending.parent, parents=True, exist_ok=True)
    with (
        publication_lock(pending.parent / "cloud-config.lock", LINE_WAIT_S, name),
        request_deadline(time.monotonic() + timeout_s),
    ):
        # The list can be minutes old by now.
        cfg = service.read(ident)
        if _identity_error(cfg, ident) or cfg.get("name") != name:
            raise CloudEnvConfigError("The configuration changed. Run the update again.")
        action, reason, revision = _decide(asb, home, cfg, spec, not_in_use)
        if action != "update":
            row.update(action=action, reason=reason)
            return
        out = _update_snapshot(asb, service, spec, pending, True, timeout_s, False, revision)
    row.update(action="updated", reason="has the setup of this version")
    if out.get("cleanup"):
        row["cleanup"] = out["cleanup"].get("state", "pending")


START_S = 3600


def _taken_at(held):
    """When the reservation was taken. `since` is the time of the last change: a stop that is not verified moves it."""
    return epoch_of(held.get("acquired_at") or held.get("since"))


def _made_later(asb, home, ident, held):
    """Whether this computer made the configuration after the container of this reservation had started on another."""
    taken = _taken_at(held)
    try:
        return taken is not None and made_here(asb, home, ident).stat().st_mtime > taken + START_S
    except OSError:
        return False


def _container_gone(asb, env, shared):
    """Whether the service says, for the account in use, that this container does not exist any more.

    `shared`: the reservation can be that of another member of the workspace, and the service can hide his container
    behind "not found". Then only the phase counts."""
    try:
        reply = asb.unary("EnvironmentService/ReadEnvironmentSpec", {"environment_id": env}, timeout=20)
    except AsbRpcError as exc:
        return absent(exc) and not shared
    except (BridgeError, httpx.HTTPError, OSError):
        return False
    spec = _field(reply, "spec") if isinstance(reply, dict) else None
    parts = [part for part in (reply, spec) if isinstance(part, dict)]
    parts += [seen for part in parts if isinstance(seen := _field(part, "observations"), dict)]
    named = {part[key] for part in parts for key in ("environment_id", "environmentId") if key in part}
    phases = {str(part["phase"]) for part in parts if part.get("phase") is not None}
    if any(part.get(key) for part in parts for key in ("error", "partial", "hasMore", "has_more", "next_cursor")):
        return False
    return bool(phases) and phases <= {"PHASE_DELETED", "deleted"} and named <= {env}


def _settle_other_profile(manager, root):
    """Ask with the current sign-in for a container recorded by exactly one other profile."""
    from .env_access import Environments
    from .reservations import Claim
    from .slot_holders import _profiles
    from .fileio import read_shared
    from .worker_plane import _parse_registry

    slot = ContainerLock.compute(root)
    held = slot.holder()
    if not held or held.get("worker") == held.get("session"):
        return
    matches = []
    for home in set(_profiles() or {}) | {manager.home}:
        path = home / ".dot_bridge/workers/registry.json"
        try:
            row = _parse_registry(read_shared(path)).get(held["worker"])
        except FileNotFoundError:
            continue
        except (ValueError, OSError, BridgeError):
            return
        if row and row.get("compute_owner") == held["session"]:
            matches.append((home, row))
    if len(matches) != 1:
        return
    home, row = matches[0]
    if home == manager.home or row.get("compute_account") != root.name or not row.get("stop_environment_id"):
        return
    workspace = workspace_root(root)
    shared = slot.dir.parent == workspace and any(workspace.parent.glob(f"members/*/{root.name}"))
    if (
        _container_gone(manager.asb, row["stop_environment_id"], shared)
        and compute_root(manager.home, manager.asb) == root
    ):
        owner = Environments(home, None, manager.asb)
        if Claim(owner, slot, held, row, "worker").release("service confirmed deletion"):
            return
    # This local deletion report can name the unique record even for a legacy workspace slot.
    from .slot_holders import holder

    return held, holder(home, held["worker"], "worker")


def _container_on(manager, root, home, ident):
    """Whether the managed container of this account can run on this configuration. Unknown counts as yes."""
    held = ContainerLock.compute(root).holder()
    if not held:
        return False
    if row := manager.record(held.get("worker")):
        used = row.get("fork_config_id")
        return used is None or used == ident
    registry = WorkerRegistry(home / ".dot_bridge" / "workers")
    try:
        with registry.lock:
            rows = registry.load(repair=False)
        used = rows[held.get("worker")]["confirmed"]["environment_config"]["config"]
    except (BridgeError, Timeout, OSError, KeyError, TypeError):
        return not _made_later(manager.asb, home, ident, held)
    return used == short_hash(ident)


def _setup(cfg):
    return config_view(cfg)["fingerprint"]


def _foreign_setup(cfg):
    """A name alone does not prove that this program made it: the setup can hold changes, or be from a later version."""
    return cfg["name"] != OFFLINE_CONFIG_NAME and not verify(cfg, build_spec())["checks"]["content_known"]


def _in_use(manager, root, home, cfg, not_in_use=False, *, other=None):
    """Why this configuration must stay, or None if nothing that this computer or the service knows uses it."""
    ident, name = cfg["id"], cfg["name"]
    if shown := _shown(cfg):
        return shown
    for handle, row in manager.records().items():
        if row.get("reservation_released"):
            continue
        bound = (row.get("compute") or {}).get("publication") or {}
        if ident in (row.get("environment_config_id"), row.get("fork_config_id"), bound.get("config")):
            info = reservation_info(home, root, row.get("environment_config_id") if row["mode"] == "draft" else None)
            if info["holder"].get("handle") != handle:
                from .slot_holders import holder, reservation_facts
                from .container_lock import _iso

                since = row.get("created")
                label = holder(home, handle, row["mode"])
                info = dict(
                    holder=label,
                    **reservation_facts(
                        home, None, dict(acquired_at=_iso(since) if isinstance(since, (float, int)) else None), label
                    ),
                )
            return f"the lease {handle} uses it. " + reservation_text(info)
    if ContainerLock.compute(root, ident).holder():
        return (
            "another profile on this computer holds it. dot_bridge env gc checks unfinished leases. "
            + reservation_text(reservation_info(home, root, ident))
        )
    if _container_on(manager, root, home, ident):
        info = reservation_info(home, root)
        if other and ContainerLock.compute(root).holder() == other[0]:
            info["holder"] = other[1]
        return "a managed container can still run on it. " + reservation_text(info)
    journal = _pending_record(_snapshot_pending(home, name))
    if journal.get("generation") and journal.get("config") == ident:
        return "a build of it is not finished"
    if read_selection(home) in (name, ident):
        return "this profile selected it. Run dot_bridge configuration select default first"
    uses = configured_uses()
    if name not in DEFAULTS and (use := uses.get(name) or uses.get(ident)):
        return use.rstrip(".")
    # Last, because the advice to say --not-in-use helps only if nothing else speaks against it.
    if not made_here(manager.asb, home, ident).exists():
        if _foreign_setup(cfg):
            return "this computer has no record of it and its setup is unknown, so it can hold work of somebody"
        if not not_in_use:
            return NO_RECORD
    return None


def delete(asb, home, names, *, backend=None, default=False, dry_run=False, yes=False, ask=None, not_in_use=False):
    """Delete configurations of this account for good. All of them or none. `not_in_use`: the user knows that no other
    computer runs a machine on them. Returns (report, exit code)."""
    from .env_access import Environments

    names = list(dict.fromkeys(names))
    for name in names:
        if name in DEFAULTS and not default:
            raise ValidationError(
                f"{name!r} is the default {DEFAULTS[name]} configuration. Add --default-configuration to delete it."
            )
        if not (name in DEFAULTS or numbered_config_name(name) or compute_config_name(name)):
            raise ValidationError(f"{name!r} is no configuration of this program. Nothing was deleted.")
    service = ConfigService(asb)
    root = compute_root(home, asb)
    from .reservations import reconcile

    manager = Environments(home, backend, asb)
    owned = _owned(service)
    other = None
    if not dry_run:
        other = _settle_other_profile(manager, root)
        reconcile(manager, root, configs={cfg["id"] for cfg in owned if cfg.get("name") in names})
    rows, targets, foreign = [], [], []
    for name in names:
        same = [cfg for cfg in owned if cfg.get("name") == name]
        if len(same) != 1:
            reason = f"{len(same)} configurations of yours have this name" if same else "you own none with this name"
        else:
            reason = _in_use(manager, root, home, same[0], not_in_use, other=other)
            if not reason and _foreign_setup(same[0]):
                foreign.append(name)
                if not dry_run and (yes or ask is None):
                    reason = (
                        "its setup is unknown, so it can hold work of somebody. Delete it at a terminal, without --yes"
                    )
            targets += same
        rows.append({"name": name, "action": "keep" if reason else "delete", **({"reason": reason} if reason else {})})
    report = {"dry_run": dry_run, "configurations": rows, "deleted": 0}
    extra = ["--default-configuration"] if DEFAULTS.keys() & set(names) else []
    if helps := _without_record(DELETE, rows, *extra):
        report["suggested_action"] = helps
    if any(row["action"] == "keep" for row in rows):
        return {**report, "status": "refused", "detail": "Nothing was deleted."}, 1
    warning = (
        f"{UNSEEN} could no longer be used or stopped. A deleted configuration cannot be restored. Its snapshot and "
        "its draft slot are gone."
    )
    if foreign:
        warning = (
            f"The setup of {_some(foreign)} is unknown: changed by hand, made without this program or from a later "
            f"version. {warning}"
        )
    report["warning"] = warning
    if dry_run:
        return report, 0
    if not yes:
        question = f"Delete {', '.join(repr(name) for name in names)} for good? {warning}"
        if ask is None:
            call = _call(DELETE, names, *extra, *(["--not-in-use"] if not_in_use else []), "--yes")
            return {**report, "status": "needs_confirmation", "next_call": call}, NEEDS_CONFIRMATION
        if not ask(question):
            return {**report, "status": "declined", "detail": "Nothing was deleted."}, 1

    def stays(row, cfg):
        """The report if this one must stay after all, or None."""
        fresh = service.read(cfg["id"])
        if _identity_error(fresh, cfg["id"]) or fresh.get("name") != row["name"]:
            reason = "the configuration changed"
        else:
            reason = _in_use(manager, root, home, fresh, not_in_use, other=other)
            if not reason and _foreign_setup(fresh) and _setup(fresh) != _setup(cfg):
                reason = "its setup changed after the decision, so it can hold work of somebody"
        if not reason:
            return None
        row.update(action="keep", reason=reason)
        if report["deleted"]:
            return {**report, "status": "stopped"}
        return {**report, "status": "refused", "detail": "Nothing was deleted."}

    # Hold the same mutex a fork needs to claim its slot across the final checks and deletion.
    with draft_mutex(root), ContainerLock.compute(root).mutex:
        for row, cfg in zip(rows, targets, strict=True):
            if kept := stays(row, cfg):
                return kept, 1
        for row, cfg in zip(rows, targets, strict=True):
            if kept := stays(row, cfg):
                return kept, 1
            try:
                _delete(asb, service, cfg["id"])
            except (BridgeError, httpx.HTTPError, OSError) as exc:
                if not report["deleted"]:
                    raise
                row.update(action="failed", reason=str(exc))
                return {**report, "status": "stopped"}, 1
            _forget(asb, home, row["name"], cfg["id"])
            row["action"] = "deleted"
            report["deleted"] += 1
    return report, 0


def _delete(asb, service, ident):
    """The service answers 204, and 404 once the configuration is gone (measured 2026-12-26)."""
    method = "DELETE configuration"
    url = asb.asb_url.rsplit("/grpc", 1)[0] + "/v1/environment-configs/" + ident
    for attempt in range(2):
        headers, used = asb._headers(accept="application/json")
        try:
            reply = asb._client.request("DELETE", url, headers=headers, timeout=60.0)
        except httpx.HTTPError as exc:
            if all(cfg.get("id") != ident for cfg in service.list()):
                return
            raise AsbRpcError(
                f"{method} had no answer ({type(exc).__name__}). It still exists.", method=method
            ) from exc
        require_identity(reply)
        if reply.status_code == 401 and attempt == 0:
            asb.auth.refresh(previous_access_token=used)
            continue
        break
    check_status(asb.auth, reply)
    if reply.status_code == 404 and any(cfg.get("id") == ident for cfg in service.list()):
        raise AsbRpcError(f"{method} was refused (HTTP 404). It still exists.", method=method, status_code=404)
    if reply.status_code not in (200, 202, 204, 404):
        raise AsbRpcError(f"{method} failed (HTTP {reply.status_code}).", method=method, status_code=reply.status_code)


def _forget(asb, home, name, ident):
    """Nothing local may point at a configuration that is gone."""
    path = home / ".dot_bridge/cloud-readiness.json"
    if path.exists():
        with FileLock(str(path) + ".lock"):
            history = _pending_record(path)
            publications = history.get("publications")
            if (
                history.get("account") == compute_root(home, asb).name
                and isinstance(publications, dict)
                and ident in publications
            ):
                del publications[ident]
                _write_journal(path, history)
    made_here(asb, home, ident).unlink(missing_ok=True)
    clear_resolution_cache()
    pending = _snapshot_pending(home, name)
    if _pending_record(pending).get("config") == ident:
        remove_pending(pending)
