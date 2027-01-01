# SPDX-License-Identifier: 0BSD
import getpass
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_compute_draft import lease  # noqa: F401

from dot_bridge import cli
from dot_bridge import podssh_login as login

if candidate := os.environ.get("PODSSH_TEST_CLIENT"):
    CANDIDATE = Path(candidate).resolve()
else:
    CANDIDATES = sorted(Path("/workspace/podssh-rc").glob("podssh*"), key=lambda path: path.stat().st_mtime)
    CANDIDATE = CANDIDATES[-1] if CANDIDATES else Path("/workspace/podssh-rc/podssh")


def test_switch(tmp_path):
    assert login.backend(tmp_path, None) == "openssh"
    (tmp_path / "config.toml").write_text('[dot_bridge.compute]\nssh_backend="podssh"')
    assert login.backend(tmp_path, None) == "podssh"
    args = cli._build_parser().parse_args(["compute", "ssh", "lease", "--ssh-backend", "openssh"])
    assert login.backend(tmp_path, args.ssh_backend) == "openssh"


@pytest.fixture
def daemon(tmp_path):
    sshd = shutil.which("sshd")
    if not sshd or os.name == "nt" or not CANDIDATE.is_file():
        pytest.skip("needs the local candidate and sshd")
    folder = tmp_path / "\u00fc space"
    folder.mkdir()
    host = folder / "host"
    client = folder / "client"
    for path in host, client:
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(path)], check=True)
    address = socket.inet_ntoa(socket.INADDR_LOOPBACK.to_bytes(4, "big"))
    with socket.socket() as sock:
        sock.bind((address, 0))
        port = sock.getsockname()[1]
    config = folder / "sshd_config"
    config.write_text(f"""ListenAddress {address}
Port {port}
HostKey "{host}"
AuthorizedKeysFile "{client}.pub"
PidFile "{folder}/pid"
StrictModes no
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM no
AllowTcpForwarding no
""")
    helper = folder / "dial.py"
    helper.write_text(f"""import os,socket,threading,shutil,sys
s=socket.create_connection(({address!r},{port}))
def write():
    while data:=os.read(0,65536):
        s.sendall(data)
    s.shutdown(socket.SHUT_WR)
threading.Thread(target=write,daemon=True).start()
while data:=s.recv(65536):
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
""")
    server = subprocess.Popen([sshd, "-D", "-e", "-f", str(config)], stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            assert server.poll() is None
            if (folder / "pid").exists():
                break
            time.sleep(0.02)
        key = host.with_suffix(".pub").read_text().strip()
        yield folder, client, key, [sys.executable, str(helper)], getpass.getuser() + "@lease"
    finally:
        server.terminate()
        server.wait(5)


@pytest.fixture
def ssh_client(request, tmp_path, monkeypatch):
    """(executable, `daemon`): podssh and a local sshd where they are at hand, else the stand-in with real processes."""
    if (
        getattr(request, "param", None) != "stand-in"
        and os.name != "nt"
        and shutil.which("sshd")
        and CANDIDATE.is_file()
    ):
        return CANDIDATE, request.getfixturevalue("daemon")
    folder = tmp_path / "\u00fc space"
    folder.mkdir()
    shutil.copy(Path(__file__).with_name("fixtures") / "podssh_standin.py", folder / "mux")
    monkeypatch.chdir(folder)  # The first argument of the client is the name of the file there.
    # The python.exe of a Windows environment only starts another one. The pool compares the program of a process.
    return Path(sys._base_executable).resolve(), (folder, folder / "client", "key", ["dial"], "agent@lease")


@pytest.fixture
def shared(ssh_client, admitted, monkeypatch):
    """A profile whose commands go over `ssh_client`, with the real watcher. Ends every process of it."""
    from dot_bridge import podssh_pool as pool

    exe, (folder, *login_words) = ssh_client
    manager, worker, row = admitted
    add = login.Mux.add
    monkeypatch.setattr(login.Mux, "add", lambda self, name, *args: add(self, name, *login_words))
    monkeypatch.setattr(login, "install", lambda home: exe)
    (manager.home / "config.toml").write_text('[dot_bridge.compute]\nssh_backend="podssh"')
    service = pool.Pool(manager.home, exe)
    yield manager, worker, row, service
    if service.path.exists():
        data = pool.read(service.path)
        pool.compute_switch.command(manager.home, "off")
        until = time.monotonic() + 15
        while any(map(pool.alive, [*data["owners"], data["watcher"]])) and time.monotonic() < until:
            time.sleep(0.05)


def test_commands_go_over_one_login(shared):
    """On Windows the watcher did not know itself behind the launcher, and every command went back to OpenSSH."""
    from test_compute_routes import args_for

    from dot_bridge import podssh_pool as pool
    from dot_bridge.compute_calls import Capture

    manager, worker, row, service = shared
    seen = []
    for number in range(3):
        args = args_for(command=[sys.executable, "-c", f"import sys;print('\u00fc', {number});sys.exit({number})"])
        args.capture = Capture(30)
        proc = login.run(manager, worker, row, "auto", args)
        assert proc is not None, args.capture.ssh_note
        assert (proc.returncode, proc.stdout.split()[-1]) == (number, str(number).encode())
        data = pool.read(service.path)
        assert pool.alive(data["watcher"]) and data["watched"] == data["owners"] and len(data["owners"]) == 2
        seen.append((data["token"], data["watcher"], data["owners"]))
    assert seen[0] == seen[1] == seen[2]


@pytest.mark.parametrize("words, code", [(["signal", "KILL"], 255), (["lost"], None)])
@pytest.mark.parametrize("ssh_client", ["stand-in"], indirect=True)
def test_real_signal_and_loss(shared, words, code):
    from test_compute_routes import args_for

    from dot_bridge.compute_calls import Capture

    manager, worker, row, _ = shared
    args = args_for(command=words)
    args.capture = Capture(30)
    if code is None:
        with pytest.raises(login.BridgeError, match="may have run"):
            login.run(manager, worker, row, "auto", args)
    else:
        assert login.run(manager, worker, row, "auto", args).returncode == code
        assert "KILL" in args.capture.ssh_note


def test_local_parity(daemon):
    import shlex

    folder, client, key, proxy, target = daemon
    known = folder / "pinned"
    known.write_text("lease " + key + "\n")
    stock = [
        "ssh",
        "-F",
        "none",
        "-o",
        "UserKnownHostsFile=" + f'"{known}"',
        "-o",
        "GlobalKnownHostsFile=none",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "IdentityAgent=none",
        "-o",
        "ProxyCommand=" + shlex.join(proxy),
        "-i",
        str(client),
        target,
    ]
    mux = login.Mux(CANDIDATE, folder / "mux")
    try:
        mux.add("test", client, key, proxy, target)
        mux.start("test")
        for words, data, code, want in [
            (["cat"], bytes(range(256)) * 512, 0, bytes(range(256)) * 512),
            (["printf", "%s", "a b ' $ \u00fc"], b"", 0, "a b ' $ \u00fc".encode()),
            (["sh", "-c", "echo err >&2; exit 75"], b"", 75, b""),
            (["sh", "-c", "exit 255"], b"", 255, b""),
        ]:
            command = shlex.join(words)
            result = folder / "result"
            for argv in [stock + [command], mux.exec("test", result, command)]:
                proc = subprocess.run(argv, input=data, capture_output=True, timeout=12)
                assert proc.returncode == code, proc.stderr[:200]
                assert proc.stdout == want
                assert proc.stderr == (b"err\n" if code == 75 else b"")
            assert login.outcome(result, code) == "remote"
    finally:
        mux.stop()


@pytest.fixture
def admitted(lease):  # noqa: F811
    from test_compute_routes import HANDLE, with_pin

    from dot_bridge import compute_admission

    row, _ = with_pin(lease)
    compute_admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    row["compute"]["proof"]["live"] = True
    lease.m._store(HANDLE, row)
    slot = lease.m._reservation(row)
    slot.path = lease.m.home / "slot.json"
    slot.path.write_text(json.dumps({"worker": HANDLE, "session": HANDLE}))
    return lease.m, HANDLE, row


def test_guest_container_and_route(admitted):
    from dot_bridge import compute_keys

    manager, worker, row = admitted
    guest = login.binding(manager.home, worker, row, "portal", False)
    key = compute_keys.identity(manager.home, worker[:-1] + "d")
    row["compute"]["host_ssh"] = {"host_key": key}
    compute_keys.pin(manager.home, worker, worker + "-host", key)
    container = login.binding(manager.home, worker, row, "portal", True)
    assert container[0] != guest[0] and container[2] != guest[2]
    assert guest[0] != login.binding(manager.home, worker, row, "platform", False)[0]
    row["compute"]["ssh"]["host_key"] = key
    with pytest.raises(login.BridgeError):
        login.binding(manager.home, worker, row, "portal", False)


@pytest.mark.parametrize(
    "change, again", [(None, 0), ("old", 1), ("future", 1), ("failed", 1), ("replaced", 1), ("restart", 1)]
)
def test_container_proof_is_made_once(admitted, monkeypatch, change, again):
    """The whole proof of a container takes 20 s. The command has just made it, so its login does not repeat it."""
    from dot_bridge import compute_admission, compute_keys

    manager, worker, row = admitted
    member = row["compute"]
    key = compute_keys.identity(manager.home, worker[:-1] + "d")
    compute_keys.pin(manager.home, worker, worker + "-host", key)
    age = {"old": compute_admission.STANDING_PROOF_S + 5, "future": -60}.get(change, 1)
    member.update(host_ssh={"host_key": key}, host_route={"ok": change != "failed", "at": time.time() - age})
    if change != "failed":
        member["host_proof"] = dict(
            binding=compute_admission.host_binding(member), wall=time.time() - age, mono=time.monotonic() - age
        )
    if change in ("replaced", "restart"):
        member[change] = {"at": time.time()}
    manager._store(worker, row)
    proofs = []

    def whole(manager, host, *, purpose):
        proofs.append(purpose)
        return worker, manager.record(worker)

    monkeypatch.setattr(compute_admission, "authorize", whole)
    name = login.binding(manager.home, worker, row, "portal", True)[0]
    login.authorize(manager, worker, "portal", True, name)
    assert proofs == ["host-proxy"] * again
    row["state"] = "cleanup_pending"
    manager._store(worker, row)
    with pytest.raises(login.BridgeError, match="ended"):
        login.authorize(manager, worker, "portal", True, name)


@pytest.mark.parametrize(
    "reason", ["dial_failed", "login_failed", "login_refused", "host_key_changed", "command_refused"]
)
def test_refusal_before_dispatch(tmp_path, reason):
    result = tmp_path / "result"
    result.write_text(json.dumps(dict(sent=False, reason_code=reason)))
    assert login.outcome(result, 255) == "unsent"


@pytest.mark.parametrize(
    "case",
    [
        "remote",
        "lost",
        "unsent",
        "absent",
        "damaged",
        "empty",
        "no_answer",
        "internal",
        "missing_reason",
        "unknown",
        "not_running",
    ],
)
def test_dispatch_once(admitted, monkeypatch, case, capsys):
    from test_compute_routes import args_for

    from dot_bridge.compute_calls import Capture

    manager, worker, row = admitted
    marker = manager.home / "ran"
    args = args_for(
        command=[sys.executable, "-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('ran')", str(marker)]
    )
    args.ssh_backend = "podssh"
    (manager.home / "config.toml").write_text("[dot_bridge.compute]\npodssh_reuse=false")
    from dot_bridge import podssh_pool

    monkeypatch.setattr(podssh_pool, "launch", lambda *a: podssh_pool.identity(os.getpid()))
    args.capture = Capture(5)
    (manager.home / "test").touch()
    monkeypatch.setattr(login, "install", lambda home: home / "test")
    calls = []

    def control(self, *a):
        calls.append(a[0])
        if a[0] == "add":
            podssh_pool.write(self.home / "registry.json", {"machines": [{"name": a[1]}]})

    monkeypatch.setattr(login.Mux, "control", control)

    def stand_in(self, name, path, command):
        calls.append("exec")
        assert command == shlex.join(args.remote_command)
        if case != "unsent":
            subprocess.run(args.remote_command, check=True)
        data = {
            "remote": '{"sent":true,"exit_code":255}',
            "lost": '{"sent":true,"lost":true}',
            "unsent": '{"sent":false,"reason_code":"command_refused"}',
            "missing_reason": '{"sent":false}',
            "empty": "",
            **{
                word: json.dumps(dict(sent=False, reason_code=word))
                for word in ("no_answer", "internal", "unknown", "not_running")
            },
            "damaged": "{",
        }
        if case in data:
            path.write_text(data[case])
        return [sys.executable, "-c", "import sys;sys.exit(255)"]

    monkeypatch.setattr(login.Mux, "exec", stand_in)
    if case not in ("remote", "unsent"):
        with pytest.raises(login.BridgeError, match="may have run") as exc:
            login.run(manager, worker, row, "auto", args)
        assert exc.value.code == "command_outcome_unknown"
        assert marker.read_text() == "ran"
    else:
        proc = login.run(manager, worker, row, "auto", args)
        if case == "remote":
            assert proc.remote_exit and proc.returncode == 255
        else:
            assert proc is None and args.capture.ssh_note.count("Using OpenSSH") == 1
    assert calls == ["add", "start", "exec", "stop"]


@pytest.mark.parametrize(
    "signal, certain", [("KILL", True), ("TERM", True), (None, False), ("odd\x1b[2J", False), (9, False)]
)
@pytest.mark.parametrize("captured", [False, True])
def test_signal_is_no_uncertain_result(admitted, monkeypatch, capsys, signal, certain, captured):
    """The client knows that the command ran and what ended it. That is an exit code, not a "may have run"."""
    import json
    from contextlib import contextmanager

    from test_compute_routes import args_for

    from dot_bridge.compute_calls import Capture

    manager, worker, row = admitted
    args = args_for()
    args.ssh_backend = "podssh"
    if captured:
        args.capture = Capture(20)
    mux = login.Mux(sys.executable, manager.home)
    mux.machine = "test"

    def stand_in(name, path, command):
        path.write_text(json.dumps(dict(sent=True, lost=False, exit_code=None, signal=signal)))
        return [sys.executable, "-c", "import sys;sys.exit(137)"]

    mux.exec = stand_in
    monkeypatch.setattr(login, "install", lambda home: home / "test")
    monkeypatch.setattr(login, "connection", contextmanager(lambda *a: iter([mux])))
    if not certain:
        with pytest.raises(login.BridgeError, match="may have run"):
            login.run(manager, worker, row, "auto", args)
        return
    proc = login.run(manager, worker, row, "auto", args)
    assert proc.returncode == 255 and proc.remote_exit
    said = args.capture.ssh_note if captured else capsys.readouterr().err
    assert said.strip() == f"The signal {signal} ended the command on the machine."


@pytest.mark.parametrize("how", ["option", "setting", "openssh"])
@pytest.mark.parametrize("code", ["command_outcome_unknown", "environment_unverified"])
def test_no_report_behind_the_output_of_a_command(admitted, monkeypatch, capfd, how, code):
    """A script reads the stdout of its command. The record of the lease came behind it when the login broke."""
    from dot_bridge import compute_admission

    manager, worker, _ = admitted

    def broken(*args, **kwargs):
        os.write(1, b"begun\n")
        report = dict(state="unknown", reason=code, detail="The connection was lost.", next_argv=["x", "status"])
        return report, 255 if code == "command_outcome_unknown" else 1

    monkeypatch.setattr(compute_admission, "connect", broken)
    if how == "setting":
        (manager.home / "config.toml").write_text('[dot_bridge.compute]\nssh_backend="podssh"')
    option = [] if how == "setting" else ["--ssh-backend", "podssh" if how == "option" else "openssh"]
    ended = cli.main(["--codex-home", str(manager.home), "compute", "ssh", worker, *option, "--", "true"])
    out, err = capfd.readouterr()
    assert ended == (255 if code == "command_outcome_unknown" else 1)
    assert "The connection was lost." in err and len(err.splitlines()) == 1
    assert out.startswith("begun\n") and (out == "begun\n") is (how != "openssh"), out


def test_scanner_fallback_and_terminal(admitted, monkeypatch, capsys):
    from test_compute_routes import args_for

    manager, worker, row = admitted
    args = args_for()
    args.ssh_backend = "podssh"
    monkeypatch.setattr(login, "install", lambda home: None)
    assert login.run(manager, worker, row, "auto", args) is None
    assert "--ssh-backend openssh" in capsys.readouterr().err
    args.remote_command = []
    assert login.run(manager, worker, row, "auto", args) is None
    assert "Using OpenSSH" in capsys.readouterr().err


@pytest.mark.parametrize(
    "failure, reason",
    [
        (login.Unavailable(75, "Connection unavailable"), "the connection was lost and is being opened again"),
        (login.Unavailable(69, "Master ended"), "its background process had ended"),
        (login.Unavailable("Previous version draining"), "commands of the previous podssh version still run"),
        (login.Unavailable("Connection limit"), "connection limit"),
        (subprocess.TimeoutExpired("podssh", 8), "the client did not answer in time"),
        (PermissionError(13, "secret path"), "the client did not run (PermissionError)"),
    ],
)
def test_fallback_names_its_reason(admitted, monkeypatch, capsys, failure, reason):
    from test_compute_routes import args_for

    def broken(*args):
        raise failure

    manager, worker, row = admitted
    args = args_for()
    args.ssh_backend = "podssh"
    monkeypatch.setattr(login, "install", lambda home: home / "test")
    monkeypatch.setattr(login, "connection", broken)
    assert login.run(manager, worker, row, "auto", args) is None
    line = f"podssh unavailable on auto: {reason}. Nothing sent. Using OpenSSH (--ssh-backend openssh).\n"
    assert capsys.readouterr().err == line


def test_connect_admission_and_fallback(admitted, monkeypatch):
    from unittest.mock import Mock

    from test_compute_routes import args_for

    from dot_bridge import compute_admission, compute_session

    manager, worker, row = admitted
    args = args_for()
    args.ssh_backend = "podssh"
    stock = Mock(return_value=subprocess.CompletedProcess([], 17))
    monkeypatch.setattr(compute_session, "ssh", stock)
    monkeypatch.setattr(login, "install", lambda home: None)
    assert compute_admission.connect(manager, args) == (None, 17)
    stock.assert_called_once()


@pytest.mark.parametrize("code", [0, 75, 255])
def test_mcp_exit(monkeypatch, code):
    from types import SimpleNamespace

    from dot_bridge import compute_calls

    proc = SimpleNamespace(
        remote_exit=True, returncode=code, stdout=b"", stderr=b"remote", stdout_bytes=0, stderr_bytes=6
    )
    monkeypatch.setattr(compute_calls, "_connect", lambda *a: (None, code, proc, "lease"))
    out, _ = compute_calls.run(None, "lease", ["true"])
    assert out["stderr"] == "remote" and out["exit_code"] == code and "transport_failure" not in out


@pytest.mark.parametrize("backend", ["openssh", "podssh"])
def test_terminal_resize_interrupt(daemon, admitted, backend):
    """A home mux refuses PTYs. Exercise the selected stock terminal on both settings."""
    import pty
    import select
    import shlex
    import signal
    import termios

    from test_compute_routes import args_for

    manager, worker, row = admitted
    args = args_for(command=[])
    args.ssh_backend = backend
    assert login.run(manager, worker, row, "portal", args) is None
    folder, client, key, proxy, target = daemon
    known = folder / "terminal"
    known.write_text("lease " + key + "\n")
    argv = [
        "ssh",
        "-tt",
        "-F",
        "none",
        "-o",
        f'UserKnownHostsFile="{known}"',
        "-o",
        "GlobalKnownHostsFile=none",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "IdentityAgent=none",
        "-o",
        "ProxyCommand=" + shlex.join(proxy),
        "-i",
        str(client),
        target,
        """trap 'echo interrupted; exit 23' INT; stty size; read line; stty size; read line""",
    ]
    master, slave = pty.openpty()
    termios.tcsetwinsize(slave, (26, 81))
    child = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)

    def until(marker):
        output = b""
        deadline = time.monotonic() + 6
        while marker not in output and time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                output += os.read(master, 4096)
        assert marker in output

    try:
        until(b"26 81")
        termios.tcsetwinsize(slave, (37, 90))
        child.send_signal(signal.SIGWINCH)
        time.sleep(0.2)
        os.write(master, b"\n")
        until(b"37 90")
        os.write(master, b"\x03")
        until(b"interrupted")
        assert child.wait(5) == 23
    finally:
        child.kill()
        child.wait()
        os.close(master)
        os.close(slave)


