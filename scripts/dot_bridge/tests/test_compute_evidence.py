"""Admission evidence interleavings. Only the authority and lease storage are simulated."""

import errno
import hashlib
import http.client
import itertools
import json
import socket
import subprocess
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import httpx
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import collection, zip_bytes
from test_compute_routes import admitted_row

from dot_bridge import asb, cloud_worker_env, compute_portal, compute_repeat, env_access, owned_compute
from dot_bridge import compute_admission as admission
from dot_bridge import compute_checkpoint as checkpoint
from dot_bridge import compute_draft as draft
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_rendezvous as rendezvous
from dot_bridge import compute_session as session
from dot_bridge import compute_writers
from dot_bridge.cloud_worker_env import CloudEnvConfigTimeout
from dot_bridge.compute_errors import Outcome, classify_failure
from dot_bridge.errors import AuthError, BackendError, BridgeError, CloudEnvExpiredError, UpstreamForbidden


@pytest.fixture(autouse=True)
def single_attempts(monkeypatch, tmp_path):
    """Each case observes one failure. The bounded repetitions have their own tests in test_lease_repair.py and
    test_steady_start.py."""
    monkeypatch.setattr(LeaseStore, "home", tmp_path / "fixture-profile")
    monkeypatch.setattr(compute_repeat, "WAITS", ())
    monkeypatch.setattr(admission, "ADMIT_WAITS", ())
    monkeypatch.setattr(session, "PORTAL_RETRY_SECONDS", 0)
    monkeypatch.setattr(admission, "R1_TRIES", 1)


EVENTS = (
    "authority_error",
    "proof",
    "grant",
    "replacement",
    "revocation",
    "ownership_refusal",
    "timer_refresh",
    "outage",
    "throttle",
)


class LeaseStore:
    """Opening a new handle sees only the serialized lease in the backing store."""

    def __init__(self, disk, path=None):
        self.disk = disk
        self.path = path

    home = Path("fixture-profile")

    def _operation(self, worker):
        return nullcontext()

    def _lease_lock(self, worker, kind):
        return nullcontext()

    def work_holder(self, worker):
        return None

    def _leaving(self, worker, row):
        return False

    def _stop_request(self, worker):
        return self.home / "no.stop"

    _at_work = env_access.Environments._at_work

    def record(self, worker):
        return json.loads(self.path.read_bytes() if self.path else self.disk[worker])

    def records(self, **kwargs):
        return {HANDLE: self.record(HANDLE)}

    def _store(self, worker, row):
        if self.path:
            self.path.write_bytes(json.dumps(row).encode())
        else:
            self.disk[worker] = json.dumps(row)


@dataclass
class Expected:
    revision: int = 0
    proof: bool = True
    replaced: bool = False
    grant: int = 7000

    def observe(self, event, revision, prior_grant, *, status=False):
        if self.replaced or (revision != self.revision and event != "replacement"):
            return False
        if event in ("authority_error", "revocation", "ownership_refusal", "replacement"):
            self.revision += 1
            self.proof = False
            self.replaced = event == "replacement"
            return False
        if event == "grant":
            self.grant = min(self.grant, 600)
        if event in ("proof", "timer_refresh") and not status:
            self.proof = True
            if prior_grant == self.grant:
                self.grant = 7000
        return self.proof

    def check(self, store, now, schedule):
        member = store.record(HANDLE)["compute"]
        assert (
            member.get("admission_revision", 0),
            "proof" in member,
            bool(member.get("replaced")),
            member["grant"] - now,
        ) == (self.revision, self.proof, self.replaced, self.grant), schedule
        if self.proof:
            assert member["proof"].get("admission_revision", 0) == self.revision, schedule


def observation(event, now):
    if event in ("timer_refresh", "proof"):
        return {"boot_id": "boot"}, now + 7000
    if event == "replacement":
        raise session.Replaced("different fixture machine")
    if event == "ownership_refusal":
        raise BridgeError("Compute ownership refused.")
    if event == "revocation":
        raise BridgeError("refused")
    if event == "authority_error":
        raise asb.AsbRpcError("ambiguous", status_code=200)
    if event == "throttle":
        raise asb.Throttled("busy", status_code=429)
    outage = TimeoutError()
    if event == "grant":
        outage.partial = {"grant": now + 600}
    raise outage


GUEST_ACTORS = (
    "guest-recertification",
    "guest-tls",
    "guest-enrollment",
    "guest-tailnet",
    "guest-export-exec",
    "guest-export-tailnet",
    "guest-export-portal",
    "guest-control-owner",
    "guest-renewal-owner",
    "guest-renewal-readback",
    "guest-repair-owner",
    "guest-host-owner",
)
ACTORS = (
    *GUEST_ACTORS,
    "stock",
    "timer",
    "status",
    "recertification",
    "up",
    "create",
    "resume",
    "ssh",
    "attach",
    "ssh-config",
    "known-host",
    "rendezvous",
    "portal-fallback",
    "checkpoint",
    "down",
    "reap",
    "reap-dry",
    "target",
    "pending-status",
    "pending-compute-status",
    "timer-owner",
    "inventory",
    "forget",
    "gc",
)
OUTSIDE_LOCK = {
    "portal-open",
    "inventory-config",
    "direct-env",
    "inventory",
    "target",
    "stock",
    "status",
    "ssh-config",
    "known-host",
    "portal-fallback",
}


@pytest.mark.parametrize("restart", [False, True], ids=["continuous", "reopened"])
@pytest.mark.parametrize(
    ("path", "first"),
    [
        *itertools.product(ACTORS, EVENTS),
        *itertools.product(
            ("inventory-config", "direct-env", "portal-open", "certify-open"), ("proof", "ownership_refusal")
        ),
    ],
)
def test_ordered_evidence(tmp_path, monkeypatch, path, restart, first):
    # Use the production reader, commit rule, stock authorization and timer scheduling.
    # A stock read releases the lease lock. Competing stock readers can also *sample*
    # while the timer owns that lock, but can commit only after the timer releases it.
    # All schedules start at the same proof age, even on slow filesystems.
    now = 2_000_000_000
    clock = SimpleNamespace(time=lambda: now, monotonic=lambda: 1_000_000)
    monkeypatch.setattr(admission, "time", clock)
    monkeypatch.setattr(lifecycle, "time", clock)
    monkeypatch.setattr(admission, "local", lambda manager, worker, row: None)
    monkeypatch.setattr(lifecycle, "local", lambda manager, worker, row: None)
    monkeypatch.setattr("dot_bridge.compute_draft.local", lambda manager, worker, row: None)
    monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: now + 7000)
    for count in (1, 2):
        for others in itertools.product(EVENTS, repeat=count):
            with monkeypatch.context() as patch:
                exercise_schedule(patch, path, tmp_path / "lease.json" if restart else None, now, first, others)


