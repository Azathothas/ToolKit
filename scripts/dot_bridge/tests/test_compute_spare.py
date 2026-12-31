"""A connection that waits for the next login: who holds it, who gets it, and what happens when it is dead."""

import io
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
from test_compute_lifecycle import spec
from test_compute_proxy_contract import ORIGIN, helper, helper_argv, standing  # noqa: F401
from test_compute_proxy_contract import peer as peer
from test_renewal_ahead import windows_starts_programs
from test_renewal_reuse import closing_job

from dot_bridge import compute_admission as admission
from dot_bridge import compute_ask as ask
from dot_bridge import compute_keys, fileio, renewal
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_maintenance as maintenance
from dot_bridge import compute_session as session
from dot_bridge import compute_spare as spare
from dot_bridge import compute_switch as switch
from dot_bridge import compute_transport as transport
from dot_bridge.errors import AuthError, BridgeError

SRC = Path(ask.__file__).parents[1]
START, LIVE_PROOF = spare.start, admission.live_proof
ON, OFF = (f"[dot_bridge.compute]\nopen_ahead = {word}\n" for word in ("true", "false"))


def ready(home, setting=ON):
    """As `compute up` leaves the folder of the leases, and with the setting."""
    fileio._ensure_private_dir(home / ".dot_bridge/env")
    assert fileio.restrict_to_owner(home / ".dot_bridge/env")
    (home / "config.toml").write_text(setting)
    return home


@pytest.fixture(autouse=True)
def part_of_the_program():
    """This release leaves the helper out (test_compute_proxy_contract)."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ask, "HELPER", True)
        patch.setenv("PEER_HOLDS", "1")
        yield


def wait_for(check, seconds=20):
    until = time.monotonic() + seconds
    while not (found := check()) and time.monotonic() < until:
        time.sleep(0.05)
    assert found, "it did not come within the time"
    return found


# --- real processes -------------------------------------------------------------------------------------------------


def placed(home, count, seconds=20):
    """Until the helper has put so many connections in their place (portal_peer)."""
    wait_for(lambda: (home / "placed").is_file() and len((home / "placed").read_text()) >= count, seconds)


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
    seen = SimpleNamespace(home=ready(home), handle=handle, processes=[])

    def start(portal, ready=1):
        seen.portal = portal
        argv = [*helper_argv(home, portal)[:3], "--helper", str(home), handle]
        env = {**os.environ, "PEER_PROOF_S": "0.1"}
        seen.processes.append(subprocess.Popen(argv, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env))
        if ready:
            wait_for(lambda: spare.door(home).is_file() and portal.ahead >= ready)
            if portal.lazy:
                placed(home, ready)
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
        placed(held.home, turn)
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
        placed(held.home, 2)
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
    seen.helper = spare.Helper(ready(lease.m.home), lambda: lease.m)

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
    assert seen.ask() is False  # The first login. Nothing waits yet.
    seen.helper.wake.clear()
    return seen


@pytest.fixture
def clock(monkeypatch):
    """The clock of the PC and the one that only counts, both moved by hand."""
    moved = SimpleNamespace(wall=0, steady=0)
    wall, steady = time.time, time.monotonic
    monkeypatch.setattr(time, "time", lambda: wall() + moved.wall)
    monkeypatch.setattr(time, "monotonic", lambda: steady() + moved.steady)

    def go(seconds):
        moved.wall += seconds
        moved.steady += seconds

    moved.go = go
    return moved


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


@pytest.mark.parametrize("why", ["time", "lease", "off", "setting", "other version", "the bridge was removed"])
def test_nothing_waits_when_nobody_needs_it(desk, monkeypatch, why):
    assert desk.look()
    if why == "time":
        desk.helper.used[HANDLE] -= spare.KEEP_S
    elif why == "lease":
        row = desk.m.record(HANDLE)
        desk.m._store(HANDLE, {**row, "state": "cleanup_pending"})
    elif why == "off":
        switch.command(desk.m.home, "off")
    elif why == "setting":
        (desk.m.home / "config.toml").write_text(OFF)
    elif why == "the bridge was removed":
        monkeypatch.setattr(spare, "__file__", str(desk.m.home / "gone.py"))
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


def test_a_pc_that_slept_has_no_connection_left(desk, clock):
    desk.look()

    class Server:
        turns = 0

        def accept(self):
            self.turns += 1
            clock.go(1 if self.turns != 2 else 300)
            raise TimeoutError

    server = Server()
    desk.helper.serve(server, lambda: server.turns >= 9)
    assert desk.opened[0].ended.wait(5)


def test_a_clock_that_goes_back_keeps_no_helper(desk, clock):
    """The clock of a PC can be hours ahead until it is set. The helper has to end as long after the last login."""

    class Server:
        turns = 0

        def accept(self):
            self.turns += 1
            clock.go(1)
            clock.wall -= 3 * 3600 if self.turns == 3 else 0
            wait_for(lambda: not desk.helper.busy)  # Its threads need real time, and here a second takes none.
            raise TimeoutError

    server = Server()
    desk.helper.serve(server, lambda: server.turns > 2 * spare.KEEP_S)
    assert server.turns < spare.KEEP_S + 60


@pytest.mark.parametrize("what", ["the lease ended", "it was refused", "the machine started again"])
def test_what_changes_while_a_login_asks_counts(desk, monkeypatch, what):
    """The helper had read the record before that, and gave the login a machine that was somebody else's or none."""
    desk.look()
    refuse = switch.refuse

    def meanwhile(home):
        refuse(home)
        row = desk.m.record(HANDLE)
        if what == "the lease ended":
            row["state"] = "cleanup_pending"
        elif what == "it was refused":
            row["compute"]["admission_revision"] = 7
            del row["compute"]["proof"]
        else:
            row["compute"]["ssh"]["boot_id"] = row["compute"]["proof"]["boot_id"] = "boot-2"
        desk.m._store(HANDLE, row)

    monkeypatch.setattr(switch, "refuse", meanwhile)
    with pytest.raises(BridgeError) if what == "the lease ended" else nullcontext():
        assert desk.ask() is False
    assert desk.opened[0].ended.wait(5) and desk.helper.carried == 0


