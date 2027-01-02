import base64
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dot_bridge import compute_checkpoint as checkpoint
from dot_bridge import compute_guest as guest
from dot_bridge import compute_guest_bake as bake
from dot_bridge import compute_guest_tailnet as node
from dot_bridge import compute_session as session
from dot_bridge.errors import BridgeError
from dot_bridge.guest_kit import endpoint, release_cache

HANDLE = "env-" + "a" * 32
NAME = "4v25g54d-draft-20261219000000000"


def test_guest_alias_keeps_private_identity_in_lease_directory(tmp_path):
    records = {HANDLE: {"compute": {"uml_identity": {"name": NAME}}}}
    manager = Mock()
    manager.records.return_value = records
    assert session.resolve_handle(manager, NAME + ".dbr") == HANDLE
    config = session.ssh_names(tmp_path, records)
    assert f"Host {NAME}.dbr" in config and f"/{HANDLE}.dbr/client" in config
    with pytest.raises(BridgeError):
        session.guest_aliases({**records, "env-" + "b" * 32: records[HANDLE]})


def test_publish_never_stages_private_inputs_on_shared_configuration(tmp_path):
    args = SimpleNamespace(
        guest_inbox=tmp_path, configuration_action="update", config_name="dot-bridge cloud worker", no_wait=False
    )
    with pytest.raises(BridgeError), bake.requested(args):
        pytest.fail("entered a shared configuration bake")


def test_numbered_compute_configuration_takes_the_guest_bake(tmp_path, monkeypatch):
    monkeypatch.setattr(bake, "inputs", lambda _: {"proxy-ca.pem": b"fixture"})
    for name in ("dot-bridge compute", "dot-bridge compute 2", "dot-bridge compute 9999"):
        args = SimpleNamespace(guest_inbox=tmp_path, configuration_action="update", config_name=name, no_wait=False)
        with bake.requested(args):
            assert bake.desired_digest()
    for name in ("dot-bridge compute 0", "dot-bridge compute x", "dot-bridge cloud worker"):
        args = SimpleNamespace(guest_inbox=tmp_path, configuration_action="update", config_name=name, no_wait=False)
        with pytest.raises(BridgeError), bake.requested(args):
            pytest.fail("entered a bake for " + name)


def test_corrupt_kit_refused_before_any_bake(tmp_path):
    (tmp_path / "setup.sh").write_bytes(b"changed")
    with pytest.raises(BridgeError, match="digest mismatch"):
        bake.inputs(tmp_path)


def test_release_cache_only_accepts_pinned_public_sources():
    digest = "a" * 64
    base = "https://github.com/PodUtils/podos/releases/download/rel"
    assert release_cache.releases(f"url={base}\nfile=linux {digest} a") == {base + "/a": digest}
    with pytest.raises(ValueError):
        release_cache.releases(f"url={base}\nfile=linux {digest} https://elsewhere.example/a")


def test_router_requires_complete_loopback_only_tcp_tables(tmp_path):
    head = " sl local_address rem_address st tx rx tr tm uid inode\n"
    row = "0: 0100007F:07E6 00000000:0000 0A 0 0 0 0 0 42\n"
    (tmp_path / "tcp").write_text(head + row)
    with pytest.raises(FileNotFoundError):
        endpoint.listeners(tmp_path)
    (tmp_path / "tcp6").write_text(head)
    assert endpoint.listeners(tmp_path) == {"socket:[42]"}
    (tmp_path / "tcp").write_text(head + row.replace("0100007F", "00000000"))
    with pytest.raises(ValueError, match="outside loopback"):
        endpoint.listeners(tmp_path)


