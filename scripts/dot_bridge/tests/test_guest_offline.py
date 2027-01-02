# SPDX-License-Identifier: 0BSD
"""A running guest without fallback outlives its network: nothing ends or restarts it."""

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE as LEASED
from test_compute_draft import lease  # noqa: F401
from test_compute_routes import admitted_row

from dot_bridge import compute_guest as guest
from dot_bridge import compute_tls
from dot_bridge.errors import BridgeError
from dot_bridge.event_sources import lease_changes
from dot_bridge.guest_kit import guest_up

posix = pytest.mark.skipif(os.name == "nt", reason="needs Unix sockets")
HANDLE = "env-" + "a" * 32
NAMES = ("host_key", "machine_id", "name")


class Machine:
    """The real lifecycle and supervisor over a program that stands for the guest. Its namespace ends with the
    supervisor, as a PID namespace does."""

    def __init__(self, root, monkeypatch):
        self.root, self.way, self.reach, self.program, self.boots = root, True, True, None, 0
        self.serving = None
        kit = Path(guest_up.__file__).parent

        class Kit:
            def __truediv__(self, name):
                return kit / name

            def __ne__(self, other):
                return False  # The supervisor asks whether it runs from /kit.

        class Os:
            def getpid(self):
                return 1

            def __getattr__(self, name):
                return getattr(os, name)

        for sub in ("in", "vm/run"):
            (root / sub).mkdir(mode=0o700, parents=True)
        key = "ssh-ed25519 " + base64.b64encode(b"k" * 51).decode()
        for name in ("in/authorized_keys", "vm/key.pub"):
            (root / name).write_text(key)
        (root / "in/proxy-ca.pem").write_bytes(b"ca")
        (root / "vm/run/passt.pid").write_text(str(os.getpid()))
        config = dict(net="podnet", via="warp", fallback=False, size=None, ram_percent=80, ca_sha256="a" * 64)
        (root / "settings.json").write_text(json.dumps(config))
        (root / "allocation.json").write_text(json.dumps({"name": "g"}))
        monkeypatch.chdir(root)
        for name, value in dict(
            LEASE=root,
            VM=root / "vm",
            INBOX=root / "in",
            HERE=Kit(),
            os=Os(),
            spawn=self.spawn,
            call=self.call,
            reap_namespaces=lambda *a: self.end(),
            boot=self.boot,
            identity=self.identity,
            guest_engine=lambda: "inproc",
            check_capacity=lambda: None,
            ssh=self.ssh,
        ).items():
            monkeypatch.setattr(guest_up, name, value)
        monkeypatch.setattr(guest_up.verify, "verify_kit", lambda *a, **kw: None)

    def end(self):
        if self.program:
            self.program.kill()
            self.program.wait()

    def boot(self, network, config):
        self.boots += 1
        self.program = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        return guest_up.check_guest(network, config)

    def identity(self):
        if not self.reach:
            raise subprocess.CalledProcessError(255, ["ssh"], stderr="connection refused")
        return {"host_key": "ssh-ed25519 x", "machine_id": "b" * 32, "name": "g"}

    def ssh(self, command, *args, **kwargs):
        if "pypi.org" in command and not self.way:
            raise subprocess.CalledProcessError(1, ["ssh"], stderr=b"no route")

    def spawn(self, root):
        if self.serving:
            self.serving.join(10)  # The supervisor before ends its own program, not the next one.
        (root / guest_up.CONTROL).unlink(missing_ok=True)

        def run():
            guest_up.supervisor()
            self.end()

        self.serving = threading.Thread(target=run, daemon=True)
        self.serving.start()
        until = time.monotonic() + 10
        while not (root / guest_up.CONTROL).exists():
            assert time.monotonic() < until
            time.sleep(0.01)

    def call(self, root, action):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(30)
            until = time.monotonic() + 10
            while True:
                try:
                    client.connect(str(root / guest_up.CONTROL))
                    break
                except ConnectionRefusedError:  # The socket has its file before it listens.
                    if not (self.serving and self.serving.is_alive()) or time.monotonic() >= until:
                        raise
                    time.sleep(0.01)
            client.sendall(action.encode() + b"\n")
            with client.makefile("rb") as response:
                result = json.loads(response.readline(4096))
        guest_up.raise_for(result)
        return result

    def visit(self, action="up"):
        options = dict.fromkeys(("net", "size", "ram_percent", "ca_sha256", "via", "fallback"))
        return guest_up.lifecycle(self.root, SimpleNamespace(action=action, **options))


