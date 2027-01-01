from types import SimpleNamespace

import pytest

from dot_bridge import mcp_compute
from test_mcp_profiles import multi


HANDLE = "env-" + "1" * 32


def test_remembered_compute_handle_is_visible_only_in_its_home(tmp_path):
    server, _ = multi(tmp_path, 2)
    first, second = [SimpleNamespace(profile_ctx=p, http_client=None) for p in server.profiles.values()]
    try:
        mcp_compute._remember(server, second, {"handle": HANDLE})
        assert HANDLE in mcp_compute.visible_leases(server, second)
        assert HANDLE not in mcp_compute.visible_leases(server, first)
    finally:
        server.close()


def put_lease(home, handle, alias):
    from dot_bridge.env_access import Environments

    manager = Environments(home, None, None)
    manager.path.parent.mkdir(parents=True, exist_ok=True)
    manager._store(handle, dict(mode="draft", compute={"guest_options": {"alias": alias}, "session_bound": False}))
    return manager


def publication(home, name):
    import json

    root = home / ".dot_bridge"
    root.mkdir(exist_ok=True)
    (root / "cloud-readiness.json").write_text(
        json.dumps({"account": "offline", "publications": {"cfg": {"name": name}}})
    )


def test_compute_mutations_resolve_the_home_after_restart(tmp_path, monkeypatch):
    from dot_bridge import compute_calls, mcp_profiles
    from test_mcp_compute import call

    server, made = multi(tmp_path, 4, tool_set="compute")
    homes = [p.codex_home for p in server.profiles.values()]
    other = "env-" + "2" * 32
    left = put_lease(homes[1], HANDLE, "shared")
    right = put_lease(homes[2], other, "shared")
    put_lease(homes[3], other, "last")
    server.close()
    server, made = multi(tmp_path, 4, tool_set="compute")
    # Every registry answers in this scenario. Only explicit test time can expire the sampling window.
    monkeypatch.setattr(mcp_profiles, "time", SimpleNamespace(monotonic=lambda: 0.0))
    original = right.path.read_bytes()
    touched = []

    def effect(manager, lease, *args, **kwargs):
        touched.append((manager.home, lease))
        return {"ok": True}, 0

    for method in ("extend", "down", "reap"):
        monkeypatch.setattr(compute_calls, method, effect)

    try:
        for action, args in (("down", {}), ("extend", {"ttl": "1h"}), ("reap", {})):
            tool = "compute_" + action
            for name in ("shared.dbr", other):
                out, failed = call(server, tool, lease=name, **args)
                assert failed and out["code"] == "validation_error" and "Supply profile" in out["error"], out
            before = len(touched)
            out, failed = call(server, tool, lease=HANDLE, **args)
            assert not failed and out["profile"] == "p1", out
            assert touched[before:] == [(left.home, HANDLE)]
            out, failed = call(server, tool, profile="p1", lease=HANDLE, **args)
            assert not failed and out["profile"] == "p1", out
        out, failed = call(server, "compute_reap")
        assert failed and "profile" in out["error"]
        out, failed = call(server, "compute_reap", profile="p1")
        assert not failed and touched[-1] == (left.home, None)
        assert set(made) == {"p1"} and all(home == left.home for home, _ in touched)
        assert right.path.read_bytes() == original
    finally:
        server.close()


def test_list_preserves_rows_when_one_profile_is_signed_out(tmp_path, monkeypatch):
    from dot_bridge import compute_calls
    from dot_bridge.errors import SignInMissing
    from test_mcp_compute import call

    server, _ = multi(tmp_path, 4, tool_set="compute")

    def inventory(manager, *, offline):
        if manager.home.name == "p2":
            raise SignInMissing("signed out")
        assert offline
        return {"resources": [{"kind": "configuration", "name": "same"}]}, 0

    monkeypatch.setattr(compute_calls, "inventory", inventory)
    try:
        rows, failed = call(server, "compute_list", offline=True)
        assert not failed and rows["profile_errors"] == {"p2": "auth_error"}
        assert rows["count"] == 3 and [r["profile"] for r in rows["resources"]] == ["p0", "p1", "p3"]
        part, failed = call(server, "compute_list", profile="p1", offline=True)
        assert not failed and part["resources"][0]["profile"] == "p1"
    finally:
        server.close()


