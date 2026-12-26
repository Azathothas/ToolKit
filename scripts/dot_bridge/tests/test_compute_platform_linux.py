"""The platform route with the real OpenSSH client, two real servers and the real `compute proxy`.

The first server has the settings of the platform's own one: port 22 of the machine, no key asked. The second one has
the shipped settings of a lease and the lease's keys. Only the tunnel between this PC and the first is a stand-in."""

import contextlib
import getpass
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.request import ProxyHandler, build_opener

import pytest
from portal_peer import Peer, frame, read_frame
from test_compute_proxy_contract import closed_port, helper_argv, standing  # noqa: F401
from test_compute_spare import ready

from dot_bridge import compute_keys as keys
from dot_bridge.cloud_worker_env import SOURCE_DIR

SSHD = "/usr/sbin/sshd"
# More than the 10 unfinished ones that OpenSSH takes. 40,60 is the real case. It takes a machine of its own: beside
# other tests it slows them down until they fail.
LOGINS = [int(n) for n in os.environ.get("DOT_BRIDGE_TEST_LOGINS", "12").split(",")]
pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not Path(SSHD).is_file() or getpass.getuser() != "agent",
    reason="needs OpenSSH's server and the login name of a lease",
)
# /run/codex-ssh/sshd_config of a machine, read on 2026-12-25. Only the port, the address and the key are ours.
PLATFORM = """
Port {port}
ListenAddress 127.0.0.1
HostKey {key}
PidFile none
AuthenticationMethods none
PubkeyAuthentication no
PasswordAuthentication yes
PermitEmptyPasswords yes
KbdInteractiveAuthentication no
PermitRootLogin no
UsePAM yes
PrintMotd no
AllowUsers agent
SetEnv CODEX_SSH_LOGIN=1
Subsystem sftp internal-sftp
"""


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"a page of the machine")

    def log_message(self, *args):
        pass


def listening(port):
    for _ in range(600):  # A login on a busy machine takes seconds.
        try:
            return socket.create_connection(("127.0.0.1", port), 1).close()
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f"nothing listens on {port}")


@pytest.fixture
def lab(tmp_path, standing, monkeypatch):  # noqa: F811
    home, handle = standing
    folder = tmp_path / "lab"
    folder.mkdir(mode=0o700)
    for name in ("platform", "lease"):
        argv = ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(folder / name)]
        subprocess.run(argv, check=True)
    ports = {"platform": closed_port(), "lease": closed_port()}
    (folder / "platform.conf").write_text(PLATFORM.format(port=ports["platform"], key=folder / "platform"))
    (folder / "authorized").write_text(keys.identity(home, handle) + "\n")
    shipped = (SOURCE_DIR / "lease-sshd.conf").read_text().replace("StrictModes yes", "StrictModes no")
    more = f"\nPort {ports['lease']}\nHostKey {folder}/lease\nPidFile none\nAuthorizedKeysFile {folder}/authorized\n"
    (folder / "lease.conf").write_text(shipped + more)
    probe = subprocess.run([SSHD, "-t", "-f", folder / "lease.conf"], capture_output=True, text=True)
    if "PerSourcePenaltyExemptList" in probe.stderr:  # OpenSSH before 9.8
        (folder / "lease.conf").write_text(shipped.rsplit("PerSourcePenalty", 1)[0] + more)
    servers = []
    for name in ports:
        with (folder / f"{name}.log").open("wb") as log:
            argv = [SSHD, "-D", "-e", "-f", str(folder / f"{name}.conf")]
            servers.append(subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log))
        listening(ports[name])
    # What the admission of this machine recorded and pinned.
    public = {name: " ".join((folder / f"{name}.pub").read_text().split()[:2]) for name in ports}
    path = home / ".dot_bridge/env/leases.json"
    path = path if path.is_file() else next((home / ".dot_bridge/env").glob("*.json"))
    rows = json.loads(path.read_text())
    member = rows[handle]["compute"]
    member["ssh"].update(port=ports["lease"], host_key=public["lease"])
    member["proof"]["host_key"] = public["lease"]
    path.write_text(json.dumps(rows))
    pins = home / ".dot_bridge/compute-ssh" / f"{handle}.dbr"
    (pins / "known_hosts").write_text(f"{handle} {public['lease']}\n")
    program = folder / "standin-client"
    program.write_text(f"#!{sys.executable}\n" + Path(__file__).with_name("tunnel_standin.py").read_text())
    program.chmod(0o700)
    monkeypatch.setenv("DOT_BRIDGE_CODEX_BIN", str(program))
    monkeypatch.setenv("STANDIN_PORT", str(ports["platform"]))
    monkeypatch.setenv("STANDIN_LOG", str(folder / "tunnel.jsonl"))
    page = HTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=page.serve_forever, daemon=True).start()
    seen = SimpleNamespace(home=home, handle=handle, folder=folder, public=public, pins=pins, page=page.server_port)
    seen.ports = ports
    seen.tunnels = lambda: [json.loads(line) for line in (folder / "tunnel.jsonl").read_text().splitlines()]
    yield seen
    page.shutdown()
    left = ours(folder)
    for server in servers:
        server.terminate()
        server.wait(10)
    assert not left, left