def test_windows_arguments_and_hidden_child(tmp_path, monkeypatch):
    from unittest.mock import Mock

    exe = tmp_path / "\u00fc space" / "podssh.exe"
    mux = login.Mux(exe, tmp_path / "\u00fc mux")
    run = Mock(return_value=subprocess.CompletedProcess([], 0, b""))
    monkeypatch.setattr(login.subprocess, "run", run)
    mux.add("test", tmp_path / "\u00fc client", "public", [str(exe), "\u00fc space"], "target")
    argv = run.call_args.args[0]
    assert argv[0] == str(exe) and argv[3] == str(mux.home)
    assert 'ProxyCommand=exec:"' + exe.as_posix() + '" "\u00fc space"' in argv
    if os.name == "nt":
        assert run.call_args.kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW


def test_foreground_keeps_the_streams_of_the_caller():
    """Without a console of the caller a Windows child loses stdin, stdout and stderr, and the command looks empty."""
    code = """if 1:
        import contextlib, sys
        from dot_bridge import podssh_login as login
        class Mux: launched = False
        echo = "import sys; sys.stderr.write('told'); sys.stdout.write(sys.stdin.read()); sys.exit(7)"
        sys.exit(login.execute(Mux(), [sys.executable, "-c", echo], None, contextlib.nullcontext()).returncode)
    """
    proc = subprocess.run([sys.executable, "-c", code], input=b"data", capture_output=True, timeout=60)
    assert (proc.returncode, proc.stdout, proc.stderr) == (7, b"data", b"told")


