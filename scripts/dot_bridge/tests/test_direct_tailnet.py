"""The direct road into the tailnet: the life of the service's node beside a leased machine (#191).

The service and Tailscale are stand-ins. The scripts for the machine are the real ones."""

import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_routes import admitted_row

from dot_bridge import cli
from dot_bridge import compute_admission as admission
from dot_bridge import compute_guest_tailnet as guest_node
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_maintenance as maintenance
from dot_bridge import compute_session as session
from dot_bridge import direct_tailnet as road
from dot_bridge import tailnet_worker as tw
from dot_bridge.errors import AsbRpcError, BridgeError

KEY = "tskey-auth-kSTANDIN1CNTRL-abcdefghijkl"
TAG = "tag:dot-cloud-workers"


class Tailscale:
    """The API, and the client of this PC."""

    def __init__(self):
        self.devices, self.keys, self.fail, self.minted, self.way = {}, set(), set(), 0, "direct"

    def join(self, name, hostname="container", age=0):
        made = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))
        address = f"100.64.0.{len(self.devices) + 1}"
        device = {"nodeId": name, "tags": [TAG], "hostname": hostname, "created": made, "addresses": [address]}
        device["name"] = name + ".tail1234.ts.net"
        self.devices[name] = device

    def hit(self, name):
        if name in self.fail:
            raise tw.TailnetUnavailable("api_unreachable", f"Tailscale {name} failed.")

    def mint_key(self, tag, *, expiry_s, description):
        self.hit("mint")
        self.keys.add("kid")
        self.minted += 1
        return "kid", KEY

    def revoke_key(self, kid):
        self.hit("revoke")
        self.keys.discard(kid)
        return 200

    def tagged_devices(self, tag):
        self.hit("list")
        return list(self.devices.values())

    def delete_device(self, name):
        return 200 if self.devices.pop(name, None) else 404

    def device_status(self, name):
        return 200 if name in self.devices else 404

    def path(self, node_sha):
        return self.way

    def status(self):
        return {"MagicDNSSuffix": "tail1234.ts.net"}


@pytest.fixture
def world(lease, monkeypatch):  # noqa: F811
    """A machine that starts, and for which the road was asked."""
    w = SimpleNamespace(m=lease.m, row=lease.row, home=lease.m.home, ts=Tailscale(), calls=[], fail={})
    w.container, w.comes = ["no_node", 1], True  # What the machine says, and which container it is.
    w.row["compute"]["direct_tailnet"] = {}
    monkeypatch.setattr(tw.TailnetConfig, "credentials", lambda self: ("id", "secret"))
    monkeypatch.setattr(road.time, "sleep", lambda s: None)
    monkeypatch.setattr(road, "NODE_WAIT_S", 0.2)

    def workers(manager, member):
        return tw.TailnetWorkers(w.home, None, tw.TailnetConfig(tag=TAG), api_factory=lambda _: w.ts, pc=w.ts)

    monkeypatch.setattr(guest_node, "workers", workers)
    w.workers = workers

    class Cloud:
        def __init__(self, asb):
            pass

        def hit(self, name):
            w.calls.append(name)
            w.noted = w.m.record(HANDLE)["compute"].get("direct_tailnet")
            if name in w.fail:
                raise w.fail[name]

        def read(self, config, draft):
            self.hit("read")
            return {"supported": True}

        def require_offer(self, state):
            pass

        def save(self, config, draft, key, state):
            assert key == KEY and (config, draft) == (w.row["environment_config_id"], "draft")
            self.hit("save")
            return state

        def restart(self, config, draft, state, *, detach=False):
            self.hit("detach" if detach else "restart")
            if detach:
                w.container = ["no_node", w.container[1] + 1]
            elif w.comes:
                w.ts.join(f"node{w.ts.minted}")
                w.container = ["up", w.container[1] + 1]
            else:
                w.container = ["lost", w.container[1] + 1]

    monkeypatch.setattr(road, "CloudVpn", Cloud)

    def look(m, row, address=None):
        if address is None:
            return tuple(w.container)
        own = w.ts.devices.get("node1", {}).get("addresses", [""])[0]
        return ("own" if address == f"{own}:443" else "other"), w.container[1]

    monkeypatch.setattr(road, "look_from", look)
    return w


