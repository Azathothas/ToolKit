# SPDX-License-Identifier: 0BSD
"""Tailnet teardown and ownership hardening from the TOOL-57 dogfood review (items 35-45). Fakes only:
no tailnet, container or network is touched."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_tailnet_worker import ADDR, HOME, NODE_ID, TAG, FakeApi, FakePc, NodeAsb, oauth_file, seed_worker

from dot_bridge import tailnet_worker as tw
from dot_bridge.errors import BridgeError
from dot_bridge.tailnet_worker import (
    INSTALL_SCRIPT,
    JOIN_SCRIPT,
    LEAVE_SCRIPT,
    STATUS_SCRIPT,
    PcTailscale,
    TailnetConfig,
    TailnetJoinFailed,
    TailnetLeaveUnverified,
    TailnetUnavailable,
    TailnetWorkers,
    sha,
)
from dot_bridge.worker_plane import WorkerRegistry

OTHER_ID = "nOTHERWORKER456CNTRL"
OTHER_HOST = "dot-0ther0ne"


class HardNodeAsb(NodeAsb):
    """NodeAsb with seams: a failing status read, a lying or lost JOIN report, a failing LEAVE, a JOIN
    that waits on an event."""

    def __init__(self, api: FakeApi, pc: FakePc) -> None:
        super().__init__(api, pc)
        self.status_failures = 0
        self.status_calls = 0
        self.report_id: str | None = None
        self.join_lost = False
        self.leave_fails = False
        self.join_gate: threading.Event | None = None
        self.join_started = threading.Event()
        self.hosts: list[str] = []

    def _exec(self, fs, argv, req):
        if argv[:2] == ["sh", "-c"]:
            script = argv[2]
            if script == STATUS_SCRIPT:
                self.status_calls += 1
                if self.status_failures:
                    self.status_failures -= 1
                    raise BridgeError("ExecuteCommand failed (HTTP 503)", code="asb_rpc_error")
            if script == LEAVE_SCRIPT and self.leave_fails:
                raise BridgeError("ExecuteCommand failed (HTTP 503)", code="asb_rpc_error")
            if script == JOIN_SCRIPT:
                self.hosts.append(argv[4])
                self.join_started.set()
                if self.join_gate is not None:
                    assert self.join_gate.wait(10)
                if self.join_lost:
                    fs.pop(f"{HOME}/.dtn-k/key", None)
                    raise BridgeError("ExecuteCommand response lost", code="asb_rpc_error")
                res = super()._exec(fs, argv, req)
                if self.report_id:
                    res = {**res, "stdout": res["stdout"].replace(NODE_ID, self.report_id)}
                return res
        return super()._exec(fs, argv, req)


@pytest.fixture(autouse=True)
def _environment_is_the_container(monkeypatch):
    """These tests cover the tailnet lifecycle; environment verification has its own tests
    (test_orchestrator_leftovers.py)."""
    from dot_bridge.cloud_env import thread_environment_id

    monkeypatch.setattr(tw, "verified_environment_id", lambda asb, backend, tid: thread_environment_id(asb, tid))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(tw, "STATUS_RETRY_S", 0.0)
    api, pc = FakeApi(), FakePc()
    asb = HardNodeAsb(api, pc)
    cfg = TailnetConfig(oauth_file=oauth_file(tmp_path))
    workers = TailnetWorkers(tmp_path, asb, cfg, api_factory=lambda c: api, pc=pc, sleep=lambda s: None)
    return SimpleNamespace(api=api, pc=pc, asb=asb, cfg=cfg, workers=workers, home=tmp_path)


def record(rig, khash):
    return WorkerRegistry(rig.home / ".dot_bridge" / "workers").load()[khash]["tailnet"]


def other_device():
    return {"nodeId": OTHER_ID, "tags": [TAG], "hostname": OTHER_HOST, "connectedToControl": True}


# --- 35: a failed status read never deletes a node ---


def test_unreadable_status_leaves_a_joined_node_alone(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.workers.join(khash)
    rig.asb.status_failures = 10
    with pytest.raises(TailnetUnavailable) as exc:
        rig.workers.join(khash)
    assert exc.value.reason == "node_status_unknown"
    assert rig.api.deleted == [] and NODE_ID in rig.api.devices and len(rig.api.minted) == 1
    assert record(rig, khash)["status"] == "joined" and rig.asb.status_calls == tw.STATUS_ATTEMPTS


def test_a_transient_status_failure_is_retried_not_treated_as_stale(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.workers.join(khash)
    rig.asb.status_failures = tw.STATUS_ATTEMPTS - 1
    assert rig.workers.join(khash)["status"] == "joined"
    assert rig.api.deleted == [] and len(rig.api.minted) == 1


def test_remote_facts_reports_unknown_for_missing_status_json(rig):
    seed_worker(rig.home, rig.asb)
    rig.asb.status_failures = 1
    assert rig.workers.remote_facts("ccarenv_fake00000001")["known"] is False
    rig.asb.node_state = "NeedsLogin"
    facts = rig.workers.remote_facts("ccarenv_fake00000001")
    assert facts["known"] is True and facts["backend"] == "NeedsLogin"


# --- 37: the container's report never selects a device to delete ---


def test_failed_join_never_deletes_a_device_the_container_names(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.api.devices[OTHER_ID] = other_device()
    rig.asb.report_id = OTHER_ID
    rig.asb.backend_after_up = "NeedsLogin"  # the join fails at verify
    with pytest.raises(TailnetJoinFailed) as exc:
        rig.workers.join(khash)
    assert exc.value.step == "verify"
    assert OTHER_ID not in rig.api.deleted and OTHER_ID in rig.api.devices


def test_a_reported_node_id_is_recorded_only_when_the_api_shows_this_joins_hostname(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.api.devices[OTHER_ID] = other_device()
    rig.asb.report_id = OTHER_ID  # Running, right tag, but another worker's node
    rig.asb.leave_fails = True  # the container cannot clean up after itself
    with pytest.raises(TailnetJoinFailed) as exc:
        rig.workers.join(khash)
    assert exc.value.step == "verify"
    assert OTHER_ID in rig.api.devices and OTHER_ID not in rig.api.deleted
    # The device this join really created (its fresh hostname) is the one removed.
    assert rig.api.deleted == [NODE_ID] and NODE_ID not in rig.api.devices
    assert record(rig, khash).get("node_sha") is None


# --- 38: honest teardown ---


def test_a_record_without_node_identity_is_never_certified_gone(rig):
    khash = seed_worker(rig.home, rig.asb)
    assert rig.workers._delete_node({})["verified_gone"] is None
    rig.workers._set(khash, status="failed", tag=TAG)  # a legacy row: no node or hostname hash
    with pytest.raises(TailnetLeaveUnverified):
        rig.workers.leave(khash, None)
    t = record(rig, khash)
    assert t["status"] == "leave_unverified" and t["reason"] == "node_unknown" and t["verified_gone"] is False


def test_leave_uses_the_tag_stored_on_the_row(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.workers.join(khash)
    retagged = TailnetWorkers(
        rig.home,
        rig.asb,
        TailnetConfig(oauth_file=rig.cfg.oauth_file, tag="tag:other-workers"),
        api_factory=lambda c: rig.api,
        pc=rig.pc,
        sleep=lambda s: None,
    )
    rig.pc.peers.clear()  # the container is unreachable; only the API can remove the node
    res = retagged.leave(khash, None)
    assert res["verified_gone"] is True and rig.api.deleted == [NODE_ID] and rig.api.devices == {}


def test_an_unreadable_pc_check_is_not_absence_in_strict_mode(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.workers.join(khash)
    rig.pc.running = False
    with pytest.raises(TailnetLeaveUnverified) as exc:
        rig.workers.leave(khash, None)
    assert exc.value.details["reason"] == "pc_check_unavailable"
    t = record(rig, khash)
    assert t["status"] == "leave_unverified" and t["pc_check"] == "unavailable"
    # Non-strict (close, gc): the API proof stands and the unread PC check is recorded with it.
    res = rig.workers.leave(khash, None, strict=False)
    assert res["verified_gone"] is True and res["tailnet"]["pc_check"] == "unavailable"


def test_a_lost_join_response_is_found_later_by_its_hostname(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.asb.join_lost = True
    rig.asb.leave_fails = True
    with pytest.raises(BridgeError):
        rig.workers.join(khash)
    t = record(rig, khash)
    assert t["status"] == "failed" and t.get("host_sha") == sha(rig.asb.hosts[0]) and not t.get("node_sha")
    # The node registers late, after the failed join's own cleanup ran.
    rig.api.devices["nLATE"] = {"nodeId": "nLATE", "tags": [TAG], "hostname": rig.asb.hosts[0]}
    rig.api.devices[OTHER_ID] = other_device()
    res = rig.workers.leave(khash, None)
    assert res["verified_gone"] is True and rig.api.deleted == ["nLATE"] and OTHER_ID in rig.api.devices


def test_leave_during_a_join_is_deferred_to_the_join(rig, monkeypatch):
    monkeypatch.setattr(tw, "LEAVE_LOCK_WAIT_S", 0.05)
    khash = seed_worker(rig.home, rig.asb)
    rig.asb.join_gate = threading.Event()
    result: dict = {}
    thread = threading.Thread(target=lambda: result.update(view=rig.workers.join(khash)))
    thread.start()
    assert rig.asb.join_started.wait(5)
    res = rig.workers.leave(khash, None, strict=False)
    assert res["reason"] == "join_in_progress" and res["verified_gone"] is False
    assert record(rig, khash)["status"] == "joining"  # nothing claimed while the join runs
    with pytest.raises(TailnetLeaveUnverified):
        rig.workers.leave(khash, None)
    rig.asb.join_gate.set()
    thread.join(10)
    t = record(rig, khash)
    assert t["status"] == "left" and t["verified_gone"] is True and "leave_requested" not in t
    assert result["view"]["status"] == "left"
    assert rig.api.devices == {}


# --- 39: the reaper never overwrites a concurrent re-join ---


def test_reaper_does_not_mark_a_rejoined_row_left(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.workers.join(khash)
    rig.api.delete_leaves_device = True
    with pytest.raises(TailnetLeaveUnverified):
        rig.workers.leave(khash, None)
    rig.api.delete_leaves_device = False
    rig.api.devices.clear()
    listings = {"n": 0}
    real = rig.api.tagged_devices

    def listing(tag):
        listings["n"] += 1
        if listings["n"] == 2:  # after the reaper's snapshot: the worker re-joins with a new node
            rig.workers._set(khash, status="joined", node_sha="f" * 16)
        return real(tag)

    rig.api.tagged_devices = listing
    rig.workers.reap()
    t = record(rig, khash)
    assert t["status"] == "joined" and t["node_sha"] == "f" * 16


# --- 40: UTF-8 from this PC's Tailscale CLI ---


def test_pc_status_is_decoded_as_utf8():
    seen = {}

    def runner(argv, **kw):
        seen.update(kw)
        out = json.dumps({"BackendState": "Running", "Peer": {"k": {"ID": "n1", "HostName": "J\u00fcrgen-PC"}}})
        return SimpleNamespace(stdout=out, returncode=0)

    pc = PcTailscale("tailscale", runner=runner)
    assert pc.status()["Peer"]["k"]["HostName"] == "J\u00fcrgen-PC"
    assert seen["encoding"] == "utf-8" and seen["errors"] == "replace"
    pc.ping("x")
    assert seen["encoding"] == "utf-8"


# --- 41: a failed PC health check is surfaced ---


def test_join_surfaces_a_failed_pc_health_check(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.pc.running = False
    view = rig.workers.join(khash)
    assert view["status"] == "joined" and view["pc_online"] is False and view["reason"] == "pc_health_check_failed"


# --- 42: status shows only whether a relay is configured ---


def test_public_config_never_names_the_relay(tmp_path):
    cfg = TailnetConfig.from_env(environ={"DOT_BRIDGE_TS_CONTROL_RELAY": "https://relay.example.test"})
    public = cfg.public()
    assert public["control_relay_configured"] is True and "relay.example.test" not in json.dumps(public)
    assert (
        TailnetConfig.from_env(environ={"DOT_BRIDGE_TS_CONTROL_RELAY": "off"}).public()["control_relay_configured"]
        is False
    )


# --- 43: the in-container download uses a private temp name ---


def test_install_downloads_to_a_unique_temp_name():
    assert '"$tb.part"' not in INSTALL_SCRIPT and 'mktemp "$tb.part.XXXXXXXX"' in INSTALL_SCRIPT
    assert 'mv -f "$part" "$tb"' in INSTALL_SCRIPT


# --- 44: OAuth file encodings ---


def test_oauth_file_accepts_a_bom_and_refuses_utf16(tmp_path):
    bom = tmp_path / "bom.txt"
    bom.write_bytes(b"\xef\xbb\xbfclient_id=kFAKEID\r\nclient_secret=fake-secret-value\r\n")
    assert TailnetConfig(oauth_file=bom).credentials() == ("kFAKEID", "fake-secret-value")
    wide = tmp_path / "wide.txt"
    wide.write_bytes("client_id=kFAKEID\nclient_secret=x\n".encode("utf-16"))
    with pytest.raises(TailnetUnavailable) as exc:
        TailnetConfig(oauth_file=wide).credentials()
    assert exc.value.reason == "oauth_file_not_utf8"


# --- 36 and 45: ssh options ---


def test_ssh_options_keep_the_address_out_of_known_hosts_and_notices(tmp_path, monkeypatch):
    home = tmp_path / "home with space %h"
    home.mkdir()
    api, pc = FakeApi(), FakePc()
    asb = NodeAsb(api, pc)
    workers = TailnetWorkers(
        home, asb, TailnetConfig(oauth_file=oauth_file(tmp_path)), api_factory=lambda c: api, pc=pc, sleep=lambda s: 0
    )
    khash = seed_worker(home, asb)
    workers.join(khash)
    monkeypatch.setattr(tw.shutil, "which", lambda name: "/usr/bin/" + name)
    argv = workers.ssh_argv(khash, ["uptime"])
    opts = [argv[i + 1] for i, a in enumerate(argv) if a == "-o"]
    assert "LogLevel=ERROR" in opts and "HashKnownHosts=yes" in opts and "CheckHostIP=no" in opts
    alias = next(o for o in opts if o.startswith("HostKeyAlias="))
    assert ADDR not in alias and NODE_ID not in alias
    known = next(o for o in opts if o.startswith("UserKnownHostsFile="))
    assert known.startswith('UserKnownHostsFile="') and known.endswith('"') and "home with space %%h" in known
    assert sum(ADDR in a for a in argv) == 1 and argv[-2] == "agent@" + ADDR


def test_ssh_refuses_a_profile_path_with_a_double_quote(rig, monkeypatch):
    khash = seed_worker(rig.home, rig.asb)
    rig.workers.join(khash)
    monkeypatch.setattr(tw.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(tw, "_ensure_private_dir", lambda path: None)
    rig.workers.home = Path(str(rig.home) + '"q')
    with pytest.raises(BridgeError):
        rig.workers.ssh_argv(khash, [])