def exercise_schedule(monkeypatch, path, restart, now, first, others):
    schedule = (path, restart, first, *others)
    expected = Expected()
    member = dict(
        schema=draft.SCHEMA,
        admission="admitted",
        grant=now + 7000,
        ttl_seconds=9000,
        generation=HANDLE,
        publication={"name": "dot-bridge compute", "recipe": "current"},
        checkpoint_required=True,
        ssh={"boot_id": "boot"},
        checkpoint={"verified_at": now},
        checks={f"R{i}": {"ok": True} for i in range(1, 8)},
        timer={"last_tick": now},
    )
    admission.stamp(member, HANDLE, {"boot_id": "boot"})
    member["proof"]["wall"] -= 121
    member["proof"]["mono"] -= 121
    disk = {}
    manager = LeaseStore(disk, restart)
    manager._store(HANDLE, dict(state="running", create_at=now, environment_id="fixture", compute=member))
    deferred = []
    sampled = []

    def reopen():
        return LeaseStore({}, restart) if restart else manager

    def deliver(event, evidence, revision, grant):
        store = reopen()
        try:
            evidence.apply(store, HANDLE, store.record(HANDLE))
        except BridgeError:
            assert expected.replaced or revision != expected.revision, schedule
        expected.observe(event, revision, grant)
        expected.check(store, now, schedule)

    def interleave():
        for event in others:
            sampled.append(event)
            store = reopen()
            sample = store.record(HANDLE)
            with monkeypatch.context() as nested:
                nested.setattr(admission, "live_proof", lambda *a, event=event: observation(event, now))
                evidence = admission.AdmissionEvidence.read(store, HANDLE, sample)
            delivery = (event, evidence, expected.revision, expected.grant)
            if path not in OUTSIDE_LOCK:
                deferred.append(delivery)
            else:
                deliver(*delivery)

    def during_read(*args):
        interleave()
        return observation(first, now)

    monkeypatch.setattr(admission, "live_proof", during_read)
    if path == "stock":
        try:
            admission.authorize(manager, HANDLE, purpose="proxy")
            allowed = True
        except (BridgeError, TimeoutError):
            allowed = False
        assert allowed == expected.observe(first, 0, 7000), schedule
    elif path == "status":

        def owner(*args, **kwargs):
            interleave()
            if first in ("authority_error", "ownership_refusal", "revocation", "throttle"):
                observation(first, now)

        def identity(*args):
            if first in ("grant", "outage"):
                raise TimeoutError()
            return observation(first, now)[0]

        monkeypatch.setattr(lifecycle, "proof", owner)
        monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: now + (600 if first == "grant" else 7000))
        monkeypatch.setattr(session, "identity", identity)
        monkeypatch.setattr(admission, "derive", lambda m, w, r: r["compute"])
        try:
            projected = lifecycle.admission_status(manager, HANDLE, manager.record(HANDLE))
        except (BridgeError, TimeoutError):
            assert expected.revision != 0 or first not in ("proof", "timer_refresh", "replacement"), schedule
        else:
            assert projected.get("replaced") or (expected.revision == 0 and first in ("proof", "timer_refresh")), (
                schedule
            )
        expected.observe(first, 0, 7000, status=True)
    elif path == "recertification":
        try:
            admission.commit(manager, HANDLE, manager.record(HANDLE))
        except (BridgeError, TimeoutError):
            assert first not in ("proof", "timer_refresh"), schedule
        expected.observe(first, 0, 7000)
    elif path == "timer":
        lifecycle.maintain(manager, HANDLE, manager.record(HANDLE), now=now)
        expected.observe(first, 0, 7000)
    else:
        run_actor(path, manager, monkeypatch, during_read)
        issues_proof = path in ("guest-recertification", "ssh", "attach", "ssh-config", "known-host", "portal-fallback")
        expected.observe(first, 0, 7000, status=not issues_proof)
    assert tuple(sampled) == others, schedule
    expected.check(reopen(), now, schedule)
    for delivery in deferred:
        deliver(*delivery)