def test_without_an_account_nothing_fits(desk, monkeypatch):
    """Nobody then and nobody now is not the same account."""
    monkeypatch.setattr("dot_bridge.compute_portal.KeptSession._login", Mock(side_effect=AuthError("Signed out.")))
    desk.look()
    assert desk.ask() is False and desk.opened[0].ended.wait(5)


def test_the_helper_extends_no_lease(desk, lease, monkeypatch):  # noqa: F811
    """That time costs the user. 20 minutes are left of a lease that is kept, so the timer would renew it now."""
    m, sent, grant = desk.m, [], int(time.time()) + 1200
    portal = {"containerPort": 8080, "protocol": "PORTAL_PROTOCOL_HTTP", "url": ORIGIN}
    portal["access"] = {"scope": "PORTAL_SCOPE_OWNER"}

    def unary(method, request, **options):
        nonlocal grant
        name = method.partition("/")[2]
        sent.append(name)
        if name == "ResumeManagedEnvironment":
            grant += 9000
        answers = {"ReadEnvironmentSpec": spec(m.record(HANDLE), grant), "ResumeManagedEnvironment": {}}
        return {**answers, "ListPortals": {"portals": {"values": [portal]}}}[name]

    m.asb.unary.side_effect = unary
    monkeypatch.setattr(admission, "live_proof", LIVE_PROOF)
    host = compute_keys.fingerprint(m.record(HANDLE)["compute"]["ssh"]["host_key"])
    monkeypatch.setattr(session, "identity", lambda *args: {"boot_id": "boot-1", "host_fingerprint": host})
    monkeypatch.setattr("dot_bridge.compute_draft.lease_manifest", Mock())
    proof = m.record(HANDLE)["compute"]["proof"]
    for age in (130, 400):  # Old enough for a new one, and too old for any login.
        old = {**proof, "wall": time.time() - age, "mono": time.monotonic() - age}
        desk.change(proof=old, grant=grant, keep={"until": None}, ttl_seconds=7200)
        desk.look()
        assert admission.proof_age(m.record(HANDLE)["compute"]) < 5
    assert set(sent) == {"ReadEnvironmentSpec", "ListPortals"} and m.record(HANDLE)["compute"]["grant"] == grant
    assert {call[0] for call in m.service.method_calls} <= {"status", "execute", "read_file"}
    assert lifecycle.renew(m, HANDLE) and "ResumeManagedEnvironment" in sent  # That is how it would look.