def ours(folder):
    """What a login left behind: tunnels, OpenSSH clients and sessions of the servers."""
    until = time.monotonic() + 10
    while True:
        found = []
        for proc in Path("/proc").iterdir():
            try:
                words = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            of_a_login = "standin-client" in words or str(folder.parent) in words
            if proc.name.isdigit() and of_a_login and "sshd" not in words and int(proc.name) != os.getpid():
                found.append(words)
        if not found or time.monotonic() > until:
            return found
        time.sleep(0.2)


def login(lab, *command, port, route=(), **options):
    """Stock OpenSSH with the real `compute proxy`, whose portal is the one on `port` of this PC."""
    program = helper_argv(lab.home, SimpleNamespace(port=port), "compute", "proxy", *route, lab.handle)
    argv = ["ssh", "-F", "none", "-T", "-i", str(lab.pins / "client"), "-o", "ProxyCommand=" + " ".join(program)]
    known = options.pop("known", lab.pins / "known_hosts")
    for option in ("BatchMode=yes", "IdentityAgent=none", "IdentitiesOnly=yes", "StrictHostKeyChecking=yes"):
        argv += ["-o", option]
    argv += ["-o", f"UserKnownHostsFile={known}", "-o", f"HostKeyAlias={lab.handle}"]
    return subprocess.run([*argv, "agent@machine", *command], capture_output=True, timeout=240, **options)


BAD_GATEWAY = b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n"


@pytest.mark.parametrize("portal", ["no answer", "502"])
def test_a_stock_login_goes_on_when_the_portal_is_down(lab, portal):
    peer = Peer(lambda *a: None, answer=lambda *a: BAD_GATEWAY)
    if portal == "no answer":
        peer.close()
    try:
        done = login(lab, "id -un; echo ${CODEX_SSH_LOGIN:-the lease itself}", port=peer.port)
    finally:
        peer.close()
    assert (done.returncode, done.stdout) == (0, b"agent\nthe lease itself\n"), done.stderr
    assert b"Using the platform route." in done.stderr
    tunnel = lab.tunnels()[-1]
    assert tunnel["argv"][:4] == ["tcp-tunnel", "--environment-id", "env", "--port"]
    folder, login_of_profile = Path(tunnel["env"]["CODEX_HOME"]), json.loads((lab.home / "auth.json").read_text())
    given = json.loads((folder / "auth.json").read_text())["tokens"]
    assert folder == lab.home.resolve() / ".dot_bridge/tunnel" and not given["refresh_token"]
    assert given["access_token"] == login_of_profile["tokens"]["access_token"]


def test_every_byte_arrives_in_both_directions(lab):
    data = os.urandom(8 << 20) + b"\r\n\x1a\n\0"
    done = login(lab, "cat", port=closed_port(), route=("--route", "platform"), input=data)
    assert (done.returncode, done.stdout == data, done.stderr) == (0, True, b"")


def test_the_pinned_host_key_of_the_lease_is_the_lock(lab):
    """Another machine at the end of this way. Its owner gets no login and no command."""
    other = lab.folder / "other_hosts"
    other.write_text(f"{lab.handle} {lab.public['platform']}\n")
    done = login(lab, "id -un", port=closed_port(), route=("--route", "platform"), known=other)
    assert done.returncode == 255 and b"Host key verification failed" in done.stderr and not done.stdout


