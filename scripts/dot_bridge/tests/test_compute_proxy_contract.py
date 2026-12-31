"""What a client that keeps its connection can rely on: `compute proxy NAME`, its exit codes and its streams."""

import asyncio
import importlib.util
import json
import logging
import os
import re
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from conftest import write_auth_json
from portal_peer import Peer, frame, read_frame
from ports import free_port as closed_port
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import (
    cli,
    compute_ask,
    compute_dial,
    compute_draft,
    compute_maintenance,
    compute_rendezvous,
    compute_socket,
    compute_spare,
    container_lock,
    env_access,
    renewal,
)
from dot_bridge import compute_admission as admission
from dot_bridge import compute_keys as keys
from dot_bridge import compute_session as session
from dot_bridge.auth import AuthManager
from dot_bridge.compute_spare import start as start_helper
from dot_bridge.errors import AuthError, BridgeError, ValidationError
from dot_bridge.profile_paths import make_directory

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
        handlers = logging.getLogger().handlers.copy()
        assert compute_dial.quick(argv) == code
        assert logging.getLogger().handlers == handlers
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


@pytest.mark.skipif(os.name == "nt", reason="A new Windows process group ignores Ctrl-C.")
def test_ctrl_c_ends_the_helper_without_a_traceback(standing, peer):
    """As in a terminal: the signal reaches the helper beside OpenSSH."""
    portal = peer(lambda peer, sock: (sock.sendall(frame(2, b"SSH-2.0-x\r\n")), peer.stop.wait(30)))
    pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
    program = helper_argv(standing[0], portal, "compute", "proxy", standing[1])
    # A background test runner may inherit SIG_IGN from its shell. A foreground terminal starts the helper
    # with SIGINT enabled. Caught signals revert to their default disposition on exec.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        client = subprocess.Popen(program, **pipes, start_new_session=True)
    finally:
        signal.signal(signal.SIGINT, previous)
    with client:
        assert client.stdout.readline() == b"SSH-2.0-x\r\n"
        client.send_signal(signal.SIGINT)
        assert (client.wait(20), client.stderr.read()) == (130, b"")


@pytest.fixture
def standing(tmp_path):
    """A profile with one admitted lease on this disk, proven just now, and a running lease timer."""
    home = tmp_path / "leased"
    home.mkdir()
    write_auth_json(home, exp=int(time.time()) + 9000)
    asb = SimpleNamespace(auth=AuthManager(home))
    m = env_access.Environments(home, None, asb)
    make_directory(m.path.parent, parents=True)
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


WATCHED = """
import json, os, sys
seen = set()
def note(event, args):
    if event in ("open", "socket.connect", "socket.bind", "subprocess.Popen", "os.fork", "os.posix_spawn", "os.exec"):
        seen.add(event + " " + str(args[1 if event.startswith("socket.") else 0]))
sys.addaudithook(note)
from dot_bridge import compute_transport as t
t.portal_socket = lambda *a, **k: type("Socket", (), {"wait_ahead": 1, "close": lambda self: None})()
def pump(*args):
    here = {line for line in seen if HOME in line and not line.endswith(".tmp") or not line.startswith("open ")}
    ours = [name for name in sys.modules if name.startswith("dot_bridge.")]
    print(json.dumps([sorted(here), sorted(ours)]), flush=True)
    os._exit(0)
t.pump = pump
from dot_bridge.__main__ import run
run()
"""


def watched(home, handle):
    """What a whole login opens in its home, connects to, starts and loads, until it copies the first byte."""
    argv = [sys.executable, "-c", WATCHED.replace("HOME", repr(str(home))), "--codex-home", str(home), "compute"]
    env = {**os.environ, "PYTHONPATH": str(Path(compute_ask.__file__).parents[1])}
    done = subprocess.run([*argv, "proxy", handle], capture_output=True, text=True, env=env, timeout=30)
    assert done.returncode == 0 and done.stdout, done.stderr
    # Each login marks itself as a writer under a name of its own.
    return json.loads(re.sub(r"-SSH-[0-9]+-[0-9a-f]{32}", "-SSH-ID", done.stdout))


