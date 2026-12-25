#!/usr/bin/python3 -I
# SPDX-License-Identifier: 0BSD
"""Connect a leased machine to a device of the tailnet: over the direct road while it is there, else over the machine's
own Tailscale. Each connection decides for itself. Only for 100.64.0.0/10 and names that end in .ts.net.

  dbr-dial HOST PORT          the ProxyCommand of ssh, scp, rsync and git over ssh. It is set up already
  dbr-dial run COMMAND ...    curl, git over https and others: a SOCKS proxy for this one command, for the tailnet only
"""

import contextlib
import ipaddress
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import threading

# The service's node beside the container. None in a guest: its router knows the way, so a plain connection is enough.
NODE = ("proxy", 8088)
CHUNK = 1 << 18


def in_tailnet(host):
    try:
        return ipaddress.ip_address(host) in ipaddress.ip_network("100.64.0.0/10")
    except ValueError:
        return re.fullmatch(r"[a-z0-9.-]+\.ts\.net\.?", host.lower()) is not None


def road(host, port):
    """A connected socket, or OSError with the answer of the node."""
    if NODE is None:
        return socket.create_connection((host, port), timeout=10)
    sock = socket.create_connection(NODE, timeout=10)
    try:
        sock.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:  # One byte at a time: what follows belongs to the target.
            if not (byte := sock.recv(1)):
                break
            head += byte
        if not re.match(rb"HTTP/1\.[01] 200", head):
            raise OSError("the direct road answered " + repr(head[:60].split(b"\r\n")[0] + b" " + sock.recv(80))[2:-1])
        sock.settimeout(None)
        return sock
    except BaseException:
        sock.close()
        raise


def own():
    """The program of the machine's own node: the one that the bridge installs, or one of the user."""
    path = os.path.expanduser("~/.dtn/bin/tailscale")
    return path if os.access(path, os.X_OK) else shutil.which("tailscale")


def splice(one, two):
    ends = {one: two, two: one}
    with contextlib.suppress(OSError):
        while ends:
            for source in select.select(list(ends), [], [])[0]:
                if data := source.recv(CHUNK):
                    ends[source].sendall(data)
                else:
                    ends.pop(source).shutdown(socket.SHUT_WR)


def connect(host, port):
    if not in_tailnet(host):
        sys.exit(f"dbr-dial: {host} is not in the tailnet.")
    try:
        sock = road(host, port)
    except OSError as exc:
        if program := own():
            os.execv(program, [program, "nc", host, str(port)])
        sys.exit(f"dbr-dial: {host}:{port} is not reached ({exc}), and this machine has no Tailscale of its own.")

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
