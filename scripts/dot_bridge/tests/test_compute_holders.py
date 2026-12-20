# SPDX-License-Identifier: 0BSD
"""Slot visibility across offline CLI, capability, quota and MCP projections."""

import hashlib
import json

from test_fix_f import dots, server, tool  # noqa: F401

from dot_bridge import dot_limits, mcp_compute, owned_compute, status, worker_plane
from dot_bridge.container_lock import ContainerLock, compute_root
from dot_bridge.env_access import Environments, executor_preflight

HANDLE = "env-" + "a" * 32


def slots(home, asb):
    inventory = owned_compute.inventory(home, None, asb, offline=True)
    assert not inventory["errors"]
    compact = mcp_compute._listing(inventory, 0, verbose=False, http=False, owned=set())

    def get(rows):
        return {r["name"]: r.get("holder") for r in rows if r["kind"] == "slot"}

    assert get(compact["resources"]) == get(inventory["resources"])
    return get(inventory["resources"])


def test_fork_across_views(tmp_path, dots):  # noqa: F811
    home = tmp_path / "home"
    d = server(tmp_path, dots)
    try:
        manager = Environments(home, dots.backend, dots.asb)
        root = compute_root(home, dots.asb)
        manager._save({HANDLE: dict(mode="fork", state="running", account=root.name)})
        label = dict(handle=HANDLE, profile="current", kind="fork")
        assert slots(home, dots.asb)["account"] == label
        ContainerLock.compute(root).acquire(client="env", worker=HANDLE, session=HANDLE)
        assert slots(home, dots.asb)["account"] == label
        for args in ({"slot_only": True}, {"refresh": True}):
            out = tool(d, "capabilities", **args)["structuredContent"]
            assert out["managed_slot"]["holder"] == label
            if "refresh" in args:
                assert out["quota"]["holders"] == [label]
        screen = status.status_screen(home)
        assert screen["managed_compute"]["holders"] == screen["quota"]["Dot"]["holders"] == [label]
        assert HANDLE in status.status_text(screen)
        assert dot_limits.snapshot(home)["holders"] == dot_limits.quota(home)["holders"] == [label]
    finally:
        d.close()


def test_shared_reservation_requires_matching_profile(two_profiles_env):
    home, peer = two_profiles_env["alpha"], two_profiles_env["beta"]
    root = compute_root(home, None)
    ContainerLock.compute(root).acquire(client="private", worker=HANDLE, session=HANDLE)
    other = Environments(peer, None, None)
    for account in ("unrelated", root.name):
        other._save({HANDLE: dict(mode="fork", state="running", account=account)})
        inventory = slots(home, None)
        busy = worker_plane.managed_reservation_status(home, None, None, {})
        assert busy["holder"] == inventory["account"]
        if account == root.name:
            assert busy["holder"] == dict(handle=HANDLE, profile="beta", kind="fork")
        else:
            assert busy["holder"]["kind"] == "unverified"
            assert all(value not in str(busy) for value in (HANDLE, "private", "beta"))


def test_draft_and_http_projection(tmp_path):
    root = compute_root(tmp_path, None)
    manager = Environments(tmp_path, None, None)
    manager._save({HANDLE: dict(mode="draft", state="running", account=root.name, environment_config_id="cfg")})
    slot = ContainerLock.compute(root, "cfg")
    slot.acquire(client="env", worker=HANDLE, session=HANDLE)
    label = dict(handle=HANDLE, profile="current", kind="draft")
    assert slots(tmp_path, None)[slot.dir.name[:14]] == label
    assert worker_plane.managed_reservation_status(tmp_path, None, None, {}) is None
    report = dict(handle=HANDLE, holder=dict(label, profile="private", session="hidden"))
    assert mcp_compute.compact(report, 0, http=True)["holder"] == label
    listing = dict(resources=[dict(kind="slot", holder=label), dict(kind="lease", name=HANDLE, compute=report)])
    other = mcp_compute._listing(listing, 0, http=True, verbose=True, owned=set())
    assert HANDLE not in str(other) and not other["resources"]


def test_profile_gate_and_changed_generation(tmp_path, dots):  # noqa: F811
    home = tmp_path / "home"
    d = server(tmp_path, dots)
    try:
        held = ContainerLock(home).acquire(client="fixture", worker="build", session="private", generation="first")
        path = home / ".dot_bridge" / "agents" / (hashlib.sha256(b"build").hexdigest() + ".json")
        path.parent.mkdir(exist_ok=True)
        for generation in ("first", "next"):
            path.write_text(
                json.dumps(
                    dict(name="build", id=generation, slot_id=held["slot_id"], slot_owner="private", status="running")
                )
            )
            slot = tool(d, "capabilities", slot_only=True)["structuredContent"]["managed_slot"]
            assert "private" not in str(slot)
            assert slot["holder"] == slots(home, dots.asb)["profile"]
            preview = executor_preflight(home, dots.backend, dots.asb)
            if generation == "first":
                assert slot["holder"] == preview["holder"] == dict(handle="build", profile="current", kind="agent")
            else:
                assert slot["holder"]["kind"] == "unverified"
                assert "holder" not in preview
    finally:
        d.close()


def test_worker_uses_public_prefix_only(tmp_path):
    key = "b" * 64
    rows = {key: dict(status="active", environment={"mode": "managed"}, compute_owner="private")}
    busy = worker_plane.managed_reservation_status(tmp_path, None, None, rows)
    assert busy["holder"] == dict(kind="worker", profile="current", handle=key[:12])
    assert key not in str(busy) and "private" not in str(busy)
