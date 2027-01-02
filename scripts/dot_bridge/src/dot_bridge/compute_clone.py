# SPDX-License-Identifier: 0BSD
"""Preview a clone through the pinned login of an existing lease."""

import json
import subprocess

from .errors import BridgeError

OFFERED = False
READ_PROGRAM = "import sys; s=sys.stdin.buffer; exec(s.read(int(s.readline())))"


def require_offered():
    if not OFFERED:
        raise BridgeError(
            "Clone is waiting for live checks. Use compute status to inspect the lease.", code="not_in_this_version"
        )


def inventory_receipt(result):
    if not isinstance(result, dict) or result.get("schema") != "compute-clone-inventory/1":
        return False
    expected = {
        bool: ("privileged",),
        str: ("access", "outside_scope", "runtime", "package_scope"),
        int: ("secret_files",),
        list: ("mounts", "files", "users", "groups", "scope", "units", "crontabs", "processes", "unknown"),
        dict: ("root_sizes", "packages", "containers", "volume_sizes"),
    }
    fields = {"schema", "apt_image_changes"}
    for kind, names in expected.items():
        fields.update(names)
        if any(type(result.get(name)) is not kind for name in names):
            return False
    if set(result) != fields or not isinstance(result["apt_image_changes"], (list, type(None))):
        return False
    required = {"path", "bytes", "kind", "reason"}
    allowed = required | {"owner", "group", "mode", "plain_limit", "fingerprint", "allocated_bytes"}
    if not all(
        isinstance(m, dict)
        and set(m) == {"path", "filesystem", "reason", "followed", "logical_bytes"}
        and all(isinstance(m[k], str) for k in ("path", "filesystem", "reason"))
        and type(m["followed"]) is bool
        and type(m["logical_bytes"]) is int
        for m in result["mounts"]
    ):
        return False
    return all(
        isinstance(row, dict)
        and required <= row.keys() <= allowed
        and isinstance(row["path"], str)
        and isinstance(row["reason"], str)
        and type(row["bytes"]) is int
        for row in result["files"]
    )


def host_pins(row):
    from .compute_keys import fingerprint

    ssh = (row.get("compute") or {}).get("ssh") or {}
    return [fingerprint(ssh["host_key"])] if ssh.get("host_key") else []


