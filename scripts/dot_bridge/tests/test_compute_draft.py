"""A compute lease is used only on the checked configuration. Its owner can always end it."""

import base64
import hashlib
import importlib
import json
import time
import zlib
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import history
import httpx
import pytest
from test_cloud_worker_env import ready_config

from dot_bridge import cloud_worker_env as cloud
from dot_bridge import compute_draft as compute
from dot_bridge import compute_lifecycle, compute_portal
from dot_bridge import env_access as env
from dot_bridge.cloud_worker_env import ConfigService
from dot_bridge.errors import AsbRpcError, BridgeError
from dot_bridge.profile_paths import make_directory

HANDLE = "env-" + "a" * 32
# `lease` replaces compute_root. A module that is imported for the first time meanwhile would keep the replacement, and
# later tests of other files would fail.
for name in ("owned_compute", "worker_plane"):
    importlib.import_module("dot_bridge." + name)
CONFIG_SERVICE = cloud.ConfigService  # `lease` puts a stand-in in its place.


class DatedReply(Mock):
    """A service reply carries an HTTP Date, including a typed RPC refusal."""

    def __call__(self, *args, **kwargs):
        try:
            reply = super().__call__(*args, **kwargs)
        except AsbRpcError:
            self.response_date()
            raise
        self.response_date()
        return reply

    def service_offset(self):
        return 0

    def response_date(self):
        from dot_bridge import runtime_env

        runtime_env.note_clock_offset(self.service_offset(), "date_header")


@pytest.fixture
def lease(tmp_path, monkeypatch):
    account = hashlib.sha256(b"account").hexdigest()
    credentials = SimpleNamespace(
        account_id="account", claims=SimpleNamespace(chatgpt_user_id="principal", chatgpt_account_id="account")
    )
    asb = Mock()
    asb.auth.codex_home = tmp_path
    asb.auth.read.return_value = credentials
    backend = Mock()
    backend.list_computers.return_value = {"items": []}
    m = env.Environments(tmp_path, backend, asb)
    make_directory(m.path.parent, parents=True)
    slot = Mock()
    slot.mutex = nullcontext()
    slot.holder.return_value = {"session": HANDLE, "worker": HANDLE}
    slot.release.return_value = "released"
    slot.released.return_value = False
    monkeypatch.setattr(m, "_reservation", lambda row: slot)
    monkeypatch.setattr("dot_bridge.container_lock.compute_root", lambda home, asb: home / account)
    sample = json.loads((Path(__file__).parent / "fixtures/compute-draft.json").read_text())
    cfg = ready_config(**sample["config"])
    service = Mock()
    monkeypatch.setattr("dot_bridge.cloud_worker_env.ConfigService", lambda _: service)
    service.read.return_value = cfg
    reply = sample["specific"]
    live = reply["config"]
    service._call.side_effect = lambda name, req: reply if name == "READ_ONBOARDING" else {}
    approved = dict(
        config=cfg["id"],
        name=cfg["name"],
        version=cfg["version_id"],
        revision=int(cfg["version_revision"]),
        manifest="1" * 64,
        recipe=hashlib.sha256(cfg["install_script"].encode()).hexdigest(),
    )
    (m.home / ".dot_bridge/cloud-readiness.json").write_text(
        json.dumps({"account": account, "publications": {cfg["id"]: approved}})
    )
    row = dict(
        mode="draft",
        created=123456,
        state="running",
        account=account,
        owner=None,
        create_intent=True,
        environment_config_id=cfg["id"],
        environment_id="env-id",
        draft_id="draft",
        compute={
            "schema": compute.SCHEMA,
            "class": "dot_draft",
            "generation": HANDLE,
            "reservation": dict(slot.holder.return_value),
            "publication": approved,
            "context": compute.context(m),
            "request": sample["request"],
            "response": sample["response"],
        },
    )
    m.service = Mock()
    m.service.status = DatedReply()
    asb.unary = DatedReply()
    m.service.status.return_value = {"phase": "running", "status": "connected"}
    key = bytes.fromhex("0000000b") + b"ssh-ed25519" + bytes.fromhex("00000020") + bytes(32)
    row["compute"]["portal_host_key"] = "SHA256:" + base64.b64encode(hashlib.sha256(key).digest()).decode().rstrip("=")

    def execute(env_id, argv, **kwargs):
        output = "ssh-ed25519 " + base64.b64encode(key).decode() if argv[0] == "/bin/cat" else approved["manifest"]
        return {"exit_code": 0, "stdout": output}

    m.service.execute.side_effect = execute
    m._store(HANDLE, row)
    return SimpleNamespace(
        m=m,
        row=row,
        backend=backend,
        live=live,
        service=service,
        cfg=cfg,
        slot=slot,
        credentials=credentials,
        reply=reply,
    )


@pytest.mark.parametrize(
    "bad",
    [
        "snapshot",
        "receipt_thread",
        "live_thread",
        "owner",
        "account",
        "principal",
        "inventory",
        "computer",
        "lost",
        "missing_env",
        "missing_config",
        "missing_draft",
        "alias",
        "holder",
        "generation",
        "reacquired",
        "revision",
        "request",
    ],
)
def test_both_access_and_gc_refuse(lease, bad):
    f = lease
    r = f.row
    if bad == "snapshot":
        r["snapshot"] = True
    if bad == "receipt_thread":
        r["compute"]["response"]["thread_id"] = "unexpected"
    if bad == "live_thread":
        f.live["thread_id"] = "unexpected"
    if bad == "owner":
        f.cfg["is_owner"] = f.live["is_owner"] = False
    if bad == "account":
        f.credentials.account_id = "other"
    if bad == "principal":
        f.credentials.claims.chatgpt_user_id = "other"
    if bad == "inventory":
        f.backend.list_computers.return_value = {"items": [], "partial": True}
    if bad == "computer":
        f.backend.list_computers.return_value = {"items": [{"kind": "user", "environment_id": "env-id"}]}
    if bad == "lost":
        r["compute"].pop("response")
        r["observed_draft"] = {"environment_id": "env-id", "draft_id": "draft", "revision": 2}
    if bad == "missing_env":
        f.live.pop("environment_id")
    if bad == "missing_config":
        f.live.pop("id")
    if bad == "missing_draft":
        f.live["draft"].pop("id")
    if bad == "alias":
        f.live["environmentId"] = "foreign"
    if bad == "holder":
        f.slot.holder.return_value["session"] = "other"
    if bad == "reacquired":
        f.slot.holder.return_value["acquired_at"] = "another acquisition"
    if bad == "generation":
        r["compute"]["generation"] = "other"
    if bad == "revision":
        f.live["draft"].pop("revision")
    if bad == "request":
        r["compute"]["request"]["start_thread"] = True
    f.m._store(HANDLE, r)
    with pytest.raises(BridgeError):
        f.m.target(HANDLE)
    r["state"] = "cleanup_pending"
    f.m._store(HANDLE, r)
    assert f.m.gc(recheck=HANDLE)["pending"] == [HANDLE]
    with pytest.raises(BridgeError):
        f.m.stop(HANDLE)
    with pytest.raises(BridgeError):
        f.m.gc(forget=HANDLE)
    with pytest.raises(BridgeError):
        f.m.pending_status(HANDLE)
    assert f.m.records()[HANDLE] == r
    assert all(call.args[0] == "READ_ONBOARDING" for call in f.service._call.call_args_list)
    f.slot.release.assert_not_called()
    f.m.service.execute.assert_not_called()
    f.m.asb.archive_thread.assert_not_called()


def publish(f, revision="11"):
    """What the service shows after another computer updated the configuration. The lease's own draft stays."""
    new = dict(version_id="asenvcfgv_new", latest_ready_version_id="asenvcfgv_new", version_revision=revision)
    f.live.update(new)
    f.cfg.update(new, install_script="the installer of a later release")


CHANGES = {
    "updated": lambda f: [cfg.update(version_id="v9", latest_ready_version_id="v9") for cfg in (f.cfg, f.live)],
    "revision": lambda f: [cfg.update(version_revision="9") for cfg in (f.cfg, f.live)],
    "builds": lambda f: [cfg.update(status="building") for cfg in (f.cfg, f.live)],
    "setup": lambda f: f.cfg.update(install_script="true"),
    "renamed": lambda f: f.cfg.update(name="another name"),
    "shared": lambda f: [cfg.pop("share_settings") for cfg in (f.cfg, f.live)],
    "other draft": lambda f: f.cfg.update(draft={"id": "somebody's", "environment_id": "another"}),
    "new release": publish,
}


