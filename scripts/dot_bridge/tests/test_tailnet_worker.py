# SPDX-License-Identifier: 0BSD
"""Opt-in tailnet nodes for managed-container workers: configuration, join, health, leave with
verification, the reaper, SSH argv, the worker_spawn and worker_plane hooks. Every step runs against
fakes; a minted key, node id, hostname or address never reaches a log, the registry or an error."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from test_agent_tools import call, client, long_waits
from test_cloud_env import EnvAsb
from test_worker_plane import FakeBackend

from dot_bridge import tailnet_worker as tw
from dot_bridge.cli import _build_parser
from dot_bridge.errors import BridgeError, redact_text
from dot_bridge.tailnet_worker import (
    INSTALL_SCRIPT,
    JOIN_SCRIPT,
    LEAVE_SCRIPT,
    STATUS_SCRIPT,
    TailnetConfig,
    TailnetJoinFailed,
    TailnetLeaveUnverified,
    TailnetUnavailable,
    TailnetWorkers,
    leave_before_archive,
    safe_view,
    sha,
)
from dot_bridge.worker_plane import WorkerRegistry, key_hash

KEY = "tskey-auth-kFAKE1CNTRL-SECRETSECRETSECRET01"
SECRET = "tskey-client-kFAKE2CNTRL-OAUTHSECRETVALUE99"
NODE_ID = "nFAKENODE123CNTRL"
ADDR = "192.0.2.10"
HOME = "/home/user"
TAG = "tag:dot-cloud-workers"


class FakeApi:
    def __init__(self) -> None:
        self.devices: dict[str, dict[str, Any]] = {}
        self.minted: list[dict[str, Any]] = []
        self.revoked: list[str] = []
        self.deleted: list[str] = []
        self.delete_leaves_device = False

    def mint_key(self, tag, *, expiry_s, description):
        self.minted.append({"tag": tag, "expiry_s": expiry_s, "description": description})
        return "kid-1", KEY

    def revoke_key(self, key_id):
        self.revoked.append(key_id)
        return 200

    def delete_device(self, node_id):
        self.deleted.append(node_id)
        if not self.delete_leaves_device:
            self.devices.pop(node_id, None)
        return 200

    def device_status(self, node_id):
        return 200 if node_id in self.devices else 404

    def list_devices(self):
        return list(self.devices.values())

    def tagged_devices(self, tag):
        return [d for d in self.devices.values() if tag in d["tags"]]


class FakePc:
    def __init__(self) -> None:
        self.peers: dict[str, dict[str, Any]] = {}
        self.pings: list[str] = []
        self.running = True

    def status(self):
        if not self.running:
            raise TailnetUnavailable("pc_tailscale_not_running")
        return {"BackendState": "Running", "Peer": dict(self.peers)}

    def peer(self, node_sha):
        for p in self.status()["Peer"].values():
            if sha(p["ID"]) == node_sha:
                return p
        return None

    def ping(self, addr):
        self.pings.append(addr)
        return True


class NodeAsb(EnvAsb):
    """EnvAsb whose container runs the tailnet scripts against FakeApi/FakePc."""

    def __init__(self, api: FakeApi, pc: FakePc) -> None:
        super().__init__()
        self.api, self.pc = api, pc
        self.install_exit, self.install_out = 0, ""
        self.up_rc, self.up_err, self.keyfile = 0, "", "removed"
        self.backend_after_up = "Running"
        self.scripts: list[str] = []
        self.argv_seen: list[list[str]] = []
        self.node_state = "none"

    def _exec(self, fs, argv, req):
        self.argv_seen.append(list(argv))
        if argv[:2] != ["sh", "-c"]:
            return super()._exec(fs, argv, req)
        script, args = argv[2], argv[4:]
        self.scripts.append(script)
        ok = {"exit_code": 0, "stdout": "", "stderr": ""}
        if script == tw.PROXY_INSTALL:
            return ok
        if script == INSTALL_SCRIPT:
            assert args[0].endswith("/scripts/tailbridge") and len(args[1]) == 64 and args[2].startswith("dot-")
            if self.install_exit:
                return {**ok, "exit_code": self.install_exit, "stdout": self.install_out}
            self.node_state = "NeedsLogin"
            return {**ok, "stdout": f"HOME_DIR={HOME}\nSTATE=NeedsLogin\nNATIVE=stock:0,ids:0\n"}
        if script == JOIN_SCRIPT:
            host, tag = args
            key = fs.pop(HOME + "/.dtn-k/key", b"").decode()
            assert key == KEY
            if self.up_rc:
                return {
                    **ok,
                    "stdout": f"KEYFILE={self.keyfile}\nUP={self.up_rc}\nERR={self.up_err}\nSTATUS_JSON\n"
                    + json.dumps({}),
                }
            self.node_state = self.backend_after_up
            self.api.devices[NODE_ID] = {"nodeId": NODE_ID, "tags": [tag], "hostname": host, "connectedToControl": True}
            self.pc.peers["k"] = {"ID": NODE_ID, "HostName": host, "TailscaleIPs": [ADDR, "fd7a::1"], "Online": True}
            status = {"BackendState": self.node_state, "Self": {"ID": NODE_ID, "Tags": [tag], "HostName": host}}
            return {**ok, "stdout": f"KEYFILE={self.keyfile}\nUP=0\nSTATUS_JSON\n" + json.dumps(status)}
        if script == STATUS_SCRIPT:
            status = {"BackendState": self.node_state, "Self": {"ID": NODE_ID, "Tags": [TAG]}}
            return {**ok, "stdout": "STATUS_JSON\n" + json.dumps(status)}
        if script == LEAVE_SCRIPT:
            if self.node_state != "none":
                self.api.devices.pop(NODE_ID, None)  # an ephemeral logout removes the node
                self.pc.peers.clear()
            self.node_state = "none"
            return {**ok, "stdout": "LOGOUT=0\nSTOP=0\nDONE\n"}
        if "id-helper" in script:
            fs[HOME + "/.dtn-k/id-helper"] = fs.pop("/tmp/.dtn-id-helper")
            return ok
        raise AssertionError("unexpected script")


def oauth_file(tmp_path: Path) -> Path:
    (tmp_path / "cfg").mkdir(exist_ok=True)
    path = tmp_path / "cfg" / "oauth.txt"
    path.write_text(f"client_id=kFAKEID\nclient_secret={SECRET}\n", encoding="utf-8")
    return path


def seed_worker(home: Path, asb: NodeAsb, *, status: str = "active", mode: str = "managed") -> str:
    khash = key_hash("agent:x:w")
    reg = WorkerRegistry(home / ".dot_bridge" / "workers")
    reg.root.mkdir(parents=True, exist_ok=True)
    tid = "thread-1"
    asb.managed.add(tid)
    asb.meta[tid] = {}
    asb.container_of[tid] = "ccarenv_fake00000001"
    asb.files["ccarenv_fake00000001"] = {}
    with reg.lock:
        reg.save({khash: {"thread_id": tid, "status": status, "environment": {"mode": mode}, "created_at": "x"}})
    return khash


@pytest.fixture(autouse=True)
def _environment_is_the_container(monkeypatch):
    """These tests cover the tailnet lifecycle; environment verification has its own tests
    (test_orchestrator_leftovers.py)."""
    from dot_bridge.cloud_env import thread_environment_id

    monkeypatch.setattr(tw, "verified_environment_id", lambda asb, backend, tid: thread_environment_id(asb, tid))


@pytest.fixture
def rig(tmp_path):
    api, pc = FakeApi(), FakePc()
    asb = NodeAsb(api, pc)
    cfg = TailnetConfig(oauth_file=oauth_file(tmp_path))
    workers = TailnetWorkers(tmp_path, asb, cfg, api_factory=lambda c: api, pc=pc, sleep=lambda s: None)
    return SimpleNamespace(api=api, pc=pc, asb=asb, cfg=cfg, workers=workers, home=tmp_path)


def everything_written(home: Path) -> str:
    """Every byte the bridge persisted under the profile."""
    files = (home / ".dot_bridge").rglob("*")
    return "\n".join(
        p.read_text(encoding="utf-8", errors="replace")
        for p in files
        if p.is_file() and p.suffix not in (".lock", ".owner")
    )


def assert_nothing_identifying(text: str) -> None:
    for needle in (KEY, SECRET, NODE_ID, ADDR, "OAUTHSECRET", "SECRETSECRET"):
        assert needle not in text
    assert "dot-" not in text.replace("dot-cloud-workers", "").replace("dot_bridge", "")


# --- configuration ---


def test_config_needs_an_explicit_oauth_file_and_never_echoes_it(tmp_path):
    cfg = TailnetConfig.from_env(environ={})
    with pytest.raises(TailnetUnavailable) as exc:
        cfg.credentials()
    assert exc.value.code == "tailnet_unavailable" and exc.value.details["reason"] == "oauth_file_not_configured"
    assert cfg.public()["oauth_file_configured"] is False and cfg.control_relay == tw.CONTROL_RELAY_DEFAULT
    good = TailnetConfig.from_env(environ={"DOT_BRIDGE_TS_OAUTH_FILE": str(oauth_file(tmp_path))})
    assert good.credentials() == ("kFAKEID", SECRET)
    assert SECRET not in json.dumps(good.public()) and str(tmp_path) not in json.dumps(good.public())
    bad = tmp_path / "bad.txt"
    bad.write_text("client_id=only\n", encoding="utf-8")
    with pytest.raises(TailnetUnavailable) as exc:
        TailnetConfig(oauth_file=bad).credentials()
    assert exc.value.reason == "oauth_file_invalid"
    with pytest.raises(TailnetUnavailable) as exc:
        TailnetConfig(oauth_file=tmp_path / "missing").credentials()
    assert exc.value.reason == "oauth_file_unreadable"
    with pytest.raises(BridgeError):
        TailnetConfig.from_env(environ={"DOT_BRIDGE_TAILBRIDGE_COMMIT": "a" * 40})
    pinned = TailnetConfig.from_env(
        environ={
            "DOT_BRIDGE_TAILBRIDGE_COMMIT": "b" * 40,
            "DOT_BRIDGE_TAILBRIDGE_SHA256": "c" * 64,
            "DOT_BRIDGE_TS_CONTROL_RELAY": "off",
            "DOT_BRIDGE_TS_DERP_WS_STOCK": "0",
        }
    )
    assert pinned.tailbridge_url.endswith("/" + "b" * 40 + "/scripts/tailbridge")
    assert pinned.control_relay is None and pinned.derp_ws_stock is False
    with pytest.raises(BridgeError):
        TailnetConfig(tag="cloud-agents")


def test_redaction_covers_tailscale_keys():
    for key in (KEY, SECRET, "tskey-api-kABCDEFGH-0123456789abcdef"):
        assert "<redacted-tskey>" in redact_text(f"error: invalid key {key} rejected")
        assert key not in redact_text(key)


def test_api_errors_carry_route_and_status_only():
    sent = []

    class Res:
        def __init__(self, status, body):
            self.status, self.body = status, body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(self.body).encode()

    def opener(req, timeout):
        sent.append((req.get_method(), req.full_url, dict(req.header_items()), req.data))
        if req.full_url.endswith("/oauth/token"):
            return Res(200, {"access_token": "bearer-xyz", "expires_in": 3600})
        if req.full_url.endswith("/tailnet/-/keys"):
            return Res(200, {"id": "kid", "key": KEY})
        import urllib.error

        raise urllib.error.HTTPError(req.full_url, 403, "no", {}, None)

    api = tw.TailscaleApi("cid", SECRET, opener=opener)
    assert api.mint_key(TAG, expiry_s=300, description="d") == ("kid", KEY)
    body = json.loads(sent[1][3])
    assert body["capabilities"]["devices"]["create"] == {
        "reusable": False,
        "ephemeral": True,
        "preauthorized": True,
        "tags": [TAG],
    }
    assert body["expirySeconds"] == 300 and sent[1][2]["Authorization"] == "Bearer bearer-xyz"
    api.mint_key(TAG, expiry_s=300, description="guest", persistent=True)
    create = json.loads(sent[-1][3])["capabilities"]["devices"]["create"]
    assert create == {"reusable": False, "ephemeral": False, "preauthorized": True, "tags": [TAG]}
    marker = "a" * 32
    api.mint_key(TAG, expiry_s=300, description="guest", enrollment_id=marker)
    create = json.loads(sent[-1][3])["capabilities"]["devices"]["create"]
    assert create["nodeAttributes"] == {"custom:computeEnrollment": marker}
    with pytest.raises(ValueError):
        api.mint_key("", expiry_s=300, description="guest", persistent=True)
    assert api.delete_device(NODE_ID) == 403
    with pytest.raises(TailnetUnavailable) as exc:
        api.tagged_devices(TAG)
    assert NODE_ID not in str(exc.value) and "403" in str(exc.value)
    assert len([s for s in sent if s[1].endswith("/oauth/token")]) == 1  # bearer reused


# --- join ---


def test_join_installs_mints_injects_and_records_hashes_only(rig):
    khash = seed_worker(rig.home, rig.asb)
    view = rig.workers.join(khash)
    assert view["status"] == "joined" and view["tag"] == TAG and view["derp"] == "websocket"
    assert view["node"] == sha(NODE_ID)[:12] and view["tailbridge"] == tw.TAILBRIDGE_PINNED_REF[:12]
    assert rig.api.minted == [{"tag": TAG, "expiry_s": 300, "description": "dot_bridge " + khash[:8]}]
    assert rig.pc.pings == [ADDR] and rig.api.revoked == []
    # The key reached the container only through WriteFile, never through a command line.
    writes = [r for n, r in rig.asb.unary_calls if n == "WriteFile" and r["path"].endswith("/.dtn-k/key")]
    assert len(writes) == 1 and base64.b64decode(writes[0]["data_base64"]).decode() == KEY
    assert all(KEY not in " ".join(argv) for argv in rig.asb.argv_seen)
    assert rig.asb.scripts.index(INSTALL_SCRIPT) < rig.asb.scripts.index(JOIN_SCRIPT)
    record = WorkerRegistry(rig.home / ".dot_bridge" / "workers").load()[khash]["tailnet"]
    assert set(record) >= {"node_sha", "host_sha"} and record["status"] == "joined"
    assert_nothing_identifying(everything_written(rig.home))
    # A healthy node is not joined twice.
    assert rig.workers.join(khash)["status"] == "joined" and len(rig.api.minted) == 1
    assert rig.asb.scripts.count(tw.PROXY_INSTALL) == 2


def test_join_reports_the_probe_reason_as_tailnet_unavailable(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.asb.install_exit, rig.asb.install_out = 3, f"HOME_DIR={HOME}\nREASON=control_unreachable_403\n"
    with pytest.raises(TailnetUnavailable) as exc:
        rig.workers.join(khash)
    assert exc.value.details == {"reason": "control_unreachable_403"} and rig.api.minted == []
    view = rig.workers.status(khash)["workers"][0]
    assert view["status"] == "failed" and view["error_code"] == "tailnet_unavailable"
    assert view["reason"] == "control_unreachable_403"


def test_join_refuses_non_managed_closed_and_unconfigured(rig, tmp_path):
    khash = seed_worker(rig.home, rig.asb, mode="none")
    with pytest.raises(TailnetUnavailable) as exc:
        rig.workers.join(khash)
    assert exc.value.reason == "not_managed"
    khash = seed_worker(rig.home, rig.asb, status="archived")
    with pytest.raises(TailnetUnavailable) as exc:
        rig.workers.join(khash)
    assert exc.value.reason == "worker_closed"
    bare = TailnetWorkers(tmp_path, rig.asb, TailnetConfig(), api_factory=lambda c: rig.api, pc=rig.pc)
    with pytest.raises(TailnetUnavailable) as exc:
        bare.join(khash)
    assert exc.value.reason == "oauth_file_not_configured" and rig.asb.scripts == []


def test_failed_up_revokes_the_key_cleans_up_and_redacts(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.asb.up_rc, rig.asb.up_err = 1, f"backend error: invalid key: {KEY}"
    with pytest.raises(TailnetJoinFailed) as exc:
        rig.workers.join(khash)
    assert exc.value.code == "tailnet_join_failed" and exc.value.step == "up"
    assert KEY not in str(exc.value) and "<redacted-tskey>" in str(exc.value)
    assert rig.api.revoked == ["kid-1"] and LEAVE_SCRIPT in rig.asb.scripts
    assert_nothing_identifying(everything_written(rig.home) + str(exc.value.details))


def test_an_unremoved_key_file_or_wrong_state_fails_the_join(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.asb.keyfile = "present"
    with pytest.raises(TailnetJoinFailed) as exc:
        rig.workers.join(khash)
    assert exc.value.step == "key_cleanup" and rig.api.devices == {}
    rig.asb.keyfile, rig.asb.backend_after_up = "removed", "NeedsLogin"
    with pytest.raises(TailnetJoinFailed) as exc:
        rig.workers.join(khash)
    assert exc.value.step == "verify" and rig.api.devices == {}


def test_a_restarted_daemon_is_replaced_by_a_fresh_join(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.workers.join(khash)
    rig.asb.node_state = "NeedsLogin"  # memory state lost after a daemon restart
    assert rig.workers.join(khash)["status"] == "joined"
    assert len(rig.api.minted) == 2 and rig.api.deleted == [NODE_ID]


# --- leave and reaper ---


def test_leave_deletes_and_verifies_api_404_and_pc_absence(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.workers.join(khash)
    rig.asb.node_state = "Running"
    res = rig.workers.leave(khash, rig.workers.env_for(khash))
    assert res["left"] is True and res["verified_gone"] is True and res["tailnet"]["status"] == "left"
    assert rig.api.devices == {} and rig.pc.peers == {}
    assert not (rig.home / ".dot_bridge" / "tailnet").exists() or not any(
        "known_hosts" in p.name for p in (rig.home / ".dot_bridge" / "tailnet").iterdir()
    )
    assert rig.workers.leave(khash)["note"] == "not joined"


def test_unverified_leave_is_typed_and_recorded_for_the_reaper(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.workers.join(khash)
    rig.api.delete_leaves_device = True
    with pytest.raises(TailnetLeaveUnverified) as exc:
        rig.workers.leave(khash, None)
    assert exc.value.code == "tailnet_leave_unverified"
    assert rig.workers.status(khash)["workers"][0]["status"] == "leave_unverified"
    rig.api.delete_leaves_device = False
    rig.api.devices.clear()
    rig.workers.reap()
    assert rig.workers.status(khash)["workers"][0]["status"] == "left"


def test_reaper_deletes_only_old_offline_unheld_devices(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.workers.join(khash)
    old = "2026-01-01T00:00:00Z"
    rig.api.devices.update(
        {
            "nOLD": {"nodeId": "nOLD", "tags": [TAG], "lastSeen": old, "created": old, "connectedToControl": False},
            "nONLINE": {
                "nodeId": "nONLINE",
                "tags": [TAG],
                "lastSeen": old,
                "created": old,
                "connectedToControl": True,
            },
            "nNEW": {"nodeId": "nNEW", "tags": [TAG], "created": tw._now_iso(), "connectedToControl": False},
            "nOTHER": {"nodeId": "nOTHER", "tags": ["tag:cloud-agents"], "lastSeen": old, "created": old},
        }
    )
    preview = rig.workers.reap(dry_run=True)
    assert preview["tagged"] == 4 and preview["held"] == 1 and preview["recent_or_online"] == 2
    assert preview["unknown"] == 1 and preview["deleted"] == preview["failed"] == 0 and preview["dry_run"]
    assert "nOLD" in rig.api.devices
    res = rig.workers.reap()
    assert res["deleted"] == 0 and "nOLD" in rig.api.devices and NODE_ID in rig.api.devices
    assert {"nONLINE", "nNEW", "nOTHER"} <= set(rig.api.devices)
    assert "nOLD" not in json.dumps(res)


# --- status and SSH ---


def test_status_and_live_checks_show_only_safe_fields(rig):
    khash = seed_worker(rig.home, rig.asb)
    rig.workers.join(khash)
    rig.asb.node_state = "Running"
    out = rig.workers.status(live=True)
    live = out["workers"][0]["live"]
    assert live == {
        "node_backend": "Running",
        "node_matches": True,
        "pc_sees_node": True,
        "pc_online": True,
        "ping": True,
    }
    assert out["config"]["oauth_file_configured"] is True
    assert_nothing_identifying(json.dumps(out))
    assert safe_view({"status": "joined", "node_sha": "a" * 16, "host_sha": "b" * 16}) == {
        "status": "joined",
        "node": "a" * 12,
    }


def test_ssh_and_scp_argv_resolve_the_address_in_memory(rig, monkeypatch):
    khash = seed_worker(rig.home, rig.asb)
    with pytest.raises(TailnetUnavailable):
        rig.workers.ssh_argv(khash, [])
    rig.workers.join(khash)
    monkeypatch.setattr(tw.shutil, "which", lambda name: "/usr/bin/" + name)
    argv = rig.workers.ssh_argv(khash, ["-tt", "uptime"])
    native = Path(tw.bridge_env.get("SystemRoot", r"C:\Windows")) / "System32/OpenSSH"

    def expected(tool):
        path = native / (tool + ".exe")
        return str(path) if tw.os.name == "nt" and path.is_file() else "/usr/bin/" + tool

    assert argv[0] == expected("ssh") and argv[-3:] == ["agent@" + ADDR, "-tt", "uptime"]
    assert "StrictHostKeyChecking=accept-new" in argv
    scp = rig.workers.ssh_argv(khash, ["local.txt", ":/workspace/x"], scp=True)
    assert scp[0] == expected("scp") and scp[-2:] == ["local.txt", f"agent@{ADDR}:/workspace/x"]
    with pytest.raises(BridgeError):
        rig.workers.ssh_argv(khash, ["a", "b"], scp=True)


def test_cli_parses_the_tailnet_verbs():
    parser = _build_parser()
    args = parser.parse_args(["tailnet", "ssh", "--worker", "cloudy", "--", "-tt", "uptime"])
    assert args.command == "tailnet" and args.tailnet_verb == "ssh" and args.argv == ["--", "-tt", "uptime"]
    args = parser.parse_args(["tailnet", "join", "--worker", "w", "--tailscale-oauth-file", "f"])
    assert args.tailscale_oauth_file == "f"
    assert parser.parse_args(["tailnet", "reap", "--dry-run"]).dry_run
    assert parser.parse_args(["tailnet", "status", "--live"]).live


# --- hooks ---


@pytest.fixture
def patched(tmp_path, monkeypatch):
    api, pc = FakeApi(), FakePc()
    monkeypatch.setattr(tw, "TailscaleApi", lambda cid, secret: api)
    monkeypatch.setattr(tw, "PcTailscale", lambda cli=None: pc)
    monkeypatch.setenv("DOT_BRIDGE_TS_OAUTH_FILE", str(oauth_file(tmp_path)))
    return api, pc


def test_leave_hook_never_raises_and_marks_unverified(tmp_path, patched, monkeypatch):
    api, pc = patched
    asb = NodeAsb(api, pc)
    khash = seed_worker(tmp_path, asb)
    pool = SimpleNamespace(home=tmp_path, asb=asb, registry=WorkerRegistry(tmp_path / ".dot_bridge" / "workers"))
    assert leave_before_archive(pool, khash, None) is None  # no tailnet record: nothing to do
    TailnetWorkers(tmp_path, asb, TailnetConfig.from_env()).join(khash)
    monkeypatch.delenv("DOT_BRIDGE_TS_OAUTH_FILE")
    res = leave_before_archive(pool, khash, None)
    assert res["verified_gone"] is False
    row = pool.registry.load()[khash]["tailnet"]
    assert row["status"] == "leave_unverified" and row["reason"] == "oauth_file_not_configured"


def test_agent_spawn_tailnet_validation(tmp_path, monkeypatch):
    monkeypatch.delenv("DOT_BRIDGE_TS_OAUTH_FILE", raising=False)
    bundle = SimpleNamespace(
        asb=EnvAsb(), backend=FakeBackend(), ledger=Mock(), quota=Mock(), sessions=Mock(), ws=None, delegates=Mock()
    )
    a = client(tmp_path, "host", bundle)
    res = call(a, "spawn", name="n1", prompt="x", backend="dots", tailnet=True)
    assert res["isError"] and "environment=managed" in json.dumps(res)
    res = call(a, "spawn", name="n2", prompt="x", backend="dots", environment="managed", tailnet=True)
    assert res["isError"] and "tailnet_unavailable" in json.dumps(res)
    a.close()


def test_agent_spawn_joins_after_the_first_turn_and_close_leaves(tmp_path, patched, monkeypatch):
    # Keep the public "dot-bridge cloud worker" config name out of the node hostname leak check.
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    api, pc = patched
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setattr("dot_bridge.agents.CONTAINER_STOP_WAIT_S", 5.0)
    asb = NodeAsb(api, pc)
    bundle = SimpleNamespace(
        asb=asb,
        backend=FakeBackend(),
        ledger=Mock(),
        quota=Mock(),
        sessions=Mock(),
        profile_name="default",
        ws=None,
        delegates=Mock(),
    )
    a = client(tmp_path, "host", bundle)
    spawn = call(a, "spawn", name="cloudy", prompt="go", backend="dots", environment="managed", tailnet=True)
    assert not spawn["isError"], spawn
    with long_waits(a):
        ready = call(a, "wait", timeout=30)["structuredContent"]["ready"][0]
    assert ready["status"] == "completed" and ready["tailnet"]["status"] == "joined", ready
    assert api.minted and NODE_ID in api.devices
    rows = call(a, "list")["structuredContent"]
    assert_nothing_identifying(json.dumps(rows))
    closed = call(a, "close", name="cloudy")["structuredContent"]
    assert closed["tailnet"]["status"] == "left" and closed["tailnet"]["verified_gone"] is True
    assert closed["remote_archive"] == "confirmed" and api.devices == {} and pc.peers == {}
    # The node left before the container stopped: LEAVE ran before the archive.
    assert LEAVE_SCRIPT in asb.scripts
    assert_nothing_identifying(everything_written(tmp_path))
    a.close()
