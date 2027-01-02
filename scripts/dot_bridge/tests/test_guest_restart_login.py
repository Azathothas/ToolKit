"""After `compute guest restart` a login works as soon as the same guest answers a login over its pinned route.

The clock is counted: each call of the service and each SSH login costs what it cost live on 1 January 2027. Calls that
run side by side are charged one after the other, so the seconds here are an upper bound."""

import hashlib
import json
import subprocess
from threading import Lock
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_guest_reboot import OFF, Guest, args_for

from dot_bridge import compute_admission as admission
from dot_bridge import compute_draft, compute_guest, compute_maintenance, event_sources
from dot_bridge import compute_keys as keys
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session

CALL_COST, LOGIN_COST = 1, 6
PORTAL = (compute_guest.KIT / "portal.py").read_text(encoding="utf8")
REAL = dict(certify=admission.certify, start_portal=session.start_portal)


class Counted(Guest):
    """The real route check and portal start, too. Only the machine behind them is a stand-in."""

    def __init__(self, lease, monkeypatch):  # noqa: F811
        super().__init__(lease, monkeypatch)
        self.patch, self.calls, self.logins, self.lock = monkeypatch, 0, [], Lock()
        self.shown, self.any_key, self.portal_open, self.files, self.on_login = self.host, False, True, {}, None
        self.kit = []
        monkeypatch.setattr(admission, "certify", REAL["certify"])
        monkeypatch.setattr(session, "start_portal", REAL["start_portal"])
        monkeypatch.setattr(session, "ssh", self.ssh)
        monkeypatch.setattr(compute_guest, "time", admission.time)  # The counted clock.
        for module, name, calls in (
            (session, "origin", 1),
            (lifecycle, "grant_deadline", 1),
            (compute_draft, "lease_manifest", 1),
            (compute_guest, "prepare", 3),  # The image, the files of the kit, the certificate of the proxy.
            (compute_guest, "reserve_allocation", 1),
        ):
            monkeypatch.setattr(module, name, self.charged(getattr(module, name), calls))
        row = self.m.record(HANDLE)
        row["compute"].update(guest_kit=compute_guest.KIT_DIGEST, guest_ca_sha256="f" * 64)
        self.m._store(HANDLE, row)

    def service(self):
        with self.lock:
            self.calls += 1
            self.now += CALL_COST
        super().service()

    def charged(self, real, calls):
        def call(*args, **options):
            with self.lock:
                self.calls += calls
                self.now += calls * CALL_COST
            return real(*args, **options)

        return call

    def execute(self, env_id, argv, **kwargs):
        if argv[3:4] == [PORTAL]:
            self.service()
            if argv[6:8] != [str(self.life["pid"]), self.life["birth"]]:
                return {"exit_code": 1, "stdout": "", "stderr": "another router"}
            self.relay = dict(self.life)
            return {"exit_code": 0, "stdout": ""}
        if argv[3:4] == [compute_guest.VERIFY]:
            self.kit.append(argv[6])
            if argv[6] == "restart":
                self.boots()
            elif argv[6] in ("stop", "kill"):
                self.service()
                self.why = OFF
                return {"exit_code": 0, "stdout": json.dumps({"state": "stopped"})}
        return super().execute(env_id, argv, **kwargs)

    def portal(self, *args, **options):
        if not self.portal_open:
            self.why, before = OFF, self.why
            try:
                return super().portal()
            finally:
                self.why = before
        return super().portal()

    def ssh(self, manager, worker, row, route, command, *, identity=None, input=None, timeout=None, **options):
        """OpenSSH with its real arguments and its real ProxyCommand, which runs in this process."""
        _, env = session.ssh_invocation(manager, worker, row, route, command, identity=identity)
        began = self.now
        with self.lock:
            self.logins.append("wrong key" if identity else command[0])
            self.now += LOGIN_COST
        if self.on_login:
            self.on_login()
        said = lambda code, out=b"", err=b"": SimpleNamespace(returncode=code, stdout=out, stderr=err)  # noqa: E731
        with self.patch.context() as patch:
            if env:
                patch.setenv(session.TICKET_ENV, env[session.TICKET_ENV])
            refused = session.run_proxy(manager, worker, route)
            if timeout is not None and self.now - began > timeout:
                self.now = began + timeout
                raise subprocess.TimeoutExpired("ssh", timeout)
            if refused:
                return said(255, err=b"connection closed")
        if self.shown != row["compute"]["ssh"]["host_key"]:
            return said(255, err=b"Host key verification failed.")
        if identity and not self.any_key:
            return said(255, err=b"agent: Permission denied (publickey).")
        if command[0] == "id":
            return said(0, b"agent\n")
        if command[0] == "printf":
            return said(0, command[2].encode())
        if command[0] == "sh" and session.UPLOAD_PROGRAM in command:
            self.files[command[-1]] = input
            return said(0, hashlib.sha256(input).hexdigest().encode())
        return said(0, self.files.get(command[-1], b""))

    def run(self, action):
        args = SimpleNamespace(handle=HANDLE, guest_action=action, net=None, ram_percent=None, size=None)
        return compute_guest.command(self.m, args)

    def until_usable(self, most=10):
        """Visits of the timer until a login is let in. Returns how many it took."""
        for visits in range(most):
            if admission.session_available(self.member):
                return visits
            self.visit()
            self.now += 5
        raise AssertionError((self.noted, self.member))