@pytest.mark.parametrize("guest", [False, True], ids=["plain", "guest"])
@pytest.mark.parametrize("change", CHANGES)
def test_a_running_machine_does_not_depend_on_what_its_configuration_became(lease, monkeypatch, change, guest):
    """Another computer updated the configuration under a running machine. Its owner could not even stop it."""
    f = lease
    if guest:
        f.row["compute"]["guest_options"] = {"net": "passt"}
        f.m._store(HANDLE, f.row)
    CHANGES[change](f)
    if change == "shared":
        with pytest.raises(BridgeError, match="sharing changed"):
            f.m.target(HANDLE)
        f.m.service.execute.assert_not_called()
    else:
        assert f.m.target(HANDLE).env_id == "env-id"
    f.service.read.assert_not_called()
    assert f.m.gc()["active"] == [HANDLE]  # The timer still sees a machine that runs.
    ended = []

    def rpc(method, body):
        if method == "READ_ONBOARDING" and ended:
            raise AsbRpcError("absent", rpc_code="NOT_FOUND", status_code=404)
        if method == "DISCARD_ONBOARDING":
            ended.append(body)
            f.m.service.status.return_value = {"phase": "deleted"}
        return f.reply

    f.service._call.side_effect = rpc
    monkeypatch.setattr(f.m, "_wait", lambda environment, starting: {"phase": "deleted"})
    assert f.m.stop(HANDLE)["phase"] == "deleted" and not f.m.records()
    assert ended == [dict(environment_config_id=f.cfg["id"], draft_id="draft", expected_revision=1)]


def test_a_machine_that_was_not_made_from_the_checked_version_is_refused(lease):
    """This is what the version of the start protects: the setup that was checked is the one that runs."""
    lease.live["draft"]["base_version_id"] = "asenvcfgv_new"
    with pytest.raises(BridgeError, match="Draft allocation changed"):
        lease.m.target(HANDLE)
    lease.m.service.execute.assert_not_called()


def test_a_setup_that_this_build_does_not_know_is_refused(lease):
    lease.row["compute"]["publication"]["recipe"] = "9" * 64
    lease.m._store(HANDLE, lease.row)
    with pytest.raises(BridgeError, match="does not know the setup"):
        lease.m.target(HANDLE)


def test_the_last_copy_needs_the_machine_and_not_the_configuration(lease):
    from dot_bridge import compute_checkpoint as checkpoint

    f = lease
    CHANGES["shared"](f)
    with pytest.raises(BridgeError):
        checkpoint.check_machine(f.m, HANDLE, f.row)
    f.row["state"] = "cleanup_pending"
    f.m._store(HANDLE, f.row)
    checkpoint.check_machine(f.m, HANDLE, f.row)
    f.m.service.status.return_value = {"phase": "stopped"}
    with pytest.raises(BridgeError, match="unavailable"):
        checkpoint.check_machine(f.m, HANDLE, f.row)


@pytest.mark.parametrize("guest", [False, True], ids=["plain", "guest"])
def test_a_lease_whose_configuration_was_deleted_is_settled_when_its_machine_ends(lease, guest):
    """Measured 2026-12-16: the machine runs on, and the service knows neither its draft nor its configuration."""
    f = lease
    if guest:
        f.row["compute"]["guest_options"] = {"net": "passt"}
    f.row["compute"]["grant"] = time.time() + 3600
    f.m._store(HANDLE, f.row)
    gone = AsbRpcError("environment config not found", rpc_code="5", status_code=404)
    f.service.read.side_effect = f.service._call.side_effect = gone
    with pytest.raises(BridgeError):
        f.m.target(HANDLE)
    for _ in range(2):
        with pytest.raises(BridgeError, match="ends with its grant, at ") as error:
            f.m.stop(HANDLE)
        assert error.value.details["reason"] == compute.CONFIGURATION_DELETED
    report = f.m.gc()
    assert report["pending"] == [HANDLE] and "Its configuration was deleted" in report["recovery"]
    assert all(call.args[0] == "READ_ONBOARDING" for call in f.service._call.call_args_list)
    f.m.service.status.return_value = {"phase": "deleted"}
    assert f.m.gc()["released"] == [HANDLE] and not f.m.records()


@pytest.mark.parametrize(
    "fault", [AsbRpcError("away", status_code=503), AsbRpcError("lost", rpc_code="5", status_code=500)]
)
def test_only_the_typed_answer_says_that_a_configuration_is_gone(lease, fault):
    f = lease
    f.service._call.side_effect = AsbRpcError("draft not found", rpc_code="5", status_code=404)
    f.service.read.side_effect = fault
    with pytest.raises(AsbRpcError) as error:
        f.m.stop(HANDLE)
    assert error.value is fault and f.m.records()[HANDLE]["state"] == "running"


def test_verified_draft(lease, monkeypatch):
    f = lease
    assert f.m.target(HANDLE).env_id == "env-id"
    monkeypatch.setattr(f.m, "_wait", lambda environment, starting: {"phase": "deleted"})
    assert f.m.stop(HANDLE)["phase"] == "deleted"
    f.service._call.assert_called_with(
        "DISCARD_ONBOARDING", dict(environment_config_id=f.cfg["id"], draft_id="draft", expected_revision=1)
    )
    assert not f.m.records()


def test_create_journals_before_dispatch_and_before_use(lease, monkeypatch):
    f = lease
    f.cfg.pop("draft", None)
    row = f.row
    for k in ("environment_id", "draft_id"):
        row.pop(k)
    for k in ("response", "request"):
        row["compute"].pop(k)
    row["create_intent"] = False
    f.m._store(HANDLE, row)
    monkeypatch.setattr(cloud, "ConfigService", lambda _: f.service)

    def create(method, request, **kwargs):
        assert method == "CREATE_ONBOARDING"
        saved = f.m.records()[HANDLE]
        assert saved["compute"]["request"] == request == {"environment_config_id": f.cfg["id"], "start_thread": False}
        assert saved["create_intent"] and "response" not in saved["compute"]
        return {"environmentId": "env-id", "draftId": "draft", "threadId": ""}

    f.service._call.side_effect = create
    writes = []

    def save():
        writes.append(deepcopy(row))
        f.m._store(HANDLE, row)

    f.m._create(None, row, save)
    assert writes[1]["compute"]["response"] == {"environmentId": "env-id", "draftId": "draft", "threadId": ""}
    assert "draft_id" not in writes[1] and writes[2]["draft_id"] == "draft"


def test_portal_bearer_only():
    def post(req):
        assert set(req.headers) <= {"authorization", "host", "content-length"}
        assert req.headers["Authorization"] == "Bearer fixture"
        assert "chatgpt-account-id" not in req.headers and req.url.path == "/_portals/native-session"
        return httpx.Response(204, headers={"set-cookie": "__Host-portals_native_0=opaque; Path=/; Secure"})

    asb = Mock()
    asb._headers.return_value = ({"Authorization": "Bearer fixture", "chatgpt-account-id": "private"}, None)
    assert (
        compute_portal.session_cookie(asb, "https://test.chatgpt.site", transport=httpx.MockTransport(post)) == "opaque"
    )
    assert compute_portal.lease_token() != compute_portal.lease_token()


