# SPDX-License-Identifier: 0BSD
"""Container admission with timed authority reads and a simulated SSH transport."""

import json
import time
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_routes import args_for, with_pin
from dot_bridge import compute_admission as admission, compute_draft as draft, compute_keys, compute_portal
from dot_bridge import compute_session as session, podssh_login
from dot_bridge.errors import BridgeError


@pytest.fixture
def host(lease, monkeypatch):  # noqa: F811
    manager = lease.m
    row, _ = with_pin(lease)
    member = row["compute"]
    key = compute_keys.identity(manager.home, HANDLE[:-1] + "d")
    compute_keys.pin(manager.home, HANDLE, HANDLE + "-host", key)
    member.update(host_ssh=dict(host_key=key, port=2022, boot_id="container-boot"), guest_options={})
    manager._store(HANDLE, row)
    delays, events, tokens = {}, [], []
    values = dict(
        proof=None,
        manifest=None,
        pin=member["portal_host_key"],
        identity={},
        origin=member["ssh"]["origin"],
        grant=member["grant"],
    )

    def call(name):
        def run(*args, **kwargs):
            events.append((name, time.monotonic()))
            time.sleep(delays.get(name, 0))
            result = values[name]
            if isinstance(result, Exception):
                raise result
            return result

        return run

    originals = []
    for module, attr, name in [
        (draft, "proof", "proof"),
        (admission, "proof", "proof"),
        (draft, "lease_manifest", "manifest"),
        (compute_portal, "host_key_pin", "pin"),
        (session, "identity", "identity"),
        (session, "origin", "origin"),
        (admission.compute_lifecycle, "grant_deadline", "grant"),
    ]:
        originals.append((module, attr, getattr(module, attr)))
        monkeypatch.setattr(module, attr, call(name))

    def ssh(manager, worker, row, route, command, **kwargs):
        name = "probe" if command == ["id", "-un"] else "command"
        session.ssh_invocation(manager, worker, row, route, command, host_plane=True)
        tokens.append(session._TICKET.get())
        with monkeypatch.context() as mp:
            mp.setenv(session.TICKET_ENV, tokens[-1])
            admission.authorize(manager, worker, purpose="host-proxy")
        events.append((name, time.monotonic()))
        time.sleep(delays.get(name, 0))
        return SimpleNamespace(returncode=0, stdout=b"agent")

    monkeypatch.setattr(session, "ssh", ssh)
    monkeypatch.setattr(podssh_login, "run", lambda *a, **kw: None)
    args = args_for()
    args.ssh_target = "container"
    return SimpleNamespace(
        manager=manager,
        args=args,
        originals=originals,
        events=events,
        delays=delays,
        values=values,
        tokens=tokens,
        login=lambda: admission.connect(manager, args),
    )


def test_container_login_calls_and_time(host, lease, monkeypatch):  # noqa: F811
    # Use the real ownership, manifest, listener, portal and grant readers. Delay each service method at its boundary.
    for module, name, original in host.originals:
        monkeypatch.setattr(module, name, original)
    member = lease.m.record(HANDLE)["compute"]
    endpoint = member["host_ssh"]
    observations = dict(
        daemon=True,
        complete_tables=True,
        lease_listening=True,
        lease_loopback_only=True,
        lease_socket_owned=True,
        port=endpoint["port"],
        boot_id=endpoint["boot_id"],
        host_fingerprint=compute_keys.fingerprint(endpoint["host_key"]),
        penalty_exempt=[",".join(sorted(session.EXEMPT))],
    )
    service_calls = [
        "list_computers",
        "status",
        "READ_ONBOARDING",
        "manifest",
        "platform_key",
        "listener",
        "ListPortals",
        "ReadEnvironmentSpec",
    ]
    host.delays.update(dict.fromkeys([*service_calls, "probe", "command"], 0.05))

    def record(name):
        host.events.append((name, time.monotonic()))
        time.sleep(host.delays[name])

    def response(name, value):
        def read(*args, **kwargs):
            record(name)
            return value

        return read

    lease.backend.list_computers.side_effect = response("list_computers", {"items": []})
    lease.m.service.status.side_effect = response("status", lease.m.service.status.return_value)
    lease.service._call.side_effect = response("READ_ONBOARDING", lease.reply)
    fixture_execute = lease.m.service.execute.side_effect

    def execute(env, argv, **kwargs):
        if session.GUEST_IDENTITY in argv:
            record("listener")
            return {"exit_code": 0, "stdout": json.dumps(observations)}
        record("platform_key" if argv[0] == "/bin/cat" else "manifest")
        return fixture_execute(env, argv, **kwargs)

    lease.m.service.execute.side_effect = execute

    def unary(method, request, **kwargs):
        name = method.rsplit("/", 1)[-1]
        record(name)
        if name == "ListPortals":
            return dict(
                portals=dict(
                    values=[
                        dict(
                            container_port=8080,
                            protocol="PORTAL_PROTOCOL_HTTP",
                            access=dict(scope="PORTAL_SCOPE_OWNER"),
                            url=member["ssh"]["origin"],
                        )
                    ]
                )
            )
        assert name == "ReadEnvironmentSpec"
        return dict(
            spec=dict(lease_expires_at=dict(seconds=int(member["grant"])), install_script=lease.cfg["install_script"])
        )

    lease.m.asb.unary.side_effect = unary
    runs = []
    for mode in ("cold", "standing"):
        host.events.clear()
        start = time.monotonic()
        result = host.login()
        elapsed = time.monotonic() - start
        calls = [name for name, _ in host.events]
        print(f"{mode} {elapsed:.3f}s: {calls}")
        assert result == (None, 0), result
        runs.append(calls)
    cold, warm = runs
    assert sorted(cold[:-1]) == sorted(service_calls) and cold[-1] == "command"
    assert warm == ["command"]