class Crash(BaseException):
    """The process is killed here."""


def everything(home):
    return "".join(p.read_text(encoding="utf8", errors="replace") for p in home.rglob("*") if p.is_file())


def start(world):
    """What Environments.start does."""
    if road.order(world.m, HANDLE, world.row):
        road.arrived(world.m, HANDLE, world.row)


def test_a_new_machine_gets_a_node_and_the_end_of_the_lease_removes_it(world, monkeypatch):
    start(world)
    assert world.calls == ["read", "save", "restart"] and world.noted["key_id"] == "kid"
    note = world.m.record(HANDLE)["compute"]["direct_tailnet"]
    assert note["state"] == "on" and note["node_sha"] == tw.sha("node1")
    assert KEY not in everything(world.home)
    monkeypatch.setattr(world.m, "_wait", lambda environment, starting: {"phase": "deleted"})
    assert world.m.stop(HANDLE)["phase"] == "deleted"
    assert not world.ts.devices and not world.ts.keys and not world.m.records()


def test_only_the_option_or_the_setting_asks_for_it(tmp_path):
    parse = cli._build_parser().parse_args
    assert parse(["compute", "up", "--direct-tailnet"]).direct_tailnet and not parse(["compute", "up"]).direct_tailnet
    assert road.asked(tmp_path, False) is False and road.asked(tmp_path, True) is True
    config = tmp_path / "config.toml"
    config.write_text('[dot_bridge.compute]\ndirect_tailnet = "auto"\n')
    assert road.asked(tmp_path, False) is True
    config.write_text("[dot_bridge.compute]\ndirect_tailnet = 1\n")
    with pytest.raises(BridgeError, match="auto or off"):
        road.asked(tmp_path, False)


@pytest.mark.parametrize("step", ["read", "save", "restart", "mint", "list"])
def test_a_fault_costs_the_road_and_never_the_lease(world, step):
    if step in ("mint", "list"):
        world.ts.fail = {step}
    else:
        world.fail = {step: AsbRpcError("no", status_code=503)}
    start(world)  # Nothing is raised.
    seen = lifecycle.projection(world.home, HANDLE, world.row)["direct_tailnet"]
    assert seen["state"] == "off" and seen["reason"] and seen["detail"]
    assert world.container[0] == "no_node"  # The normal internet of the platform.
    assert step in ("restart", "list") or not world.ts.keys


def test_a_new_machine_whose_node_does_not_come_gets_its_internet_back(world):
    """A container with a VPN but without its node has no internet at all (measured 2026-12-25)."""
    world.comes = False
    start(world)
    note = world.row["compute"]["direct_tailnet"]
    assert world.calls[-2:] == ["read", "detach"] and world.container[0] == "no_node"
    assert not note["vpn"] and note["reason"] == "no_node"
    world.fail = {"detach": AsbRpcError("no", status_code=503)}
    with pytest.raises(road.RoadUnavailable):  # Then the start ends: such a machine is of no use.
        start(world)


def restarted(world):
    """The platform has started the container again: another one, and the key of its node is spent."""
    world.container = ["lost", world.container[1] + 1]


def test_a_restart_by_the_platform_takes_the_vpn_away_and_makes_no_key(world):
    start(world)
    restarted(world)
    assert road.heal(world.m, HANDLE, world.row) is True
    assert world.calls[3:] == ["read", "detach"] and world.ts.minted == 1 and world.container[0] == "no_node"
    seen = lifecycle.projection(world.home, HANDLE, world.m.record(HANDLE))["direct_tailnet"]
    assert seen["state"] == "off" and "gone for this lease" in seen["detail"]
    restarted(world)
    assert road.heal(world.m, HANDLE, world.row) is False  # It has nothing to do with the road any more.


