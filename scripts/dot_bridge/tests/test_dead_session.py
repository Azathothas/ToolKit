"""A session whose client is gone gives its forwarded port back, on a plain machine and in a guest."""

import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from ports import free_port

from dot_bridge.cloud_worker_env import SOURCE_DIR

TRUST = Path(__file__).parents[1] / "src/dot_bridge/guest_kit/trust.py"


def settings(machine):
    """The sshd settings that the bridge writes. Those that need the login user of a real machine are left out."""
    if machine == "plain":
        text = (SOURCE_DIR / "lease-sshd.conf").read_text(encoding="utf8")
    else:
        text = TRUST.read_text(encoding="utf8").split("ssh_cfg,\n", 1)[1].split(")\n", 1)[0]
        text = "".join(re.findall(r'b"([^"]*)"', text)).replace("\\n", "\n")
    return [line for line in text.splitlines() if not line.startswith(("AllowUsers", "StrictModes", "ListenAddress"))]


def understood(lines):
    """Without the words on penalties where sshd is older than 9.8: it refuses the whole file for one such word."""
    ask = ["/usr/sbin/sshd", "-G", "-f", "/dev/null", "-o", "PerSourcePenalties=no"]
    if subprocess.run(ask, capture_output=True, check=False).returncode == 0:
        return lines
    return [line for line in lines if not line.startswith("PerSourcePenalt")]


@pytest.mark.parametrize("machine", ["plain", "guest"])
def test_both_kinds_of_machine_look_for_dead_clients(machine):
    lines = settings(machine)
    assert "PasswordAuthentication no" in lines, "the settings were not found"
    assert "ClientAliveInterval 15" in lines and "ClientAliveCountMax 2" in lines


def listens(port):
    """Read from the kernel. A connection to the forwarded port would itself keep the session busy."""
    rows = (line.split() for line in Path("/proc/net/tcp").read_text().splitlines()[1:])
    return any(row[3] == "0A" and int(row[1].split(":")[1], 16) == port for row in rows)


def until(state, seconds):
    end = time.monotonic() + seconds
    while not state():
        if time.monotonic() > end:
            return False
        time.sleep(0.2)
    return True


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or not Path("/usr/sbin/sshd").is_file() or not shutil.which("ssh"),
    reason="Needs Linux with an OpenSSH server.",
)
def test_a_client_that_vanished_frees_its_port_within_a_minute(tmp_path):
    for name in ("host", "client"):
        subprocess.run(["ssh-keygen", "-qt", "ed25519", "-N", "", "-f", str(tmp_path / name)], check=True)
    (tmp_path / "keys").write_bytes((tmp_path / "client.pub").read_bytes())
    port, forwarded = free_port(), free_port()
    own = [f"Port {port}", "ListenAddress 127.0.0.1", f"HostKey {tmp_path}/host", f"AuthorizedKeysFile {tmp_path}/keys"]
    (tmp_path / "conf").write_text(
        "\n".join([*own, "StrictModes no", "PidFile none", *understood(settings("plain"))]) + "\n"
    )
    options = ["BatchMode=yes", "StrictHostKeyChecking=no", "UserKnownHostsFile=/dev/null", "ExitOnForwardFailure=yes"]
    options += ["ServerAliveInterval=0", "LogLevel=ERROR"]
    server = subprocess.Popen(["/usr/sbin/sshd", "-D", "-f", f"{tmp_path}/conf", "-E", f"{tmp_path}/log"])
    client = None
    try:
        assert until(lambda: listens(port), 10), (tmp_path / "log").read_text()
        argv = ["ssh", "-F", "none", "-N", "-p", str(port), "-i", f"{tmp_path}/client"]
        argv += [word for option in options for word in ("-o", option)]
        client = subprocess.Popen([*argv, "-R", f"127.0.0.1:{forwarded}:127.0.0.1:9", "127.0.0.1"])
        assert until(lambda: listens(forwarded), 20), (tmp_path / "log").read_text()
        client.send_signal(signal.SIGSTOP)  # A PC that lost its network answers nothing, and says no goodbye.
        stopped = time.monotonic()
        assert until(lambda: not listens(forwarded), 60), "the port of a dead session stays held"
        print(f"free after {time.monotonic() - stopped:.0f} s")
    finally:
        for process in (client, server):
            if process is not None:
                process.kill()
                process.wait()


@pytest.mark.skipif(not sys.platform.startswith("linux") or not Path("/usr/sbin/sshd").is_file(), reason="Needs sshd.")
@pytest.mark.parametrize("machine", ["plain", "guest"])
def test_60_logins_at_the_same_moment_all_get_an_answer(tmp_path, machine):
    """OpenSSH's default drops some of them as soon as 10 have not finished."""
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / "host")], check=True)
    port, config = free_port(), tmp_path / "sshd_config"
    lines = [line for line in understood(settings(machine)) if not line.startswith("PerSourcePenalty")]
    if machine == "plain":
        # The image of a plain machine has OpenSSH 10.0, for which `N` is `N:30:N`. Since OpenSSH 10.1 it is `10:30:N`.
        # A guest belongs to its user, who can bring it to a newer Ubuntu, so its settings have to hold there too.
        lines = [re.sub(r"^MaxStartups (\d+)$", r"MaxStartups \1:30:\1", line) for line in lines]
    assert any(re.fullmatch(r"MaxStartups (\d+):\d+:\1", line) for line in lines), "drops logins from the 11th on"
    own = [f"Port {port}", "ListenAddress 127.0.0.1", f"HostKey {tmp_path}/host", "PidFile none"]
    config.write_text("\n".join([*lines, *own]) + "\n")
    with (tmp_path / "log").open("wb") as log:
        server = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", str(config)], stderr=log)
    waiting = []
    try:
        assert until(lambda: listens(port), 10)
        for _ in range(60):
            waiting.append(socket.create_connection(("127.0.0.1", port), 10))
        answers = [sock.recv(8) for sock in waiting]
        assert answers == [b"SSH-2.0-"] * 60, f"{60 - answers.count(b'SSH-2.0-')} of 60 were dropped"
    finally:
        for sock in waiting:
            sock.close()
        server.terminate()
        server.wait(10)
    shown = subprocess.run(["/usr/sbin/sshd", "-T", "-f", str(config)], capture_output=True, text=True).stdout
    assert "maxsessions 100" in shown.splitlines()  # As many commands at once over one connection.