@pytest.fixture
def baked_home(tmp_path, monkeypatch):
    import os
    import runpy
    import subprocess
    import sys

    monkeypatch.setitem(sys.modules, "pwd", SimpleNamespace(getpwuid=lambda _: SimpleNamespace(pw_name="agent")))
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    def which(name, *, path=None):
        if name in {"sshd", "ssh-keygen", "ssh-keyscan"}:
            assert path == ("/usr/sbin" if name == "sshd" else "/usr/bin")
            return str(tmp_path / name) if (tmp_path / name).is_file() else None
        return str(tmp_path / name)

    monkeypatch.setattr("shutil.which", which)
    active = "a" * 64
    for relative in (
        ".local/share/dot-bridge-cloud-worker/lease-sshd.conf",
        ".local/share/dot-bridge-cloud-worker/lease-sshd.py",
        ".dtn/active",
        ".dtn-tailbridge",
        *(".dtn/releases/" + active + "/bin/" + tool for tool in ("tailscale", "tailscaled", "podnet")),
    ):
        path = tmp_path / relative
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(active)
    for name in [
        "tmux",
        "rsync",
        "nc",
        "claude",
        "dbrelay",
        "git",
        "jq",
        "curl",
        "python3",
        "rg",
        "node",
        "codex",
        "uv",
        "gh",
        "sshd",
        "ssh-keygen",
        "ssh-keyscan",
        "rootbox",
        "cw-session-start",
        "docker",
        "sh",
        "awk",
        "sed",
        "setsid",
        "fd",
        "yq",
        "shellcheck",
        "ninja",
        "cmake",
        "soar",
        "go",
        "rustc",
        "cargo",
    ]:
        (tmp_path / name).write_bytes(b"verified")
    # A populated installation, including both tailbridge helper variants,
    # tree packages, Rust tools, the shell startup files and a runtime CA.
    for key in (
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "CURL_CA_BUNDLE",
        "REQUESTS_CA_BUNDLE",
        "GIT_SSL_CAINFO",
        "NODE_EXTRA_CA_CERTS",
    ):
        monkeypatch.delenv(key, raising=False)
    installed = {
        ".dtn/active",
        ".dtn-tailbridge",
        ".dtn/environment.sh",
        ".dtn/config.sh",
        ".dtn/bridge.sh",
        ".dtn/bridge.py",
        ".dtn/installation",
        ".dtn/transport.yaml",
        ".dtn/bin/cloud-agent",
        ".dtn/ssh-user-bin/id",
        ".dtn/ssh-user-bin/getent",
        ".local/bin/rootbox",
        ".local/bin/cw-session-start",
        ".local/share/dot-bridge-cloud-worker/pins.tsv",
        ".local/share/dot-bridge-cloud-worker/tailbridge.pin",
        ".local/share/dot-bridge-cloud-worker/installed/go",
        ".local/share/dot-bridge-cloud-worker/env.sh",
        ".local/share/dot-bridge-cloud-worker/isolate.sh",
        ".local/opt/compute-packages/usr/lib/fixture.so",
        ".local/opt/go-1/lib/tool",
        ".cargo/bin/cargo",
        ".rustup/toolchains/stable/bin/rustc",
        ".rustup/settings.toml",
        ".cargo/env",
        ".profile",
        ".bashrc",
        ".gitconfig",
        ".agents/skills/cloud-worker-ops/SKILL.md",
        ".agents/skills/tailbridge/SKILL.md",
        "work/AGENTS.md",
        "runtime/ca.pem",
    }
    for pin in cloud.load_sources().pins:
        if pin["kind"] in {"bin", "tgz", "txz", "zip", "tree"}:
            members = pin["member"].split(",") if pin["kind"] == "tree" else [pin["name"]]
            installed.update(".local/bin/" + Path(m).name for m in members)
    for name in ("claude", "tmux", "rsync", "nc", "dbrelay"):
        installed.add(".local/bin/" + name)
    for rel in installed:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(b"fixture")
    facts = tmp_path / ".local/state/dot-bridge-cloud-worker/setup.json"
    facts.parent.mkdir(parents=True)
    facts.write_text(
        json.dumps(
            {
                "setup": {"instructions_path": str(tmp_path / "work/AGENTS.md")},
                "skills": [str(tmp_path / ".agents/skills")],
            }
        )
    )
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "runtime/ca.pem"))
    marker = tmp_path / ".local/share/dot-bridge-cloud-worker/compute-manifest.json"
    digest = hashlib.sha256(b"verified").hexdigest()
    (tmp_path / ".local/bin/dbrelay").write_bytes(b"verified")
    argv = ["compute-manifest.py", "direct", "bake", digest]
    monkeypatch.setattr(sys, "argv", argv)
    runner = Mock(return_value=SimpleNamespace(returncode=0, stdout="version"))
    monkeypatch.setattr(subprocess, "run", runner)
    script = str(cloud.SOURCE_DIR / "compute-manifest.py")
    runpy.run_path(script)
    initial = marker.read_bytes()
    argv[2] = "verify"
    argv.append(hashlib.sha256(initial).hexdigest())
    runner.reset_mock()

    return SimpleNamespace(
        home=tmp_path, marker=marker, initial=initial, runner=runner, verify=lambda: runpy.run_path(script)
    )


def test_changed_executable_with_unchanged_manifest(baked_home):
    g = baked_home
    g.verify()
    (g.home / "sshd").write_bytes(b"changed")
    with pytest.raises(SystemExit, match="manifest mismatch"):
        g.verify()
    g.runner.assert_not_called()
    assert g.marker.read_bytes() == g.initial


@pytest.mark.parametrize("name", ["sshd", "ssh-keygen", "ssh-keyscan"])
def test_required_ssh_executable_missing(baked_home, name):
    (baked_home.home / name).unlink()
    with pytest.raises(SystemExit, match="manifest mismatch"):
        baked_home.verify()


@pytest.mark.parametrize(
    "tampered",
    [".local/bin/dbrelay", "ssh-keygen", ".local/share/dot-bridge-cloud-worker/pins.tsv", "runtime/ca.pem"],
)
def test_access_refuses_changed_baked_trust(lease, baked_home, tampered):
    g = baked_home

    # Execute only the production read-only verifier, refusing any other guest call.
    def execute(environment, argv, **kw):
        assert argv[-3] == "verify"
        try:
            g.verify()
        except SystemExit:
            return {"stdout": "", "exit_code": 1}
        return {"stdout": argv[-1], "exit_code": 0}

    lease.row["compute"]["publication"]["manifest"] = hashlib.sha256(g.initial).hexdigest()
    lease.m._store(HANDLE, lease.row)
    lease.m.service.execute.side_effect = execute
    (g.home / tampered).write_bytes(b"changed")
    with pytest.raises(BridgeError, match="manifest verification failed"):
        lease.m.target(HANDLE)
    assert lease.m.service.execute.call_count == 1
    lease.m.service.write_file.assert_not_called()
    g.runner.assert_not_called()
    assert g.marker.read_bytes() == g.initial


def test_changed_host_key(lease):
    lease.row["compute"]["portal_host_key"] = "SHA256:changed"
    lease.m._store(HANDLE, lease.row)
    with pytest.raises(BridgeError, match="SSH key of this machine changed"):
        lease.m.target(HANDLE)


def test_recover_interruption_after_saving_response(lease, monkeypatch):
    row = lease.row
    row.pop("draft_id")
    row.pop("environment_id")
    row["state"] = "cleanup_pending"
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(lease.m, "_wait", lambda environment, starting: {"phase": "deleted"})
    assert lease.m.gc(recheck=HANDLE)["released"] == [HANDLE]
    lease.service._call.assert_called_with(
        "DISCARD_ONBOARDING", dict(environment_config_id=lease.cfg["id"], draft_id="draft", expected_revision=1)
    )


def older_release(monkeypatch, cfg):
    """The setup of this configuration belongs to a release before this one."""
    table = {"older": cloud.config_view(cfg)["fingerprint"], **cloud.RELEASE_FINGERPRINTS}
    monkeypatch.setattr(cloud, "RELEASE_FINGERPRINTS", table)


def test_stale_named_offer_cannot_update_replacement(lease, monkeypatch):
    target = "worker '$(name)"
    cfg = {**lease.cfg, "name": target, "start_skill": "old", "portals": {"ssh": True}}
    older_release(monkeypatch, cfg)
    asb = Mock()
    service = cloud.ConfigService(asb)
    monkeypatch.setattr(service, "find_named", lambda name: [dict(cfg)])
    monkeypatch.setattr(cloud, "ConfigService", lambda _: service)
    monkeypatch.setattr(service, "named_id", lambda name: cfg["id"])
    monkeypatch.setattr(service, "read", lambda ident: dict(cfg))
    # C8: a named path accepts only compute's own configuration, refused before any service call.
    for verb in ("verify", "update"):
        with pytest.raises(BridgeError):
            cloud.cloudenv_command(asb, lease.m.home, verb, config_name=target, expected_upgrade="a" * 64)
    # The released unnamed guarded update still refuses a stale offer.
    monkeypatch.setattr(service, "named_id", lambda name: cfg["id"])
    cfg["name"] = cloud.CONFIG_NAME
    report, code = cloud.cloudenv_command(asb, lease.m.home, "verify")
    assert code == 0 and report["upgrade_revision"]
    cfg["version_revision"] = "11"
    with pytest.raises(BridgeError, match="offered configuration changed"):
        cloud.cloudenv_command(asb, lease.m.home, "update", expected_upgrade=report["upgrade_revision"])
    asb.unary.assert_not_called()