def run_actor(path, manager, monkeypatch, during_read, *, raw=False):
    # Stop at the first non-authority step following the observation. The
    # tested caller and its exception/commit path execute against this store.
    class Observed(BaseException):
        pass

    def finished(*args, **kwargs):
        raise Observed

    def guest_read(*args, **kwargs):
        during_read()
        finished()

    try:
        row = manager.record(HANDLE)
        if path in GUEST_ACTORS:
            from dot_bridge import compute_guest, compute_guest_tailnet

            member = row["compute"]
            member.update(guest_options={"persistent": True}, guest_node={"node_sha": "fixture"})
            member["checks"].update(guest_tls={"ok": True}, guest_tailnet={"ok": True})
            manager._store(HANDLE, row)
            if path == "guest-recertification":
                admission.commit(manager, HANDLE, row)
            elif path in ("guest-tls", "guest-enrollment", "guest-tailnet"):
                # Only the selected observation is delivered. All sibling checks succeed.
                monkeypatch.setattr(admission, "proof", lambda *a, **kw: None)
                monkeypatch.setattr(admission, "guest_checks", lambda *a, **kw: {})
                monkeypatch.setattr(admission.tempfile, "TemporaryDirectory", lambda: nullcontext("."))
                monkeypatch.setattr(admission.compute_keys, "binary", lambda name: name)
                monkeypatch.setattr(admission.subprocess, "run", lambda *a, **kw: None)

                def certify(*args):
                    if path == "guest-tailnet" and args[3] == "tailnet":
                        guest_read()

                monkeypatch.setattr(admission, "certify", certify)
                tls = "\n".join(
                    "compute-tls-ok " + client
                    for client in ("certificate", "curl", "python", "requests", "node", "pip", "uv", "docker")
                )
                monkeypatch.setattr(admission, "remote", guest_read if path == "guest-tls" else lambda *a, **kw: tls)
                monkeypatch.setattr(
                    compute_guest_tailnet, "enroll", guest_read if path == "guest-enrollment" else finished
                )
                admission.certification(manager, HANDLE, row)
            elif path.startswith("guest-export-"):
                route = path.removeprefix("guest-export-")
                member["routes"] = {route: {"ok": True}} if route != "exec" else {}
                manager._store(HANDLE, row)
                monkeypatch.setattr(checkpoint, "local", lambda *a, **kw: None)

                def offline(*args, **kwargs):
                    raise ConnectionError("exec unavailable")

                monkeypatch.setattr(compute_guest, "direct", guest_read if route == "exec" else offline)
                monkeypatch.setattr(session, "ssh", guest_read)
                checkpoint.run_in_target(manager, row, ["true"])
            elif path.startswith("guest-renewal-"):
                monkeypatch.setattr(lifecycle, "renewal_due", lambda *a: True)
                monkeypatch.setattr(lifecycle, "proof", guest_read if path.endswith("owner") else lambda *a, **kw: None)
                manager.asb = SimpleNamespace(unary=lambda *a, **kw: {})
                monkeypatch.setattr(lifecycle, "grant_deadline", guest_read)
                lifecycle.renew_if_due(manager, HANDLE, row, member["grant"], admission.time.time())
            elif path == "guest-control-owner":
                monkeypatch.setattr(draft, "access", guest_read)
                compute_guest.command(manager, SimpleNamespace(handle=HANDLE, guest_action="status"))
            elif path == "guest-repair-owner":
                member["uml_identity"] = {"name": "fixture"}
                manager._store(HANDLE, row)
                monkeypatch.setattr(lifecycle, "proof", guest_read)
                lifecycle.maintain(manager, HANDLE, row, now=admission.time.time())
            else:
                member["host_ssh"] = {"port": 2201}
                manager._store(HANDLE, row)
                monkeypatch.setattr(admission, "live_proof", guest_read)
                admission.connect_host(manager, HANDLE, SimpleNamespace(route="portal", as_json=True))
        elif path == "create":
            manager._claim = lambda *a: object()
            manager._create = guest_read
            row["mode"] = "draft"
            row["compute"]["publication"]["config"] = "fixture"
            manager._store(HANDLE, row)
            monkeypatch.setattr(env_access, "draft_mutex", lambda root: nullcontext())
            env_access.Environments._launch(manager, None, HANDLE, row, manager.home, None)
        elif path in ("up", "resume"):
            manager.start = lambda **options: {"worker": HANDLE}
            monkeypatch.setattr(admission, "check_row", lambda *a: None)
            monkeypatch.setattr("dot_bridge.compute_maintenance.spawn", lambda *a: None)
            monkeypatch.setattr(session, "shell", guest_read)
            args = SimpleNamespace(
                resume=HANDLE if path == "resume" else None, config_name=None, ttl="2h", route="auto", output=None
            )
            admission.launch(manager, args)
        elif path in ("ssh", "attach"):
            monkeypatch.setattr(rendezvous, "selected", lambda *a: "portal")
            monkeypatch.setattr(admission, "derive", finished)
            admission.connect(manager, SimpleNamespace(handle=HANDLE, route="auto", compute_action=path))
        elif path in ("ssh-config", "known-host", "portal-fallback"):
            monkeypatch.setattr(session.compute_keys, "directory", finished)
            if path == "known-host":
                session.known_host(manager, HANDLE + ".dbr")
            else:
                transport = "portal"
                if path == "ssh-config":
                    assert "compute proxy --route portal %n" in session.ssh_config(manager.home, "portal")
                else:
                    transport = "rendezvous"
                    authorize = admission.authorize

                    def prepared(m, host, *, purpose):
                        monkeypatch.setattr(admission, "authorize", authorize)
                        return HANDLE, row

                    def unavailable(*args):
                        raise rendezvous.WorkerUnavailable

                    monkeypatch.setattr(admission, "authorize", prepared)
                    monkeypatch.setattr(rendezvous, "prepare", unavailable)
                # This store has no folder for the marks of writers. test_retirement_writers.py checks those.
                monkeypatch.setattr(compute_writers, "activity", lambda *args: nullcontext())
                session.proxy(manager, HANDLE + ".dbr", transport)
        elif path in ("portal-open", "certify-open", "portal-cookie", "portal-upgrade"):
            row["compute"]["ssh"]["origin"] = "https://fixture.chatgpt.site"
            token = admission.issue(row["compute"], "certify" if path == "certify-open" else "session")
            manager._store(HANDLE, row)
            manager.lock = SimpleNamespace(acquire=lambda **kwargs: nullcontext())
            manager.asb = object()
            monkeypatch.setenv(session.TICKET_ENV, token)
            monkeypatch.setattr(session.compute_keys, "directory", lambda *a: nullcontext())
            monkeypatch.setattr(session, "portal_token", lambda directory: "fixture")

            def open_portal(*args, **kwargs):
                try:
                    during_read()
                except BridgeError as exc:
                    if not raw:
                        exc.status_code = 403
                    raise
                finished()

            if path in ("portal-cookie", "portal-upgrade"):
                transport = session.compute_transport
                socket = transport.portal_socket
                monkeypatch.setattr(
                    transport, "session_cookie", open_portal if path == "portal-cookie" else lambda *a: "fixture"
                )
                monkeypatch.setattr(
                    transport, "portal_socket", lambda *args, kept=None: socket(*args, connector=open_portal)
                )
            else:
                monkeypatch.setattr(session.compute_transport, "portal_socket", open_portal)
            session.proxy(manager, HANDLE, "portal")
        elif path == "rendezvous":
            monkeypatch.setattr(rendezvous.compute_keys, "directory", lambda *a: nullcontext())
            monkeypatch.setattr(rendezvous, "local", lambda *a: None)
            monkeypatch.setattr(rendezvous, "time", admission.time)
            monkeypatch.setattr(rendezvous, "_read", lambda *a: None)
            monkeypatch.setattr(rendezvous.rdvlib, "base_url", finished)
            rendezvous.prepare(manager, HANDLE, row)
        elif path == "checkpoint":
            monkeypatch.setattr(checkpoint, "check_machine", lambda *a: None)
            monkeypatch.setattr(session, "guest_home", guest_read)
            checkpoint.copy_outputs(manager, HANDLE, row)
        elif path == "inventory-config":
            row["environment_config_id"] = "config"
            manager._store(HANDLE, row)
            try:
                during_read()
                owner = True
            except BridgeError:
                owner = False
            owned_compute._configuration_ownership(manager, HANDLE, row, [{"id": "config", "is_owner": owner}])
        elif path.startswith("direct-env"):

            def unary(*args, **kwargs):
                try:
                    during_read()
                except BridgeError as exc:
                    if raw:
                        raise
                    raise asb.AsbRpcError("refusal", rpc_code="PERMISSION_DENIED") from exc
                return {"exit_code": 0, "stdout": ""}

            manager.asb = SimpleNamespace(unary=unary)
            service = admission.LeaseEnvironmentService(manager, HANDLE, row)
            method = path.removeprefix("direct-env-") if path.startswith("direct-env-") else "execute"
            args = {
                "execute": (["pwd"],),
                "read_file": ("/file",),
                "write_file": ("/file", b"x"),
                "read_directory": ("/",),
                "info": (),
                "status": (),
            }
            getattr(service, method)("fixture", *args[method])
        elif path == "inventory":
            manager.service = SimpleNamespace(status=guest_read)
            owned_compute._lease_status(manager, HANDLE, row)
        elif path == "target":
            monkeypatch.setattr(draft, "access", guest_read)
            env_access.Environments.target(manager, HANDLE)
        elif path == "timer-owner":
            monkeypatch.setattr(draft, "proof", guest_read)
            env_access.Environments._check_lease(manager, HANDLE, row)
        elif path == "pending-compute-status":
            row["state"] = "cleanup_pending"
            manager._store(HANDLE, row)
            monkeypatch.setattr(lifecycle, "check_row", lambda *args: None)
            monkeypatch.setattr(draft, "proof", guest_read)
            lifecycle.command(manager, "status", HANDLE)
        elif path in ("pending-status", "forget", "gc"):
            monkeypatch.setattr(draft, "proof", guest_read)
            if path == "pending-status":
                row["state"] = "cleanup_pending"
                manager._store(HANDLE, row)
                env_access.Environments._pending_observation(manager, HANDLE, None)
            elif path == "forget":
                env_access.Environments._forget(manager, HANDLE, True)
            else:
                manager._check_fork = finished
                monkeypatch.setattr(env_access, "cleanup_report", lambda *a, **kw: {"recovery": "fixture"})
                env_access.Environments.gc(manager)
        elif path == "down":
            row["compute"]["checkpoint_required"] = False
            manager._store(HANDLE, row)
            monkeypatch.setattr(draft, "proof", guest_read)
            draft.stop(manager, HANDLE, row)
        else:
            monkeypatch.setattr(lifecycle, "check_row", lambda *a: None)
            monkeypatch.setattr(lifecycle, "proof", lambda *a: (1, {"phase": "running"}))
            monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: during_read()[1])
            lifecycle.reap_running(manager, HANDLE, dry_run=path == "reap-dry")
    except (BridgeError, TimeoutError, Observed):
        pass


