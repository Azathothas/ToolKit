# SPDX-License-Identifier: 0BSD
"""A leased machine beside the gateway's own rules: the pause at a usage limit and the shared container slot."""

import copy
import time

import pytest
from conftest import write_auth_json
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import collection, zip_bytes
from test_fix20_g2b import call
from test_fix22_g3 import clients as clients
from test_fix29_m4b import typed
from test_fix_f import wait_ready
from test_fx_results import managed_pair, released, until
from test_fx_results import real_queue as real_queue
from test_mcp_compute import gateway as gateway
from test_mcp_compute import open_session, post
from test_w3_c import managed as managed

from dot_bridge import agents, dot_limits, limit_wait
from dot_bridge.container_lock import ContainerLock
from dot_bridge.env_access import Environments
from dot_bridge.errors import CloudEnvBusyError


def test_a_usage_limit_holds_no_command_or_copy_of_a_lease(gateway, lease, monkeypatch):  # noqa: F811
    home = lease.m.home
    write_auth_json(home)
    dot_limits.remember_worker(home, typed("limit"), turn="t")
    assert dot_limits.health(home)["state"] == "refused"
    waits = gateway.http.state.limit_waits
    tests, payload = [], zip_bytes()
    monkeypatch.setattr(waits, "_probe", tests.append)
    held = limit_wait.Wait([gateway.dispatcher.profile_ctx], 4500)
    assert waits.accepts(held)
    waits.join(held)  # a coding client that waits for the end of the limit
    try:
        with gateway.client() as client:
            open_session(client)
            began = time.monotonic()
            for name, args in (
                ("compute_up", {"plain": True}),
                ("compute_exec", {"lease": HANDLE, "argv": ["uname", "-a"]}),
                ("compute_status", {"lease": HANDLE}),
                ("compute_checkpoint", {"lease": HANDLE}),
                ("compute_down", {"lease": HANDLE, "yes": True}),
            ):
                if name == "compute_checkpoint":
                    collection(lease, payload)
                    monkeypatch.setattr(lease.m, "_wait", lambda *a, **k: {"phase": "deleted"})
                out, failed = post(client, name, **args)
                assert not failed, (name, out)
            assert out["state"] == "released" and lease.m.record(HANDLE) is None
            copies = [c.read_bytes() for c in (home / ".dot_bridge/compute-output").rglob("checkpoint-*.zip")]
            assert copies and set(copies) == {payload}
            assert time.monotonic() - began < 30
        assert waits.snapshot()["waiting"] == 1 and not held.go.is_set() and not tests
    finally:
        waits.leave(held)


@pytest.fixture
def leased(managed, tmp_path, real_queue):
    """A compute lease of the profile that starts the workers, in its own reservation."""
    root = tmp_path / "compute"
    slot = ContainerLock.compute(root, "asenvcfg_compute")
    held = slot.acquire(client="env", session=HANDLE, worker=HANDLE)
    row = dict(
        mode="draft",
        state="running",
        created=1.0,
        create_at=time.time(),
        account=root.name,
        environment_config_id="asenvcfg_compute",
        environment_id="leased",
        draft_id="draft",
        compute={
            "schema": 2,
            "class": "dot_draft",
            "generation": HANDLE,
            "admission": "admitted",
            "grant": time.time() + 7200,
            "ttl_seconds": 7200,
            "reservation": held,
            "publication": {"name": "dot-bridge compute"},
        },
    )
    manager = Environments(tmp_path / "home", managed.backend, managed.asb)
    manager._store(HANDLE, row)
    return manager, slot, copy.deepcopy(manager.record(HANDLE)), dict(slot.holder())


def test_the_slot_goes_to_queued_work_and_never_takes_a_lease(clients, leased, monkeypatch):
    manager, slot, row, held = leased
    monkeypatch.setattr(agents, "RELEASE_GRACE_S", 0.3)
    # Another start on the same configuration is refused. It may ask, but nobody gives a leased machine back.
    with pytest.raises(CloudEnvBusyError):
        slot.acquire(client="env", session="env-" + "f" * 32, worker="env-" + "f" * 32)
    assert slot.wanted()
    first, second = managed_pair(clients)
    call(second, "spawn", name="two", environment="managed", prompt="run")
    assert wait_ready(second, ["two"])[0]["status"] == "completed"
    until(lambda: (released(first) or {}).get("slot") == "released")
    slot.want()
    time.sleep(1.5)
    assert manager.record(HANDLE) == row and slot.holder() == held