def test_gc_rechecks_revision_after_discard_conflict(lease, monkeypatch):
    from dot_bridge.errors import AsbRpcError

    f = lease
    f.row["state"] = "cleanup_pending"
    f.m._store(HANDLE, f.row)
    revisions = []

    def rpc(name, req):
        if name == "READ_ONBOARDING":
            return f.reply
        assert name == "DISCARD_ONBOARDING"
        revisions.append(req["expected_revision"])
        if len(revisions) == 1:
            f.live["draft"]["revision"] = "2"
            raise AsbRpcError("conflict", rpc_code="ABORTED", status_code=409)
        return {}

    f.service._call.side_effect = rpc
    monkeypatch.setattr(f.m, "_wait", lambda e, starting: {"phase": "deleted"})
    assert f.m.gc(recheck=HANDLE)["pending"] == [HANDLE]
    assert f.m.gc(recheck=HANDLE)["released"] == [HANDLE]
    # Each attempt reads the original draft again before it accepts a fresh revision.
    assert (
        revisions == [1, 2]
        and [call.args[0] for call in f.service._call.call_args_list]
        == [
            "READ_ONBOARDING",
            "DISCARD_ONBOARDING",
        ]
        * 2
    )


def test_gc_after_release_does_not_touch_successor(lease):
    f = lease
    f.row.update(
        state="cleanup_pending", release_pending=True, last_phase="deleted", discard_ack=True, discard_revision=1
    )
    f.m._store(HANDLE, f.row)
    f.slot.holder.return_value = dict(worker="successor", session="successor")
    f.slot.released.return_value = True
    f.m.service.status.return_value = {"phase": "deleted"}
    assert f.m.gc(recheck=HANDLE)["released"] == [HANDLE]
    f.slot.release.assert_not_called()
    assert all(call.args[0] == "READ_ONBOARDING" for call in f.service._call.call_args_list)


def test_lost_create_never_adopts_the_current_draft(lease, monkeypatch):
    f = lease
    monkeypatch.setattr(cloud, "ConfigService", lambda _: f.service)
    row = f.row
    for key in ("draft_id", "environment_id"):
        row.pop(key)
    for key in ("request", "response"):
        row["compute"].pop(key)
    row.update(create_intent=False, state="starting")
    f.m._store(HANDLE, row)

    def dispatch(name, request, **kwargs):
        assert name == "CREATE_ONBOARDING"
        f.cfg["draft"] = {"id": "other", "environment_id": "foreign", "revision": "1"}
        raise TimeoutError("create reply lost")

    f.service._call.side_effect = dispatch
    with pytest.raises(TimeoutError):
        f.m._create(None, row, lambda: f.m._store(HANDLE, row))
    f.m.settle(HANDLE, row, TimeoutError())
    saved = f.m.records()[HANDLE]
    assert saved["state"] == "cleanup_pending" and "response" not in saved["compute"]
    assert not {"observed_draft", "draft_id", "environment_id"}.intersection(saved)
    assert f.m.gc(recheck=HANDLE)["pending"] == [HANDLE]
    assert not f.m._reconcile_draft(HANDLE, saved)
    f.service._call.assert_called_once()
    f.slot.release.assert_not_called()


def test_generation_changes_during_specific_read(lease):
    f = lease
    row = f.row
    row["state"] = "cleanup_pending"
    f.m._store(HANDLE, row)

    def change(method, request):
        assert method == "READ_ONBOARDING"
        replacement = deepcopy(row)
        replacement["compute"]["generation"] = "replaced"
        f.m._store(HANDLE, replacement)
        return f.reply

    f.service._call.side_effect = change
    assert f.m.gc(recheck=HANDLE)["pending"] == [HANDLE]
    assert f.m.records()[HANDLE]["compute"]["generation"] == "replaced"
    f.slot.release.assert_not_called()
    f.m.service.execute.assert_not_called()


def test_existing_lease_keeps_publication_after_history_refresh(lease):
    (lease.m.home / ".dot_bridge/cloud-readiness.json").write_text('{"managed":{"ready":true}}')
    assert lease.m.target(HANDLE).env_id == "env-id"


def test_existing_portals_survive_manual_update(lease, monkeypatch):
    service = CONFIG_SERVICE(lease.m.asb)
    cfg = {**lease.cfg, "portals": {"ssh": True, "http_ports": {"values": [9000]}}}
    monkeypatch.setattr(service, "read", lambda config: cfg)
    with pytest.raises(BridgeError, match="replace existing ports"):
        service.update(cfg["id"], cloud.build_spec())
    lease.m.asb.unary.assert_not_called()


def test_real_reservation_from_claim_through_release(lease, monkeypatch):
    f = lease
    root = f.m.home / f.row["account"]
    monkeypatch.setattr(env, "compute_root", lambda home, asb: root)
    monkeypatch.delattr(f.m, "_reservation")
    monkeypatch.setattr(cloud, "ConfigService", lambda _: f.service)
    f.m._store(HANDLE, None)
    row = f.row
    row.update(state="starting", create_intent=False)
    for k in ("draft_id", "environment_id"):
        row.pop(k)
    for k in ("request", "response", "reservation"):
        row["compute"].pop(k)
    slot = f.m._claim(None, HANDLE, row, root, [f.cfg["id"]])
    assert row["compute"]["reservation"] == slot.holder() == f.m.records()[HANDLE]["compute"]["reservation"]

    def rpc(name, request, **kwargs):
        if name == "CREATE_ONBOARDING":
            return {"draft_id": "draft", "environment_id": "env-id"}
        if name == "READ_ONBOARDING":
            return f.reply
        assert name == "DISCARD_ONBOARDING"
        return {}

    f.service._call.side_effect = rpc
    f.m._create(None, row, lambda: f.m._store(HANDLE, row))
    row["state"] = "running"
    f.m._store(HANDLE, row)
    assert f.m.target(HANDLE).env_id == "env-id"
    monkeypatch.setattr(f.m, "_wait", lambda e, starting: {"phase": "deleted"})
    assert f.m.stop(HANDLE)["phase"] == "deleted"
    assert slot.holder() is None and not f.m.records()


def test_failed_response_write_does_not_authorize_cleanup(lease, monkeypatch):
    f = lease
    row = f.row
    row.update(create_intent=False, state="starting")
    for key in ("draft_id", "environment_id"):
        row.pop(key)
    for key in ("request", "response"):
        row["compute"].pop(key)
    f.m._store(HANDLE, row)
    monkeypatch.setattr(cloud, "ConfigService", lambda _: f.service)
    f.service._call.side_effect = lambda *args, **kwargs: dict(draft_id="draft", environment_id="env-id")

    def save():
        if "response" in row["compute"]:
            raise OSError("injected journal failure")
        f.m._store(HANDLE, row)

    with pytest.raises(OSError) as exc:
        f.m._create(None, row, save)
    f.m.settle(HANDLE, row, exc.value)
    assert "response" not in f.m.records()[HANDLE]["compute"]
    assert f.m.gc(recheck=HANDLE)["pending"] == [HANDLE]
    f.service._call.assert_called_once()
    f.slot.release.assert_not_called()


@pytest.mark.parametrize("built", ["another", "its own"])
def test_an_unfinished_build_does_not_block_a_running_lease(lease, built):
    marker = cloud._snapshot_pending(lease.m.home)
    marker.write_text(json.dumps({"config": lease.cfg["id"] if built == "its own" else "asenvcfg_other"}))
    assert lease.m.target(HANDLE).env_id == "env-id"


