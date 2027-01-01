"""A guest starts again while a client keeps dialing: every answer until then has to say that another try helps."""

import base64
import json
import re
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_dial import refusal
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import spec
from test_compute_routes import ORIGIN, admitted_row, args_for

from dot_bridge import compute_admission as admission
from dot_bridge import (
    compute_checkpoint,
    compute_draft,
    compute_guest,
    compute_guest_tailnet,
    compute_machine,
    compute_maintenance,
    env_access,
)
from dot_bridge import compute_keys as keys
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session
from dot_bridge import compute_transport as transport
from dot_bridge.cloud_worker_env import CloudEnvConfigTimeout
from dot_bridge.errors import AsbRpcError
from dot_bridge.upstream import current_deadline, request_deadline

OFF = "Traceback (most recent call last):\nFileNotFoundError: [Errno 2] No such file or directory: guest.sock"
HALTED = "Traceback (most recent call last):\nGuestStopped: guest kernel stopped"


def platform_key(byte):
    data = bytes.fromhex("0000000b") + b"ssh-ed25519" + bytes.fromhex("00000020") + bytes([byte]) * 32
    return "ssh-ed25519 " + base64.b64encode(data).decode()


class Guest:
    """The real login, proof, timer visit, admission and commit. The service, the kit and the relay are stand-ins."""

    def __init__(self, lease, monkeypatch):  # noqa: F811
        self.m, self.now, self.why, self.passes, self.broken = lease.m, time.time(), None, 0, 0
        self.takes, self.budget, self.lost = 60, None, []  # Seconds of a pass; of a visit; faults of the service.
        self.host = keys.identity(lease.m.home, HANDLE[:-1] + "c")
        public = keys.identity(lease.m.home, HANDLE)
        keys.pin(lease.m.home, HANDLE, HANDLE, self.host)
        with keys.directory(lease.m.home, HANDLE) as folder, folder.stage("portal-token", b"b" * 64, False) as one:
            one[0]()
        self.platform, self.machine_id = platform_key(0), "a" * 32
        self.box, self.box_key = "box-1", keys.identity(lease.m.home, HANDLE[:-1] + "d")  # The container around it.
        self.life = {"life": "1000", "pid": 10, "birth": "100"}
        self.relay, self.codes, self.noted = dict(self.life), [], []
        listener = {**self.life, "port": 2022, "boot_id": self.machine_id, "host_key": self.host, "origin": ORIGIN}
        row = admitted_row(
            lease,
            guest_options={"net": "podnet", "ram_percent": 80, "enrollment_optional": True},
            uml_identity={"name": "g", "machine_id": self.machine_id, "host_key": self.host},
            admitted_at=self.now - 600,
            checkpoint_required=True,
            checkpoint={"verified_at": self.now, "files": 1},
        )
        row["compute"]["publication"]["name"] = lease.cfg["name"] = "dot-bridge compute"
        row["compute"]["ssh"] = {**listener, "client_pin": keys.fingerprint(public)}
        server = {"port": 20480, "pid": 7, "birth": "1", "host_key": self.box_key, "boot_id": self.box}
        row["compute"].update(
            workspace_id="ab" * 16, host_ssh={**server, "client_pin": keys.fingerprint(public)}, host_setup={"ok": True}
        )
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
            (compute_checkpoint, "copy_outputs", lambda *a: {"verified_at": self.now, "files": 1}),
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

    def service(self):
        """Each call of the service needs time that is left, as in upstream.py."""
        if self.lost:
            raise self.lost.pop(0)
        if (deadline := current_deadline()) is not None and compute_maintenance.time.monotonic() > deadline:
            raise CloudEnvConfigTimeout("Cloud setup timed out.")

    def execute(self, env_id, argv, **kwargs):
        self.service()
        if argv[0] == "/bin/cat":
            return {"exit_code": 0, "stdout": self.platform}
        pin = keys.fingerprint(self.box_key)
        if session.GUEST_IDENTITY in argv:  # Of the container.
            passed = ("daemon", "complete_tables", "lease_listening", "lease_loopback_only", "lease_socket_owned")
            seen = {"boot_id": self.box, "workspace": "ab" * 16, "host_fingerprint": pin, "port": 20480, "pid": 7}
            seen.update(dict.fromkeys(passed, True), birth="1", penalty_exempt=[",".join(session.EXEMPT)])
            return {"exit_code": 0, "stdout": json.dumps(seen)}
        if argv[2:3] == [session.START]:
            started = dict(handle=HANDLE, host_key=self.box_key, fingerprint=pin, port=20480, boot_id=self.box)
            return {"exit_code": 0, "stdout": json.dumps(started)}
        if argv[2:3] == [session.HOST]:
            return {"exit_code": 0, "stdout": "256 " + pin}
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
        self.dial_for(self.takes)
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
        limit = request_deadline(compute_maintenance.time.monotonic() + self.budget) if self.budget else nullcontext()
        try:
            with limit:
                self.m._check_lease(HANDLE, self.m.record(HANDLE))
        except session.BridgeError as exc:
            self.noted.append(exc)  # The timer notes it and comes again.

    @property
    def member(self):
        return self.m.record(HANDLE)["compute"]


