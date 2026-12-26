"""What a guest and its containers do not get: the SSH server around them that asks for no key, and trust in HTTPS."""

import http.server
import ipaddress
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_podnet_warp import ARGV, RUN

from dot_bridge import compute_admission as admission
from dot_bridge import compute_guest, reference
from dot_bridge.errors import BridgeError
from dot_bridge.guest_kit import podnet

posix = pytest.mark.skipif(os.name != "posix", reason="POSIX files")
TRIE = """Main:
  +-- 0.0.0.0/0 3 0 5
     |-- 0.0.0.0
        /0 universe UNICAST
     +-- 172.16.0.0/14 2 0 2
        |-- 172.18.8.0
           /22 link UNICAST
        |-- 172.18.11.239
           /32 host LOCAL
        |-- 172.18.11.255
           /32 link BROADCAST
     |-- 127.0.0.1
        /32 host LOCAL
"""
PRIVATE, PUBLIC = "172.18.11.239", "203.0.113.9"
# What every router build closes for a guest before it looks at a rule, from the documents of the pinned builds
# (docs/router.md, "The policy of a guest"; patch 0005 of passt).
ROUTER_BLOCKS = [
    ipaddress.ip_network(net)
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16", "100.64.0.0/10")
]


def test_the_addresses_that_no_router_closes_by_itself(tmp_path):
    trie = tmp_path / "fib_trie"
    trie.write_text(TRIE)
    assert podnet.open_addresses(trie) == []  # The addresses that our cloud machines have are private.
    line = f"     |-- {PUBLIC}\n        /32 host LOCAL\n"
    trie.write_text(TRIE + line + line)
    assert podnet.open_addresses(trie) == [PUBLIC]
    assert all(any(net.subnet_of(closed) for closed in podnet.CLOSED) for net in ROUTER_BLOCKS)


def routed(run, target):
    """A stand-in for the router: its own blocks first, then the first rule that matches, then the way of the guest."""
    lines = (run / "podnet-route.yml").read_text().splitlines()
    assert "    egress: open" in lines and not any("default_blocks" in line for line in lines)
    ip = ipaddress.ip_address(target)
    if any(ip in net for net in ROUTER_BLOCKS):
        return "reject"
    rules = next((line.split(": ", 1)[1] for line in lines if line.startswith("    rules: ")), None)
    found = re.findall(r"^cidr:(\S+)=(\S+)$", Path(rules).read_text(), re.M) if rules else []
    ways = [way for net, way in found if ip in ipaddress.ip_network(net)]
    return ways[0] if ways else next(line.split(": ")[1] for line in lines if line.startswith("    via: "))


@posix
@pytest.mark.parametrize("asked", [b"yes", b"no"])
@pytest.mark.parametrize("build", ["previous", "now", "next"])
@pytest.mark.parametrize("via", podnet.VIAS)
def test_no_address_of_the_container_is_open_for_the_guest(tmp_path, monkeypatch, via, build, asked):
    run = tmp_path / "vm/run"
    run.mkdir(parents=True, mode=0o700)
    run.parent.chmod(0o700)
    (run.parent / podnet.ASKED).write_bytes(asked)
    monkeypatch.setattr(podnet, "open_addresses", lambda: [PUBLIC])
    argv = [str(run / "net.sock") if word == str(RUN / "net.sock") else word for word in ARGV]
    podnet.prepare(run, argv, via, previous=build == "previous", layered=build == "next")
    for address in (PRIVATE, PUBLIC, "127.0.0.1", "192.168.127.1", "169.254.169.254", "172.17.0.1"):
        assert routed(run, address) == "reject", address
    assert routed(run, "151.101.0.223") in ("out", "warp")
    if (via, build, asked) == ("out", "now", b"yes"):
        # The way of the tailnet comes after the closed address, also in the next start without WARP.
        assert routed(run, "151.101.0.223") == "warp"
        podnet.prepare(run, argv, via)
        assert (routed(run, PUBLIC), routed(run, "151.101.0.223")) == ("reject", "out")


@posix
def test_a_usual_container_gets_the_same_route_file_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(podnet, "open_addresses", lambda: [])
    argv = [str(tmp_path / "net.sock") if word == str(RUN / "net.sock") else word for word in ARGV]
    podnet.prepare(tmp_path, argv, "warp")
    assert "rules" not in (tmp_path / "podnet-route.yml").read_text() and not (tmp_path / "route.rules").exists()


def test_both_networks_are_started_with_the_fence():
    script = (compute_guest.KIT / "vm/setup.bash").read_text(encoding="utf8")
    (started,) = re.findall(r'"\$W"/bin/passt (.*?) > "\$R"/network\.log', script, re.S)
    assert {"--fence", "--no-map-gw", "-4"} <= set(started.replace("\\\n", " ").split())
    with pytest.raises(ValueError, match="fence"):
        podnet.route([word for word in ARGV if word != "--fence"], RUN, state=RUN / "s")


def asked(monkeypatch, own, answer):
    monkeypatch.setattr(compute_guest, "execute", lambda m, r, argv, timeout: own)
    calls = []

    def in_guest(argv):
        calls.append(argv)
        return answer

    return calls, lambda: compute_guest.wall(None, {}, in_guest)


