# SPDX-License-Identifier: 0BSD
"""Slot visibility across offline CLI, capability, quota and MCP projections."""

import hashlib
import errno
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_fix_f import dots, server, tool  # noqa: F401

from dot_bridge import compute_draft, compute_lifecycle, dot_limits, mcp_compute, owned_compute, status, worker_plane
from dot_bridge.agents import AgentTeam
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
    report["holder"]["kind"] = "fork"
    assert mcp_compute.compact(report, 0, http=True)["holder"] == dict(label, kind="fork")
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


@pytest.mark.parametrize("schema", [None, compute_draft.SCHEMA, compute_draft.SCHEMA + 1])
def test_release_pending_requires_same_receipt(tmp_path, schema):
    root = compute_root(tmp_path, None)
    slot = ContainerLock.compute(root, "cfg")
    held = slot.acquire(client="env", worker=HANDLE, session=HANDLE)
    row = dict(
        mode="draft",
        state="cleanup_pending",
        release_pending=True,
        account=root.name,
        environment_config_id="cfg",
        compute=dict(reservation=held),
    )
    if schema is not None:
        row["compute"]["schema"] = schema
    manager = Environments(tmp_path, None, None)
    manager._save({HANDLE: row})
    for same in (True, False):
        if not same:
            slot._write(slot.path, dict(held, since=0))
        label = dict(handle=HANDLE, kind="draft", profile="current")
        view = compute_lifecycle.projection(tmp_path, HANDLE, row)
        assert view.get("holder") == (label if same else None)
        if schema != compute_draft.SCHEMA:
            assert view["next_argv"] is None
        assert dot_limits.quota(tmp_path).get("holders", []) == ([label] if same else [])
        assert status.status_screen(tmp_path)["managed_compute"].get("holders", []) == ([label] if same else [])


@pytest.mark.parametrize("names", [("alpha", "beta"), ("beta", "alpha")])
def test_shared_home_has_no_verified_label(tmp_path, monkeypatch, names):
    from dot_bridge.slot_holders import holder, unknown_holder

    config = tmp_path / "profiles.json"
    config.write_text(json.dumps({"profiles": {n: {"codexHomeDir": str(tmp_path)} for n in names}}))
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(config))
    assert holder(tmp_path, HANDLE, "draft") == unknown_holder()


def test_occupied_peer_draft_member_visibility(two_profiles_env):
    alpha, beta = (two_profiles_env[k] for k in ("alpha", "beta"))
    claims = SimpleNamespace(chatgpt_user_id="test-member")
    auth = SimpleNamespace(read=lambda **_: SimpleNamespace(account_id="workspace", claims=claims))
    asb = SimpleNamespace(auth=auth)
    root = compute_root(alpha, asb)
    slot = ContainerLock.compute(root, "cfg")
    held = slot.acquire(client="env", worker=HANDLE, session=HANDLE)
    manager = Environments(beta, None, asb)
    row = dict(
        mode="draft",
        state="running",
        account=root.name,
        environment_config_id="cfg",
        compute=dict(
            context=dict(profile=str(beta), account=root.name, principal=root.parent.name),
            reservation=held,
            generation=HANDLE,
        ),
    )
    manager._save({HANDLE: row})
    assert slots(alpha, asb)[slot.dir.name[:14]] == dict(handle=HANDLE, profile="beta", kind="draft")
    viewer = Environments(alpha, None, asb)
    assert viewer._draft_entry(slot.dir, held)["owner_profile"] == "beta"
    claims.chatgpt_user_id = "other-member"
    assert viewer._draft_entry(slot.dir, held)["state"] == "owner_unverified"
    hidden = slots(alpha, asb)
    assert hidden["draft"] == dict(handle=None, profile=None, kind="unverified")
    assert slot.dir.name[:14] not in hidden


@pytest.mark.parametrize("active", [False, True])
def test_legacy_agent_and_queue_views(active):
    gate = SimpleNamespace(holder=lambda: None, cooldown_left=lambda: 0)
    team = SimpleNamespace(
        _container_lock=lambda: gate,
        _managed_queue=lambda: [1],
        _managed_agent_busy=lambda: active,
        _slot_holder=lambda busy: None,
    )
    slot = AgentTeam._managed_slot(team, None)
    assert not slot["free"] and slot["retry_after_s"] == 120
    if active:
        assert slot["holder"]["kind"] == "unverified"
    else:
        assert slot["state"] == "queued" and "holder" not in slot