def test_host_ticket_is_spent(host, monkeypatch):
    assert host.login() == (None, 0)
    monkeypatch.setenv(session.TICKET_ENV, host.tokens[-1])
    with pytest.raises(BridgeError, match="ticket"):
        admission.authorize(host.manager, HANDLE, purpose="host-proxy")


@pytest.mark.parametrize("change", ["replaced", "restart", "pin", "grant"])
def test_standing_container_refuses_change(host, change):
    assert host.login() == (None, 0)
    row = host.manager.record(HANDLE)
    member = row["compute"]
    if change in ("replaced", "restart"):
        member[change] = {"at": time.time()}
    elif change == "pin":
        member["host_ssh"]["host_key"] = compute_keys.identity(host.manager.home, HANDLE[:-1] + "e")
    else:
        member["grant"] = time.time() + 1
    host.manager._store(HANDLE, row)
    host.events.clear()
    assert host.login()[1] != 0
    assert "command" not in [name for name, _ in host.events]


def test_plan_probes_the_container(host):
    host.args.as_json = True
    assert host.login()[1] == 0
    assert [name for name, _ in host.events][-1] == "probe"


def test_command_is_never_replayed_after_dispatch(host, monkeypatch):
    sent = []

    def disconnected(*args, **kwargs):
        sent.append(args[4])
        raise admission.LeaseRowChanged("Row moved after dispatch")

    monkeypatch.setattr(session, "ssh", disconnected)
    report, code = host.login()
    assert code and report["reason"] == "command_outcome_unknown"
    assert sent == [host.args.remote_command]


def test_host_reads_overlap(host, monkeypatch):
    import threading

    barrier = threading.Barrier(6, timeout=5)

    def overlap(original):
        def read(*args, **kwargs):
            barrier.wait()
            return original(*args, **kwargs)

        return read

    for module, name in [
        (admission, "proof"),
        (draft, "lease_manifest"),
        (compute_portal, "host_key_pin"),
        (session, "identity"),
        (session, "origin"),
        (admission.compute_lifecycle, "grant_deadline"),
    ]:
        monkeypatch.setattr(module, name, overlap(getattr(module, name)))
    assert host.login() == (None, 0)


def test_failed_host_dial_records_live_replacement_before_retry(host):
    assert host.login() == (None, 0)
    row = host.manager.record(HANDLE)
    host.values["identity"] = session.replacement(["host_key"])
    attempts = []

    def refused():
        attempts.append(1)
        raise BridgeError("Portal refused", code="environment_unverified")

    with pytest.raises(session.Replaced):
        session.dial(host.manager, HANDLE, row, refused, time.monotonic() + 5, None, host_plane=True)
    assert attempts == [1] and host.manager.record(HANDLE)["compute"]["replaced"]


def test_host_ticket_cannot_be_reused_while_command_runs(host, monkeypatch):
    login = session.ssh

    def active(*args, **kwargs):
        result = login(*args, **kwargs)
        with monkeypatch.context() as mp:
            mp.setenv(session.TICKET_ENV, host.tokens[-1])
            with pytest.raises(BridgeError, match="ticket"):
                admission.authorize(host.manager, HANDLE, purpose="host-proxy")
        return result

    monkeypatch.setattr(session, "ssh", active)
    assert host.login() == (None, 0)