def test_two_machines_that_start_together_both_find_their_own_node(world):
    """The node of a machine refuses its own address by a word of its own. Nothing is guessed."""
    join = world.ts.join
    world.ts.join = lambda name: (join("other-machine"), join(name), join("another"))
    world.ts.devices = {}
    (
        join("old", age=3600),
        join("guest", hostname="4v25g54d-draft-20261219000000000"),
        join("worker", "dot-0a1b2c3d"),
    )
    start(world)
    note = world.row["compute"]["direct_tailnet"]
    assert note["state"] == "on" and note["node_sha"] == tw.sha("node1")
    road.retire(world.m, HANDLE, world.row)
    assert set(world.ts.devices) == {"old", "guest", "worker", "other-machine", "another"}


def test_a_node_that_is_not_ours_is_never_taken(world):
    join = world.ts.join
    world.ts.join = lambda name: join("other-machine")
    start(world)
    note = world.row["compute"]["direct_tailnet"]
    assert note["reason"] == "node_unknown" and "node_sha" not in note and world.container[0] == "no_node"
    road.retire(world.m, HANDLE, world.row)
    assert set(world.ts.devices) == {"other-machine"}


# --- never a container in which programs of the user run ------------------------------------------------------------


def admitted(world):
    """A visit or a login has passed. From now on programs of the user can run in this container."""
    road.heal(world.m, HANDLE, world.row)
    return list(world.container), len(world.calls)


def lose_node(world):
    world.container = ["lost", world.container[1]]  # The same container. Only the node is gone.


@pytest.mark.parametrize(
    "case", ["plain", "unknown_id", "failed_repair", "half_repair", "silent_repair", "killed_repair", "late_look"]
)
def test_programs_of_the_user_are_never_ended(world, case):
    """Cases 1 to 5 of the review: every way in which an old or empty boot id could stand for a restart."""
    start(world)
    note = world.row["compute"]["direct_tailnet"]
    if case == "unknown_id":  # The machine was silent when the id should have been noted.
        note.pop("boot")
    if case in ("failed_repair", "killed_repair"):
        restarted(world)
        world.fail = {"detach": AsbRpcError("no", status_code=503) if case == "failed_repair" else Crash()}
        with suppress(Crash):
            assert road.heal(world.m, HANDLE, world.row) is False
        world.fail = {}
        if case == "killed_repair":  # The next visit goes on with it. Nothing has started in the container.
            assert road.heal(world.m, HANDLE, world.row) is True and world.container[0] == "no_node"
            note.update(vpn=True)
    if case == "late_look":  # The first look after a restart gets no answer. Then nothing starts, and nothing is noted.
        restarted(world)
        keep, world.container = world.container, [None, None]
        with pytest.raises(BridgeError) as caught:
            road.heal(world.m, HANDLE, world.row)
        assert caught.value.code == "cloud_env_offline"
        world.container = ["up", keep[1]]
    if case in ("half_repair", "silent_repair"):  # The container started again, but its VPN did not go away.
        restarted(world)
        after = ["lost", world.container[1] + 1] if case == "half_repair" else [None, None]
        with pytest.MonkeyPatch.context() as patch:

            def fails(m, row, note):
                world.container = after
                raise road.RoadUnavailable("no_internet", "It did not come back without the VPN.")

            patch.setattr(road, "detach", fails)
            assert road.heal(world.m, HANDLE, world.row) is False
        world.container = ["lost", 7] if case == "silent_repair" else after
    container, calls = admitted(world)
    lose_node(world)
    for _ in range(3):
        assert road.heal(world.m, HANDLE, world.row) is False
    assert world.container[1] == container[1] and len(world.calls) == calls
    assert road.heal(world.m, HANDLE, world.row, force=True) is True  # `compute repair --restart`
    assert world.container[0] == "no_node"