def test_a_release_that_was_removed_ends_the_helper(desk, monkeypatch):
    """An update removes the files of a release, and an import of the helper then fails."""
    monkeypatch.setitem(sys.modules, "dot_bridge.compute_portal", None)
    assert desk.look() is True
    desk.helper.used[HANDLE] -= spare.KEEP_S
    assert desk.look() is False


def test_the_helper_of_a_replaced_home_leaves_the_new_door(standing, monkeypatch):  # noqa: F811
    home, handle = ready(standing[0]), standing[1]
    monkeypatch.setattr(spare.Helper, "serve", lambda self, server, gone: spare.door(home).write_text("1 ff"))
    spare.run(home, handle)
    assert spare.door(home).read_text() == "1 ff"


# --- the door -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "who", ["this version", "a wrong secret", "old words", "words of the helper", "another version"]
)
def test_only_who_knows_the_secret_gets_an_answer(desk, who):
    desk.look()
    ends = socket.socketpair()
    build = "another one" if who == "another version" else ask.BUILD
    secret = "00" * 32 if who == "a wrong secret" else desk.helper.secret
    threading.Thread(target=desk.helper.answer, args=(ends[1],), daemon=True).start()
    with ends[0]:
        ends[0].sendall(ask.frame(ask.TALK, b"once"))
        name, same, its = ask.unpack(desk.helper.secret, ask.read_frame(ends[0])[1])
        assert (name, same) == ("helper", "once")
        name = "helper" if who == "words of the helper" else "login"
        its = "00" * 16 if who == "old words" else its
        ends[0].sendall(ask.frame(ask.TALK, ask.pack(secret, name, its, "known-host", HANDLE, "", build)))
        if who not in ("this version", "another version"):
            assert ends[0].recv(9) == b""
            return
        kind, said = ask.read_frame(ends[0])
    name, once, answer, text = ask.unpack(desk.helper.secret, said)
    assert (kind, name, once) == (ask.TALK, "answer", "once")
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


def test_a_slow_stranger_is_cut_off(desk):
    """A time limit that began again with each byte let one hold a thread for hours."""
    ends = socket.socketpair()
    reader = threading.Thread(target=desk.helper.answer, args=(ends[1],), daemon=True)
    begun = time.monotonic()
    reader.start()
    deadline = begun + 4 * ask.WAIT_S
    with ends[0]:
        with suppress(OSError):
            for byte in bytes([ask.TALK]) + (4096).to_bytes(4, "big") + bytes(35):
                ends[0].sendall(bytes([byte]))
                time.sleep(0.1)
                if not reader.is_alive():
                    break
        reader.join(max(0, deadline - time.monotonic()))
        assert not reader.is_alive() and time.monotonic() < deadline


@pytest.fixture
def served(desk):
    """The helper serves its real door, in a thread."""
    over = threading.Event()
    with spare.listen(desk.m.home) as server:
        server.settimeout(0.2)
        desk.serving = threading.Thread(target=desk.helper.serve, args=(server, over.is_set), daemon=True)
        desk.serving.start()

        def connect():
            sock = socket.socket(socket.AF_INET if os.name == "nt" else socket.AF_UNIX)
            sock.settimeout(5)
            while True:
                try:
                    if os.name == "nt":
                        sock.connect(server.getsockname())
                    else:
                        ask.reach(str(desk.m.home), sock.connect)
                    return sock
                except BlockingIOError:  # Linux, while 64 others wait at the door.
                    time.sleep(0.01)

        desk.connect = connect
        yield desk
        over.set()
        desk.helper.wake.set()
        desk.serving.join(10)