@pytest.fixture
def guest(lease, monkeypatch):  # noqa: F811
    return Guest(lease, monkeypatch)


REAL_DEADLINES = lifecycle.guest_deadline, lifecycle.grant_deadline


@pytest.mark.parametrize("left", [1500, 600, 120])
@pytest.mark.parametrize("before_dispatch", [False, True])
def test_the_outputs_are_copied_although_the_last_renewals_fail(guest, monkeypatch, left, before_dispatch):
    """The real visit of the timer. The service answers everything except the renewal."""
    end, copies = int(guest.now) + left, []
    row = guest.m.record(HANDLE)
    row["compute"].update(grant=end, ttl_seconds=30_000, renewal={})
    row["compute"]["checkpoint"]["verified_at"] = guest.now - 600
    guest.m._store(HANDLE, row)

    def answer(method, *args, **options):
        if "Resume" in method:
            raise AsbRpcError("The service is down.", rpc_code="UNAVAILABLE", status_code=503)
        return spec(guest.m.record(HANDLE), end)

    def copy(*args):
        copies.append(guest.now)
        return {"verified_at": guest.now, "files": 1}

    if before_dispatch:
        real_proof = lifecycle.proof

        def first_look(*args, **kwargs):
            monkeypatch.setattr(lifecycle, "proof", real_proof)
            raise AsbRpcError("Unavailable", rpc_code="UNAVAILABLE", status_code=503)

        monkeypatch.setattr(lifecycle, "proof", first_look)
    guest.m.asb.unary.side_effect = answer
    monkeypatch.setattr(lifecycle, "guest_deadline", REAL_DEADLINES[0])
    monkeypatch.setattr(lifecycle, "grant_deadline", REAL_DEADLINES[1])
    monkeypatch.setattr(compute_checkpoint, "copy_outputs", copy)
    visits = compute_maintenance.Visits(lambda: guest.m)
    row = guest.m.record(HANDLE)
    visits.visit(HANDLE, row, visits.renewal(HANDLE, row, time.time()))
    assert len(copies) == 1 and guest.member["timer"]["failed"]["step"] == "renewal", (
        guest.member["timer"],
        guest.member["renewal"],
    )


@pytest.mark.parametrize(
    ("fault", "lost"),
    [(AsbRpcError("Unavailable", rpc_code="UNAVAILABLE", status_code=503), True), (ValueError("a bug"), False)],
    ids=["unreachable", "another fault"],
)
def test_a_visit_that_fails_is_noted_and_comes_again(guest, monkeypatch, fault, lost):
    """The timer reports lost contact only for a machine that it could not reach, and it always looks again."""
    monkeypatch.setattr(guest.m, "_check_lease", Mock(side_effect=fault))
    visits = compute_maintenance.Visits(lambda: guest.m)
    visits.visit(HANDLE, guest.m.record(HANDLE), None)
    failed = guest.member["timer"]["failed"]
    assert failed["step"] == "check" and failed.get("contact_lost", False) is lost
    assert visits.failures[HANDLE] == 1 and visits.due[HANDLE] > time.time()


def reboot(guest):
    guest.why = HALTED
    guest.dial_for(10)
    guest.boots()


def container(guest, times=1):
    """The platform started the container again. The guest is off, and the platform has made a new key of its own."""
    guest.why, guest.platform, guest.box = OFF, platform_key(times), f"box-{times + 1}"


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
    assert guest.member["host_setup"] == {"ok": True} and guest.member["host_ssh"]["boot_id"] == guest.box
    said = compute_machine.restarts(guest.member)["detail"]
    if what is container:
        assert said.startswith("The platform restarted the container, and the guest with it, at ")
    else:
        assert said.startswith("The guest restarted at ") and "container" not in said


def test_a_container_that_restarts_during_two_passes_is_back_with_its_last_key(guest, monkeypatch):
    def certify(*args):
        guest.certify(*args)
        if guest.passes < 3:
            container(guest, guest.passes + 1)

    monkeypatch.setattr(admission, "certify", certify)
    container(guest)
    codes = guest.until_back(40)
    assert codes[-1] == 0 and guest.passes == 3 and "restart" not in guest.member, guest.noted
    assert guest.member["host_ssh"]["boot_id"] == guest.box == "box-4"
    assert guest.member["portal_host_key"] == keys.fingerprint(platform_key(3))