def _wrapped(cause):
    error = asb.AsbRpcError("read interrupted")
    error.__cause__ = cause
    return error


def http_status(code):
    return httpx.HTTPStatusError(
        "fixture", request=httpx.Request("GET", "https://unit.invalid"), response=httpx.Response(code)
    )


ERRORS = [
    ("rpc-denied", lambda: asb.AsbRpcError("fixture", rpc_code=7), Outcome.REFUSED),
    ("rpc-absent", lambda: asb.AsbRpcError("fixture", rpc_code="NOT_FOUND"), Outcome.REFUSED),
    ("rpc-denied-503", lambda: asb.AsbRpcError("fixture", rpc_code=7, status_code=503), Outcome.REFUSED),
    ("urllib-403", lambda: HTTPError("https://unit.invalid", 403, "", {}, None), Outcome.REFUSED),
    ("mint-503", lambda: rendezvous.rdvlib.MintReplyError(503, ""), Outcome.TRANSIENT),
    ("env-expired", lambda: CloudEnvExpiredError("expired"), Outcome.REFUSED),
    ("dns-again", lambda: socket.gaierror(socket.EAI_AGAIN, "DNS"), Outcome.TRANSIENT),
    ("network-down", lambda: OSError(errno.ENETUNREACH, "unreachable"), Outcome.TRANSIENT),
    ("url-error", lambda: URLError(ConnectionResetError()), Outcome.TRANSIENT),
    ("process-timeout", lambda: subprocess.TimeoutExpired(["fixture"], 1), Outcome.TRANSIENT),
    ("refresh-timeout", lambda: AuthError("timeout", code="refresh_timeout"), Outcome.TRANSIENT),
    ("refresh-busy", lambda: AuthError("refresh locked", code="refresh_busy"), Outcome.TRANSIENT),
    ("upstream-circuit", lambda: BridgeError("open", code="upstream_unavailable"), Outcome.TRANSIENT),
    ("transition-timeout", lambda: BridgeError("wait", code="timeout_error"), Outcome.TRANSIENT),
    ("config-timeout", lambda: CloudEnvConfigTimeout("lookup"), Outcome.TRANSIENT),
    ("rpc-unavailable", lambda: asb.AsbRpcError("fixture", rpc_code=14), Outcome.TRANSIENT),
    ("rpc-decoder", lambda: asb.AsbRpcError("malformed reply", status_code=200), Outcome.UNKNOWN),
    ("rpc-transport", lambda: _wrapped(httpx.ConnectError("dropped")), Outcome.TRANSIENT),
    ("upstream-forbidden", lambda: UpstreamForbidden("forbidden"), Outcome.REFUSED),
    ("repeated-401", lambda: AuthError("rejected"), Outcome.REFUSED),
    ("upstream-protocol", lambda: BackendError("unexpected encoding"), Outcome.UNKNOWN),
    ("http-410", lambda: http_status(410), Outcome.REFUSED),
    ("http-503", lambda: http_status(503), Outcome.TRANSIENT),
    ("throttle", lambda: asb.Throttled("busy", status_code=429), Outcome.TRANSIENT),
    ("http-transport", lambda: httpx.ConnectError("connect"), Outcome.TRANSIENT),
    ("http-protocol", lambda: httpx.RemoteProtocolError("truncated"), Outcome.TRANSIENT),
    ("http-response", lambda: http.client.IncompleteRead(b""), Outcome.TRANSIENT),
    ("timeout", TimeoutError, Outcome.TRANSIENT),
    ("os", OSError, Outcome.UNKNOWN),
    ("json", lambda: json.JSONDecodeError("bad", "", 0), Outcome.UNKNOWN),
    ("key", KeyError, Outcome.UNKNOWN),
    ("ledger", lambda: rendezvous.rdvlib.MintLedgerError({}), Outcome.UNKNOWN),
    ("unexpected", RuntimeError, Outcome.UNKNOWN),
    ("other-bridge", lambda: BridgeError("opaque adapter error"), Outcome.UNKNOWN),
]
DIRECT = tuple(
    "direct-env-" + method for method in ("execute", "read_file", "write_file", "read_directory", "info", "status")
)
ERROR_PATHS = (
    *ACTORS,
    *DIRECT,
    "portal-cookie",
    "portal-upgrade",
    "portal-open",
    "certify-open",
    "inventory-config",
    "mint",
    "receipt-status",
    "receipt-revoke",
    "receipt-reconcile",
    "setup",
    "certification-owner",
)