def test_only_so_many_strangers_get_a_thread(served):
    before = threading.active_count()
    strangers = [served.connect() for _ in range(3 * spare.ASKING)]
    most = 0
    for one in strangers:
        most = max(most, threading.active_count() - before)
        assert one.recv(1) == b""  # Nobody answers to a stranger who says nothing.
        one.close()
    assert most <= spare.ASKING + 2 and served.serving.is_alive()


def test_a_process_without_room_for_a_thread_goes_on(served, monkeypatch):
    """The end of this loop ends every login that the helper carries."""
    start, refused = threading.Thread.start, []

    def full(thread):
        if getattr(thread, "_target", None) == served.helper.answer:
            refused.append(thread)
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", full)
    for turn in (1, 2):
        with served.connect() as one:
            assert one.recv(1) == b"" and len(refused) == turn and served.serving.is_alive()


def test_a_fault_of_the_records_ends_no_login(desk, clock, monkeypatch):
    monkeypatch.setattr(desk.helper, "look", Mock(side_effect=KeyError("a machine without a portal")))
    begun = time.monotonic()

    class Server:
        def accept(self):
            clock.go(1)
            if time.monotonic() > begun + spare.KEEP_S + 60:
                desk.helper.carried = 0  # The last one is over, and nobody came since.
            raise TimeoutError

    desk.helper.carried = 1
    desk.helper.serve(Server(), lambda: False)
    assert time.monotonic() > begun + spare.KEEP_S + 60 and desk.helper.look.call_count > 100


@pytest.fixture
def stranger(desk, monkeypatch):
    """Another program behind the door of a helper that was killed, and a login that has a ticket. `came`: what it
    gets from each login."""
    seen = SimpleNamespace(home=desk.m.home, came=[], secret="11" * 32, says=lambda sock: None)
    monkeypatch.setenv(ask.TICKET, "the-ticket")

    def serve():
        with suppress(OSError):
            while True:
                sock, _ = server.accept()
                sock.settimeout(5)
                with sock, suppress(OSError):
                    seen.came.append(sock.recv(8192))
                    seen.says(sock)
                    while more := sock.recv(8192):
                        seen.came[-1] += more

    def login():
        return ask.login(["--codex-home", str(seen.home), "compute", "known-host", HANDLE])

    with spare.listen(seen.home) as server:
        port = server.getsockname()[1] if os.name == "nt" else 0
        fileio.atomic_write_bytes(spare.door(seen.home), f"{port} {seen.secret}".encode(), require_private=True)
        threading.Thread(target=serve, daemon=True).start()
        seen.login = login
        yield seen


@pytest.mark.parametrize("answer", ["none", "with a wrong secret", "an old one", "one byte after another"])
def test_a_stranger_behind_the_door_learns_nothing(stranger, answer):
    """The ticket opens a session of this lease. It had been in the first words of each login."""

    def says(sock):
        once = stranger.came[-1][5:].decode().split("\n")[0]
        if answer == "with a wrong secret":
            sock.sendall(ask.frame(ask.TALK, ask.pack("00" * 32, "helper", once, "its")))
        elif answer == "an old one":
            sock.sendall(ask.frame(ask.TALK, ask.pack(stranger.secret, "helper", "00" * 16, "its")))
        elif answer != "none":
            for byte in bytes([ask.TALK, 0, 0, 0, 40]) + bytes(35):
                sock.sendall(bytes([byte]))
                time.sleep(0.1)

    stranger.says = says
    begun = time.monotonic()
    assert stranger.login() is None and time.monotonic() - begun < 3 * ask.WAIT_S
    wait_for(lambda: stranger.came)
    assert b"the-ticket" not in stranger.came[0] and HANDLE.encode() not in stranger.came[0]


