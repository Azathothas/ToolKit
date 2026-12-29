"""The service and the local reservation can each have committed before a client exits."""

import os
import sys
from unittest.mock import Mock

import pytest

from dot_bridge.errors import AsbRpcError
from test_compute_draft import HANDLE, lease  # noqa: F401


@pytest.mark.parametrize("reason", ["PERMISSION_DENIED", "UNAVAILABLE", "NOT_FOUND"])
def test_stop_requires_proof_before_admitting_cleanup(lease, reason):  # noqa: F811
    manager = lease.m
    manager.service.status.side_effect = AsbRpcError("unavailable", rpc_code=reason)
    with pytest.raises(AsbRpcError):
        manager.stop(HANDLE)
    assert manager.record(HANDLE)["state"] == "running"
    lease.slot.release.assert_not_called()
    assert not manager._stop_request(HANDLE).exists()


@pytest.mark.skipif(sys.platform != "linux", reason="forked client")
@pytest.mark.parametrize("cut", ["discard accepted", "reservation released"])
def test_stop_recovers_after_side_effect_before_local_ack(lease, cut):  # noqa: F811
    manager = lease.m
    marker = manager.home / "committed"
    pid = os.fork()
    if pid == 0:
        try:
            manager.lock = type(manager)(manager.home, manager.backend, manager.asb).lock
            manager._wait = lambda *a, **kw: {"phase": "deleted"}

            def commit(*args, **kwargs):
                marker.touch()
                os._exit(92)

            if cut == "discard accepted":
                original = lease.service._call.side_effect
                lease.service._call.side_effect = lambda method, body: (
                    commit() if method == "DISCARD_ONBOARDING" else original(method, body)
                )
            else:
                lease.slot.release.side_effect = commit
            manager.stop(HANDLE)
        finally:
            os._exit(93)
    status = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    assert status == 92 and marker.exists()
    row = manager.record(HANDLE)
    assert row["state"] == "cleanup_pending" and row["discard_revision"]
    if cut == "reservation released":
        assert row["release_pending"] and row["last_phase"] == "deleted"
        lease.slot.holder.return_value = {"worker": "successor", "session": "successor"}
        lease.slot.released.return_value = True
    else:
        assert not row.get("discard_ack")
    manager.service.status.return_value = {"phase": "deleted"}
    manager._wait = Mock(side_effect=AssertionError("already deleted"))
    assert manager.stop(HANDLE)["phase"] == "deleted"
    assert manager.record(HANDLE) is None
    assert all(call.args[0] == "READ_ONBOARDING" for call in lease.service._call.call_args_list)
    if cut == "reservation released":
        lease.slot.release.assert_not_called()


def test_parallel_retirement_uses_the_inspection_of_its_own_call(lease):  # noqa: F811
    from dot_bridge import compute_lifecycle
    from dot_bridge.compute_fleet_look import side_by_side
    from dot_bridge.compute_writers import activity

    with activity(lease.m, HANDLE, "inspection"):
        result = side_by_side(lambda w: compute_lifecycle.request_retirement(lease.m, w, False), [HANDLE], 1)
    assert result == {HANDLE: None}
    assert lease.m.record(HANDLE)["state"] == "cleanup_pending"