def inspect(manager, old, with_secrets, *, compare=False):
    from . import compute_clone_guest
    from .compute_fleet_look import running
    from .compute_session import ssh_invocation
    from . import ssh_family

    handle, row = running(manager, old)
    argv, env = ssh_invocation(
        manager,
        handle,
        row,
        "auto",
        [
            *(["sudo", "-n", "-H", "--"] if "guest_options" in row.get("compute", {}) else []),
            "/usr/bin/python3",
            "-IB",
            "-",
            *(["--with-secrets"] if with_secrets else []),
            *(["--compare"] if compare else []),
            *host_pins(row),
        ],
    )
    try:
        reply = ssh_family.run(
            argv,
            input=compute_clone_guest.program(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=300,
        )
        if reply.returncode == 0:
            result = json.loads(reply.stdout)
            if inventory_receipt(result):
                return result
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    raise BridgeError(
        "The source returned no complete inventory. No lease was bought. Check the source login.",
        code="clone_inventory_failed",
    )


def differences(current, fresh):
    old = {r["path"]: r for r in current["files"]}
    base = {r["path"]: r for r in fresh["files"]}
    added, changed, removed, uncompared = [], [], [], []
    for name in sorted(old.keys() | base.keys()):
        absent = current if name not in old else fresh if name not in base else None
        if absent is not None and not any(
            name == p or name.startswith(p + "/") for p in absent["unknown"] if p.startswith("/")
        ):
            (added if name in old else removed).append(name)
        elif not old.get(name, {}).get("fingerprint") or not base.get(name, {}).get("fingerprint"):
            uncompared.append(name)
        elif old[name]["fingerprint"] != base[name]["fingerprint"]:
            changed.append(name)

    def records(info, field):
        return {json.dumps(r, sort_keys=True) for r in info[field]}

    settings = {}
    for field in ("users", "groups", "units", "crontabs"):
        a, b = records(current, field), records(fresh, field)
        settings[field] = dict(
            added=[json.loads(v) for v in sorted(a - b)], removed=[json.loads(v) for v in sorted(b - a)]
        )
    from .compute_clone_guest import BASELINE, observed

    a, b = observed(current["packages"]), observed(fresh["packages"])
    return dict(
        files_added=added,
        files_changed=changed,
        files_removed=removed,
        files_uncompared=uncompared,
        packages_added=sorted(a - b),
        packages_removed=sorted(b - a),
        settings=settings,
        reference_unknown=[item for item in fresh["unknown"] if item != BASELINE],
    )


def compare_machines(manager, old, reference, with_secrets):
    from .compute_clone_guest import BASELINE
    from .compute_fleet_look import running

    a, source = running(manager, old)
    b, fresh = running(manager, reference)
    left, right = source["compute"], fresh["compute"]
    manifest = (left.get("publication") or {}).get("manifest")
    if (
        a == b
        or not manifest
        or manifest != (right.get("publication") or {}).get("manifest")
        or ("guest_options" in left) != ("guest_options" in right)
        or any(
            (left.get("guest_options") or {}).get(k) != (right.get("guest_options") or {}).get(k)
            for k in ("net", "size", "ram_percent", "persistent")
        )
    ):
        raise BridgeError(
            "The reference needs a distinct lease of the same publication and kind. Choose a fresh reference.",
            code="invalid_input",
        )
    found = inspect(manager, a, with_secrets, compare=True)
    base = inspect(manager, b, False, compare=True)
    found["comparison"] = dict(reference=reference, **differences(found, base))
    for row in found["files"]:
        row.pop("fingerprint", None)
    found["unknown"] = [item for item in found["unknown"] if item != BASELINE]
    return found


def command(
    manager,
    old,
    *,
    name=None,
    dry_run=False,
    yes=False,
    cancel=False,
    cancel_handle=None,
    with_secrets=False,
    compare_to=None,
    via=None,
    scope=None,
    visible=None,
    say=lambda text: None,
):
    from .compute_session import lease_name

    require_offered()
    destination = lease_name(name) if name is not None else None
    if destination == old.removesuffix(".dbr"):
        raise BridgeError("Source and destination have the same name. Choose a new name.", code="invalid_input")
    if cancel_handle is not None and not cancel:
        raise BridgeError("Use --cancel-handle only with --cancel.", code="invalid_input")
    if cancel and dry_run:
        raise BridgeError("Choose cancellation or a preview.", code="invalid_input")
    if via and not cancel:
        from .compute_fleet_look import running

        old_handle, _ = running(manager, old)
        via, hop = running(manager, via)
        if hop.get("compute", {}).get("fleet"):
            raise BridgeError("The hop belongs to a reserved batch. Choose a third running lease.", code="conflict")
        if via == old_handle:
            raise BridgeError("The extra path uses the source as its hop. Choose a third lease.", code="invalid_input")
    if cancel or yes and not dry_run:
        from .compute_clone_operation import execute

        return execute(
            manager,
            old,
            name=destination,
            with_secrets=with_secrets,
            compare_to=compare_to,
            via=via,
            cancelling=cancel,
            cancel_handle=cancel_handle,
            scope=scope,
            visible=visible,
            say=say,
        )
    transfer = dict(
        routes=["direct", "tailnet", "relay"],
        via=via,
        measurements=[],
        detail="Transfer rates can be measured once the destination has its own disk.",
    )
    report = dict(
        transfer=transfer,
        schema="compute-clone/1",
        state="preview",
        source=old,
        destination=destination,
        purchases=0,
        inventory=compare_machines(manager, old, compare_to, with_secrets)
        if compare_to
        else inspect(manager, old, with_secrets),
        exit_code=0,
    )
    from .compute_clone_operation import preview_cost
    from .compute_clone_proof import scoped_blockers

    inventory = report["inventory"]
    if inventory.get("privileged"):
        transfer["routes"].remove("direct")
    blockers = scoped_blockers(inventory, privileged=inventory.get("privileged", False))
    count = 0 if blockers else preview_cost(manager, old, destination, scope)
    price = f"This buys {count} {'machine' if count == 1 else 'machines'}."
    detail = (
        "Resolve the unverified source observations before buying candidates."
        if blockers
        else "The fastest suitable candidate stays. The active timer renews the source until you end it."
    )
    report.update(planned_purchases=count, blockers=blockers, detail=f"{price} {detail}")
    if not dry_run:
        reason = "clone_inventory_failed" if blockers else "confirmation_required"
        if not blockers:
            report["detail"] += " Add --yes to proceed."
        report.update(exit_code=1, code=reason, reason=reason, error=report["detail"])
    return report, report["exit_code"]


def summary(report):
    """Bound output only after the full receipt has been checked and journalled."""
    from collections import Counter
    from contextlib import ExitStack
    from pathlib import Path
    import tempfile

    counts = {}
    truncated = False

    def sample(value, path):
        nonlocal truncated
        if isinstance(value, dict):
            return {key: sample(item, f"{path}.{key}" if path else key) for key, item in value.items()}
        if not isinstance(value, list) or path == "next_argv":
            return value
        reasons = Counter()
        rows = []
        for row in value:
            reason = row.get("reason", "") if isinstance(row, dict) else ""
            reasons[reason] += 1
            if reasons[reason] <= 20:
                rows.append(row)
        if value:
            counts[path] = {"total": len(value), "reasons": {k: v for k, v in reasons.items() if k}}
        truncated |= len(rows) < len(value)
        if path == "inventory.processes":
            return [sample(row, f"{path}.{i}") for i, row in enumerate(rows)]
        return rows

    result = sample(report, "")
    if not truncated:
        return report
    try:
        with ExitStack() as cleanup:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="compute-clone-", suffix=".json", delete=False
            ) as stream:
                cleanup.callback(Path(stream.name).unlink, missing_ok=True)
                json.dump(report, stream)
            cleanup.pop_all()
    except OSError:
        return dict(report, report_warning="Could not save the report. Showing every row.")
    return dict(result, counts=counts, full_report=stream.name)


