#!/usr/bin/python3 -I
# SPDX-License-Identifier: 0BSD
"""Connect a leased machine to a device of the tailnet: over the direct road while it is there, else over the machine's
own Tailscale. Each connection decides for itself. Only for 100.64.0.0/10 and names that end in .ts.net.

  dbr-dial HOST PORT          the ProxyCommand of ssh, scp, rsync and git over ssh. It is set up already
  dbr-dial run COMMAND ...    curl, git over https and others: a SOCKS proxy for this one command, for the tailnet only
"""

import contextlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time

# The service's node beside the container. None in a guest: its router knows the way of the tailnet's names.
NODE = ("proxy", 8088)
CHUNK = 1 << 18
# For the whole attempt. An open way answers in 0.3 s (measured), and a client with ConnectTimeout=10 must still get its
# turn over the own Tailscale. Without that one there is nothing to hurry for.
LIMIT_S, ALONE_S = 3, 10


def in_tailnet(host):
    try:
        return ipaddress.ip_address(host) in ipaddress.ip_network("100.64.0.0/10")
    except ValueError:
        return re.fullmatch(r"[a-z0-9.-]+\.ts\.net\.?", host.lower()) is not None


def road(host, port):
    """A connected socket, or OSError with the answer of the node."""
    end = time.monotonic() + (LIMIT_S if own() else ALONE_S)
    address = socket.getaddrinfo(*(NODE or (named(host), port)), socket.AF_INET, socket.SOCK_STREAM)[0][4]
    sock = socket.create_connection(address, timeout=max(0.01, end - time.monotonic()))
    try:
        if NODE:
            sock.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
            head = b""
            while b"\r\n\r\n" not in head:  # One byte at a time: what follows belongs to the target.
                sock.settimeout(max(0.01, end - time.monotonic()))
                if not (byte := sock.recv(1)):
                    break
                head += byte
            if not re.match(rb"HTTP/1\.[01] 200", head):
                sock.settimeout(0.2)  # For the reason, if there is one.
                reason = head.split(b"\r\n")[0] + b" "
                with contextlib.suppress(OSError):
                    reason += sock.recv(80)
                raise OSError("the tailnet node answered " + repr(reason[:140])[2:-1])
        sock.settimeout(None)  # The limit was for the opening. A quiet connection stays.
        return sock
    except BaseException:
        sock.close()
        raise


def named(host):
    """The router of a guest opens the names of the tailnet only. The own Tailscale knows the name of an address."""
    if host[0].isdigit() and (program := own()):
        with contextlib.suppress(OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError):
            argv = [program, "whois", "--json", host]
            name = json.loads(subprocess.run(argv, capture_output=True, timeout=1).stdout)["Node"]["Name"]
            return name.rstrip(".") if in_tailnet(name) else host
    return host


def own():
    """The program of the machine's own node: the one that the bridge installs, or one of the user."""
    path = os.path.expanduser("~/.dtn/bin/tailscale")
    return path if os.access(path, os.X_OK) else shutil.which("tailscale")


def splice(one, two):
    """Each direction for itself: a server that answers while it still reads must never wait for the command. If one
    direction fails, both sides must see the end, or the other direction waits for ever."""

    def copy(source, sink):
        try:
            while data := source.recv(CHUNK):
                sink.sendall(data)
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            for sock in (one, two):
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)

    other = threading.Thread(target=copy, args=(one, two), daemon=True)
    other.start()
    copy(two, one)
    other.join()


def connect(host, port):
    if not in_tailnet(host):
        sys.exit(f"dbr-dial: {host} is not in the tailnet.")
    try:
        sock = road(host, port)
    except OSError as exc:
        if program := own():
            os.execv(program, [program, "nc", host, str(port)])
        sys.exit(f"dbr-dial: {host}:{port} is not reached ({exc}), and there is no Tailscale in this lease.")

    def upload():
        with contextlib.suppress(OSError):
            while data := os.read(0, CHUNK):
                sock.sendall(data)
            sock.shutdown(socket.SHUT_WR)

    threading.Thread(target=upload, daemon=True).start()
    with contextlib.suppress(OSError):
        while data := sock.recv(CHUNK):
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()


def take(sock, size):
    data = b""
    while len(data) < size:
        if not (more := sock.recv(size - len(data))):
            raise OSError("the command ended the connection")
        data += more
    return data


def serve(client):
    """One SOCKS 5 connection of the command."""
    with contextlib.suppress(OSError), client:
        take(client, take(client, 2)[1])
        client.sendall(b"\5\0")
        kind = take(client, 4)[3]
        address = take(client, {1: 4, 4: 16}.get(kind) or take(client, 1)[0])
        host = address.decode("latin-1") if kind == 3 else str(ipaddress.ip_address(address))
        port = int.from_bytes(take(client, 2), "big")
        ok, refused = (b"\5" + code + b"\0\1\0\0\0\0\0\0" for code in (b"\0", b"\2"))
        if not in_tailnet(host):
            print(f"dbr-dial: {host} is not in the tailnet.", file=sys.stderr)
            return client.sendall(refused)
        try:
            sock = road(host, port)
        except OSError as exc:
            if not (program := own()):
                print(f"dbr-dial: {host}:{port} is not reached ({exc}).", file=sys.stderr)
                return client.sendall(refused)
            client.sendall(ok)
            return subprocess.run([program, "nc", host, str(port)], stdin=client, stdout=client)
        client.sendall(ok)
        splice(client, sock)
        sock.close()


def run(command):
    door = socket.create_server(("127.0.0.1", 0))

    def accept():
        while True:
            threading.Thread(target=serve, args=(door.accept()[0],), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    address = f"socks5h://127.0.0.1:{door.getsockname()[1]}"
    names = ("http_proxy", "https_proxy", "all_proxy", "HTTPS_PROXY", "ALL_PROXY")
    return subprocess.run(
        command, env={**os.environ, **dict.fromkeys(names, address), "no_proxy": "", "NO_PROXY": ""}
    ).returncode


if __name__ == "__main__":
    if sys.argv[1:2] == ["run"] and sys.argv[2:]:
        sys.exit(run(sys.argv[2:]))
    if len(sys.argv) != 3 or not sys.argv[2].isdigit():
        sys.exit(__doc__.strip())
    connect(sys.argv[1], int(sys.argv[2]))