@pytest.fixture
def guest(lease, monkeypatch):  # noqa: F811
    return Counted(lease, monkeypatch)


def login(guest):
    return session.run_proxy(guest.m, HANDLE)


def test_a_login_works_when_the_restart_command_ends(guest):
    began, guest.calls = guest.now, 0
    out, code = guest.run("restart")
    visits = guest.until_usable()
    print(f"first usable: {guest.calls} calls, {len(guest.logins)} logins, {visits} visits, {guest.now - began:.0f} s")
    assert code == 0 and visits == 0 and guest.logins == ["id"], (guest.calls, guest.logins, visits)
    assert guest.calls <= 14, guest.calls
    assert out["detail"].startswith("The guest restarted, and a login works") and "next_argv" not in out
    assert int(out["detail"].split(" after ")[1].split(" s")[0]) == round(guest.now - began)
    assert "restart" in guest.member and not (guest.member.get("tickets") or {})  # The checks are not done yet.
    status = admission.derive(guest.m, HANDLE, guest.m.record(HANDLE))
    assert status["state"] == "usable" and status["ssh_argv"][-2:] == ["--route", "portal"], status
    assert login(guest) == 0
    assert admission.connect(guest.m, args_for()) == (None, 0)


def test_the_timer_goes_on_with_all_other_checks_at_once(guest):
    guest.run("restart")
    guest.kit.clear()
    seen = []
    guest.on_login = lambda: seen.append(admission.session_available(guest.member))
    guest.visit()  # The proof of the command is some seconds old, and the visit does not wait for it to age.
    assert guest.member["admission"] == "admitted" and "restart" not in guest.member, guest.noted
    assert "wrong key" in guest.logins and all(seen)  # Logins go on beside the whole pass.
    assert "usable_revision" not in guest.member and guest.member["restarted"]["count"] == 1
    assert guest.kit.count("up") == 1  # It was asked twice before.
    assert login(guest) == 0


def test_the_files_of_the_kit_are_staged_once(guest, monkeypatch):
    staged = []
    monkeypatch.setattr(compute_guest, "prepare", lambda *a: staged.append(1) or "f" * 64)
    guest.run("restart")
    guest.visit()
    assert guest.member["admission"] == "admitted" and not staged
    row = guest.m.record(HANDLE)
    row["compute"]["guest_kit"] = "unconfirmed"
    guest.m._store(HANDLE, row)
    monkeypatch.setattr(compute_guest, "fetch_before_stop", lambda *a: None)
    guest.run("restart")
    guest.visit()
    assert guest.member["admission"] == "admitted" and staged == [1]