@pytest.mark.parametrize("persistent", [False, True])
def test_enroll_sends_only_a_one_use_key_to_the_guest_stdin(monkeypatch, persistent):
    service = Mock()
    service.config = SimpleNamespace(
        tag="tag:compute",
        tailbridge_url="https://fixture.invalid/install",
        tailbridge_sha256="d" * 64,
        control_relay=None,
        derp_ws_stock=False,
        fallback=None,
        key_expiry_s=300,
    )
    api = service.require_api.return_value
    api.tagged_devices.return_value = []

    def scoped_mint(tag, **options):
        assert tag == "tag:compute"
        if options.get("enrollment_id") and not persistent:
            raise PermissionError("attribute scope unavailable")
        return "test-key-id", "fixture-single-use"

    api.mint_key.side_effect = scoped_mint
    service._confirm_owned.return_value = True
    monkeypatch.setattr(node, "workers", lambda manager, member: service)
    monkeypatch.setattr(node, "local", lambda *a, **kw: None)
    calls = []

    def ssh(manager, worker, row, route, argv, **kw):
        calls.append((argv, kw["input"]))
        if "NATIVE=stock:" in str(argv):
            return SimpleNamespace(returncode=0, stdout=b"NATIVE=stock:1,ids:1")
        if node.HANDOFF in argv:
            return SimpleNamespace(returncode=0, stdout=(argv[5] + " " + argv[4]).encode())
        if argv[0] == "python3":
            return SimpleNamespace(returncode=0, stdout=json.dumps({"environment.sh": "e" * 64}).encode())
        data = json.dumps({"BackendState": "Running", "Self": {"ID": "node-fixture", "Tags": ["tag:compute"]}})
        return SimpleNamespace(returncode=0, stdout=data.encode())

    monkeypatch.setattr(session, "ssh", ssh)
    manager = Mock()
    row = {"compute": {"uml_identity": {"name": NAME}, "guest_options": {"persistent": persistent}}}
    assert node.enroll(manager, HANDLE, row, "portal") == "joined"
    marker = api.mint_key.call_args.kwargs.get("enrollment_id")
    assert bool(marker) == persistent
    assert marker == row["compute"]["guest_node"].get("enrollment_id")
    assert api.mint_key.call_args.kwargs["persistent"] is persistent
    assert len([1 for argv, stdin in calls if stdin == b"fixture-single-use"]) == 1
    assert all("fixture-single-use" not in str(argv) for argv, stdin in calls)
    assert "fixture-single-use" not in json.dumps(row)
    api.revoke_key.assert_called_once_with("test-key-id")
    record = row["compute"]["guest_node"]
    assert record["node_sha"] == node.tw.sha("node-fixture")
    service._delete_node.return_value = {"verified_gone": False}
    with pytest.raises(BridgeError):
        node.retire(manager, HANDLE, row)
    assert not record.get("verified_gone")
    service._delete_node.return_value = {"verified_gone": True}
    service.api.device_status.return_value = 200
    with pytest.raises(BridgeError):
        node.retire(manager, HANDLE, row)
    service.api.device_status.return_value = 404
    node.retire(manager, HANDLE, row)
    assert record["verified_gone"]


def test_checkpoint_reads_the_uml_guest_even_if_container_has_a_same_named_file(monkeypatch):
    manager = Mock()
    row = {"compute": {"guest_options": {}}}
    monkeypatch.setattr(checkpoint, "proof", lambda *a, **kw: None)
    probe = Mock(return_value={"exit_code": 0, "stdout": base64.b64encode(b"guest").decode()})
    monkeypatch.setattr(guest, "direct", probe)
    assert checkpoint.read_part(manager, HANDLE, row, "/home/user/part", 5) == b"guest"
    assert probe.call_args.args[2][-4:] == ["/home/user/part", "0", "5", "5"]
    manager.service.read_file.assert_not_called()


def test_kit_payload_contains_only_public_implementation():
    contents = guest.payload()
    assert {"setup.sh", "kit.pin", "authorized_keys", "proxy-ca.pem"}.isdisjoint(contents)
    assert {"guest-up", "endpoint.py", "pins.env", "release_cache.py", "tls_drill.sh"} <= contents.keys()


def test_public_cli_defaults_to_uml_and_preserves_the_plain_option():
    from dot_bridge.cli import _build_parser

    parser = _build_parser()
    args = parser.parse_args(["compute", "up"])
    assert not args.plain and args.net is None and args.ram_percent is None
    assert parser.parse_args(["compute", "up", "--plain"]).plain
    args = parser.parse_args(
        ["compute", "up", "--net", "podnet", "--ram-percent", "90", "--size", "2v8g20d", "--persistent-tailnet"]
    )
    assert (args.net, args.ram_percent, args.size, args.persistent_tailnet) == ("podnet", 90, "2v8g20d", True)