def test_a_restart_that_the_user_ended_does_not_go_on_later(world):
    """`compute repair --restart`, and Ctrl+C before the service was told. The programs still run."""
    start(world)
    admitted(world)
    lose_node(world)
    world.fail = {"read": Crash()}
    with pytest.raises(Crash):
        road.heal(world.m, HANDLE, world.row, force=True)
    world.fail, boot = {}, world.container[1]
    row = world.m.record(HANDLE)
    assert road.heal(world.m, HANDLE, row) is False and world.container == ["lost", boot]


def test_a_short_check_leaves_the_repair_to_the_timer(world, monkeypatch):
    start(world)
    restarted(world)
    calls = len(world.calls)
    monkeypatch.setattr(maintenance, "time_for_repair", lambda: False)
    with pytest.raises(BridgeError) as caught:  # Nothing may start in the container before it.
        road.heal(world.m, HANDLE, world.row)
    assert caught.value.code == "cloud_env_offline" and len(world.calls) == calls
    monkeypatch.setattr(maintenance, "time_for_repair", lambda: True)
    assert road.heal(world.m, HANDLE, world.row) is True


def test_a_start_whose_machine_stays_silent_ends(world, monkeypatch):
    road.order(world.m, HANDLE, world.row)
    monkeypatch.setattr(road, "look_from", lambda *a: (None, None))
    with pytest.raises(road.RoadUnavailable):
        road.arrived(world.m, HANDLE, world.row)
    assert world.calls.count("detach") == 2


@pytest.mark.parametrize("step", ["read", "detach", "after"])
def test_a_repair_that_was_killed_goes_on_at_the_next_visit(world, step):
    start(world)
    restarted(world)
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Crash):
        if step == "after":  # The container was told to start again.
            patch.setattr(road, "settled", Mock(side_effect=Crash()))
        world.fail = {} if step == "after" else {step: Crash()}
        road.heal(world.m, HANDLE, world.row)
    row = world.m.record(HANDLE)
    seen = lifecycle.projection(world.home, HANDLE, row)["direct_tailnet"]
    assert seen["reason"] == "no_internet" and "repair LEASE --restart" in seen["detail"]
    world.fail = {}
    assert road.heal(world.m, HANDLE, row) is (step != "after")
    note = world.m.record(HANDLE)["compute"]["direct_tailnet"]
    assert world.container[0] == "no_node" and not note["vpn"] and not note["healing"] and note["reason"] == "node_lost"


@pytest.mark.parametrize("step", ["save", "restart"])
def test_a_killed_start_is_cleaned_up_from_the_lease_record(world, step):
    world.fail = {step: Crash()}
    with pytest.raises(Crash):
        road.order(world.m, HANDLE, world.row)
    world.ts.join("node")
    road.retire(world.m, HANDLE, world.m.record(HANDLE))
    # Nothing tells which node it was. Tailscale removes an ephemeral one seconds after its machine.
    assert not world.ts.keys and set(world.ts.devices) == {"node"}


def test_reap_finishes_what_tailscale_did_not_take_at_the_end(world):
    start(world)
    world.ts.fail = {"list", "revoke"}
    road.retire(world.m, HANDLE, world.row)  # The lease ends all the same.
    ours = world.workers(None, None)
    assert road.reap(ours)["failed"] == 1
    world.ts.fail = set()
    assert road.reap(ours, dry_run=True) == {"found": 1, "removed": 0, "failed": 0} and world.ts.devices
    assert road.reap(ours) == {"found": 1, "removed": 1, "failed": 0} and not world.ts.devices
    assert road.reap(ours)["found"] == 0