@pytest.fixture
def machine(monkeypatch):
    root = Path(tempfile.mkdtemp(prefix="g", dir="/tmp")).resolve()  # A socket path has at most 107 bytes.
    found = Machine(root, monkeypatch)
    try:
        yield found
    finally:
        if (root / guest_up.CONTROL).exists():
            try:
                found.call(root, "kill")
            except OSError:
                pass
        found.end()
        shutil.rmtree(root)


@posix
def test_a_way_that_fails_for_three_visits_ends_nothing(machine):
    member = {"guest_options": {"net": "podnet", "via": "warp", "fallback": False}}
    events, old = [], {}

    def note(data):
        nonlocal old
        guest.record_network(member, data)
        events.extend(kind for kind, _, _ in lease_changes(HANDLE, old, member, 1))
        old = dict(member)

    note(machine.visit())
    program = machine.program
    machine.way = False
    for _ in range(3):
        note(machine.visit())
        assert program.poll() is None and machine.boots == 1
    assert compute_tls.report(member)["way"] == "offline"
    text = compute_tls.warning(member, "dev")
    assert "keeps running" in text and "restart" not in text
    note(machine.visit("status"))  # A look does not say that the network is back.
    assert compute_tls.report(member)["way"] == "offline" and member["guest_net"] != "offline"
    machine.way = True
    note(machine.visit())
    assert program.poll() is None and machine.boots == 1 and machine.program is program
    assert events == ["machine.route_fallback", "machine.route_restored"]


@posix
def test_a_guest_that_the_router_no_longer_reaches_is_not_ended(machine):
    machine.visit()
    machine.reach = machine.way = False
    for action in ("up", "up", "up"):
        with pytest.raises(guest_up.NetworkOffline):
            machine.visit(action)
        assert machine.program.poll() is None and machine.boots == 1


def test_an_offline_guest_that_runs_keeps_the_proof_of_its_lease(monkeypatch):
    monkeypatch.setattr(guest, "local", lambda *a: None)
    monkeypatch.setattr(guest, "execute", lambda *a, **kw: '{"error": "guest_network_offline", "running": true}')
    member = {"guest_options": {"net": "podnet", "via": "warp", "fallback": False}}
    manager = Mock()
    with pytest.raises(BridgeError) as caught:
        guest.control(manager, HANDLE, {"compute": member}, "up")
    assert caught.value.code == "upstream_unavailable"
    assert "keeps running" in str(caught.value) and compute_tls.report(member)["way"] == "offline"


@posix
def test_a_visit_between_two_lives_leaves_the_installer_to_its_retries(machine, monkeypatch):
    machine.visit()
    program, tries = machine.program, [True]

    def gone():
        raise guest_up.GuestStopped("guest kernel stopped")

    monkeypatch.setattr(guest_up, "check_capacity", gone)
    monkeypatch.setattr(guest_up, "installer_tries", lambda: tries[0])
    for _ in range(3):
        with pytest.raises(guest_up.NetworkOffline) as caught:
            machine.visit()
        assert not caught.value.running and program.poll() is None and machine.boots == 1
    assert "compute guest kill " + machine.root.name in str(caught.value)
    tries[0] = False  # Nothing tries any more: the guest is started again.
    monkeypatch.setattr(guest_up, "check_capacity", lambda: None if machine.boots > 1 else gone())
    machine.visit()
    assert machine.boots == 2 and program.poll() is not None


@posix
def test_an_installer_is_known_by_its_run_word(tmp_path, monkeypatch):
    (tmp_path / "run").mkdir()
    monkeypatch.setattr(guest_up, "VM", tmp_path)
    assert not guest_up.installer_tries()
    program = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "_run"])
    try:
        (tmp_path / "run/super.pid").write_text(str(program.pid))
        end = time.monotonic() + 60
        while not Path(f"/proc/{program.pid}/cmdline").read_bytes():  # Empty for a moment while the program is loaded.
            assert time.monotonic() < end
        assert guest_up.installer_tries()
        (tmp_path / "run/off").touch()
        assert not guest_up.installer_tries()
    finally:
        program.kill()
        program.wait()


@posix
def test_the_report_of_a_running_guest_without_network_names_the_way_out(machine):
    machine.visit()
    machine.reach = machine.way = False
    with pytest.raises(guest_up.NetworkOffline) as caught:
        machine.visit()
    name = machine.root.name
    assert f"compute guest kill {name}, then compute guest up {name}. That ends its programs." in str(caught.value)


def offline_reply(monkeypatch, running):
    monkeypatch.setattr(guest, "local", lambda *a: None)
    reply = json.dumps({"error": "guest_network_offline", **({"running": True} if running else {})})
    monkeypatch.setattr(guest, "execute", lambda *a, **kw: reply)