def test_auto_uses_free_requested_configuration_and_stops_after_uncertain_start(tmp_path, monkeypatch):
    from conftest import write_auth_json
    from test_mcp_compute import call
    from test_fix29_m4b import typed
    from dot_bridge import compute_calls, dot_limits
    from dot_bridge.cloud_worker_env import COMPUTE_CONFIG_NAME
    from dot_bridge.container_lock import ContainerLock

    server, made = multi(tmp_path, 4, tool_set="full")
    homes = [p.codex_home for p in server.profiles.values()]
    for home in homes[:3]:
        write_auth_json(home, user_id=home.name)
        publication(home, COMPUTE_CONFIG_NAME)
    dot_limits.remember_worker(homes[0], typed("Try again in 10 minutes."))
    root = homes[1] / ".dot_bridge" / "compute" / "offline"
    ContainerLock.compute(root, "cfg").note_refused(300)
    attempts = []

    def start(manager, **kwargs):
        attempts.append(manager.home.name)
        return {"schema": "compute/1", "state": "ready", "handle": HANDLE}, 0

    monkeypatch.setattr(compute_calls, "up", start)
    try:
        out, failed = call(server, "compute_up", compute_configuration=COMPUTE_CONFIG_NAME)
        assert not failed and out["profile"] == "p2" and attempts == made == ["p2"], out
        write_auth_json(homes[3], user_id="p3")

        def uncertain(manager, **kwargs):
            attempts.append(manager.home.name)
            return {"schema": "compute/1", "state": "pending", "handle": HANDLE, "reason": "lease_busy"}, 1

        monkeypatch.setattr(compute_calls, "up", uncertain)
        out, failed = call(server, "compute_up")
        assert failed and out["profile"] == "p2" and attempts == ["p2", "p2"], out
    finally:
        server.close()


def test_env_start_routes_draft_then_handle_and_release_receipt(tmp_path, monkeypatch):
    from conftest import write_auth_json
    from test_mcp_compute import call, Compute, make_bundle

    server, _ = multi(tmp_path, 2, tool_set="compute")
    upstream = {label: Compute() for label in server.profiles}
    server._client_factory = lambda p: make_bundle(upstream[p.name])
    write_auth_json(server.profiles["p1"].codex_home, user_id="p1")
    try:
        started, failed = call(server, "env_start", draft=True)
        assert not failed and started["profile"] == "p1", started
        handle = started["worker"]
        ran, failed = call(server, "env_exec", worker=handle, argv=["uname", "-a"])
        assert not failed and ran["profile"] == "p1", ran
        stopped, failed = call(server, "env_stop", worker=handle)
        assert not failed and stopped["profile"] == "p1"
        released, failed = call(server, "env_status", worker=handle)
        assert not failed and released["profile"] == "p1" and released["status"] == "released"
        assert not upstream["p0"].discards and upstream["p1"].discards == ["owned"]
    finally:
        server.close()


def test_compute_admission_tries_each_free_profile_once(tmp_path, monkeypatch):
    from conftest import write_auth_json
    from dot_bridge.compute_errors import ConfirmedRefusal
    from dot_bridge.env_access import Environments
    from dot_bridge.errors import BridgeError
    from test_mcp_compute import call

    server, _ = multi(tmp_path, 4, tool_set="compute")
    for p in server.profiles.values():
        write_auth_json(p.codex_home, user_id=p.name)
    attempts = []

    def start(manager, **kwargs):
        attempts.append(manager.home.name)
        if manager.home.name in ("p0", "p1"):
            raise ConfirmedRefusal("Held", code="compute_slot_held")
        raise BridgeError("No admission reply", code="upstream_unavailable")

    monkeypatch.setattr(Environments, "start", start)
    try:
        out, failed = call(server, "compute_up", plain=True)
        assert failed and out["profile"] == "p2" and out["code"] == "upstream_unavailable", out
        assert attempts == ["p0", "p1", "p2"]
    finally:
        server.close()