# --- where a lost node is noticed -----------------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["up", "restart", "ident", "stop"])
def test_every_start_of_a_guest_looks_after_the_internet_first(world, monkeypatch, action):
    """The timer, an admission and the user's own `compute guest` all come through `control`."""
    from dot_bridge import compute_guest

    order = []
    world.row["compute"]["direct_tailnet"] = {"vpn": True, "state": "on"}
    monkeypatch.setattr(compute_guest, "local", lambda *a: None)
    monkeypatch.setattr(compute_guest, "known_kits", lambda member: [])
    monkeypatch.setattr(road, "heal", lambda *a: order.append("heal"))
    monkeypatch.setattr(compute_guest, "execute", lambda *a, **kw: order.append("guest") or "{}")
    compute_guest.control(world.m, HANDLE, world.row, action)
    assert order == (["heal", "guest"] if action in ("up", "restart") else ["guest"])


def test_an_admission_looks_after_the_internet_first(world, monkeypatch):
    row = admitted_row(SimpleNamespace(m=world.m, row=world.row))
    row["compute"].update(direct_tailnet={"vpn": True, "state": "on"})
    world.m._store(HANDLE, row)
    grant, order = row["compute"]["grant"], []
    monkeypatch.setattr(road, "heal", lambda *a: order.append("heal"))
    monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: grant)
    monkeypatch.setattr(session, "shell", Mock(side_effect=lambda *a, **kw: order.append("setup") or 1 / 0))
    with pytest.raises(ZeroDivisionError):
        admission.admit(world.m, HANDLE, row)
    assert order == ["heal", "setup"]


@pytest.mark.parametrize("changed", [False, True])
def test_only_its_own_flag_ends_programs_and_the_preview_says_so(world, monkeypatch, changed):
    from dot_bridge import compute_host as host

    start(world)
    world.row["state"] = "running"
    world.m._store(HANDLE, world.row)
    lose_node(world)
    rows = [{"path": "dbrelay", "difference": "changed", "action": "restore"}] if changed else []
    monkeypatch.setattr(host, "proof", lambda *a, **kw: None)
    monkeypatch.setattr(host, "inspect", lambda *a: {"manifest": "ok", "differences": []})
    monkeypatch.setattr(host, "installer", lambda *a: {})
    monkeypatch.setattr(host, "plan", lambda *a: ([dict(one) for one in rows], []))
    monkeypatch.setattr(host, "restore", lambda *a: {})
    monkeypatch.setattr(host, "lease_manifest", lambda *a: None)
    out, code = host.repair(world.m, HANDLE)
    assert code == 1 and "no internet" in out["detail"] and "ends every program" in out["detail"]
    assert out["next_argv"][-1] == ("--apply" if changed else "--restart")
    out, code = host.repair(world.m, HANDLE, apply=True)
    assert world.container[0] == "lost" and code == 1 and out["reason"] == "lease_no_internet"
    assert out["next_argv"][-1] == "--restart"
    out, code = host.repair(world.m, HANDLE, restart=True)
    assert world.container[0] == "no_node" and code == int(changed)
    assert cli._build_parser().parse_args(["compute", "repair", HANDLE, "--restart"]).restart is True


# --- the word in status, and the machine ----------------------------------------------------------------------------


@pytest.mark.parametrize(("way", "word"), [("direct", "direct"), ("relayed", "relayed"), (None, "up")])
def test_status_says_direct_or_relayed_only_as_measured(world, monkeypatch, way, word):
    start(world)
    installed = Mock()
    monkeypatch.setattr(road, "install", installed)
    world.ts.way = way
    road.observe(world.m, HANDLE, world.row, first=True)
    assert road.report(world.m.record(HANDLE)) == {"state": word} and installed.call_count == 1
    world.container[0] = "lost"
    road.observe(world.m, HANDLE, world.row)
    assert road.report(world.row) == {"state": word}  # Too soon to look again.
    world.row["compute"]["direct_tailnet"]["seen"] = 0
    road.observe(world.m, HANDLE, world.row)
    seen = road.report(world.row)
    assert seen["state"] == "off" and "no internet" in seen["detail"] and "repair LEASE --restart" in seen["detail"]