def test_legacy_worker_setup_receipt_remains_usable():
    legacy_steps = "payload shell-env git tailbridge skills agents-md rg fd jq yq shellcheck ninja cmake soar go rust"
    boot = {"exit_code": 0, "setup": {"steps_ok": legacy_steps.split(), "steps_failed": []}}
    cloud._require_setup(boot)
    boot["setup"]["steps_failed"].append("compute-tools")
    with pytest.raises(cloud.CloudEnvConfigError):
        cloud._require_setup(boot)


def test_named_verify_ignores_other_pending_config(lease, monkeypatch):
    f = lease
    marker = cloud._snapshot_pending(f.m.home)
    marker.write_text(json.dumps({"config": "asenvcfg_other", "generation": "other"}))
    f.service.named_id.return_value = f.cfg["id"]
    monkeypatch.setattr(cloud, "ConfigService", lambda _: f.service)
    f.cfg["name"] = cloud.COMPUTE_CONFIG_NAME
    report, code = cloud.cloudenv_command(f.m.asb, f.m.home, "verify", config_name=cloud.COMPUTE_CONFIG_NAME)
    # compute's own journal is separate: the profile-wide journal of another config never marks it pending.
    assert not report["publication_pending"]
    assert json.loads(marker.read_text())["generation"] == "other"


@pytest.mark.parametrize("portals", [{"ssh": True}, {"ssh": True, "http_ports": {"values": [8080]}}, {"ssh": False}])
def test_release_recipe_still_eligible_for_ordinary_env_and_pool(tmp_path, portals):
    import subprocess
    import sys

    history.unpack(tmp_path, "3221a15", "src/dot_bridge", "cloud_worker")
    command = """import json,sys
from pathlib import Path
sys.path.insert(0,str(Path('src').resolve()))
from dot_bridge.cloud_worker_env import build_spec
spec=build_spec(Path('cloud_worker'))
print(json.dumps([spec.install_script,spec.start_skill]))"""
    script, skill = json.loads(subprocess.check_output([sys.executable, "-IB", "-c", command], cwd=tmp_path))
    service = cloud.ConfigService(Mock())
    cfg = ready_config(install_script=script, start_skill=skill, portals=portals)
    pool = {**cfg, "id": "asenvcfg_pool", "name": "dot-bridge vm-pool 2"}
    service.list = lambda: [cfg, pool]
    assert service.draft_candidates() == [cfg["id"], pool["id"]]
    assert not cloud.verify(cfg, cloud.build_spec())["ok"]
    pool["is_owner"] = False
    assert service.draft_candidates() == [cfg["id"]]


def pre_create(f):
    row = f.row
    row.update(create_intent=False, state="starting")
    for k in ("draft_id", "environment_id"):
        row.pop(k)
    for k in ("request", "response", "reservation"):
        row["compute"].pop(k)
    f.m._store(HANDLE, row)
    return row


@pytest.mark.parametrize("verb", ["gc", "gc_handle", "stop"])
@pytest.mark.parametrize("stage", ["unacquired", "acquired", "journaled", "released", "superseded_release"])
def test_precreate_crash_recovery(lease, monkeypatch, verb, stage):
    f = lease
    row = pre_create(f)
    root = f.m.home / row["account"]
    monkeypatch.setattr(env, "compute_root", lambda *args: root)
    monkeypatch.delattr(f.m, "_reservation")
    slot = f.m._reservation(row)
    if stage != "unacquired":
        held = slot.acquire(client="env", session=HANDLE, worker=HANDLE)
        if stage != "acquired":
            row["compute"]["reservation"] = held
            f.m._store(HANDLE, row)
        if stage in ("released", "superseded_release"):
            assert slot.release(session=HANDLE, worker=HANDLE, stopped=True, provisioned=False) == "released"
        if stage == "superseded_release":
            successor = "env-" + "b" * 32
            slot.acquire(client="env", session=successor, worker=successor)
            assert slot.release(session=successor, worker=successor, stopped=True, provisioned=False) == "released"
    if verb == "gc":
        ref = env._recovery_ref("lease", HANDLE, row)
        assert f.m.gc(recheck=ref)["released"] == [ref]
    elif verb == "gc_handle":
        assert f.m.gc(recheck=HANDLE)["released"] == [HANDLE]
    else:
        assert f.m.stop(HANDLE)["lifecycle"]["state"] == "released"
    assert not f.m.records() and not slot.holder()
    f.service._call.assert_not_called()
    f.m.service.execute.assert_not_called()


@pytest.mark.parametrize("acquired", [False, True])
def test_undispatched_residue_allows_new_claim(lease, monkeypatch, acquired):
    f = lease
    row = pre_create(f)
    root = f.m.home / row["account"]
    monkeypatch.setattr(env, "compute_root", lambda *args: root)
    monkeypatch.delattr(f.m, "_reservation")
    if acquired:
        row["compute"]["reservation"] = f.m._reservation(row).acquire(client="env", session=HANDLE, worker=HANDLE)
        f.m._store(HANDLE, row)
    successor = "env-" + "b" * 32
    next_row = deepcopy(row)
    next_row["compute"]["generation"] = successor
    slot = f.m._claim(None, successor, next_row, root, [f.cfg["id"]])
    if HANDLE in f.m.records():
        f.m.stop(HANDLE)
    assert slot.owns(successor) and successor in f.m.records()


@pytest.mark.parametrize("when", ["during_read", "after_intent"])
@pytest.mark.parametrize("changed", ["principal", "row", "holder"])
def test_create_rechecks_authority_and_preserves_evidence(lease, monkeypatch, when, changed):
    f = lease
    row = pre_create(f)
    row["compute"]["reservation"] = dict(f.slot.holder.return_value)
    f.m._store(HANDLE, row)
    monkeypatch.setattr(cloud, "ConfigService", lambda _: f.service)
    evidence = []

    def change():
        replacement = f.m.records()[HANDLE]
        if changed == "principal":
            f.credentials.claims.chatgpt_user_id = "new-owner"
        elif changed == "row":
            replacement["compute"]["generation"] = "replacement"
            f.m._store(HANDLE, replacement)
        else:
            f.slot.holder.return_value = {"worker": "other", "session": "other"}
        evidence.append(replacement)

    def read(config):
        if when == "during_read":
            change()
        return f.cfg

    def save():
        f.m._store(HANDLE, row)
        if when == "after_intent":
            change()

    f.service.read.side_effect = read
    with pytest.raises(BridgeError) as exc:
        f.m._create(None, row, save)
    f.m.settle(HANDLE, row, exc.value)
    assert f.m.records()[HANDLE] == evidence[0]
    f.service._call.assert_not_called()
    f.slot.release.assert_not_called()


# C8: named updates of the shared configuration are refused, so only the journal left by an older release
# (old_marker) can still carry a resumed shared update; it needs fresh consent after a version change.
@pytest.mark.parametrize("old_marker", [True])
def test_resumed_named_update_requires_fresh_consent_after_version_change(lease, monkeypatch, old_marker):
    f = lease
    name = f.cfg["name"]
    svc = f.service
    svc.named_id.return_value = f.cfg["id"]
    monkeypatch.setattr(cloud, "ConfigService", lambda _: svc)
    marker = cloud._snapshot_pending(f.m.home)
    (f.m.home / ".dot_bridge/cloud-readiness.json").unlink()
    spec = cloud.build_spec()
    if old_marker:
        marker.write_text(json.dumps({"config": f.cfg["id"], "fingerprint": spec.fingerprint}))
    else:
        offer = cloud.cloudenv_command(f.m.asb, f.m.home, "verify")[0]["upgrade_revision"]
        cloud.cloudenv_command(f.m.asb, f.m.home, "update", wait=False, expected_upgrade=offer)
    f.cfg.update(version_id="other", latest_ready_version_id="other", version_revision="12")
    publish = Mock(return_value=(f.cfg, {}))
    monkeypatch.setattr(cloud, "_publish", publish)
    with pytest.raises(BridgeError):
        cloud.cloudenv_command(f.m.asb, f.m.home, "update", config_name=name)  # C8: shared name refused
    with pytest.raises(BridgeError, match="if-release"):
        cloud.cloudenv_command(f.m.asb, f.m.home, "update")
    publish.assert_not_called()
    offer = cloud.cloudenv_command(f.m.asb, f.m.home, "verify")[0]["upgrade_revision"]
    cloud.cloudenv_command(f.m.asb, f.m.home, "update", expected_upgrade=offer)
    assert publish.call_count == 1
    source = json.loads(marker.read_text())["bake_source"]
    assert source["revision"] == 12 and source["version"] == "other"