def display(report):
    from .compute_errors import printable

    text = _display(report)
    if report.get("full_report"):
        text += "\nCounts " + json.dumps(report["counts"]) + "\nComplete report " + printable(report["full_report"])
    if report.get("report_warning"):
        text += "\n" + report["report_warning"]
    return text


def _display(report):
    from .compute_errors import printable

    if "inventory" not in report:
        lines = [report["detail"], f"Source: {printable(report.get('source_name') or report['source'])}"]
        if report.get("destination_name"):
            lines.append(f"Destination: {printable(report['destination_name'])}")
        for slot in report.get("candidates", []):
            status = "ended" if slot.get("ended") else "unconfirmed" if slot.get("unconfirmed") else "reserved"
            lines.append(f"  {printable(slot['name'])}  {printable(slot.get('handle') or 'pending')}  {status}")
        for observation in report.get("unverified_observations", []):
            lines.append("Unverified: " + printable(observation))
        for field, entries in report.get("writers", {}).items():
            if entries:
                lines.append(field + ": " + json.dumps(entries, ensure_ascii=True))
        if report.get("copy"):
            proof = report["copy"]["proof"]
            if count := report["copy"].get("external_links"):
                lines.append(f"{count} files had other names outside /workspace; they are copies now.")
            matched = report.get("counts", {}).get("copy.proof.equal", {}).get("total", len(proof["equal"]))
            for name, size in report["copy"].get("root_sizes", {}).items():
                lines.append(f"{printable(name)}: {size['files']} entries, {size['logical_bytes']} logical bytes")
            lines.append(f"Staging matched {matched} entries. Full inventory coverage: {proof['state']}.")
            if "verified_package_files" in report["copy"]:
                lines.append(f"Verified {report['copy']['verified_package_files']} package entries after restart.")
            for field in ("blockers", "package_paths_missing"):
                if report["copy"].get(field):
                    lines.append(field + ": " + json.dumps(report["copy"][field], ensure_ascii=True))
            for field in ("missing", "differ", "intentional", "missing_packages", "settings_to_verify", "unknown"):
                if proof[field]:
                    lines.append(field + ": " + json.dumps(proof[field], ensure_ascii=True))
        if report.get("next_argv"):
            from .compute_copy import command_text

            lines.append(command_text(report["next_argv"]))
        return "\n".join(lines)
    seen = report["inventory"]
    lines = [
        f"Source {printable(report['source'])}. Bought 0 leases.",
        seen["access"],
        f"Credential files: {seen['secret_files']}",
    ]
    if report.get("transfer"):
        lines.append(report["transfer"]["detail"])
    for field in ("outside_scope", "runtime", "package_scope"):
        if seen.get(field):
            lines.append(seen[field])
    for name, size in seen.get("root_sizes", {}).items():
        lines.append(f"{printable(name)}: {size['files']} entries, {size['logical_bytes']} logical bytes")
    for mount in seen.get("mounts", []):
        size = f"{mount['logical_bytes']} logical bytes" if mount["followed"] else "excluded"
        lines.append(
            f"Mount {printable(mount['path'])} ({printable(mount['filesystem'])}) {size}, {printable(mount['reason'])}"
        )
    for row in seen["files"]:
        reason = row["reason"]
        limit = row.get("plain_limit")
        if limit:
            reason += f". Plain login: {limit}"
        allocation = row.get("allocated_bytes")
        size = f"{row['bytes']} bytes"
        if allocation is not None and allocation < row["bytes"]:
            size += f" ({allocation} allocated)"
        lines.append(f"  {printable(row['path'])}  {size}  {reason}")
    for tool, packages in seen["packages"].items():
        values = ", ".join(printable(p["name"]) + " " + printable(p["version"]) for p in packages)
        lines.append(f"{tool}: {values or 'none reported'}")
    if seen.get("apt_image_changes") is not None:
        lines.append(
            "Manual apt changes against the guest image package receipt: " + json.dumps(seen["apt_image_changes"])
        )
    if seen.get("volume_sizes"):
        lines.append("Local volume sizes in bytes: " + json.dumps(seen["volume_sizes"]))
    for field in ("users", "groups", "units", "crontabs", "containers", "processes"):
        lines.append(f"{field}: " + json.dumps(seen[field], ensure_ascii=True))
    if "comparison" in seen:
        lines.append("Compared with fresh reference: " + json.dumps(seen["comparison"], ensure_ascii=True))
    for unknown in seen["unknown"]:
        lines.append("Unverified: " + printable(unknown))
    if report.get("detail"):
        lines.append(report["detail"])
    return "\n".join(lines)


