"""Follow the recovery instructions using local lease, capacity and SSH stand-ins."""

import json
import re
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_routes import admitted_row, args_for

from dot_bridge import cli, compute_admission, compute_copy, compute_grow, compute_guest, compute_job, compute_session
from dot_bridge.errors import BridgeError
from dot_bridge.guest_kit import guest_up, sizing
from dot_bridge.owned_compute import _display_command


@pytest.mark.parametrize(
    "options, hint, change",
    [
        ({"kind": "unknown"}, "draft", {"kind": "draft"}),
        ({"ram_percent": 99}, "80", {"ram_percent": 80}),
        ({"size": "large"}, "4v24g53d", {"size": "4v24g53d"}),
        ({"size": "5v24g53d"}, "omit --size", {}),
        ({"size": "4v33g53d"}, "omit --size", {}),
        ({"size": "4v24g61d"}, "omit --size", {}),
    ],
)
def test_guest_allocation(options, hint, change):
    limits, affinity = (4, 32 * 2**30, 60 * 10**9), range(4)
    with pytest.raises(ValueError, match=hint):
        sizing.plan(limits, affinity, **options)
    assert sizing.plan(limits, affinity, **change)["cpus"] == 4


def test_empty_workspace():
    def allocate(gb):
        return sizing.plan((1, 2**30, gb * sizing.GB), [0])

    with pytest.raises(ValueError, match="free space"):
        allocate(0)
    assert allocate(2)["disk_bytes"] >= sizing.GB


@pytest.mark.parametrize("key, old, wrong", [("net", "podnet", "passt"), ("ram_percent", 80, 90)])
def test_existing_disk_options(key, old, wrong):
    with pytest.raises(ValueError, match="omit"):
        guest_up.check_settings({key: old}, SimpleNamespace(**{key: wrong}))
    guest_up.check_settings({key: old}, SimpleNamespace())


@pytest.mark.parametrize("first", ["podnet", "passt"])
def test_network_fallback(tmp_path, monkeypatch, first):
    root = tmp_path / HANDLE
    root.mkdir()
    (root / "settings.json").write_text(json.dumps({"net": first}))
    (root / "allocation.json").write_text("{}")

    def call(root, action):
        if action in ("check", "status"):
            raise ConnectionRefusedError
        if action == "podnet":
            raise guest_up.PodnetUnavailable("egress")
        if action == "passt":
            raise RuntimeError("router exited")

    monkeypatch.setattr(guest_up, "call", call)
    monkeypatch.setattr(guest_up, "reap_namespaces", lambda *_: None)
    monkeypatch.setattr(guest_up, "spawn", lambda *_: None)
    monkeypatch.setattr(guest_up.verify, "verify_kit", lambda *_, **kw: None)
    with pytest.raises(RuntimeError, match="router exited") as refusal:
        guest_up.lifecycle(root, SimpleNamespace(action="up"))
    command = re.search(r"dot_bridge (compute guest status env-[a-f0-9]{32})", str(refusal.value))[1].split()
    args = cli._build_parser().parse_args(command)
    assert args.handle == root.name
    assert guest_up.lifecycle(root, SimpleNamespace(action=args.guest_action)) == {"state": "stopped"}


@pytest.mark.parametrize(
    "check, bad, hint, good, result",
    [
        (compute_job.seconds_of, "soon", "30m", "30m", 1800),
        (compute_grow.wanted, "10MiB", "80", "80", 80 * 10**9),
        (compute_admission.seconds, "0h", "positive TTL", "2h", 7200),
        (compute_session.lease_name, "UPPER", "dev", "dev", "dev"),
    ],
)
def test_corrected_argument(check, bad, hint, good, result):
    with pytest.raises(BridgeError, match=hint):
        check(bad)
    assert check(good) == result


@pytest.mark.parametrize(
    "bad, hint, good",
    [
        ("ssh:///file", "Use ssh://", "ssh://node/file"),
        ("ssh://-node/file", "start with a hyphen", "ssh://node/file"),
        ("ssh://node:0/file", "1 and 65535", "ssh://node:22/file"),
    ],
)
def test_corrected_copy_endpoint(bad, hint, good):
    with pytest.raises(BridgeError, match=hint):
        compute_copy.endpoint(bad)
    target = compute_copy.endpoint(good)
    assert (target.kind, target.host, target.path) == ("ssh", "node", "/file")


