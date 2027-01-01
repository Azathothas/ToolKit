"""The door of a group with real OpenSSH servers and clients, as `group_door` runs on a machine. Each home folder here
is one machine. The relay is a stand-in that carries the same bytes with the same command line as podnet."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

if not sys.platform.startswith("linux") or not Path("/usr/sbin/sshd").is_file():
    pytest.skip("Needs Linux with an OpenSSH server", allow_module_level=True)

from sshd_place import LOGIN, key_place

from dot_bridge import compute_group, compute_keys
from dot_bridge import env_access as env

PYTHON = "/usr/bin/python3"  # as on a machine
OWN_CONFIG = b"# \xe9 in an old encoding\nHost mine\n    User me"
# `pair`, `node`, `connect` and `stop` of podnet relay. The relay is a folder: a socket for each node that is there.
RELAY = """#!/usr/bin/python3 -IB
import json, os, secrets, socket, sys, threading, time
from pathlib import Path
verb, words, relay = sys.argv[2], sys.argv[3:], Path(__file__).resolve().parent.parent / "the-relay"
if (relay / "away").exists():
    print("podnet: the relay is away", file=sys.stderr); sys.exit(69)
def carry(a, b):
    while data := a(65536): b(data)
def both(one, two):
    def way(a, b):
        try: carry(a.recv, b.sendall)
        except OSError: pass
        for s in (a, b):
            try: s.shutdown(socket.SHUT_RDWR)
            except OSError: pass
    threading.Thread(target=way, args=(one, two), daemon=True).start(); way(two, one)
if verb == "pair":
    name, token = "p-" + secrets.token_hex(16), secrets.token_hex(32)
    if (relay / "two").exists() and "--no-derp" not in words:
        token = "layer-ways1+\\n" + token
    (relay / (name + ".token")).write_text(token)
    print(json.dumps({"name": name, "connect_token": token, "expires": int(time.time() * 1000) + 259200000}))
elif verb == "node":
    assert "--resume" in words
    path = relay / words[0]
    path.unlink(missing_ok=True)
    s = socket.socket(socket.AF_UNIX); s.bind(str(path)); s.listen(9)
    print(json.dumps({"event": "ready"}), flush=True)
    while True:
        far, _ = s.accept(); near = socket.socket(socket.AF_UNIX)
        try: near.connect(words[words.index("--to") + 1].removeprefix("unix:"))
        except OSError: far.close(); continue
        threading.Thread(target=both, args=(near, far), daemon=True).start()
elif verb == "connect":
    assert "--resume" in words and not any(len(w) == 64 for w in words)
    expected = (relay / (words[0] + ".token")).read_text()
    assert all(expected.splitlines()[-1] not in word for word in [*words, *os.environ.values()])
    if Path(words[words.index("--token-file") + 1]).read_text() != expected:
        print("podnet: the relay refused the connect token", file=sys.stderr); sys.exit(78)
    mode = "both" if len(expected.splitlines()) > 1 else "relay"
    with (relay / "attempts").open("a") as f: f.write(mode + "\\n")
    issue = relay / mode
    if issue.exists():
        fault = issue.read_text()
        if fault == "stall": time.sleep(16)
        if fault == "cut":
            os.write(1, b"S")
            sys.exit(69)
        if fault == "eof": sys.exit(0)
        sys.exit(int(fault))
    s = socket.socket(socket.AF_UNIX)
    until = time.monotonic() + int(words[words.index("--wait") + 1])
    while True:
        try: s.connect(str(relay / words[0])); break
        except (FileNotFoundError, ConnectionRefusedError):
            if time.monotonic() >= until:
                print("podnet: node offline", file=sys.stderr); sys.exit(75)
            time.sleep(0.1)
    def out():
        try: carry(lambda n: os.read(0, n), s.sendall); s.shutdown(1)
        except OSError: pass
    way = threading.Thread(target=out, daemon=True); way.start()
    carry(s.recv, lambda data: os.write(1, data))
    os.dup2(os.open(os.devnull, os.O_WRONLY), 1); way.join()  # The end of the target ends the output only.
    time.sleep(0.3)
    with (relay / "ended").open("a") as f: f.write("x")