def test_env_refusal_before_admission_moves_to_next_account(tmp_path, monkeypatch):
    from conftest import write_auth_json
    from dot_bridge.env_access import Environments
    from dot_bridge.errors import CloudEnvBusyError
    from test_mcp_compute import call, Compute, make_bundle

    server, _ = multi(tmp_path, 2, tool_set="compute")
    upstream = {label: Compute() for label in server.profiles}
    server._client_factory = lambda p: make_bundle(upstream[p.name])
    for p in server.profiles.values():
        write_auth_json(p.codex_home, user_id=p.name)
    claim = Environments._claim
    attempts = []

    def take(manager, *args):
        attempts.append(manager.home.name)
        if manager.home.name == "p0":
            raise CloudEnvBusyError("Reservation lost")
        return claim(manager, *args)

    monkeypatch.setattr(Environments, "_claim", take)
    try:
        started, failed = call(server, "env_start", draft=True)
        assert not failed and started["profile"] == "p1", started
        assert attempts == ["p0", "p1"]
    finally:
        server.close()
    assert not upstream["p0"].discards and upstream["p1"].discards == ["owned"]


def test_duplicate_env_handles_adopt_and_stop_only_in_named_account(tmp_path, monkeypatch):
    from dot_bridge import env_access
    from test_mcp_compute import call, Compute, make_bundle

    server, _ = multi(tmp_path, 2, tool_set="full")
    upstream = {label: Compute() for label in server.profiles}
    server._client_factory = lambda p: make_bundle(upstream[p.name])
    monkeypatch.setattr(env_access, "secrets", SimpleNamespace(token_hex=lambda size: "1" * (size * 2)))
    managers = {}
    try:
        for label, p in server.profiles.items():
            b = make_bundle(upstream[label])
            manager = managers[label] = env_access.Environments(p.codex_home, b.backend, b.asb)
            assert manager.start(draft=True, transferable=True)["worker"] == HANDLE
        out, failed = call(server, "env_start", adopt_worker=HANDLE)
        assert failed and "Supply profile" in out["error"]
        for label in managers:
            out, failed = call(server, "env_start", adopt_worker=HANDLE, profile=label)
            assert not failed and out["adopted"] and out["profile"] == label
        out, failed = call(server, "env_stop", worker=HANDLE)
        assert failed and "Supply profile" in out["error"]
        out, failed = call(server, "env_stop", worker=HANDLE, profile="p0")
        assert not failed and out["profile"] == "p0"
        assert managers["p1"].record(HANDLE)["state"] == "running" and not upstream["p1"].discards
        out, failed = call(server, "env_status", worker=HANDLE, profile="p1")
        assert not failed and out["profile"] == "p1"
    finally:
        server.close()
    assert all(s.discards == ["owned"] for s in upstream.values())


@pytest.mark.parametrize(
    "offered, compute, full",
    [
        # Pin both tool listings, including route options on compute_up and skip_copy on compute_down.
        (
            False,
            "914a5005bd9862195b269ad552bb71844f254c3597d53bd3d12ac6c9e7598b29",  # PinnedSha256
            "f1f37ed94a99443c843a992a40e381ed7950b9d53bc4fe3d30e9198a59bf45b4",  # PinnedSha256
        ),
        (
            True,
            "5fea787c037572e77d1486769fd9634a90d9e04af23bc53bea94ccd5c521eb4f",  # PinnedSha256
            "e6e137b7e65edcb16645c347e1060e2ddad0e6207237d2fc4b9528365b6fe55a",  # PinnedSha256
        ),
    ],
)
def test_single_home_compute_and_full_discovery_bytes(tmp_path, monkeypatch, offered, compute, full):
    import hashlib
    from dot_bridge import compute_replace_gate
    from dot_bridge.mcp_stdio import McpDispatcher, _wire_json
    from dot_bridge.profiles import ProfileContext

    # Measured over the wire. One home keeps its list byte for byte. The job tool got request_id since, env_info docker_context, dot_analytics the client group, the env tools name the ones that take the linked PC, and a server without a folder for files marks those tools.
    monkeypatch.setattr(compute_replace_gate, "OFFERED", offered)
    for tool_set, digest in (("compute", compute), ("full", full)):
        server = McpDispatcher(ProfileContext("docs", tmp_path, "docs"), tool_set=tool_set)
        try:
            assert hashlib.sha256(_wire_json(server._handle_tools_list()).encode()).hexdigest() == digest
        finally:
            server.close()


