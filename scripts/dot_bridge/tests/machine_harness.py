# SPDX-License-Identifier: 0BSD
"""Stand-ins for machine worker tests: a managed gateway, a profile home that uses it, and an SSH client.

The SSH stand-in runs the remote command on this computer with a home of its own for each host. It copies the streams
and the reverse forward itself, so killing or freezing it behaves like a broken or a silent connection.
"""

import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import shutil
import signal
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import tomli_w
from conftest import write_auth_json
from provider_harness import CATALOG

TESTS = Path(__file__).resolve().parent

SSH = """
import os, socket, subprocess, sys, threading, time
from pathlib import Path
args, forward, config = sys.argv[1:], None, None
while args and args[0].startswith("-"):
    word = args.pop(0)
    if word == "-F": config = Path(args.pop(0))
    elif word == "-o": args.pop(0)
    elif word == "-R": forward = args.pop(0).split(":")
host, command = args
home = config.parent / "hosts" / host
with open(home / "calls", "a") as log: log.write(f"{os.getpid()} {'tunnel' if forward else 'call'}\\n")
if (home / "down").exists():
    print("ssh: connect to host: Connection refused", file=sys.stderr); sys.exit(255)
def copy(source, sink, close):
    try:
        while data := source(): sink(data)
    except OSError: pass
    finally: close()
if forward:
    server = socket.socket()
    try: server.bind((forward[0], int(forward[1])))
    except OSError:
        print("Error: remote port forwarding failed", file=sys.stderr); sys.exit(255)
    server.listen(64)
    def serve(near):
        try: far = socket.create_connection((forward[2], int(forward[3])))
        except OSError: near.close(); return
        for a, b in ((near, far), (far, near)):
            def shut(b=b):
                try: b.shutdown(socket.SHUT_WR)
                except OSError: pass
            threading.Thread(target=copy, args=(lambda a=a: a.recv(65536), b.sendall, shut), daemon=True).start()
    def accept():
        while True: threading.Thread(target=serve, args=(server.accept()[0],), daemon=True).start()
    threading.Thread(target=accept, daemon=True).start()
env = dict(os.environ, HOME=str(home), PATH=f"{home / 'bin'}:{os.environ['PATH']}")
pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE)
child = subprocess.Popen(["sh", "-c", command], **pipes, env=env, cwd=home, start_new_session=True)
def feed(data): child.stdin.write(data); child.stdin.flush()
threading.Thread(target=copy, args=(lambda: os.read(0, 65536), feed, child.stdin.close), daemon=True).start()
lost = not forward and (home / "lose").exists()
if lost: (home / "lose").unlink()
while data := os.read(child.stdout.fileno(), 65536):
    if not lost: os.write(1, data)
sys.exit(255 if lost else child.wait())
"""