def test_canonical_name_resolves_for_reap_without_touching_another_lease(monkeypatch):
    from dot_bridge import compute_lifecycle

    manager = Mock()
    manager.records.return_value = {HANDLE: {"compute": {"uml_identity": {"name": NAME}}}}
    manager.record.return_value = None
    from pathlib import Path

    manager.home = Path.cwd()
    report, code = compute_lifecycle.command(manager, "reap", NAME + ".dbr", dry_run=True)
    assert code == 0 and report["handle"] == HANDLE
    manager.record.assert_called_with(HANDLE)


@pytest.mark.parametrize("configured", [False, True])
def test_optional_enrollment_only_skips_absent_credentials(monkeypatch, configured):
    from dot_bridge.compute_admission import observe

    workers = Mock()
    reason = "oauth_file_invalid" if configured else "oauth_file_not_configured"
    workers.require_api.side_effect = node.tw.TailnetCredentialError(reason, "fixture")
    monkeypatch.setattr(node, "workers", lambda _, member: workers)
    verdict = observe(lambda: node.enroll(Mock(), HANDLE, {"compute": {"guest_options": {}}}, "portal"))
    assert verdict["ok"] is False
    assert (verdict["reason"] == "skipped_unconfigured") is (not configured)


@pytest.mark.parametrize("network,route", [("warp", None), ("podnet", "warp")])
def test_via_warp_restart_records_engine_and_way(monkeypatch, network, route):
    from contextlib import nullcontext
    from dot_bridge import compute_admission, compute_draft, compute_lifecycle

    manager = Mock()
    member = {"guest_options": {}, "guest_net": "passt", "guest_kit": guest.KIT_DIGEST}
    manager.record.return_value = {"state": "running", "compute": member}
    for module, name in [
        (guest.compute_record, "before_the_timer"),
        (compute_lifecycle, "warn_during_command"),
        (compute_admission, "authority_check"),
    ]:
        monkeypatch.setattr(module, name, lambda *a, **kw: nullcontext())
    for module, name in [
        (guest, "require_compute_config"),
        (session, "require_same_disk"),
        (compute_draft, "access"),
        (compute_admission, "record_failure"),
        (compute_admission, "prefix"),
    ]:
        monkeypatch.setattr(module, name, lambda *a: [])
    monkeypatch.setattr(session, "resolve_handle", lambda *a: HANDLE)
    monkeypatch.setattr(compute_draft, "compute_receipt", lambda row: member)
    monkeypatch.setattr(guest.compute_keys, "fingerprint", lambda key: "pin")
    monkeypatch.setattr(
        guest,
        "control",
        lambda *a: dict(name=NAME, machine_id="a" * 32, host_key="test", network=network, route=route, engine="router"),
    )
    guest.command(
        manager, SimpleNamespace(handle=HANDLE, guest_action="restart", net=None, size=None, ram_percent=None)
    )
    from dot_bridge.compute_replace_candidates import guest_options

    # The network of the guest stays podnet. The way it takes is `guest_route`.
    assert (member["guest_net"], member["guest_engine"]) == ("podnet", "router")
    assert member["guest_route"]["way"] == "warp" and guest_options(member)["via"] == "warp"


def test_via_choice(tmp_path, monkeypatch):
    key = "DOT_BRIDGE_GUEST_PODNET_VIA"
    monkeypatch.delenv(key, raising=False)
    args = SimpleNamespace()
    assert guest.route_settings(tmp_path, args)["via"] == "out"
    (tmp_path / "config.toml").write_text('[dot_bridge.compute]\nguest_via="warp"\n')
    assert guest.route_settings(tmp_path, args)["via"] == "warp"
    monkeypatch.setenv(key, "OUT")
    assert guest.route_settings(tmp_path, args)["via"] == "out"
    args.via = "warp"
    cfg = guest.route_settings(tmp_path, args)
    assert guest.route_option(cfg) == ["--via", "warp"]
    assert guest.route_option({}) == []