def test_journal_binds_approved_update_result(lease, monkeypatch):
    f = lease
    svc = f.service
    svc.named_id.return_value = f.cfg["id"]
    monkeypatch.setattr(cloud, "ConfigService", lambda _: svc)
    marker = cloud._snapshot_pending(f.m.home)
    svc.find_named.return_value = [f.cfg]
    f.cfg["start_skill"] = "prior"
    older_release(monkeypatch, f.cfg)
    offer = cloud.cloudenv_command(f.m.asb, f.m.home, "verify")[0]["upgrade_revision"]

    def update(ident, spec, *, before_write, expected_upgrade):
        before_write()
        assert json.loads(marker.read_text())["authorized_source"]["revision"] == 10
        f.cfg.update(
            start_skill=spec.start_skill,
            version_id="approved",
            latest_ready_version_id="approved",
            version_revision="11",
        )
        return dict(f.cfg)

    svc.update.side_effect = update
    cloud.cloudenv_command(f.m.asb, f.m.home, "update", wait=False, expected_upgrade=offer)
    saved = json.loads(marker.read_text())
    assert saved["bake_source"]["version"] == "approved" and saved["authorized_source"]["version"] != "approved"
    monkeypatch.setattr(cloud, "_publish", Mock(return_value=(f.cfg, {})))
    cloud.cloudenv_command(f.m.asb, f.m.home, "update")
    assert svc.update.call_count == 1


def test_claim_never_reaps_live_undispatched_creator(lease, monkeypatch):
    f = lease
    row = pre_create(f)
    root = f.m.home / row["account"]
    monkeypatch.setattr(env, "compute_root", lambda *args: root)
    monkeypatch.delattr(f.m, "_reservation")
    slot = f.m._reservation(row)
    with f.m._operation(HANDLE):
        row["compute"]["reservation"] = slot.acquire(client="env", session=HANDLE, worker=HANDLE)
        f.m._store(HANDLE, row)
        with pytest.raises(BridgeError, match=f"already has a lease: {HANDLE}"):
            f.m._claim(None, "env-" + "b" * 32, deepcopy(row), root, [f.cfg["id"]])
    assert slot.owns(HANDLE) and f.m.records()[HANDLE] == row


def test_a_start_waits_for_an_unfinished_build_of_its_configuration(lease):
    receipt = lease.row["compute"]["publication"]
    cfg = lease.cfg
    cfg["name"] = receipt["name"] = cloud.COMPUTE_CONFIG_NAME
    history = lease.m.home / ".dot_bridge/cloud-readiness.json"
    saved = json.loads(history.read_text())
    saved["publications"][cfg["id"]] = receipt
    history.write_text(json.dumps(saved))
    lease.m._store(HANDLE, lease.row)

    def verify():
        return compute.publication(lease.m, cfg["id"], cfg)

    shared = cloud._snapshot_pending(lease.m.home)
    for record in ({}, {"config": cfg["id"]}, {"name": cfg["name"], "config": "asenvcfg_other"}):
        shared.write_text(json.dumps(record))
        verify()
    shared.write_text(json.dumps({"name": cfg["name"], "config": cfg["id"]}))
    with pytest.raises(BridgeError, match="unfinished"):
        verify()
    shared.write_text("{}")
    cloud._snapshot_pending(lease.m.home, cfg["name"]).write_text(json.dumps({"config": cfg["id"]}))
    with pytest.raises(BridgeError, match="unfinished"):
        verify()


def test_guest_discard_retries_original_id_and_needs_the_end_of_its_machine(lease):
    """It demanded until 2026-12-26 that the draft is gone by its id. The service shows an ended one for good, so each
    guest stayed pending. Now the machine and our discard decide, and the configuration can object."""
    from dot_bridge.errors import AsbRpcError

    f = lease
    f.row["compute"]["guest_options"] = {"net": "passt"}
    f.row["state"] = "cleanup_pending"
    f.m._store(HANDLE, f.row)
    revisions = []
    deleted = False
    absent = False

    def rpc(method, body):
        nonlocal deleted
        if method == "READ_ONBOARDING":
            if absent:
                raise AsbRpcError("absent", rpc_code="NOT_FOUND", status_code=404)
            return f.reply
        assert method == "DISCARD_ONBOARDING" and body["draft_id"] == "draft"
        revisions.append(body["expected_revision"])
        if len(revisions) == 1:
            f.live["draft"]["revision"] = "2"
            raise AsbRpcError("conflict", rpc_code="ABORTED", status_code=409)
        deleted = True
        return {}

    f.service._call.side_effect = rpc
    f.m.service.status.side_effect = lambda env: {"phase": "deleted" if deleted else "running", "status": "connected"}
    f.m._wait = Mock(return_value={"phase": "deleted"})
    assert f.m.gc(recheck=HANDLE)["pending"] == [HANDLE]
    f.cfg["draft"] = {"id": "draft"}
    assert f.m.gc(recheck=HANDLE)["pending"] == [HANDLE]
    assert f.m.record(HANDLE)["discard_ack"] and revisions == [1, 2]
    absent = True
    assert f.m.gc(recheck=HANDLE)["pending"] == [HANDLE]
    f.cfg.pop("draft")
    assert f.m.gc(recheck=HANDLE)["released"] == [HANDLE]
    assert f.m.record(HANDLE) is None and revisions == [1, 2]


@pytest.fixture
def leaving(lease):
    """A guest at its end, and the service as measured on 2026-12-26: the read by its id goes on as before, a discard is
    accepted again and again, and the configuration names no draft, as for a living machine."""
    f = lease
    f.row["compute"]["guest_options"] = {"net": "podnet"}
    f.row["state"] = "cleanup_pending"
    f.m._store(HANDLE, f.row)
    f.phase, f.discards, f.ends = "running", [], True

    def rpc(method, body):
        if method != "DISCARD_ONBOARDING":
            return f.reply
        f.discards.append(body["draft_id"])
        if f.ends:
            f.phase = "deleted"
        return {}

    f.service._call.side_effect = rpc
    f.m.service.status.side_effect = lambda env_id, **options: {"phase": f.phase, "status": "disconnected"}
    f.m._wait = lambda env_id, starting: {"phase": f.phase}
    f.stuck = lambda: f.m._store(HANDLE, {**f.m.record(HANDLE), "discard_ack": True, "discard_revision": 1})
    f.reap = lambda: compute_lifecycle.command(f.m, "reap", HANDLE)
    return f


def test_a_guest_ends_although_the_service_still_shows_its_draft(leaving):
    out, code = leaving.reap()
    assert code == 0 and out["state"] == "released" and leaving.discards == ["draft"], out
    assert leaving.m.record(HANDLE) is None
    leaving.slot.release.assert_called_once()
    assert leaving.m.released_status(HANDLE)["draft_listed"] == "draft"  # So that somebody can name it later.
    assert leaving.m.released_status(HANDLE)["replacement_template"]["guest_options"] == {"net": "podnet"}


@pytest.mark.parametrize("by", ["reap", "the timer", "env gc"])
def test_a_guest_that_was_stuck_like_this_is_released(leaving, by):
    leaving.stuck()
    leaving.phase = "deleted"
    if by == "reap":
        assert leaving.reap()[1] == 0
    elif by == "the timer":
        assert leaving.m._check_lease(HANDLE, leaving.m.record(HANDLE))
    else:
        assert leaving.m.gc(recheck=HANDLE)["released"] == [HANDLE]
    assert leaving.m.record(HANDLE) is None and not leaving.discards


def test_a_guest_whose_machine_ended_by_itself_sends_its_discard_once(leaving):
    leaving.phase = "deleted"
    assert leaving.reap()[1] == 0
    assert leaving.discards == ["draft"] and leaving.m.record(HANDLE) is None


OURS = {"id": "draft", "environment_id": "env-other"}
ON_OUR_MACHINE = {"id": "another", "environment_id": "env-id"}


