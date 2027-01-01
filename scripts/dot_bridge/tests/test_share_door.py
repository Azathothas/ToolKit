"""The door of a shared machine with a real OpenSSH server and client: `share_door` as it runs on a machine."""

import contextlib
import json
import os
import secrets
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

from sshd_place import LOGIN, key_place  # noqa: E402
from test_compute_draft import lease  # noqa: E402, F401
from test_compute_share import owner  # noqa: E402, F401
from test_lease_locks import live  # noqa: E402, F401

from dot_bridge import compute_share, share_door, share_folder

PYTHON = "/usr/bin/python3"  # as on a machine
# Of this run alone: a door ends every process with its mark, also those of another run on the same computer.
A, B = secrets.token_hex(8), secrets.token_hex(8)


HELD = "sleep 306"
# A job of root on a machine whose sudo asks for a password: the system refuses each signal to it.
HOLDS = """LOOK_S = 1
def refusing(real, pid_of):
    def signalled(target, number):
        if Path("PLACE").exists():
            with contextlib.suppress(FileNotFoundError):
                if Path(f"/proc/{pid_of(target)}/cmdline").read_bytes() == b"sleep\\x00306\\x00":
                    raise PermissionError
        return real(target, number)
    return signalled
os.kill = refusing(os.kill, int)
signal.pidfd_send_signal = refusing(signal.pidfd_send_signal, lambda handle: next(
    line.split()[1] for line in Path(f"/proc/self/fdinfo/{handle}").read_text().splitlines() if line[:4] == "Pid:"))
"""


@pytest.fixture
def home():
    with tempfile.TemporaryDirectory(prefix="dbt-", dir=key_place(), ignore_cleanup_errors=True) as folder:
        yield Path(folder)