def test_a_lease_that_did_not_ask_is_left_alone(lease, monkeypatch):  # noqa: F811
    monkeypatch.setattr(road, "look_from", Mock(side_effect=AssertionError("asked the machine")))
    assert road.heal(lease.m, HANDLE, lease.row) is False and road.names(lease.row) is None
    assert lifecycle.projection(lease.m.home, HANDLE, lease.row)["direct_tailnet"] == {"state": "off"}
    road.retire(lease.m, HANDLE, lease.row)


def test_the_guests_router_learns_the_names_of_our_tailnet(world):
    assert road.names(world.row) is None
    start(world)
    assert road.names(world.row) == "tail1234.ts.net"
    restarted(world)
    road.heal(world.m, HANDLE, world.row)
    assert road.names(world.row) is None


@pytest.mark.parametrize("name", [None, "container", "container.tail1234.ts.net=out\nnext"])
def test_a_guest_without_names_gets_no_node_at_all(world, name):
    """Its router takes names only. So it would have the risk and no use."""
    join = world.ts.join
    world.ts.join = lambda one: (join(one), world.ts.devices[one].update(name=name))
    start(world)
    assert world.row["compute"]["direct_tailnet"]["state"] == "on"  # A plain container uses addresses.
    world.row["compute"].update(guest_options={}, direct_tailnet={})
    world.ts.devices.clear()
    world.ts.minted, world.container = 0, ["no_node", 5]
    start(world)
    note = world.row["compute"]["direct_tailnet"]
    assert (note["state"], note["reason"], note["vpn"]) == ("off", "no_names", False)


def test_a_guest_with_passt_is_refused_before_anything_is_allocated(world, monkeypatch):
    from dot_bridge import compute_draft, compute_guest

    home = world.home / "elsewhere"
    home.mkdir()
    with pytest.raises(BridgeError, match="passt cannot use the direct way .* its internet would depend on it"):
        road.asked(home, True, "passt")
    assert road.asked(home, True, "podnet") is True
    (home / "config.toml").write_text('[dot_bridge.compute]\ndirect_tailnet = "auto"\n')
    assert road.asked(home, False, "passt") is False and road.asked(home, False, "podnet") is True
    start(world)  # Podnet did not start, and the kit took passt by itself.
    world.row["compute"]["guest_net"] = "passt"
    seen = road.report(world.row)
    assert seen["state"] == "off" and seen["reason"] == "guest_network" and "passt" in seen["detail"]
    # The user's own `compute guest --net passt`.
    world.row["state"] = "running"
    world.row["compute"]["guest_options"] = {"net": "podnet"}
    world.m._store(HANDLE, world.row)
    monkeypatch.setattr(compute_guest, "require_compute_config", lambda name: None)
    monkeypatch.setattr(compute_draft, "access", lambda *a: None)
    monkeypatch.setattr(compute_guest, "prepare", Mock(side_effect=AssertionError("went on")))
    args = SimpleNamespace(handle=HANDLE, guest_action="up", net="passt", ram_percent=None, size=None)
    with pytest.raises(BridgeError, match="passt cannot use the direct way"):
        compute_guest.command(world.m, args)


@pytest.mark.parametrize("first", [None, "unknown", "other"])
def test_one_look_without_a_clear_answer_does_not_lose_the_node(world, monkeypatch, first):
    look, asked = road.look_from, []

    def once(m, row, address=None):
        if address:
            asked.append(address)
        return (first, 1) if address and len(asked) == 1 else look(m, row, *([address] if address else []))

    monkeypatch.setattr(road, "look_from", once)
    start(world)
    assert world.row["compute"]["direct_tailnet"]["state"] == "on" and len(asked) == 2 and "detach" not in world.calls


def test_a_foreign_node_is_asked_three_times_and_no_more(world, monkeypatch):
    asked = []
    join = world.ts.join
    world.ts.join = lambda name: join("other-machine")
    look = road.look_from
    monkeypatch.setattr(road, "look_from", lambda m, row, *a: (asked.append(a) if a else None) or look(m, row, *a))
    start(world)
    assert len(asked) == 3 and world.row["compute"]["direct_tailnet"]["reason"] == "node_unknown"


