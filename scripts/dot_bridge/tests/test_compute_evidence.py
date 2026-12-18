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

EVENTS = ("authority_error", "proof", "grant", "replacement", "revocation", "timer_refresh", "outage", "throttle")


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

    def observe(self, event, revision, prior_grant):
        if self.replaced or (revision != self.revision and event != "replacement"):
            return False
        if event in ("authority_error", "revocation", "replacement"):
            self.revision += 1
            self.proof = False
            self.replaced = event == "replacement"
            return False
        if event == "grant":
            self.grant = min(self.grant, 600)
        if event in ("proof", "timer_refresh"):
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


@pytest.mark.parametrize("path", ["stock", "timer"])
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

    def during_read(*args):
        for event in others:
            sampled.append(event)
            store = reopen()
            sample = store.record(HANDLE)
            with monkeypatch.context() as nested:
                nested.setattr(admission, "live_proof", lambda *a, event=event: observation(event, now))
                evidence = admission.AdmissionEvidence.read(store, HANDLE, sample)
            delivery = (event, evidence, expected.revision, expected.grant)
            if path == "timer":
                deferred.append(delivery)
            else:
                deliver(*delivery)
        return observation(first, now)

    monkeypatch.setattr(admission, "live_proof", during_read)
    if path == "stock":
        try:
            admission.authorize(manager, HANDLE, purpose="proxy")
            allowed = True
        except (BridgeError, TimeoutError):
            allowed = False
        assert allowed == expected.observe(first, 0, 7000), schedule
    else:
        lifecycle.maintain(manager, HANDLE, manager.record(HANDLE), now=now)
        expected.observe(first, 0, 7000)
    assert tuple(sampled) == others, schedule
    expected.check(reopen(), now, schedule)
    for delivery in deferred:
        deliver(*delivery)