def test_json_plan_keeps_override(admitted):
    from test_compute_routes import args_for

    manager, worker, row = admitted
    args = args_for(as_json=True)
    args.ssh_backend = "podssh"
    out, code = login.plan(manager, args, {"next_argv": ["ssh", worker], "ssh_argv": ["ssh", worker]})
    assert code == 0 and out["ssh_backend"] == "podssh"
    assert out["next_argv"][-2:] == ["--ssh-backend", "podssh"]


def test_keep_file_transfer_on_stock(admitted, monkeypatch):
    from test_compute_routes import args_for
    from dot_bridge.compute_calls import Capture

    manager, worker, row = admitted
    args = args_for()
    args.ssh_backend = "podssh"
    args.capture = Capture(1, sink=lambda b: None)
    monkeypatch.setattr(login, "install", lambda _: pytest.fail("file transfer entered mux path"))
    assert login.run(manager, worker, row, "portal", args) is None


@pytest.mark.parametrize("captured", [False, True])
def test_missing_notice_once_per_profile(admitted, monkeypatch, capsys, captured):
    from test_compute_routes import args_for
    from dot_bridge.compute_calls import Capture

    manager, worker, row = admitted
    args = args_for()
    args.ssh_backend = "podssh"
    monkeypatch.setattr(login, "install", lambda home: None)
    notes = []
    for _ in range(2):
        if captured:
            args.capture = Capture(5)
        assert login.run(manager, worker, row, "auto", args) is None
        notes.append(getattr(args.capture, "ssh_note", "") if captured else capsys.readouterr().err)
    assert "Using OpenSSH" in notes[0]
    assert notes[1] == ""