GUEST_DOWN = {
    "restart-seen": {"restart": {"at": 1.0, "reason": "restarted", "changed": ["listener"]}},
    "restart-asked-for": {"restart": {"at": 1.0, "reason": "restarted", "requested": True}},
    "restart-found-by-the-timer": {"restart": {"at": 1.0, "reason": "restarted"}, "guest_repair_pending": True},
    "container-recorded-again": {"restart": {"at": 1.0, "changed": ["boot_id"], "container": True}},
    "waits-for-its-repair": {"guest_repair_pending": True, "admission": "certifying", "admitted_at": 1.0},
    "stopped-by-hand": {"guest_stopped": True},
    "admission-incomplete": {"admission": "incomplete", "admitted_at": 1.0, "checks": {}},
    "guest-certifies": {"admission": "certifying", "admitted_at": 1.0, "recovery_certifying": True},
}


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("state", GUEST_DOWN)
def test_the_container_is_the_way_in_while_the_guest_is_down(host, state, as_json):
    row = host.manager.record(HANDLE)
    row["compute"].update(GUEST_DOWN[state])
    host.manager._store(HANDLE, row)
    host.args.as_json = as_json
    report, code = host.login()
    assert code == 0, report
    # Stock ssh asks without a ticket.
    host.args.as_json = False
    assert admission.authorize(host.manager, HANDLE, purpose="host-proxy")[0] == HANDLE


def guest_changes(host, what):
    """What the timer stores when it meets a guest that is down, restarted, or not certified."""
    row = host.manager.record(HANDLE)
    member = row["compute"]
    if what == "restarted":
        exc = session.Restarted("", code="lease_restarted", details={"reason": "restarted", "changed": ["listener"]})
    else:
        exc = admission.ConfirmedRefusal("", code="environment_unverified", details={"reason": what})
    admission.AdmissionEvidence.failed(member, exc).apply(host.manager, HANDLE, row)
    if what == "guest_listener_changed":
        member["ssh"] = {**member["ssh"], "pid": 4711, "birth": "12"}
    host.manager._store(HANDLE, row)
    return member


@pytest.mark.parametrize("what", ["restarted", "guest_unavailable", "guest_listener_changed"])
def test_a_guest_that_goes_down_ends_no_container_login(host, monkeypatch, what):
    assert host.login() == (None, 0)
    old = host.manager.record(HANDLE)
    name = podssh_login.binding(host.manager.home, HANDLE, old, "portal", True)[0]
    login = session.ssh

    def meanwhile(*args, **kwargs):  # Between the ticket of the login and its use.
        assert guest_changes(host, what)["host_proof"]
        return login(*args, **kwargs)

    monkeypatch.setattr(session, "ssh", meanwhile)
    host.events.clear()
    assert host.login() == (None, 0)
    assert [event for event, _ in host.events] == ["command"]
    row = host.manager.record(HANDLE)
    assert admission.standing_host_proof(row["compute"]) and not admission.standing_proof(row["compute"], HANDLE)
    assert podssh_login.binding(host.manager.home, HANDLE, row, "portal", True)[0] == name


@pytest.mark.parametrize("what", ["boot_id", "platform_key", "server", "replaced"])
def test_a_container_that_restarted_or_changed_is_refused(host, what):
    assert host.login() == (None, 0)
    guest_changes(host, "restarted")  # Its note is there already, and it must not hide the one of the container.
    row = host.manager.record(HANDLE)
    if what == "replaced":
        exc = session.replacement(["host_key"])
    else:
        details = {"reason": "restarted", "changed": [what]}
        if what == "server":
            details = {"reason": session.LISTENER_ENDED, "changed": ["listener"]}
        exc = session.Restarted("The container restarted.", code="lease_restarted", details=details)
    host.values["identity"] = exc
    admission.AdmissionEvidence.failed(row["compute"], exc).apply(host.manager, HANDLE, row)
    member = host.manager.record(HANDLE)["compute"]
    assert not admission.standing_host_proof(member)
    host.events.clear()
    assert host.login()[1] != 0
    assert "command" not in [name for name, _ in host.events]


def test_a_stale_copy_of_the_record_brings_no_container_proof_back(host):
    assert host.login() == (None, 0)
    stale = host.manager.record(HANDLE)
    row = host.manager.record(HANDLE)
    exc = session.Restarted("", code="lease_restarted", details={"reason": "restarted", "changed": ["boot_id"]})
    admission.AdmissionEvidence.failed(row["compute"], exc).apply(host.manager, HANDLE, row)
    stale["compute"]["timer"] = {"last_tick": time.time()}
    stale["compute"]["host_proof"] = {**stale["compute"]["host_proof"], "wall": time.time()}
    host.manager._store(HANDLE, stale)
    assert not admission.standing_host_proof(host.manager.record(HANDLE)["compute"])
