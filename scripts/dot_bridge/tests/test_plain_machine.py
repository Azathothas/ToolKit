"""A plain machine belongs to its user, and the bridge starts its own programs there again."""

import json
import subprocess
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_routes import args_for, guest_remote, synced_clock  # noqa: F401
from test_guest_ownership import nothing_works
from test_lease_repair import machine  # noqa: F401

from dot_bridge import compute_admission as admission
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session
from dot_bridge.errors import BridgeError

REAL_CHECKS, REAL_IDENTITY = admission.guest_checks, session.identity
NEW = {"admission": "certifying", "checks_completed_at": 0}


def with_tools(machine, monkeypatch, missing=(), **replies):  # noqa: F811
    """The real checks of the machine's inside. `missing`: what its user removed."""
    names = admission.R4_TOOLS + admission.R5_TOOLS
    tools = {n: {} if n in missing else {"attested": True, "ran": True, "version": True} for n in names}
    replies = {"inventory": json.dumps({"manifest": True, "tools": tools}), **replies}
    monkeypatch.setattr(admission, "remote", replies.get("remote") or guest_remote(replies, {}))
    monkeypatch.setattr(admission, "guest_checks", REAL_CHECKS)
    attached = subprocess.CompletedProcess([], 0, b"[detached]", b"")
    monkeypatch.setattr(session, "ssh", lambda *a, **k: attached)


def test_a_machine_without_gh_is_admitted_again_after_a_restart(machine, monkeypatch):  # noqa: F811
    with_tools(machine, monkeypatch, missing=("gh",))
    machine.restart("boot-2")
    assert not machine.visit()
    out, code = lifecycle.command(machine.m, "status", HANDLE)
    assert code == 0 and out["state"] == "ready" and out["restarted"]["count"] == 1, out
    assert out["advice"] == ["tools: Missing or not usable on the machine: gh. The lease works without them."]
    assert out["tool_checks"]["gh"]["ok"] is False and out["tool_checks"]["git"]["ok"] is True
    assert "restart" not in machine.compute() and admission.connect(machine.m, args_for()) == (None, 0)


def test_a_used_machine_without_any_tool_is_admitted_again(machine, monkeypatch):  # noqa: F811
    with_tools(machine, monkeypatch, remote=nothing_works)
    machine.restart("boot-2")
    assert not machine.visit()
    out, code = lifecycle.command(machine.m, "status", HANDLE)
    assert code == 0 and out["state"] == "ready", out
    assert {line.partition(":")[0] for line in out["advice"]} == {"attach", "tools", "network", "rootbox"}
    assert set(out["core_checks"]) == {"R1", "R2", "R8"}


@pytest.mark.parametrize(
    "missing,curl,admitted", [(("gh", "tmux", "rg"), "200 200", True), ((), "000 000", False)], ids=["tools", "network"]
)
def test_a_new_machine_needs_its_network_but_no_tool(machine, monkeypatch, missing, curl, admitted):  # noqa: F811
    with_tools(machine, monkeypatch, missing=missing, curl=curl)
    monkeypatch.setattr(admission, "live_proof", lambda *a: (dict(machine.seen), machine.compute()["grant"]))
    row = machine.m.record(HANDLE)
    row["compute"].update(NEW)
    machine.m._store(HANDLE, row)
    admission.certification(machine.m, HANDLE, row)
    row["compute"]["timer"] = {"last_tick": admission.time.time()}
    machine.m._store(HANDLE, row)
    row = admission.commit(machine.m, HANDLE, machine.m.record(HANDLE))
    out = admission.derive(machine.m, HANDLE, row)
    assert (row["compute"]["admission"] == "admitted") == admitted and (out["state"] == "ready") == admitted, out
    if not admitted:
        assert "R6" in out["detail"] and out["ssh_argv"] is None


def test_attach_says_that_tmux_is_missing(machine, monkeypatch):  # noqa: F811
    ran = []
    monkeypatch.setattr(session, "ssh", lambda *a, **k: ran.append(a[4]) or subprocess.CompletedProcess([], 127))
    assert admission.connect(machine.m, args_for("attach", ())) == (None, 127)
    assert ran[0][:2] == ["sh", "-c"] and "new-session -d -s main" in ran[0][2]
    assert ran[0][-1] == "Attach needs tmux on the machine. compute ssh works without it."


