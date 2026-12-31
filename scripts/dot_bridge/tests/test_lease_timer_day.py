"""One day on the service clock. Only the PC sleeps or changes its clock."""

import time
from collections import Counter, defaultdict
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest
from conftest import write_auth_json

from dot_bridge import (
    auth,
    compute_admission,
    compute_draft,
    compute_lifecycle,
    compute_maintenance,
    events,
    runtime_env,
)
from dot_bridge.env_access import Environments
from dot_bridge.errors import BridgeError


@pytest.mark.parametrize("jump", [-3600, 3600], ids=["clock-back", "clock-forward"])
def test_day_of_thirty_renewable_leases(tmp_path, monkeypatch, jump, record_property):
    hour = 3600
    start = 1800000000
    now = start
    skew = 0
    mono_start = time.monotonic()
    pc = SimpleNamespace(time=lambda: now + skew, monotonic=lambda: mono_start + now - start)
    for module in (compute_draft, compute_lifecycle, compute_maintenance, events):
        monkeypatch.setattr(module, "time", pc)

    # Complete scheduled tasks deterministically at the current instant. The independent
    # blocked-repair tests exercise thread overlap with the real scheduler and service barriers.
    class VisitTask:
        def __init__(self, *, target, args, **options):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

        def is_alive(self):
            return False

    monkeypatch.setattr(compute_maintenance, "threading", SimpleNamespace(Thread=VisitTask))
    monkeypatch.setattr(compute_maintenance.Renewal, "start", compute_maintenance.Renewal.run)
    monkeypatch.setattr(compute_maintenance.Renewal, "join", lambda self: None)
    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    write_auth_json(tmp_path)
    credentials = auth.load_auth_file(tmp_path)
    login = auth.AuthManager(tmp_path, codex_bin="")
    grants = {f"env-{n:032x}": start + 3 * hour for n in range(30)}
    first = next(iter(grants))
    rows = {
        w: dict(
            mode="draft",
            state="running",
            environment_id=w,
            create_at=start,
            compute=dict(
                schema=compute_draft.SCHEMA,
                admission="admitted",
                alias=f"unit-{n}",
                grant=grant,
                keep={"set_at": start},
                ttl_seconds=24 * hour,
            ),
        )
        for n, (w, grant) in enumerate(grants.items())
    }
    premature = []
    successful = defaultdict(list)
    refusals = defaultdict(list)
    offline_until = start + 40 * 60
    revoked_at, signed_in = start + 3 * hour + 1800, start + 4 * hour
    sleep_at = start + 8 * hour + 1800
    reboot_at = start + 12 * hour

    def resume(method, request, **options):
        assert method.endswith("/ResumeManagedEnvironment")
        worker = request["environment_id"]
        assert now < grants[worker]
        if now < offline_until:
            refusals[worker].append(("offline", now))
            raise httpx.ConnectError("offline")
        runtime_env.note_clock_offset(now - pc.time(), "date_header")
        if revoked_at <= now < signed_in:
            refusals[worker].append(("signed out", now))
            raise BridgeError("sign in again", code="reauth_required")
        # A second successful dispatch for the same grant would renew far too early.
        # The independent timer can start one queue allowance before the configured floor.
        if grants[worker] - now > compute_lifecycle.KEEP_LEAD_S + compute_lifecycle.KEEP_QUEUE_S:
            premature.append((worker, now, grants[worker]))
        grants[worker] = now + 6 * hour
        successful[worker].append(now)
        return {}

    manager = Environments(tmp_path, None, SimpleNamespace(unary=resume))

    def service_status(env, **options):
        """The timer asks for the time of the service first, when no answer has told it yet."""
        if now < offline_until:
            refusals[env].append(("offline", now))
            raise httpx.ConnectError("offline")
        runtime_env.note_clock_offset(now - pc.time(), "date_header")
        return {"phase": "running", "status": "connected"}

    manager.service = SimpleNamespace(status=service_status)
    # Keep the normal record validation, three-way merge, change detection and journal.
    # Only the lease-map disk reads and atomic replacements use memory.
    monkeypatch.setattr(manager, "_read_lease_map", lambda: rows.copy())
    monkeypatch.setattr(manager, "record", lambda w: manager._validate_record(w, deepcopy(rows[w])))

    def save(updated):
        for worker, row in updated.items():
            if row is not rows[worker]:
                rows[worker] = deepcopy(dict(row))

    monkeypatch.setattr(manager, "_save", save)
    visits = compute_maintenance.Visits(lambda: manager)
    monkeypatch.setattr(manager, "records", lambda **options: rows.copy())
    for module in (compute_lifecycle, compute_admission):
        monkeypatch.setattr(module, "local", lambda *args: None)
    monkeypatch.setattr(compute_admission, "authority_check", lambda *args: nullcontext())

    def ownership_proof(*args, **kwargs):
        if now >= offline_until:
            runtime_env.note_clock_offset(now - pc.time(), "date_header")

    monkeypatch.setattr(compute_lifecycle, "proof", ownership_proof)
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", lambda m, row: grants[row["environment_id"]])

    def check(worker, snapshot, **options):
        if now < offline_until:
            raise httpx.ConnectError("offline")
        runtime_env.note_clock_offset(now - pc.time(), "date_header")
        if revoked_at <= now < signed_in:
            raise BridgeError("sign in again", code="reauth_required")
        row = manager.record(worker)
        member = row["compute"]
        if worker == first and now >= reboot_at and not member.get("restarted"):
            if member.pop("restart", None):
                member["restarted"] = {"count": 1}
            else:
                member["restart"] = {"at": pc.time(), "reason": "restarted"}
        elif not (member.get("event_state") or {}).get("lost"):
            return
        member["machine"] = {"at": pc.time()}
        manager._store(worker, row)

    monkeypatch.setattr(manager, "_check_lease", check)
    for elapsed in range(0, 24 * hour + 1, compute_maintenance.PASS_S):
        now = start + elapsed
        assert min(grants.values()) > now, (elapsed, min(grants.values()) - start)
        if sleep_at <= now < sleep_at + 2 * hour:
            continue
        if now == revoked_at:
            for _ in range(2):
                login._report("failed", None, None, [], revoked=("invalid_grant", credentials))
        if now == signed_in:
            write_auth_json(tmp_path, refresh_token="renewed")
        if elapsed == 16 * hour:
            skew = jump
        assert visits.look()

    assert not premature, premature
    observed = events.read(tmp_path, None)
    assert [r["seq"] for r in observed] == list(range(1, len(observed) + 1))
    expected = Counter({("signin.ended", "sign-in"): 1, ("machine.restarted", rows[first]["compute"]["alias"]): 1})
    for worker, row in rows.items():
        label = row["compute"]["alias"]
        assert row["compute"]["grant"] == grants[worker]
        assert {"offline", "signed out"} == {reason for reason, _ in refusals[worker]}
        assert 1 < sum(reason == "offline" for reason, _ in refusals[worker]) < 50
        # At once with a new sign-in or after a sleep, one after the other: 30 leases take 5 minutes.
        for moment in (signed_in, sleep_at + 2 * hour):
            assert any(0 <= at - moment <= 30 * compute_maintenance.CALM_GAP_S for at in successful[worker]), (
                moment,
                successful[worker],
            )
        assert len(successful[worker]) >= 6
        expected.update(
            {
                ("lease.renewed", label): len(successful[worker]),
                ("lease.renewal_failed", label): 2,
                ("machine.lost", label): 1,
                ("machine.back", label): 1,
            }
        )
        assert [r["at"] for r in observed if (r["kind"], r["subject"]) == ("lease.renewed", label)] == [
            stamp + (jump if stamp >= start + 16 * hour else 0) for stamp in successful[worker]
        ]
        assert [
            r["kind"] for r in observed if r["subject"] == label and r["kind"] in ("machine.lost", "machine.back")
        ] == ["machine.lost", "machine.back"]
    assert Counter((r["kind"], r["subject"]) for r in observed) == expected
    assert events.read(tmp_path, observed[-1]["seq"]) == []
    record_property("renewed_grants", sum(map(len, successful.values())))
    record_property("journal_entries", len(observed))
