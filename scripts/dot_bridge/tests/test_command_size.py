# SPDX-License-Identifier: 0BSD
"""Linux takes at most 131,071 bytes in one argument. The service answers a longer one with HTTP 500 each time."""

import hashlib
import re
import subprocess
import sys
import zlib
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import compute_guest as guest
from dot_bridge.cloud_env import ARGUMENT_BYTES as LIMIT
from dot_bridge.cloud_env import COMMAND_BYTES, EnvService, check_command
from dot_bridge.errors import AsbRpcError, CommandTooLong
from dot_bridge.guest_kit import stage

posix = pytest.mark.skipif(sys.platform != "linux", reason="The limit is one of Linux.")


@pytest.fixture
def machine(lease, monkeypatch, tmp_path):  # noqa: F811
    """A lease whose commands run here, with a folder of their own as /workspace and /tmp."""
    workspace = tmp_path / "workspace"
    baked = workspace / "compute-guest-in"
    baked.mkdir(parents=True, mode=0o755)
    pins = guest.payload()["pins.env"].decode()
    for name, key in (("setup.sh", "SETUP_SH"), ("kit.pin", "KIT_PIN"), ("podnet", "PODNET")):
        (baked / name).write_bytes(name.encode())
        pins = re.sub(rf"(?m)^PIN_{key}=\S+", f"PIN_{key}=" + hashlib.sha256(name.encode()).hexdigest(), pins)
    for name, key in (("resize2fs", "RESIZE2FS"), ("debugfs", "DEBUGFS"), ("e2fsck", "E2FSCK")):
        (baked / name).write_bytes(name.encode())
        pins = re.sub(rf"(?m)^PIN_{key}=\S+", f"PIN_{key}=" + hashlib.sha256(name.encode()).hexdigest(), pins)
    (baked / "proxy-ca.pem").write_bytes(b"pem")
    (baked / "proxy-ca.sha256").write_text("c" * 64)
    files = {**guest.payload(), "pins.env": pins.encode()}
    monkeypatch.setattr(guest, "payload", lambda: dict(files))
    monkeypatch.setattr(guest.compute_keys, "identity", lambda *a: "ssh-ed25519 " + "A" * 68)
    monkeypatch.setattr(guest, "lease_proxy_ca", lambda manager, worker, row, published: published)
    lease.files, lease.workspace, lease.sent, lease.written = files, workspace, [], []

    def execute(environment, argv, **kw):
        lease.sent.append(argv)
        if "publication changed" in argv[3]:
            return {"exit_code": 0, "stdout": "c" * 64}
        code = argv[3].replace('"/workspace"', repr(str(workspace)))
        args = [
            word.replace("file:/tmp/.dot-bridge-kit-", f"file:{tmp_path}/.dot-bridge-kit-", 1)
            if word.startswith("file:/tmp/.dot-bridge-kit-")
            else word
            for word in argv[4:]
        ]
        done = subprocess.run([sys.executable, *argv[1:3], code, *args], capture_output=True, text=True)
        return {"exit_code": done.returncode, "stdout": done.stdout, "stderr": done.stderr}

    def write_file(environment, path, data, **kw):
        assert path.startswith("/tmp/.dot-bridge-kit-")
        local = tmp_path / Path(path).name
        lease.written.append(local)
        local.write_bytes(data)

    lease.m.service.execute, lease.m.service.write_file = execute, write_file
    return lease


def staged(machine):
    kit = machine.workspace / HANDLE / "kit"
    return {path.name: path.read_bytes() for path in kit.iterdir()}


@posix
def test_a_real_process_takes_the_kit_and_stages_the_same_files(machine):
    assert guest.prepare(machine.m, HANDLE, machine.row, "podnet") == "c" * 64
    assert staged(machine) == machine.files and not machine.written


@posix
def test_a_kit_that_outgrows_one_argument_goes_through_a_file(machine):
    import random

    machine.files["guest_up.py"] = random.Random(1).randbytes(300_000)
    assert guest.prepare(machine.m, HANDLE, machine.row, "podnet") == "c" * 64
    assert staged(machine) == machine.files
    (path,) = machine.written
    assert not path.exists() and max(len(part) for part in machine.sent[-1]) < guest.KIT_ARGUMENT_BYTES


