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


# CMP-38: a new compute configuration is published by `cloudenv create`; it must carry the guest bake.


def test_cmp38_create_of_a_compute_configuration_takes_the_guest_bake(tmp_path, monkeypatch):
    monkeypatch.setattr(bake, "inputs", lambda _: {"proxy-ca.pem": b"fixture"})
    for name in ("dot-bridge compute", "dot-bridge compute 3"):
        args = SimpleNamespace(guest_inbox=None, cloudenv_verb="create", config_name=name, no_wait=False)
        with bake.requested(args):
            assert bake.desired_digest(), name
    # An operator inbox is accepted on create, as on update.
    args = SimpleNamespace(guest_inbox=tmp_path, cloudenv_verb="create", config_name="dot-bridge compute 3")
    with bake.requested(args):
        assert bake.desired_digest()


def test_cmp38_create_of_a_shared_configuration_never_takes_the_guest_bake(tmp_path, monkeypatch):
    monkeypatch.setattr(bake, "inputs", lambda _: {"proxy-ca.pem": b"fixture"})
    for name in ("dot-bridge cloud worker", None):
        args = SimpleNamespace(guest_inbox=None, cloudenv_verb="create", config_name=name, no_wait=False)
        with bake.requested(args):
            assert bake.desired_digest() is None
        args.guest_inbox = tmp_path
        with pytest.raises(BridgeError), bake.requested(args):
            pytest.fail("entered a bake for a shared configuration")


# CMP-38 (measured live): the lease's manifest check failed because the bake recorded the files of a tree reached
# through a symlinked directory under one name (~/.local/opt/go-1.27.5/...) and the restored snapshot listed the
# other name first (~/.local/opt/go/...). The approved program is unchanged; verification no longer depends on order.

STUB_MANIFEST = r"""
import hashlib,json,os,sys
system_program, mode, relay_pin = sys.argv[1:4]
data = open(os.environ["STUB_MARKER"], "rb").read()
if mode == "verify" and hashlib.sha256(data).hexdigest() != sys.argv[4]:
    sys.exit("compute manifest mismatch")
expected_files = json.loads(data)["files"]
files = json.load(open(os.environ["STUB_FILES"]))
if mode == "verify" and expected_files != files:
    sys.exit("compute manifest mismatch")
print(hashlib.sha256(data).hexdigest())
"""

GO = "/srv/guest/.local/opt/"


def _entry(path, target, digest="d1"):
    return [target, digest, path, None, 33261, 1000, 1000]


BAKED = {
    GO + "go-1.27.5/bin/go": _entry(GO + "go-1.27.5/bin/go", GO + "go-1.27.5/bin/go"),
    GO + "go": [GO + "go-1.27.5", None, GO + "go", "go-1.27.5"],
    "tmux": _entry("/usr/bin/tmux", "/usr/bin/tmux", "t1"),
    "uml/setup.sh": _entry("/workspace/compute-guest-in/setup.sh", "/workspace/compute-guest-in/setup.sh", "s1"),
}
RESTORED = {
    GO + "go/bin/go": _entry(GO + "go/bin/go", GO + "go-1.27.5/bin/go"),
    GO + "go": BAKED[GO + "go"],
    "tmux": BAKED["tmux"],
    "uml/setup.sh": BAKED["uml/setup.sh"],
}


def _container(tmp_path, monkeypatch, files):
    """A lease container that runs the manifest call locally, with a stub in place of compute-manifest.py."""
    import hashlib
    import json
    import os
    import subprocess
    import sys

    from dot_bridge import cloud_worker_env as cwe

    marker = tmp_path / "marker.json"
    marker.write_bytes(json.dumps({"files": BAKED}, sort_keys=True).encode())
    (tmp_path / "files.json").write_text(json.dumps(files))
    monkeypatch.setenv("STUB_MARKER", str(marker))
    monkeypatch.setenv("STUB_FILES", str(tmp_path / "files.json"))
    approved = cwe._read_text(cwe.SOURCE_DIR / "compute-manifest.py")
    calls = []

    def execute(environment_id, argv, **_kw):
        calls.append(argv)
        program = [STUB_MANIFEST if part == approved else part for part in argv[4:]]
        done = subprocess.run([sys.executable, "-I", "-c", *program], capture_output=True, text=True, env=os.environ)
        return {"exit_code": done.returncode, "stdout": done.stdout, "stderr": done.stderr}

    env = SimpleNamespace(execute=execute, calls=calls)
    return env, hashlib.sha256(marker.read_bytes()).hexdigest()


def test_cmp38_lease_manifest_check_does_not_depend_on_directory_order(tmp_path, monkeypatch):
    from dot_bridge import cloud_worker_env as cwe

    env, digest = _container(tmp_path, monkeypatch, RESTORED)
    assert cwe.guest_manifest(env, "env", expected=digest) == digest


@pytest.mark.parametrize(
    "change",
    [
        {GO + "go/bin/go": _entry(GO + "go/bin/go", GO + "go-1.27.5/bin/go", "other bytes")},
        {"tmux": _entry("/usr/bin/tmux", "/srv/guest/.local/bin/tmux", "t1")},
        {GO + "go/bin/gofmt": _entry(GO + "go/bin/gofmt", GO + "go-1.27.5/bin/gofmt")},
    ],
    ids=["changed-bytes", "redirected-tool", "extra-file"],
)
def test_cmp38_order_independent_check_still_refuses_real_changes(tmp_path, monkeypatch, change):
    from dot_bridge import cloud_worker_env as cwe

    env, digest = _container(tmp_path, monkeypatch, {**RESTORED, **change})
    with pytest.raises(cwe.CloudEnvConfigError, match="manifest verification failed") as refusal:
        cwe.guest_manifest(env, "env", expected=digest)
    # The refusal names what changed, by installation directory, without digests.
    assert "Changed since the bake:" in str(refusal.value) and "other bytes" not in str(refusal.value)


# CMP-39: stock ssh (compute proxy / known-host) waits for a busy lease lock like compute ssh does.


def _clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(admission.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(admission.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    return now


def test_cmp39_stock_ssh_decision_waits_through_the_timer_lock(monkeypatch):
    now = _clock(monkeypatch)
    replies = iter([Timeout("C:/p/.dot_bridge/env/x.lock"), Timeout("C:/p/.dot_bridge/env/x.lock"), (HANDLE, {})])

    def decide(manager, host, purpose):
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

    def decide(manager, host, purpose):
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

    def busy(manager, host, purpose):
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


def test_cmp39_proxy_and_known_host_report_lease_busy_on_stderr(monkeypatch, capsys):
    def busy(manager, host, *, purpose):
        raise admission.lease_busy()

    monkeypatch.setattr(admission, "authorize", busy)
    with pytest.raises(BridgeError) as proxy_error:
        session.proxy(object(), HANDLE + ".dbr")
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
        return NS(stdout=MACHINE + "\nguest-1\n")

    monkeypatch.setattr(guest_up, "ssh", ssh)
    seen = guest_up.identity()
    assert seen == {"host_key": "ssh-ed25519 " + "A" * 68, "machine_id": MACHINE, "name": "guest-1"}
    assert len(calls) == 1  # one bounded connection for machine id and host name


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
    monkeypatch.setattr(guest_up, "ssh", lambda *c, **k: NS(stdout=MACHINE + " guest-1"))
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
    assert "guest-up: busy" in capsys.readouterr().err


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