def test_via_fallback_profile_and_kit(tmp_path):
    (tmp_path / "config.toml").write_text("[dot_bridge.compute]\nguest_fallback=false\n")
    args = SimpleNamespace(via="warp")
    assert guest.route_option(guest.route_settings(tmp_path, args)) == ["--via", "warp", "--no-fallback"]
    assert "cf6820c8e42a7604966406d74b76449d4708e1c7025e73bdff425cce0da30314" in guest.known_kits({})  # PinnedSha256


def test_via_change_once_until_restored():
    from dot_bridge.event_sources import lease_changes

    m = {"guest_options": {"via": "warp"}}
    guest.record_network(m, {"network": "warp"})
    assert not lease_changes(HANDLE, {}, m, 1)
    old = m.copy()
    guest.record_network(
        m, {"network": "podnet", "route": "out", "fallback": [{"route": "warp", "detail": "egress failed"}]}
    )
    [(kind, _, detail)] = lease_changes(HANDLE, old, m, 2)
    assert kind == "machine.route_fallback" and "readable" in detail and "egress failed" in detail
    old = m.copy()
    guest.record_network(m, {"network": "podnet", "route": "out"})
    assert not lease_changes(HANDLE, old, m, 3)
    assert old["guest_route"] == m["guest_route"]
    guest.record_network(m, {"network": "warp"})
    assert lease_changes(HANDLE, old, m, 4)[0][0] == "machine.route_restored"


def test_via_router_status_and_journal(tmp_path):
    from dot_bridge import compute_tls, events

    data = {"network": "warp", "route_status": {"fallback_in_use": True}}
    assert compute_tls.way_in_use(data) == "out"
    data["route_status"]["fallback_in_use"] = False
    assert compute_tls.way_in_use(data) == "warp"
    assert compute_tls.way_in_use({"fallback": [{"route": "warp"}, {"route": "out"}]}) == "passt"
    events._append(tmp_path, "machine.route_fallback", HANDLE, "WARP failed")
    assert events.read(tmp_path, 0, fitness="route")[0]["detail"] == "WARP failed"


def test_timer_refreshes_a_routers_optional_default_route(monkeypatch):
    import json
    from dot_bridge import compute_tls

    manager = Mock()
    member = {"guest_options": {"via": "warp"}}
    row = {"compute": member, "environment_id": "test"}
    router = {"exe_sha256": "a" * 64, "start_ticks": 42}
    network = {"name": "warp", "fallback": "out", "fallback_in_use": False}
    receipt = dict(network="podnet", route="warp", birth="42", podnet_sha256=router["exe_sha256"])
    guest.record_network(member, dict(receipt, route_status={"networks": [network]}))
    member["tls"] = {"state": "whole", "at": 1}
    network["fallback_in_use"] = True
    manager.service.execute.return_value = {"exit_code": 0, "stdout": json.dumps({"networks": [network]})}
    guest.refresh_route(manager, HANDLE, row)
    assert compute_tls.report(member)["way"] == "out" and "tls" not in member
    since = member["guest_route"]["since"]
    guest.refresh_route(manager, HANDLE, row)
    assert member["guest_route"]["since"] == since
    network["fallback_in_use"] = False
    manager.service.execute.return_value = {"exit_code": 0, "stdout": json.dumps({"networks": [network]})}
    guest.refresh_route(manager, HANDLE, row)
    assert not compute_tls.report(member)["fallback"]
    manager.service.execute.side_effect = TimeoutError()
    guest.refresh_route(manager, HANDLE, row)
    assert member["guest_route"]["way"] == "warp"
    guest.record_network(member, dict(receipt, route_status={"networks": [{"name": "warp"}]}))
    manager.service.execute.reset_mock()
    guest.refresh_route(manager, HANDLE, row)
    manager.service.execute.assert_not_called()


def test_checkpoint_start_records_the_selected_fallback(monkeypatch):
    from dot_bridge import compute_draft, compute_tls
    from dot_bridge.errors import BridgeError

    member = {"guest_options": {"via": "warp"}, "admitted_at": 1, "uml_identity": {"name": "test"}}
    compute_tls.record(member, "warp")
    member["tls"] = {"state": "whole", "at": 1}
    row = {"compute": member}
    manager = Mock()
    receipt = {"network": "podnet", "route": "out", "fallback": [{"route": "warp", "detail": "egress unavailable"}]}
    monkeypatch.setattr(guest, "seen", Mock(side_effect=[BridgeError("supervisor stopped"), receipt]))
    monkeypatch.setattr(compute_draft, "guest_unreachable", lambda exc: True)
    session.guest_with_files(manager, HANDLE, row)
    assert compute_tls.report(member)["way"] == "out" and "tls" not in member
    manager._store.assert_called_once_with(HANDLE, row)