@pytest.mark.parametrize("who", ["heal", "observe"])
def test_a_node_that_refuses_for_a_moment_is_not_gone(world, monkeypatch, who):
    """Found by random runs: one such look during a repair, and status said that all is well for ever."""
    start(world)
    restarted(world)
    world.fail = {"detach": AsbRpcError("no", status_code=503)}
    assert road.heal(world.m, HANDLE, world.row) is False  # NO_INTERNET stands.
    look, seen = road.look_from, []
    monkeypatch.setattr(
        road, "look_from", lambda *a: seen.append(1) or (("no_node", 3) if len(seen) == 1 else look(*a))
    )
    note = world.row["compute"]["direct_tailnet"]
    if who == "heal":
        with pytest.raises(BridgeError):
            road.heal(world.m, HANDLE, world.row)
    else:
        note["seen"] = 0
        road.observe(world.m, HANDLE, world.row)
    assert note["vpn"] is True and note["reason"] == "no_internet"
    world.fail, world.container, note["seen"] = {}, ["no_node", 9], 0  # And here it is really gone.
    road.observe(world.m, HANDLE, world.row)
    assert note["vpn"] is False and note["reason"] == "node_lost"


def test_a_clock_that_was_set_back_does_not_stop_the_looks(world):
    start(world)
    world.container[0], world.row["compute"]["direct_tailnet"]["seen"] = "lost", time.time() + 9999
    road.observe(world.m, HANDLE, world.row)
    assert road.report(world.row)["reason"] == "no_internet"


def test_a_visit_of_the_timer_does_not_disturb_a_login():
    assert "direct_tailnet" in admission.PARALLEL


def answering(answer, *, stays=False):
    """A proxy on the loopback, or a port where nobody listens. `stays`: in two parts, and the connection stays open."""
    door = socket.create_server(("127.0.0.1", 0))
    address, kept = door.getsockname(), []

    def run():
        with suppress(OSError):
            while True:
                one = door.accept()[0]
                one.recv(4096)
                if stays:
                    kept.append(one)
                    one.sendall(answer[:-9])
                    time.sleep(0.2)
                one.sendall(answer[-9:] if stays else answer)
                if not stays:
                    one.close()

    if answer is None:
        door.close()
    else:
        threading.Thread(target=run, daemon=True).start()
    return address


FORBIDDEN = b"HTTP/1.1 403 Forbidden\r\n\r\nvpn_protected_destination"
NOT_READY = b"HTTP/1.1 503 Service Unavailable\r\n\r\nvpn_not_ready"
NO_ROUTE = b"HTTP/1.1 503 Service Unavailable\r\n\r\nVPN DNS or routing is unavailable"
FINE = b"HTTP/1.1 200 OK\r\n\r\n"


def look(tmp_path, node, platform, *address):
    boot = tmp_path / "boot_id"
    boot.write_text("1b4e28ba\n")
    program = road.LOOK.replace('("proxy",port)', f'("127.0.0.1",{{8088:{node[1]},8080:{platform[1]}}}[port])')
    program = program.replace('"/proc/sys/kernel/random/boot_id"', repr(str(boot)))
    out = subprocess.run([sys.executable, "-IB", "-c", program, *address], capture_output=True, text=True, timeout=30)
    word, found = out.stdout.split()
    assert found == "1b4e28ba", out.stderr
    return word


@pytest.mark.parametrize(
    ("node", "platform", "word"),
    [(None, FINE, "no_node"), (FORBIDDEN, FINE, "up"), (NOT_READY, NO_ROUTE, "lost"), (FORBIDDEN, NO_ROUTE, "lost")],
)
def test_the_machine_says_whether_its_internet_depends_on_a_lost_node(tmp_path, node, platform, word):
    assert look(tmp_path, answering(node), answering(platform)) == word


HEAD = b"HTTP/1.1 %b\r\nkeep-alive: timeout=5\r\n\r\n"