def test_a_guest_without_a_record_of_its_container_is_refused_with_a_way_out(guest):
    row = guest.m.record(HANDLE)
    del row["compute"]["host_ssh"], row["compute"]["workspace_id"]
    guest.m._store(HANDLE, row)
    before = guest.member["portal_host_key"]
    guest.now += 200
    container(guest)
    guest.visit()
    assert guest.passes == 0 and guest.member["portal_host_key"] == before
    assert "compute down copies the outputs and ends the lease" in str(guest.noted[-1])


class Killed(BaseException):
    """The timer process ends here."""


def test_a_pass_from_before_the_timer_ended_is_not_admitted_hours_later(guest, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "commit_recovery", Mock(side_effect=Killed))
        guest.now += 200
        reboot(guest)
        with pytest.raises(Killed):
            guest.visit()
    assert guest.passes == 1 and guest.member["recovery_certifying"]
    guest.now += 3 * 3600
    guest.visit()
    assert guest.member["admission"] != "admitted" and "recovery_certifying" not in guest.member
    guest.codes.clear()
    codes = guest.until_back(10)
    assert codes[-1] == 0 and guest.passes == 2 and guest.member["restarted"]["count"] == 1, guest.noted


@pytest.mark.parametrize("copy", [90, "fails"])
def test_a_pass_that_takes_longer_than_a_visit_is_not_forgotten(guest, monkeypatch, copy):
    """Seen on a real guest: a pass of 4 minutes and a copy of 90 s, in a visit of 5 minutes. Its last step came too
    late, so the pass began again, for good. Here the pass alone takes longer than the visit."""
    guest.budget = compute_maintenance.VISIT_BUDGET_S
    guest.takes = guest.budget + 60
    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    row = guest.m.record(HANDLE)
    row["compute"]["checkpoint"]["verified_at"] = guest.now - 900
    guest.m._store(HANDLE, row)
    beside = []

    def copy_outputs(*args):
        beside.append(guest.member["admission"])
        if copy == "fails":
            raise session.BridgeError("The outputs cannot be copied.", code="environment_unverified")
        guest.now += copy
        return {"verified_at": guest.now, "files": 1}

    monkeypatch.setattr(compute_checkpoint, "copy_outputs", copy_outputs)
    container(guest)
    codes = guest.until_back(12)
    assert codes[-1] == 0 and guest.passes == 1 and "restart" not in guest.member, guest.noted
    assert not [e for e in guest.noted if "timed out" in str(e)]  # The visit of the pass has also admitted it.
    assert set(beside) == {"admitted"}  # Nobody waits for the copy with a login.


@pytest.mark.parametrize("what, passes", [("the service", 1), ("the guest", 2)])
def test_a_fault_at_the_last_step_costs_no_pass_unless_the_guest_is_down(guest, monkeypatch, what, passes):
    real = admission.commit

    def commit(*args):
        monkeypatch.setattr(admission, "commit", real)
        if what == "the service":
            guest.lost.append(AsbRpcError("The service is down.", status_code=503))
        else:
            reboot(guest)
        return real(*args)

    monkeypatch.setattr(admission, "commit", commit)
    container(guest)
    codes = guest.until_back(20)
    assert codes[-1] == 0 and guest.passes == passes and guest.member["admission"] == "admitted", guest.noted
    assert not {"restart", "recovery_certifying", "guest_repair_pending"} & set(guest.member)


def test_a_pass_that_failed_after_a_restart_is_repeated_without_help(guest, capsys):
    guest.broken = 2
    reboot(guest)
    codes = guest.until_back(60)
    said = capsys.readouterr().err
    assert codes[-1] == 0 and set(codes[:-1]) == {75} and guest.passes == 3, said
    assert "the lease timer admits it again. This takes minutes. Not passed: R2" in said


