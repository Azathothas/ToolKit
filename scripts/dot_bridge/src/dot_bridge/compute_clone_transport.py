# SPDX-License-Identifier: 0BSD
"""Provision transfer paths over admitted logins and discard their access before activation."""

from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import subprocess
import threading

from . import (
    compute_admission,
    compute_clone,
    compute_clone_link,
    compute_group,
    compute_replace_work as work,
    compute_session,
)
from .compute_draft import state
from .errors import BridgeError


def invocation(manager, handle, row, command):
    # The control connection belongs to this operation. A normal user login would claim a fleet candidate.
    _, admitted = compute_admission.authorize(manager, handle, purpose="proxy")
    with state(manager, handle):
        current = compute_admission.current_observation(manager, handle, admitted)
        if current["compute"]["ssh"]["host_key"] != row["compute"]["ssh"]["host_key"]:
            raise BridgeError("The login pin changed. Inspect the lease.", code="replacement_disk_changed")
        token = compute_admission.issue(current["compute"], "session")
        manager._store(handle, current)
    with compute_session.ticket(token):
        return compute_session.ssh_invocation(manager, handle, current, "auto", command)


@contextmanager
def helper(manager, handle, row, request):
    program = Path(compute_clone_link.__file__).read_text(encoding="utf-8")
    argv, env = invocation(manager, handle, row, ["python3", "-IB", "-c", program])
    child = subprocess.Popen(argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def exchange(body):
        deadline = threading.Timer(240 + len(request["pin"]["sources"]) * 150, child.kill)
        deadline.daemon = True
        deadline.start()
        try:
            child.stdin.write(json.dumps(body).encode("ascii") + b"\n")
            child.stdin.flush()
            return json.loads(child.stdout.readline(1 << 20))
        except (ValueError, OSError):
            raise BridgeError(
                "The transfer login did not confirm its path. Resume the clone.", code="clone_transport_failed"
            ) from None
        finally:
            deadline.cancel()
            deadline.join()

    try:
        yield exchange(request), exchange
    finally:
        try:
            child.stdin.close()
        except BrokenPipeError:
            pass
        try:
            child.wait(timeout=75)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        child.stdout.close()


def stage(manager, item):
    compute_clone.require_offered()
    old, new = item["handle"], work.candidate(item)
    source, original = work.recorded_disk(manager, item, old)
    row, destination = work.recorded_disk(manager, item, new)
    if old == new or original == destination or original.keys() != destination.keys():
        raise BridgeError(
            "The reservation does not identify two distinct disks of the same kind. Check compute list.",
            code="clone_disk_changed",
        )
    left, right = compute_clone.host_pins(source), compute_clone.host_pins(row)
    if not left or not right or left == right:
        raise BridgeError(
            "The candidate lacks an independent login identity. Inspect the reserved disks.", code="clone_disk_changed"
        )
    pin = compute_group.podnet()
    with ExitStack() as stack:

        def peer(handle, row, **request):
            return stack.enter_context(helper(manager, handle, row, dict(pin=pin, **request)))

        public, configure = peer(old, source, role="source")
        device = (row["compute"].get("guest_node") or {}).get("device_ref")
        target, _ = peer(new, row, role="target", public=public, device=device)
        hop = None
        if via := item.get("via"):
            from .compute_fleet_look import running

            handle, middle = running(manager, via)
            if handle in (old, new):
                raise BridgeError("The hop needs a third disk. Choose another lease.", code="invalid_input")
            from .compute_writers import activity

            if middle["compute"].get("fleet"):
                raise BridgeError("The hop is now reserved. Inspect compute list.", code="conflict")
            stack.enter_context(activity(manager, handle, "SSH"))
            hop, _ = peer(
                handle, middle, role="hop", public=public, forward={k: target[k] for k in ("address", "port")}
            )
        path = configure(dict(target=target, hop=hop))
        return compute_clone.stage_reserved(
            manager, item, **path, control_login=invocation, activate=True, with_secrets=item.get("with_secrets", False)
        )
