"""compute bakes and allocates only on its own configuration, never on the shared worker configuration."""

import re
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_cloud_worker_env import FakeAsb as ConfigAsb
from test_cloud_worker_env import ready_config

from dot_bridge import cloud_worker_env as cwe
from dot_bridge import compute_admission as admission
from dot_bridge.errors import BridgeError, ValidationError

SHARED = [cwe.CONFIG_NAME, cwe.OFFLINE_CONFIG_NAME, "dot-bridge vm-pool 2", "vm-pool 3", "", "dot-bridge compute x"]


@pytest.mark.parametrize("name", SHARED)
def test_compute_refuses_every_shared_or_foreign_name(name):
    with pytest.raises(ValidationError):
        cwe.require_compute_config(name)


@pytest.mark.parametrize("name", [cwe.COMPUTE_CONFIG_NAME, "dot-bridge compute 2"])
def test_compute_names(name):
    assert cwe.require_compute_config(name) == name
    assert not cwe.worker_config_name(name)


@pytest.mark.parametrize("name", [cwe.CONFIG_NAME, cwe.OFFLINE_CONFIG_NAME, "dot-bridge vm-pool 2"])
def test_create_by_name_never_targets_the_shared_configuration(tmp_path, name):
    asb = Mock()
    with pytest.raises(ValidationError):
        cwe.cloudenv_command(asb, tmp_path, "create", config_name=name)
    asb.unary.assert_not_called()


def test_compute_create_publishes_its_own_configuration(tmp_path, monkeypatch):
    service = ConfigAsb([])
    published = Mock(return_value=(ready_config(name=cwe.COMPUTE_CONFIG_NAME, version_revision=1), {"ok": True}))
    monkeypatch.setattr(cwe, "_publish", published)
    monkeypatch.setattr(cwe, "_snapshot_result", lambda out, build: out.update(published=True))
    created = Mock(return_value={"id": "asenvcfg_compute", "name": cwe.COMPUTE_CONFIG_NAME})
    monkeypatch.setattr(cwe.ConfigService, "create", created)
    monkeypatch.setattr(
        cwe.ConfigService,
        "wait_ready",
        lambda self, ident, **kw: ready_config(id=ident, name=cwe.COMPUTE_CONFIG_NAME, version_revision=1),
    )
    out, code = cwe.cloudenv_command(service, tmp_path, "create", config_name=cwe.COMPUTE_CONFIG_NAME)
    assert code == 0 and out["created"] and out["published"]
    spec = created.call_args.args[0]
    assert spec.name == cwe.COMPUTE_CONFIG_NAME
    assert published.call_args.args[2].name == cwe.COMPUTE_CONFIG_NAME


def test_compute_up_defaults_to_and_requires_the_compute_configuration():
    assert admission.selection(None, None) == cwe.COMPUTE_CONFIG_NAME
    with pytest.raises(ValidationError):
        admission.selection(None, cwe.CONFIG_NAME)


def test_compute_up_on_the_shared_name_allocates_nothing(tmp_path):
    manager = SimpleNamespace(home=tmp_path, start=Mock())
    args = SimpleNamespace(resume=None, ttl="2h", route="auto", output=None, config_name=cwe.CONFIG_NAME)
    out, code = admission.launch(manager, args)
    assert code == 1 and out["state"] == "refused"
    manager.start.assert_not_called()


def test_env_start_refuses_compute_on_the_shared_configuration(tmp_path):
    from dot_bridge.env_access import Environments

    manager = Environments.__new__(Environments)
    manager.home, manager.asb = tmp_path, Mock()
    with pytest.raises((ValidationError, BridgeError)):
        manager.start(draft=True, compute_config=cwe.CONFIG_NAME, compute_request={})
    manager.asb.unary.assert_not_called()


def test_shared_fingerprint_set_is_not_widened_for_compute():
    assert "1ab0657247dd4864" not in cwe.PREVIOUS_COMPUTE_RECIPES


def test_missing_publication_source_still_refuses_when_the_slot_is_free(tmp_path, monkeypatch):
    service = ConfigAsb([ready_config()])
    service.auth = SimpleNamespace(codex_home=tmp_path, read=lambda **kw: SimpleNamespace(account_id="example"))
    monkeypatch.setattr(cwe, "_slot_busy", lambda *a: False)
    with pytest.raises(cwe.CloudEnvConfigError, match="Missing publication source"):
        cwe.cloudenv_command(service, tmp_path, "update", wait=False)