def opened_to_others(path, *, readers=False):
    if os.name == "nt":
        rights = "R" if readers else "M"
        inside = "(OI)(CI)" if path.is_dir() else ""
        done = subprocess.run(["icacls", str(path), "/grant", f"*S-1-1-0:{inside}{rights}"], capture_output=True)
        assert done.returncode == 0, done.stdout
    else:
        path.chmod(path.stat().st_mode | (0o004 if readers else 0o002))


@pytest.mark.parametrize("what", [None, "the home", "the bridge", "the leases", "the door", "a link"])
def test_where_others_can_write_there_is_no_helper(stranger, monkeypatch, what):
    """Somebody else could put his own door there, and would then answer for the machine, with a key of his own."""
    home = stranger.home
    folder = home / ".dot_bridge/env"
    paths = {"the home": home, "the bridge": folder.parent, "the leases": folder, "the door": spare.door(home)}
    if what in paths:
        opened_to_others(paths[what], readers=what == "the door")
    elif what:
        folder.rename(home / "elsewhere")
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(home / "elsewhere"), str(folder))
        else:
            folder.symlink_to(home / "elsewhere")
    started = Mock()
    monkeypatch.setattr(renewal, "start_outside", started)
    monkeypatch.setattr(spare, "UNITS", home / "no-systemd")
    monkeypatch.setattr(spare, "START_S", 0)
    monkeypatch.setattr(spare.Helper, "serve", started.serve)
    assert stranger.login() is None
    time.sleep(0.2)
    assert len(stranger.came) == (what is None)
    if what != "the door":  # The helper writes a new one.
        START(home, HANDLE, "boot-1")
        spare.run(home, HANDLE)
        assert (started.call_count, started.serve.call_count) == ((1, 1) if what is None else (0, 0))


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such group.")
def test_the_group_that_only_this_user_is_in_is_nobody_else(tmp_path):
    """Under the usual umask of Ubuntu every home of a program is 0775."""
    ready(tmp_path)
    for path in (tmp_path, tmp_path / ".dot_bridge"):
        path.chmod(0o775)
    assert ask.private(str(tmp_path))
    (tmp_path / ".dot_bridge/env").chmod(0o770)
    assert not ask.private(str(tmp_path))


SETTINGS = {
    ON: True,
    OFF: False,
    "[dot_bridge.compute]\r\nopen_ahead=false# not here\r\n": False,
    "dot_bridge.compute.open_ahead = false\n": False,
    "[dot_bridge]\ncompute = { bulk_route = 'portal', open_ahead = true }\n": True,
    '[dot_bridge.compute]\n"open_ahead" = false\n': False,
    "[dot_bridge.compute]\n# open_ahead = false\nopen_ahead = true\n": True,
    "[dot_bridge.compute]\n# open_ahead = true\nopen_ahead = false\n": False,
}


@pytest.mark.parametrize("text", SETTINGS)
def test_the_quick_look_and_the_helper_read_the_same_setting(tmp_path, text):
    ready(tmp_path, text)
    assert ask.opens_ahead(tmp_path) is spare.wanted(tmp_path) is SETTINGS[text]


def test_a_helper_that_is_switched_off_is_not_asked(stranger):
    """One that was killed leaves its door, and nobody would come to replace it."""
    (stranger.home / "config.toml").write_text(OFF)
    assert stranger.login() is None
    time.sleep(0.2)
    assert not stranger.came


@pytest.mark.parametrize("setting, loaded", [(ON, True), (OFF, False)])
def test_a_login_loads_nothing_of_a_helper_that_is_off(standing, setting, loaded):  # noqa: F811
    home, handle = ready(standing[0], setting), standing[1]
    code = (
        "import os, subprocess, sys; from dot_bridge import compute_ask, compute_transport as t; "
        "subprocess.Popen = None; compute_ask.HELPER = True; "
        "socket = type('Socket', (), {'wait_ahead': 1, 'close': lambda self: None}); "
        "t.portal_socket = lambda *a, **k: socket(); "
        "t.pump = lambda *a: (print(*sys.modules, flush=True), os._exit(0)); "
        f"sys.argv = ['dot_bridge', '--codex-home', {str(home)!r}, 'compute', 'proxy', {handle!r}]; "
        "from dot_bridge.__main__ import run; run()"
    )
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60)
    assert "dot_bridge.compute_admission" in done.stdout.split(), done.stderr
    assert ("dot_bridge.compute_spare" in done.stdout.split()) is loaded
    if not loaded:
        assert not list(home.glob(".dot_bridge/env/compute-spare*"))