@posix
def test_a_start_after_a_lost_answer_brings_a_file_of_its_own(machine, monkeypatch):
    """The first command took its file and deleted it, and its answer was lost. The next start is a new command."""
    monkeypatch.setattr(guest, "KIT_ARGUMENT_BYTES", 10)
    execute, lost = machine.m.service.execute, [True]

    def answer(environment, argv, **kw):
        reply = execute(environment, argv, **kw)
        if "UnknownKit" in argv[3] and lost.pop():
            raise AsbRpcError("The reply was lost.", status_code=504)
        return reply

    lost.insert(0, False)
    machine.m.service.execute = answer
    with pytest.raises(AsbRpcError):
        guest.prepare(machine.m, HANDLE, machine.row, "podnet")
    assert guest.prepare(machine.m, HANDLE, machine.row, "podnet") == "c" * 64
    assert staged(machine) == machine.files and len(set(machine.written)) == 2


def test_a_command_with_a_lost_answer_is_never_sent_again():
    """So nobody asks a second time for the file that the first command has deleted."""
    from dot_bridge.asb import RPC_METHODS, is_idempotent_method, normalize_rpc_method

    for name in ("EXECUTE_COMMAND", "WRITE_FILE"):
        assert not is_idempotent_method(normalize_rpc_method(RPC_METHODS[name]))


def test_new_files_under_an_old_program_are_never_sent(lease, monkeypatch):  # noqa: F811
    """An installation in place replaces the files while a process runs. One changed byte is enough."""
    monkeypatch.setattr("dot_bridge.distribution.CHECKOUT", {})
    assert guest.read_kit()[0] == guest.payload()
    files = guest.payload()
    monkeypatch.setattr(guest, "payload", lambda: {**files, "verify.py": files["verify.py"] + b"\n"})
    with pytest.raises(guest.BridgeError, match="changed while this program ran") as refused:
        guest.prepare(lease.m, HANDLE, lease.row, "podnet")
    assert refused.value.details["reason"] == "program_replaced"
    lease.m.service.execute.assert_not_called()


@posix
def test_a_kit_file_that_changed_on_its_way_is_refused(machine, monkeypatch):
    monkeypatch.setattr(guest, "KIT_ARGUMENT_BYTES", 10)
    write = machine.m.service.write_file
    machine.m.service.write_file = lambda env, path, data, **kw: write(env, path, data[:-4])
    with pytest.raises(guest.BridgeError, match="incomplete guest kit"):
        guest.prepare(machine.m, HANDLE, machine.row, "podnet")
    assert not (machine.workspace / HANDLE).exists()


class OtherPython:
    """Another version of Python can have another compressor, so its packed bytes and their length differ."""

    def __init__(self, level):
        self.level, self.error = level, zlib.error

    def compress(self, data, level):
        return zlib.compress(data, self.level)


@pytest.mark.parametrize("level", [0, 1, 6])
def test_another_compressor_gives_the_same_kit(monkeypatch, level):
    files = guest.payload()
    usual = guest.packed_kit(None, None, files)
    monkeypatch.setattr(guest, "zlib", OtherPython(level))
    written = []
    service = Mock(write_file=lambda environment, path, data: written.append(data))
    kit = guest.packed_kit(Mock(service=service), {"environment_id": "env"}, files)
    assert kit != usual
    # Without any compression it is too long for an argument, and goes through the file by itself.
    assert kit.startswith("file:") is bool(written) is (level == 0)
    assert len(kit) <= guest.KIT_ARGUMENT_BYTES
    assert stage.received(written[0].decode() if written else kit) == files


def test_the_kit_has_room_to_grow_before_it_needs_a_file():
    kit = guest.packed_kit(None, None, guest.payload())
    assert len(kit) < guest.KIT_ARGUMENT_BYTES * 0.8 < LIMIT


# --- every command -----------------------------------------------------------------------------------------------


class Service:
    def __init__(self):
        self.sent = []

    def unary(self, method, request, *, timeout):
        self.sent.append(request)
        return {"exit_code": 0, "stdout": "", "stderr": ""}