@pytest.mark.parametrize("args", [{}, {"refresh": True}, {"slot_only": True}])
@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_capability_holder_visibility(tmp_path, dots, args, transport):  # noqa: F811
    d = server(tmp_path, dots)
    home = tmp_path / "home"
    owner = d._stdio_owner if transport == "stdio" else json.dumps(["principal", "first"])
    try:
        manager = Environments(home, dots.backend, dots.asb)
        root = compute_root(home, dots.asb)
        manager._save({HANDLE: dict(mode="fork", state="running", account=root.name, owner="session-custody")})
        ContainerLock.compute(root).acquire(client="fixture", worker=HANDLE, session=HANDLE)
        for scope in (owner, json.dumps(["principal", "second"])):
            mcp_compute._owners(d)[HANDLE] = scope if transport == "stdio" else owner
            msg = {"id": 7, "method": "tools/call", "params": {"name": "bridge_capabilities", "arguments": args}}
            transport_args = {} if transport == "stdio" else dict(scope=scope, http_client=("test", ""))
            result = d.handle_message(msg, **transport_args)["result"]["structuredContent"]
            if scope == owner:
                labels = [result["managed_slot"]["holder"]] if args.get("slot_only") else result["quota"]["holders"]
                assert labels == [dict(handle=HANDLE, profile="current", kind="fork")]
            else:
                assert HANDLE not in str(result)
                if "managed_slot" in result:
                    assert not result["managed_slot"]["free"] and result["managed_slot"]["retry_after_s"] > 0
    finally:
        d.close()


def test_quota_keeps_the_holder_across_a_transient_sharing_error(tmp_path, monkeypatch):
    from dot_bridge import fileio

    manager = Environments(tmp_path, None, None)
    manager._save({HANDLE: dict(mode="fork", state="running", account="offline")})
    original = Path.open
    busy = PermissionError(errno.EACCES, "sharing violation")
    attempts = []

    def open_record(path, *args, **kwargs):
        if path == manager.path:
            attempts.append(path)
            if len(attempts) == 1:
                raise busy
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_record)
    monkeypatch.setattr(fileio, "_transient", lambda exc: exc is busy)
    quota = dot_limits.quota(tmp_path)
    assert quota["holders"] == [dict(handle=HANDLE, profile="current", kind="fork")], quota
    assert len(attempts) == 2


@pytest.mark.parametrize("http", [True, False])
def test_full_quota_scopes_lease_holders(tmp_path, dots, http):  # noqa: F811
    from test_mcp_compute import call, scope
    from test_mcp_compute import server as full_server

    d = full_server(tmp_path, tool_set="full", bundle=dots)
    try:
        manager = Environments(tmp_path, dots.backend, dots.asb)
        manager._save({HANDLE: dict(mode="draft", state="running", owner="session-custody")})
        dots.quota.snapshot.side_effect = lambda **_: {"dot": dot_limits.snapshot(tmp_path)}
        for allowed in (False, True):
            owner = scope("first") if http else d._stdio_owner
            mcp_compute._owners(d)[HANDLE] = owner if allowed else scope("second")
            private, failed = call(d, "dot_quota", http=http, scope=scope("first"))
            assert not failed and HANDLE not in str(private)
            result, failed = call(d, "dot_quota", http=http, scope=scope("first"), include_personal=True)
            assert not failed
            assert (HANDLE in str(result)) == allowed, result["dot"]["holders"]
            assert result["dot"]["holders"][0]["kind"] == ("draft" if allowed else "unverified")
    finally:
        d.close()


@pytest.mark.parametrize("path", ["/v1/analytics", "/v1/quota", "/v1/codex/usage"])
def test_sessionless_http_quota_shows_only_occupancy(tmp_path, path):
    from provider_harness import Harness

    h = Harness(tmp_path)
    try:
        manager = Environments(h.home, h.backend, h.asb)
        manager._save({HANDLE: dict(mode="draft", state="running", owner="session-custody")})
        snapshot = dot_limits.snapshot(h.home)
        h.bundle.quota.snapshot.return_value = {"dot": snapshot}
        h.bundle.ledger.summarize.return_value = {}
        response = h.get(path).json()
        assert HANDLE not in str(response)
        assert response["dot"]["holders"] == [dict(handle=None, profile=None, kind="unverified")]
        assert snapshot["holders"][0]["handle"] == HANDLE
    finally:
        h.stop()