@pytest.mark.parametrize("thing", ["a pipe", "a folder", "the door of a program that listens"])
def test_the_helper_that_this_release_leaves_out_changes_nothing(standing, peer, monkeypatch, thing):
    """Whatever lies at the place of its door, and whatever the setting says: no open, no connection, no process."""
    home, handle = standing
    door, started = home / ".dot_bridge/env/compute-spare.door", Mock()
    watched(home, handle)  # The first one leaves its marks.
    (home / "config.toml").write_text("")
    before = watched(home, handle)
    assert any("leases.json" in line for line in before[0]) and "dot_bridge.compute_session" in before[1]
    assert not {"compute_spare", "owner_only"} & {name.partition(".")[2] for name in before[1]}
    (home / "config.toml").write_text("[dot_bridge.compute]\nopen_ahead = true\n")
    server = socket.create_server(("127.0.0.1", 0))
    if thing == "a folder":
        door.mkdir()
    elif thing != "a pipe":
        door.write_text(f"{server.getsockname()[1]} {'11' * 32}")
    elif os.name == "nt":
        pytest.skip("Windows has no pipes in a folder.")
    else:
        os.mkfifo(door)

    def listing():
        """Without the marks of writers. The program of `watched` ends too hard to remove its own."""
        return sorted(name for name in os.listdir(door.parent) if ".writer-SSH-" not in name)

    files = listing()
    monkeypatch.setattr(renewal, "start_outside", started)
    assert compute_ask.HELPER is False
    assert watched(home, handle) == before
    monkeypatch.setenv("PEER_HELPER", "1")  # Else the stand-in would have no start of a helper.
    portal = peer(lambda peer, sock: sock.sendall(frame(2, read_frame(sock)[1]) + frame(8, b"\x03\xe8")))
    portal.lazy = True
    done = helper(home, "compute", "proxy", handle, peer=portal, stdin=b"hello")
    assert (done.returncode, done.stdout, done.stderr) == (0, b"hello", b"") and portal.ahead == 0
    assert helper(home, "compute", "known-host", handle, peer=portal).stdout.split()[:2] == [
        handle.encode(),
        b"ssh-ed25519",
    ]
    for verb in ("proxy", "known-host"):
        assert compute_ask.login(["--codex-home", str(home), "compute", verb, handle]) is None
    start_helper(home, handle, "boot-1")
    compute_spare.main([str(home), handle, "--by-windows"])
    with server:
        server.settimeout(0.5)
        with pytest.raises(TimeoutError):
            server.accept()
    assert not started.called and listing() == files
    assert compute_rendezvous.selected(home, "auto") == "portal"  # The word in the file is no error.


def test_the_short_way_leaves_everything_else_to_the_complete_command_line():
    plain = ["--codex-home", "x", "compute", "proxy", "dev"]
    assert compute_dial.recognize(plain).handle == "dev"
    for argv in (
        [*plain, "--ssh-target", "container"],
        [*plain, "--route", "rendezvous"],
        [*plain, "-h"],
        [*plain, "--base-url", "x"],
        [*plain, "more"],
        ["compute", "proxy"],
        ["compute", "ssh", "dev", "--", "compute", "proxy", "x"],
        ["compute", "status", "proxy"],
    ):
        assert compute_dial.recognize(argv) is None and compute_dial.quick(argv) is None


# --- faults of the network ----------------------------------------------------------------------------------------


def raw_server(answer):
    """A server that reads one request and answers with these bytes, or resets the connection."""
    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            try:
                sock, _ = listener.accept()
            except OSError:
                return
            with sock:
                sock.recv(65536)
                if answer is None:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                else:
                    sock.sendall(answer)

    threading.Thread(target=serve, daemon=True).start()
    return listener


HTML = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi"
FAULTS = {
    "the port is closed": None,
    "the connection is closed": b"",
    "the connection is reset": "reset",
    "half an answer": b"HTTP/1.1 101 Swi",
    "no HTTP": b"\x00\x01\x02\r\n\r\n",
    "a login page of the hotel": HTML,
}


def dialed(uri):
    from websockets.exceptions import InvalidHandshake

    with pytest.raises((compute_socket.Unreachable, InvalidHandshake, ImportError)) as fault:
        compute_socket.PortalSocket(uri, open_timeout=10)
    return fault.value


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("proxied", [False, True], ids=["direct", "web proxy"])
def test_a_fault_of_the_network_is_always_worth_another_try(monkeypatch, fault, proxied):
    answer = FAULTS[fault]
    listener = None if answer is None else raw_server(None if answer == "reset" else answer)
    port = listener.getsockname()[1] if listener else closed_port()
    try:
        if proxied:
            monkeypatch.delenv("NO_PROXY", raising=False)
            monkeypatch.delenv("no_proxy", raising=False)
            monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
            exc = dialed("wss://lease.chatgpt.site/ws")
        else:
            exc = dialed(f"ws://127.0.0.1:{port}/ws")
    finally:
        if listener:
            listener.close()
    code, what, ending = session.failure(exc)
    assert ending == 75, (type(exc), code, what)