def stage_reserved(
    manager, item, config, aliases, *, jump=None, with_secrets=False, control_login=None, activate=False, final=None
):
    """Stage on a replacement-owned winner. The caller holds the reservation and supplies pinned source-side SSH aliases."""
    import hashlib
    import re
    from . import compute_clone_wire as wire
    from . import compute_replace_work as work
    from .compute_session import ssh_invocation

    require_offered()
    if item.get("stage") != "copy" or not re.fullmatch("[0-9a-f]{24}", item.get("id", "")):
        raise BridgeError("The destination has no copy reservation. Inspect the replacement.", code="conflict")
    old = item["handle"]
    new = work.candidate(item)

    def checked(worker):
        row, evidence = work.recorded_disk(manager, item, worker)
        ((kind, mark),) = evidence.items()
        return row, dict(kind=kind, disk_hash=hashlib.sha256(mark.encode()).hexdigest())

    source, identity = checked(old)
    target_row, target = checked(new)
    if old == new or identity == target:
        raise BridgeError("Both endpoints identify the same disk. Check the destination reservation.", code="conflict")
    privileged = "guest_options" in source.get("compute", {})
    interpreter = [*(["sudo", "-n", "-H", "--"] if privileged else []), "python3", "-IB", "-"]
    if final:
        interpreter[-1:] = ["-c", READ_PROGRAM]
    if control_login:
        control, env = control_login(manager, old, source, interpreter)
    else:
        control, env = ssh_invocation(manager, old, source, "auto", interpreter)
    body = dict(
        config=config,
        aliases=aliases,
        jump=jump,
        target=target,
        with_secrets=with_secrets,
        host_pins=host_pins(source),
        target_pins=host_pins(target_row),
        privileged=privileged,
        activate=activate,
        wait_for_lock=bool(final),
    )
    try:
        return wire.call(
            control, dict(identity, id=item["id"], verb="stage", body=body), env=env, timeout=None, final=final
        )
    except wire.RemoteError as exc:
        raise BridgeError(
            f"Staging stopped ({exc.detail or exc.code}). The original keeps its name. Repeat the clone.", code=exc.code
        ) from None


