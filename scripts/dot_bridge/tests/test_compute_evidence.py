"""Admission evidence interleavings. Only the authority and lease storage are simulated."""

import http.client
import itertools
import json
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_compute_draft import HANDLE

from dot_bridge import asb, env_access, owned_compute
from dot_bridge import compute_admission as admission
from dot_bridge import compute_checkpoint as checkpoint
from dot_bridge import compute_draft as draft
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_rendezvous as rendezvous
from dot_bridge import compute_session as session
from dot_bridge.compute_errors import Outcome, classify_failure
from dot_bridge.errors import AuthError, BackendError, BridgeError, UpstreamForbidden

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


ACTORS = (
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
    monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: now + 7000)
    for count in (1, 2):
        for others in itertools.product(EVENTS, repeat=count):
            with monkeypatch.context() as patch:
                exercise_schedule(patch, path, tmp_path / "lease.json" if restart else None, now, first, others)


def exercise_schedule(monkeypatch, path, restart, now, first, others):
    schedule = (path, restart, first, *others)
    expected = Expected()
    member = dict(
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
        issues_proof = path in ("ssh", "attach", "ssh-config", "known-host", "portal-fallback")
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
        if path == "create":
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
                    assert "compute proxy %n" in session.ssh_config(manager.home, "portal")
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
                session.proxy(manager, HANDLE + ".dbr", transport)
        elif path in ("portal-open", "certify-open"):
            row["compute"]["ssh"]["origin"] = "https://fixture.chatgpt.site"
            token = admission.issue(row["compute"], "certify" if path == "certify-open" else "session")
            manager._store(HANDLE, row)
            manager.lock = SimpleNamespace(acquire=lambda **kwargs: nullcontext())
            manager.asb = object()
            monkeypatch.setenv(session.TICKET_ENV, token)
            monkeypatch.setattr(session.compute_keys, "directory", lambda *a: nullcontext())
            monkeypatch.setattr(session, "portal_token", lambda directory: "fixture")

            def open_portal(*args):
                try:
                    during_read()
                except BridgeError as exc:
                    if not raw:
                        exc.status_code = 403
                    raise
                finished()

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
]
DIRECT = tuple(
    "direct-env-" + method for method in ("execute", "read_file", "write_file", "read_directory", "info", "status")
)
ERROR_PATHS = (
    *ACTORS,
    *DIRECT,
    "portal-open",
    "certify-open",
    "inventory-config",
    "mint",
    "receipt-status",
    "receipt-revoke",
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
    elif path in ("portal-open", "certify-open"):
        scope = "portal"
    elif path in ("mint", "receipt-status", "receipt-revoke", "inventory-config"):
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
            assert "configurations" in result["errors"]
        elif path in ("mint", "receipt-status", "receipt-revoke"):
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
            monkeypatch.setattr(rendezvous, "_read", lambda *a: None if path == "mint" else receipt)
            monkeypatch.setattr(
                rendezvous.rdvlib, {"mint": "mint", "receipt-status": "status", "receipt-revoke": "revoke"}[path], fail
            )
            rendezvous.prepare(manager, HANDLE, row)
        else:
            run_actor(path, manager, monkeypatch, fail, raw=True)
    except Exception:
        # Callers may return a refusal verdict, preserve the error, or wrap it.
        if not calls:
            raise
    assert calls, path
    invalidated = outcome != Outcome.TRANSIENT if scope == "proof" else outcome == Outcome.REFUSED
    if path in ("mint", "receipt-status", "receipt-revoke", "inventory-config"):
        invalidated = False  # these replies have no binding to the compute authority
    saved = manager.record(HANDLE)["compute"]
    assert saved.get("admission_revision", 0) == int(invalidated)
    assert ("proof" in saved, bool(saved.get("tickets"))) == (not invalidated, not invalidated)