@pytest.mark.parametrize("path", ERROR_PATHS)
@pytest.mark.parametrize("name,make,outcome", ERRORS, ids=[item[0] for item in ERRORS])
def test_error_at_entry(monkeypatch, path, name, make, outcome):
    now = 2_000_000_000
    clock = SimpleNamespace(time=lambda: now, monotonic=lambda: 1_000_000)
    monkeypatch.setattr(admission, "time", clock)
    monkeypatch.setattr(lifecycle, "time", clock)
    for module in (admission, lifecycle, rendezvous):
        monkeypatch.setattr(module, "local", lambda *a: None)
    monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: now + 7000)
    member = dict(
        schema=draft.SCHEMA,
        admission="admitted",
        grant=now + 7000,
        ttl_seconds=7000,
        generation=HANDLE,
        publication={"recipe": "current", "name": "dot-bridge compute", "config": "config"},
        checkpoint_required=True,
        ssh={"boot_id": "boot"},
        checkpoint={"verified_at": now},
        checks={f"R{i}": {"ok": True} for i in range(1, 8)},
        timer={"last_tick": now},
    )
    admission.stamp(member, HANDLE, member["ssh"])
    admission.issue(member, "session")
    member["proof"]["mono"] -= 121
    member["proof"]["wall"] -= 121
    manager = LeaseStore({})
    row = dict(
        state="running",
        create_at=now,
        environment_id="fixture",
        environment_config_id="config",
        account="account",
        compute=member,
    )
    manager._store(HANDLE, row)
    error = make()
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        raise error

    monkeypatch.setattr(admission, "live_proof", fail)
    scope = "proof"
    if path.startswith("direct-env-"):
        scope = "file" if path.endswith(("file", "directory")) else "environment"
    elif path in ("portal-open", "certify-open", "portal-cookie", "portal-upgrade"):
        scope = "portal"
    elif path in ("mint", "receipt-status", "receipt-revoke", "receipt-reconcile", "inventory-config"):
        scope = "inventory" if path == "inventory-config" else "mint"
    if scope == "file" and name in ("rpc-absent", "http-410"):
        outcome = Outcome.UNKNOWN
    assert classify_failure(error, scope=scope) == outcome
    try:
        if path == "stock":
            admission.authorize(manager, HANDLE, purpose="proxy")
        elif path == "status":
            monkeypatch.setattr(lifecycle, "proof", fail)
            lifecycle.admission_status(manager, HANDLE, row)
        elif path == "timer":
            monkeypatch.setattr(lifecycle.compute_machine, "observe", lambda *a, **kw: None)
            lifecycle.maintain(manager, HANDLE, row, now=now)
        elif path == "recertification":
            admission.commit(manager, HANDLE, row)
        elif path == "setup":
            monkeypatch.setattr(session, "shell", lambda *a: None)
            monkeypatch.setattr(session, "setup", fail)
            admission.admit(manager, HANDLE, row)
        elif path == "certification-owner":
            monkeypatch.setattr(admission, "proof", fail)
            admission.certification(manager, HANDLE, row)
        elif path == "inventory-config":
            monkeypatch.setattr(owned_compute, "Environments", lambda *a: manager)
            monkeypatch.setattr(owned_compute, "compute_root", lambda *a: Path("account"))
            api = SimpleNamespace(unary=fail)
            result = owned_compute.inventory(manager.home, None, api, configurations_only=True)

        elif path in ("mint", "receipt-status", "receipt-revoke", "receipt-reconcile"):
            monkeypatch.setattr(rendezvous, "time", clock)
            monkeypatch.setattr(rendezvous.compute_keys, "directory", lambda *a: nullcontext())
            monkeypatch.setattr(rendezvous.rdvlib, "base_url", lambda: "https://unit.invalid")
            monkeypatch.setattr(admission, "live_proof", lambda *a: ({}, now + 7000))
            receipt = dict(
                active=path == "receipt-status",
                lease="sample",
                expires=now + 300,
                token="fixture",
                origin="https://unit.invalid",
            )
            if path == "mint" and isinstance(error, rendezvous.rdvlib.MintLedgerError):
                error.minted = dict(
                    lease="a" * 32 + ".ab." + "b" * 32, client_token="fixture", expires_at=(now + 300) * 1000
                )
                monkeypatch.setattr(rendezvous, "_save", lambda *a: None)
                monkeypatch.setattr(rendezvous, "_revoke", lambda *a, **kw: None)
            monkeypatch.setattr(rendezvous, "_read", lambda *a: None if path == "mint" else receipt)
            if path == "receipt-reconcile":
                monkeypatch.setattr(rendezvous.rdvlib, "revoke", lambda *a, **kw: (403, {}))
                monkeypatch.setattr(
                    rendezvous.rdvlib,
                    "load_store",
                    lambda: dict.fromkeys(rendezvous.rdvlib.STORE_KEYS.values(), receipt["origin"]),
                )
            method = {
                "mint": "mint",
                "receipt-status": "status",
                "receipt-revoke": "revoke",
                "receipt-reconcile": "status",
            }[path]
            monkeypatch.setattr(rendezvous.rdvlib, method, fail)
            rendezvous.prepare(manager, HANDLE, row)
        else:
            run_actor(path, manager, monkeypatch, fail, raw=True)
    except rendezvous.WorkerUnavailable as exc:
        assert exc.__cause__ is error
    except (type(error), BridgeError) as exc:
        assert calls and (exc is error or isinstance(exc, BridgeError))
    assert calls, path
    if path == "inventory-config":
        assert result["error_classes"]["configurations"] == outcome.value
    invalidated = outcome != Outcome.TRANSIENT if scope == "proof" else outcome == Outcome.REFUSED
    if path in ("mint", "receipt-status", "receipt-revoke", "receipt-reconcile", "inventory-config"):
        invalidated = False  # these replies have no binding to the compute authority
    saved = manager.record(HANDLE)["compute"]
    assert saved.get("admission_revision", 0) == int(invalidated)
    assert ("proof" in saved, bool(saved.get("tickets"))) == (not invalidated, not invalidated)