@pytest.fixture
def machine(tmp_path, home):
    """A home folder with the program, and the keys of two receivers."""
    env = {k: v for k, v in os.environ.items() if k != share_door.MARK}
    env.update(HOME=str(home), HTTPS_PROXY="http://proxy.test:3128", HTTP_PROXY="http://name:word@proxy.test:3128")
    keys = {}
    for who in ("bob", "eve"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(tmp_path / who)], check=True)
        keys[who] = share_folder.public_key((tmp_path / f"{who}.pub").read_text())
    said, revision = {}, [0]
    held = tmp_path / "held"  # While it is there, nobody ends a program with the words of HELD.

    def apply(shares, rev=None):
        revision[0] = rev or revision[0] + 1
        spec = json.dumps({"revision": revision[0], "shares": shares})
        program = compute_share.PROGRAM.read_text()
        if held.exists():
            program = program.replace("LOOK_S = 30", HOLDS.replace("PLACE", str(held))).replace(
                '"sudo", "-n"', '"false"'
            )
        argv = [PYTHON, "-IB", "-c", program, "apply", spec]
        done = subprocess.run(argv, env=env, cwd="/tmp", capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        out = json.loads(done.stdout)
        said.update({ident: share["host_key"] for ident, share in out.get("shares", {}).items()})
        return out

    def door(who="bob", minutes=10, **more):
        return {"key": keys[who], "until": time.time() + 60 * minutes, "port": None, **more}

    def ssh(ident, who, *command, popen=False, port=None, **options):
        known = tmp_path / f"known-{ident}"
        known.write_text(f"box {said.get(ident, keys['eve'])}\n")
        # The bytes of `serve` as they come through a login of the owner, whose shell can print something first.
        carry = f"ProxyCommand=sh -c 'echo hello from a login file; {compute_share.SERVE}' _ {ident}"
        way = ["-p", str(port)] if port else ["-o", carry]
        argv = ["ssh", "-F", "none", *way, "-i", str(tmp_path / who)]
        for option in ("HostKeyAlias=box", f"UserKnownHostsFile={known}", "StrictHostKeyChecking=yes", "BatchMode=yes"):
            argv += ["-o", option]
        argv += ["-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "127.0.0.1", *command]
        run = subprocess.Popen if popen else subprocess.run
        pipes = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return run(argv, env=env, **pipes, **options)

    top = home / ".local/state/dot-bridge-shares"
    yield SimpleNamespace(home=home, apply=apply, door=door, ssh=ssh, keys=keys, top=top, env=env, held=held)
    held.unlink(missing_ok=True)
    apply({})


def until(check, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.1)
    return False


def commands():
    for name in os.listdir("/proc"):
        if name.isdigit() and running(name):
            with contextlib.suppress(OSError):
                yield Path(f"/proc/{name}/cmdline").read_bytes()


def running(pid):
    """A zombie has ended: on a test machine nobody may reap it."""
    fields = share_door.read(Path(f"/proc/{pid}/stat")).rpartition(")")[2].split()
    return bool(fields) and fields[0] != "Z"


def test_the_receivers_key_opens_the_door_and_no_other_does(machine):
    machine.apply({A: machine.door("bob"), B: machine.door("eve")})
    done = machine.ssh(A, "bob", "echo $DOT_BRIDGE_SHARE $HTTPS_PROXY [$HTTP_PROXY]; exit 3")
    assert (done.returncode, done.stdout.split()) == (3, [A, "http://proxy.test:3128", "[]"]), done.stderr
    assert "/usr/bin" in machine.ssh(A, "bob", "echo $PATH").stdout
    refused = machine.ssh(A, "eve", "true")
    assert refused.returncode == 255 and "Permission denied (publickey)" in refused.stderr
    assert machine.ssh(B, "eve", "true").returncode == 0

    def state():
        return machine.apply({A: machine.door("bob"), B: machine.door("eve")})["shares"]

    assert until(lambda: not state()[A]["sessions"])
    seen = state()
    assert (seen[A]["logins"], seen[A]["sessions"], seen[B]["logins"]) == (2, 0, 1)
    assert abs(seen[A]["last_login"] - time.time()) < 60


def test_files_and_forwards_work_as_on_any_machine(machine, tmp_path):
    machine.apply({A: machine.door()})
    big = tmp_path / "big"
    big.write_bytes(os.urandom(3_000_000))
    config = f"ProxyCommand=sh -c '{compute_share.SERVE}' _ {A}"
    options = ["-F", "none", "-i", str(tmp_path / "bob"), "-o", config, "-o", "HostKeyAlias=box"]
    options += ["-o", f"UserKnownHostsFile={tmp_path / f'known-{A}'}", "-o", "IdentityAgent=none"]
    machine.ssh(A, "bob", "true")  # writes the pin file
    env = {**os.environ, "HOME": str(machine.home)}
    subprocess.run(["scp", "-q", *options, str(big), f"box:{tmp_path}/copy"], check=True, env=env, timeout=60)
    assert (tmp_path / "copy").read_bytes() == big.read_bytes()


def test_taking_it_back_ends_everything_of_this_receiver_and_nothing_else(machine):
    machine.apply({A: machine.door("bob"), B: machine.door("eve")})
    owners = subprocess.Popen(["sleep", "300"])
    busy = "setsid nohup sleep 301 >/dev/null 2>&1 & echo $!; trap '' TERM HUP; echo $$; while :; do sleep 1; done"
    mine, other = machine.ssh(A, "bob", busy, popen=True), machine.ssh(B, "eve", busy, popen=True)
    try:
        bobs, eves = ([int(one.stdout.readline()) for _ in range(2)] for one in (mine, other))
        assert all(map(running, bobs + eves))
        assert machine.apply({A: machine.door("bob"), B: machine.door("eve")})["shares"][A]["sessions"] == 1
        started = time.monotonic()
        out = machine.apply({B: machine.door("eve")})
        assert time.monotonic() - started < 10 and out["ended"] >= 3 and list(out["shares"]) == [B]
        assert until(lambda: not any(map(running, bobs))) and mine.wait(15) != 0
        assert all(map(running, eves)) and other.poll() is None and owners.poll() is None
        assert machine.ssh(A, "bob", "true").returncode == 255 and not (machine.top / A).exists()
    finally:
        machine.apply({})
        for one in (mine, other, owners):
            one.kill()
            one.communicate()
    assert until(lambda: not any(map(running, eves)))


# A job whose parent has ended and whose environment has no mark any more. sudo leaves exactly that behind.
SUDO = "sudo -n" if subprocess.run(["sh", "-c", "sudo -n true"], capture_output=True).returncode == 0 else ""
LOST = {
    "clean": "env -i /bin/sh -c 'nohup sleep 304 >/dev/null 2>&1 & echo $!'",
    # The job tells its own number. The newest `sleep` of the machine can be that of another test.
    "own session": "env -i setsid /bin/sh -c '"
    'setsid sh -c "echo \\$\\$; exec sleep 304 >/dev/null 2>&1" & sleep 0.3' + "'",
    **({"sudo": f"{SUDO} sh -c 'nohup sleep 304 >/dev/null 2>&1 & echo $!'"} if SUDO else {}),
}


@pytest.mark.parametrize("how", LOST)
@pytest.mark.parametrize("connected", [False, True])
def test_a_job_that_nothing_names_ends_with_the_share(machine, how, connected):
    machine.apply({A: machine.door("bob"), B: machine.door("eve")})
    eves = int(machine.ssh(B, "eve", LOST[how]).stdout)
    if connected:
        session = machine.ssh(A, "bob", LOST[how] + "; sleep 60", popen=True)
        job = int(session.stdout.readline())
    else:
        job = int(machine.ssh(A, "bob", LOST[how]).stdout)  # The login returns although the job goes on.
    assert running(job) and running(eves)
    out = machine.apply({B: machine.door("eve")})
    assert out["ended"] >= 1 and until(lambda: not running(job), 5) and running(eves)
    if connected:
        assert session.wait(15) != 0 and session.communicate()
    machine.apply({})
    assert until(lambda: not running(eves), 5)


def test_a_job_ends_with_the_time_of_its_share_also_without_the_owner(machine):
    machine.apply({A: machine.door("bob", minutes=0.05)})
    job = int(machine.ssh(A, "bob", LOST["clean"]).stdout)
    assert running(job) and until(lambda: not running(job), 8)


def test_a_connection_that_left_a_job_is_no_open_one(machine):
    machine.apply({A: machine.door("bob")})
    job = int(machine.ssh(A, "bob", LOST["clean"]).stdout)

    def seen():
        return machine.apply({A: machine.door("bob")})["shares"][A]

    assert until(lambda: not seen()["sessions"], 5) and seen()["logins"] == 1 and running(job)
    os.kill(job, signal.SIGKILL)
    assert until(lambda: not list((machine.top / A / "run").iterdir()), 5) and seen()["logins"] == 1


@pytest.mark.parametrize("way", ["taken back", "taken back while connected", "its time"])
def test_a_job_that_cannot_be_ended_is_told_until_it_is_gone(machine, way):
    """The door alone, with a process that takes no signal of its user. `withdrawn` must not be said while it runs."""
    machine.held.touch()
    machine.apply({A: machine.door("bob", minutes=0.05 if way == "its time" else 10), B: machine.door("eve")})
    start = f"env -i sh -c 'nohup {HELD} >/dev/null 2>&1 & echo $!'"
    if way == "taken back while connected":
        session = machine.ssh(A, "bob", start + "; sleep 60", popen=True)
        job = int(session.stdout.readline())
    else:
        job = int(machine.ssh(A, "bob", start).stdout)
    if way == "its time":
        time.sleep(5)  # The time is over, and the door has tried it by itself.
    for _ in range(3):
        out = machine.apply({B: machine.door("eve")})
        assert running(job) and "1 of its programs did not end" in out["failed"].get(A, "told as ended"), out
        assert machine.ssh(A, "bob", "true").returncode == 255 and machine.ssh(B, "eve", "true").returncode == 0
    if way == "taken back while connected":
        assert session.wait(15) != 0 and session.communicate()
    machine.held.unlink()
    out = machine.apply({B: machine.door("eve")})
    assert out["failed"] == {} and not (machine.top / A).exists() and until(lambda: not running(job), 5)
    assert not any(b"door.py" in line and A.encode() in line for line in commands())


def test_the_door_ends_such_a_job_by_itself_as_soon_as_it_can(machine):
    machine.held.touch()
    machine.apply({A: machine.door("bob", minutes=0.05)})
    job = int(machine.ssh(A, "bob", f"env -i sh -c 'nohup {HELD} >/dev/null 2>&1 & echo $!'").stdout)
    time.sleep(5)
    assert running(job)
    machine.held.unlink()
    assert until(lambda: not running(job), 8) and until(lambda: not list((machine.top / A / "run").glob("*.jobs")), 5)


def test_a_machine_that_cannot_keep_account_starts_no_login(machine, monkeypatch, tmp_path):
    """Else a job could stay after the end, and nobody would say so."""
    program = tmp_path / "door.py"
    program.write_text(compute_share.PROGRAM.read_text().replace("SUBREAPER = 36", "SUBREAPER = 9999"))
    monkeypatch.setattr(compute_share, "PROGRAM", program)
    machine.apply({A: machine.door("bob")})
    done = machine.ssh(A, "bob", "echo in")
    assert done.returncode == 255 and done.stdout == "", done
    assert "cannot keep account of the programs of a share (Invalid argument)" in done.stderr
    assert not list((machine.top / A / "run").iterdir())


@pytest.mark.parametrize("roots", [False, True])
def test_a_number_that_went_to_another_process_is_not_hit(monkeypatch, roots):
    """The process of the last look has ended, and the system gave its number to somebody else before the signal."""
    other = subprocess.Popen(["sleep", "300"])
    real, looks = share_door.birth, []
    found = [{other.pid}]
    monkeypatch.setattr(share_door, "birth", lambda pid: looks.append(pid) or ("1" if len(looks) == 1 else real(pid)))
    helped, run = [], subprocess.run
    if roots:  # The first signal is refused, and the helper of sudo is asked, here without sudo.

        def closed(*words):
            raise PermissionError

        def helper(argv, **options):
            helped.append(run([PYTHON if word == sys.executable else word for word in argv[2:]], **options))

        monkeypatch.setattr(share_door.os, "pidfd_open", closed)
        monkeypatch.setattr(share_door.subprocess, "run", helper)
    try:
        assert share_door.end(lambda: found.pop() if found else set())[0] == 1
        assert other.poll() is None and len(helped) == roots
        if roots:  # And with the right start time it does its work.
            helper(["sudo", "-n", PYTHON, "-IB", "-c", share_door.source(), "strike", f"{other.pid}-{real(other.pid)}"])
            assert other.wait(5) == -signal.SIGKILL
    finally:
        other.kill()
        other.wait()


def test_a_job_that_exits_after_the_last_signal_is_not_reported(monkeypatch):
    # One job cannot be killed. Its keeper can have a short-lived helper on any scan.
    held = max(os.getpid(), os.getppid()) + 1
    births = {held: "1"}
    helpers = 0

    def find():
        nonlocal helpers
        helpers += 1
        helper = held + helpers
        births[helper] = "2"
        return set(births)

    def strike(pid, born, number):
        if pid != held:
            del births[pid]

    monkeypatch.setattr(share_door, "birth", births.get)
    monkeypatch.setattr(share_door, "descendants", set)
    monkeypatch.setattr(share_door, "strike", strike)
    monkeypatch.setattr(share_door.time, "sleep", lambda seconds: None)
    assert share_door.end(find) == (helpers, {held})


def test_a_new_child_is_found_before_cleanup_reports_success(monkeypatch):
    first = max(os.getpid(), os.getppid()) + 1
    current = first

    def leave_child(pid, born, number):
        nonlocal current
        assert pid == current
        current += 1

    monkeypatch.setattr(share_door, "birth", lambda pid: "1" if pid == current else None)
    monkeypatch.setattr(share_door, "descendants", set)
    monkeypatch.setattr(share_door, "strike", leave_child)
    monkeypatch.setattr(share_door.time, "sleep", lambda seconds: None)
    assert share_door.end(lambda: {current}) == (current - first, {current})


def test_a_job_that_does_not_end_is_told_and_the_next_look_tries_again(tmp_path, monkeypatch):
    """As one of root on a machine whose sudo asks for a password. The door is shut all the same."""
    folder = tmp_path / A
    (folder / "run").mkdir(parents=True)
    (folder / "until").write_text(str(time.time() + 60))
    job = subprocess.Popen(["sleep", "300"])
    monkeypatch.setattr(share_door, "root", lambda: tmp_path)
    monkeypatch.setattr(share_door, "members", lambda ident, doors, unverified: {job.pid})
    with monkeypatch.context() as patch, pytest.raises(OSError, match="1 of its programs did not end"):
        # Only here, where nothing can end. The next look needs its waits: a killed job takes a moment to go.
        patch.setattr(share_door.time, "sleep", lambda seconds: None)
        patch.setattr(share_door.os, "pidfd_open", lambda pid: (_ for _ in ()).throw(PermissionError))
        patch.setattr(share_door.subprocess, "run", lambda *a, **k: None)
        share_door.close(folder)
    assert folder.exists() and not (folder / "until").exists()
    assert share_door.close(folder) == 1 and not folder.exists() and job.wait(5) < 0


def test_the_end_cuts_a_running_session_and_a_later_end_does_not(machine, tmp_path, monkeypatch):
    # Advance the keeper's clock only after both sessions are open and the renewal is published.
    # Key generation, two SSH handshakes and the update may take longer than the original grant.
    advance = tmp_path / "past-original-deadline"
    program = tmp_path / "door.py"
    original = 'float(read(folder / "until") or 0) - time.time()'
    clock = f"(4 if Path({str(advance)!r}).exists() else 0)"
    source = compute_share.PROGRAM.read_text()
    assert source.count(original) == 1
    program.write_text(source.replace(original, original.replace("time.time()", clock)))
    monkeypatch.setattr(compute_share, "PROGRAM", program)
    machine.apply({A: machine.door("bob", until=3), B: machine.door("eve", until=3)})
    mine, other = (machine.ssh(i, who, "echo up; sleep 60", popen=True) for i, who in ((A, "bob"), (B, "eve")))
    try:
        assert mine.stdout.readline() == other.stdout.readline() == "up\n"
        machine.apply({A: machine.door("bob", until=3), B: machine.door("eve", until=60)})
        advance.touch()
        assert mine.wait(20) != 0 and machine.ssh(A, "bob", "true").returncode != 0
        time.sleep(2)
        assert other.poll() is None and machine.ssh(B, "eve", "true").returncode == 0
    finally:
        for one in (mine, other):
            one.kill()
            one.communicate()


def test_an_older_list_is_ignored(machine):
    machine.apply({A: machine.door()}, rev=5)
    machine.apply({}, rev=6)
    assert machine.apply({A: machine.door()}, rev=5) == {"older": 6} and not (machine.top / A).exists()
    machine.apply({A: machine.door()}, rev=7)
    assert machine.ssh(A, "bob", "true").returncode == 0


def test_a_door_keeps_its_host_key_over_a_restart_of_the_machine(machine):
    first = machine.apply({A: machine.door()})["shares"][A]["host_key"]
    assert first == machine.apply({A: machine.door()})["shares"][A]["host_key"]
    assert (machine.top.stat().st_mode & 0o777, (machine.top / A / "host").stat().st_mode & 0o777) == (0o700, 0o600)


def test_the_way_over_the_tailnet_ends_by_itself(machine):
    """A listener on the loopback, which the node of the guest serves. The owner's PC is off when the time is over."""
    node = machine.home / ".dtn/bin/tailscale"
    node.parent.mkdir(parents=True)
    node.write_text(f'#!/bin/sh\necho "$@" >> {machine.home}/served\n')
    node.chmod(0o755)
    port = 20_000 + os.getpid() % 9_000
    machine.apply({A: machine.door("bob", minutes=0.15, port=port), B: machine.door("eve")})
    assert (machine.home / "served").read_text() == f"serve --bg --tcp={port} tcp://127.0.0.1:{port}\n"
    listener = int((machine.top / A / "listener").read_text().split("-")[0])
    machine.apply({A: machine.door("bob", minutes=0.15, port=port), B: machine.door("eve")})
    assert listener == int((machine.top / A / "listener").read_text().split("-")[0])  # one listener, not two
    assert machine.ssh(A, "bob", "id -un", port=port).returncode == 0
    assert machine.ssh(A, "eve", "true", port=port).returncode == 255
    session = machine.ssh(A, "bob", "setsid sleep 302 >/dev/null 2>&1 & echo $!; sleep 60", popen=True, port=port)
    job = int(session.stdout.readline())
    assert session.wait(30) != 0 and until(lambda: not running(job) and not running(listener))
    machine.apply({B: machine.door("eve")})
    assert f"serve --tcp={port} off" in (machine.home / "served").read_text()
    # After a restart of the machine the listener is gone, and the next look of the lease timer brings it back.
    machine.apply({A: machine.door("bob", port=port)})
    os.kill(int((machine.top / A / "listener").read_text().split("-")[0]), signal.SIGKILL)
    machine.apply({A: machine.door("bob", port=port)})
    assert machine.ssh(A, "bob", "true", port=port).returncode == 0


def test_a_failed_door_is_told_and_costs_no_other(machine):
    out = machine.apply({A: machine.door("bob", port=20_000 + os.getpid() % 9_000), B: machine.door("eve")})
    assert "tailscale" in out["failed"][A] and machine.ssh(B, "eve", "true").returncode == 0


def test_the_whole_way_from_the_folder_to_the_machine(machine, tmp_path):
    """The receiver's `ssh -F`, the proxy of the owner's PC with its record, the login, the door, and the end."""
    folder, home = tmp_path / "bob 100%done", tmp_path / "profile"
    folder.mkdir()
    shutil.copy(tmp_path / "bob", folder / "key")
    record = tmp_path / "record.json"
    machine.apply({A: machine.door()})
    entry = {"id": A, "way": "this PC", "until": time.time() + 600, "ended": None}
    record.write_text(json.dumps({"compute": {"shares": {"bob": entry}}}))
    driver = tmp_path / "driver.py"
    driver.write_text(f"""
import json, sys
sys.path.insert(0, {str(Path(compute_share.__file__).parents[1])!r})
from dot_bridge import compute_admission, compute_session, compute_share
class Manager:
    home = None
    def record(self, worker): return json.load(open({str(record)!r}))
compute_session.resolve_handle = lambda manager, host: host
compute_admission.authorize = lambda *a, **k: None
# The login of the owner: the same command, with a shell of the machine in place of ssh.
compute_admission.connect = lambda manager, args: (None, args.capture(args.remote_command, None).returncode)
compute_share.WATCH_S = 0.3
sys.exit(compute_share.run_carry(Manager(), sys.argv[1], sys.argv[2]))
""")
    where = [f"ProxyCommand {sys.executable} {driver} dev bob"]
    host_key = " ".join((machine.top / A / "host.pub").read_text().split()[:2])
    names = dict(key=str(folder / "key"), known=str(folder / "known_hosts"))
    text = share_folder.block("dev", "0" * 12, "Linux. Yours until later.", where=where, **names)
    share_folder.put(folder, "dev", "0" * 12, text, host_key)
    argv = ["ssh", "-F", str(folder / "ssh_config"), "-l", LOGIN, "dev"]
    env = {**os.environ, "HOME": str(machine.home)}
    done = subprocess.run([*argv, "echo $DOT_BRIDGE_SHARE"], capture_output=True, text=True, env=env, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (0, A + "\n", ""), done
    session = subprocess.Popen(
        [*argv, "echo up; sleep 60"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
    )
    assert session.stdout.readline() == "up\n"
    # Taken back in the record alone: the machine was not told.
    record.write_text(json.dumps({"compute": {"shares": {"bob": {**entry, "ended": time.time()}}}}))
    assert session.wait(15) == 255 and "The owner ended this share" in session.communicate()[1]
    for told in (False, True):  # And the same words after `compute share dev --off`, for as long as he has the folder.
        done = subprocess.run([*argv, "true"], capture_output=True, text=True, env=env, timeout=60)
        assert done.returncode == 255 and "lease_share_ended" in done.stderr and not home.exists()
        assert "not shared with bob, or not any more" in done.stderr and "resolve" not in done.stderr
        if not told:
            share_folder.drop(folder, "dev", "0" * 12, host_key, ended=True)


def test_the_folder_of_a_share_that_was_taken_back_opens_no_later_one(owner, machine, tmp_path, monkeypatch):  # noqa: F811
    """Somebody has a copy of bob's old folder. bob gets the machine again, and only his new folder opens it."""

    def on_machine(manager, row, argv, timeout=90):
        done = subprocess.run(argv, env=machine.env, cwd="/tmp", capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return done.stdout

    monkeypatch.setattr(compute_share, "on_machine", on_machine)

    def login(folder, ident):
        """The way of this folder's ssh_config, and whoever has the copy leaves out what stands in his way."""
        (key,) = [path for path in folder.glob("key*") if not path.suffix]
        argv = [
            "ssh",
            "-F",
            str(folder / "ssh_config"),
            "-l",
            LOGIN,
            "-i",
            str(key),
            "-o",
            "BatchMode=yes",
        ]
        argv += ["-o", f"ProxyCommand=sh -c '{compute_share.SERVE}' _ {ident}", "-o", "StrictHostKeyChecking=no"]
        argv += ["-o", "UserKnownHostsFile=/dev/null", "dev", "echo in"]
        pipes = dict(stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        return subprocess.run(argv, env=machine.env, **pipes)

    copy = tmp_path / "copy"
    assert owner.run("dev", "--to", "bob")[1] == 0
    first = owner.entry()["id"]
    shutil.copytree(owner.folder, copy)
    assert login(owner.folder, first).stdout == login(copy, first).stdout == "in\n"
    assert owner.run("dev", "--off")[1] == 0 and login(copy, first).returncode == 255
    assert owner.run("dev", "--to", "bob")[1] == 0
    second = owner.entry()["id"]
    done = login(copy, second)
    assert done.returncode == 255 and "Permission denied (publickey)" in done.stderr and done.stdout == "", done
    assert login(owner.folder, second).stdout == "in\n"


def test_the_owner_closes_the_way_over_the_tailnet_and_opens_it_again(machine):
    node = machine.home / ".dtn/bin/tailscale"
    node.parent.mkdir(parents=True)
    node.write_text(f'#!/bin/sh\necho "$@" >> {machine.home}/served\n')
    node.chmod(0o755)
    one = 20_000 + os.getpid() % 4_000
    two = one + 4_500
    machine.apply({A: machine.door("bob", port=one)})
    session = machine.ssh(A, "bob", "echo up; sleep 60", popen=True, port=one)
    assert session.stdout.readline() == "up\n"
    machine.apply({A: machine.door("bob")})  # `compute share dev --to bob` without --tailnet
    assert session.wait(15) != 0 and machine.ssh(A, "bob", "true", port=one).returncode == 255
    assert machine.ssh(A, "bob", "true").returncode == 0
    machine.apply({A: machine.door("bob", port=two)})
    assert machine.ssh(A, "bob", "true", port=two).returncode == 0
    machine.apply({})
    served = (machine.home / "served").read_text().splitlines()
    assert [f"serve --tcp={port} off" in served for port in (one, two)] == [True, True]


def test_a_folder_that_cannot_be_removed_holds_back_no_other_end(machine):
    machine.apply({A: machine.door("bob"), B: machine.door("eve")})
    blocked = machine.top / A / "run/x"
    (blocked / "y").mkdir(parents=True)
    blocked.chmod(0)
    try:
        out = machine.apply({})
        assert list(out["failed"]) == [A] and not (machine.top / B).exists()
        assert machine.ssh(A, "bob", "true").returncode == 255
    finally:
        blocked.chmod(0o700)
    assert machine.apply({})["failed"] == {} and not (machine.top / A).exists()


def test_a_job_that_was_started_with_sudo_ends_too(tmp_path):
    """Nobody but root reads the environment of such a job. Here a program stands in for sudo and names one process."""
    job = subprocess.Popen(["sleep", "300"], env={**os.environ, share_door.MARK: A})
    other = subprocess.Popen(["sleep", "300"], env={**os.environ, share_door.MARK: B})
    hidden = {f"/proc/{one.pid}/environ" for one in (job, other)}
    read, run, asked = Path.read_bytes, subprocess.run, []

    def closed(path):
        if str(path) in hidden:
            raise PermissionError
        return read(path)

    def sudo(argv, **options):
        asked.append(argv)
        return run(argv[2:], **options)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(Path, "read_bytes", closed)
            patch.setattr(subprocess, "run", sudo)
            patch.setattr(share_door, "root", lambda: tmp_path)
            found = share_door.members(A)
        assert found == {job.pid} and asked[0][:2] == ["sudo", "-n"] and hidden <= set(asked[0])
    finally:
        for one in (job, other):
            one.kill()
            one.wait()


@pytest.mark.parametrize("name", ["x", "1-2", "a-b-c", "1-2-3-4"])
def test_senseless_files_of_one_receiver_hold_back_no_end(machine, name):
    """bob can write into the folder of the doors. That keeps neither his end nor the one of another receiver."""
    machine.apply({A: machine.door("bob"), B: machine.door("eve")})
    job = machine.ssh(A, "bob", "setsid sleep 303 >/dev/null 2>&1 & echo $!")
    (machine.top / A / "run" / f"{name}.log").touch()
    (machine.top / A / "listener").write_text(name)
    out = machine.apply({B: machine.door("eve")})
    assert list(out["shares"]) == [B] and not (machine.top / A).exists(), out
    assert until(lambda: not running(int(job.stdout)))


@pytest.mark.parametrize("written", ["9" * 4300, "9" * 5000, str(2**60), "x", "", "-7"])
def test_a_senseless_revision_is_none(machine, written):
    machine.apply({A: machine.door("bob")})
    (machine.top / "revision").write_text(written)
    out = machine.apply({})
    assert "older" not in out and not (machine.top / A).exists()
    assert machine.apply({A: machine.door("bob")}, rev=1) == {"older": 2}  # The order of the lists still counts.


@pytest.mark.parametrize("name", ["seen", "port", "listener", "run/1-2-3.log", "seen.new", "../revision", "../lock"])
@pytest.mark.parametrize("kind", ["pipe", "endless", "folder"])
def test_what_a_receiver_puts_at_the_place_of_a_file_holds_back_no_end(machine, name, kind):
    """Opening a pipe waits for ever, and a link can lead to something without an end."""
    machine.apply({A: machine.door("bob"), B: machine.door("eve")})
    place = machine.top / A / name
    place.unlink(missing_ok=True)
    {"pipe": os.mkfifo, "endless": lambda path: path.symlink_to("/dev/zero"), "folder": os.mkdir}[kind](place)
    started = time.monotonic()
    assert B in machine.apply({A: machine.door("bob"), B: machine.door("eve")})["shares"]
    machine.apply({})
    assert not (machine.top / A).exists() and not (machine.top / B).exists() and time.monotonic() - started < 10


def test_no_number_of_a_receiver_takes_the_order_from_the_lists(machine):
    """An older list that is still on its way must not open the door again, whatever was in the file before."""
    for number in ("9" * 15, "9" * 19, str(10**6 + 7)):
        machine.apply({A: machine.door("bob")}, rev=5)
        (machine.top / "revision").write_text(number)
        machine.apply({}, rev=6)
        assert machine.apply({A: machine.door("bob")}, rev=5) == {"older": 6} and not (machine.top / A).exists()
        (machine.top / "revision").unlink()


@pytest.mark.parametrize("claimed", ["init", "parent", "unmarked"])
@pytest.mark.parametrize("hint", ["listener", ".log", ".jobs"])
def test_a_note_cannot_claim_an_unrelated_process(tmp_path, monkeypatch, hint, claimed):
    monkeypatch.setattr(share_door, "root", lambda: tmp_path)
    folder = tmp_path / A
    (folder / "run").mkdir(parents=True)
    unmarked = subprocess.Popen(["sleep", "60"])
    # The pipe announces that exec installed the mark and that the unmarked child is running.
    program = "import subprocess, sys; child = subprocess.Popen(['sleep', '60'], env={}); print(child.pid, flush=True); sys.stdin.read(); child.terminate(); child.wait()"
    marked = subprocess.Popen(
        [sys.executable, "-c", program],
        env={**os.environ, share_door.MARK: A},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    child_pid = int(marked.stdout.readline())
    sent = set()
    monkeypatch.setattr(share_door, "strike", lambda pid, *_: sent.add(pid))
    monkeypatch.setattr(share_door.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=""))
    monkeypatch.setattr(share_door.time, "sleep", lambda _: None)
    try:
        pid = {"init": 1, "parent": os.getppid(), "unmarked": unmarked.pid}[claimed]
        note = f"{pid}-{share_door.birth(pid)}"
        if hint == "listener":
            (folder / hint).write_text(note)
            share_door.close_listener(folder, A)
        else:
            (folder / "run" / f"0-{note}{hint}").touch()
        share_door.end(lambda: share_door.members(A) - sent)
        assert sent == {marked.pid, child_pid}
    finally:
        marked.communicate()
        unmarked.kill()
        unmarked.wait()


def test_protected_roots_do_not_open_their_subtrees(monkeypatch):
    roots = {1, os.getpid(), os.getppid()}
    child = subprocess.Popen(["sleep", "60"])
    sent = set()
    monkeypatch.setattr(share_door, "strike", lambda pid, *_: sent.add(pid))
    monkeypatch.setattr(share_door.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=""))
    monkeypatch.setattr(share_door.time, "sleep", lambda _: None)
    try:
        # The mocked waits do not advance a kernel tick. This child already existed before discovery.
        after_birth = (int(share_door.birth(child.pid)) + 1) * 1_000_000_000 // os.sysconf("SC_CLK_TCK")
        monkeypatch.setattr(share_door.time, "clock_gettime_ns", lambda clock: after_birth)
        assert share_door.descendants(roots) == set()
        share_door.end(lambda: roots | {child.pid})
        assert sent == {child.pid}
    finally:
        child.kill()
        child.wait()


def test_an_empty_end_needs_no_process_or_keeper_lookup(monkeypatch):
    def unexpected(*_):
        pytest.fail("looked up exclusions for an empty signal set")

    monkeypatch.setattr(share_door, "ancestors", unexpected)
    assert share_door.end(set, unexpected) == (0, set())


def test_writing_a_clean_stage_needs_no_removal(tmp_path, monkeypatch):
    removed = []
    clear = share_door.clear

    def record(path):
        removed.append(path)
        clear(path)

    monkeypatch.setattr(share_door, "clear", record)
    path = tmp_path / "until"
    share_door.write(path, "first")
    assert not removed and path.read_text() == "first"
    stage = tmp_path / "until.new"
    stage.symlink_to(path)
    share_door.write(path, "second")
    assert removed == [stage] and path.read_text() == "second" and not stage.is_symlink()


@pytest.mark.parametrize("verb", ["serve", "listen"])
@pytest.mark.parametrize(
    "written,same",
    [("{top}//door.py", True), ("/{top}/door.py", True), ("{top}/other/door.py", False)],
)
def test_a_door_is_known_by_its_path_however_many_slashes_home_has(tmp_path, monkeypatch, verb, written, same):
    monkeypatch.setattr(share_door, "root", lambda: tmp_path)
    (tmp_path / "other").mkdir()
    for path in (tmp_path / "door.py", tmp_path / "other/door.py"):
        path.write_text("import sys; print('ready', flush=True); sys.stdin.read()")

    argv = [sys.executable, "-IB", written.format(top=tmp_path), verb, A, *(["7"] if verb == "listen" else [])]
    pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    with subprocess.Popen(argv, start_new_session=True, **pipes) as one:
        try:
            assert one.stdout.readline() == b"ready\n"
            assert share_door.alive(f"0-{one.pid}-{share_door.birth(one.pid)}", A, verb) is same
        finally:
            one.communicate()


def test_a_home_with_a_slash_at_its_end_leaves_no_job_of_a_share(machine):
    machine.env["HOME"] += "/"
    machine.apply({A: machine.door("bob")})
    job = int(machine.ssh(A, "bob", LOST["clean"]).stdout)
    assert running(job)
    assert machine.apply({})["ended"] >= 1 and until(lambda: not running(job), 5)


def test_a_keeper_without_notes_is_found_also_if_home_ends_with_a_slash(machine):
    machine.env["HOME"] += "/"
    machine.apply({A: machine.door("bob")})
    job = int(machine.ssh(A, "bob", LOST["clean"]).stdout)

    def keepers():
        ends = f"{machine.home}//.local/state/dot-bridge-shares/door.py\0serve\0{A}\0".encode()
        return [line for line in commands() if line.endswith(ends)]

    assert running(job) and keepers()
    shutil.rmtree(machine.top / A / "run")
    assert machine.apply({})["ended"] >= 1
    assert until(lambda: not running(job) and not keepers(), 5)


def test_pid_reassigned_during_membership_scan_is_never_signalled(monkeypatch):
    target = 9000
    selections = iter([{target}, set()])
    monkeypatch.setattr(share_door, "ancestors", set)
    monkeypatch.setattr(share_door, "descendants", set)
    monkeypatch.setattr(share_door.time, "clock_gettime_ns", lambda clock: 20_000_000_000)
    monkeypatch.setattr(share_door.time, "sleep", lambda delay: None)
    monkeypatch.setattr(share_door, "birth", lambda pid: str(20 * os.sysconf("SC_CLK_TCK")))
    sent = []
    monkeypatch.setattr(share_door, "strike", lambda *target: sent.append(target))
    assert share_door.end(lambda: next(selections, set())) == (0, set())
    assert sent == []


def test_cleanup_requires_a_process_handle_for_signals(monkeypatch):
    import errno

    def unavailable(pid):
        raise OSError(errno.ENOSYS, "pidfd_open")

    monkeypatch.setattr(share_door.os, "pidfd_open", unavailable)
    monkeypatch.setattr(share_door, "birth", lambda pid: "1")
    monkeypatch.setattr(share_door.os, "kill", lambda *args: pytest.fail("signal by number"))
    with pytest.raises(OSError, match="pidfd"):
        share_door.strike(100, "1", signal.SIGTERM)


@pytest.mark.parametrize("wanted", [True, False])
def test_share_sync_refuses_a_linked_directory(machine, tmp_path, wanted):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    machine.apply({})
    (machine.top / A).symlink_to(foreign, target_is_directory=True)
    if not wanted:
        (foreign / "until").write_text("keep")
    reply = machine.apply({A: machine.door()} if wanted else {})
    assert A in reply["failed"]
    assert list(p.name for p in foreign.iterdir()) == ([] if wanted else ["until"])


def test_first_share_writers_keep_the_same_lock_inode(tmp_path, monkeypatch):
    path = tmp_path / "lock"
    real = Path.is_file
    observed = False

    def first_writer(candidate):
        nonlocal observed
        if candidate == path and not observed:
            observed = True
            return False  # The earlier lookup completed just before the other writer created the file.
        return real(candidate)

    with path.open("x") as other:
        monkeypatch.setattr(Path, "is_file", first_writer)
        share_door.sync(tmp_path, {"revision": 1, "shares": {}})
        assert os.path.samestat(os.fstat(other.fileno()), path.stat())


def test_revocation_checks_processes_when_the_share_directory_is_missing(owner, machine, monkeypatch):  # noqa: F811
    def on_machine(manager, row, argv):
        return subprocess.check_output(argv, env=machine.env, text=True, timeout=30)

    monkeypatch.setattr(compute_share, "on_machine", on_machine)
    assert owner.run("dev", "--to", "bob")[1] == 0
    ident = owner.entry()["id"]
    shutil.rmtree(machine.top / ident)
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
        env={**machine.env, share_door.MARK: ident},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as job:
        try:
            assert job.stdout.readline() == b"ready\n"
            assert owner.run("dev", "--off")[1] == 0
            assert job.poll() is not None
        finally:
            job.communicate()


def test_cleanup_finds_the_keeper_without_writable_notes(tmp_path, monkeypatch):
    monkeypatch.setattr(share_door, "root", lambda: tmp_path)
    program = tmp_path / "door.py"
    program.write_text("import sys\nprint('ready', flush=True)\nsys.stdin.read()\n")
    with subprocess.Popen(
        [sys.executable, "-IB", str(program), "serve", A],
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as keeper:
        try:
            assert keeper.stdout.readline() == b"ready\n"
            assert share_door.finish(A) == (1, set())
            assert keeper.poll() is not None
        finally:
            keeper.communicate()


def test_a_mark_alone_cannot_authorize_signalling_another_users_job(tmp_path, monkeypatch):
    monkeypatch.setattr(share_door, "root", lambda: tmp_path)
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
        env={**os.environ, share_door.MARK: A},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as job:
        try:
            assert job.stdout.readline() == b"ready\n"
            real_stat = Path.stat
            proc = Path(f"/proc/{job.pid}")

            def stat_owner(path, *args, **kwargs):
                return SimpleNamespace(st_uid=os.getuid() + 1) if path == proc else real_stat(path, *args, **kwargs)

            monkeypatch.setattr(Path, "stat", stat_owner)
            monkeypatch.setattr(share_door.time, "sleep", lambda delay: None)
            monkeypatch.setattr(share_door, "strike", lambda *_: pytest.fail("signal without ownership evidence"))
            with pytest.raises(OSError, match="ownership unverified"):
                share_door.finish(A)
        finally:
            job.communicate()


def test_reading_a_directory_as_a_record_releases_its_descriptor(tmp_path):
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(4):
        assert share_door.read(tmp_path) == ""
    assert len(os.listdir("/proc/self/fd")) == before
