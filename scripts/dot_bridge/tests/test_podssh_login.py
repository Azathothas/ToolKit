# SPDX-License-Identifier: 0BSD
import getpass
import os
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

CANDIDATE = Path("/workspace/podssh-rc/podssh")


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
    folder = tmp_path / "ü space"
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
            (["printf", "%s", "a b ' $ ü"], b"", 0, "a b ' $ ü".encode()),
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


@pytest.mark.parametrize("case", ["remote", "lost", "unsent", "absent", "damaged"])
def test_dispatch_once(admitted, monkeypatch, case, capsys):
    from test_compute_routes import args_for

    from dot_bridge.compute_calls import Capture

    manager, worker, row = admitted
    args = args_for()
    args.ssh_backend = "podssh"
    args.capture = Capture(5)
    monkeypatch.setattr(login, "install", lambda home: home / "test")
    calls = []
    monkeypatch.setattr(login.Mux, "control", lambda self, *a: calls.append(a[0]))

    def stand_in(self, name, path, command):
        calls.append("exec")
        assert command == "true"
        data = {
            "remote": '{"sent":true,"exit_code":255}',
            "lost": '{"sent":true,"lost":true}',
            "unsent": '{"sent":false}',
            "damaged": "{",
        }
        if case in data:
            path.write_text(data[case])
        return [sys.executable, "-c", "import sys;sys.exit(255)"]

    monkeypatch.setattr(login.Mux, "exec", stand_in)
    if case in ("lost", "absent", "damaged"):
        with pytest.raises(login.BridgeError, match="may have run"):
            login.run(manager, worker, row, "auto", args)
    else:
        proc = login.run(manager, worker, row, "auto", args)
        if case == "remote":
            assert proc.remote_exit and proc.returncode == 255
        else:
            assert proc is None and capsys.readouterr().err.count("Using OpenSSH") == 1
    assert calls == ["add", "start", "exec", "stop"]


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
