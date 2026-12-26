"""A guest starts again while a client keeps dialing: every answer until then has to say that another try helps."""

import base64
import json
import re
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_dial import refusal
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_routes import ORIGIN, admitted_row

from dot_bridge import compute_admission as admission
from dot_bridge import (
    compute_checkpoint,
    compute_draft,
    compute_guest,
    compute_guest_tailnet,
    compute_maintenance,
    env_access,
)
from dot_bridge import compute_keys as keys
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session
from dot_bridge import compute_transport as transport

OFF = "Traceback (most recent call last):\nFileNotFoundError: [Errno 2] No such file or directory: guest.sock"
HALTED = "Traceback (most recent call last):\nGuestStopped: guest kernel stopped"


def platform_key(byte):
    data = bytes.fromhex("0000000b") + b"ssh-ed25519" + bytes.fromhex("00000020") + bytes([byte]) * 32
    return "ssh-ed25519 " + base64.b64encode(data).decode()


class Guest:
    """The real login, proof, timer visit, admission and commit. The service, the kit and the relay are stand-ins."""

    def __init__(self, lease, monkeypatch):  # noqa: F811
        self.m, self.now, self.why, self.passes, self.broken = lease.m, time.time(), None, 0, 0
        self.host = keys.identity(lease.m.home, HANDLE[:-1] + "c")
        public = keys.identity(lease.m.home, HANDLE)
        keys.pin(lease.m.home, HANDLE, HANDLE, self.host)
        with keys.directory(lease.m.home, HANDLE) as folder, folder.stage("portal-token", b"b" * 64, False) as one:
            one[0]()
        self.platform, self.machine_id = platform_key(0), "a" * 32
        self.life = {"life": "1000", "pid": 10, "birth": "100"}
        self.relay, self.codes, self.noted = dict(self.life), [], []
        listener = {**self.life, "port": 2022, "boot_id": self.machine_id, "host_key": self.host, "origin": ORIGIN}
        row = admitted_row(
            lease,
            guest_options={"net": "podnet", "ram_percent": 80, "enrollment_optional": True},
            uml_identity={"name": "g", "machine_id": self.machine_id, "host_key": self.host},
            admitted_at=self.now - 600,
            checkpoint_required=True,
            checkpoint={"verified_at": self.now + 86400, "files": 1},
        )
        row["compute"]["publication"]["name"] = lease.cfg["name"] = "dot-bridge compute"
        row["compute"]["ssh"] = {**listener, "client_pin": keys.fingerprint(public)}
        row["compute"]["checks"]["guest_tailnet"] = {"ok": False, "reason": "skipped_unconfigured"}
        admission.stamp(row["compute"], HANDLE, {"boot_id": self.machine_id})
        row["compute"]["proof"]["live"] = True
        lease.m._store(HANDLE, row)
        lease.m.service.execute.side_effect = self.execute
        lease.m.asb.unary.side_effect = AssertionError("an unexpected call of the service")

        clock = SimpleNamespace(**{k: getattr(time, k) for k in dir(time) if not k.startswith("_")})
        ahead = self.now - time.monotonic()
        clock.time, clock.monotonic = lambda: self.now, lambda: self.now - ahead
        clock.sleep = lambda s: setattr(self, "now", self.now + s)
        for module in (session, admission, lifecycle, compute_draft, compute_maintenance, env_access):
            monkeypatch.setattr(module, "time", clock)
        for module, name, value in (
            (admission, "certify", self.certify),
            (admission, "guest_checks", lambda *a, **k: {f"R{n}": {"ok": True} for n in range(3, 8)}),
            (lifecycle, "grant_deadline", lambda *a: self.now + 9000),
            (lifecycle, "guest_deadline", lambda m, w, r, grant, clock: grant),
            (compute_draft, "lease_manifest", lambda *a: None),
            (compute_guest, "prepare", lambda *a: "f" * 64),
            (compute_guest, "reserve_allocation", lambda *a: None),
            (compute_guest_tailnet, "asked", lambda *a: False),
            (compute_guest_tailnet, "settle", lambda *a: None),
            (compute_guest_tailnet, "enroll", lambda *a: "unconfigured"),
            (compute_checkpoint, "copy_outputs", Mock(side_effect=AssertionError("no copy is due"))),
            (compute_maintenance, "alive", lambda home: True),
            (session, "origin", lambda *a: ORIGIN),
            (session, "start_portal", self.start_portal),
            (session, "ssh", Mock(return_value=SimpleNamespace(returncode=0, stdout=b"", stderr=b""))),
            (transport, "portal_socket", self.portal),
            (transport, "stdio", lambda: (None, None)),
            (transport, "pump", lambda *a: None),
        ):
            monkeypatch.setattr(module, name, value)
        monkeypatch.delenv(session.TICKET_ENV, raising=False)

    def execute(self, env_id, argv, **kwargs):
        if argv[0] == "/bin/cat":
            return {"exit_code": 0, "stdout": self.platform}
        if session.GUEST_IDENTITY in argv:  # Of the container. Nobody set up a server of ours in this one.
            return {"exit_code": 0, "stdout": json.dumps({"boot_id": self.platform, "workspace": None})}
        if argv[3:4] != [compute_guest.VERIFY]:
            return {"exit_code": 0, "stdout": ""}
        if argv[6] == "up" and self.why:
            self.boots()
        if self.why:
            return {"exit_code": 1, "stdout": "", "stderr": self.why}
        identity = {"name": "g", "machine_id": self.machine_id, "host_key": self.host}
        return {"exit_code": 0, "stdout": json.dumps({**identity, **self.life, "port": 2022, "network": "podnet"})}

    def boots(self):
        """Its supervisor starts it again: the same guest, another life, another router."""
        self.why = None
        self.life = {
            "life": str(int(self.life["life"]) + 1000),
            "pid": self.life["pid"] + 5,
            "birth": str(self.now)[:9],
        }

    def portal(self, *args, **options):
        if self.why or self.relay != self.life:
            raise refusal(502)
        return "socket"

    def start_portal(self, manager, worker, row):
        session.identity(manager, row)
        self.relay = dict(self.life)
        row["compute"]["ssh"]["origin"] = ORIGIN
        row["compute"].pop("relay_due", None)
        manager._store(worker, row)

    def certify(self, manager, worker, row, route, wrong, prepare):
        """The longest part of a pass. The client goes on dialing meanwhile."""
        self.passes += 1
        prepare()
        self.dial_for(60)
        if self.passes <= self.broken:
            raise session.BridgeError("SSH upload verification failed.", code="environment_unverified")

    def dial_for(self, seconds):
        end = self.now + seconds
        while self.now < end and 0 not in self.codes:
            self.codes.append(session.run_proxy(self.m, HANDLE))
            self.now += 2

    def until_back(self, minutes):
        """The client dials every 2 s. The timer visits the lease every 30 s. Nobody runs a command."""
        end = self.now + 60 * minutes
        while self.now < end and 0 not in self.codes:
            self.dial_for(30)
            self.visit()
        return self.codes

    def visit(self):
        try:
            self.m._check_lease(HANDLE, self.m.record(HANDLE))
        except session.BridgeError as exc:
            self.noted.append(exc)  # The timer notes it and comes again.

    @property
    def member(self):
        return self.m.record(HANDLE)["compute"]