# Several entry points share one guard around multiple, differently typed adapters.
# Inject below that guard as well, using the temporary production ledger.
def startup_call(site, f, patch, fail):
    from dot_bridge import worker_plane

    sampled = f.m.record(HANDLE)
    config = cloud_worker_env.COMPUTE_CONFIG_NAME
    patch.setattr(env_access, "compute_root", lambda *a: f.m.home / sampled["account"])
    patch.setattr(env_access, "secrets", SimpleNamespace(token_hex=lambda n: HANDLE[4:]))
    patch.setattr(worker_plane, "WorkerPool", lambda *a, **kw: SimpleNamespace(close=lambda: None))
    f.service.named_id.return_value = f.cfg["id"]
    f.service.read.return_value = {"name": config}
    patch.setattr(cloud_worker_env, "ConfigService", lambda _: f.service)
    patch.setattr(draft, "publication", lambda *a: sampled["compute"]["publication"])
    patch.setattr(f.m, "settle", lambda *a: None)
    patch.setattr(f.m, "release_owner", lambda: None)

    if site in ("named", "config"):
        patch.setattr(f.service, "named_id" if site == "named" else "read", fail)
        patch.setattr(cloud_worker_env, "cloudenv_command", fail)
        result, code = admission.launch(
            f.m, SimpleNamespace(resume=None, config_name=config, ttl="2h", route="auto", output=None)
        )
        return result["error_class"]

    def launch(pool, worker, row, root, cancel):
        row.update(sampled)
        return f.slot, None

    patch.setattr(f.m, "_launch", launch)
    # End the startup budget immediately after an injected polling error.
    clock = [0]
    patch.setattr(
        env_access,
        "time",
        SimpleNamespace(time=lifecycle.time.time, monotonic=lambda: clock[0], sleep=lambda seconds: None),
    )

    def interrupted(*args, **kwargs):
        clock[0] = 300
        fail()

    if site == "access":
        patch.setattr(draft, "access", fail)
    else:
        patch.setattr(f.m.service, site, interrupted)
    f.m.start(draft=True, compute_config=config, compute_request={"ttl_seconds": 7200, "outputs": [], "route": "auto"})


def guest_check_call(site, f, patch, fail):
    row = f.m.record(HANDLE)
    patch.setattr(admission, "proof", lambda *a, **kw: None)
    patch.setattr(admission, "certify", lambda *a: None)
    patch.setattr(admission, "subprocess", SimpleNamespace(run=lambda *a, **kw: None, DEVNULL=-1))
    patch.setattr(session.compute_keys, "binary", lambda name: name)
    # Skip sibling checks so their independent verdicts cannot overwrite this observation.
    observe = admission.observe
    check = {"tmux": "tmux", "tools": "inventory", "clock": "network", "network": "network", "user": "<lambda>"}[site]

    def selected(fn, *, on_failure=None):
        if fn.__name__ == check:
            return observe(fn, on_failure=on_failure)
        return {"ok": True}

    patch.setattr(admission, "observe", selected)
    patch.setattr(admission, "clock_check", (lambda sample: sample()) if site == "clock" else lambda *a: None)
    patch.setattr(admission, "clock_sample", fail)
    patch.setattr(admission, "remote", fail)
    admission.certification(f.m, HANDLE, row)


def creation_call(site, f, patch, fail):
    from dot_bridge import cloud_worker_env

    row = f.m.record(HANDLE)
    f.cfg.pop("draft", None)
    patch.setattr(f.m, "_claim", lambda *a: f.slot)
    patch.setattr(env_access, "draft_mutex", lambda *a: nullcontext())
    patch.setattr(cloud_worker_env, "ConfigService", lambda _: f.service)
    patch.setattr(f.service, "read" if site == "config" else "_call", fail)
    f.m._launch(None, HANDLE, row, f.m.home, None)


def setup_call(site, f, patch, fail):
    row = f.m.record(HANDLE)
    patch.setattr(lifecycle, "grant_deadline", lambda *a: row["compute"]["grant"])
    patch.setattr(session, "access", fail if site == "access" else lambda *a, **k: "platform")
    patch.setattr(session.compute_keys, "identity", lambda *a: "public")
    patch.setattr(session.compute_keys, "fingerprint", lambda *a: "daemon")
    patch.setattr(session, "identity", fail)

    def shell(manager, row, argv):
        if argv[0] == "mkdir":
            return ""
        if session.GUEST_IDENTITY in argv:
            return json.dumps({"boot_id": row["compute"]["ssh"].get("boot_id"), "host_fingerprint": "daemon"})
        if argv[2] == session.START:
            if site == "start":
                fail()
            return json.dumps(dict(host_key="key", handle=HANDLE, fingerprint="daemon", port=2000))
        if site == "host":
            fail()
        return "key daemon"

    patch.setattr(session, "shell", shell)
    admission.admit(f.m, HANDLE, row)


