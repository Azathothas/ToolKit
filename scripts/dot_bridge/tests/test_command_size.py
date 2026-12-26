# SPDX-License-Identifier: 0BSD
"""Linux takes at most 131,071 bytes in one argument. The service answers a longer one with HTTP 500 each time."""

import hashlib
import re
import subprocess
import sys
from pathlib import Path

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import compute_guest as guest

LIMIT = 131_071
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
        done = subprocess.run([sys.executable, *argv[1:3], code, *argv[4:]], capture_output=True, text=True)
        return {"exit_code": done.returncode, "stdout": done.stdout, "stderr": done.stderr}

    def write_file(environment, path, data, **kw):
        assert path.startswith("/tmp/.dot-bridge-kit-")
        lease.written.append(Path(path))
        Path(path).write_bytes(data)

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
def test_a_kit_file_that_changed_on_its_way_is_refused(machine, monkeypatch):
    monkeypatch.setattr(guest, "KIT_ARGUMENT_BYTES", 10)
    write = machine.m.service.write_file
    machine.m.service.write_file = lambda env, path, data, **kw: write(env, path, data[:-4])
    with pytest.raises(guest.BridgeError, match="incomplete guest kit"):
        guest.prepare(machine.m, HANDLE, machine.row, "podnet")
    assert not (machine.workspace / HANDLE).exists()


def test_the_kit_has_room_to_grow_before_it_needs_a_file():
    kit = guest.packed_kit(None, None)
    assert len(kit) < guest.KIT_ARGUMENT_BYTES * 0.8 < LIMIT