def test_the_running_guest_is_asked_and_a_hole_is_told(monkeypatch):
    calls, wall = asked(monkeypatch, f"{PRIVATE} 172.19.0.14", "asked")
    wall()
    assert calls[0][-2:] == [PRIVATE, "172.19.0.14"]
    for answer, words in ((f"{PRIVATE}\nasked", "asks for no key"), ("", "not checked"), (PRIVATE, "not checked")):
        with pytest.raises(BridgeError, match=words):
            asked(monkeypatch, PRIVATE, answer)[1]()
    with pytest.raises(BridgeError, match="unknown"):
        asked(monkeypatch, "", "asked")[1]()
    # It is told, and it refuses nobody the own machine.
    failed = admission.advisory(admission.observe)(asked(monkeypatch, PRIVATE, f"{PRIVATE}\nasked")[1])
    member = {"guest_options": {}, "admitted_at": 1}
    (line,) = admission.advice(member, {"guest_wall": failed})
    assert line.startswith("container: A program in the guest reaches the SSH server of the container")
    assert "guest_wall" not in admission.check_groups(member, {"guest_wall": failed})[0]


def test_https_in_containers_is_told_with_the_way_out_and_refuses_nobody():
    """As delivered, so it is an advice for ever, and never one of the reasons why a machine has no login."""
    known = compute_guest.containers("compute-tls-ok curl\ncompute-containers trusted\n")
    assert known["ok"] and compute_guest.containers("compute-tls-ok curl\n") == {}
    failed = compute_guest.containers("compute-containers stranger\ncompute-tls-ok curl\n")
    member = {"guest_options": {}, "admitted_at": 1, "checks": {"guest_containers": failed, "R1": {"ok": False}}}
    (line,) = admission.advice(member, {"guest_containers": failed, "guest_tls": known})
    assert line.startswith("container_https: HTTPS inside Docker ends with a certificate error") and "README" in line
    core, tools = admission.check_groups(member, member["checks"])
    assert "guest_containers" not in core and tools["container_https"] == failed
    manager = SimpleNamespace(work_holder=lambda worker: None, home=Path("."))
    assert "Not passed: R1." in str(admission.not_admitted(manager, "h", member))
    assert "**HTTPS in containers of a guest.**" in Path(reference.__file__).read_text(encoding="utf8")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux with openssl")
@pytest.mark.parametrize("known, word", [(True, "trusted"), (False, "stranger"), (None, None)])
def test_the_question_of_a_container_against_a_real_https_server(tmp_path, known, word):
    """The lines that go to the guest, with a list that has the authority of the server, one that has another, and
    none at all."""
    certs = {}
    for name in ("server", "other"):
        certs[name] = tmp_path / f"{name}.pem"
        argv = [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-days",
            "2",
        ]
        argv += ["-subj", f"/CN={name}", "-addext", "subjectAltName=IP:127.0.0.1", "-out", str(certs[name])]
        subprocess.run([*argv, "-keyout", str(tmp_path / f"{name}.key")], check=True, capture_output=True)
    public = tmp_path / "public"
    public.mkdir()
    if known is not None:
        (public / "one.crt").write_bytes(certs["server" if known else "other"].read_bytes())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certs["server"], tmp_path / "server.key")
    server = http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    drill = compute_guest.CONTAINER_DRILL.decode()
    for old, new in {
        "/usr/share/ca-certificates/mozilla": str(public),
        "https://pypi.org/simple/pip/": f"https://127.0.0.1:{server.server_port}/",
    }.items():
        assert drill.count(old) == 1
        drill = drill.replace(old, new)
    env = {"PATH": os.environ["PATH"], "SSL_CERT_FILE": str(certs["server"])}  # The guest itself trusts it.
    done = subprocess.run(
        ["sh", "-s"], input=drill + "echo next\n", env=env, capture_output=True, text=True, timeout=60
    )
    server.shutdown()
    assert done.stdout.splitlines() == ([f"compute-containers {word}"] if word else []) + ["next"], done.stderr


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc and bash")
def test_the_question_itself_against_a_real_listener(tmp_path):
    """The same script on a real network: a listener that speaks like an SSH server, one that is silent, and none."""
    servers = []

    def listen(greeting):
        server = socket.create_server(("127.0.0.1", 0))
        servers.append(server)

        def serve():
            while True:
                try:
                    peer = server.accept()[0]
                except OSError:
                    return
                peer.sendall(greeting)
                time.sleep(0.2)
                peer.close()

        threading.Thread(target=serve, daemon=True).start()
        return server.getsockname()[1]

    trie = tmp_path / "trie"
    trie.write_text("")

    def ask(port):
        script = compute_guest.REACH.replace("$1/22", f"$1/{port}").replace("/proc/net/fib_trie", str(trie))
        return subprocess.run(["sh", "-c", script, "_", "127.0.0.1"], capture_output=True, text=True).stdout.split()

    try:
        speaks = listen(b"SSH-2.0-OpenSSH_10.0\r\n")
        assert ask(speaks) == ["127.0.0.1", "asked"]
        assert ask(listen(b"HTTP/1.1 400\r\n")) == ["asked"]
        with socket.create_server(("127.0.0.1", 0)) as free:
            closed = free.getsockname()[1]
        assert ask(closed) == ["asked"]
        trie.write_text("     |-- 127.0.0.1\n        /32 host LOCAL\n")
        assert ask(speaks) == ["asked"]  # The guest has this address itself.
    finally:
        for server in servers:
            server.close()
    own = subprocess.check_output([sys.executable, "-IB", "-c", compute_guest.ADDRESSES], text=True).split()
    assert own and all(ipaddress.ip_address(ip) and not ip.startswith("127.") for ip in own)