def certification_call(site, f, patch, fail):
    row = f.m.record(HANDLE)
    patch.setattr(admission, "proof", lambda *a, **kw: None)
    patch.setattr(
        admission,
        "subprocess",
        SimpleNamespace(run=lambda *a, **kw: None, DEVNULL=-1, TimeoutExpired=subprocess.TimeoutExpired),
    )
    patch.setattr(session.compute_keys, "binary", lambda name: name)
    now = [0]
    patch.setattr(admission, "time", SimpleNamespace(time=lifecycle.time.time, monotonic=lambda: now[0]))
    phases = iter(("login", "nonce", "wrong-key", "positive", "upload", "download"))
    payload = []

    def ssh(manager, worker, row, route, argv, **kwargs):
        phase = next(phases)
        if phase == site:
            now[0] += 31
            fail()
        if phase == "wrong-key":
            return subprocess.CompletedProcess([], 255, b"", b"Permission denied (publickey)")
        if phase == "upload":
            payload.append(kwargs["input"])
            output = hashlib.sha256(payload[0]).hexdigest().encode()
        elif phase == "download":
            output = payload[0]
        else:
            output = b"agent" if phase == "login" else argv[-1].encode()
        return subprocess.CompletedProcess([], 0, output, b"")

    patch.setattr(session, "ssh", ssh)
    patch.setattr(session, "identity", fail if site == "identity" else lambda *a: {})
    patch.setattr(session, "shell", fail if site == "cleanup" else lambda *a: "")
    admission.certification(f.m, HANDLE, row)


def portal_setup_call(site, f, patch, fail):
    row = f.m.record(HANDLE)
    row["compute"]["ssh"].update(pid=42, birth="1")
    row["compute"]["ssh"].pop("origin")
    f.m._store(HANDLE, row)
    patch.setattr(admission, "proof", lambda *a, **kw: None)
    patch.setattr(admission, "certify", lambda m, w, r, route, key, prepare: prepare())
    patch.setattr(admission, "subprocess", SimpleNamespace(run=lambda *a, **kw: None, DEVNULL=-1))
    patch.setattr(session.compute_keys, "binary", lambda name: name)
    with session.compute_keys.directory(f.m.home, HANDLE, create=True):
        pass
    reads = {
        "origin": (session, "origin", "https://unit.invalid"),
        "identity": (session, "identity", {}),
        "home": (session, "guest_home", "/home/user"),
        "write": (session, "write_guest", None),
        "relay": (session, "shell", ""),
    }
    for name, (module, attr, value) in reads.items():
        patch.setattr(module, attr, fail if name == site else lambda *a, value=value: value)
    admission.certification(f.m, HANDLE, row)


def ownership_call(site, f, patch, fail):
    module, attr = {
        "computer": (f.backend, "list_computers"),
        "status": (f.m.service, "status"),
        "onboarding": (f.service, "_call"),
        "manifest": (cloud_worker_env, "guest_manifest"),
        "pin": (compute_portal, "host_key_pin"),
    }[site]
    patch.setattr(module, attr, fail)
    f.m.target(HANDLE)


def proof_call(site, f, patch, fail):
    row = f.m.record(HANDLE)
    member = row["compute"]
    reads = {
        "ownership": (admission, "proof", None),
        "manifest": (cloud_worker_env, "guest_manifest", None),
        "pin": (compute_portal, "host_key_pin", member["portal_host_key"]),
        "identity": (session, "identity", member["ssh"]),
        "grant": (lifecycle, "grant_deadline", member["grant"]),
        "origin": (session, "origin", member["ssh"]["origin"]),
    }
    for name, (module, attr, result) in reads.items():
        patch.setattr(module, attr, fail if name == site else lambda *a, result=result, **kw: result)
    patch.setattr(asb, "retry_rpc", lambda task, **kw: task())
    admission.prove(f.m, HANDLE, row)


def checkpoint_call(site, f, patch, fail):
    row = f.m.record(HANDLE)
    collection(f, zip_bytes())
    checked = []

    def proof(*a, **kw):
        checked.append(1)
        if site == "owner" or (site == "prepublish" and len(checked) == 2):
            fail()

    patch.setattr(checkpoint, "proof", proof)
    patch.setattr(session, "identity", fail if site == "identity" else lambda *a: {})
    execute = f.m.service.execute.side_effect

    def run(env, argv, **kwargs):
        if site == "read" and checkpoint.READ_RANGE in argv:
            fail()
        if (site == "collect" and argv[0] == "python3") or (site == "cleanup" and argv[0] == "rm"):
            fail()
        return execute(env, argv, **kwargs)

    f.m.service.execute.side_effect = run
    # A service outage covers every eligible transport of the sampled operation.
    patch.setattr(session, "ssh", fail)
    if site == "read":
        patch.setattr(f.m.service, "read_file", fail)
    if site == "home":
        patch.setattr(checkpoint, "run_in_target", fail)
    checkpoint.copy_outputs(f.m, HANDLE, row)


def provisioning_call(site, f, patch, fail):
    row = f.m.record(HANDLE)
    row["compute"]["ssh"].update(pid=42, birth="1")
    f.m._store(HANDLE, row)
    patch.setattr(rendezvous.compute_keys, "directory", lambda *a: nullcontext())
    patch.setattr(rendezvous, "_read", lambda *a: None)
    patch.setattr(rendezvous, "_save", lambda *a: None)
    patch.setattr(rendezvous, "needs_proxy_check", lambda *a: site == "selector")
    patch.setattr(session, "guest_home", fail if site == "home" else lambda *a: "/home/user")
    patch.setattr(rendezvous.rdvlib, "base_url", lambda: "https://unit.invalid")
    patch.setattr(rendezvous.rdvlib, "revoke", lambda *a, **kw: (200, {}))
    patch.setattr(
        rendezvous.rdvlib,
        "mint",
        lambda **kw: {
            "lease": "a" * 32 + ".ab." + "b" * 32,
            "expires_at": int((admission.time.time() + 180) * 1000),
            "client_token": "dbr1p." + "p" * 43,
            "container_token": "dbr1c." + "c" * 43,
        },
    )
    patch.setattr(admission, "live_proof", fail if site == "proof" else lambda *a: ({}, row["compute"]["grant"]))
    patch.setattr(session, "write_guest", fail if site == "write" else lambda *a: None)

    def shell(m, row, argv):
        if (
            site == "selector"
            or (site == "stage" and "umask" in argv[2])
            or (site == "start" and "setsid" in argv[2])
            or (site == "cleanup" and argv[0] == "rm")
        ):
            fail()
        return ""

    patch.setattr(session, "shell", shell)
    rendezvous.prepare(f.m, HANDLE, row)


