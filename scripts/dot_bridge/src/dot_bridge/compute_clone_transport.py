# SPDX-License-Identifier: 0BSD
"""Provision transfer paths over admitted logins and discard their access before activation."""

from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import subprocess
import threading
import tempfile

from . import (
    compute_admission,
    compute_clone,
    compute_clone_link,
    compute_group,
    compute_replace_work as work,
    compute_session,
    ssh_family,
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
    relay = Path(compute_clone_link.__file__).with_name("relay_copy.py").read_text(encoding="utf-8")
    program = (
        f"import types\nrelay_copy=types.ModuleType('relay_copy')\nexec({relay!r},relay_copy.__dict__)\n" + program
    )
    payload = program.encode("utf-8")
    argv, env = invocation(manager, handle, row, ["python3", "-IB", "-c", compute_clone.READ_PROGRAM])
    with (
        tempfile.TemporaryFile() as errors,
        ssh_family.open_ssh(argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors) as child,
    ):

        def exchange(body, prefix=b""):
            deadline = threading.Timer(240 + len(request["pin"]["sources"]) * 150, ssh_family.stop, args=(child,))
            deadline.daemon = True
            deadline.start()
            try:
                child.stdin.write(prefix + json.dumps(body).encode("ascii") + b"\n")
                child.stdin.flush()
                return json.loads(child.stdout.readline(1 << 20))
            except (ValueError, OSError):
                from .compute_clone_routes import diagnostic

                errors.seek(0, 2)
                errors.seek(max(0, errors.tell() - 4096))
                reason = diagnostic(errors.read())
                raise BridgeError(
                    f"SSH {request.get('role', 'transfer')} setup stopped ({reason}). Resume the clone.",
                    code="clone_transport_failed",
                ) from None
            finally:
                deadline.cancel()
                deadline.join()

        try:
            yield exchange(request, str(len(payload)).encode("ascii") + b"\n" + payload), exchange
        finally:
            try:
                child.stdin.close()
            except BrokenPipeError:
                pass
            try:
                child.wait(timeout=75)
            except subprocess.TimeoutExpired:
                ssh_family.stop(child)
                child.wait()
            child.stdout.close()


def disk_call(manager, item, worker, verb, body):
    import hashlib
    from . import compute_clone_wire as wire

    row, mark = work.recorded_disk(manager, item, worker)
    ((kind, value),) = mark.items()
    interpreter = [*(["sudo", "-n", "-H", "--"] if "guest_options" in row["compute"] else []), "python3", "-IB", "-"]
    cmd, env = invocation(manager, worker, row, interpreter)
    request = dict(
        id=item["id"],
        kind=kind,
        disk_hash=hashlib.sha256(value.encode()).hexdigest(),
        verb=verb,
        body=dict(body, host_pins=compute_clone.host_pins(row)),
    )
    return wire.call(cmd, request, env=env, timeout=90 if verb == "ping" else None)


@contextmanager
def confirmed_source(manager, item):
    from .compute_writers import activity

    source = item["handle"]
    with activity(manager, source, "clone cleanup"):
        code = "clone_response_unconfirmed"
        try:
            confirmed = disk_call(manager, item, source, "ping", {}) is True
        except (BridgeError, ValueError, OSError) as exc:
            confirmed = False
            code = getattr(exc, "code", code)
        if not confirmed:
            raise BridgeError(
                f"The original disk did not confirm its identity. The candidate is retained. Check dot_bridge compute status {source}.",
                code=code,
            )
        yield


def clean_source(manager, item):
    from .compute_writers import activity

    try:
        with activity(manager, item["handle"], "clone cleanup"):
            if disk_call(manager, item, item["handle"], "clean-source", {}) is True:
                return
    except (BridgeError, ValueError, OSError):
        pass
    raise BridgeError(
        "The candidate releases are confirmed. Source archive cleanup is pending. Repeat the cancellation.",
        code="cleanup_pending",
    )


def stage(manager, item, final=None):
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
        target["guest"] = "guest_options" in source["compute"] or "guest_options" in row["compute"]
        path = configure(dict(target=target, hop=hop))
        return compute_clone.stage_reserved(
            manager,
            item,
            **path,
            final=final,
            control_login=invocation,
            activate=True,
            with_secrets=item.get("with_secrets", False),
        )


@contextmanager
def pause_writers(manager, item):
    """Keep a separate source login open while the staging login exits."""
    handle = item["handle"]
    row, _ = work.recorded_disk(manager, item, handle)
    sudo = ["sudo", "-n", "-H", "--"] if "guest_options" in row["compute"] else []
    argv, env = invocation(manager, handle, row, [*sudo, "python3", "-IB", "-c", compute_clone.READ_PROGRAM])
    payload = Path(__file__).with_name("compute_clone_pause.py").read_bytes()
    with ssh_family.open_ssh(
        argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as child:
        child.stdin.write(str(len(payload)).encode() + b"\n" + payload)
        child.stdin.flush()
        try:
            report = json.loads(child.stdout.readline())

            def check():
                child.stdin.write(b"check\n")
                child.stdin.flush()
                if child.stdout.readline() != b"held\n":
                    raise BridgeError("The source pause ended. Repeat the clone.", code="clone_response_unconfirmed")

            yield report, check
        finally:
            child.stdin.close()
            restored = child.stdout.readline()
            if not restored or child.wait() or json.loads(restored):
                raise BridgeError(
                    "Source service recovery is unconfirmed. Inspect the paused units on the source.",
                    code="cleanup_pending",
                )
