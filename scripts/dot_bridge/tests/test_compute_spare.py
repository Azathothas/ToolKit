"""A connection that waits for the next login: who holds it, who gets it, and what happens when it is dead."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from portal_peer import frame, read_frame
from test_compute_dial import proven
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_proxy_contract import helper, helper_argv, standing  # noqa: F401
from test_compute_proxy_contract import peer as peer
from test_renewal_reuse import closing_job

from dot_bridge import compute_admission as admission
from dot_bridge import compute_ask as ask
from dot_bridge import compute_maintenance as maintenance
from dot_bridge import compute_session as session
from dot_bridge import compute_spare as spare
from dot_bridge import compute_switch as switch
from dot_bridge import compute_transport as transport
from dot_bridge import renewal
from dot_bridge.errors import AuthError

SRC = Path(ask.__file__).parents[1]


def wait_for(check, seconds=20):
    until = time.monotonic() + seconds
    while not (found := check()) and time.monotonic() < until:
        time.sleep(0.05)
    assert found, "it did not come within the time"
    return found


# --- real processes -------------------------------------------------------------------------------------------------


def echo(peer, sock):
    """A machine that greets at the first byte, as an SSH server behind `dial=lazy`, and sends everything back."""
    greeted = False
    with suppress(ConnectionError, OSError):
        while (got := read_frame(sock))[0] != 8:
            if got[0] in (0, 2):
                sock.sendall((b"" if greeted else frame(2, b"SSH-2.0-x\r\n")) + frame(2, got[1]))
                greeted = True
            elif got[0] == 9:
                sock.sendall(frame(10, got[1]))
        sock.sendall(frame(8, b"\x03\xe8"))


@pytest.fixture
def held(standing, peer):  # noqa: F811
    """A running helper for the machine of `portal`. `ready` waits until connection number N waits there."""
    home, handle = standing
    seen = SimpleNamespace(home=home, handle=handle, processes=[])

    def start(portal, ready=1):
        seen.portal = portal
        argv = [*helper_argv(home, portal)[:3], "--helper", str(home), handle]
        env = {**os.environ, "PEER_PROOF_S": "0.1"}
        seen.processes.append(subprocess.Popen(argv, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env))
        if ready:
            wait_for(lambda: spare.door(home).is_file() and portal.ahead >= ready)
            time.sleep(0.5)  # Until the helper has put it in its place.
        return seen.processes[-1]

    def login(data=b"hello", *argv):
        words = argv or ("compute", "proxy", handle)
        return helper(home, *words, peer=seen.portal, stdin=data)

    seen.start, seen.login = start, login
    yield seen
    for process in seen.processes:
        process.kill()
        process.wait()
        process.stderr.close()


def lazy(make, session=echo):
    portal = make(session)
    portal.lazy = True
    return portal


def test_a_login_takes_the_connection_that_waits_and_the_next_one_too(held, peer):  # noqa: F811
    held.start(lazy(peer))
    data = os.urandom(3 << 20) + b"\r\n\x1a\n\0"
    for turn in (1, 2):
        wait_for(lambda turn=turn: held.portal.ahead == turn)
        time.sleep(0.5)
        done = held.login(data)
        assert (done.returncode, done.stderr) == (0, b"") and done.stdout == b"SSH-2.0-x\r\n" + data
    assert len(held.portal.upgrades) == held.portal.ahead  # No login has dialed by itself.


def test_a_second_login_at_the_same_moment_dials_as_before(held, peer):  # noqa: F811
    held.start(lazy(peer))
    results = []
    logins = [threading.Thread(target=lambda: results.append(held.login())) for _ in range(4)]
    for one in logins:
        one.start()
    for one in logins:
        one.join()
    assert [(done.returncode, done.stdout) for done in results] == [(0, b"SSH-2.0-x\r\nhello")] * 4
    assert len(held.portal.upgrades) > held.portal.ahead


def test_a_connection_that_breaks_is_lost(held, peer):  # noqa: F811
    def cut(peer, sock):
        read_frame(sock)
        sock.sendall(frame(2, b"SSH-2.0-x\r\n"))
        time.sleep(0.3)

    held.start(lazy(peer, cut))
    with subprocess.Popen(
        helper_argv(held.home, held.portal, "compute", "proxy", held.handle),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as client:
        client.stdin.write(b"hello")
        client.stdin.flush()
        assert client.wait(20) == 75 and client.stdout.read() == b"SSH-2.0-x\r\n"
        said = client.stderr.read()
    assert said.startswith(b"dot_bridge compute proxy: connection_lost: the connection to the portal broke. Try again.")


@pytest.mark.parametrize("fault", ["silent", "refused at the first byte", "the helper is killed"])
def test_a_dead_connection_costs_seconds_and_no_byte(held, peer, fault):  # noqa: F811
    """After a change of the network nothing says that it is dead. The login begins again with what it has sent."""
    first, data = [], os.urandom(100_000)

    def dead(peer, sock):
        if len(peer.upgrades) > 1:
            return echo(peer, sock)
        first.append(read_frame(sock))
        if fault == "refused at the first byte":
            sock.sendall(frame(8, b"\x03\xf5owner_changed"))
        elif fault == "the helper is killed":
            held.processes[0].kill()
        else:
            peer.stop.wait(30)

    held.start(lazy(peer, dead))
    begun = time.monotonic()
    done = held.login(data)
    assert first and (done.returncode, done.stderr) == (0, b"") and done.stdout == b"SSH-2.0-x\r\n" + data
    assert time.monotonic() - begun < (12 if fault == "silent" else 6)


def test_an_ssh_client_that_waits_for_the_machine_gets_over_a_dead_connection(held, peer):  # noqa: F811
    """OpenSSH sends one line and then nothing until the machine answers. On Windows such a login hung for ever."""

    def dead(peer, sock):
        if len(peer.upgrades) > 1:
            return echo(peer, sock)
        peer.stop.wait(30)

    held.start(lazy(peer, dead))
    argv = helper_argv(held.home, held.portal, "compute", "proxy", held.handle)
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as client:
        ends = threading.Timer(25, client.kill)
        ends.start()
        client.stdin.write(b"SSH-2.0-client\n")
        client.stdin.flush()
        assert client.stdout.readline() == b"SSH-2.0-x\r\n" and client.stdout.readline() == b"SSH-2.0-client\n"
        client.stdin.write(b"the next message\n")
        client.stdin.flush()
        assert client.stdout.readline() == b"the next message\n"
        ends.cancel()
        client.stdin.close()


def test_a_killed_login_ends_its_connection_and_not_the_helper(held, peer):  # noqa: F811
    ended = []

    def session(peer, sock):
        echo(peer, sock)
        ended.append(len(peer.upgrades))

    process = held.start(lazy(peer, session))
    argv = helper_argv(held.home, held.portal, "compute", "proxy", held.handle)
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as client:
        client.stdin.write(b"hello")
        client.stdin.flush()
        assert client.stdout.readline() == b"SSH-2.0-x\r\n"
        client.kill()
    wait_for(lambda: ended)
    assert process.poll() is None


def test_an_older_portal_means_no_helper(held, peer):  # noqa: F811
    """Its answer has no word about it. It has dialed the machine at once, so nothing may wait there."""
    process = held.start(peer(echo))
    assert process.wait(20) == 0  # Nothing is there to hold.
    said = json.loads(spare.door(held.home).read_text())
    assert said == {"none": {held.handle: "boot-1"}}
    assert held.login().stdout == b"SSH-2.0-x\r\nhello"
    assert held.portal.ahead == 1


def test_the_repair_of_one_machine_ends_no_login(held, peer):  # noqa: F811
    """While the timer sets up its SSH server again, the record of a machine has no portal. That ended the helper, and
    with it the logins to every machine of the profile."""
    process = held.start(lazy(peer))
    argv = helper_argv(held.home, held.portal, "compute", "proxy", held.handle)
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as client:
        client.stdin.write(b"hello\n")
        client.stdin.flush()
        assert client.stdout.readline() == b"SSH-2.0-x\r\n" and client.stdout.readline() == b"hello\n"
        wait_for(lambda: held.portal.ahead == 2)
        time.sleep(1)  # Until the next one waits.
        path = held.home / ".dot_bridge/env/leases.json"
        rows = json.loads(path.read_text())
        rows[held.handle]["compute"]["ssh"].pop("origin")
        path.write_text(json.dumps(rows))
        time.sleep(2 * spare.LOOK_S)
        client.stdin.write(b"still here\n")
        client.stdin.flush()
        assert client.stdout.readline() == b"still here\n" and process.poll() is None
        client.stdin.close()


def test_a_machine_without_it_is_remembered_beside_the_others(held, peer):  # noqa: F811
    """Else two machines with an older portal took turns, and nearly every login started a helper for nothing."""
    spare.door(held.home).write_text(json.dumps({"none": {"env-" + "e" * 32: "boot-9", held.handle: "boot-0"}}))
    assert held.start(peer(echo)).wait(20) == 0 and held.portal.ahead == 1
    assert spare.without(held.home) == {"env-" + "e" * 32: "boot-9", held.handle: "boot-1"}


def test_one_helper_for_each_profile(held, peer):  # noqa: F811
    first = held.start(lazy(peer))
    second = held.start(held.portal, ready=0)
    assert second.wait(20) == 0 and first.poll() is None and held.portal.ahead == 1


def test_connections_off_ends_the_helper_and_the_door_is_gone(held, peer):  # noqa: F811
    process = held.start(lazy(peer))
    switch.command(held.home, "off")
    done = held.login()
    assert done.returncode == 75 and b"switched off" in done.stderr
    assert process.wait(20) == 0 and process.stderr.read() == b"" and not spare.door(held.home).exists()


def test_the_key_of_the_machine_comes_from_the_helper_too(held, peer):  # noqa: F811
    held.start(lazy(peer))
    done = held.login(b"", "compute", "known-host", held.handle)
    assert done.returncode == 0 and done.stdout.split()[:2] == [held.handle.encode(), b"ssh-ed25519"]
    assert done.stdout.split() == helper(held.home, "--json", "compute", "known-host", held.handle).stdout.split()


# --- who gets it ----------------------------------------------------------------------------------------------------


class Waiting:
    """An open connection that waits."""

    def __init__(self, fresh=True):
        self.is_fresh, self.ended = fresh, threading.Event()

    def fresh(self, quiet):
        return self.is_fresh

    def close(self):
        pass

    def stop(self):
        self.ended.set()


@pytest.fixture
def desk(lease, monkeypatch):  # noqa: F811
    """A helper in this process whose portal opens `Waiting` ones, and a counted proof."""
    proven(lease, 5)
    seen = SimpleNamespace(m=lease.m, opened=[], login="key-1", works=True)
    seen.helper = spare.Helper(lease.m.home, lambda: lease.m)
    seen.helper.used[HANDLE] = time.time()

    def portal_socket(*args, ahead, **options):
        assert ahead
        seen.opened.append(Waiting())
        return seen.opened[-1] if seen.works else None

    monkeypatch.setattr(transport, "portal_socket", portal_socket)
    monkeypatch.setattr("dot_bridge.compute_portal.KeptSession._login", staticmethod(lambda asb: seen.login))
    monkeypatch.setattr(maintenance, "ensure_for_leases", lambda manager: None)
    seen.live = Mock(return_value=({"boot_id": "boot-1"}, time.time() + 9000))
    monkeypatch.setattr(admission, "live_proof", seen.live)

    def look():
        more = seen.helper.look()
        wait_for(lambda: not seen.helper.busy)
        return more

    def change(**fields):
        row = lease.m.record(HANDLE)
        row["compute"].update(fields)
        lease.m._store(HANDLE, row)

    seen.look, seen.change = look, change
    seen.ask = lambda verb="proxy", token=None: seen.helper.decide(verb, HANDLE + ".dbr", token)[0]
    return seen


def test_a_login_that_waits_no_more_costs_nothing(desk):
    """It has gone its own way before the answer came. The connection ends, and the helper still can."""
    desk.look()

    class Gone:
        def put(self, kind, data):
            raise ConnectionResetError

    _, _, login = desk.helper.decide("proxy", HANDLE, None)
    assert desk.helper.carried == 1
    desk.helper.carry(Gone(), b"yes", *login)
    assert desk.helper.carried == 0 and desk.opened[0].ended.wait(5)


def test_a_sign_out_closes_everything(desk, monkeypatch):
    desk.look()
    monkeypatch.setattr("dot_bridge.compute_portal.KeptSession._login", Mock(side_effect=AuthError("Signed out.")))
    monkeypatch.setattr(transport, "portal_socket", Mock(side_effect=AuthError("Signed out.")))
    assert desk.look() is True
    assert not desk.helper.spares and desk.opened[0].ended.wait(5) and desk.ask() is False


def test_a_login_gets_it_once(desk):
    assert desk.look() and len(desk.opened) == 1
    assert desk.look() and len(desk.opened) == 1  # One is enough.
    assert desk.ask() is True and desk.ask() is False
    assert desk.look() and len(desk.opened) == 2 and desk.ask() is True


@pytest.mark.parametrize("why", ["no proof", "a silent one", "another login", "the machine started again", "replaced"])
def test_nobody_gets_one_that_may_not_fit(desk, why):
    desk.look()
    row = desk.m.record(HANDLE)["compute"]
    if why == "no proof":
        desk.change(proof={**row["proof"], "wall": row["proof"]["wall"] - 190, "mono": row["proof"]["mono"] - 190})
    elif why == "a silent one":
        desk.opened[0].is_fresh = False
    elif why == "another login":
        desk.login = "key-2"
    elif why == "the machine started again":
        desk.change(ssh={**row["ssh"], "boot_id": "boot-2"}, proof={**row["proof"], "boot_id": "boot-2"})
    else:
        desk.change(replaced={"at": 1.0, "changed": ["host_key"]})
    with nullcontext() if why != "replaced" else pytest.raises(session.Replaced):
        assert desk.ask() is False
    assert desk.live.call_count == 0  # It asks nobody. The login does that by itself.
    desk.look()
    if why in ("no proof", "a silent one", "another login"):
        assert desk.ask() is True and (why == "no proof" or desk.opened[0].ended.wait(5))


@pytest.mark.parametrize("kind, gets", [("session", True), ("certify", False), ("export", False), ("host", False)])
def test_a_pass_that_checks_one_route_gets_no_other_connection(desk, kind, gets):
    desk.look()
    row = desk.m.record(HANDLE)
    token = admission.issue(row["compute"], kind)
    desk.m._store(HANDLE, row)
    assert desk.ask(token=token) is gets


@pytest.mark.parametrize("why", ["time", "lease", "off", "setting", "other version"])
def test_nothing_waits_when_nobody_needs_it(desk, why):
    assert desk.look()
    if why == "time":
        desk.helper.used[HANDLE] -= spare.KEEP_S
    elif why == "lease":
        row = desk.m.record(HANDLE)
        desk.m._store(HANDLE, {**row, "state": "cleanup_pending"})
    elif why == "off":
        switch.command(desk.m.home, "off")
    elif why == "setting":
        (desk.m.home / "config.toml").write_text("[dot_bridge.compute]\nopen_ahead = false\n")
    else:
        desk.helper.ending = True
    assert desk.look() is False and desk.opened[0].ended.wait(5)
    desk.helper.carried = 1
    assert desk.look() is True  # A login that it carries is never cut.


def test_the_proof_is_made_ahead(desk):
    desk.look()
    row = desk.m.record(HANDLE)["compute"]
    desk.change(proof={**row["proof"], "wall": row["proof"]["wall"] - 130, "mono": row["proof"]["mono"] - 130})
    desk.look()
    assert desk.live.call_count == 1 and len(desk.opened) == 1
    assert admission.proof_age(desk.m.record(HANDLE)["compute"]) < 5


def test_an_old_proof_is_renewed_before_the_connection_opens(desk):
    row = desk.m.record(HANDLE)["compute"]
    desk.change(proof={**row["proof"], "wall": row["proof"]["wall"] - 130, "mono": row["proof"]["mono"] - 130})
    desk.look()
    assert desk.live.call_count == 1 and desk.ask() is True


def test_a_login_that_is_renewed_meanwhile_gets_another_connection(desk, monkeypatch):
    """The first connection belongs to the old key, and the portal can end it."""
    keys = iter(["old", "new", "new", "new", "new", "new", "new"])
    monkeypatch.setattr("dot_bridge.compute_portal.KeptSession._login", staticmethod(lambda asb: next(keys)))
    desk.look()
    assert not desk.helper.spares and desk.opened[0].ended.wait(5)
    desk.look()
    assert HANDLE in desk.helper.spares and len(desk.opened) == 2


def test_a_fault_is_not_repeated_at_once(desk, monkeypatch):
    failing = Mock(side_effect=ConnectionError("no network"))
    monkeypatch.setattr(transport, "portal_socket", failing)
    for _ in range(3):
        assert desk.look() is True
    assert failing.call_count == 1


def test_a_pc_that_slept_has_no_connection_left(desk, monkeypatch):
    desk.look()
    now = [time.time()]
    monkeypatch.setattr(spare.time, "time", lambda: now[0])

    class Server:
        turns = 0

        def accept(self):
            self.turns += 1
            now[0] += 1 if self.turns != 2 else 300
            raise TimeoutError

    server = Server()
    desk.helper.serve(server, lambda: server.turns >= 9)
    assert desk.opened[0].ended.wait(5)


# --- the door -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["this version", "a wrong secret", "another version"])
def test_only_who_knows_the_secret_gets_an_answer(desk, who):
    desk.look()
    ends = socket.socketpair()
    build = "another one" if who == "another version" else ask.BUILD
    secret = "00" * 32 if who == "a wrong secret" else desk.helper.secret
    ends[0].sendall(ask.frame(ask.TALK, ask.pack(secret, "once", "known-host", HANDLE, "", build)))
    desk.helper.answer(ends[1])
    with ends[0]:
        if who == "a wrong secret":
            assert ends[0].recv(9) == b""
            return
        kind, said = ask.read_frame(ends[0])
    once, answer, text = ask.unpack(desk.helper.secret, said)
    assert (kind, once) == (ask.TALK, "once")
    assert (answer, text[:48]) == (("yes", HANDLE + " ssh-ed25519") if who == "this version" else ("no", ""))
    # The next login of the other version starts its own helper as soon as this one has gone.
    assert desk.look() is (who == "this version")


def test_a_stranger_cannot_fill_the_memory_of_the_helper(desk):
    """On Windows another user of the PC can reach the port. The logins of all machines live in this process."""
    ends = socket.socketpair()
    ends[0].sendall(bytes([ask.TALK]) + b"\xff\xff\xff\xff" + b"x")
    reader = threading.Thread(target=desk.helper.answer, args=(ends[1],))
    begun = time.monotonic()
    reader.start()
    reader.join(5)
    with ends[0]:
        assert not reader.is_alive() and time.monotonic() - begun < ask.WAIT_S / 2


def test_a_fault_of_the_records_ends_no_login(desk, monkeypatch):
    monkeypatch.setattr(desk.helper, "look", Mock(side_effect=KeyError("a machine without a portal")))
    now = [time.time()]
    monkeypatch.setattr(spare.time, "time", lambda: now[0])

    class Server:
        def accept(self):
            now[0] += 1
            if now[0] > desk.helper.used[HANDLE] + spare.KEEP_S + 60:
                desk.helper.carried = 0  # The last one is over, and nobody came since.
            raise TimeoutError

    desk.helper.carried = 1
    desk.helper.serve(Server(), lambda: False)
    assert now[0] > desk.helper.used[HANDLE] + spare.KEEP_S + 60 and desk.helper.look.call_count > 100


def test_a_door_of_somebody_else_is_no_helper(desk, monkeypatch):
    """After a restart of the PC another program can listen on that port. It cannot know the secret."""
    home = desk.m.home
    with spare.listen(home) as server:

        def pretend():
            sock, _ = server.accept()
            with sock:
                once = sock.recv(8192)[5:].decode().split("\n")[0]
                sock.sendall(ask.frame(ask.TALK, ask.pack("00" * 32, once, "yes", "forged key")))

        threading.Thread(target=pretend, daemon=True).start()
        port = server.getsockname()[1] if os.name == "nt" else 0
        spare.door(home).write_text(f"{port} {'11' * 32}")
        assert ask.login(["--codex-home", str(home), "compute", "known-host", HANDLE]) is None


@pytest.mark.parametrize(
    "argv, short",
    [
        (["--codex-home", "HOME", "compute", "proxy", "dev.dbr"], True),
        (["--codex-home", "HOME", "compute", "known-host", "dev.dbr"], True),
        (["--codex-home", "HOME", "compute", "proxy", "--route", "portal", "dev.dbr"], False),
        (["--codex-home", "HOME", "compute", "proxy", "--host"], False),
        (["--codex-home", "relative", "compute", "proxy", "dev.dbr"], False),
        (["--codex-home", "HOME", "compute", "ssh", "dev.dbr"], False),
    ],
)
def test_only_the_lines_that_the_bridge_writes_ask(tmp_path, argv, short):
    assert (ask.plain([str(tmp_path) if word == "HOME" else word for word in argv]) is not None) is short


def test_after_an_update_the_selected_release_asks_the_helper(tmp_path, monkeypatch):
    """OpenSSH still starts the first installation. If that one asked, each login would end the helper of the release
    that is in use, because its version is another one."""
    from dot_bridge import __main__, login_entry

    argv = ["--codex-home", str(tmp_path), "compute", "proxy", "dev.dbr"]
    monkeypatch.setattr(sys, "argv", ["dot_bridge", *argv])
    asked = Mock(side_effect=ConnectionError("the helper was asked"))
    monkeypatch.setattr(ask, "ask", asked)
    seen = []
    monkeypatch.setattr(login_entry, "hand_over", lambda words: seen.append(words) or 7)
    with pytest.raises(SystemExit) as end:
        __main__.run()
    assert end.value.code == 7 and seen == [argv] and asked.call_count == 0
    # Also when the hand-over is not possible at this moment: the ordinary way takes the selected release then.
    (tmp_path / ".bridge-versions").mkdir()
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    assert ask.login(argv) is None and asked.call_count == 0


# --- the start ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("why", [None, "it runs", "older portal", "older portal, new boot", "off"])
def test_the_first_login_starts_the_helper(desk, monkeypatch, why):
    monkeypatch.undo()
    home, started = desk.m.home, Mock()
    monkeypatch.setattr(renewal, "start_outside", started)
    monkeypatch.setattr(spare, "UNITS", home / "no-systemd")
    monkeypatch.setattr(spare, "START_S", 0)
    monkeypatch.setenv(ask.TICKET, "secret")
    if why and why.startswith("older portal"):
        spare.door(home).write_text(json.dumps({"none": {HANDLE: "boot-1"}}))
    if why == "off":
        (home / "config.toml").write_text("[dot_bridge.compute]\nopen_ahead = false\n")
    with spare.lock(home) if why == "it runs" else nullcontext():
        spare.start(home, HANDLE, "boot-2" if why == "older portal, new boot" else "boot-1")
    assert started.call_count == (why in (None, "older portal, new boot"))
    if started.called:
        assert started.call_args.args[0][1:4] == ["-I", "-m", "dot_bridge.compute_spare"]
        assert ask.TICKET not in started.call_args.kwargs["env"]


def test_of_many_logins_at_the_same_moment_one_starts_it(desk, monkeypatch):
    """Of 40 logins 33 had started a process of 45 MB each, at the moment when the PC has the most to do."""
    monkeypatch.undo()
    started = Mock()
    monkeypatch.setattr(renewal, "start_outside", started)
    monkeypatch.setattr(spare, "UNITS", desk.m.home / "no-systemd")
    logins = [threading.Thread(target=spare.start, args=(desk.m.home, HANDLE, "boot-1")) for _ in range(40)]
    others, wait = threading.Event(), time.sleep
    monkeypatch.setattr(spare.time, "sleep", lambda seconds: others.wait(60))  # Until all the others have gone on.
    for one in logins:
        one.start()
    until = time.monotonic() + 60
    while sum(one.is_alive() for one in logins) > 1 and time.monotonic() < until:
        wait(0.01)
    others.set()
    for one in logins:
        one.join()
    assert started.call_count == 1


# --- all logins live in one process, so nobody's end may be its end --------------------------------------------------


def app(held, portal, job=None, **env):
    """A login of an app whose first one starts a real helper. `job`: the job of that app."""
    argv = helper_argv(held.home, portal, "compute", "proxy", held.handle)
    env = {**os.environ, "PEER_HELPER": "1", "PEER_PROOF_S": "0.1", "LOCALAPPDATA": str(held.home / "local"), **env}
    flags = {"creationflags": 0x4} if job else {}  # Suspended until it is in the job.
    login = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, **flags)
    if job:
        job.take(login)
    assert said(login, b"hello") == b"hello"
    return login


def said(login, data):
    """What the machine sends back, without its greeting."""
    login.stdin.write(data)
    login.stdin.flush()
    got = b""
    while len(got) < len(data):
        part = login.stdout.read1(len(data) - len(got) + 11)
        if not part:
            raise ConnectionError("the login ended")
        got += part
        got = got.removeprefix(b"SSH-2.0-x\r\n")
    return got


@pytest.mark.skipif(os.name != "nt", reason="Only Windows has jobs.")
def test_the_app_that_started_the_helper_can_close(held, peer):  # noqa: F811
    """App A has a job that nothing can leave and that ends everything in it. App B logs in through the helper."""
    portal, job = lazy(peer), closing_job()
    first = app(held, portal, job)
    try:
        wait_for(lambda: spare.door(held.home).is_file() and portal.ahead == 1, 60)
    except AssertionError:
        pytest.skip("This computer does not let a service of Windows start a process.")
    time.sleep(0.5)
    other = app(held, portal)
    assert len(portal.upgrades) - portal.ahead == 1  # Only the first one has dialed by itself.
    copied, over = [], threading.Event()

    def copy():
        while not over.is_set():
            data = os.urandom(100_000)
            with suppress(OSError):
                copied.append(said(other, data) == data)
                continue
            return copied.append(False)

    running = threading.Thread(target=copy)
    running.start()
    time.sleep(0.5)
    job.close()
    assert first.wait(10) is not None
    before = len(copied)
    time.sleep(2)
    over.set()
    running.join()
    assert all(copied) and len(copied) > before + 3 and other.poll() is None
    other.stdin.close()
    assert other.wait(20) == 0
    assert held_login(held, portal) == b"SSH-2.0-x\r\nhello"  # And the helper still opens the next one.
    switch.command(held.home, "off")
    wait_for(lambda: not spare.door(held.home).exists())


def held_login(held, portal):
    wait_for(lambda: len(portal.upgrades) - portal.ahead == 1 and portal.ahead == 2)
    done = helper(held.home, "compute", "proxy", held.handle, peer=portal, stdin=b"hello")
    assert len(portal.upgrades) - portal.ahead == 1
    return done.stdout


@pytest.mark.skipif(os.name != "nt", reason="Only Windows has jobs.")
def test_without_a_way_out_of_the_job_there_is_no_helper(held, peer):  # noqa: F811
    """This PC has forbidden such a start an hour ago. So each login goes as before, and nobody is asked again."""
    portal, job = lazy(peer), closing_job()
    note = held.home / "local/DotBridge/renewal-start-open"
    note.parent.mkdir(parents=True)
    note.touch()
    os.utime(note, (time.time() - 3600,) * 2)
    first = app(held, portal, job)
    time.sleep(5)
    assert portal.ahead == 0 and not spare.door(held.home).exists()
    other = app(held, portal)
    job.close()
    assert first.wait(10) is not None and said(other, b"goes on") == b"goes on"
    other.stdin.close()
    assert other.wait(20) == 0 and portal.ahead == 0


SCOPE = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--"]


@pytest.mark.parametrize(
    "units, kills, words",
    [
        ("0::/", None, []),
        ("0::/user.slice/user-1000.slice/session-3.scope", b"b false", []),
        ("0::/user.slice/user-1000.slice/session-3.scope", b"b true", SCOPE),
        ("0::/user.slice/user-1000.slice/session-3.scope", None, SCOPE),
        ("0::/user.slice/user-1000.slice/user@1000.service/app.slice/app-x.scope", b"b false", SCOPE),
        ("12:pids:/system.slice/gateway.service\n0::/system.slice/gateway.service", b"b false", SCOPE),
        (None, None, []),
    ],
    ids=["no systemd", "a terminal", "a terminal that ends", "not known", "an app", "a service", "no Linux"],
)
def test_the_helper_leaves_the_unit_of_its_starter(tmp_path, monkeypatch, units, kills, words):
    monkeypatch.setattr(spare, "UNITS", tmp_path / "cgroup")
    if units:
        (tmp_path / "cgroup").write_text(units + "\n")
    asked = Mock(return_value=SimpleNamespace(stdout=kills or b""), side_effect=None if kills else OSError("none"))
    monkeypatch.setattr(spare.subprocess, "run", asked)
    assert spare.unit_of_its_own() == words


# --- the short start ------------------------------------------------------------------------------------------------


def modules(code):
    code += "; import sys; print(*sys.modules)"
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    return set(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env).stdout.split())


def test_the_start_of_a_login_stays_short():
    """Each of these takes 20 to 200 ms. OpenSSH starts this program for every connection."""
    asks = modules("import dot_bridge.__main__, dot_bridge.compute_ask")
    assert not asks & {"dataclasses", "inspect", "argparse", "asyncio", "json", "subprocess"}
    names = "compute_session, compute_admission, compute_lifecycle, compute_maintenance, compute_socket, compute_spare"
    dials = modules(f"from dot_bridge import compute_dial, {names}")
    assert "websockets" in dials and not dials & HEAVY


OURS = ("asb", "backend", "worker_plane", "agents", "agent_spec", "analytics", "install_mcp", "distribution")
HEAVY = {"httpx", "httpcore", "h2"} | {
    f"dot_bridge.{name}" for name in (*OURS, "cloud_worker_env", "network", "tailnet_worker")
}


def test_a_whole_login_loads_nothing_heavy_before_it_dials(standing):  # noqa: F811
    """An import inside of a function costs the same, and the list above does not see it."""
    home, handle = standing
    code = (
        "import os, sys; from dot_bridge import compute_transport as t; "
        "t.portal_socket = lambda *a, **k: (print(*sys.modules, flush=True), os._exit(0)); "
        f"sys.argv = ['dot_bridge', '--codex-home', {str(home)!r}, 'compute', 'proxy', {handle!r}]; "
        "from dot_bridge.__main__ import run; run()"
    )
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60)
    loaded = set(done.stdout.split())
    assert "dot_bridge.compute_admission" in loaded, done.stderr
    assert not loaded & HEAVY