@pytest.mark.parametrize("status", [403, 407, 502])
def test_a_refusal_of_the_web_proxy_is_no_refusal_of_the_lease(monkeypatch, status):
    listener = raw_server(b"HTTP/1.1 %d No\r\nContent-Length: 0\r\n\r\n" % status)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{listener.getsockname()[1]}")
    try:
        exc = dialed("wss://lease.chatgpt.site/ws")
    finally:
        listener.close()
    code, what, ending = session.failure(exc)
    assert (code, ending) == ("service_unreachable", 75) and f"web proxy of this PC answered HTTP {status}" in what
    assert not admission.AdmissionEvidence.failed({}, exc).invalidates


def test_a_socks_proxy_is_named(monkeypatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "socks5://127.0.0.1:1")
    if importlib.util.find_spec("python_socks"):
        pytest.skip("this environment can use one")
    code, what, ending = session.failure(dialed("wss://lease.chatgpt.site/ws"))
    assert (code, ending) == ("missing_package", 78) and "SOCKS" in what


WINDOWS_UNREACHABLE = OSError(22, "The network location cannot be reached", None, 1231)
RAW = [
    socket.gaierror(socket.EAI_NONAME, "unknown name"),
    ssl.SSLCertVerificationError(1, "self-signed certificate"),
    OSError("Multiple exceptions: [Errno 111] Connect call failed, [Errno 111] Connect call failed"),
    OSError(10051, "unreachable"),
    WINDOWS_UNREACHABLE,
]


@pytest.mark.parametrize(
    "raw", RAW, ids=["no such name", "certificate", "two addresses", "unreachable", "WinError 1231"]
)
def test_what_an_event_loop_raises_for_a_dial_is_a_fault_of_the_network(monkeypatch, raw):
    async def refuse(*args, **options):
        raise raw

    monkeypatch.setattr(asyncio.base_events.BaseEventLoop, "create_connection", refuse)
    code, _, ending = session.failure(dialed("ws://127.0.0.1:9/ws"))
    assert (code, ending) == ("service_unreachable", 75)


@pytest.mark.parametrize(
    "status, ending", [(200, 75), (302, 75), (400, 75), (401, 77), (403, 77), (404, 77), (410, 77)]
)
def test_only_a_refusal_of_the_portal_ends_the_tries(status, ending):
    assert session.failure(refusal(status))[2] == ending


@pytest.mark.parametrize("fault", ["the connection is closed", "the port is closed"])
def test_a_network_that_is_away_for_five_seconds_does_not_end_the_login(standing, peer, fault):
    """The whole process with the session that an earlier login kept, as after a change of the Wi-Fi."""
    home, handle = standing

    def greet(peer, sock):
        sock.sendall(frame(2, b"SSH-2.0-x") + frame(8, b"\x03\xe8"))

    portal = peer(greet)
    assert helper(home, "compute", "proxy", handle, peer=portal).returncode == 0
    back = time.monotonic() + 5
    portal.away = lambda: time.monotonic() < back
    if fault == "the port is closed":
        portal.close()
        threading.Timer(5, lambda: peer(greet, port=portal.port)).start()
    done = helper(home, "compute", "proxy", handle, peer=portal)
    assert (done.returncode, done.stdout, done.stderr) == (0, b"SSH-2.0-x", b"") and time.monotonic() > back


def test_proxy_missing_alias_points_to_the_local_inventory(tmp_path):
    result = helper(tmp_path, "compute", "proxy", "absent")
    assert result.returncode == 78
    assert b"compute list --offline" in result.stderr.splitlines()[-1]
    assert b"compute status absent" not in result.stderr


@pytest.mark.skipif(sys.platform != "linux", reason="Linux shared SSH keeper")
def test_foreground_login_starts_no_second_interpreter(standing, tmp_path):
    from test_ssh_family import require_keeper

    require_keeper()
    assert session.ssh_family._keeper()
    home, handle = standing
    (tmp_path / "ssh").symlink_to("/bin/true")
    script = """
import runpy, sys
def audit(event, args):
    if event == "subprocess.Popen" and any(str(arg).endswith("ssh_keeper.py") for arg in args[1]):
        raise AssertionError("Keeper started after the warning thread")
sys.addaudithook(audit)
runpy.run_module("dot_bridge", run_name="__main__")
"""
    subprocess.run(
        [sys.executable, "-c", script, "--codex-home", str(home), "compute", "ssh", handle, "--", "true"],
        check=True,
        timeout=30,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
    )