@pytest.mark.parametrize("setting", ["", "[dot_bridge.compute]\nbulk_route = 'portal'\n"])
def test_without_the_setting_nothing_of_the_helper_is_there(standing, peer, setting):  # noqa: F811
    """Nothing starts, listens or is loaded, and the door of a helper from before is not asked."""
    test_a_login_loads_nothing_of_a_helper_that_is_off(standing, setting, False)
    (home, handle), portal = standing, lazy(peer)
    env = {**os.environ, "PEER_HELPER": "1", "PEER_PROOF_S": "0.1"}  # With the real start of a helper.
    argv = helper_argv(home, portal, "compute", "proxy", handle)
    for turn in (1, 2):
        done = subprocess.run(argv, input=b"hello", capture_output=True, env=env, timeout=60)
        assert (done.returncode, done.stdout, done.stderr) == (0, b"SSH-2.0-x\r\nhello", b"")
        time.sleep(1)
        assert portal.ahead == 0 and len(portal.upgrades) == turn
        assert not list(home.glob(".dot_bridge/env/compute-spare*"))
    with spare.listen(home) as server:
        port = server.getsockname()[1] if os.name == "nt" else 0
        fileio.atomic_write_bytes(spare.door(home), f"{port} {'11' * 32}".encode(), require_private=True)
        assert subprocess.run(argv, input=b"hello", capture_output=True, env=env, timeout=60).returncode == 0
        server.settimeout(0.2)
        with pytest.raises(TimeoutError):
            server.accept()
    (home / "config.toml").unlink()
    assert not ask.opens_ahead(home) and not spare.wanted(home)


def test_a_home_that_is_gone_is_not_made_again(tmp_path):
    spare.run(tmp_path / "gone", HANDLE)
    assert not (tmp_path / "gone").exists()


def test_warnings_do_not_make_the_wait_longer(monkeypatch):
    """Each word of the helper began the wait for the machine again."""
    here, there = socket.socketpair()
    monkeypatch.setattr(ask, "stdio", lambda: (io.BytesIO(b"hello"), io.BytesIO()))
    monkeypatch.setattr(ask, "left", None)

    def warns():
        with there, suppress(OSError):
            for _ in range(20):
                there.sendall(ask.frame(ask.SAY, b"The lease ends soon."))
                time.sleep(0.3)

    threading.Thread(target=warns, daemon=True).start()
    begun = time.monotonic()
    assert ask.carry(here) is None and time.monotonic() - begun < ask.FIRST_S + 1
    assert ask.left.read(9) == b"hello"


@pytest.mark.parametrize(
    "argv, short",
    [
        (["--codex-home", "HOME", "compute", "proxy", "dev.dbr"], True),
        (["--codex-home", "HOME", "compute", "known-host", "dev.dbr"], True),
        (["--codex-home", "HOME", "compute", "proxy", "--route", "portal", "dev.dbr"], False),
        (["--codex-home", "HOME", "compute", "proxy", "--ssh-target", "container"], False),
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


@pytest.mark.parametrize("why", [None, "it runs", "older portal", "older portal, new boot", "off", "macOS"])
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
        (home / "config.toml").write_text(OFF)
    if why == "macOS":  # Nobody has tried it there.
        monkeypatch.setattr(sys, "platform", "darwin")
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
    if not windows_starts_programs():
        pytest.skip("This computer does not let a service of Windows start a process.")
    portal, job = lazy(peer), closing_job()
    first = app(held, portal, job)
    placed(held.home, 1, 60)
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
    placed(held.home, 2)
    assert len(portal.upgrades) - portal.ahead == 1 and portal.ahead == 2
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