def test_missing_notice_survives_cli_restart(tmp_path):
    assert login.update_missing_notice(tmp_path, None)
    code = """
import sys
from pathlib import Path
from dot_bridge.podssh_login import update_missing_notice
home = Path(sys.argv[1])
assert not update_missing_notice(home, None)
update_missing_notice(home, home / "installed")
"""
    subprocess.run([sys.executable, "-I", "-c", code, str(tmp_path)], timeout=15, check=True)
    assert login.update_missing_notice(tmp_path, None)
    assert login.update_missing_notice(tmp_path / "other", None)


def test_hidden_capture_pipes_and_arguments(tmp_path):
    from contextlib import nullcontext
    from dot_bridge.compute_calls import Capture

    folder = tmp_path / "\u00fc space"
    folder.mkdir()
    helper = folder / "child.py"
    helper.write_text(
        """
import os, sys
if os.name == 'nt':
    import ctypes
    assert not ctypes.windll.kernel32.GetConsoleWindow()
assert sys.stdin.buffer.read() == b''
assert sys.argv[1:] == ['\u00fc space', '', 'a"b']
for _ in range(1024):
    sys.stdout.buffer.write(bytes(range(256)))
    sys.stderr.buffer.write(bytes(reversed(range(256))))
""",
        encoding="utf-8",
    )
    mux = login.Mux(sys.executable, folder)
    argv = [sys.executable, "-I", str(helper), "\u00fc space", "", 'a"b']
    proc = login.execute(mux, argv, Capture(15, stdout_cap=256, stderr_cap=256), nullcontext())
    assert proc.returncode == 0
    assert proc.stdout == bytes(range(256)) and proc.stderr == proc.stdout[::-1]
    assert proc.stdout_bytes == proc.stderr_bytes == 256 * 1024