@pytest.mark.parametrize(
    "missing",
    ["it runs on", "only stopped", "inferred", "not our discard", "our draft", "our machine", "no answer"],
)
def test_a_guest_waits_as_long_as_one_proof_is_missing(leaving, missing):
    f = leaving
    f.ends = False
    f.stuck()
    f.phase = {"it runs on": "running", "only stopped": "stopped"}.get(missing, "deleted")
    if missing == "inferred":  # The service says nothing, and the grant is over.
        f.phase = None
        f.m._store(HANDLE, {**f.m.record(HANDLE), "compute": {**f.m.record(HANDLE)["compute"], "grant": 1.0}})
    elif missing == "not our discard":
        row = f.m.record(HANDLE)
        del row["discard_revision"]
        f.m._store(HANDLE, row)
    elif missing in ("our draft", "our machine"):
        f.cfg["draft"] = OURS if missing == "our draft" else ON_OUR_MACHINE
    elif missing == "no answer":
        f.service.read.side_effect = httpx.ConnectError("no route")
    out, code = f.reap()
    assert code == 1 and out["state"] == "pending" and f.m.record(HANDLE), out
    f.slot.release.assert_not_called()
    if missing == "no answer":
        f.service.read.side_effect = None
        assert out["cleanup_wait"] and f.reap()[1] == 0 and f.m.record(HANDLE) is None


def test_a_new_draft_of_somebody_else_holds_nothing_back(leaving):
    leaving.cfg["draft"] = {"id": "another", "environment_id": "env-other"}
    assert leaving.reap()[1] == 0 and leaving.m.record(HANDLE) is None


def test_a_draft_that_somebody_else_dropped_is_no_discard_of_ours(leaving):
    """The first discard had no answer. Then the draft was gone and the machine stopped."""
    row = leaving.m.record(HANDLE)
    row["discard_revision"] = 1
    leaving.m._store(HANDLE, row)
    leaving.phase = "stopped"
    leaving.service._call.side_effect = AsbRpcError("gone", rpc_code="NOT_FOUND", status_code=404)
    leaving.cfg["draft"] = OURS  # Something else still keeps it.
    leaving.reap()
    row = leaving.m.record(HANDLE)
    assert row is None or not compute.own_discard(row)


@pytest.mark.parametrize("guest", [False, True], ids=["plain", "guest"])
@pytest.mark.parametrize("over", [False, True], ids=["grant runs", "grant is over"])
def test_a_draft_that_somebody_else_dropped_ends_a_stopped_lease_after_its_grant(lease, guest, over):
    """Another computer can discard the draft first, and the service can keep the machine as stopped."""
    from dot_bridge.errors import AsbRpcError

    f = lease
    if guest:
        f.row["compute"]["guest_options"] = {"net": "passt"}
    f.row["compute"]["grant"] = time.time() + (-3600 if over else 3600)
    f.row["state"] = "cleanup_pending"
    f.m._store(HANDLE, f.row)
    asked = []

    def rpc(method, body):
        asked.append(method)
        raise AsbRpcError("absent", rpc_code="NOT_FOUND", status_code=404)

    f.service._call.side_effect = rpc
    f.m.service.status.side_effect = lambda env: {"phase": "stopped"}
    assert f.m.gc(recheck=HANDLE)["released" if over else "pending"] == [HANDLE]
    assert "DISCARD_ONBOARDING" not in asked and (f.m.record(HANDLE) is None) == over


def test_existing_plain_publication_selects_bound_relay(lease, monkeypatch):
    f = lease
    import gzip

    from test_compute_lifecycle import collection, zip_bytes

    from dot_bridge import compute_lifecycle as life

    script = gzip.decompress((Path(__file__).parent / "fixtures/compute-plain-9cdc862.sh.gz").read_bytes()).decode()
    digest = hashlib.sha256(script.encode()).hexdigest()
    relay = "e14256189186b3350cd1f1130d78e510c4524ecd34d572053d3dbd857cfdc474"  # PinnedSha256
    f.cfg["install_script"] = script
    f.row["compute"]["publication"]["recipe"] = digest
    f.m._store(HANDLE, f.row)
    compute.access(f.m, HANDLE, f.row)
    assert relay in f.m.service.execute.call_args_list[0].args[1]
    from test_compute_routes import admitted_row

    from dot_bridge import compute_admission as admission
    from dot_bridge import compute_maintenance, compute_session

    f.cfg["name"] = cloud.COMPUTE_CONFIG_NAME
    f.row["compute"]["publication"]["name"] = f.cfg["name"]
    row = admitted_row(f, admission="incomplete")
    monkeypatch.setattr(compute_maintenance, "spawn", lambda _: None)
    # Keep the remote daemon and transport synthetic. The actual resume, access, grant,
    # version-bound verifier, timer, commit and status paths run against the saved lease.
    f.m.asb.unary.return_value = {
        "spec": {"installScript": script, "leaseExpiresAt": {"seconds": int(row["compute"]["grant"])}}
    }
    monkeypatch.setattr(
        compute_session, "setup", lambda manager, handle, record: compute.access(manager, handle, record)
    )
    monkeypatch.setattr(admission, "certification", lambda *args: True)
    monkeypatch.setattr(admission, "live_proof", lambda *args: ({"boot_id": "boot-1"}, row["compute"]["grant"]))
    resumed, code = admission.launch(f.m, SimpleNamespace(resume=HANDLE, config_name=f.cfg["name"]))
    assert code == 0 and resumed["state"] == "ready"
    collection(f, zip_bytes())
    for reader in ("identity", "read_identity"):  # before a checkpoint, and before the final copy
        monkeypatch.setattr(compute_session, reader, lambda *a: {"boot_id": "boot-1"})
    copy, code = life.command(f.m, "checkpoint", HANDLE)
    assert code == 0 and Path(copy["checkpoint"]["path"]).is_file()
    with pytest.raises(BridgeError):
        compute.verify_publication(f.m, f.cfg["id"], f.cfg, f.row["compute"]["publication"], cloud.build_spec())
    monkeypatch.setattr(f.m, "_wait", lambda *a, **kw: {"phase": "deleted"})
    retired, code = life.command(f.m, "down", HANDLE)
    assert code == 0 and retired["retirement"]["lease_absent"]


# These two test builds packed a part of their setup themselves, so its bytes depend on the zlib of the Python that
# runs. Since then the packed file is in the tree. No release has such a setup.
packs_itself = pytest.mark.skipif("ng" in zlib.ZLIB_RUNTIME_VERSION, reason="zlib-ng packs with other bytes.")


@pytest.mark.parametrize(
    "revision",
    [
        *("9cdc862", "fbac9fc", "8f44097", "be3034ec", "39792de9"),
        *(pytest.param(old, marks=packs_itself) for old in ("2fd57546", "e14a8a7c")),
    ],
)
def test_bound_recipe_survives_install(lease, monkeypatch, tmp_path, revision):
    import subprocess
    import sys

    # Render with both the sources and payload list actually shipped at the revision.
    previous = history.unpack(tmp_path, revision, "cloud_worker", "src")
    assert (previous / "cloud_worker/relay/dbrelay.sha256").is_file(), revision
    assert (previous / "src/dot_bridge/cloud_worker_env.py").is_file(), revision
    script = (
        "import sys,json; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
        "from dot_bridge.cloud_worker_env import build_spec; s=build_spec(Path(sys.argv[2])); "
        "print(json.dumps([s.install_script,s.start_skill]))"
    )
    install, start = json.loads(
        subprocess.check_output([sys.executable, "-IB", "-c", script, previous / "src", previous / "cloud_worker"])
    )
    recipe = hashlib.sha256(install.encode()).hexdigest()
    lease.cfg.update(install_script=install, start_skill=start)
    lease.row["compute"]["publication"]["recipe"] = recipe
    lease.m._store(HANDLE, lease.row)
    assert lease.m.target(HANDLE).env_id == "env-id"
    digest = (previous / "cloud_worker/relay/dbrelay.sha256").read_text().split()[0]
    assert any(digest in call.args[1] for call in lease.m.service.execute.call_args_list)
    configs = [dict(lease.cfg, name=name, draft=None) for name in (cloud.CONFIG_NAME, "dot-bridge vm-pool 2")]
    configs[1]["id"] = "asenvcfg_pool"
    selector = CONFIG_SERVICE(Mock())
    monkeypatch.setattr(selector, "list", lambda: configs)
    assert selector.draft_candidates() == [cfg["id"] for cfg in configs]
    monkeypatch.setattr(lease.m, "_wait", lambda *a, **kw: {"phase": "deleted"})
    assert lease.m.stop(HANDLE)["phase"] == "deleted"