def test_simultaneous_starts_and_named_retry_after_restart(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from conftest import write_auth_json
    from dot_bridge import compute_calls
    from test_mcp_compute import call

    server, _ = multi(tmp_path, 2, tool_set="compute")
    for p in server.profiles.values():
        write_auth_json(p.codex_home, user_id=p.name)
    started = Barrier(2)

    def start(manager, **kw):
        started.wait(5)
        put_lease(manager.home, HANDLE, kw["name"])
        return {"schema": "compute/1", "state": "ready", "handle": HANDLE}, 0

    monkeypatch.setattr(compute_calls, "up", start)

    def create(request_id):
        return server.handle_message(
            {
                "id": request_id,
                "method": "tools/call",
                "params": {"name": "compute_up", "arguments": {"name": "left" if request_id == 1 else "right"}},
            }
        )["result"]["structuredContent"]

    try:
        with ThreadPoolExecutor(2) as pool:
            a, b = pool.map(create, (1, 2))
        assert {a["profile"], b["profile"]} == set(server.profiles) and a["handle"] == b["handle"] == HANDLE
    finally:
        server.close()
    server, made = multi(tmp_path, 2, tool_set="compute")

    def resume(manager, **kw):
        assert kw["resume"] == HANDLE
        return {"schema": "compute/1", "state": "ready", "handle": HANDLE}, 0

    monkeypatch.setattr(compute_calls, "up", resume)
    try:
        out, failed = call(server, "compute_up", resume="right.dbr")
        assert not failed and made == [b["profile"]] and out["profile"] == b["profile"]
    finally:
        server.close()


def test_env_status_routes_worker_name_key_and_prefix(tmp_path, monkeypatch):
    from dot_bridge import env_access
    from dot_bridge.dots_workers import worker_key
    from dot_bridge.worker_plane import key_hash
    from test_mcp_compute import call
    from test_mcp_profiles import invoke, settle

    server, _ = multi(tmp_path, 2, tool_set="full")
    try:
        invoke(server, "spawn", name="sample", profile="p1", backend="codex", prompt="test")
        settle(server)
        team = next(iter(server._http_teams.values()))
        row = team._load(team._path("sample"))
        key = worker_key(row, row["helpers"][0])
        reached = []

        def open_target(home, backend, asb, *, worker, target):
            reached.append((home.name, worker))
            return SimpleNamespace(status=lambda: {"phase": "running", "status": "connected"}, info=lambda: {})

        monkeypatch.setattr(env_access, "open_target", open_target)
        for selector in ("sample", key, key_hash(key)[:8]):
            out, failed = call(server, "env_status", worker=selector)
            assert not failed and out["profile"] == "p1", out
        assert reached == [("p1", key)] * 3
    finally:
        server.close()


def test_named_compute_creation_is_serialized_across_entries(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from dot_bridge import compute_calls, mcp_profiles
    from test_mcp_compute import call

    monkeypatch.setattr(mcp_profiles, "ADMISSION_LOCK_SECONDS", 0.1)
    first, _ = multi(tmp_path, 2, tool_set="compute")
    second, _ = multi(tmp_path, 2, tool_set="compute")
    entered, release = Event(), Event()
    attempts = []

    def start(manager, **kw):
        attempts.append(manager.home.name)
        entered.set()
        assert release.wait(5)
        put_lease(manager.home, HANDLE, "build")
        return {"schema": "compute/1", "state": "ready", "handle": HANDLE}, 0

    monkeypatch.setattr(compute_calls, "up", start)
    try:
        with ThreadPoolExecutor(1) as pool:
            creating = pool.submit(call, first, "compute_up", profile="p0", name="build")
            try:
                assert entered.wait(5), creating.result(timeout=1)
                result, failed = call(second, "compute_up", profile="p1", name="build.dbr")
                assert failed and result["code"] == "busy"
            finally:
                release.set()
            assert not creating.result()[1]
        result, failed = call(second, "compute_up", profile="p1", name="build.dbr")
        assert failed and result["code"] == "compute_name_taken"
        assert attempts == ["p0"]
    finally:
        first.close()
        second.close()


def test_slow_home_allows_partial_inventory_but_blocks_ambiguous_mutations(tmp_path, monkeypatch):
    from threading import Event
    from dot_bridge import compute_calls, mcp_profile_leases, mcp_profiles
    from test_mcp_compute import call

    server, _ = multi(tmp_path, 2, tool_set="compute")
    release = Event()
    monkeypatch.setattr(mcp_profiles, "PROFILE_READ_SECONDS", 0.1)

    def inventory(manager, *, offline):
        if manager.home.name == "p0":
            release.wait(5)
        return {"resources": [{"kind": "configuration", "name": "available"}]}, 0

    def find(profile, value, **kwargs):
        if profile.name == "p0":
            release.wait(5)
        return HANDLE

    monkeypatch.setattr(compute_calls, "inventory", inventory)
    monkeypatch.setattr(mcp_profile_leases, "_find", find)
    try:
        report, _ = call(server, "compute_list", offline=True)
        assert report["profile_errors"] == {"p0": "busy"} and report["resources"][0]["profile"] == "p1"
        result, failed = call(server, "env_stop", worker=HANDLE)
        assert failed and result["code"] == "busy" and "Cannot check the registry on p0" in result["error"]
    finally:
        release.set()
        server.close()


def test_slow_verified_capacity_cannot_block_a_lease_start(tmp_path, monkeypatch):
    import time
    from threading import Event
    from conftest import write_auth_json
    from dot_bridge import compute_calls, mcp_profile_leases, mcp_profiles
    from test_mcp_compute import call

    server, _ = multi(tmp_path, 2, tool_set="compute")
    release = Event()
    for profile in server.profiles.values():
        write_auth_json(profile.codex_home, user_id=profile.name)

    def capacity(home, tool, args, *, manager=None):
        if home.name == "p0" and manager:
            release.wait(5)
        return 1

    monkeypatch.setattr(mcp_profiles, "PROFILE_READ_SECONDS", 0.15)
    monkeypatch.setattr(mcp_profile_leases, "capacity", capacity)
    attempts = []

    def start(manager, **kwargs):
        attempts.append(manager.home.name)
        return {"schema": "compute/1", "state": "ready", "handle": HANDLE}, 0

    monkeypatch.setattr(compute_calls, "up", start)
    try:
        began = time.monotonic()
        report, failed = call(server, "compute_up")
        assert not failed and report["profile"] == "p1" and attempts == ["p1"]
        assert report["profile_reason"] == "only responding profile"
        assert time.monotonic() - began < 4  # The home that hangs needs 5 s.
    finally:
        release.set()
        server.close()


def test_keyed_compute_start_replays_across_entries_after_a_safe_refusal(tmp_path, monkeypatch):
    from conftest import write_auth_json
    from dot_bridge import compute_calls
    from test_mcp_compute import call

    first, _ = multi(tmp_path, 2, tool_set="compute")
    second, _ = multi(tmp_path, 2, tool_set="compute")
    attempts = []

    def start(manager, **kwargs):
        attempts.append(manager.home.name)
        if manager.home.name == "p0":
            return {
                "schema": "compute/1",
                "state": "refused",
                "reason": "compute_slot_held",
                "before_dispatch": True,
            }, 1
        return {"schema": "compute/1", "state": "ready", "handle": HANDLE}, 0

    for profile in first.profiles.values():
        write_auth_json(profile.codex_home, user_id=profile.name)
    monkeypatch.setattr(compute_calls, "up", start)
    try:
        report, failed = call(first, "compute_up", plain=True, request_key="create")
        assert not failed and report["profile"] == "p1"
        second.router.route_context = second.profiles["p1"]
        report, failed = call(second, "compute_up", plain=True, request_key="create")
        assert not failed and report["replayed"] and report["profile"] == "p1" and report["handle"] == HANDLE
        report, failed = call(second, "compute_up", plain=False, request_key="create")
        assert failed and report["code"] == "request_key_conflict"
        assert attempts == ["p0", "p1"]
    finally:
        first.close()
        second.close()


def test_keyed_environment_start_never_resubmits_after_a_lost_reply(tmp_path, monkeypatch):
    from dot_bridge.env_access import Environments
    from dot_bridge.errors import BridgeError
    from test_mcp_compute import call

    first, _ = multi(tmp_path, 2, tool_set="compute")
    second, _ = multi(tmp_path, 2, tool_set="compute")
    attempts = []

    def uncertain(manager, **kwargs):
        attempts.append(manager.home.name)
        raise BridgeError("Lost reply", code="upstream_unavailable")

    monkeypatch.setattr(Environments, "start", uncertain)
    try:
        report, failed = call(first, "env_start", profile="p1", draft=True, request_key="lost")
        assert failed and report["code"] == "upstream_unavailable"
        report, failed = call(second, "env_start", draft=True, request_key="lost")
        assert failed and report["code"] == "submission_unresolved" and "p1" in report["error"]
        assert attempts == ["p1"]
    finally:
        first.close()
        second.close()


def test_auto_opens_credentials_only_for_a_selected_or_inspected_lease_home(tmp_path, monkeypatch):
    from conftest import write_auth_json
    from dot_bridge import compute_calls, mcp_profile_leases
    from test_mcp_compute import call

    server, _ = multi(tmp_path, 3, tool_set="compute")
    for p in server.profiles.values():
        write_auth_json(p.codex_home, user_id=p.name)
    checked = []
    load = mcp_profile_leases.load_auth_file

    def read(home):
        checked.append(home.name)
        return load(home)

    monkeypatch.setattr(mcp_profile_leases, "load_auth_file", read)
    monkeypatch.setattr(
        compute_calls, "up", lambda *a, **k: ({"schema": "compute/1", "state": "ready", "handle": HANDLE}, 0)
    )
    server.router.inspected.add("p1")
    try:
        report, failed = call(server, "compute_up", plain=True)
        assert not failed and report["profile"] == "p0"
        assert set(checked) == {"p1", "p0"}
    finally:
        server.close()


def test_cleanup_receipt_never_releases_a_lease_request_key(tmp_path, monkeypatch):
    from conftest import write_auth_json
    from dot_bridge import compute_calls
    from test_mcp_compute import call

    server, _ = multi(tmp_path, 2, tool_set="compute")
    for p in server.profiles.values():
        write_auth_json(p.codex_home, user_id=p.name)
    attempts = []

    def start(manager, **kwargs):
        attempts.append(manager.home.name)
        return {
            "schema": "compute/1",
            "state": "refused",
            "before_dispatch": True,
            "cleanup": "pending",
            "reason": "lease_busy",
        }, 1

    monkeypatch.setattr(compute_calls, "up", start)
    try:
        out, failed = call(server, "compute_up", request_key="cleanup")
        assert failed and out["profile"] == "p0" and out["cleanup"] == "pending"
        out, failed = call(server, "compute_up", request_key="cleanup")
        assert failed and out["code"] == "submission_unresolved" and attempts == ["p0"]
    finally:
        server.close()


def test_corrupt_sibling_lease_blocks_automatic_alias_routing(tmp_path, monkeypatch):
    from dot_bridge import compute_calls
    from test_mcp_compute import call

    server, _ = multi(tmp_path, 2, tool_set="compute")
    put_lease(server.profiles["p0"].codex_home, HANDLE, "work")
    other = put_lease(server.profiles["p1"].codex_home, HANDLE, "other")
    other.path.write_text('{"broken":{"mode":"unknown"}}')
    touched = []

    def status(manager, lease):
        touched.append(lease)
        return {"schema": "compute/1", "state": "ready"}, 0

    monkeypatch.setattr(compute_calls, "status", status)
    try:
        out, failed = call(server, "compute_status", lease="work")
        assert failed and out["code"] == "invalid_registry" and not touched
        out, failed = call(server, "compute_status", lease="work", profile="p0")
        assert not failed and out["profile"] == "p0" and touched == [HANDLE]
    finally:
        server.close()


def test_keyed_env_start_avoids_a_held_registry_and_replays_its_handle(tmp_path):
    from conftest import write_auth_json
    from dot_bridge.env_access import Environments
    from test_mcp_compute import call, Compute, make_bundle

    server, _ = multi(tmp_path, 2, tool_set="compute")
    upstream = {label: Compute() for label in server.profiles}
    server._client_factory = lambda p: make_bundle(upstream[p.name])
    for profile in server.profiles.values():
        write_auth_json(profile.codex_home, user_id=profile.name)
    manager = Environments(server.profiles["p0"].codex_home, None, None)
    manager.path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with manager.lock:
            first, failed = call(server, "env_start", draft=True, request_key="environment")
            assert not failed and first["profile"] == "p1"
        again, failed = call(server, "env_start", draft=True, request_key="environment")
        assert not failed and again["worker"] == first["worker"] and again["profile"] == first["profile"]
        assert again["replayed"] and len(server._standalone) == 1
    finally:
        server.close()


def test_client_construction_starts_no_program(tmp_path, monkeypatch):
    """On Windows the version query took longer than the combined server waits for a local list."""
    from unittest.mock import Mock
    from dot_bridge import backend
    from dot_bridge.auth import AuthManager

    detect = Mock(return_value="codex_cli_rs/9.9.9")
    monkeypatch.setattr(backend, "codex_cli_user_agent", detect)
    with backend.DotsBackendClient(AuthManager(tmp_path)) as client:
        detect.assert_not_called()
        assert client.user_agent == client.user_agent == "codex_cli_rs/9.9.9"
        detect.assert_called_once()


def test_listing_at_the_service_gets_network_time(tmp_path, monkeypatch):
    import time
    from dot_bridge import compute_calls, mcp_profiles
    from test_mcp_compute import call

    server, _ = multi(tmp_path, 2, tool_set="compute")
    monkeypatch.setattr(mcp_profiles, "PROFILE_READ_SECONDS", 0.1)

    hangs = {"p1": 3}

    def inventory(manager, *, offline):
        time.sleep(hangs.get(manager.home.name, 0) if offline else 0.5)
        return {"resources": [{"kind": "configuration", "name": manager.home.name}]}, 0

    monkeypatch.setattr(compute_calls, "inventory", inventory)
    try:
        report, failed = call(server, "compute_list")
        assert not failed and not report["profile_errors"], report
        assert {row["name"] for row in report["resources"]} == {"p0", "p1"}
        report, failed = call(server, "compute_list", offline=True)
        assert report["profile_errors"] == {"p1": "busy"}  # The other home answered, so this one hangs.
    finally:
        server.close()


def test_keyed_receipt_checks_the_login_in_its_home(tmp_path, monkeypatch):
    from conftest import write_auth_json
    from dot_bridge import compute_calls
    from test_mcp_compute import call

    first, _ = multi(tmp_path, 2, tool_set="compute")
    second, _ = multi(tmp_path, 2, tool_set="compute")
    home = first.profiles["p1"].codex_home
    attempts = []

    def start(manager, **kwargs):
        attempts.append(manager.home)
        return {"schema": "compute/1", "state": "ready", "handle": HANDLE}, 0

    monkeypatch.setattr(compute_calls, "up", start)
    args = dict(profile="p1", plain=True, request_key="same")
    try:
        write_auth_json(home, user_id="first")
        assert call(first, "compute_up", **args)[0]["handle"] == HANDLE
        write_auth_json(home, user_id="second")
        out, failed = call(second, "compute_up", **args)
        assert failed and out["code"] == "request_key_conflict" and "handle" not in out
        write_auth_json(home, user_id="first")
        out, failed = call(second, "compute_up", **args)
        assert not failed and out["replayed"] and out["handle"] == HANDLE
        assert attempts == [home]
    finally:
        first.close()
        second.close()
