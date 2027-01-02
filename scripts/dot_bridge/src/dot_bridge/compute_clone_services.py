# SPDX-License-Identifier: 0BSD
"""Restart only services belonging to the reserved destination."""

from . import compute_fleet_look, compute_replace_work as work, compute_session
from .errors import BridgeError

# A PID can be recycled between inspection and signal delivery. Use a process descriptor
# and compare the recorded start time while holding that descriptor.
STOP = """
import json, os, select, signal, sys
from pathlib import Path
worker, service, pid, birth = sys.argv[1:]
root = Path.home() / ".local/state/dot-bridge-cloud-worker/leases" / worker
if service == "network":
    note = json.loads((root / "guest-portal.json").read_bytes())
    pid, birth = str(note["pid"]), note["birth"]
pid = int(pid)
fd = os.pidfd_open(pid)
p = Path("/proc") / str(pid)
exe = (p / "exe").resolve().name
if (p.stat().st_uid != os.getuid() or (p / "stat").read_text().rsplit(")", 1)[1].split()[19] != birth
        or (service == "login" and exe != "sshd")
        or (service == "network" and (exe != "podportal" or not (p / "cwd").samefile(root)))):
    raise SystemExit(1)
signal.pidfd_send_signal(fd, signal.SIGTERM)
poll = select.poll()
poll.register(fd, select.POLLIN)
raise SystemExit(0 if poll.poll(15000) else 1)
"""


def restart(manager, item, handle, service):
    with manager._operation(handle):
        row = work.recorded_disk(manager, item, handle)[0]
        member = row["compute"]
        if "guest_options" in member:
            units = ["ssh.service"] if service == "login" else []
            if service == "network" and member.get("guest_node"):
                units.append("tailscaled.service")
            for unit in units:
                command = [
                    "sudo",
                    "-n",
                    "sh",
                    "-ec",
                    'before=$(systemctl show -p InvocationID --value "$1"); systemctl restart "$1"; '
                    'after=$(systemctl show -p InvocationID --value "$1"); '
                    'test -n "$after" && test "$before" != "$after" && systemctl is-active --quiet "$1"',
                    "_",
                    unit,
                ]
                if compute_fleet_look.on_machine(manager, row, command, 120).get("exit_code") != 0:
                    return False
            if service == "network":
                from . import compute_guest

                listener = member["ssh"]
                before = compute_guest.seen(manager, handle, row)
                if not compute_guest.router_only(listener, before):
                    return False
                after = compute_guest.seen(manager, handle, row, "router")
                if not compute_guest.router_only(before, after) or (after["pid"], after["birth"]) == (
                    before["pid"],
                    before["birth"],
                ):
                    return False
                compute_guest.follow(member, after)
                manager._store(handle, row)
                if listener.get("origin"):
                    compute_session.start_portal(manager, handle, row)
            return True
        endpoint = member["ssh"]
        # Restart the lease-owned listener from the service channel, independent of the SSH daemon being stopped.
        if service == "network" and not member.get("podportal"):
            if not endpoint.get("origin"):
                return False
            compute_session.shell(manager, row, ["python3", "-IB", "-c", compute_session.END_RELAY, handle])
        else:
            argv = ["python3", "-IB", "-c", STOP, handle, service, str(endpoint["pid"]), endpoint["birth"]]
            if compute_fleet_look.on_machine(manager, row, argv, 30).get("exit_code") != 0:
                return False
        if service == "login":
            compute_session.setup(manager, handle, row)
            return endpoint["birth"] != member["ssh"]["birth"] or endpoint["pid"] != member["ssh"]["pid"]
        compute_session.start_portal(manager, handle, row)
        if member.get("restart"):
            from . import compute_admission

            if not compute_admission.admit(manager, handle, row):
                return False
            return not compute_admission.commit(manager, handle, manager.record(handle))["compute"].get("restart")
        return True


def prove(manager, item, receipt):
    from . import compute_clone, compute_clone_transport

    proof = receipt.get("activation") or {}
    if proof.get("state") != "verified":
        raise BridgeError(
            "The selected files or packages could not be verified on the destination. Inspect the clone report.",
            code="clone_activation_unverified",
        )
    verified = compute_clone.verify_activation(
        manager,
        item,
        proof,
        node_command=["hostname"],
        restart=restart,
        control_login=compute_clone_transport.invocation,
    )

    # Restarted services can rewrite files. Reopen both disks and compare the selected paths again.

    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    package_paths = [
        r["path"] for r in receipt["proof"]["missing"] if r["reason"] == "restore through the package manager"
    ]

    def confirm(handle, verb):
        body = dict(
            package_paths=package_paths,
            units=receipt["enabled_units"],
            packages=receipt["packages"]["equal"],
            digest=receipt["digest"],
            source_settings=receipt["source_settings"],
            with_secrets=item.get("with_secrets", False),
        )
        answer = compute_clone_transport.disk_call(manager, item, handle, verb, body)
        if not package_paths and answer is True:
            return None
        if package_paths and isinstance(answer, dict) and isinstance(answer.get("package_digest"), str):
            import re

            if re.fullmatch("[a-f0-9]{64}", answer["package_digest"]):
                return answer["package_digest"]
        raise BridgeError(
            "The live files changed after activation. Repeat the clone on its reserved disks.",
            code="clone_source_changed",
        )

    with ThreadPoolExecutor(2) as pool:
        checks = [
            pool.submit(copy_context().run, confirm, worker, verb)
            for worker, verb in ((item["handle"], "confirm-source"), (work.candidate(item), "confirm-live"))
        ]
        if checks[0].result() != checks[1].result():
            raise BridgeError(
                "Installed package files differ on the destination. Inspect the clone report.",
                code="clone_activation_unverified",
            )
    receipt["verified_package_files"] = len(package_paths)
    return verified