def test_a_route_that_takes_any_key_is_closed_by_the_checks_behind_it(guest):
    guest.any_key = True
    guest.run("restart")
    assert admission.session_available(guest.member)
    old = json.loads(json.dumps(guest.m.record(HANDLE)))["compute"]
    guest.visit()
    assert not admission.session_available(guest.member) and guest.member["admission"] == "incomplete"
    assert "portal" in guest.member["failed_checks"] and "R2" in guest.member["failed_checks"]
    new = json.loads(json.dumps(guest.member))
    found = event_sources.lease_changes(HANDLE, old, new, guest.now)
    assert "lease.checks_failed" in [change[0] for change in found], found
    assert login(guest) != 0
    out, code = admission.connect(guest.m, args_for())
    assert code == 1 and out["ssh_argv"] is None, out


def as_before(guest, out, code):
    """The answer and the record of 0.2.5: the timer does it all."""
    assert code == 0 and out["detail"] == admission.GUEST_RESTARTS and "next_argv" not in out, out
    assert not admission.session_available(guest.member) and "usable_revision" not in guest.member
    assert guest.member["restart"]["requested"] and not (guest.member.get("tickets") or {})
    assert lifecycle.waits_for_admission(guest.member)


def test_another_host_key_is_never_usable(guest):
    guest.shown = keys.identity(guest.m.home, HANDLE[:-1] + "e")
    as_before(guest, *guest.run("restart"))
    guest.visit()
    assert not admission.session_available(guest.member)


@pytest.mark.parametrize("when", ["in the answer of the restart", "right after it"])
def test_another_machine_is_never_usable(guest, monkeypatch, when):
    if when == "right after it":
        real = compute_guest.control

        def control(*args, **options):
            answer = real(*args, **options)
            if args[3] == "restart":
                guest.machine_id = "b" * 32
            return answer

        monkeypatch.setattr(compute_guest, "control", control)
        as_before(guest, *guest.run("restart"))
    else:
        guest.machine_id = "b" * 32
        with pytest.raises(session.Replaced):
            guest.run("restart")
    assert not admission.session_available(guest.member)
    guest.visit()
    assert not admission.session_available(guest.member) and login(guest) != 0


def test_another_portal_is_never_usable(guest, monkeypatch):
    monkeypatch.setattr(session, "origin", lambda *a: "https://another.chatgpt.site")
    as_before(guest, *guest.run("restart"))


def test_a_portal_that_is_away_ends_the_command_in_time_and_as_before(guest):
    guest.portal_open = False
    began = guest.now
    as_before(guest, *guest.run("restart"))
    # What the command did before, one last login and its helper's own last pause.
    assert guest.now - began <= 20 * CALL_COST + admission.BACK_AT_ONCE_S + LOGIN_COST + 8, guest.now - began
    guest.portal_open = True
    guest.until_usable()
    assert login(guest) == 0


def test_a_command_that_is_killed_leaves_the_rest_to_the_timer(guest):
    class Killed(BaseException):
        pass

    def killed():
        raise Killed

    guest.on_login = killed
    with pytest.raises(Killed):
        guest.run("restart")
    guest.on_login = None
    assert guest.member["restart"]["requested"] and not admission.session_available(guest.member)
    guest.until_usable()
    assert guest.member["admission"] == "admitted" and "restart" not in guest.member


def test_nobody_gets_in_while_a_second_command_has_stopped_the_guest(guest):
    guest.run("restart")
    assert admission.session_available(guest.member)
    guest.run("stop")
    assert guest.member["guest_stopped"] and not admission.session_available(guest.member)
    assert login(guest) != 0


def test_a_guest_that_ends_again_is_closed_by_the_next_login(guest):
    guest.run("restart")
    guest.boots()
    guest.now += session.JUST_PROVEN_S + 1  # Until then the relay is opened again, as for every admitted lease.
    assert login(guest) != 0 and not admission.session_available(guest.member)
    guest.until_usable()
    assert guest.member["admission"] == "admitted" and login(guest) == 0


