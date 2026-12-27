"""Regressions for the third compute fix round (CMP-38, CMP-39 and CMP-40)."""

from types import SimpleNamespace

import pytest
from filelock import Timeout

from dot_bridge import compute_admission as admission
from dot_bridge import compute_guest_bake as bake
from dot_bridge import compute_session as session
from dot_bridge.errors import BridgeError

HANDLE = "env-" + "c" * 32
MACHINE = "0f" * 16  # a guest machine id


# CMP-38: a new compute configuration is published by `configuration create`; it must carry the guest bake.


def test_cmp38_create_of_a_compute_configuration_takes_the_guest_bake(tmp_path, monkeypatch):
    monkeypatch.setattr(bake, "inputs", lambda _: {"proxy-ca.pem": b"fixture"})
    for name in ("dot-bridge compute", "dot-bridge compute 3"):
        args = SimpleNamespace(guest_inbox=None, configuration_action="create", config_name=name, no_wait=False)
        with bake.requested(args):
            assert bake.desired_digest(), name
    # An operator inbox is accepted on create, as on update.
    args = SimpleNamespace(guest_inbox=tmp_path, configuration_action="create", config_name="dot-bridge compute 3")
    with bake.requested(args):
        assert bake.desired_digest()


def test_cmp38_create_of_a_shared_configuration_never_takes_the_guest_bake(tmp_path, monkeypatch):
    monkeypatch.setattr(bake, "inputs", lambda _: {"proxy-ca.pem": b"fixture"})
    for name in ("dot-bridge cloud worker", None):
        args = SimpleNamespace(guest_inbox=None, configuration_action="create", config_name=name, no_wait=False)
        with bake.requested(args):
            assert bake.desired_digest() is None
        args.guest_inbox = tmp_path
        with pytest.raises(BridgeError), bake.requested(args):
            pytest.fail("entered a bake for a shared configuration")


# CMP-39: stock ssh (compute proxy / known-host) waits for a busy lease lock like compute ssh does.