def verify_activation(manager, item, proof, *, node_command, restart, control_login=None):
    """Run under replacement exclusion after activation and checksum verification.

    The provider supplies a trusted command printing just the current network name.
    restart must confirm the requested service has restarted on the reserved disk.
    """
    import re
    from . import compute_replace_work as work
    from .compute_session import ssh_invocation
    from . import ssh_family

    require_offered()
    if (
        proof.get("state") != "verified"
        or proof.get("name_moved") is not False
        or item.get("stage") != "copy"
        or not node_command
    ):
        raise BridgeError(
            "The activated copy lacks verification. Check the reserved disks before restarting services.",
            code="conflict",
        )
    old, new = item["handle"], work.candidate(item)

    def stop():
        raise BridgeError(
            "Distinct logins and network names could not be confirmed. Both names stay in place. Inspect the reserved leases.",
            code="conflict",
        )

    def login(worker):
        row, disk = work.recorded_disk(manager, item, worker)
        pins = host_pins(row)
        if len(pins) != 1:
            stop()
        # ssh_invocation enforces the recorded host pin and disables connection sharing.
        argv, env = (
            control_login(manager, worker, row, node_command)
            if control_login
            else ssh_invocation(manager, worker, row, "auto", node_command)
        )
        try:
            reply = ssh_family.run(
                argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=90
            )
        except (OSError, subprocess.TimeoutExpired):
            raise BridgeError(
                "A fresh login failed. Names are unchanged. Check access to both leases.", code="conflict"
            ) from None
        name = reply.stdout.strip().lower().rstrip(b".")
        if reply.returncode or not re.fullmatch(rb"[a-z0-9][a-z0-9_.-]{0,252}", name):
            stop()
        return disk, pins[0], name

    source = login(old)
    candidate = login(new)
    if old == new or any(a == b for a, b in zip(source, candidate)):
        stop()
    for service in ("login", "network"):
        if (
            work.recorded_disk(manager, item, new)[1] != candidate[0]
            or restart(manager, item, new, service) is not True
        ):
            raise BridgeError(
                "Destination service restart unconfirmed. Names are unchanged. Inspect the destination services.",
                code="conflict",
            )
    if login(new) != candidate or login(old) != source:
        stop()
    return dict(state="verified", name_moved=False)
