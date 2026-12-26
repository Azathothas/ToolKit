# SPDX-License-Identifier: 0BSD
"""The "dot-bridge cloud worker" environment config: sources, rendering, the config service and the
worker resolution (offline; the live checks are in the cloud_worker README)."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
from typing import Any

import pytest

from dot_bridge import cloud_worker_env as cwe
from dot_bridge.errors import AsbRpcError, ThreadNotFoundError, ValidationError

SRC = cwe.SOURCE_DIR


class FakeAsb:
    """EnvironmentConfigService double: scripted responses per method, every call recorded."""

    def __init__(self, configs: list[dict[str, Any]] | None = None) -> None:
        self.configs = configs or []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail: dict[str, Exception] = {}
        self.reads: list[dict[str, Any]] = []

    def unary(self, method: str, request: dict[str, Any] | None = None, *, timeout: float | None = None):
        name = method.split("/")[-1]
        self.calls.append((name, dict(request or {})))
        if name in self.fail:
            raise self.fail[name]
        if name == "ListConfigs":
            return {"data": {"values": self.configs}}
        if name == "ReadConfig":
            if self.reads:
                return {"config": self.reads.pop(0)}
            cfg = next(c for c in self.configs if c["id"] == request["environment_config_id"])
            return {"config": cfg}
        if name == "CreateConfig":
            cfg = {key: value for key, value in request.items() if key != "idempotency_key"}
            cfg.update(id="asenvcfg_new", is_owner=True, status="building")
            self.configs.append(cfg)
            return {"config": cfg}
        if name == "UpdateConfigDraft":
            cfg = next(c for c in self.configs if c["id"] == request["environment_config_id"])
            cfg["draft"] = {"revision": "3", "id": "d"}
            return {"config": dict(cfg)}
        if name == "ApproveConfigDraft":
            return {"config": {"id": request["environment_config_id"], "status": "building"}}
        if name == "BeginConfigDraftApproval":
            return {"operation": {"id": "op1"}}
        if name == "ReadEnvironmentOperation":
            return {"state": "MANAGED_ENVIRONMENT_OPERATION_STATE_SUCCEEDED"}
        if name == "CompleteConfigDraftApproval":
            return {"config": {"id": request["environment_config_id"], "status": "building"}}
        raise AssertionError(f"unexpected {name}")

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]


def ready_config(spec: cwe.ConfigSpec | None = None, **over: Any) -> dict[str, Any]:
    spec = spec or cwe.build_spec()
    cfg = {
        "id": "asenvcfg_mine",
        "name": cwe.CONFIG_NAME,
        "is_owner": True,
        "provider": cwe.PROVIDER,
        "share_settings": cwe.SHARE_PRIVATE,
        **spec.portal_fields(),
        "status": "ready",
        "version_id": "asenvcfgv_1",
        "latest_ready_version_id": "asenvcfgv_1",
        "cwd": "/workspace",
        "network_policy": {"unrestricted": {}},
        "secrets": {},
        "install_script": spec.install_script,
        "start_skill": spec.start_skill,
    }
    cfg.update(over)
    return cfg


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    cwe.clear_resolution_cache()
    monkeypatch.delenv(cwe.ENV_OVERRIDE, raising=False)
    yield
    cwe.clear_resolution_cache()


# --- pins ---


def test_shipped_pins_parse_and_cover_every_download():
    rows = {r["name"]: r for r in cwe.parse_pins((SRC / "pins.tsv").read_text(encoding="utf-8"))}
    assert {"tailbridge", "tailbridge-fallback", "go", "rustup", "rust", "rootbox-image"} <= set(rows)
    for row in rows.values():
        if row["kind"] in ("toolchain",) or (row["name"] == "podportal" and cwe.portal_pin() is None):
            continue
        assert re.fullmatch(r"[0-9a-f]{64}", row["sha256"]), row["name"]
        if row["kind"] != "image":
            assert row["url"].startswith("https://") and row["version"] in row["url"]
    # The tailbridge pin is the PR head with the sealed-runner fixes; the fallback is main.
    assert rows["tailbridge"]["version"].startswith("b91b501")
    assert rows["tailbridge-fallback"]["version"].startswith("c8deb01")


def _pins(*rows: str) -> str:
    base = [
        "tailbridge\tv\thttps://x/v/tb\t" + "a" * 64 + "\tscript\t-\talways",
        "tailbridge-fallback\tw\thttps://x/w/tb\t" + "b" * 64 + "\tscript\t-\talways",
        "rootbox-image\tt\t-\t" + "c" * 64 + "\timage\tdebian\talways",
    ]
    return "\n".join(base + list(rows)) + "\n"


@pytest.mark.parametrize(
    "row,why",
    [
        ("x\t1\thttps://h/1/x\tnotahash\tbin\t-\talways", "SHA-256"),
        ("x\t1\thttp://h/1/x\t" + "d" * 64 + "\tbin\t-\talways", "https"),
        ("x\t1\thttps://h/latest/x\t" + "d" * 64 + "\tbin\t-\talways", "version"),
        ("x\t1\thttps://h/1/x\t" + "d" * 64 + "\tweird\t-\talways", "kind"),
        ("x\t1\thttps://h/1/x\t" + "d" * 64 + "\tbin\t-", "fields"),
        ("tailbridge\t1\thttps://h/1/x\t" + "d" * 64 + "\tbin\t-\talways", "duplicate"),
    ],
)
def test_a_pin_without_version_and_checksum_is_refused(row, why):
    with pytest.raises(cwe.CloudEnvConfigError, match=why):
        cwe.parse_pins(_pins(row))


def test_pins_must_name_tailbridge_and_the_rootbox_image():
    with pytest.raises(cwe.CloudEnvConfigError, match="rootbox-image"):
        cwe.parse_pins(_pins().replace("rootbox-image", "other-image"))


# --- rendering ---


def decode_payload(encoded):
    if encoded.startswith("gz:"):
        return gzip.decompress(base64.b64decode(encoded[3:]))
    return base64.b64decode(encoded)


def test_rendered_script_embeds_every_payload_file_byte_exact():
    sources = cwe.load_sources()
    script = cwe.render_install_script(sources)
    assert "@@PAYLOAD@@" not in script and "@@SKILL_DIRS@@" not in script
    found = {}
    for line in script.splitlines():
        if line.startswith("cw_file "):
            _, name, mode, digest, b64 = line.split(" ")
            data = decode_payload(b64)
            assert hashlib.sha256(data).hexdigest() == digest
            found[name] = (mode, data.decode("utf-8"))
    assert found == {name: (mode, text) for name, (mode, text) in sources.files.items()}
    assert found["userland.sh"][0] == "755" and found["pins.tsv"][0] == "644"
    assert "CW_SKILL_DIRS='~/.agents/skills'" in script


def test_rendered_script_carries_no_secret_material():
    spec = cwe.build_spec()
    blob = spec.install_script + spec.start_skill
    decoded = "".join(
        decode_payload(line.split(" ")[4]).decode("utf-8")
        for line in spec.install_script.splitlines()
        if line.startswith("cw_file ")
    )
    for text in (blob, decoded):
        assert "tskey-" not in text
        assert "client_secret=" not in text
        assert "PRIVATE KEY" not in text
        # No GitHub link: no credentials, no gh login, no credential helper (operator requirement).
        assert "gh auth login" not in text and "credential.helper" not in text and "github_link_id" not in text
    # The start skill and the skill text forbid key handling explicitly.
    assert "Never log in" in spec.start_skill
    assert "never mint keys" in decoded


def test_crlf_sources_are_normalised(tmp_path):
    work = tmp_path / "cw"
    shutil.copytree(SRC, work)
    (work / "env.sh").write_bytes((SRC / "env.sh").read_bytes().replace(b"\n", b"\r\n"))
    lf = cwe.load_sources(SRC).files["env.sh"]
    assert cwe.load_sources(work).files["env.sh"] == lf


def test_a_bare_carriage_return_is_refused(tmp_path):
    work = tmp_path / "cw"
    shutil.copytree(SRC, work)
    (work / "rootbox").write_bytes(b"#!/bin/sh\recho\n")
    with pytest.raises(cwe.CloudEnvConfigError, match="carriage return"):
        cwe.load_sources(work)


def test_skill_dirs_are_plain_paths():
    sources = cwe.load_sources()
    with pytest.raises(ValidationError):
        cwe.render_install_script(sources, ("~/x; rm -rf /",))
    with pytest.raises(ValidationError):
        cwe.render_install_script(sources, ("~/../etc",))


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh")
def test_rendered_scripts_parse_as_posix_sh(tmp_path):
    spec = cwe.build_spec()
    target = tmp_path / "install.sh"
    target.write_text(spec.install_script, encoding="utf-8", newline="\n")
    for path in (target, SRC / "userland.sh", SRC / "session-start.sh", SRC / "rootbox", SRC / "env.sh"):
        assert subprocess.run(["sh", "-n", str(path)], capture_output=True).returncode == 0, path.name


@pytest.mark.skipif(shutil.which("sh") is None or shutil.which("base64") is None, reason="no POSIX sh")
def test_payload_decoder_refuses_a_tampered_file(tmp_path):
    lines = cwe.build_spec().install_script.splitlines()
    first = next(i for i, line in enumerate(lines) if line.startswith("cw_file "))
    head = "\n".join(lines[:first])
    good = next(line for line in lines if line.startswith("cw_file env.sh "))
    bad = " ".join(good.split(" ")[:4] + [base64.b64encode(b"tampered\n").decode()])
    env = {"HOME": tmp_path.as_posix(), "PATH": os.environ["PATH"]}
    for payload, ok in ((good, True), (bad, False)):
        res = subprocess.run(
            ["sh", "-c", f"{head}\n{payload}\necho decoded\n"], capture_output=True, text=True, env=env
        )
        assert (res.returncode == 0 and "decoded" in res.stdout) is ok, res.stdout + res.stderr
        assert ok or "checksum mismatch" in res.stdout


# --- the spec ---


def test_create_request_is_private_unrestricted_and_secret_free():
    req = cwe.build_spec().create_request()
    assert req["share_settings"] == "ENVIRONMENT_SHARE_SETTINGS_PRIVATE"
    assert req["provider"] == "ENVIRONMENT_PROVIDER_CAAS"
    assert req["network_policy"] == {"unrestricted": {}}
    assert req["cwd"] == "/workspace"
    assert req["portals"] == {"ssh": True, "http_ports": {"values": [8080]}}
    for absent in ("secrets", "runtime_requirements"):
        assert absent not in req
    assert req["repositories"] == {"values": []}
    # Same content, same idempotency key: a retried create cannot make a second config.
    assert req["idempotency_key"] == cwe.build_spec().create_request()["idempotency_key"]


# --- the service ---


class Memory:
    """The service remembers each key, also when the configuration that it made is deleted."""

    def __init__(self, monkeypatch):
        self.made, self.deleted, self.lose = {}, set(), 0
        monkeypatch.setattr(cwe.ConfigService, "find_named", lambda *a: [])
        monkeypatch.setattr(cwe.ConfigService, "_call", lambda _, method, body, **kw: self.call(method, body))
        self.service = cwe.ConfigService(FakeAsb([]))

    def call(self, method, body):
        assert method == "CREATE"
        cfg = self.made.setdefault(body["idempotency_key"], {"id": f"asenvcfg_{len(self.made)}", "name": body["name"]})
        if cfg["id"] in self.deleted:
            # As measured on 2026-12-26.
            raise ThreadNotFoundError("environment resource was not found", rpc_code=5, status_code=404)
        if self.lose:
            self.lose -= 1
            raise AsbRpcError("lost", status_code=503)
        return {"config": cfg}


def test_a_deleted_configuration_can_be_made_again(monkeypatch):
    """`configuration pool add` takes the lowest free number, so it met the deleted one each time."""
    memory, spec = Memory(monkeypatch), cwe.build_spec()
    first = memory.service.create(spec)["id"]
    assert memory.service.create(spec)["id"] == first  # A repeat makes no second one.
    seen = {first}
    for _ in range(3):
        memory.deleted |= seen
        again = memory.service.create(spec)["id"]
        assert again not in seen and memory.service.create(spec)["id"] == again
        seen.add(again)


def test_a_lost_reply_after_a_delete_makes_no_second_configuration(monkeypatch):
    memory, spec = Memory(monkeypatch), cwe.build_spec()
    memory.deleted.add(memory.service.create(spec)["id"])
    memory.lose = 1
    with pytest.raises(AsbRpcError, match="lost"):
        memory.service.create(spec)
    made = len(memory.made)
    assert memory.service.create(spec)["id"] not in memory.deleted and len(memory.made) == made


def test_the_first_key_is_the_one_of_all_releases_and_the_attempts_have_an_end(monkeypatch):
    spec = cwe.build_spec()
    assert spec.create_request()["idempotency_key"] == spec.create_request(0)["idempotency_key"]
    memory = Memory(monkeypatch)
    memory.deleted = {f"asenvcfg_{n}" for n in range(100)}
    with pytest.raises(AsbRpcError, match="not found"):
        memory.service.create(spec)
    assert len(memory.made) == cwe.CREATE_ATTEMPTS


def test_create_refuses_a_second_config_with_the_name():
    asb = FakeAsb([ready_config()])
    with pytest.raises(cwe.CloudEnvConfigError, match="already exists"):
        cwe.ConfigService(asb).create(cwe.build_spec())
    assert "CreateConfig" not in asb.names()


def test_a_config_owned_by_someone_else_is_not_ours():
    asb = FakeAsb([ready_config(is_owner=False)])
    cfg = cwe.ConfigService(asb).create(cwe.build_spec())
    assert cfg["id"] == "asenvcfg_new"


def test_update_drafts_on_the_live_version_then_approves():
    spec = cwe.build_spec()
    asb = FakeAsb([ready_config(spec, install_script="old")])
    cwe.ConfigService(asb).update("asenvcfg_mine", spec)
    names = asb.names()
    assert names.index("UpdateConfigDraft") < names.index("ApproveConfigDraft")
    draft = dict(asb.calls)["UpdateConfigDraft"]["update"]
    assert draft["base_version_id"] == "asenvcfgv_1"
    assert draft["install_script"] == spec.install_script and "secrets" not in draft
    assert dict(asb.calls)["ApproveConfigDraft"]["expected_revision"] == 3


def test_approval_falls_back_to_the_operation_flow():
    asb = FakeAsb([ready_config()])
    asb.fail["ApproveConfigDraft"] = AsbRpcError("unimplemented")
    svc = cwe.ConfigService(asb, sleep=lambda s: None)
    svc.approve("asenvcfg_mine", {"id": "asenvcfg_mine", "draft": {"revision": 4}})
    assert asb.names()[-3:] == ["BeginConfigDraftApproval", "ReadEnvironmentOperation", "CompleteConfigDraftApproval"]
    assert dict(asb.calls)["CompleteConfigDraftApproval"]["operation_id"] == "op1"


def test_an_approval_the_api_cannot_do_names_the_operator_step():
    asb = FakeAsb([ready_config()])
    asb.fail["ApproveConfigDraft"] = AsbRpcError("unimplemented")
    asb.fail["BeginConfigDraftApproval"] = AsbRpcError("permission denied")
    with pytest.raises(cwe.CloudEnvConfigError, match="ChatGPT Desktop settings.*dot-bridge cloud worker"):
        cwe.ConfigService(asb).approve("asenvcfg_mine", {"id": "asenvcfg_mine", "draft": {"revision": 1}})


def test_wait_ready_polls_until_the_current_version_is_ready():
    asb = FakeAsb([ready_config()])
    asb.reads = [
        ready_config(status="building", latest_ready_version_id=""),
        ready_config(status="ready", version_id="asenvcfgv_2", latest_ready_version_id="asenvcfgv_1"),
        ready_config(version_id="asenvcfgv_2", latest_ready_version_id="asenvcfgv_2"),
    ]
    t = [0.0]
    svc = cwe.ConfigService(asb, sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0])
    cfg = svc.wait_ready("asenvcfg_mine", timeout_s=600)
    assert cfg["latest_ready_version_id"] == "asenvcfgv_2"
    assert asb.names().count("ReadConfig") == 3


def test_wait_ready_fails_loud_on_a_failed_build():
    asb = FakeAsb([ready_config()])
    asb.reads = [ready_config(status="failed", latest_ready_version_id="")]
    with pytest.raises(cwe.CloudEnvConfigError, match="failed"):
        cwe.ConfigService(asb, sleep=lambda s: None).wait_ready("asenvcfg_mine")


def test_verify_checks_every_property_and_hides_ids():
    spec = cwe.build_spec()
    report = cwe.verify(ready_config(spec), spec)
    assert report["ok"] and all(report["checks"].values())
    assert "asenvcfg_mine" not in json.dumps(report)
    bad = cwe.verify(ready_config(spec, secrets={"values": [{"name": "X"}]}, start_skill="other"), spec)
    assert not bad["ok"]
    assert bad["checks"]["no_secrets"] is False and bad["checks"]["content_current"] is False


# --- resolution ---


def test_the_named_ready_config_is_chosen_by_default(tmp_path):
    asb = FakeAsb([ready_config()])
    assert cwe.resolve_worker_env_config(asb, tmp_path) == ("asenvcfg_mine", "/workspace", "default:named")


@pytest.mark.parametrize(
    "configs,reason",
    [
        ([], "no owned config"),
        ([ready_config(latest_ready_version_id="")], "no ready version"),
        ([ready_config(), ready_config(id="asenvcfg_two")], "2 configs"),
        ([ready_config(is_owner=False)], "no owned config"),
    ],
)
def test_anything_unresolved_falls_back_to_base_with_the_reason(tmp_path, configs, reason):
    res = cwe.resolve(FakeAsb(configs), tmp_path)
    assert res.as_tuple() == ("asenvcfg_base", "/workspace", "fallback:base")
    assert reason in (res.detail or "")


def test_a_lookup_error_falls_back_and_says_so(tmp_path):
    asb = FakeAsb()
    asb.fail["ListConfigs"] = AsbRpcError("down")
    res = cwe.resolve(asb, tmp_path)
    assert res.source == "fallback:base" and "lookup failed" in str(res.detail)


def test_override_order_env_then_selection(tmp_path, monkeypatch):
    asb = FakeAsb([ready_config()])
    cwe.write_selection(tmp_path, "base")
    assert cwe.resolve(asb, tmp_path).source == "selected:base"
    monkeypatch.setenv(cwe.ENV_OVERRIDE, "asenvcfg_mine")
    cwe.clear_resolution_cache()
    assert cwe.resolve(asb, tmp_path).as_tuple() == ("asenvcfg_mine", "/workspace", "env:named")
    assert dict(asb.calls)["ReadConfig"] == {"environment_config_id": "asenvcfg_mine"}


def test_an_overridden_wire_key_pins_a_config_id(tmp_path, monkeypatch):
    from dot_bridge import wire

    asb = FakeAsb([ready_config(), ready_config(id="asenvcfg_pinned", name="other")])
    active = wire.Wire({**wire.DEFAULT_WIRE.values, cwe.WIRE_KEY: "asenvcfg_pinned"}, overrides=(cwe.WIRE_KEY,))
    monkeypatch.setattr(wire, "active", lambda: active)
    assert cwe.resolve(asb, tmp_path).as_tuple() == ("asenvcfg_pinned", "/workspace", "wire:named")
    # The default value of the key is not a choice: the named config still wins.
    monkeypatch.setattr(wire, "active", lambda: wire.DEFAULT_WIRE)
    cwe.clear_resolution_cache()
    assert cwe.resolve(asb, tmp_path).config_id == "asenvcfg_mine"


def test_resolution_is_cached_for_a_while(tmp_path):
    asb = FakeAsb([ready_config()])
    t = [0.0]
    cwe.resolve(asb, tmp_path, clock=lambda: t[0])
    cwe.resolve(asb, tmp_path, clock=lambda: t[0])
    assert asb.names().count("ListConfigs") == 1
    t[0] = cwe.RESOLVE_TTL_S + 1
    cwe.resolve(asb, tmp_path, clock=lambda: t[0])
    assert asb.names().count("ListConfigs") == 2


def test_selection_file_is_versioned_and_default_clears_it(tmp_path):
    path = cwe.write_selection(tmp_path, "dot-bridge cloud worker")
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == cwe.SELECTION_VERSION
    assert cwe.read_selection(tmp_path) == "dot-bridge cloud worker"
    path.write_text(json.dumps({"version": 99, "config": "x"}), encoding="utf-8")
    assert cwe.read_selection(tmp_path) is None
    asb = FakeAsb([ready_config()])
    payload, code = cwe.cloudenv_command(asb, tmp_path, "select", value="default")
    assert code == 0 and payload["selection"] is None and not path.exists()
    with pytest.raises(ValidationError):
        cwe.write_selection(tmp_path, "bad\nname")


def test_public_resolution_never_carries_the_raw_id(tmp_path):
    res = cwe.resolve(FakeAsb([ready_config()]), tmp_path)
    assert "asenvcfg_mine" not in json.dumps(res.public())


# --- the command ---


def test_update_is_a_no_op_when_the_live_content_is_current(tmp_path):
    asb = FakeAsb([ready_config()])
    payload, code = cwe.cloudenv_command(asb, tmp_path, "update")
    assert code == 0 and payload["updated"] is False
    assert "UpdateConfigDraft" not in asb.names()


def test_verify_exits_nonzero_on_drift(tmp_path):
    asb = FakeAsb([ready_config(start_skill="stale")])
    payload, code = cwe.cloudenv_command(asb, tmp_path, "verify")
    assert code == 1 and payload["checks"]["content_current"] is False


def test_cli_parses_the_cloudenv_verbs():
    from dot_bridge.cli import _build_parser

    parser = _build_parser()
    args = parser.parse_args(["configuration", "select", "base"])
    assert args.command == "configuration" and args.configuration_action == "select" and args.selection == "base"
    args = parser.parse_args(["configuration", "create", "--no-wait", "--timeout", "60"])
    assert args.no_wait is True and args.timeout == 60.0


# --- bootstrap ---


class FakeEnvAsb:
    """EnvironmentService double for bootstrap: the spec, WriteFile, and the start / poll commands."""

    def __init__(self, script: str, start_state: str = "started", polls: int = 2, rc: str = "0") -> None:
        self.script, self.start_state, self.polls, self.rc = script, start_state, polls, rc
        self.written: dict[str, bytes] = {}
        self.commands: list[list[str]] = []

    def unary(self, method: str, request: dict[str, Any] | None = None, *, timeout: float | None = None):
        name = method.split("/")[-1]
        if name == "ReadEnvironmentSpec":
            return {"spec": {"installScript": self.script}}
        if name == "WriteFile":
            self.written[request["path"]] = base64.b64decode(request["data_base64"])
            return {}
        if name == "ExecuteCommand":
            argv = request["command"]["values"]
            self.commands.append(argv)
            if argv[2] == cwe.BOOTSTRAP_START:
                return {"exit_code": 0, "stdout": f"STATE={self.start_state}\n", "stderr": ""}
            self.polls -= 1
            if self.polls > 0:
                return {"exit_code": 0, "stdout": "RC=\n", "stderr": ""}
            run, digest = self.commands[0][-2:]
            setup = {"as_root": False, "steps_failed": [], "steps_ok": cwe.REQUIRED_STEPS.split()}
            facts = {"setup": setup, "tailbridge": {"backend": "NeedsLogin"}}
            return {
                "exit_code": 0,
                "stdout": f"RC={self.rc}\nRUN={run} {digest}\nFACTS\n{json.dumps(facts)}\n",
                "stderr": "",
            }
        raise AssertionError(name)


def test_bootstrap_runs_the_environments_own_script_and_returns_its_facts():
    asb = FakeEnvAsb("#!/bin/sh\necho hi\n")
    res = cwe.bootstrap(asb, "env1", sleep=lambda s: None)
    assert asb.written[f"/tmp/dot-bridge-cw-{asb.commands[0][-2]}.sh"] == b"#!/bin/sh\necho hi\n"
    start = asb.commands[0]
    assert start[-1] == hashlib.sha256(b"#!/bin/sh\necho hi\n").hexdigest()
    assert res["state"] == "ran" and res["exit_code"] == 0 and res["tailbridge"]["backend"] == "NeedsLogin"


def test_bootstrap_refuses_a_damaged_transfer_and_an_empty_spec():
    with pytest.raises(cwe.CloudEnvConfigError, match="damaged"):
        cwe.bootstrap(FakeEnvAsb("x", start_state="bad_script"), "env1", sleep=lambda s: None)
    with pytest.raises(cwe.CloudEnvConfigError, match="no install script"):
        cwe.bootstrap(FakeEnvAsb(""), "env1", sleep=lambda s: None)


def test_bootstrap_times_out_loud():
    t = [0.0]
    asb = FakeEnvAsb("x", polls=10_000)
    with pytest.raises(cwe.CloudEnvConfigError, match="Timed out"):
        cwe.bootstrap(asb, "env1", timeout_s=60, sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0])


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh")
def test_bootstrap_scripts_parse_as_posix_sh():
    for script in (cwe.BOOTSTRAP_START, cwe.BOOTSTRAP_POLL):
        assert subprocess.run(["sh", "-n", "-c", script], capture_output=True).returncode == 0


class FakeBuildAsb(FakeEnvAsb):
    """Onboarding draft, its environment, the snapshot operation and the version it publishes."""

    def __init__(self, op_state: str = "SUCCEEDED", publishes: bool = True) -> None:
        super().__init__("#!/bin/sh\n")
        self.op_state, self.publishes = op_state, publishes
        self.version = "v1"
        self.names: list[str] = []

    def unary(self, method: str, request: dict[str, Any] | None = None, *, timeout: float | None = None):
        name = method.split("/")[-1]
        self.names.append(name)
        if name == "ReadConfig":
            return {"config": ready_config(version_id=self.version, latest_ready_version_id=self.version)}
        if name == "CreateOnboardingDraft":
            assert request["start_thread"] is False
            return {"draft_id": "d1", "environment_id": "env1"}
        if name == "ReadEnvironmentStatuses":
            return {
                "data": {
                    "values": [
                        {"status": "ENVIRONMENT_REGISTRY_STATUS_CONNECTED", "observations": {"phase": "running"}}
                    ]
                }
            }
        if name == "ReadOnboardingDraft":
            return {"config": {"draft": {"revision": "2"}}}
        if name == "BeginOnboardingDraftApproval":
            assert request["expected_revision"] == 2 and request["draft_id"] == "d1"
            return {"operation": {"id": "op1"}}
        if name == "ReadEnvironmentOperation":
            if self.op_state == "SUCCEEDED" and self.publishes:
                self.version = "v2"
            return {"state": "MANAGED_ENVIRONMENT_OPERATION_STATE_" + self.op_state}
        if name == "DiscardOnboardingDraft":
            return {}
        return super().unary(method, request, timeout=timeout)


def test_build_snapshot_publishes_a_new_version_from_the_onboarding_environment():
    asb = FakeBuildAsb()
    res = cwe.build_snapshot(asb, "asenvcfg_mine", sleep=lambda s: None)
    assert res["published"] is True and res["config"]["version"] == cwe.short_hash("v2")
    assert asb.names.index("WriteFile") < asb.names.index("BeginOnboardingDraftApproval")
    assert "DiscardOnboardingDraft" not in asb.names


@pytest.mark.parametrize(
    "op_state,publishes,match", [("FAILED", True, "build failed"), ("SUCCEEDED", False, "no new version")]
)
def test_a_failed_snapshot_discards_the_draft_and_fails_loud(op_state, publishes, match):
    asb = FakeBuildAsb(op_state, publishes)
    with pytest.raises(cwe.CloudEnvConfigError, match=match):
        cwe.build_snapshot(asb, "asenvcfg_mine", sleep=lambda s: None)
    assert asb.names[-1] == "DiscardOnboardingDraft"


@pytest.mark.parametrize("method", ["ApproveConfigDraft", "BeginConfigDraftApproval"])
def test_setup_approval_stops_on_policy_refusal(method):
    from dot_bridge.errors import PolicyRefusal

    asb = FakeAsb()
    asb.fail["ApproveConfigDraft"] = AsbRpcError("unimplemented")
    asb.fail[method] = PolicyRefusal("service reason")
    with pytest.raises(PolicyRefusal, match="service reason"):
        cwe.ConfigService(asb).approve("config", {"id": "config", "draft": {"revision": 1}})
    assert asb.names().count(method) == 1 and asb.names()[-1] == method
