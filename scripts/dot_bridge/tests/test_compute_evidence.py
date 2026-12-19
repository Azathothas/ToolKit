"""Admission evidence interleavings. Only the authority and lease storage are simulated."""

import itertools
import json
from contextlib import nullcontext
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE

from dot_bridge import asb
from dot_bridge import compute_admission as admission
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session
from dot_bridge.errors import BridgeError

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

    def _operation(self, worker):
        return nullcontext()

    def record(self, worker):
        return json.loads(self.path.read_bytes() if self.path else self.disk[worker])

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


@pytest.mark.parametrize("path", ["stock", "timer", "status", "recertification"])
@pytest.mark.parametrize("restart", [False, True], ids=["continuous", "reopened"])
@pytest.mark.parametrize("first", EVENTS)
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
            exercise_schedule(monkeypatch, path, tmp_path / "lease.json" if restart else None, now, first, others)


def exercise_schedule(monkeypatch, path, restart, now, first, others):
    schedule = (path, restart, first, *others)
    expected = Expected()
    member = dict(
        admission="admitted",
        grant=now + 7000,
        ttl_seconds=9000,
        generation=HANDLE,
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
    manager._store(HANDLE, dict(state="running", create_at=now, compute=member))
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
            if path in ("timer", "recertification"):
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
    else:
        lifecycle.maintain(manager, HANDLE, manager.record(HANDLE), now=now)
        expected.observe(first, 0, 7000)
    assert tuple(sampled) == others, schedule
    expected.check(reopen(), now, schedule)
    for delivery in deferred:
        deliver(*delivery)