def lease_sshd_module(monkeypatch):
    import importlib.util
    import sys
    import types

    for name in ("fcntl", "pwd"):  # guest-only modules; the tested function does not use them
        monkeypatch.setitem(sys.modules, name, sys.modules.get(name) or types.ModuleType(name))
    spec = importlib.util.spec_from_file_location("lease_sshd", cwe.SOURCE_DIR / "lease-sshd.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_lease_daemon_exempts_loopback_from_penalties():
    lines = (cwe.SOURCE_DIR / "lease-sshd.conf").read_text().splitlines()
    assert "PerSourcePenaltyExemptList 127.0.0.1/32,::1/128" in lines


def test_session_environment_is_validated_data(tmp_path, monkeypatch):
    module = lease_sshd_module(monkeypatch)
    ca = tmp_path / "ca.pem"
    ca.write_text("x")
    environ = {
        "HTTPS_PROXY": "http://proxy.internal:3128",
        "HTTP_PROXY": "http://proxy.internal:3128; rm -rf ~",
        "NO_PROXY": "localhost,127.0.0.1,.internal",
        "SSL_CERT_FILE": ca.as_posix(),
        "REQUESTS_CA_BUNDLE": "/nonexistent/ca.pem",
        "PATH": "/opt/runtime/bin:/usr/bin",
    }
    env = module.session_environment(environ)
    assert env["HTTPS_PROXY"] == "http://proxy.internal:3128"
    assert "HTTP_PROXY" not in env and "REQUESTS_CA_BUNDLE" not in env
    # The platform runtime PATH reaches non-login sessions, so tools resolve to the attested binaries.
    assert env["PATH"].endswith("/opt/runtime/bin:/usr/bin")
    environ["PATH"] = "/usr/bin:relative/dir"
    assert "PATH" not in module.session_environment(environ)
    assert env["NO_PROXY"] == "localhost,127.0.0.1,.internal"


def test_update_by_compute_name_converges_only_compute(tmp_path, monkeypatch):
    converge = Mock(return_value={"created": False})
    monkeypatch.setattr(cwe, "_create_compute", converge)
    assert cwe.cloudenv_command(Mock(), tmp_path, "update", config_name=cwe.COMPUTE_CONFIG_NAME)[0] == {
        "created": False
    }
    assert converge.call_args.args[3].name == cwe.COMPUTE_CONFIG_NAME
    with pytest.raises(ValidationError):
        cwe.cloudenv_command(Mock(), tmp_path, "update", config_name=cwe.CONFIG_NAME)
    assert converge.call_count == 1


# --- C8: one guard for every named configuration path; consent and journal scoping for compute's own ---------

NAMED_REFUSED = [cwe.CONFIG_NAME, cwe.OFFLINE_CONFIG_NAME, "dot-bridge vm-pool 2", "vm-pool 7", "custom config"]


@pytest.mark.parametrize("verb", ["create", "update", "verify"])
@pytest.mark.parametrize("name", NAMED_REFUSED)
def test_every_named_path_refuses_non_compute_names_before_any_rpc(tmp_path, verb, name):
    service = ConfigAsb([ready_config(), ready_config(id="asenvcfg_pool", name="dot-bridge vm-pool 2")])
    with pytest.raises(ValidationError):
        cwe.cloudenv_command(service, tmp_path, verb, config_name=name, expected_upgrade="a" * 64)
    assert service.calls == []


def compute_config(**over):
    spec = replace(cwe.build_spec(), name=cwe.COMPUTE_CONFIG_NAME)
    return ready_config(spec, id="asenvcfg_compute", name=cwe.COMPUTE_CONFIG_NAME, version_revision=4, **over)


def converge(monkeypatch, cfg):
    service = ConfigAsb([cfg])
    monkeypatch.setattr(cwe.ConfigService, "wait_ready", lambda self, ident, **kw: self.read(ident))
    published = Mock(return_value=(cfg, {"ok": True}))
    monkeypatch.setattr(cwe, "_publish", published)
    monkeypatch.setattr(cwe, "_snapshot_result", lambda out, build: out.update(published=True))
    return service, published


def test_stale_allocation_offers_runnable_inbox_bound_update(tmp_path, monkeypatch):
    from dot_bridge import cli, compute_guest_bake

    stale = compute_config(install_script="echo older compute recipe")
    service, published = converge(monkeypatch, stale)
    manager = SimpleNamespace(home=tmp_path, asb=service, start=Mock(side_effect=cwe.CloudEnvConfigError("stale")))
    parser = cli._build_parser()
    refusal, code = admission.launch(manager, parser.parse_args(["compute", "up", "--plain"]))
    assert code == 1
    args = parser.parse_args(refusal["next_argv"][1:])
    assert args.configuration_action == "update" and args.if_release
    with compute_guest_bake.requested(args):
        report, _ = cwe.cloudenv_command(service, tmp_path, "verify", config_name=args.config_name)
        assert args.if_release == report["upgrade_revision"]
        _, code = cwe.cloudenv_command(
            service, tmp_path, args.configuration_action, config_name=args.config_name, expected_upgrade=args.if_release
        )
    assert code == 0 and "UpdateConfigDraft" in service.names() and published.called


def test_compute_update_honours_a_supplied_digest(tmp_path, monkeypatch):
    stale = compute_config(install_script="echo older compute recipe")
    service, published = converge(monkeypatch, stale)
    spec = replace(cwe.build_spec(), name=cwe.COMPUTE_CONFIG_NAME)
    offered = cwe._upgrade_revision(stale, spec, rebake=True)
    assert offered
    with pytest.raises(cwe.CloudEnvConfigError) as caught:
        cwe.cloudenv_command(
            service, tmp_path, "update", config_name=cwe.COMPUTE_CONFIG_NAME, expected_upgrade="b" * 64
        )
    assert "changed since configuration verify offered" in str(caught.value)
    assert "UpdateConfigDraft" not in service.names() and not published.called
    cwe.cloudenv_command(service, tmp_path, "update", config_name=cwe.COMPUTE_CONFIG_NAME, expected_upgrade=offered)
    assert "UpdateConfigDraft" in service.names() and published.called


def test_create_never_converges_an_existing_compute_configuration(tmp_path, monkeypatch):
    service, published = converge(monkeypatch, compute_config(install_script="echo older compute recipe"))
    with pytest.raises(cwe.CloudEnvConfigError) as caught:
        cwe.cloudenv_command(service, tmp_path, "create", config_name=cwe.COMPUTE_CONFIG_NAME)
    assert "exists with other content" in str(caught.value)
    assert "UpdateConfigDraft" not in service.names() and not published.called


def test_stale_portals_with_current_content_are_repaired(tmp_path, monkeypatch):
    service, published = converge(monkeypatch, compute_config(portals={"ssh": True}))
    cwe.cloudenv_command(service, tmp_path, "update", config_name=cwe.COMPUTE_CONFIG_NAME)
    assert "UpdateConfigDraft" in service.names() and published.called


def test_compute_publication_journal_never_blocks_the_shared_route(tmp_path):
    compute = cwe._snapshot_pending(tmp_path, cwe.COMPUTE_CONFIG_NAME)
    shared = cwe._snapshot_pending(tmp_path)
    assert compute != shared and shared == cwe._snapshot_pending(tmp_path, cwe.CONFIG_NAME)
    compute.parent.mkdir(parents=True)
    compute.write_text("{}")
    assert not shared.exists()


# --- C8: compute never writes to, cleans or names the container's platform state ------------------------------

PLATFORM = re.compile(r"\.(?:codex|config|docker)(?=[/\"'\s]|$)|/tmp/codex-", re.M)


def platform_state_in(data):
    """The first line that names a folder of the platform, or None. A compiled Go program also holds the name of a
    type of net/http, `httpproxy.config`, which is no path."""
    text = data.decode("utf-8", errors="replace")
    if data.startswith(b"\x7fELF"):
        text = re.sub(r"\bhttpproxy\.config\b(?!/)", "", text)
    if match := PLATFORM.search(text):
        return text[text.rfind("\n", 0, match.start()) + 1 : text.find("\n", match.end())].strip()[:200]


@pytest.mark.parametrize("program", [False, True])
def test_only_the_type_name_of_go_is_no_platform_state(program):
    magic = b"\x7fELF" if program else b"#!/bin/sh\n"
    assert bool(platform_state_in(magic + b"\0*httpproxy.config x")) != program
    for path in (b"/.config/", b"~/.codex\n", b"httpproxy.config/state", b"/home/agent/.docker/x"):
        assert platform_state_in(magic + b"\0*httpproxy.config\0" + path)


def test_baked_scripts_never_touch_platform_state():
    root = cwe.SOURCE_DIR
    files = [p for p in root.rglob("*") if p.is_file() and p.suffix not in (".md", ".pyc", ".sha256", ".tsv")]
    assert any(p.name == "userland.sh" for p in files) and any(p.name == "main.go" for p in files)
    for path in files:
        assert not (line := platform_state_in(path.read_bytes())), f"{path.name}: {line}"


def test_compute_guest_programs_never_name_platform_state():
    from pathlib import Path

    from dot_bridge import compute_checkpoint_guest, compute_session

    programs = {name: getattr(compute_session, name) for name in ("GUEST_IDENTITY", "START", "HOST", "RELAY")}
    programs.update(
        network=admission.NETWORK_PROGRAM,
        upload=compute_session.UPLOAD_PROGRAM,
        cleanup=compute_session.CLEANUP_PROGRAM,
    )
    programs["clock"] = admission.CLOCK_PROGRAM
    programs["TOOLS"] = admission.TOOLS
    programs["checkpoint"] = Path(compute_checkpoint_guest.__file__).read_text(encoding="utf-8")
    for name, text in programs.items():
        assert not PLATFORM.search(text), name
        assert not compute_session.PLATFORM_STATE.search(text), name


@pytest.mark.parametrize(
    "argv",
    [
        ["rm", "-rf", "~/.codex"],
        ["sh", "-c", 'rm -rf "$HOME/.config/x"'],
        ["find", "/home/user/.docker", "-delete"],
        ["rm", "-rf", "/tmp/codex-exec-1"],
        ["rm", "-rf", "./codex-_fixture"],
        ["cp", "x", "${HOME}/.codex/skills/y"],
    ],
)
def test_runtime_guard_refuses_platform_state_before_any_call(argv):
    from dot_bridge import compute_session

    manager = SimpleNamespace(service=Mock())
    with pytest.raises(BridgeError):
        compute_session.shell(manager, {"environment_id": "env"}, argv)
    with pytest.raises(BridgeError):
        compute_session.write_guest(manager, {"environment_id": "env"}, " ".join(argv), b"x")
    with pytest.raises(BridgeError):
        admission.remote(manager, "env-" + "a" * 32, {}, "portal", argv)
    manager.service.execute.assert_not_called()
    manager.service.write_file.assert_not_called()


def test_runtime_guard_allows_compute_state():
    from dot_bridge import compute_session

    manager = SimpleNamespace(service=Mock())
    manager.service.execute.return_value = {"exit_code": 0, "stdout": "ok"}
    for argv in (["mkdir", "-p", "/workspace/outputs"], ["cat", ".local/state/dot-bridge-cloud-worker/leases/x"]):
        assert compute_session.shell(manager, {"environment_id": "env"}, argv) == "ok"


def test_baked_scripts_never_write_go_configuration():
    # `go telemetry ...` and `go env -w` both write under the user config directory.
    for path in cwe.SOURCE_DIR.rglob("*"):
        if path.is_file() and path.suffix not in (".md", ".pyc", ".sha256", ".tsv"):
            text = path.read_text(encoding="utf-8", errors="replace")
            assert not re.search(r"\bgo\s+(?:telemetry\b|env\s+-w\b)", text), path.name


def test_every_tool_runner_is_isolated():
    userland = (cwe.SOURCE_DIR / "userland.sh").read_text()
    head = userland[: userland.index("step() {")]
    assert '. "$CW_DIR/isolate.sh" && cw_isolate "$STATE/xdg"' in head  # before any step runs a tool
    assert "isolate.sh" in (cwe.SOURCE_DIR / "compute-manifest.py").read_text()
    assert "XDG_CONFIG_HOME" in (cwe.SOURCE_DIR / "relay/build.sh").read_text()
    assert ("isolate.sh", "isolate.sh", "644") in cwe.PAYLOAD_FILES


def test_legacy_env_sh_stays_documented():
    from dot_bridge.registry import FILES

    assert "W/.config/dot-bridge-cloud-worker/env.sh" in FILES  # pre-C8 snapshots keep it
    assert "~/.config/dot-bridge-cloud-worker/env.sh" in (cwe.SOURCE_DIR / "AGENTS.md").read_text()


def test_rendered_installer_and_embedded_programs_never_name_platform_state():
    from dot_bridge import compute_session

    spec = replace(cwe.build_spec(), name=cwe.COMPUTE_CONFIG_NAME)
    texts = {
        "installer": spec.install_script,
        "start skill": spec.start_skill,
        "bootstrap start": cwe.BOOTSTRAP_START,
        "bootstrap poll": cwe.BOOTSTRAP_POLL,
        "skill dirs": " ".join(cwe.SKILL_DIRS),
    }
    for name, text in texts.items():
        assert not compute_session.PLATFORM_STATE.search(text), name


def test_sshd_gets_allowlisted_settings_from_launcher(monkeypatch):
    module = lease_sshd_module(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "https://fixture.example:443")
    monkeypatch.setenv("OTHER_PRIVATE_SETTING", "fixture")
    env = module.session_environment()
    assert env.get("HTTPS_PROXY") == "https://fixture.example:443"
    assert "OTHER_PRIVATE_SETTING" not in env


def test_pending_bake_recovery_and_guarded_pin_rotation(tmp_path, monkeypatch):
    from dot_bridge import compute_guest_bake as bake
    from dot_bridge.env_access import Environments
    from dot_bridge.install_mcp import launcher_command

    cfg = compute_config()
    service = ConfigAsb([cfg])
    name = cwe.COMPUTE_CONFIG_NAME
    manager = Environments(tmp_path, None, service)
    monkeypatch.setattr(cwe.ConfigService, "wait_ready", lambda self, ident, **kw: self.read(ident))
    monkeypatch.setattr(cwe, "_desired_inbox", lambda: "a" * 64)
    monkeypatch.setattr(cwe, "build_snapshot", Mock(side_effect=bake.BakeFailure("bwrap self-test exit 1")))
    with pytest.raises(bake.BakeFailure) as failure:
        cwe.cloudenv_command(service, tmp_path, "update", config_name=name)
    item = next(row for row in manager.recovery_status() if row["scope"] == "snapshot")
    assert item["cause"] == "guest_bake_failed" and "bwrap" in item["blocking_cause"]
    assert launcher_command() in item["command"] and "configuration update --compute-configuration" in item["command"]
    assert item["command"] in str(failure.value) and item["ref"] in str(failure.value)
    assert manager.gc(recheck=item["ref"])["command"] == item["command"]
    monkeypatch.setattr(cwe, "_desired_inbox", lambda: "b" * 64)
    with pytest.raises(cwe.CloudEnvConfigError, match="another guest inbox"):
        cwe.cloudenv_command(service, tmp_path, "update", config_name=name)
    report, code = cwe.cloudenv_command(service, tmp_path, "verify", config_name=name)
    assert code == 1 and report["upgrade_revision"]
    monkeypatch.setattr(cwe, "build_snapshot", Mock(return_value={}))
    _, code = cwe.cloudenv_command(
        service, tmp_path, "update", config_name=name, expected_upgrade=report["upgrade_revision"]
    )
    assert code == 0 and not cwe._snapshot_pending(tmp_path, name).exists()


@pytest.mark.parametrize(
    "flag,value",
    [
        ("net", "passt"),
        ("ram_percent", 80),
        ("size", "4v24g53d"),
        ("persistent_tailnet", True),
        ("persistent_tailnet", False),
    ],
)
def test_plain_conflicts_name_flag_and_have_no_recovery(tmp_path, flag, value):
    from dot_bridge.compute_calls import up

    manager = SimpleNamespace(home=tmp_path, start=Mock())
    report, code = up(manager, plain=True, **{flag: value})
    expected = "ephemeral_tailnet" if value is False else flag
    assert code and report["error_class"] == "definitive_refusal" and report["next_argv"] is None
    assert "--" + expected.replace("_", "-") in report["detail"]
    manager.start.assert_not_called()


def test_compute_tailnet_override_and_preallocation_check(tmp_path, monkeypatch):
    from dot_bridge.cli import _build_parser
    from dot_bridge.compute_calls import up
    from dot_bridge.compute_guest_tailnet import workers

    path = tmp_path / "synthetic"
    parser = _build_parser()
    for action, rest in (("up", []), ("down", ["handle"]), ("reap", []), ("extend", ["handle", "--ttl", "2h"])):
        args = parser.parse_args(["compute", action, *rest, "--tailscale-credential-file", str(path)])
        assert args.tailscale_credential_file == str(path)
    manager = SimpleNamespace(
        home=tmp_path, backend=None, asb=None, start=Mock(side_effect=BridgeError("Synthetic allocation refused."))
    )
    monkeypatch.delenv("DOT_BRIDGE_TS_CREDENTIAL_FILE", raising=False)
    monkeypatch.delenv("DOT_BRIDGE_TS_OAUTH_FILE", raising=False)
    report, code = up(manager, persistent_tailnet=True)
    assert code and "--persistent-tailnet" in report["detail"] and report["next_argv"] is None
    manager.start.assert_not_called()
    manager.tailscale_credential_file = str(path)
    path.write_text("tskey-api-synthetic", encoding="utf8")
    up(manager, persistent_tailnet=True)
    request = manager.start.call_args.kwargs["compute_request"]
    assert request["tailscale_credential_file"] == str(path)
    del manager.tailscale_credential_file
    assert workers(manager, request).config.oauth_file == path


def test_guide_explains_what_a_configuration_costs():
    from pathlib import Path

    guide = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf8")
    page = guide.split("### How compute configurations are built\n", 1)[1].split("\n### ", 1)[0]
    for term in ("cloud-config.lock", "configuration pool add", "--add-configuration", "an image of its own"):
        assert term in page
    assert "configuration create --count 6" in page and f"takes {cwe.COMPUTE_IMAGE_MINUTES} minutes" in page
    assert f"takes {admission.start_time(guest=True)} minutes" in page
    assert f"{cwe.LINE_WAIT_S // 3600} hours for the wait" in page


def test_six_named_creates_bake_each_configuration_concurrently(tmp_path, monkeypatch):
    """No build ends before all six have begun. A program that makes one after the other never gets there."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    names = [cwe.COMPUTE_CONFIG_NAME, *(f"{cwe.COMPUTE_CONFIG_NAME} {n}" for n in range(2, 7))]
    builds = []
    spec = cwe.build_spec()

    class Service(ConfigAsb):
        def unary(self, method, request, **kwargs):
            if method.endswith("/CreateConfig"):
                name = request["name"]
                cfg = ready_config(spec, name=name, id=f"asenvcfg_{names.index(name)}", version_revision=1)
                self.configs.append(cfg)
                return {"config": cfg}
            return super().unary(method, request, **kwargs)

    service = Service()
    begin, all_begun = threading.Barrier(len(names)), threading.Barrier(len(names))

    def bake(asb, ident, **kwargs):
        builds.append(ident)
        try:
            all_begun.wait(timeout=30)
        except threading.BrokenBarrierError:
            raise AssertionError(f"Only {len(builds)} of {len(names)} builds ran side by side.") from None
        return {"ok": True}

    def create(name):
        begin.wait(timeout=30)
        return cwe.cloudenv_command(service, tmp_path, "create", config_name=name)

    monkeypatch.setattr(cwe, "build_snapshot", bake)
    with ThreadPoolExecutor(len(names)) as pool:
        results = list(pool.map(create, names))
    assert all(code == 0 and out["created"] and out["verify"]["ok"] for out, code in results)
    assert len(builds) == len(set(builds)) == len(names)


def test_visible_machine_blocks_a_compute_bake(tmp_path, monkeypatch):
    service, published = converge(monkeypatch, compute_config(environment_id="in-use"))
    with pytest.raises(cwe.CloudEnvBusyError, match="has a machine"):
        cwe.cloudenv_command(service, tmp_path, "create", config_name=cwe.COMPUTE_CONFIG_NAME)
    assert "UpdateConfigDraft" not in service.names()
    published.assert_not_called()