def test_a_guest_that_is_gone_is_asked_for_again_later_each_time(monkeypatch):
    offline_reply(monkeypatch, False)
    member = {"guest_options": {"net": "podnet", "via": "warp", "fallback": False}, "admitted_at": 1}
    waits = []
    for _ in range(6):
        with pytest.raises(BridgeError) as caught:
            guest.control(Mock(), HANDLE, {"compute": member}, "up")
        assert caught.value.code == "upstream_unavailable"
        waits.append(round(member["guest_retry"]["at"] - time.time()))
    assert waits == [120, 240, 480, 900, 900, 900]
    assert "timer starts it again" in str(caught.value)
    guest.record_network(member, {"network": "podnet", "route": "warp"})
    assert "guest_retry" not in member


def test_a_first_start_without_network_is_not_repeated_by_the_timer(monkeypatch):
    offline_reply(monkeypatch, False)
    member = {"guest_options": {"net": "podnet", "via": "warp", "fallback": False}}
    with pytest.raises(BridgeError) as caught:
        guest.control(Mock(), HANDLE, {"compute": member}, "up")
    assert caught.value.code != "upstream_unavailable" and "guest_retry" not in member


@pytest.mark.parametrize(
    "action, before, error, stays",
    [
        ("restart", False, "guest_unavailable", False),  # `ssh sync` failed: the router is gone.
        ("restart", True, "guest_network_offline", True),
        ("up", True, "guest_network_offline", False),  # After `guest kill`, as the report says.
        ("restart", True, "guest_unavailable", True),
    ],
)
def test_a_failed_start_by_the_user_leaves_the_guest_to_the_timer(monkeypatch, action, before, error, stays):
    from contextlib import nullcontext

    from dot_bridge import compute_admission, compute_draft, compute_lifecycle, compute_session

    member = {"guest_options": {"net": "podnet", "fallback": False}, "admitted_at": 1, "admission": "admitted"}
    member["guest_kit"] = guest.KIT_DIGEST
    member["guest_stopped"] = before
    manager = Mock()
    manager.record.return_value = {"state": "running", "compute": member}
    for module, name in [
        (guest.compute_record, "before_the_timer"),
        (compute_lifecycle, "warn_during_command"),
        (compute_admission, "authority_check"),
    ]:
        monkeypatch.setattr(module, name, lambda *a, **kw: nullcontext())
    for module, name in [
        (guest, "require_compute_config"),
        (compute_session, "require_same_disk"),
        (compute_draft, "access"),
        (compute_admission, "record_failure"),
    ]:
        monkeypatch.setattr(module, name, lambda *a: None)
    monkeypatch.setattr(compute_session, "resolve_handle", lambda *a: HANDLE)
    monkeypatch.setattr(compute_draft, "compute_receipt", lambda row: member)
    monkeypatch.setattr(guest, "prepare", lambda *a: "a" * 64)
    monkeypatch.setattr(guest, "reserve_allocation", lambda *a: None)
    failure = BridgeError("failed", code="upstream_unavailable", details={"reason": error})
    monkeypatch.setattr(guest, "control", Mock(side_effect=failure))
    args = SimpleNamespace(handle=HANDLE, guest_action=action, net=None, size=None, ram_percent=None)
    with pytest.raises(BridgeError):
        guest.command(manager, args)
    assert member["guest_stopped"] is stays
    assert member.get("guest_repair_pending", False) is not stays


@pytest.mark.parametrize("paused", [True, False])
def test_the_timer_keeps_the_grant_and_waits_before_the_next_start(lease, monkeypatch, paused):  # noqa: F811
    from dot_bridge import compute_admission, compute_lifecycle

    row = admitted_row(lease, guest_options={"net": "podnet", "fallback": False}, uml_identity={"name": "g"})
    if paused:
        row["compute"]["guest_retry"] = {"count": 1, "at": time.time() + 600}
    row["compute"].pop("proof", None)
    lease.m._store(LEASED, row)
    started, grant = Mock(side_effect=RuntimeError("started")), time.time() + 20000
    monkeypatch.setattr(guest, "seen", started)
    monkeypatch.setattr(compute_lifecycle, "proof", lambda *a, **k: None)
    monkeypatch.setattr(compute_lifecycle, "guest_deadline", lambda *a: grant)
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", lambda *a: grant)
    monkeypatch.setattr(compute_admission, "live_proof", Mock(return_value=({}, grant)))
    if paused:
        compute_lifecycle.maintain(lease.m, LEASED, lease.m.record(LEASED))
        assert lease.m.record(LEASED)["compute"]["grant"] == grant
    else:
        with pytest.raises(RuntimeError, match="started"):
            compute_lifecycle.maintain(lease.m, LEASED, lease.m.record(LEASED))
    assert started.called is not paused