def test_retirement_keeps_deleted_observation_when_onboarding_times_out(lease):
    row = lease.row
    row["compute"].update(admission="admitted", proof={"nonce": "old"}, tickets={"old": {}})
    lease.m._store(HANDLE, row)
    lease.m.service.status.return_value = {"phase": "deleted"}
    lease.service._call.side_effect = TimeoutError("onboarding unavailable")
    with pytest.raises(TimeoutError), lease.m._operation(HANDLE):
        compute.retirement_proof(lease.m, HANDLE, row)
    member = lease.m.record(HANDLE)["compute"]
    assert member["admission_revision"] == 1
    assert "proof" not in member and "tickets" not in member


@pytest.mark.parametrize(
    "code,invalidates", [("PERMISSION_DENIED", True), ("UNAVAILABLE", False), ("NOT_FOUND", False)]
)
def test_bound_environment_read_refusal(lease, code, invalidates):
    from dot_bridge.errors import AsbRpcError

    lease.row["compute"].update(admission="admitted", proof={"nonce": "sample"}, tickets={"sample": {}})
    lease.m._store(HANDLE, lease.row)
    target = lease.m.target(HANDLE)
    access = env.EnvAccess(lease.m.home, lease.m.asb, target)
    lease.m.asb.unary.side_effect = AsbRpcError("fixture read", rpc_code=code)
    with pytest.raises(AsbRpcError):
        access.service.read_file(target.env_id, "/workspace/sample")
    member = lease.m.record(HANDLE)["compute"]
    assert member.get("admission_revision", 0) == int(invalidates)
    assert ("proof" in member) == ("tickets" in member) == (not invalidates)


@pytest.mark.parametrize(
    "observation", ["deleted", "foreign", "draft", "absent", "another draft", "new revision", "being built"]
)
def test_live_inventory_fences_only_explicit_lease_evidence(lease, monkeypatch, observation):
    from dot_bridge import owned_compute

    row = lease.row
    row["compute"].update(admission="admitted", proof={"nonce": "sample"}, tickets={"sample": {}})
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(owned_compute, "Environments", lambda *args: lease.m)
    monkeypatch.setattr(owned_compute, "compute_root", lambda *args: lease.m.home / row["account"])
    monkeypatch.setattr(owned_compute, "ConfigService", lambda *args: lease.service)
    config = {"id": row["environment_config_id"]}
    if observation == "deleted":
        lease.m.service.status.return_value = {"phase": "deleted"}
    elif observation == "foreign":
        config["is_owner"] = False
    elif observation == "draft":
        config["draft"] = {"id": "draft", "base_version_id": "another"}
    elif observation == "another draft":
        config["draft"] = {"id": "another-draft"}
    elif observation == "new revision":
        config.update(version_id="new", latest_ready_version_id="new", version_revision="99", name="new")
    elif observation == "being built":
        config["status"] = "building"
    lease.service.list.return_value = [] if observation == "absent" else [config]
    owned_compute.inventory(lease.m.home, lease.backend, lease.m.asb, configurations_only=observation != "deleted")
    member = lease.m.record(HANDLE)["compute"]
    ours = observation not in ("deleted", "foreign", "draft")
    assert member.get("admission_revision", 0) == int(not ours)
    assert ("proof" in member) == ("tickets" in member) == ours


def _sample_admission(lease):
    row = lease.row
    row["compute"].update(admission="admitted", proof={"nonce": "sample"}, tickets={"sample": {}})
    lease.m._store(HANDLE, row)


def _assert_sample(lease, invalidated):
    member = lease.m.record(HANDLE)["compute"]
    assert member.get("admission_revision", 0) == int(invalidated)
    assert ("proof" in member) == ("tickets" in member) == (not invalidated)


@pytest.mark.parametrize("status", [403, 401, 503])
def test_direct_environment_http_decoder(lease, monkeypatch, status):
    from dot_bridge.asb import AsbClient
    from dot_bridge.errors import AsbRpcError, AuthError, UpstreamForbidden
    from dot_bridge.upstream import retry_operation

    _sample_admission(lease)
    target = lease.m.target(HANDLE)
    transport = httpx.MockTransport(
        lambda req: httpx.Response(status, json={"error": {"code": "PERMISSION_DENIED"}} if status == 403 else {})
    )
    with httpx.Client(transport=transport) as http:
        adapter = AsbClient(lease.m.asb.auth, http_client=http)
        monkeypatch.setattr(adapter, "_headers", lambda **kw: ({}, "fixture"))
        target.service.asb = adapter
        with retry_operation(), pytest.raises({401: AuthError, 403: UpstreamForbidden, 503: AsbRpcError}[status]):
            target.service.read_file(target.env_id, "/workspace/file")
    _assert_sample(lease, status != 503)


def test_target_computer_timeout_preserves_admission(lease):
    _sample_admission(lease)
    lease.backend.list_computers.side_effect = TimeoutError("inventory")
    with pytest.raises((BridgeError, TimeoutError)):
        lease.m.target(HANDLE)
    _assert_sample(lease, False)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize(
    "conflict", [{"shareSettings": "other"}, {"draft": {"id": "draft", "baseVersionId": "other"}}, {"is_owner": 1}]
)
def test_inventory_commits_matching_page(lease, monkeypatch, partial, conflict):
    from dot_bridge import owned_compute

    # Other inventory tests substitute the service at import time. Exercise the real page decoder here.
    monkeypatch.setattr(owned_compute, "ConfigService", ConfigService)
    _sample_admission(lease)
    monkeypatch.setattr(owned_compute, "Environments", lambda *args: lease.m)
    monkeypatch.setattr(owned_compute, "compute_root", lambda *args: lease.m.home / lease.row["account"])
    first = {"data": [{"id": lease.row["environment_config_id"], **conflict}], "next_cursor": "more" if partial else ""}
    lease.m.asb.unary.side_effect = [first, TimeoutError("next page")]
    result = owned_compute.inventory(lease.m.home, lease.backend, lease.m.asb, configurations_only=True)
    assert lease.m.asb.unary.call_count == (2 if partial else 1)
    assert ("configurations" in result["errors"]) == partial
    _assert_sample(lease, True)


@pytest.mark.parametrize("body_failure", ["encoding", "disconnect"])
def test_direct_environment_keeps_refusal_headers(lease, monkeypatch, body_failure):
    from dot_bridge.asb import AsbClient
    from dot_bridge.errors import BackendError

    class BrokenBody(httpx.SyncByteStream):
        def __iter__(self):
            raise httpx.ReadError("interrupted error body")
            yield  # pragma: no cover

    _sample_admission(lease)
    target = lease.m.target(HANDLE)
    headers = {"content-encoding": "unexpected"} if body_failure == "encoding" else {}
    transport = httpx.MockTransport(lambda req: httpx.Response(403, headers=headers, stream=BrokenBody()))
    with httpx.Client(transport=transport) as http:
        adapter = AsbClient(lease.m.asb.auth, http_client=http)
        monkeypatch.setattr(adapter, "_headers", lambda **kw: ({}, "fixture"))
        target.service.asb = adapter
        with pytest.raises(BackendError) as caught:
            target.service.read_file(target.env_id, "/workspace/file")
    assert caught.value.status_code == 403
    _assert_sample(lease, True)


def test_the_replacement_of_a_lost_guest_keeps_its_way_and_its_ban_on_fallback(leaving):
    from dot_bridge.compute_replace_candidates import guest_options
    from dot_bridge.compute_replace_lost import template

    leaving.row["compute"]["guest_options"] = {"net": "podnet", "via": "warp", "fallback": False}
    leaving.m._store(HANDLE, leaving.row)
    assert leaving.reap()[1] == 0
    asked = guest_options(template(leaving.m, HANDLE))  # What the start of the fresh lease asks for.
    assert (asked["via"], asked["fallback"]) == ("warp", False)