def test_inherited_binary_pipes(tmp_path):
    """Exercise the CLI launch with real redirected standard handles on both platforms."""
    script = tmp_path / "\u00fc space.py"
    script.write_text(
        """
import sys
from contextlib import nullcontext
from pathlib import Path
from dot_bridge.podssh_login import Mux, execute

child = 'import sys, shutil; shutil.copyfileobj(sys.stdin.buffer, sys.stdout.buffer); sys.stderr.buffer.write(bytes(range(256)))'
mux = Mux(sys.executable, Path(__file__).parent)
sys.exit(execute(mux, [sys.executable, '-I', '-c', child], None, nullcontext()).returncode)
""",
        encoding="utf-8",
    )
    payload = bytes(range(256)) * 262144
    proc = subprocess.run([sys.executable, "-I", str(script)], input=payload, capture_output=True, timeout=60)
    assert proc.returncode == 0
    assert proc.stdout == payload and proc.stderr == bytes(range(256))


def test_ordinary_login_keeps_the_previous_releases_binding(admitted, tmp_path):
    import runpy
    import history

    manager, worker, row = admitted
    name = "src/dot_bridge/podssh_login.py"
    old = history.unpack(tmp_path / "previous", "dot-bridge-v0.2.4", name)
    previous = runpy.run_path(str(old / name), run_name="dot_bridge.previous_login")
    args = manager.home, worker, row, "portal", False
    assert login.binding(*args) == previous["binding"](*args)