@pytest.fixture
def guest(lease, monkeypatch):  # noqa: F811
    return Guest(lease, monkeypatch)


def reboot(guest):
    guest.why = HALTED
    guest.dial_for(10)
    guest.boots()


def container(guest):
    """The platform started the container again. The guest is off, and the platform has made a new key of its own."""
    guest.why, guest.platform = OFF, platform_key(1)


@pytest.mark.parametrize("quiet", [2, 100, 250], ids="{}s after a proof".format)
@pytest.mark.parametrize("what", [reboot, container])
def test_a_client_that_keeps_dialing_is_back_after_a_restart_without_help(guest, capsys, what, quiet):
    guest.now += quiet
    what(guest)
    codes = guest.until_back(10)
    said = capsys.readouterr().err
    assert codes[-1] == 0 and set(codes[:-1]) == {75}, said
    reasons = set(re.findall(r"^dot_bridge compute proxy: (\w+): ", said, re.M))
    assert reasons <= {"lease_restarted", "guest_unavailable", "machine_offline"} and "lease_restarted" in reasons
    assert "does not help" not in said and guest.passes == 1
    assert guest.member["admission"] == "admitted" and guest.member["restarted"]["count"] == 1
    assert "restart" not in guest.member and "guest_repair_pending" not in guest.member


def test_a_pass_that_failed_after_a_restart_is_repeated_without_help(guest, capsys):
    guest.broken = 2
    reboot(guest)
    codes = guest.until_back(60)
    said = capsys.readouterr().err
    assert codes[-1] == 0 and set(codes[:-1]) == {75} and guest.passes == 3, said
    assert "the lease timer admits it again. This takes minutes. Not passed: R2" in said


def test_status_says_that_the_guest_restarted(guest):
    reboot(guest)
    guest.dial_for(10)
    out, _ = lifecycle.command(guest.m, "status", HANDLE)
    assert out["reason"] == "lease_restarted" and out["state"] == "degraded", out


def test_a_guest_that_the_user_stopped_waits_for_the_user(guest, capsys):
    row = guest.m.record(HANDLE)
    row["compute"].update(guest_stopped=True, admission="incomplete", restart={"at": guest.now}, relay_due=True)
    guest.m._store(HANDLE, row)
    guest.why = OFF
    for _ in range(3):
        guest.now += 30
        guest.visit()
    assert guest.why == OFF and guest.passes == 0
    assert session.run_proxy(guest.m, HANDLE) == 77
    assert " guest_stopped: A command stopped the guest." in capsys.readouterr().err


def test_another_guest_in_its_place_is_named_and_final(guest, capsys):
    guest.now += 200
    reboot(guest)
    guest.codes.clear()
    guest.machine_id = "b" * 32
    assert session.run_proxy(guest.m, HANDLE) == 77
    assert " environment_replaced: " in capsys.readouterr().err
    guest.visit()
    assert session.run_proxy(guest.m, HANDLE) == 77 and guest.passes == 0