"""


@pytest.fixture
def team(monkeypatch):
    """The PC side of compute_group and machines a, b and c, which are folders here."""
    top = Path(tempfile.mkdtemp(prefix="g", dir=key_place()))  # The path of a socket has to be short.
    (top / "the-relay").mkdir()
    pin = {"sha256": hashlib.sha256(RELAY.encode()).hexdigest(), "sources": ["https://127.0.0.1:9/podnet"]}
    monkeypatch.setattr(compute_group, "podnet", lambda: pin)
    # The computer of the test can have systemd and a sudo without a password. A service there gets the home folder of
    # the account and not the folder of the test, and all the machines here would share its one name.
    programs, place = compute_group.programs(), 'Path("/run/systemd/system")'
    assert programs["group_door.py"].count(place) == 1
    programs["group_door.py"] = programs["group_door.py"].replace(place, f'Path("{top}/systemd")')
    monkeypatch.setattr(compute_group, "programs", lambda: programs)
    rows, sent = {}, []

    def environment(label):
        return {**os.environ, "HOME": str(top / label), "HTTPS_PROXY": "http://proxy.test:3128"}

    class Service:
        def execute(self, label, argv, cwd=None, timeout_ms=0, output_bytes_cap=None):
            sent.append(argv)
            done = subprocess.run(argv, env=environment(label), cwd="/tmp", capture_output=True, text=True, timeout=90)
            return {"exit_code": done.returncode, "stdout": done.stdout, "stderr": done.stderr}

        def write_file(self, label, path, data):
            assert (os.stat(path).st_mode & 0o777, Path(path).read_bytes()) == (0o600, b"")
            Path(path).write_bytes(data)

    class Manager:
        home, backend, asb, service = top / "pc", None, None, Service()

        def record(self, worker):
            return json.loads(json.dumps(rows[worker]))

        def _store(self, worker, row):
            rows[worker] = row

    manager = Manager()
    manager.home.mkdir()
    monkeypatch.setattr(compute_group, "local", lambda *a: None)
    monkeypatch.setattr(compute_group, "state", lambda *a: __import__("threading").RLock())
    monkeypatch.setattr(compute_group, "leases", lambda home: ([(home, w, r) for w, r in rows.items()], True))
    monkeypatch.setattr(env, "Environments", lambda *a: manager)

    def machine(label):
        handle = "env-" + (label.encode().hex() * 32)[:32]
        (top / label / ".local/state/dot-bridge-cloud-worker/leases" / handle).mkdir(parents=True, mode=0o700)
        (top / label).chmod(0o700)
        (top / label / ".ssh").mkdir(mode=0o700)
        (top / label / ".ssh/config").write_bytes(OWN_CONFIG)
        (top / label / ".local/state/dot-bridge-group").mkdir()
        podnet = top / label / ".local/state/dot-bridge-group/podnet"
        podnet.write_text(
            RELAY.replace('Path(__file__).resolve().parent.parent / "the-relay"', f'Path("{top}/the-relay")')
        )
        pin["sha256"] = hashlib.sha256(podnet.read_bytes()).hexdigest()
        podnet.chmod(0o700)
        with compute_keys.directory(manager.home, handle, create=True):
            pass
        member = {"alias": label, "grant": time.time() + 3600, "schema": "x"}
        rows[handle] = {"state": "running", "environment_id": label, "compute": member}
        return handle

    def join(label, name="team"):
        worker = machine(label)
        compute_group.enter(manager, worker, name)
        compute_group.sync(manager, worker)
        compute_group.spread(manager, name)
        return worker

    def ssh(own, target, *command, options=(), popen=False, program="ssh"):
        """OpenSSH takes the home folder of its user from the system and not from HOME, so the paths are written out."""
        given = (
            (top / own / ".ssh/dot-bridge-group.conf").read_text().replace("    User agent\n", f"    User {LOGIN}\n")
        )
        config = top / own / "config-of-the-test"
        config.write_text(given.replace('"~/', f'"{top / own}/'))
        argv = [program, "-F", str(config), "-o", "BatchMode=yes", *options, *([target] if target else []), *command]
        pipes = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        run = subprocess.Popen if popen else subprocess.run
        return run(argv, env=environment(own), **pipes)

    yield SimpleNamespace(
        top=top,
        rows=rows,
        sent=sent,
        manager=manager,
        join=join,
        ssh=ssh,
        folder=lambda x: top / x / ".local/state/dot-bridge-group",
    )
    shutil.rmtree(top / "systemd", ignore_errors=True)  # `leave` must not ask the systemd of this computer.
    for row in rows.values():
        Service().execute(row["environment_id"], ["sh", "-c", compute_group.RUN, "_", "leave", "0"])
    shutil.rmtree(top)


def runs(folder):
    return int((folder / "runs").read_text().split("-")[0])


def until(check, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.1)
    return False


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


def test_machines_reach_each_other_by_name_and_with_files(team):
    for label in "abc":
        team.join(label)
    for own, target in ("ab", "ba", "ca", "cb"):
        done = team.ssh(own, target, "echo $HTTPS_PROXY; exit 3")
        assert (done.returncode, done.stdout) == (3, "http://proxy.test:3128\n"), done.stderr
    big = team.top / "big"
    big.write_bytes(os.urandom(3_000_000))
    done = team.ssh("a", None, str(big), f"b:{team.top}/copy", program="scp")
    assert done.returncode == 0 and (team.top / "copy").read_bytes() == big.read_bytes(), done.stderr
    config = (team.top / "a/.ssh/config").read_bytes()  # Several lists came, and the user's part is untouched.
    assert config == b"Include dot-bridge-group.conf\n" + OWN_CONFIG
    assert "tty" in team.ssh("a", "b", "echo a tty: $SSH_TTY", options=["-tt"]).stdout


def test_the_key_opens_a_shell_and_files_and_no_forward(team):
    team.join("a")
    team.join("b")
    done = team.ssh("a", "b", options=["-W", "127.0.0.1:22"])
    assert done.returncode != 0 and "prohibited" in done.stderr
    done = team.ssh("a", "b", "true", options=["-R", "20022:127.0.0.1:22", "-o", "ExitOnForwardFailure=yes"])
    assert done.returncode != 0 and "forwarding failed" in done.stderr


def test_somebody_outside_reaches_nobody_also_with_the_secret_of_the_pair(team):
    """The relay, or whoever learns the name and the token of a pair, comes as far as a server that wants a key."""
    team.join("a")
    team.join("b")
    team.join("x", "others")
    assert "Could not resolve hostname a" in team.ssh("x", "a", "true").stderr
    for name in ("pairs", "tokens"):  # What only a member has, but not a key.
        here = team.folder("x") / name
        shutil.rmtree(here) if here.is_dir() else here.unlink()
        there = team.folder("a") / name
        shutil.copytree(there, here) if there.is_dir() else shutil.copy(there, here)
    text = (team.top / "a/.ssh/dot-bridge-group.conf").read_text()
    (team.top / "x/.ssh/dot-bridge-group.conf").write_text(text)
    shutil.copy(team.folder("a") / "known_hosts", team.folder("x") / "known_hosts")
    done = team.ssh("x", "a", "true")
    assert done.returncode == 255 and "Permission denied (publickey)" in done.stderr
    # And a member that takes the name of another one has not its host key.
    pairs = json.loads((team.folder("b") / "pairs").read_text())
    (team.folder("b") / "pairs").write_text(json.dumps({**pairs, "a": pairs["b"]}))
    shutil.copy(team.folder("b") / "tokens/b", team.folder("b") / "tokens/a")
    assert "HOST IDENTIFICATION HAS CHANGED" in team.ssh("b", "a", "true").stderr


def test_a_machine_that_leaves_opens_nothing_any_more_and_its_sessions_end(team):
    team.join("a")
    worker = team.join("b")
    session = team.ssh("b", "a", "echo here; exec sleep 300", popen=True)
    assert session.stdout.readline() == "here\n"
    door = runs(team.folder("b"))
    team.rows[worker]["state"] = "cleanup_pending"  # As at the end of a lease.
    compute_group.spread(team.manager, "team")
    assert session.wait(10) != 0
    done = team.ssh("b", "a", "true")
    assert done.returncode == 255 and "Permission denied (publickey)" in done.stderr
    assert "Host b" not in (team.top / "a/.ssh/dot-bridge-group.conf").read_text()
    team.rows[worker]["state"] = "running"
    compute_group.edit(team.manager, worker, lambda member: member["group"].update(leaving=True))
    compute_group.depart(team.manager, worker)
    assert not alive(door) and not team.folder("b").exists()
    assert (team.top / "b/.ssh/config").read_bytes() == OWN_CONFIG and "group" not in team.rows[worker]["compute"]


def test_each_connection_is_ended_and_not_cut(team):
    """A session that is cut keeps a place at the other machine for 10 minutes, and that has 40."""
    team.join("a")
    team.join("b")
    for _ in range(5):
        assert team.ssh("a", "b", "true").returncode == 0
    ended = team.top / "the-relay/ended"
    assert until(lambda: ended.exists() and len(ended.read_text()) == 5)


def test_a_machine_that_wrote_a_number_from_the_future_gets_the_next_list(team):
    worker = team.join("a")
    for number in ("9" * 18, "9" * 4000, "x"):
        (team.folder("a") / "revision").write_text(number)
        compute_group.sync(team.manager, worker)
        assert (team.folder("a") / "revision").read_text() != number


@pytest.mark.parametrize(
    "own", ["Host *\n  User me\n", 'host = other "b"\n  HostName 192.0.2.7\n', "Host b #*\n ControlMaster no\nHost c\n"]
)
def test_the_settings_of_the_user_and_the_names_of_the_group_do_not_mix(team, own):
    """An own `Host b` that leads nowhere, for example with ControlMaster alone, adds to the machine of the group."""
    worker = team.join("a")
    team.join("b")
    (team.top / "dotfiles").write_text(own)
    (team.top / "dotfiles").chmod(0o640)
    (team.top / "a/.ssh/config").unlink()
    (team.top / "a/.ssh/config").symlink_to(team.top / "dotfiles")
    compute_group.sync(team.manager, worker)
    assert (team.top / "a/.ssh/config").is_symlink() and (team.top / "dotfiles").stat().st_mode & 0o777 == 0o640
    assert (team.top / "a/.ssh/config").read_text() == "Include dot-bridge-group.conf\n" + own
    text = (team.top / "a/.ssh/dot-bridge-group.conf").read_text()
    assert ("Host b\n" in text) == ("*" in own) and "Host a\n" in text


def test_a_restart_keeps_names_and_keys_and_the_door_comes_back(team):
    team.join("a")
    worker = team.join("b")
    before = dict(team.rows[worker]["compute"]["group"])
    os.kill(runs(team.folder("b")), signal.SIGKILL)
    started = time.monotonic()
    waiting = team.ssh("a", "b", "echo back", popen=True)  # It waits for a door that is away for a moment.
    time.sleep(2)
    compute_group.look(team.manager, worker)
    out, err = waiting.communicate(timeout=30)
    assert out == "back\n" and time.monotonic() - started < 15, err
    after = team.rows[worker]["compute"]["group"]
    assert all(before[k] == after[k] for k in ("client", "host", "pair", "told"))


def test_a_pair_that_is_nearly_over_is_replaced_and_the_others_learn_it(team):
    team.join("a")
    worker = team.join("b")
    path = team.folder("b") / "pair"
    old = json.loads(path.read_text())
    path.write_text(json.dumps({**old, "expires": int(time.time()) + 600}))
    compute_group.look(team.manager, worker)
    assert team.rows[worker]["compute"]["group"]["pair"] != old["name"]
    compute_group.spread(team.manager, "team")
    assert team.ssh("a", "b", "echo new").stdout == "new\n"


def test_without_a_relay_the_way_through_the_pc_is_named(team):
    team.join("a")
    team.join("b")
    (team.top / "the-relay/away").touch()
    started = time.monotonic()
    done = team.ssh("a", "b", "true")
    assert done.returncode == 255 and time.monotonic() - started < 20
    assert "the relay is away" in done.stderr and "scp -3 a.dbr:FILE b.dbr:FILE" in done.stderr


@pytest.mark.parametrize("two", [False, True])
def test_no_secret_in_arguments_or_open_files_and_an_older_list_is_refused(team, two):
    if two:
        (team.top / "the-relay/two").touch()
    worker = team.join("a")
    team.join("b")
    token = json.loads((team.folder("a") / "pair").read_text())["token"]
    assert len(token.splitlines()) == (2 if two else 1)
    assert (team.folder("b") / "tokens/a").read_bytes() == token.encode()
    done = team.ssh("b", "a", "true")
    assert done.returncode == 0
    secret = token.splitlines()[-1]
    assert secret not in json.dumps(team.sent) and secret not in json.dumps(team.rows)
    assert secret not in done.stdout + done.stderr
    lines = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout
    assert secret not in lines
    for path in team.folder("a").rglob("*"):
        assert path.is_symlink() or not path.stat().st_mode & 0o077, path
    assert not list((team.top / "a/.local/state/dot-bridge-cloud-worker").rglob("group-*"))
    team.rows[worker]["compute"]["group"]["revision"] = 0
    (team.folder("a") / "revision").write_text(str(int(time.time()) + 500))
    compute_group.sync(team.manager, worker)  # Somebody on the machine wrote that. It holds no list back.
    assert team.rows[worker]["compute"]["group"]["revision"] == int((team.folder("a") / "revision").read_text())
    (team.folder("a") / "revision").write_text(str(team.rows[worker]["compute"]["group"]["revision"] + 900_000))
    program = team.folder("a") / "group_door.py"
    compute_group.sync(team.manager, worker)
    assert program.exists() and "b" in json.loads((team.folder("a") / "pairs").read_text())


def test_a_guest_starts_its_door_by_itself(team, tmp_path):
    """With systemd the door is a service. Here only the order is seen, because no machine of a test has systemd."""
    team.join("a")
    os.kill(runs(team.folder("a")), signal.SIGKILL)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/sudo").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {tmp_path}/order\nexit 1\n')
    (tmp_path / "bin/sudo").chmod(0o755)
    (team.top / "systemd").mkdir()
    environment = {**os.environ, "HOME": str(team.top / "a"), "PATH": f"{tmp_path}/bin:{os.environ['PATH']}"}
    argv = [PYTHON, "-IB", str(team.folder("a") / "group_door.py"), "look"]
    done = subprocess.run(argv, env=environment, capture_output=True, text=True, timeout=60)
    order = (tmp_path / "order").read_text()
    assert f"ExecStart=/usr/bin/python3 -IB {team.folder('a')}/group_door.py run" in order and "Restart=always" in order
    assert json.loads(done.stdout)["up"] is True, done.stderr  # The service was refused, so the door started without.


def test_lead_connects_through_the_group_door(team, monkeypatch):
    from dot_bridge import machine_crew

    team.join("a")
    team.join("b")
    monkeypatch.setenv("HOME", str(team.top / "a"))
    # Keep the real SSH client, door and server. A tiny responder consumes the normal request frame.
    monkeypatch.setattr(machine_crew, "BOOT", """cat >/dev/null && echo 'DOT-BRIDGE-MACHINE {"result": "ok"}'""")
    assert machine_crew.ask("b", "list") == "ok"


def test_removing_an_unreachable_member_keeps_other_logins_and_detached_work(team):
    lost = team.join("a")
    team.join("b")
    team.join("c")
    jobs, foreground = [], []
    sessions = []
    try:
        for name in ("a", "a", "c"):
            session = team.ssh(
                name, "b", "setsid sleep 120 </dev/null >/dev/null 2>&1 & echo $!; echo $$; exec sleep 120", popen=True
            )
            sessions.append(session)
            jobs.append(int(session.stdout.readline()))
            foreground.append(int(session.stdout.readline()))
        team.rows[lost]["state"] = "cleanup_pending"
        compute_group.spread(team.manager, "team")
        assert until(lambda: all(s.poll() is not None for s in sessions[:2]), seconds=60)
        assert sessions[2].poll() is None
        assert all(alive(pid) for pid in jobs)
        assert team.ssh("a", "b", "true").returncode == 255
    finally:
        for child in sessions:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=60)
        for pid in jobs + foreground:
            if alive(pid):
                os.kill(pid, signal.SIGTERM)


def test_login_tries_the_relay_before_both_ways(team):
    relay = team.top / "the-relay"
    (relay / "two").touch()
    team.join("a")
    team.join("b")
    attempts = relay / "attempts"
    marker = team.top / "commands"
    for fault in ("", "69", "74", "75", "77", "78", "124", "eof", "stall", "cut", "66", "64"):
        attempts.write_text("")
        marker.write_text("")
        if fault:
            (relay / "relay").write_text(fault)
        done = team.ssh("a", "b", f"echo once >> {marker}")
        if fault in ("cut", "66", "64"):
            assert done.returncode == 255 and not marker.read_text()
            assert attempts.read_text().splitlines() == ["relay"]
        else:
            assert done.returncode == 0 and marker.read_text() == "once\n"
            assert attempts.read_text().splitlines() == (["relay", "both"] if fault else ["relay"])
    # Direct helper calls for long-lived work keep both ways from the start.
    attempts.write_text("")
    command = f"ProxyCommand={PYTHON} -IB {team.folder('a')}/group_door.py dial b"
    assert team.ssh("a", "b", "true", options=["-o", command]).returncode == 0
    assert attempts.read_text().splitlines() == ["both"]
    pair = json.loads((team.folder("b") / "pair").read_text())
    assert pair["login"]["token"] not in json.dumps([team.sent, team.rows])
    assert pair["login"]["token"] not in (team.folder("a") / "pairs").read_text()


def test_both_ways_share_one_login_deadline(team):
    from dot_bridge import group_door

    relay = team.top / "the-relay"
    (relay / "two").touch()
    team.join("a")
    team.join("b")
    for mode in ("relay", "both"):
        (relay / mode).write_text("stall")
    start = time.monotonic()
    done = team.ssh("a", "b", "true")
    assert time.monotonic() - start < group_door.TRY_S + 2
    assert done.returncode == 255 and "scp -3 a.dbr:FILE b.dbr:FILE" in done.stderr
    assert (relay / "attempts").read_text().splitlines() == ["relay", "both"]
    assert "No command was sent" in done.stderr and "may have run" not in done.stderr


def test_group_transfer_starts_on_both_ways(team):
    relay = team.top / "the-relay"
    (relay / "two").touch()
    team.join("a")
    team.join("b")
    source = team.top / "note"
    source.write_bytes(os.urandom(65537))
    result = team.ssh("a", None, str(source), f"b:{team.top}/received", program="scp")
    assert result.returncode == 0 and (team.top / "received").read_bytes() == source.read_bytes()
    assert (relay / "attempts").read_text().splitlines() == ["both"]


def test_group_process_record_needs_the_live_group_command(tmp_path, monkeypatch):
    from dot_bridge import group_door

    monkeypatch.setattr(group_door, "TOP", tmp_path)
    (tmp_path / "group_door.py").write_text(
        "import fcntl, sys\nlock = open('run.lock', 'a')\nfcntl.flock(lock, fcntl.LOCK_EX)\n"
        "print('ready', flush=True)\nsys.stdin.read()"
    )
    with subprocess.Popen(
        [sys.executable, "-IB", str(tmp_path / "group_door.py"), "run"],
        cwd=tmp_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as group:
        try:
            assert group.stdout.readline() == b"ready\n"
            for pid in (group.pid, os.getpid()):
                (tmp_path / "runs").write_text(f"{pid}-{group_door.door.birth(pid)}")
                assert group_door.running() == group.pid
        finally:
            group.communicate()


@pytest.mark.parametrize(
    "written,same", [("{top}/", True), ("{top}//", True), ("/{top}/", True), ("{top}/other/", False)]
)
def test_a_connection_is_known_by_its_path_however_many_slashes_home_has(tmp_path, monkeypatch, written, same):
    from dot_bridge import group_door

    monkeypatch.setattr(group_door, "TOP", tmp_path)
    (tmp_path / "other").mkdir()
    for folder in (tmp_path, tmp_path / "other"):
        (folder / "group_door.py").write_text("import sys; print('ready', flush=True); sys.stdin.read()")
    argv = [sys.executable, "-IB", written.format(top=tmp_path) + "group_door.py", "dial", "b"]
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as one:
        try:
            assert one.stdout.readline() == b"ready\n"
            assert (one.pid in group_door.dials()) is same
        finally:
            one.communicate()


def test_group_dials_only_select_the_proxy_command(tmp_path, monkeypatch):
    from dot_bridge import group_door

    monkeypatch.setattr(group_door, "TOP", tmp_path)
    program = os.fsencode(tmp_path / "group_door.py")
    commands = {
        201: [b"python3", b"-IB", program, b"dial", b"peer"],
        202: [b"python3", b"-IB", program, b"dial", b"peer", b"login"],
        205: [b"python3", b"-IB", program, b"dial", b"peer"],
        203: [b"editor", program, b"dial", b"peer"],
        204: [b"python3", b"-IB", program, b"dial", b"peer", b"extra"],
    }
    monkeypatch.setattr(os, "listdir", lambda path: [str(pid) for pid in commands])
    monkeypatch.setattr(Path, "read_bytes", lambda path: b"\0".join(commands[int(path.parent.name)]) + b"\0")
    monkeypatch.setattr(Path, "stat", lambda path: SimpleNamespace(st_uid=os.getuid() + (path.name == "205")))
    assert set(group_door.dials()) == {201, 202}


@pytest.mark.parametrize("record", [None, "partial", "link"])
def test_group_recovers_a_missing_process_record_from_its_lock(tmp_path, monkeypatch, record):
    from dot_bridge import group_door

    monkeypatch.setattr(group_door, "TOP", tmp_path)
    program = tmp_path / "group_door.py"
    program.write_text(
        "import fcntl, sys\n"
        "lock = open('run.lock', 'a')\n"
        "fcntl.flock(lock, fcntl.LOCK_EX)\n"
        "print('locked', flush=True)\nsys.stdin.read()\n"
    )
    if record == "link":
        (tmp_path / "runs").symlink_to(tmp_path / "absent")
    elif record is not None:
        (tmp_path / "runs").write_text(record)
    with subprocess.Popen(
        [sys.executable, "-IB", str(program), "run"], cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as group:
        try:
            assert group.stdout.readline() == b"locked\n"
            assert group_door.running() == group.pid
        finally:
            group.communicate()
    assert group_door.running() is None


@pytest.mark.parametrize("noted", [True, False])
def test_group_door_is_found_behind_a_linked_home_without_the_list_of_locks(tmp_path, monkeypatch, noted):
    """The number of a device in /proc/locks is not the one of stat on every file system."""
    from dot_bridge import group_door

    (tmp_path / "disk").mkdir()
    (tmp_path / "home").symlink_to(tmp_path / "disk")
    top, opened = tmp_path / "home", Path.open
    monkeypatch.setattr(group_door, "TOP", top)

    def no_list(path, *args, **options):
        if str(path) == "/proc/locks":
            raise FileNotFoundError(path)
        return opened(path, *args, **options)

    monkeypatch.setattr(Path, "open", no_list)
    program = top / "group_door.py"
    program.write_text(
        "import fcntl, sys\nlock = open('run.lock', 'a')\nfcntl.flock(lock, fcntl.LOCK_EX)\n"
        "print('locked', flush=True)\nsys.stdin.read()\n"
    )
    pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    with subprocess.Popen([sys.executable, "-IB", str(program), "run"], cwd=top, **pipes) as group:
        try:
            assert group.stdout.readline() == b"locked\n"
            if noted:
                (top / "runs").write_text(f"{group.pid}-{group_door.door.birth(group.pid)}")
            assert group_door.running() == group.pid
        finally:
            group.communicate()


def test_group_shutdown_reports_surviving_processes(monkeypatch):
    from dot_bridge import group_door

    monkeypatch.setattr(group_door.door, "end", lambda find: (1, {45}))
    with pytest.raises(OSError, match="1 group process"):
        group_door.shut()


@pytest.mark.parametrize("service", [True, False])
def test_leave_drains_login_children_before_the_daemon_can_exit(tmp_path, monkeypatch, service):
    from contextlib import nullcontext
    from dot_bridge import group_door

    top = tmp_path / "group"
    top.mkdir()
    (top / "pair").write_text("{}")
    monkeypatch.setattr(group_door, "TOP", top)
    monkeypatch.setattr(group_door, "SYSTEMD", tmp_path if service else tmp_path / "absent")
    monkeypatch.setattr(group_door.subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(group_door, "alone", nullcontext)
    monkeypatch.setattr(group_door, "ssh_config", lambda text: None)
    monkeypatch.setattr(group_door, "dials", set)
    monkeypatch.setattr(group_door, "running", lambda: 15 if (top / "pair").exists() else None)
    monkeypatch.setattr(group_door.door, "descendants", lambda roots: {15, 16} if list(roots) == [15] else set())
    visits = []
    monkeypatch.setattr(group_door.door, "end", lambda find: (visits.append(find()), set()))
    assert group_door.leave() == {"left": True}
    assert visits[0] == ({16} if service else {15, 16})


def test_recorded_group_command_must_own_the_daemon_lock(tmp_path, monkeypatch):
    from dot_bridge import group_door

    monkeypatch.setattr(group_door, "TOP", tmp_path)
    program = tmp_path / "group_door.py"
    program.write_text("import sys\nprint('started', flush=True)\nsys.stdin.read()\n")
    (tmp_path / "run.lock").touch()
    with subprocess.Popen(
        [sys.executable, "-IB", str(program), "run"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as starter:
        try:
            assert starter.stdout.readline() == b"started\n"
            (tmp_path / "runs").write_text(f"{starter.pid}-{group_door.door.birth(starter.pid)}")
            assert group_door.running() is None
        finally:
            starter.communicate()


def test_recorded_group_still_owns_its_unlinked_lock(tmp_path, monkeypatch):
    from dot_bridge import group_door

    monkeypatch.setattr(group_door, "TOP", tmp_path)
    program = tmp_path / "group_door.py"
    program.write_text(
        "import fcntl, sys\nlock = open('run.lock', 'a')\nfcntl.flock(lock, fcntl.LOCK_EX)\n"
        "print('locked', flush=True)\nsys.stdin.read()\n"
    )
    with subprocess.Popen(
        [sys.executable, "-IB", str(program), "run"], cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as group:
        try:
            assert group.stdout.readline() == b"locked\n"
            (tmp_path / "runs").write_text(f"{group.pid}-{group_door.door.birth(group.pid)}")
            (tmp_path / "run.lock").unlink()
            assert group_door.running() == group.pid
        finally:
            group.communicate()