def _clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(admission.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(admission.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    return now


def test_cmp39_stock_ssh_decision_waits_through_the_timer_lock(monkeypatch):
    now = _clock(monkeypatch)
    replies = iter([Timeout("C:/p/.dot_bridge/env/x.lock"), Timeout("C:/p/.dot_bridge/env/x.lock"), (HANDLE, {})])

    def decide(manager, host, purpose, live):
        now[0] += 30  # each attempt makes a live proof, then waits 30 s for the lock
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(admission, "_authorize", decide)
    assert admission.authorize(object(), HANDLE + ".dbr", purpose="proxy") == (HANDLE, {})


def test_cmp39_a_row_change_after_the_lock_wait_is_retried_too(monkeypatch):
    # Measured live: three lock timeouts (about 40 s each), then the timer stored its tick as it let go and the
    # next decision saw the row change. That must not end the wait as environment_unverified.
    now = _clock(monkeypatch)
    replies = iter([Timeout("x.lock")] * 3 + [admission.LeaseRowChanged("Compute lease changed.")] + [(HANDLE, {})])

    def decide(manager, host, purpose, live):
        now[0] += 40
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(admission, "_authorize", decide)
    with admission.request_deadline(1000.0 + 210):
        assert admission.authorize(object(), HANDLE + ".dbr", purpose="proxy") == (HANDLE, {})


def test_cmp39_a_lock_held_past_the_budget_is_reported_as_lease_busy(monkeypatch):
    now = _clock(monkeypatch)
    calls = []

    def busy(manager, host, purpose, live):
        calls.append(purpose)
        now[0] += 30
        raise Timeout("C:/p/.dot_bridge/env/x.lock")

    monkeypatch.setattr(admission, "_authorize", busy)
    with pytest.raises(BridgeError) as busy_error:
        admission.authorize(object(), HANDLE + ".dbr", purpose="known-host")
    assert busy_error.value.code == "lease_busy" and ".lock" not in str(busy_error.value)
    assert len(calls) > 1 and now[0] - 1000 <= admission.LEASE_BUSY_BUDGET_S + 30
    # The caller's own deadline (the proxy's setup budget) bounds the wait too.
    calls.clear()
    now[0] = 1000.0
    with admission.request_deadline(1000.0 + 30), pytest.raises(BridgeError, match="maintenance timer"):
        admission.authorize(object(), HANDLE + ".dbr", purpose="proxy")
    assert len(calls) == 1


def test_cmp39_proxy_and_known_host_report_lease_busy_on_stderr(monkeypatch, capsys, tmp_path):
    def busy(manager, host, *, purpose):
        raise admission.lease_busy()

    monkeypatch.setattr(admission, "authorize", busy)
    with pytest.raises(BridgeError) as proxy_error:
        session.proxy(SimpleNamespace(home=tmp_path), HANDLE + ".dbr")
    with pytest.raises(BridgeError) as known_error:
        session.known_host(object(), HANDLE + ".dbr")
    assert proxy_error.value.code == known_error.value.code == "lease_busy"
    assert capsys.readouterr().out == ""  # nothing reached the SSH stream


# CMP-40 (measured live): a READY guest lease lost admission while a suite wrote heavily to the guest's root disk.


def _guest(tmp_path, monkeypatch, pin=True):
    from dot_bridge.guest_kit import guest_up

    monkeypatch.setattr(guest_up, "LEASE", tmp_path)
    monkeypatch.setattr(guest_up, "VM", tmp_path / "vm")
    (tmp_path / "allocation.json").write_text('{"name": "guest-1"}')
    if pin:
        (tmp_path / "known_hosts").write_bytes(b"[127.0.0.1]:2022 ssh-ed25519 " + b"A" * 68 + b"\n")
    return guest_up


def test_cmp40_identity_uses_the_first_boot_pin_instead_of_rereading_the_busy_disk(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    guest_up = _guest(tmp_path, monkeypatch)
    monkeypatch.setattr(guest_up, "disk_host_key", lambda: pytest.fail("reread the guest disk image"))
    calls = []

    def ssh(*cmd, **kwargs):
        calls.append(cmd)
        return NS(stdout=MACHINE + "\n")

    monkeypatch.setattr(guest_up, "ssh", ssh)
    seen = guest_up.identity()
    assert seen == {"host_key": "ssh-ed25519 " + "A" * 68, "machine_id": MACHINE, "name": "guest-1"}
    assert len(calls) == 1  # one bounded connection


def test_cmp40_identity_reads_the_disk_only_before_the_first_pin(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    guest_up = _guest(tmp_path, monkeypatch, pin=False)
    key = b"ssh-ed25519 " + b"B" * 68
    monkeypatch.setattr(guest_up, "disk_host_key", lambda: key)
    # The real pin() is POSIX-only (it links a temporary file); record the same line here.
    pins = []
    monkeypatch.setattr(
        guest_up.ssh_client,
        "pin",
        lambda d, k: pins.append(k) or (d / "known_hosts").write_bytes(b"[127.0.0.1]:2022 " + k + b"\n"),
    )
    monkeypatch.setattr(guest_up, "ssh", lambda *c, **k: NS(stdout=MACHINE + "\n"))
    assert guest_up.identity()["host_key"] == key.decode()
    assert pins == [key]
    (tmp_path / "known_hosts").write_bytes(b"[127.0.0.1]:2022 ssh-rsa AAAA\n")
    with pytest.raises(ValueError, match="pin"):
        guest_up.identity()


def _busy_ssh(guest_up, monkeypatch, failure):
    attempts = []

    def run(*argv, **kwargs):
        attempts.append(argv)
        raise failure

    monkeypatch.setattr(guest_up, "run", run)
    monkeypatch.setattr(guest_up.time, "sleep", lambda s: None)
    return attempts


def test_cmp40_a_busy_guest_is_reported_as_busy_not_as_a_changed_or_broken_guest(tmp_path, monkeypatch):
    import subprocess

    guest_up = _guest(tmp_path, monkeypatch)
    banner = subprocess.CalledProcessError(255, ["/usr/bin/ssh"], stderr="Connection timed out during banner exchange")
    attempts = _busy_ssh(guest_up, monkeypatch, banner)
    monkeypatch.setitem(guest_up.PERIODIC, "on", True)
    with pytest.raises(guest_up.GuestBusy, match="did not answer"):
        guest_up.ssh("true")
    assert len(attempts) == guest_up.SSH_TRIES
    assert all(f"ConnectTimeout={guest_up.SSH_CONNECT_S}" in a for a in attempts)
    # A command that runs past its timeout in a busy guest (sync under heavy writeback) is busy as well.
    _busy_ssh(guest_up, monkeypatch, subprocess.TimeoutExpired(["/usr/bin/ssh", "sync"], 30))
    with pytest.raises(guest_up.GuestBusy):
        guest_up.ssh("sync", timeout=30)
    # A refused connection or a failing command is not busy, and a boot keeps its original errors (podnet fallback).
    _busy_ssh(guest_up, monkeypatch, subprocess.CalledProcessError(255, ["/usr/bin/ssh"], stderr="Connection refused"))
    with pytest.raises(subprocess.CalledProcessError):
        guest_up.ssh("true")
    monkeypatch.setitem(guest_up.PERIODIC, "on", False)
    _busy_ssh(guest_up, monkeypatch, banner)
    with pytest.raises(subprocess.CalledProcessError):
        guest_up.ssh("true")


def test_cmp40_periodic_check_of_a_busy_guest_never_restarts_it(tmp_path, monkeypatch):
    import subprocess

    guest_up = _guest(tmp_path, monkeypatch)
    calls = []

    def call(root, action):
        calls.append(action)
        if action == "check":
            guest_up.raise_for({"error": "GuestBusy", "step": "guest trust", "detail": "ssh sync timed out after 30 s"})
        return {"network": action}

    (tmp_path / "settings.json").write_text('{"net":"podnet","size":null,"ram_percent":80,"ca_sha256":"x"}')
    monkeypatch.setattr(guest_up, "call", call)
    monkeypatch.setattr(guest_up, "spawn", lambda _: pytest.fail("respawned a busy guest"))
    args = SimpleNamespace(action="up", net=None, size=None, ca_sha256=None, ram_percent=None)
    with pytest.raises(guest_up.GuestBusy, match="at guest trust"):
        guest_up.lifecycle(tmp_path, args)
    assert calls == ["check"]  # no kill, no passt fallback
    # The egress probe timing out in a busy guest is busy, not a broken router.
    monkeypatch.setitem(guest_up.PERIODIC, "on", True)
    curl = subprocess.CalledProcessError(28, ["/usr/bin/ssh", "curl"], stderr="Operation timed out")
    with pytest.raises(guest_up.GuestBusy, match="egress"):
        guest_up.egress_failure("podnet", curl)
    with pytest.raises(guest_up.PodnetUnavailable):
        guest_up.egress_failure("podnet", subprocess.CalledProcessError(60, ["/usr/bin/ssh", "curl"]))


def test_cmp40_kit_exits_tempfail_for_a_busy_guest(tmp_path, monkeypatch, capsys):
    guest_up = _guest(tmp_path, monkeypatch)
    monkeypatch.setattr(guest_up, "lifecycle", lambda root, args: guest_up.raise_for({"error": "GuestBusy"}))
    with pytest.raises(SystemExit) as stop:
        guest_up.answer(tmp_path, SimpleNamespace(action="ident"), receipt=True)
    assert stop.value.code == guest_up.BUSY_EXIT == 75
    message = capsys.readouterr().err
    assert "guest-up: busy" in message and "Wait 30 seconds and retry" in message
    monkeypatch.setattr(guest_up, "lifecycle", lambda root, args: {"state": "running"})
    assert guest_up.answer(tmp_path, SimpleNamespace(action="ident"), receipt=True)["state"] == "running"


@pytest.mark.parametrize("status", [75, None])
def test_cmp40_busy_or_unfinished_kit_call_is_transient_and_keeps_the_proof(status):
    from unittest.mock import Mock

    from dot_bridge import compute_guest
    from dot_bridge.compute_errors import Outcome, classify_failure

    manager = Mock()
    manager.service.execute.return_value = {"exit_code": status, "stdout": "", "stderr": "guest-up: busy: x"}
    with pytest.raises(BridgeError) as busy:
        compute_guest.execute(manager, {"environment_id": "e"}, ["true"], 5)
    assert classify_failure(busy.value) == Outcome.TRANSIENT and busy.value.code == "cloud_env_busy"
    evidence = admission.AdmissionEvidence.failed({"admission_revision": 3, "grant": 9.0}, busy.value)
    assert not evidence.invalidates and not evidence.definitive
    # A real kit failure (a changed kit or identity) is still a definitive refusal.
    manager.service.execute.return_value = {"exit_code": 1, "stderr": "ValueError: guest kit changed"}
    with pytest.raises(BridgeError) as refused:
        compute_guest.execute(manager, {"environment_id": "e"}, ["true"], 5)
    assert classify_failure(refused.value) == Outcome.REFUSED


def test_cmp40_timer_backs_off_from_a_busy_guest_and_stays_live(monkeypatch):
    from unittest.mock import Mock

    from dot_bridge import compute_lifecycle as life

    row = {"compute": {"timer": {"last_tick": 1.0, "next_due": 2.0}}}
    manager = Mock()
    monkeypatch.setattr(life, "local", lambda *a, **kw: None)
    monkeypatch.setattr(life.time, "time", lambda: 1000.0)
    life.busy_tick(manager, HANDLE, row)
    assert row["compute"]["timer"] == {"last_tick": 1000.0, "next_due": 1000.0 + life.RECHECK_S}
    manager._store.assert_called_once_with(HANDLE, row)
    # It never replaces the failure being reported.
    manager._store.side_effect = OSError("disk full")
    life.busy_tick(manager, HANDLE, row)


def test_cmp40_a_full_supervisor_queue_is_busy_not_a_failure(tmp_path, monkeypatch):
    # Measured: while one ident waited on the disk, every further kit call failed with
    # "BlockingIOError: [Errno 11] Resource temporarily unavailable" and each one advanced the admission revision.
    guest_up = _guest(tmp_path, monkeypatch)
    attempts = []

    class Queue:
        def __init__(self, *a):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def settimeout(self, value):
            pass

        def connect(self, path):
            attempts.append(path)
            raise BlockingIOError(11, "Resource temporarily unavailable")

    now = [0.0]
    monkeypatch.setattr(guest_up.socket, "socket", Queue)
    monkeypatch.setattr(guest_up.socket, "AF_UNIX", 1, raising=False)
    with pytest.raises(guest_up.GuestBusy, match="another request"):
        guest_up.call(tmp_path, "ident", clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
    assert len(attempts) > 1 and now[0] >= guest_up.SUPERVISOR_QUEUE_S