class Gateway:
    """The parts of a managed gateway that a machine can reach. `mode` decides how a model request ends."""

    def __init__(self):
        self.token, self.instance = secrets.token_hex(32), secrets.token_hex(16)
        self.mode, self.seen, self.hold = "ok", [], 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def send(self, status, body, mime="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/healthz":
                    key = hashlib.sha256(outer.token.encode()).digest()
                    text = f"health:{outer.instance}:{self.headers.get('X-Bridge-Challenge')}"
                    proof = hmac.digest(key, text.encode(), "sha256").hex()
                    return self.send(200, dict(status="ok", instance=outer.instance, proof=proof))
                outer.seen.append((self.path, dict(self.headers), b""))
                return self.send(200, dict(models=CATALOG))

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                time.sleep(outer.hold)
                if self.headers.get("Authorization") != "Bearer " + outer.token:
                    return self.send(401, dict(error=dict(code="invalid_bearer_token")))
                if outer.mode == "limit":
                    return self.send(400, dict(error=dict(code="dot_worker_limit", message="refused")))
                if outer.mode == "stream limit":
                    event = dict(type="response.failed", response=dict(error=dict(code="dot_worker_limit")))
                    return self.send(200, b"data: " + json.dumps(event).encode() + b"\n\n", "text/event-stream")
                return self.send(200, b'data: {"type":"response.completed"}\n\nmodel says ' + body, "text/event-stream")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def make_home(home, gateway, **settings):
    """A profile whose provider is the managed gateway."""
    from dot_bridge.install_mcp import build_model_provider_entry, managed_auth

    write_auth_json(home)
    entry = build_model_provider_entry(base_url=f"http://127.0.0.1:{gateway.port}/v1")
    del entry["env_key"]
    entry["auth"] = managed_auth(home)
    (home / "config.toml").write_text(
        tomli_w.dumps({"model_provider": "dot_bridge", "model_providers": {"dot_bridge": entry}}), encoding="utf8"
    )
    (home / "models_cache.json").write_text(json.dumps(dict(models=CATALOG)), encoding="utf8")
    root = home / ".dot_bridge"
    root.mkdir(exist_ok=True)
    values = dict(mode="worker", port=gateway.port, **settings)
    (root / "gateway-settings.json").write_text(json.dumps(values), encoding="utf8")
    record = dict(instance=gateway.instance, mode="worker", port=gateway.port, settings=settings)
    (root / "managed.json").write_text(json.dumps(record), encoding="utf8")
    (root / "managed-token.txt").write_text(gateway.token, encoding="utf8")
    return home


def make_host(folder, name, client=True, companion=True):
    home = folder / "hosts" / name
    (home / "bin").mkdir(parents=True)
    os.symlink(sys.executable, home / "bin" / "python3")
    if client:
        program = home / "bin" / "codex"
        program.write_text(f"#!{sys.executable}\n" + (TESTS / "machine_client.py").read_text(encoding="utf8"))
        program.chmod(0o755)
    if companion:
        shutil.copy("/bin/true", home / "bin" / "codex-code-mode-host")
    return home


def make_ssh(folder):
    path = folder / "ssh"
    path.write_text(f"#!{sys.executable}\n{SSH}")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    (folder / "ssh_config").touch()
    return str(path)


class LocalSupervisor:
    """The real supervisor in a thread of the test, so a test can shorten its clocks."""

    def __init__(self, home):
        from dot_bridge import machine_supervisor, machines
        from dot_bridge.gateway import _code_version
        from dot_bridge.remote_mcp import prepare_tls

        self.root = machines.folder(home)
        prepare_tls(self.root / "tls")
        self.instance = secrets.token_hex(8)
        lock = machine_supervisor.FileLock(str(self.root / "supervisor.lock"), thread_local=False)
        self.value = machine_supervisor.Supervisor(home, self.instance, _code_version())

        def work():
            with lock:
                asyncio.run(self.value.run())

        self.thread = threading.Thread(target=work, daemon=True)
        self.thread.start()
        assert machines._await(lambda: machines.supervisor(home).get("instance") == self.instance, 20)

    def close(self):
        (self.root / f"supervisor.stop-{self.instance}").touch()
        self.thread.join(20)
        assert not self.thread.is_alive()


def tunnel_pids(host):
    """Live SSH stand-ins that hold a tunnel to this host."""
    found = []
    for line in (host / "calls").read_text().splitlines():
        pid, kind = line.split()
        with contextlib.suppress(OSError):
            os.kill(int(pid), 0)
            if kind == "tunnel" and Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
                found.append(int(pid))
    return found


def until(check, seconds=20, every=0.05):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if value := check():
            return value
        time.sleep(every)
    raise AssertionError("not reached in time")


def end_host(folder):
    """End everything that still runs with a home below this folder. Only for the cleanup of a test."""
    mark = str(folder).encode()
    for entry in Path("/proc").glob("[0-9]*/environ"):
        with contextlib.suppress(OSError, ValueError):
            if b"HOME=" + mark in entry.read_bytes() and int(entry.parent.name) != os.getpid():
                os.kill(int(entry.parent.name), signal.SIGKILL)