@pytest.mark.parametrize("mode", ["fork", "draft"])
def test_interrupted_standalone_release(tmp_path, monkeypatch, mode):
    manager = Environments(tmp_path, None, None)
    root = compute_root(tmp_path, None)
    config = "cfg" if mode == "draft" else None
    row = dict(account=root.name, mode=mode, state="cleanup_pending", environment_config_id=config)
    manager._save({HANDLE: row})
    slot = ContainerLock.compute(root, config)
    receipt = slot.acquire(client="env", worker=HANDLE, session=HANDLE)

    def interrupt(**kwargs):
        raise InterruptedError

    monkeypatch.setattr(slot, "release", interrupt)
    monkeypatch.setattr(manager, "_reservation", lambda _: slot)
    with pytest.raises(InterruptedError):
        manager._settle_stopped(HANDLE, row)
    assert manager.record(HANDLE)["release_pending"] and slot.holder() == receipt
    label = dict(kind=mode, handle=HANDLE, profile="current")
    assert dot_limits.quota(tmp_path)["holders"] == [label]
    assert status.status_screen(tmp_path)["managed_compute"]["holders"] == [label]
    assert label in slots(tmp_path, None).values()
    slot._write(slot.path, dict(receipt, since=0))
    assert label not in dot_limits.quota(tmp_path).get("holders", [])


@pytest.mark.parametrize("verbose", [False, True])
def test_stdio_mixed_inventory(verbose):
    other = "env-" + "b" * 32
    own = dict(kind="lease", name=HANDLE, state="running", action_argv=["recover", HANDLE])
    rows = [
        own,
        dict(kind="configuration", name="mine"),
        dict(kind="slot", name="profile", state="free"),
        *(dict(kind=kind, name=other) for kind in ("lease", "environment", "draft")),
        dict(
            kind="slot",
            name="draft-12345678",
            state="held",
            holder=dict(kind="draft", handle=other),
            action_argv=["recover", other],
        ),
    ]
    report = dict(resources=rows, errors={"lease " + other: "unreadable"}, status="partial")
    out = mcp_compute._listing(report, 0, verbose=verbose, http=False, owned={HANDLE}, scope_stdio=True)
    assert [r["name"] for r in out["resources"]] == [HANDLE, "mine", "profile", "draft"]
    assert out["resources"][-1]["holder"]["kind"] == "unverified"
    assert other not in str(out) and "12345678" not in str(out)
    if verbose:
        assert out["resources"][0] == own


def test_cleanup_draft_names_follow_ownership(two_profiles_env, monkeypatch):
    alpha, beta = (two_profiles_env[k] for k in ("alpha", "beta"))
    claims = SimpleNamespace(chatgpt_user_id="member")
    asb = SimpleNamespace(auth=SimpleNamespace(read=lambda **_: SimpleNamespace(account_id="workspace", claims=claims)))
    root = compute_root(beta, asb)
    slot = ContainerLock.compute(root, "config")
    slot.acquire(client="env", worker=HANDLE, session=HANDLE)
    manager = Environments(beta, None, asb)
    manager._save(
        {
            HANDLE: dict(
                mode="draft",
                state="running",
                account=root.name,
                member_digest=root.parent.name,
                environment_config_id="config",
            )
        }
    )
    viewer = Environments(alpha, None, asb)
    monkeypatch.setattr(viewer, "_check_fork", lambda _: None)
    alias = slot.dir.name[:14]
    out = viewer.gc()
    assert out["other_leases"][alias]["owner_profile"] == "beta" and out["active"] == [alias] and not out["pending"]
    claims.chatgpt_user_id = "another-member"
    out = viewer.gc()
    assert alias not in str(out) and HANDLE not in str(out)
    assert out["pending"] == ["draft"] and out["cleanup"]["draft"]["state"] == "owner_unverified"
    assert slot.owns(HANDLE)


OTHER = "env-" + "b" * 32
TAKEN = dict(mode="draft", state="running", environment_config_id="cfg")


def refused_start(monkeypatch, home, root, **compute):
    """Every start of this profile meets the real slot choice, whose configurations are taken."""
    from dot_bridge import compute_admission, env_access

    def start(self, **options):
        row = dict(mode="draft", state="starting", created=1.0, account=root.name, **compute)
        return self._claim(None, OTHER, row, root, ["cfg"] if compute else ["cfg", "cfg-2"])

    monkeypatch.setattr(env_access.Environments, "start", start)
    monkeypatch.setattr(compute_admission, "selection", lambda *a: "dot-bridge compute")
    monkeypatch.setattr(env_access, "compute_root", lambda *a: root)