@pytest.mark.parametrize("stays", [False, True])
@pytest.mark.parametrize(
    ("answer", "word"),
    [
        (HEAD % b"403 Forbidden" + b"vpn_protected_destination", "own"),
        (HEAD % b"503 Service Unavailable" + b"reset reason: connection timeout", "other"),
        (HEAD % b"503 Service Unavailable" + b"reset reason: remote connection failure", "other"),
        (FINE, "other"),
        (HEAD % b"503 Service Unavailable" + b"vpn_not_ready", "unknown"),
        (HEAD % b"502 Bad Gateway" + b"something that nobody has seen yet", "unknown"),
    ],
)
def test_the_machine_tells_its_own_node_by_a_word_and_never_by_a_guess(tmp_path, answer, word, stays):
    closed, begun = answering(None), time.monotonic()
    assert look(tmp_path, answering(answer, stays=stays), closed, "100.64.0.1:443") == word
    assert time.monotonic() - begun < 12  # Not the 20 s of a node that says nothing.


MINE = "Host mine\n    HostName 100.64.0.9\nHost own\n    HostName 100.64.0.9\n    ProxyCommand mine %h\n"


@pytest.mark.parametrize("guest", [False, True])
def test_a_machine_gets_the_program_and_its_ssh_settings_stay(world, tmp_path, monkeypatch, guest):
    from dot_bridge import compute_guest

    home = tmp_path / "machine"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh/config").write_text(MINE)
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}

    def run(argv, **options):
        done = subprocess.run([sys.executable, *argv[1:]], env=env, capture_output=True, text=True)
        return {"exit_code": done.returncode, "stdout": done.stdout}

    world.m.service.execute = lambda env_id, argv, **options: run(argv)
    monkeypatch.setattr(compute_guest, "direct", lambda manager, row, argv, **options: run(argv))
    if guest:
        world.row["compute"]["guest_options"] = {}
    for _ in range(2):
        road.install(world.m, world.row)
    assert (home / ".ssh/config").read_text() == MINE + "Match all\nInclude dot-bridge-tailnet.conf\n"
    program = (home / ".local/bin/dbr-dial").read_text()
    assert ("\nNODE = None\n" in program) is guest and ('\nNODE = ("proxy", 8088)\n' in program) is not guest


@pytest.mark.skipif(os.name == "nt", reason="the ssh of a Linux machine")
@pytest.mark.parametrize("taken", [True, False])
def test_ssh_takes_the_dial_program_for_the_tailnet_and_for_nothing_else(tmp_path, taken):
    config = tmp_path / "config"
    config.write_text(MINE + "Match all\n" + road.SSH_CONFIG)
    names = {
        True: ("100.64.0.9", "100.127.255.1", "box.tail1234.ts.net", "mine"),
        False: ("100.63.0.1", "100.128.0.1", "github.com", "own"),
    }
    for name in names[taken]:
        out = subprocess.run(["ssh", "-G", "-F", str(config), name], capture_output=True, text=True).stdout
        assert ("dbr-dial" in out) is taken, name


@pytest.mark.skipif(os.name != "posix", reason="Linux SSH file permissions")
@pytest.mark.parametrize("original", [b"Host own\r\n    User me\r\n", b"# old encoding: \xe9\nHost last"])
def test_install_keeps_config_bytes_and_permissions(tmp_path, original):
    folder = tmp_path / ".ssh"
    folder.mkdir()
    path = folder / "config"
    path.write_bytes(original)
    path.chmod(0o640)
    for _ in range(2):
        subprocess.run(
            [sys.executable, "-IB", "-c", road.INSTALL, "dial", road.SSH_CONFIG],
            env={**os.environ, "HOME": str(tmp_path)},
            check=True,
        )
    assert (
        path.read_bytes()
        == original + (b"" if original.endswith(b"\n") else b"\n") + b"Match all\nInclude dot-bridge-tailnet.conf\n"
    )
    assert path.stat().st_mode & 0o777 == 0o640