def test_a_tunnel_that_breaks_is_a_lost_connection(lab):
    program = helper_argv(lab.home, None, "compute", "proxy", "--route", "platform", lab.handle)
    with subprocess.Popen(program, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as client:
        assert client.stdout.readline().startswith(b"SSH-2.0-")
        os.kill(lab.tunnels()[-1]["pid"], signal.SIGKILL)
        assert client.wait(20) == 75
        assert client.stderr.read().splitlines()[-1].startswith(b"dot_bridge compute proxy: connection_lost: ")


def test_a_killed_login_leaves_nothing_behind(lab):
    """The fixture looks for what is left. The bridge itself cannot clean up here."""
    program = helper_argv(lab.home, None, "compute", "proxy", "--route", "platform", lab.handle)
    with subprocess.Popen(program, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as client:
        assert client.stdout.readline().startswith(b"SSH-2.0-")
        client.kill()


# --- the portal first, this route beside it ---------------------------------------------------------------------------


BUSY = b"HTTP/1.1 429 Too Many Requests\r\nContent-Length: 0\r\n\r\n"


def working_portal(lab, places=1000):
    """The portal and the relay behind it, in front of the lease's own server. Today's relay has 4 places."""
    free = threading.BoundedSemaphore(places)

    def relay(peer, sock):
        try:
            with contextlib.suppress(ConnectionError):
                carry(sock, read_frame(sock)[1] if peer.lazy else b"")
        finally:
            free.release()

    def carry(sock, first):
        with socket.create_connection(("127.0.0.1", lab.ports["lease"])) as server:
            server.sendall(first)

            def down():
                with contextlib.suppress(OSError):
                    while data := server.recv(65536):
                        sock.sendall(frame(2, data))
                    sock.sendall(frame(8, b"\x03\xe8"))

            threading.Thread(target=down, daemon=True).start()
            with contextlib.suppress(OSError):
                while (one := read_frame(sock))[0] != 8:
                    if one[0] in (0, 2):
                        server.sendall(one[1])

    return Peer(relay, answer=lambda peer, headers: None if free.acquire(blocking=False) else BUSY)


def timed(lab, port):
    begun = time.monotonic()
    done = login(lab, "id -un", port=port)
    assert (done.returncode, done.stdout) == (0, b"agent\n"), done.stderr
    return done.stderr, time.monotonic() - begun


def counted(lab):
    return len(lab.tunnels()) if (lab.folder / "tunnel.jsonl").is_file() else 0


def test_a_login_leaves_a_portal_that_works_alone(lab):
    portal = working_portal(lab)
    try:
        assert timed(lab, portal.port)[0] == b"" and len(portal.upgrades) == 1 and counted(lab) == 0
    finally:
        portal.close()


def test_a_login_gets_past_a_portal_that_never_answers(lab, monkeypatch):
    portal = working_portal(lab)
    portal.answer = lambda peer, headers: portal.stop.wait(60) and BAD_GATEWAY
    try:
        said, took = timed(lab, portal.port)
        assert b"the portal failed (portal_slow). Using the platform route." in said and 3 <= took < 14, took
        said, took = timed(lab, portal.port)  # The next one does not wait for it again.
        assert said == b"" and took < 14 and (counted(lab), len(portal.upgrades)) in ((2, 1), (2, 2))
    finally:
        portal.close()
    # The portal works again, and now the tunnel is silent.
    monkeypatch.setenv("STANDIN_SAYS", "silent")
    portal = working_portal(lab)
    try:
        said, took = timed(lab, portal.port)
        assert said == b"" and 3 <= took < 14 and (counted(lab), len(portal.upgrades)) == (3, 1), took
        assert timed(lab, portal.port)[0] == b"" and (counted(lab), len(portal.upgrades)) == (3, 2)
    finally:
        portal.close()


def test_logins_over_the_connection_that_waits(lab, monkeypatch):
    """The helper of the profile holds it. The machine's own server is reached at the first byte of the login."""
    monkeypatch.setenv("PEER_PROOF_S", "0.1")
    ready(lab.home)
    portal = working_portal(lab)
    portal.lazy = True
    argv = [*helper_argv(lab.home, portal)[:3], "--helper", str(lab.home), lab.handle]
    data = os.urandom(8 << 20)
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL) as helper:
        try:
            for turn in (1, 2, 3):
                until = time.monotonic() + 20
                while portal.ahead < turn and time.monotonic() < until:
                    time.sleep(0.05)
                time.sleep(0.5)
                done = login(lab, "cat", port=portal.port, input=data)
                assert (done.returncode, done.stderr, done.stdout == data) == (0, b"", True)
            assert len(portal.upgrades) == portal.ahead >= 3 and counted(lab) == 0
        finally:
            helper.kill()
            portal.close()


def test_a_login_past_a_full_relay_says_nothing(lab):
    portal = working_portal(lab, 0)
    try:
        assert timed(lab, portal.port)[0] == b"" and counted(lab) == 1 and portal.upgrades
    finally:
        portal.close()


@pytest.mark.parametrize("portal", ["4 places", "down"])
@pytest.mark.parametrize("count", LOGINS)
def test_many_logins_at_the_same_moment_all_get_through(lab, monkeypatch, count, portal):
    """The platform's server has OpenSSH's own limit here, as on a machine: it drops logins from 10 unfinished ones."""
    monkeypatch.setenv("STANDIN_DELAY", "2")
    monkeypatch.setenv("PEER_PROOF_S", "2")
    peer = working_portal(lab, 4)
    if portal == "down":
        peer.close()
    results = [None] * count

    def one(n):
        results[n] = login(lab, f"echo {n}", port=peer.port)

    threads = [threading.Thread(target=one, args=(n,)) for n in range(count)]
    begun = time.monotonic()
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        peer.close()
    failed = [done.stderr[-300:] for n, done in enumerate(results) if done.stdout != f"{n}\n".encode()]
    print(f"{count} logins, portal {portal}: {count - len(failed)} through in {time.monotonic() - begun:.1f} s")
    print(f"{counted(lab)} tunnels, {len(peer.upgrades)} portal connections")
    assert not failed, "\n".join([f"{len(failed)} of {count} were lost", *(text.decode() for text in failed)])


# --- forwards, as the documents show them ---------------------------------------------------------------------------


def fetch(port):
    for _ in range(100):
        try:
            return build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{port}/", timeout=5).read()
        except OSError:
            time.sleep(0.1)
    return b"refused"


def through_socks(port, target):
    listening(port)
    with socket.create_connection(("127.0.0.1", port), 10) as sock:
        sock.sendall(b"\5\1\0")
        assert sock.recv(2) == b"\5\0"
        sock.sendall(b"\5\1\0\1\x7f\0\0\1" + target.to_bytes(2, "big"))
        assert sock.recv(10)[1] == 0
        sock.sendall(b"GET / HTTP/1.0\r\n\r\n")
        data = b""
        while part := sock.recv(4096):
            data += part
    return data


@pytest.fixture
def stanza(lab):
    path = lab.folder / "compute.conf"
    argv = [sys.executable, "-I", "-m", "dot_bridge", "--codex-home", str(lab.home), "compute", "ssh-config"]
    subprocess.run([*argv, "--route", "platform", "--output", str(path)], check=True, timeout=60)
    return ["ssh", "-F", str(path)]


def test_ports_are_forwarded_over_this_way(lab, stanza):
    name, target = lab.handle + ".dbr", f"127.0.0.1:{lab.page}"
    ports = closed_port(), closed_port()
    options = ["-o", "ExitOnForwardFailure=yes", "-L", f"{ports[0]}:{target}", "-D", str(ports[1])]
    with subprocess.Popen([*stanza, "-N", *options, name], stderr=subprocess.PIPE) as forward:
        try:
            listening(ports[0])
            assert fetch(ports[0]) == b"a page of the machine"
            assert through_socks(ports[1], lab.page).endswith(b"a page of the machine")
        finally:
            forward.terminate()
    request = b"GET / HTTP/1.0\r\n\r\n"
    piped = subprocess.run([*stanza, "-W", target, name], input=request, capture_output=True, timeout=60)
    assert piped.stdout.endswith(b"a page of the machine"), piped.stderr
    back = closed_port()
    remote = f"{sys.executable} -c 'import urllib.request as u; print(u.urlopen(\"http://127.0.0.1:{back}\").read())'"
    done = subprocess.run([*stanza, "-R", f"{back}:{target}", name, remote], capture_output=True, timeout=60)
    assert b"a page of the machine" in done.stdout, done.stderr