def test_a_timer_of_another_build_admits_it_when_the_proof_is_old(guest, monkeypatch):
    """0.2.5 does not know the route of the command. It reads the record, waits until the proof is due and admits."""
    guest.run("restart")
    monkeypatch.setattr(admission, "early_route", lambda member: None)
    guest.visit()
    guest.now += lifecycle.PROOF_S
    guest.visit()
    assert guest.member["admission"] == "admitted" and "restart" not in guest.member, guest.noted


@pytest.mark.parametrize("end", ["stop", "kill"])
def test_a_stopped_guest_is_usable_after_up_alone(guest, end):
    guest.run(end)
    assert login(guest) != 0
    guest.why = OFF
    out, code = guest.run("up")
    assert code == 0 and admission.session_available(guest.member), (out, guest.member)
    assert "a login works" in out["detail"] and "next_argv" not in out and login(guest) == 0
    guest.visit()
    assert guest.member["admission"] == "admitted" and "restart" not in guest.member, guest.noted


def test_up_of_a_guest_that_runs_changes_nothing(guest):
    before = guest.member.get("admission_revision", 0)
    out, code = guest.run("up")
    assert code == 0 and guest.member["admission"] == "admitted" and "restart" not in guest.member
    assert guest.member.get("admission_revision", 0) == before and not guest.logins


def test_up_of_a_guest_that_was_never_admitted_still_names_the_resume(guest):
    guest.run("stop")
    row = guest.m.record(HANDLE)
    del row["compute"]["admitted_at"]
    guest.m._store(HANDLE, row)
    out, code = guest.run("up")
    assert code == 0 and out["next_argv"][-3:] == ["up", "--resume", HANDLE] and "restart" not in guest.member
    assert not admission.session_available(guest.member)


def test_a_login_with_another_route_waits_for_the_checks_of_that_route(guest, monkeypatch):
    guest.run("restart")
    waited = []
    monkeypatch.setattr(admission.time, "sleep", lambda s: waited.append(s) or guest.visit())
    assert admission.login_row(guest.m, HANDLE)["compute"]["admission"] == "certifying" and not waited
    row = admission.login_row(guest.m, HANDLE, route="platform")
    assert waited and row["compute"]["admission"] == "admitted"


def test_a_helper_with_another_route_waits_for_it_too(guest, monkeypatch, capsys):
    from contextvars import Context

    from dot_bridge import compute_platform

    guest.run("restart")
    dialed = []
    monkeypatch.setattr(
        compute_platform, "dialed", lambda *a, **k: dialed.append(guest.member["admission"]) or "socket"
    )
    monkeypatch.setattr(admission.time, "sleep", lambda s: Context().run(guest.visit))  # Another process.
    code = session.run_proxy(guest.m, HANDLE, "platform")
    assert code == 0 and dialed == ["admitted"], (capsys.readouterr().err, guest.noted, dialed)


def test_a_lease_that_is_bound_to_another_route_waits_for_it(guest):
    row = guest.m.record(HANDLE)
    row["compute"]["route_requested"] = "tailnet"
    guest.m._store(HANDLE, row)
    as_before(guest, *guest.run("restart"))
    assert not guest.logins


def test_a_plain_machine_has_no_early_login_after_a_restart(guest):
    """Only a command of the user opens it. A restart that somebody observed has no `requested`."""
    guest.run("restart")
    member = dict(guest.member)
    assert admission.early_route(member) == "portal"
    assert not admission.early_route({**member, "restart": {"at": 1.0}})
    assert not admission.early_route({**member, "guest_stopped": True})
    assert not admission.early_route({**member, "replaced": {"at": 1.0}})
    assert "usable_route" in admission.PARALLEL
    assert compute_maintenance.PASS_S <= 5


def test_a_guest_command_reads_its_three_proofs_side_by_side(guest, monkeypatch):
    from threading import Barrier

    from dot_bridge import compute_portal

    together = Barrier(3, timeout=20)  # One after the other never gets past it.
    meet = lambda real: lambda *a, **k: (together.wait(), real(*a, **k))[1]  # noqa: E731
    for name in ("proof", "lease_manifest"):
        monkeypatch.setattr(compute_draft, name, meet(getattr(compute_draft, name)))
    monkeypatch.setattr(compute_portal, "host_key_pin", meet(compute_portal.host_key_pin))
    compute_draft.access_of_admitted(guest.m, HANDLE, guest.m.record(HANDLE))
    assert not together.broken