@pytest.mark.parametrize(
    ("argv", "environment", "said"),
    [
        (["sh", "x" * (LIMIT + 1)], None, "Argument 1 of this command has 131,072 bytes"),
        (["sh", "\u00e4" * (LIMIT // 2 + 1)], None, "Argument 1 of this command has 131,072 bytes"),
        (["sh"], {"KEY": "x" * (LIMIT - 3)}, "The variable KEY has 131,072 bytes"),
        (["x" * 100_000] * 19, None, "1,900,171 bytes in 19 arguments"),
        ([""] * 300_000, None, "2,700,000 bytes in 300000 arguments"),  # Only ends and addresses.
    ],
)
def test_a_command_that_linux_cannot_start_is_never_sent(argv, environment, said):
    asb = Service()
    with pytest.raises(CommandTooLong, match=said) as refused:
        EnvService(asb).execute("env", argv, environment=environment)
    assert not asb.sent and refused.value.code == "command_too_long" and "Nothing was sent" in str(refused.value)


def test_the_longest_possible_command_is_sent():
    asb = Service()
    EnvService(asb).execute("env", ["sh", "x" * LIMIT], environment={"KEY": "x" * (LIMIT - 4)})
    EnvService(asb).execute("env", ["x" * 100_000] * 17)
    assert len(asb.sent) == 2


@posix
@pytest.mark.parametrize("size", [LIMIT, LIMIT + 1])
def test_linux_itself_has_the_limit_of_the_guard(size):
    argv = ["/bin/sh", "-c", "printf %s ${#1}", "_", "x" * size]
    if size > LIMIT:
        with pytest.raises(OSError, match="too long"):
            subprocess.run(argv)
        with pytest.raises(CommandTooLong):
            check_command(argv)
    else:
        assert subprocess.run(argv, capture_output=True, text=True).stdout == str(size)
        check_command(argv)


@posix
def test_linux_starts_everything_that_the_guard_lets_through():
    argv = ["/bin/sh", "-c", "printf %s $#", "_", *["x" * 100_000] * 17]
    check_command(argv)
    assert sum(map(len, argv)) > COMMAND_BYTES - 101_000
    assert subprocess.run(argv, capture_output=True, text=True).stdout == "17"


def test_the_shell_of_a_guest_gets_a_command_as_one_argument(lease, monkeypatch):  # noqa: F811
    """Each argument is short enough for the container, and all of them together are too long for the login."""
    monkeypatch.setattr(guest, "local", lambda *a: None)
    lease.row["compute"]["uml_identity"] = {"host_key": "ssh-ed25519 " + "A" * 68}
    monkeypatch.setattr(guest.compute_keys, "fingerprint", lambda key: key)
    with pytest.raises(CommandTooLong):
        guest.direct(lease.m, lease.row, ["python3", "-c", "x" * 70_000, "y" * 70_000])
    lease.m.service.execute.assert_not_called()


def programs():
    """Every text that this package has as a program for a machine: long constants and the files of the kit."""
    import importlib
    import pkgutil

    import dot_bridge

    root = Path(dot_bridge.__file__).parent
    for module in pkgutil.iter_modules([str(root)]):
        if module.name in ("__main__", "docs", "recipes", "reference"):
            continue  # The last three hold documents.
        try:
            names = vars(importlib.import_module("dot_bridge." + module.name))
        except ImportError:
            continue  # A door needs its own packages.
        yield from ((f"{module.name}.{name}", text) for name, text in names.items() if isinstance(text, str))
    for path in [*(root / "guest_kit").iterdir(), root / "tailnet_dial.py", root / "share_door.py"]:
        if path.is_file():
            yield path.name, path.read_text(encoding="utf8")


def test_windows_can_import_the_linux_keeper(monkeypatch):
    import ctypes
    import importlib.util
    import os

    # The command inventory imports every module, including the Linux-only keeper.
    spec = importlib.util.find_spec("dot_bridge.ssh_keeper")
    keeper = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as windows:
        windows.setattr(os, "name", "nt")
        windows.setattr(sys, "platform", "win32")
        windows.delattr(os, "register_at_fork", raising=False)
        windows.setattr(ctypes, "CDLL", Mock(side_effect=TypeError("LoadLibrary requires a library name")))
        spec.loader.exec_module(keeper)
        assert not keeper.supported()
        ctypes.CDLL.assert_not_called()


def test_no_program_comes_near_the_limit():
    sizes = {name: len(text.encode()) for name, text in programs()}
    assert {"stage.py", "portal.py", "compute_unsaved.LOOK", "found_container.LOOK"} <= sizes.keys()
    assert {name: size for name, size in sizes.items() if size > LIMIT // 2} == {}


def test_a_repair_of_every_program_fits(lease, monkeypatch):  # noqa: F811
    """The largest request that compute repair makes: each program of ours, and the sources of the relay."""
    from dot_bridge import cloud_worker_env as cloud
    from dot_bridge import compute_host as host

    script = cloud.build_spec().install_script
    monkeypatch.setattr("dot_bridge.compute_lifecycle.machine_spec", lambda manager, row: {"install_script": script})
    lease.row["compute"]["publication"]["recipe"] = hashlib.sha256(script.encode()).hexdigest()
    files = host.installer(lease.m, lease.row)
    program = dict(target=None, link=None, digest="a" * 64, mode=493)
    writes = [
        {**program, "path": "/x/" + name, "text": files.get(source)} for name, (source, _) in host.PROGRAMS.items()
    ]
    lease.m.service.execute.return_value = {"exit_code": 0, "stdout": "{}"}
    host.restore(lease.m, lease.row, writes, files)
    calls = [call.args[1] for call in lease.m.service.execute.call_args_list]
    assert len(calls) == 1
    for argv in calls:
        check_command(argv)
        assert max(len(part.encode()) for part in argv) < LIMIT // 2


@posix
def test_prepare_records_the_whole_staged_kit_for_a_later_downgrade(machine):
    assert guest.prepare(machine.m, HANDLE, machine.row, "podnet") == "c" * 64
    digests = {name: hashlib.sha256(body).hexdigest() for name, body in staged(machine).items()}
    assert machine.m.record(HANDLE)["compute"]["guest_kit"] == guest.kit_digest(digests)


@posix
def test_an_interrupted_stage_leaves_the_kit_unconfirmed(machine):
    machine.row["compute"]["guest_kit"] = guest.PREVIOUS_KITS[0]
    machine.m._store(HANDLE, machine.row)
    execute = machine.m.service.execute

    def lose_answer(environment, argv, **kw):
        result = execute(environment, argv, **kw)
        if "UnknownKit" in argv[3]:
            raise TimeoutError()
        return result

    machine.m.service.execute = lose_answer
    with pytest.raises(TimeoutError):
        guest.prepare(machine.m, HANDLE, machine.row, "podnet")
    assert machine.m.record(HANDLE)["compute"]["guest_kit"] == "unconfirmed"


@posix
def test_prepare_records_the_running_kit_when_the_sender_has_a_newer_one(machine, monkeypatch):
    from test_guest_ownership import guest_that_runs

    guest.prepare(machine.m, HANDLE, machine.row, "podnet")
    retained = machine.m.record(HANDLE)["compute"]["guest_kit"]
    machine.files["guest_up.py"] += b"\n"
    monkeypatch.setattr(guest, "known_kits", lambda member: [guest.KIT_DIGEST, retained])
    with guest_that_runs(machine.workspace / HANDLE):
        guest.prepare(machine.m, HANDLE, machine.row, "podnet")
    assert machine.m.record(HANDLE)["compute"]["guest_kit"] == retained
    assert staged(machine)["guest_up.py"] != machine.files["guest_up.py"]


@posix
def test_large_kit_uploads_stay_inside_the_fake_machine(machine, monkeypatch, tmp_path):
    write = Path.write_bytes

    def inside(path, data):
        assert path.is_relative_to(tmp_path)
        return write(path, data)

    monkeypatch.setattr(Path, "write_bytes", inside)
    monkeypatch.setattr(guest, "KIT_ARGUMENT_BYTES", 10)
    guest.prepare(machine.m, HANDLE, machine.row, "podnet")
    assert len(machine.written) == 1 and not machine.written[0].exists()


def test_windows_ssh_counts_quoted_utf16_units_and_terminator(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import ssh_family

    monkeypatch.setattr(ssh_family, "os", SimpleNamespace(name="nt"))
    argv = ["ssh", "a b", '"', "\U00010000" * 16378]
    assert len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2 >= 32767
    with pytest.raises(CommandTooLong):
        ssh_family._command(argv, {})


def test_pc_programs_fit_a_quoted_windows_ssh_launch():
    import shlex
    from dot_bridge import compute_checkpoint, compute_clone_link, compute_copy, compute_job, compute_save

    save, data = compute_checkpoint.through_ssh(["python3", "-IB", "-c", compute_save.collector()], True)
    assert data
    for command in (
        save,
        ["python3", "-IB", "-c", Path(compute_clone_link.__file__).read_text(encoding="utf8")],
        ["python3", "-IB", "-c", compute_copy.BOOT],
        compute_job.remote_argv("follow", {"name": "example"}),
    ):
        line = subprocess.list2cmdline(["ssh", "x" * 4096, shlex.join(command)])
        assert len(line.encode("utf-16-le")) // 2 < 32767


@pytest.mark.parametrize("verb", ["repos", "pack", "survey", "inventory"])
def test_replace_programs_fit_the_service_and_guest_shell(verb, monkeypatch):
    import shlex
    from dot_bridge import compute_replace_work as work

    monkeypatch.setattr(
        work, "recorded_disk", lambda *args: ({"compute": {"guest_options": {}}}, {"workspace": "disk"})
    )

    def service(manager, row, argv, timeout):
        check_command(argv)
        check_command([shlex.join(argv)])
        return {"exit_code": 0, "stdout": "{}"}

    monkeypatch.setattr(work.compute_fleet_look, "on_machine", service)
    assert work.remote(None, {"id": "a" * 24, "handle": "old"}, "old", verb) == {}