@pytest.mark.parametrize("tool_name", ["compute_up", "env_start"])
@pytest.mark.parametrize("http", [True, False])
def test_a_refused_start_names_only_leases_of_the_session(tmp_path, dots, monkeypatch, tool_name, http):  # noqa: F811
    from test_mcp_compute import call, scope
    from test_mcp_compute import server as full_server

    d = full_server(tmp_path, tool_set="full" if tool_name == "env_start" else "compute", bundle=dots)
    try:
        root = compute_root(tmp_path, dots.asb)
        compute = {"publication": {"name": "dot-bridge compute"}, "session_bound": True}
        Environments(tmp_path, dots.backend, dots.asb)._save({HANDLE: dict(TAKEN, account=root.name, owner="custody")})
        refused_start(monkeypatch, tmp_path, root, **({"compute": compute} if tool_name == "compute_up" else {}))
        ContainerLock.compute(root, "cfg-2").note_refused(60)
        args = {"plain": True} if tool_name == "compute_up" else {"draft": True}
        for allowed in (False, True):
            owner = scope("first") if http else d._stdio_owner
            mcp_compute._owners(d)[HANDLE] = owner if allowed else scope("second")
            out, failed = call(d, tool_name, http=http, scope=scope("first"), **args)
            if tool_name == "env_start":  # The tool layer replaces the text of this code.
                assert failed and out["error_code"] == "cloud_env_busy" and HANDLE not in json.dumps(out)
                continue
            assert failed and out["error_code"] == "compute_slot_held", out
            assert (HANDLE in json.dumps(out)) == allowed, out
            assert ("does not manage" in out["error"]) != allowed
            assert out["next"]["tool"] == ("compute_status" if allowed else "compute_list")
    finally:
        d.close()


def test_a_reserved_configuration_names_only_a_verified_holder(two_profiles_env):
    from dot_bridge.env_access import paused_slot
    from dot_bridge.errors import CloudEnvBusyError

    home, peer = two_profiles_env["alpha"], two_profiles_env["beta"]
    root = compute_root(home, None)
    key = "c" * 64
    row = dict(mode="draft", compute={"publication": {"name": "dot-bridge compute 2"}})
    slot = ContainerLock.compute(root, "cfg")
    slot.acquire(client="private", worker=key, session="secret-session")
    refusal = paused_slot(home, root, row, slot, CloudEnvBusyError("Busy."))
    text = str(refusal) + json.dumps(refusal.details)
    assert "'dot-bridge compute 2' is reserved by a holder that no profile" in text
    assert key not in text and "secret-session" not in text

    fork = ContainerLock.compute(root)
    fork.acquire(client="env", worker=HANDLE, session=HANDLE)
    Environments(peer, None, None)._save({HANDLE: dict(mode="fork", state="running", account=root.name)})
    refusal = paused_slot(home, root, dict(mode="fork"), fork, CloudEnvBusyError("Busy."))
    assert f"The fork slot is reserved by {HANDLE} (fork, profile beta)" in str(refusal)
    assert refusal.details["label"] == dict(handle=HANDLE, profile="beta", kind="fork")


def test_every_draft_reservation_has_one_row_that_says_what_it_blocks(tmp_path):
    root = compute_root(tmp_path, None)
    published = {c: {"name": f"dot-bridge compute {c}"} for c in ("own", "foreign", "paused", "free")}
    (tmp_path / ".dot_bridge").mkdir(exist_ok=True)
    (tmp_path / ".dot_bridge/cloud-readiness.json").write_text(json.dumps({"publications": published}))
    row = dict(mode="draft", state="running", account=root.name, environment_config_id="own")
    Environments(tmp_path, None, None)._save({HANDLE: row})
    slot = {c: ContainerLock.compute(root, c) for c in (*published, "unknown")}
    slot["own"].acquire(client="env", worker=HANDLE, session=HANDLE)
    slot["own"].note_refused(60)  # An older pause under a held reservation blocks nothing more.
    # The workspace path is visible in recovery advice. Use distinct fixture identifiers
    # so an ordinary directory named "private" cannot masquerade as a disclosed holder.
    foreign_worker = "foreign-worker-canary"
    foreign_session = "foreign-session-canary"
    for config in ("foreign", "unknown"):
        slot[config].acquire(client="env", worker=foreign_worker, session=foreign_session)
    slot["paused"].dir.mkdir(parents=True)
    slot["paused"].note_refused(60)
    out = owned_compute.inventory(tmp_path, None, None, offline=True)
    rows = [r for r in out["resources"] if r["kind"] == "slot" and r["name"] not in ("profile", "account")]
    found = {(r["name"], r["state"], r.get("configuration"), (r.get("holder") or {}).get("handle")) for r in rows}
    assert len(rows) == 4 and found == {
        (slot["own"].dir.name[:14], "held", None, HANDLE),
        ("draft", "held", "dot-bridge compute foreign", None),
        ("draft", "held", None, None),
        (slot["paused"].dir.name[:14], "cooldown", "dot-bridge compute paused", None),
    }, rows
    assert all(value not in json.dumps(rows) for value in (foreign_worker, foreign_session))