@pytest.mark.parametrize("fault", ["proof", "manifest", "key", "another key"])
def test_a_proof_that_fails_is_decided_one_after_the_other_as_before(guest, monkeypatch, fault):
    from dot_bridge import compute_portal

    def refused(*args, **options):
        raise session.ConfirmedRefusal(f"The {fault} is refused.", code="environment_unverified")

    for module, name, what in (
        (compute_draft, "proof", "proof"),
        (compute_draft, "lease_manifest", "manifest"),
        (compute_portal, "host_key_pin", "key"),
    ):
        if what == fault:
            monkeypatch.setattr(module, name, refused)
    if fault == "another key":
        monkeypatch.setattr(compute_portal, "host_key_pin", lambda *a: "SHA256:another")
    with pytest.raises(session.ConfirmedRefusal) as before:
        compute_draft.access(guest.m, HANDLE, guest.m.record(HANDLE))
    with pytest.raises(session.ConfirmedRefusal) as now:
        guest.run("restart")
    assert str(now.value) == str(before.value) and "restart" not in guest.kit


def test_a_lease_that_is_not_admitted_keeps_the_order_of_its_proofs(guest, monkeypatch):
    row, order = guest.m.record(HANDLE), []
    row["compute"]["admission"] = "incomplete"
    guest.m._store(HANDLE, row)
    monkeypatch.setattr(compute_draft, "access", lambda *a: order.append("access"))
    compute_draft.access_of_admitted(guest.m, HANDLE, guest.m.record(HANDLE))
    assert order == ["access"]


@pytest.mark.parametrize("actions", [["restart"], ["stop", "up"], ["stop", "restart"], ["stop", "kill", "up"]])
def test_a_route_that_took_any_key_is_not_opened_by_another_restart(guest, actions):
    """The last checks refused this route. Only checks that pass open it again, never a command."""
    guest.any_key = True
    guest.run("restart")
    guest.visit()
    assert guest.member["admission"] == "incomplete"
    for action in actions:
        if action == "up":
            guest.why = OFF
        out, _ = guest.run(action)
        assert not admission.session_available(guest.member), action
    assert out["detail"] == admission.GUEST_RESTARTS
    guest.visit()
    assert not admission.session_available(guest.member) and login(guest) != 0
    guest.any_key = False  # Somebody repaired it, and the timer's later checks say so.
    guest.now += 3600
    guest.until_usable()
    assert guest.member["admission"] == "admitted"
    guest.run("restart")
    assert admission.session_available(guest.member)


@pytest.mark.parametrize("actions", [["restart"], ["stop", "up"]])
def test_the_command_starts_a_missing_timer(guest, monkeypatch, actions):
    """Seen live: the timer was off, a login worked, and nobody ever made the other checks."""
    started = []
    monkeypatch.setattr(compute_maintenance, "ensure_for_leases", lambda manager: started.append(manager.home))
    for action in actions:
        assert not started
        guest.run(action)
    assert started == [guest.m.home]


def test_a_look_at_the_lease_closes_nothing(guest):
    """Ninety looks in 21 minutes without a timer, as in the live trial."""
    guest.run("restart")
    revision = guest.member["admission_revision"]
    for _ in range(90):
        guest.now += 14
        out, _ = lifecycle.command(guest.m, "status", HANDLE)
        assert out["state"] == "usable", out
        assert guest.member["admission_revision"] == revision == guest.member["usable_revision"]
    assert login(guest) == 0


