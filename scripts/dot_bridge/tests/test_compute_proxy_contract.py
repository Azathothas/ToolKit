"""What a client that keeps its connection can rely on: `compute proxy NAME`, its exit codes and its streams."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from conftest import write_auth_json
from portal_peer import Peer, frame, read_frame
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import cli, compute_dial, compute_draft, compute_maintenance, container_lock, env_access
from dot_bridge import compute_admission as admission
from dot_bridge import compute_keys as keys
from dot_bridge import compute_session as session
from dot_bridge.auth import AuthManager
from dot_bridge.errors import AuthError, BridgeError, ValidationError

ORIGIN = "https://lease.chatgpt.site"


@pytest.fixture
def peer():
    opened = []

    def make(*args, **kwargs):
        opened.append(Peer(*args, **kwargs))
        return opened[-1]

    yield make
    for one in opened:
        one.close()


def refusal(status):
    error = ValidationError(f"Refused (HTTP {status}).")
    error.status_code = status
    error.response = SimpleNamespace(status_code=status)
    return error


CONTRACT = [
    # What went wrong, the exit code, the word on the last line of stderr.
    (refusal(429), 75, "portal_busy"),
    (refusal(502), 75, "machine_offline"),
    (httpx.ConnectError("x"), 75, "service_unreachable"),
    (BridgeError("Restarted.", code="lease_restarted"), 75, "lease_restarted"),
    (BridgeError("Busy.", code="lease_busy"), 75, "lease_busy"),
    (refusal(403), 77, "portal_refused"),
    (refusal(404), 77, "portal_missing"),
    (session.Replaced("Replaced.", code="environment_replaced"), 77, "environment_replaced"),
    (BridgeError("Lease admission incomplete.", code="environment_unverified"), 77, "environment_unverified"),
    (AuthError("Sign in again.", code="reauth_required"), 77, "reauth_required"),
    (BridgeError("Unknown guest name.", code="no_active_record"), 78, "no_active_record"),
    (PermissionError(13, "denied"), 78, "local_io"),
]


@pytest.mark.parametrize("entry", ["complete command line", "short way"])
@pytest.mark.parametrize("error, code, word", CONTRACT, ids=[f"{c}-{w}" for _, c, w in CONTRACT])
def test_the_exit_code_says_whether_another_try_can_help(lease, monkeypatch, capfd, error, code, word, entry):  # noqa: F811
    home = str(lease.m.home)
    argv = ["--codex-home", home, "compute", "proxy", "dev"]
    monkeypatch.setattr(session, "proxy", Mock(side_effect=error))
    if entry == "short way":
        monkeypatch.setattr(env_access, "Environments", lambda *a: lease.m)
        assert compute_dial.quick(argv) == code
    else:
        assert cli.main(argv) == code
    out, err = capfd.readouterr()
    last = err.splitlines()[-1]
    assert out == "" and last.startswith(f"dot_bridge compute proxy: {word}: ")
    assert ("Try again." in last) == (code == 75)


def helper_argv(home, peer, *argv):
    """The real process, as OpenSSH or another client starts it."""
    program = [sys.executable, str(Path(__file__).with_name("portal_peer.py")), str(peer.port if peer else 0)]
    return [*program, "--codex-home", str(home), *argv]


def helper(home, *argv, peer=None, stdin=b""):  # noqa: F811
    return subprocess.run(helper_argv(home, peer, *argv), input=stdin, capture_output=True, timeout=60)


def test_the_real_process_writes_only_ssh_bytes_and_ends_as_agreed(tmp_path, peer, standing):
    empty = tmp_path / "home"
    empty.mkdir()
    unknown = helper(empty, "compute", "proxy", "dev")
    assert (unknown.returncode, unknown.stdout) == (78, b"")
    assert unknown.stderr.splitlines()[-1].startswith(b"dot_bridge compute proxy: no_active_record: ")
    missing = helper(tmp_path / "nowhere", "compute", "proxy", "dev")
    assert (missing.returncode, missing.stdout) == (78, b"")
    assert missing.stderr.splitlines()[-1].startswith(b"dot_bridge compute proxy: profile_unavailable: ")
    data = os.urandom(3 << 20) + b"\r\n\x1a\n\0"  # Bytes that a text stream would change.

    def echo(peer, sock):
        left = len(data)
        while left:
            opcode, payload = read_frame(sock)
            if opcode in (0, 2):
                left -= len(payload)
                sock.sendall(frame(2, payload))
        while read_frame(sock)[0] != 8:
            pass
        sock.sendall(frame(8, b"\x03\xe8"))

    home, handle = standing
    portal = peer(echo)
    first = helper(home, "compute", "proxy", handle, peer=portal, stdin=data)
    assert (first.returncode, first.stdout, first.stderr) == (0, data, b"")
    second = helper(home, "--json", "compute", "proxy", handle + ".dbr", peer=portal, stdin=data)
    assert (second.returncode, second.stdout, second.stderr) == (0, data, b"")
    assert portal.logins == 1 and len(portal.upgrades) == 2

    def cut(peer, sock):
        sock.sendall(frame(2, b"SSH-2.0-x\r\n"))

    program = helper_argv(home, peer(cut), "compute", "proxy", handle)
    pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
    with subprocess.Popen(program, **pipes) as client:  # Its stdin stays open: the SSH client is still there.
        assert client.wait(60) == 75 and client.stdout.read() == b"SSH-2.0-x\r\n"
        last = client.stderr.read().splitlines()[-1]
    assert last.startswith(b"dot_bridge compute proxy: connection_lost: ")


@pytest.fixture
def standing(tmp_path):
    """A profile with one admitted lease on this disk, proven just now, and a running lease timer."""
    home = tmp_path / "leased"
    home.mkdir()
    write_auth_json(home, exp=int(time.time()) + 9000)
    asb = SimpleNamespace(auth=AuthManager(home))
    m = env_access.Environments(home, None, asb)
    m.path.parent.mkdir(parents=True)
    keys.identity(home, HANDLE)
    host = keys.identity(home, HANDLE[:-1] + "b")
    keys.pin(home, HANDLE, HANDLE, host)
    with keys.directory(home, HANDLE) as folder, folder.stage("portal-token", b"b" * 64, overwrite=False) as one:
        one[0]()
    slot = container_lock.ContainerLock.compute(container_lock.compute_root(home, asb), "config")
    slot.dir.mkdir(parents=True)
    held = {"session": HANDLE, "worker": HANDLE}
    slot.path.write_text(json.dumps(held))
    context = compute_draft.context(m)
    now = time.time()
    member = {
        **{"schema": compute_draft.SCHEMA, "class": "dot_draft", "generation": HANDLE, "reservation": held},
        **{"publication": {"recipe": "x"}, "context": context, "admission": "admitted", "grant": now + 9000},
        "ttl_seconds": 7200,
        "route_requested": "auto",
        "ssh": {"origin": ORIGIN, "host_key": host, "port": 20480, "boot_id": "boot-1"},
        "routes": {"portal": {"ok": True}},
        "checks": {f"R{i}": {"ok": True} for i in range(1, 9)},
    }
    admission.stamp(member, HANDLE, {"boot_id": "boot-1"})
    member["proof"]["live"] = True
    row = dict(mode="draft", created=1, create_at=now, state="running", account=context["account"], owner=None)
    row.update(
        create_intent=True, environment_config_id="config", environment_id="env", draft_id="draft", compute=member
    )
    m.path.write_text(json.dumps({HANDLE: row}))
    with compute_maintenance.timer_lock(home):
        yield home, HANDLE


def test_the_short_way_leaves_everything_else_to_the_complete_command_line():
    plain = ["--codex-home", "x", "compute", "proxy", "dev"]
    assert compute_dial.recognize(plain).handle == "dev"
    for argv in (
        [*plain, "--host"],
        [*plain, "--route", "rendezvous"],
        [*plain, "-h"],
        [*plain, "--base-url", "x"],
        [*plain, "more"],
        ["compute", "proxy"],
        ["compute", "ssh", "dev", "--", "compute", "proxy", "x"],
        ["compute", "status", "proxy"],
    ):
        assert compute_dial.recognize(argv) is None and compute_dial.quick(argv) is None