# --- the bridge's own SSH server ended, the machine did not -----------------------------------------------


@pytest.fixture
def server(machine, monkeypatch):  # noqa: F811
    """The machine's SSH server can end. The bridge's start program brings it back as another process."""
    alive = dict(
        daemon=True,
        complete_tables=True,
        lease_listening=True,
        lease_loopback_only=True,
        lease_socket_owned=True,
        port=20480,
        penalty_exempt=["127.0.0.1/32,::1/128"],
    )
    machine.seen.update(alive)
    shell, started = session.shell, []

    def run(manager, row, argv):
        if argv[2:3] == [session.START]:
            if machine.seen["lease_listening"] and not machine.seen["daemon"]:
                raise BridgeError("Lease guest operation refused.", code="environment_unverified")  # port in use
            started.append(argv)
            machine.seen.update(alive, pid=99, birth="later")
        if argv[3:4] == [session.END_RELAY]:
            started.append("relay ended")
        return shell(manager, row, argv)

    monkeypatch.setattr(session, "shell", run)
    monkeypatch.setattr(session, "identity", REAL_IDENTITY)
    monkeypatch.setattr(session, "read_identity", lambda *a: dict(machine.seen))
    monkeypatch.setattr(admission, "wait_for_timer", lambda m, w, timer: machine.visit() or m.record(w))
    machine.started = started
    machine.die = lambda **seen: machine.seen.update(
        {"daemon": False, "complete_tables": False, "lease_listening": False, "lease_socket_owned": False, **seen}
    )
    return machine


def test_resume_starts_a_dead_server_on_the_same_machine(server):
    server.die()
    out, code = admission.connect(server.m, args_for())
    assert code == 1 and out["reason"] == "lease_restarted" and "SSH server ended" in out["detail"], out
    out, code = admission.launch(server.m, SimpleNamespace(resume=HANDLE, config_name=None))
    saved = server.compute()
    assert code == 0 and out["state"] == "ready", out
    assert (saved["ssh"]["pid"], saved["ssh"]["birth"], saved["ssh"]["port"]) == (99, "later", 20480)
    assert server.started[-1] == "relay ended" and saved["ssh"]["origin"]  # its portal was opened again
    assert saved["server_restarted"]["count"] == 1 and "restarted" not in saved and "restart" not in saved
    assert admission.connect(server.m, args_for()) == (None, 0)


def test_the_timer_starts_a_dead_server_without_a_command(server):
    server.die()
    out, _ = lifecycle.command(server.m, "status", HANDLE)
    assert out["reason"] == "lease_restarted" and "SSH server ended. The machine did not restart" in out["detail"], out
    assert not server.visit()
    out, code = lifecycle.command(server.m, "status", HANDLE)
    assert code == 0 and out["state"] == "ready" and server.compute()["ssh"]["pid"] == 99, out


@pytest.mark.parametrize(
    "found",
    [
        {"workspace": "cd" * 16},
        {"workspace": None},
        {"host_fingerprint": "SHA256:other"},
        {"lease_listening": True},  # something else took the port
    ],
)
def test_another_machine_is_never_started_again(server, found):
    server.die(**found)
    before = server.compute()["ssh"]
    out, code = admission.launch(server.m, SimpleNamespace(resume=HANDLE, config_name=None))
    assert code == 1 and out["ssh_argv"] is None, out
    assert server.compute()["ssh"] == before


def test_a_start_that_finds_another_key_or_workspace_is_refused(server, monkeypatch):
    """The proof before the start says nothing about what answers after it."""
    server.die()
    shell = session.shell

    def replaced(manager, row, argv):
        reply = shell(manager, row, argv)
        if argv[2:3] == [session.START]:
            server.seen.update(workspace="cd" * 16)
        return reply

    monkeypatch.setattr(session, "shell", replaced)
    out, code = admission.launch(server.m, SimpleNamespace(resume=HANDLE, config_name=None))
    assert code == 1 and out["detail"].startswith("Lease SSH identity changed. compute status "), out
