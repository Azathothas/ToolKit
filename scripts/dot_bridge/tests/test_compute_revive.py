# SPDX-License-Identifier: 0BSD
"""A renewal brings a deleted machine back at the service. Nobody may find that out by its bill."""

import time
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import spec
from test_compute_routes import admitted_row

from dot_bridge import compute_lifecycle, compute_maintenance

HOUR = 3600


@pytest.fixture
def service(lease, monkeypatch):  # noqa: F811
    """The service as it was measured: deleted, with an end in the future. A renewal then makes it run again."""
    clock, real = [0.0], time.time
    monkeypatch.setattr(time, "time", lambda: real() + clock[0])
    started = []
    monkeypatch.setattr(compute_maintenance, "spawn", lambda home: started.append(home))
    f, m = lease, lease.m
    s = SimpleNamespace(m=m, lease=lease, clock=clock, started=started, phase="running", grant=int(time.time()) + 5000)
    s.log, s.on_resume, s.fault = [], lambda: None, None
    f.row["compute"]["publication"]["name"] = f.cfg["name"] = "dot-bridge compute"
    row = admitted_row(f, grant=s.grant, ttl_seconds=12 * HOUR, alias="dev")

    def arrive():
        """The renewal reaches the service."""
        s.phase, s.grant = "running", int(time.time()) + 6 * HOUR
        s.log.append("resume")

    def unary(method, request, **options):
        if method.endswith("ResumeManagedEnvironment"):
            s.on_resume()
            arrive()
            return {}
        assert method.endswith("ReadEnvironmentSpec"), method
        return spec(row, s.grant)

    def call(name, request):
        if s.fault:
            raise s.fault
        if name == "DISCARD_ONBOARDING":
            assert request["expected_revision"] == int(f.live["draft"]["revision"])
            s.phase = "deleted"
            s.log.append("discard")
            return {}
        return f.reply

    s.arrive = arrive
    m.asb.unary.side_effect = unary
    f.service._call.side_effect = call
    m.service.status.side_effect = lambda *a, **k: {
        "phase": s.phase,
        "status": "connected" if s.phase == "running" else "offline",
    }
    s.down = lambda **options: compute_lifecycle.down(m, HANDLE, lambda text: None, **options)
    s.visits = compute_maintenance.Visits(lambda: m)

    def visit(later=0):
        clock[0] += later
        again = s.visits.look()
        for thread in getattr(s.visits, "ended", {}).values():
            thread.join(20)
        return again

    s.visit = visit
    return s


@pytest.mark.parametrize("phase", ["deleted", "deleting"])
def test_no_renewal_of_a_machine_that_is_being_ended(service, phase):
    """Another PC ended it. The proof that precedes every renewal reads its phase already."""
    s = service
    s.phase = phase
    out, code = compute_lifecycle.compute_extend(s.m, HANDLE)
    assert code == 1 and not s.log and "machine" in out["detail"], out
    s.clock[0] += 4000
    with pytest.raises(Exception, match="machine"):
        compute_lifecycle.renew(s.m, HANDLE, None, compute_maintenance.VISIT_WORK_S)
    assert not s.log