@pytest.mark.parametrize("http", [True, False])
def test_the_queue_names_no_worker_of_another_principal(tmp_path, dots, http):  # noqa: F811
    d = server(tmp_path, dots)
    try:
        ContainerLock(tmp_path / "home").acquire(
            client="fixture", worker="hidden-name", session="private", generation="g"
        )
        msg = {
            "id": 7,
            "method": "tools/call",
            "params": {"name": "bridge_capabilities", "arguments": {"slot_only": True}},
        }
        extra = dict(scope=json.dumps(["principal", "one"]), http_client=("test", "")) if http else {}
        slot = d.handle_message(msg, **extra)["result"]["structuredContent"]["managed_slot"]
        assert slot["queue_holder"]["state"] == "held" and "private" not in json.dumps(slot)
        assert ("hidden-name" in json.dumps(slot)) is not http
    finally:
        d.close()


def test_an_unverified_label_cannot_authorize_the_refusal_detail(tmp_path):
    from dot_bridge.slot_holders import unknown_holder

    report = {
        "reason": "compute_name_taken",
        "holder": unknown_holder(),
        "detail": f"The name belongs to {HANDLE}.",
        "next_argv": ["status", HANDLE],
    }
    mcp_compute.scope_slot_refusal(None, None, SimpleNamespace(home=tmp_path), report)
    assert HANDLE not in json.dumps(report)
    assert "another name" in report["detail"]


def test_a_reservation_refusal_allows_the_holder_to_keep_working(tmp_path):
    from dot_bridge import env_access
    from dot_bridge.errors import CloudEnvBusyError

    manager = Environments(tmp_path, None, None)
    root = compute_root(tmp_path, None)
    slot = ContainerLock.compute(root, "cfg")
    slot.acquire(client="env", session=HANDLE, worker=HANDLE)
    row = dict(TAKEN, account=root.name, compute={"alias": "busy"})
    manager._save({HANDLE: row})
    for error in (
        env_access.held_slot(tmp_path, row, HANDLE, row),
        env_access.taken_name(tmp_path, "busy", {HANDLE: row}),
        env_access.paused_slot(tmp_path, root, row, slot, CloudEnvBusyError("Busy.")),
        mcp_compute.SLOT_TAKEN,
    ):
        assert error is not None
        text = str(error).lower()
        assert "another" in text and all(word not in text for word in ("compute down", "end it", "end that lease"))


@pytest.mark.parametrize("remaining, delay", [(22, 22), (22.5, 23)])
def test_reservation_cooldown_matches_lock_status(tmp_path, monkeypatch, remaining, delay):
    monkeypatch.setattr(ContainerLock, "cooldown_left", lambda self: remaining)
    slot = worker_plane.managed_reservation_status(tmp_path, None, None, {})
    assert slot["retry_after_s"] == delay


def test_stopping_slot_over_http_offers_only_the_poll(tmp_path, dots, monkeypatch):  # noqa: F811
    d = server(tmp_path, dots)
    gate = SimpleNamespace(
        holder=lambda: dict(state="stopping"), cooldown_left=lambda: 0, _busy=lambda _: SimpleNamespace(retry_after=7)
    )
    monkeypatch.setattr(AgentTeam, "_container_lock", lambda self: gate)

    def poll(tool, arguments, http=True):
        msg = {"id": 7, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        transport = dict(scope=json.dumps(["principal", "first"]), http_client=("test", "")) if http else {}
        return d.handle_message(msg, **transport)["result"]["structuredContent"]["managed_slot"]

    try:
        local = poll("bridge_capabilities", {"slot_only": True}, http=False)
        assert local["operator_only"] == "dot_bridge env gc"
        remote = poll(**local["next_call"])
        assert "dot_bridge" not in str(remote)
        monkeypatch.setattr(gate, "holder", lambda: None)
        assert poll(**remote["next_call"])["free"]
    finally:
        d.close()
