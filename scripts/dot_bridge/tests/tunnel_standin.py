#!/usr/bin/env python3
"""A stand-in for the client program's `tcp-tunnel`: it connects stdin and stdout with a server on this PC.

STANDIN_PORT is the server, STANDIN_SAYS a status that the tunnel answers in its place, STANDIN_LOG a file for what the
program was given. STANDIN_SAYS=silent answers nothing."""

import json
import os
import socket
import sys
import threading
import time

VERSION = "codex-cli 0.180.0-alpha.5.1"


def main():
    words = sys.argv[1:]
    # The real program renews a complete login by itself, and many at once end it for the whole account.
    login = os.path.join(os.environ["CODEX_HOME"], "auth.json")
    if os.path.exists(login):
        with open(login, encoding="utf8") as stream:
            if json.load(stream)["tokens"]["refresh_token"]:
                print("Error: this start has the key that renews the login", file=sys.stderr)
                return 9
    elif words[:1] == ["tcp-tunnel"]:
        print("Error: ChatGPT OAuth login required for SSH", file=sys.stderr)
        return 1
    if words == ["--version"]:
        print(VERSION)
        return 0
    if log := os.environ.get("STANDIN_LOG"):
        with open(log, "a", encoding="utf8") as stream:
            stream.write(json.dumps({"argv": words, "env": dict(os.environ), "pid": os.getpid()}) + "\n")
    says = os.environ.get("STANDIN_SAYS")
    if says == "silent":
        time.sleep(60)
    if says:
        kind = "WebSocket upgrade" if words[-1] == "websocket" else "CONNECT"
        print(f"Error: {kind} rejected with status {says}", file=sys.stderr)
        return 1
    time.sleep(float(os.environ.get("STANDIN_DELAY", "0")))  # A real one opens in 2 to 3 seconds.
    peer = socket.create_connection(("127.0.0.1", int(os.environ["STANDIN_PORT"])))

    def upload():
        while data := os.read(0, 65536):
            peer.sendall(data)
        peer.shutdown(socket.SHUT_WR)

    threading.Thread(target=upload, daemon=True).start()
    while data := peer.recv(65536):
        view = memoryview(data)
        while view:
            view = view[os.write(1, view) :]
    print("Error: SSH tunnel stream failed", file=sys.stderr)  # The real one says this at a normal end, too.
    return 1


if __name__ == "__main__":
    sys.exit(main())