@pytest.mark.parametrize("what", [reboot, container])
def test_every_login_in_the_first_seconds_of_a_restart_reads_the_same_sentence(guest, monkeypatch, capsys, what):
    """Seen live: "Compute admission changed." and "Guest kit operation failed. ConnectionRefusedError"."""
    sentence = "The guest restarts and is back in about 5 minutes. There is nothing to do."
    what(guest)
    for later in (20, 20, 100):  # The timer comes in the middle and begins its pass.
        guest.now += later
        capsys.readouterr()
        assert session.run_proxy(guest.m, HANDLE) == 75
        assert f"compute proxy: lease_restarted: {sentence}" in capsys.readouterr().err
        out, code = admission.connect(guest.m, args_for())
        assert code == 1 and out["reason"] == "lease_restarted" and out["detail"] == sentence, out
        row = guest.m.record(HANDLE)
        row["compute"].setdefault("restart", {"at": guest.now, "reason": "restarted"})
        guest.m._store(HANDLE, row)
    changed = admission.AdmissionChanged("Compute admission changed.", code="environment_unverified")
    assert str(admission.restart_words(guest.m, HANDLE, changed)) == sentence
    down = compute_guest.BridgeError("Guest kit operation failed. Disk full.", details={"reason": "guest_unavailable"})
    guest.now += admission.GUEST_BACK_S  # It is not back in time: now the fault itself says more.
    assert admission.restart_words(guest.m, HANDLE, down) is down
    assert "This takes minutes" in str(admission.restart_words(guest.m, HANDLE, changed))
    other = session.BridgeError("Something else.")
    assert admission.restart_words(guest.m, HANDLE, other) is other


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


def test_manual_restart_certifies_before_returning(guest, monkeypatch):
    args = SimpleNamespace(handle=HANDLE, guest_action="restart", net=None, ram_percent=None, size=None)
    guest.takes = 0

    def visit_after_checks(manager, worker, timer):
        guest.visit()
        return manager.record(worker)

    monkeypatch.setattr(admission, "wait_for_timer", visit_after_checks)
    result, code = compute_guest.command(guest.m, args)
    assert code == 0 and admission.session_admitted(guest.member), result
    assert session.run_proxy(guest.m, HANDLE) == 0 and guest.passes == 1


def test_requested_restart_waits_through_the_last_poll(guest, monkeypatch):
    # A restart interrupted before its own certification still gets timer recovery.
    monkeypatch.setattr(lifecycle, "readmit", lambda *a: None)
    args = SimpleNamespace(handle=HANDLE, guest_action="restart", net=None, ram_percent=None, size=None)
    assert compute_guest.command(guest.m, args)[1] == 1
    started = guest.member["restart"]["at"]
    guest.now = started + admission.GUEST_BACK_S - 3
    admission.login_row(guest.m, HANDLE)
    assert guest.now - started == admission.GUEST_BACK_S
    result, code = admission.connect(guest.m, args_for())
    assert code and result["reason"] == "lease_restarted"
    assert result["next_argv"] and result["detail"] != admission.GUEST_RESTARTS


def test_two_logins_can_wait_for_one_admission(guest, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    monkeypatch.setattr(lifecycle, "readmit", lambda *a: None)

    args = SimpleNamespace(handle=HANDLE, guest_action="restart", net=None, ram_percent=None, size=None)
    assert compute_guest.command(guest.m, args)[1] == 1
    waiting, admitted = Barrier(3), Event()

    def poll(seconds):
        waiting.wait(timeout=60)
        assert admitted.wait(60)

    guest.boots()
    with ThreadPoolExecutor(2) as pool:
        with monkeypatch.context() as patch:
            patch.setattr(admission.time, "sleep", poll)
            logins = [pool.submit(admission.login_row, guest.m, HANDLE) for _ in range(2)]
            waiting.wait(timeout=60)
        try:
            guest.takes = 0
            guest.visit()
        finally:
            admitted.set()
        assert all(admission.session_admitted(login.result()["compute"]) for login in logins)
    assert guest.passes == 1


def test_restart_without_time_for_checks_reports_incomplete(guest, monkeypatch):
    args = SimpleNamespace(handle=HANDLE, guest_action="restart", net=None, ram_percent=None, size=None)
    monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: guest.now + 1)
    result, code = compute_guest.command(guest.m, args)
    assert not admission.session_admitted(guest.member)
    assert code == 1 and result["next_argv"][-3:] == ["up", "--resume", HANDLE]


@pytest.mark.parametrize("age", [10, lifecycle.KEEP_PASS_S + 1])
def test_timer_finishes_first_pass_after_early_process_exits(guest, age):
    row = guest.m.record(HANDLE)
    member = row["compute"]
    member.pop("admitted_at")
    member.update(
        admission="certifying",
        usable_at=guest.now - age - 1,
        usable_revision=member.get("admission_revision", 0),
        usable_route="portal",
        checks_completed_at=guest.now - age,
    )
    guest.m._store(HANDLE, row)
    guest.takes = 0
    guest.visit()
    assert admission.session_admitted(guest.member), guest.noted
    assert guest.passes == int(age >= lifecycle.KEEP_PASS_S)