def test_the_command_line_wins_over_the_saved_way_for_passt(tmp_path, monkeypatch):
    monkeypatch.delenv("DOT_BRIDGE_GUEST_PODNET_VIA", raising=False)
    (tmp_path / "config.toml").write_text('[dot_bridge.compute]\nguest_via="warp"\n')
    assert guest.route_settings(tmp_path, SimpleNamespace(net="passt", via=None))["via"] == "out"
    monkeypatch.setenv("DOT_BRIDGE_GUEST_PODNET_VIA", "warp")
    assert guest.route_settings(tmp_path, SimpleNamespace(net="passt"))["via"] == "out"
    with pytest.raises(BridgeError, match="WARP needs podnet"):
        guest.route_settings(tmp_path, SimpleNamespace(net="passt", via="warp"))


@pytest.mark.parametrize("fault", ["damaged", "busy"])
def test_an_unreadable_config_never_opens_the_readable_way(tmp_path, monkeypatch, fault):
    """It can hold guest_via and guest_fallback. The guest would run without them, and nobody would hear of it."""
    from dot_bridge import fileio

    path = tmp_path / "config.toml"
    path.write_text('[dot_bridge.compute]\nguest_via="warp"\nguest_fallback=false\n' + "[" * (fault == "damaged"))
    if fault == "busy":
        monkeypatch.setattr(fileio, "read_shared", Mock(side_effect=PermissionError(13, "busy")))
    for given in ({}, {"via": "warp"}, {"no_fallback": True}):
        with pytest.raises(BridgeError) as refused:
            guest.route_settings(tmp_path, SimpleNamespace(**given))
        assert str(path) in str(refused.value) and refused.value.code == "invalid_input"
    for given in ({"via": "warp", "no_fallback": True}, {"via": "warp", "guest_fallback": False}):
        found = guest.route_settings(tmp_path, SimpleNamespace(**given))
        assert found == {"via": "warp", "fallback": False}  # Nothing is left to read, for example for a replacement.


@pytest.mark.skipif(sys.platform == "win32", reason="This program runs on the machine, which is Linux.")
def test_the_router_of_beta_34_names_the_way_of_the_guest(tmp_path):
    """The ready file says it since beta.34, and our program in the container reads that file already."""
    import json
    import subprocess
    from dot_bridge import compute_tls

    told = dict(asked="warp", now="out", fallback_in_use=True, refused=False, since=1700, reason="the start failed")
    networks = [{"name": "out"}, {"name": "warp", "fallback": "out", "fallback_in_use": False}]
    ready = dict(exe_sha256="a" * 64, start_ticks=42, networks=networks)
    root = tmp_path.resolve()
    (root / "vm/run").mkdir(parents=True)
    file = root / "vm/run/podnet-ready.json"

    def read():
        program = guest.READ_ROUTER + "print(json.dumps(router_status(Path(sys.argv[1]),'a'*64,'42')))"
        done = subprocess.run([sys.executable, "-I", "-c", program, str(root)], capture_output=True, check=True)
        return json.loads(done.stdout)

    file.write_text(json.dumps(ready))
    older = read()
    assert "way" not in older and compute_tls.way_in_use({"route": "warp", "route_status": older}) == "warp"
    file.write_text(json.dumps(dict(ready, guests=[{"name": "vm", "way": dict(told, tls_opened=None)}])))
    status = read()
    assert status["way"] == told
    member = {"guest_options": {"via": "warp"}}
    data = dict(network="podnet", route="warp", birth="42", podnet_sha256="a" * 64, route_status=status)
    guest.record_network(member, data)
    assert member["guest_route"] == {"way": "out", "since": 1700, "cause": "the start failed"}
    assert "the start failed" in compute_tls.warning(member, "box")
    status["way"].update(now=None, refused=True)  # Without any way the check of the guest decides, as before.
    assert compute_tls.told_by_router(status, "out") == {}
