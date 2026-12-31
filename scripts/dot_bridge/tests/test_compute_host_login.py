# SPDX-License-Identifier: 0BSD
"""Container admission with timed authority reads and a simulated SSH transport."""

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

    for module, attr, name in [
        (draft, "proof", "proof"),
        (admission, "proof", "proof"),
        (draft, "lease_manifest", "manifest"),
        (compute_portal, "host_key_pin", "pin"),
        (session, "identity", "identity"),
        (session, "origin", "origin"),
        (admission.compute_lifecycle, "grant_deadline", "grant"),
    ]:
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
        events=events,
        delays=delays,
        values=values,
        tokens=tokens,
        login=lambda: admission.connect(manager, args),
    )


def test_container_login_calls_and_time(host):
    host.delays.update(dict.fromkeys([*host.values, "probe", "command"], 0.05))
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
    assert sorted(cold[:-1]) == sorted(host.values) and cold[-1] == "command"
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