@pytest.mark.parametrize("bad, hint", [(None, "readable local script"), (b"\0", "without NUL bytes")])
def test_corrected_setup(tmp_path, bad, hint):
    script = tmp_path / "setup"
    if bad is not None:
        script.write_bytes(bad)
    with pytest.raises(BridgeError, match=hint):
        compute_job.setup_script(script)
    script.write_bytes(b"pwd\n")
    assert compute_job.setup_script(script) == b"pwd\n"


@pytest.mark.parametrize("flag, example", [("-D", "1080"), ("-L", "8080:localhost:80")])
def test_forwarding(flag, example):
    parser = cli._build_parser()
    argv = ["compute", "ssh", HANDLE, flag]
    with pytest.raises(BridgeError, match=example):
        compute_session.forwarding(parser.parse_args([*argv, "bad spec"]))
    assert compute_session.forwarding(parser.parse_args([*argv, example])) == [flag, example]


def test_plain_container(lease, monkeypatch):  # noqa: F811
    lease.row["compute"]["publication"]["name"] = "dot-bridge compute"
    admitted_row(lease)
    with pytest.raises(BridgeError) as refusal:
        compute_guest.command(lease.m, SimpleNamespace(handle=HANDLE, guest_action="status"))
    match = re.search(r"dot_bridge (compute ssh env-[a-f0-9]{32})", str(refusal.value))
    assert match, str(refusal.value)
    words = match[1].split()
    args = cli._build_parser().parse_args([*words, "--json"])
    monkeypatch.setattr(compute_admission, "prove", lambda *a: lease.row["compute"]["grant"])
    report, code = compute_admission.connect(lease.m, args)
    assert code == 0 and report["ssh_argv"]


@pytest.mark.parametrize("verb, host", [("ssh", "BAD!"), ("ssh", "missing"), ("attach", "env-" + "b" * 32)])
def test_terminal_inventory_step(lease, monkeypatch, capsys, verb, host):  # noqa: F811
    from dot_bridge import owned_compute

    args = args_for(action=verb)
    args.handle = host
    report, code = compute_admission.connect(lease.m, args)
    assert code == 1
    if host == "BAD!":
        assert "compute list" in report["detail"]
    next_step = report["next_argv"]
    assert next_step[-1] == "list"
    assert cli.main(["--codex-home", str(lease.m.home), "compute", verb, host]) == 1
    assert _display_command(next_step)["action"] in capsys.readouterr().err
    # Exercise the suggested command, using local inventory with the fixture's service clients.
    inventory = owned_compute.inventory
    monkeypatch.setattr(
        owned_compute, "inventory", lambda home, *_, **kw: inventory(home, lease.backend, lease.m.asb, offline=True)
    )
    monkeypatch.setattr(owned_compute, "compute_root", lambda *_: lease.m.home / lease.row["account"])
    assert cli.main(next_step[1:]) == 0
    assert HANDLE in capsys.readouterr().out


def test_foreign_lease_refusal(lease):  # noqa: F811
    admitted_row(lease, schema="other")
    report, code = compute_admission.connect(lease.m, args_for())
    assert code == 1 and "build that created it" in report["detail"]
    assert report["next_argv"] is None


def test_stopped_guest_refusal(lease, monkeypatch):  # noqa: F811
    lease.row["compute"]["publication"]["name"] = "dot-bridge compute"
    admitted_row(lease, admission="incomplete", guest_stopped=True, guest_options={"net": "passt"})
    report, code = compute_admission.connect(lease.m, args_for())
    assert code == 1
    args = cli._build_parser().parse_args(report["next_argv"][1:])
    assert (args.compute_action, args.guest_action, args.handle) == ("guest", "up", HANDLE)
    monkeypatch.setattr(compute_guest, "prepare", lambda *_: "c" * 64)
    monkeypatch.setattr(compute_guest, "reserve_allocation", lambda *_: None)
    monkeypatch.setattr(compute_guest, "control", lambda *args: {"state": "running"})
    from dot_bridge import compute_draft

    monkeypatch.setattr(compute_draft, "access", lambda *_: None)
    started, code = compute_guest.command(lease.m, args)
    assert code == 0 and started["next_argv"][-3:] == ["up", "--resume", HANDLE]