@pytest.mark.parametrize("exit_code", [76, 1])
def test_a_look_that_the_kit_refuses_closes_the_route_and_says_so(guest, exit_code):
    guest.run("restart")
    real = guest.m.service.execute.side_effect
    revision = guest.member["admission_revision"]

    def refused(env_id, argv, **kwargs):
        if argv[3:4] == [compute_guest.VERIFY]:
            return {"exit_code": exit_code, "stdout": "", "stderr": "another kit"}
        return real(env_id, argv, **kwargs)

    guest.m.service.execute.side_effect = refused
    for _ in range(3):
        lifecycle.command(guest.m, "status", HANDLE)
        assert "usable_revision" not in guest.member and not admission.session_available(guest.member)
    print("revisions", guest.member["admission_revision"] - revision)
    assert guest.member["admission_revision"] > revision


def test_platform_admission_does_not_reopen_a_refused_portal(guest, monkeypatch):
    guest.any_key = True
    monkeypatch.setattr(
        admission.compute_platform, "certify_instead", lambda *a: {"ok": True, "at": guest.now, "reason": "verified"}
    )
    guest.run("restart")
    guest.visit()
    assert admission.session_admitted(guest.member), guest.noted
    assert not guest.member["routes"]["portal"]["ok"]
    as_before(guest, *guest.run("restart"))


def test_restart_names_the_end_of_quiet_before_the_remaining_checks(guest):
    row = guest.m.record(HANDLE)
    end = guest.now + 6 * 3600
    row["compute"]["quiet_until"] = end
    guest.m._store(HANDLE, row)
    out, _ = guest.run("restart")
    assert lifecycle.utc(end) in out["detail"] and "wrong key" in out["detail"]
    guest.visit()
    assert guest.logins == ["id"]


@pytest.mark.parametrize("action", ["restart", "kill"])
def test_only_an_interrupted_copy_is_reported(guest, action, capsys):
    row = guest.m.record(HANDLE)
    row["compute"]["copy_progress"] = {"interrupted": True}
    guest.m._store(HANDLE, row)
    guest.run(action)
    note = capsys.readouterr().err
    assert "output copy was cut" in note and "last complete copy" in note
    assert ("compute guest up " + HANDLE if action == "kill" else "after the restart") in note
    guest.run(action)
    assert "output copy was cut" not in capsys.readouterr().err


def test_stop_cancels_the_pending_repair(guest):
    guest.run("restart")
    guest.run("stop")
    revision = guest.member["admission_revision"]
    guest.calls = 0
    for _ in range(10):
        guest.visit()
    assert (guest.calls, guest.member["admission_revision"] - revision) == (10, 0)


def test_stop_then_kill_preserves_eligibility(guest):
    guest.run("stop")
    guest.run("kill")
    guest.run("up")
    assert admission.early_route(guest.member) == "portal"


def test_no_persistent_login_or_new_ready_time_during_recheck(guest, monkeypatch):
    from dot_bridge import podssh_login

    guest.run("restart")
    assert not guest.member.get("ready_at")
    monkeypatch.setattr(podssh_login, "backend", lambda *a: "podssh")
    monkeypatch.setattr(podssh_login, "binding", lambda *a: pytest.fail("persistent login"))
    assert podssh_login.run(guest.m, HANDLE, guest.m.record(HANDLE), "portal", args_for()) is None
    guest.visit()
    assert admission.session_admitted(guest.member) and not guest.member.get("ready_at")


@pytest.mark.parametrize("fault", ["legacy", "replaced", "expiry"])
def test_recheck_early_login_guards(guest, monkeypatch, fault):
    original = admission.usable_again

    def attempt(manager, worker, row, seen):
        if fault == "legacy":
            monkeypatch.setattr(compute_draft, "legacy_guest_relay", lambda member: True)
        elif fault == "replaced":
            row["compute"]["replaced"] = {"at": guest.now}
        else:
            apply = admission.AdmissionEvidence.apply

            def expiring(self, *args):
                apply(self, *args)
                return guest.now + 1

            monkeypatch.setattr(admission.AdmissionEvidence, "apply", expiring)
        return original(manager, worker, row, seen)

    monkeypatch.setattr(admission, "usable_again", attempt)
    guest.run("restart")
    assert not admission.session_available(guest.member)
    if fault != "expiry":
        assert not guest.logins