def retirement_call(site, f, patch, fail):
    row = f.m.record(HANDLE)
    if site == "final-copy":
        row["compute"]["checkpoint_required"] = True
        f.m._store(HANDLE, row)
        patch.setattr(checkpoint, "proof", fail)
        return draft.stop(f.m, HANDLE, row)
    row["compute"]["checkpoint_required"] = False
    f.m._store(HANDLE, row)
    patch.setattr(draft, "proof", lambda *a, **kw: (1, {"phase": "running"}))
    patch.setattr(f.service, "_call", fail if site == "discard" else lambda *a, **kw: {})
    patch.setattr(f.m, "_wait", fail)
    draft.stop(f.m, HANDLE, row)


def status_call(site, f, patch, fail):
    row = f.m.record(HANDLE)
    patch.setattr(lifecycle, "proof", lambda *a, **kw: None)
    patch.setattr(lifecycle, "grant_deadline", fail if site == "grant" else lambda *a: row["compute"]["grant"])
    patch.setattr(session, "identity", fail if site == "identity" else lambda *a: row["compute"]["ssh"])
    lifecycle.status_observation(f.m, HANDLE, row)


def grant_call(site, f, patch, fail):
    row = f.m.record(HANDLE)
    patch.setattr(lifecycle, "grant_deadline", fail)
    if site in ("reap", "reap-dry"):
        row["compute"]["checkpoint_required"] = True
        f.m._store(HANDLE, row)
        patch.setattr(lifecycle, "proof", lambda *a: (1, {"phase": "running"}))
        lifecycle.reap_running(f.m, HANDLE, dry_run=site == "reap-dry")
    elif site == "admit":
        admission.admit(f.m, HANDLE, row)
    elif site == "maintain":
        lifecycle.maintain(f.m, HANDLE, row)
    else:
        patch.setattr(draft, "proof", lambda *a, **kw: (1, {"phase": "running"}))
        row["compute"]["checkpoint_required"] = False
        f.m._store(HANDLE, row)
        f.m._check_lease(HANDLE, row)


SITES = {
    startup_call: ("named", "config", "status", "info", "access"),
    guest_check_call: ("tmux", "tools", "clock", "network", "user"),
    creation_call: ("config", "create"),
    setup_call: ("access", "start", "host", "identity"),
    certification_call: ("identity", "login", "nonce", "wrong-key", "positive", "upload", "download", "cleanup"),
    portal_setup_call: ("origin", "identity", "home", "write", "relay"),
    ownership_call: ("computer", "status", "onboarding", "manifest", "pin"),
    proof_call: ("ownership", "manifest", "pin", "identity", "grant", "origin"),
    checkpoint_call: ("owner", "identity", "home", "collect", "read", "prepublish", "cleanup"),
    provisioning_call: ("selector", "proof", "home", "stage", "write", "start", "cleanup"),
    retirement_call: ("final-copy", "discard", "deletion"),
    status_call: ("grant", "identity"),
    grant_call: ("admit", "maintain", "timer-owner", "reap", "reap-dry"),
}


@pytest.mark.parametrize("call,site", [(call, site) for call, sites in SITES.items() for site in sites])
@pytest.mark.parametrize("name,make,outcome", ERRORS, ids=[item[0] for item in ERRORS])
def test_error_at_nested_read(lease, monkeypatch, call, site, name, make, outcome):  # noqa: F811
    row = admitted_row(lease)
    member = row["compute"]
    admission.stamp(member, HANDLE, member["ssh"])
    admission.issue(member, "session")
    lease.m._store(HANDLE, row)
    error = make()
    assert classify_failure(error) == outcome
    observed = []

    def fail(*args, **kwargs):
        observed.append(1)
        raise error

    try:
        result = call(site, lease, monkeypatch, fail)
    except (type(error), BridgeError) as exc:
        assert observed and (exc is error or isinstance(exc, BridgeError))
    assert observed
    preallocation = call is startup_call and site in ("named", "config")
    if preallocation:
        assert result == outcome.value
    # An unreadable clock is advice on a machine that was admitted before.
    noted = call is guest_check_call and (site, name) == ("clock", "json")
    invalidated = not (preallocation or noted) and outcome != Outcome.TRANSIENT
    saved = lease.m.record(HANDLE)["compute"]
    assert saved.get("admission_revision", 0) == int(invalidated)
    assert ("proof" in saved, bool(saved.get("tickets"))) == (not invalidated, not invalidated)


@pytest.mark.parametrize("name,make,outcome", ERRORS, ids=[item[0] for item in ERRORS])
def test_post_mint_journal_failure(lease, monkeypatch, name, make, outcome):  # noqa: F811
    row = admitted_row(lease)
    member = row["compute"]
    admission.stamp(member, HANDLE, member["ssh"])
    admission.issue(member, "session")
    lease.m._store(HANDLE, row)
    with rendezvous.compute_keys.directory(lease.m.home, HANDLE, create=True):
        pass
    minted = {
        "lease": "a" * 32 + ".ab." + "b" * 32,
        "expires_at": int((row["create_at"] + 300) * 1000),
        "client_token": "dbr1p." + "p" * 43,
        "container_token": "dbr1c." + "c" * 43,
    }
    error = make()
    assert classify_failure(error, scope="local") == Outcome.UNKNOWN
    monkeypatch.setattr(admission, "live_proof", lambda *a: ({}, member["grant"]))
    monkeypatch.setattr(rendezvous.rdvlib, "base_url", lambda: "https://unit.invalid")
    monkeypatch.setattr(rendezvous.rdvlib, "_req", lambda *a, **kw: (200, minted.copy()))
    monkeypatch.setattr(rendezvous.rdvlib, "_dpapi", lambda data, protect: data)
    journal = Mock()
    journal.open.side_effect = error
    monkeypatch.setattr(rendezvous.rdvlib, "LEDGER", journal)
    revoke = Mock(return_value=(503, {}))
    monkeypatch.setattr(rendezvous.rdvlib, "revoke", revoke)
    with pytest.raises(rendezvous.rdvlib.MintLedgerError) as caught:
        rendezvous.prepare(lease.m, HANDLE, row)
    assert caught.value.__cause__ is error
    assert classify_failure(caught.value, scope="mint") == Outcome.UNKNOWN
    revoke.assert_called_once_with(minted["lease"], minted["client_token"], origin="https://unit.invalid")
    with rendezvous.compute_keys.directory(lease.m.home, HANDLE) as directory:
        pending = rendezvous._read(directory, "rdv-prod-3.dpapi")
    assert pending["active"] is False and pending["lease"] == minted["lease"]
    assert lease.m.record(HANDLE)["compute"] == member
