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
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import tomli_w
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG

from dot_bridge.agent_spec import worker_tool

TESTS = Path(__file__).resolve().parent

SSH = """
import os, socket, subprocess, sys, threading, time
from pathlib import Path
args, forward, config, show = sys.argv[1:], None, None, "-G" in sys.argv
while args and args[0].startswith("-"):
    word = args.pop(0)
    if word == "-F": config = Path(args.pop(0))
    elif word == "-o": args.pop(0)
    elif word == "-R": forward = args.pop(0).split(":")
if show:
    print(config.read_text() if config else ""); sys.exit(0)
host, command = args
home = config.parent / "hosts" / host
with open(home / "calls", "a") as log: log.write(f"{os.getpid()} {'tunnel' if forward else 'call'}\\n")
if (home / "down").exists():
    print("ssh: connect to host: Connection refused", file=sys.stderr); sys.exit(255)
if forward and (home / "no-forward").exists():
    print("Error: remote port forwarding failed", file=sys.stderr); sys.exit(255)
def copy(source, sink, close):
    try:
        while data := source(): sink(data)
    except OSError: pass
    finally: close()
if forward:
    # The supervisor draws its port from a range in which other test programs have reserved theirs (ports.py).
    server, twin = socket.socket(), socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try: twin.bind((forward[0], int(forward[1]))); server.bind((forward[0], int(forward[1])))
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
        self.catalog_hold = 0  # Seconds without the service before the model list
        self.now = self.most = 0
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
                    return self.send(
                        200, dict(status="ok", proof=proof, **({"instance": outer.instance} if outer.instance else {}))
                    )
                outer.seen.append((self.path, dict(self.headers), b""))
                time.sleep(outer.catalog_hold)
                return self.send(200, dict(models=CATALOG))

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                outer.now += 1
                outer.most = max(outer.most, outer.now)
                time.sleep(outer.hold)
                outer.now -= 1
                if self.headers.get("Authorization") != "Bearer " + outer.token:
                    return self.send(401, dict(error=dict(code="invalid_bearer_token")))
                if outer.mode == "policy":
                    return self.send(
                        400, dict(error=dict(code="cyber_policy", message="service reason", retryable=False))
                    )
                if outer.mode == "stream policy":
                    event = dict(
                        type="response.failed",
                        response=dict(
                            error=dict(
                                code="invalid_prompt", reason="cyber_policy", message="service reason", retryable=False
                            )
                        ),
                    )
                    return self.send(200, b"data: " + json.dumps(event).encode() + b"\n\n", "text/event-stream")
                if outer.mode == "too large":
                    return self.send(413, dict(error=dict(code="payload_too_large", message="refused")))
                if callable(outer.mode):
                    return outer.mode(self)
                if isinstance(outer.mode, dict):
                    if outer.mode.get("stream"):
                        event = dict(type="response.failed", response=dict(error=outer.mode["error"]))
                        return self.send(200, b"data: " + json.dumps(event).encode() + b"\n\n", "text/event-stream")
                    return self.send(429, outer.mode)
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
    found, calls = [], host / "calls"
    for line in calls.read_text().splitlines() if calls.exists() else ():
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


# --- a profile with machines and a session ---


class Farm:
    def __init__(self, folder, monkeypatch):
        from test_worker_plane import FakeAsb, done, notif

        from dot_bridge import machine_supervisor, machine_workers, machines

        # The simulated PC is outside its workers, even when the test itself runs inside a worker.
        from dot_bridge.machine_agent import TURN_ENV

        monkeypatch.delenv(TURN_ENV, raising=False)
        self.folder, self.gateway = folder, Gateway()
        self.home = make_home(folder / "home", self.gateway)
        self.ssh = make_ssh(folder)
        monkeypatch.setattr(machines, "_ssh", lambda: self.ssh)
        for name, value in dict(BEAT_S=0.3, SILENCE_S=2, START_GAP_S=0, GATEWAY_WAIT_S=5).items():
            monkeypatch.setattr(machine_supervisor, name, value)
        monkeypatch.setattr(machine_workers, "SUBMIT_S", 12)
        monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
        self.asb = FakeAsb()
        self.asb.script = lambda t, n, p: [
            notif("itemAgentMessageDelta", threadId=t, turnId=n, delta="cloud " + p),
            done(t, n),
        ]
        self.supervisor = None
        self.session = self.connect()

    def connect(self):
        from test_fix_f import server
        from test_qa_blind_fixes import make_bundle

        self.session = server(self.folder, make_bundle(self.asb), result_root=self.folder)
        return self.session

    def add(self, *names, python=True, **options):
        from dot_bridge import machines

        for name in names:
            home = make_host(self.folder, name, **options)
            if not python:
                (home / "bin" / "python3").unlink()
                (home / "bin" / "python3").write_text("#!/bin/sh\nexit 127\n")
                (home / "bin" / "python3").chmod(0o755)
            config = self.folder / "ssh_config"
            machines.add(self.home, name, ssh_config=config, directory="~/dir", client="~/bin/codex")
        if self.supervisor is None:
            self.supervisor = LocalSupervisor(self.home)
        return self.folder / "hosts" / names[0]

    def tool(self, _tool, **args):
        msg = {"id": 7, "method": "tools/call", "params": {"name": worker_tool(_tool), "arguments": args}}
        return self.session.handle_message(msg)["result"]["structuredContent"]

    def good(self, _tool, **args):
        data = self.tool(_tool, **args)
        assert "code" not in data, data
        return data

    def spawn(self, name="w", machine="m1", prompt="hello", **args):
        return self.good("spawn", environment="machine", machine=machine, name=name, prompt=prompt, **args)

    def finish(self, *names, seconds=40, **args):
        pages, end = {}, time.monotonic() + seconds
        while set(names) - pages.keys():
            assert time.monotonic() < end, self.tool("list")
            for page in self.good("wait", names=list(names), timeout=2, **args)["ready"]:
                pages[page["name"]] = page
        return pages

    def one(self, name="w", **args):
        return self.finish(name, **args)[name]

    def phase(self, name, phase):
        until(lambda: self.good("list", name=name)["agents"][0]["phase"] == phase)

    def runs(self, name):
        path = self.folder / f"{name}.runs"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def count(self, name):
        return f"COUNT {self.folder / (name + '.runs')}\n"

    def up(self, name="m1"):
        """A call reads the state from the file, which the supervisor writes a moment after the tunnel is up."""
        from dot_bridge import machines

        path = self.home / ".dot_bridge" / "machines" / "supervisor.json"
        return until(lambda: machines.read_json(path).get("tunnels", {}).get(name, {}).get("state") == "up")

    def away(self, name="m1"):
        """No connection works any more, neither the standing one nor a new one."""
        host = self.folder / "hosts" / name
        (host / "down").touch()
        for pid in tunnel_pids(host):
            os.kill(pid, signal.SIGKILL)
        until(lambda: self.supervisor.value.states[name]["state"] != "up")

    def without_tunnel(self, name="m1"):
        """The machine answers, but nobody can open the way back to this PC."""
        host = self.folder / "hosts" / name
        (host / "no-forward").touch()
        for pid in tunnel_pids(host):
            os.kill(pid, signal.SIGKILL)
        until(lambda: self.supervisor.value.states[name]["state"] != "up")
        return host / "no-forward"

    def back(self, name="m1"):
        (self.folder / "hosts" / name / "down").unlink()
        (self.supervisor.root / f"wake-{name}").touch()

    def close(self):
        from dot_bridge import machines

        self.session.close()
        if self.supervisor:
            self.supervisor.close()
        for name in machines.load(self.home):  # ends a supervisor process that a test has started
            machines.remove(self.home, name, force=True)
        until(lambda: not machines.supervisor(self.home), 30)
        self.gateway.close()
        end_host(self.folder / "hosts")


@pytest.fixture
def farm(tmp_path, monkeypatch):
    value = Farm(tmp_path, monkeypatch)
    yield value
    value.close()


def stand_ins(farm, order):
    """Processes of the stand-in client or its children on any host."""
    found = []
    folder = os.fsencode(farm.folder)
    prefix = b"DOT_BRIDGE_MACHINE_TURN="
    # A test run inside a worker passes its own turn marker to SSH and other control processes.
    launcher = prefix + os.fsencode(os.environ.get("DOT_BRIDGE_MACHINE_TURN", ""))
    for entry in Path("/proc").glob("[0-9]*/environ"):
        try:
            env = entry.read_bytes()
            if folder in env and any(field.startswith(prefix) and field != launcher for field in env.split(b"\0")):
                line = (entry.parent / "cmdline").read_bytes().replace(b"\0", b" ").decode()
                if order in line and (entry.parent / "stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
                    found.append(line)
        except OSError:
            continue
    return found


def on_host(farm, host, text):
    """(pid) of the processes of one host whose command line holds the text."""
    found = []
    for entry in Path("/proc").glob("[0-9]*/environ"):
        with contextlib.suppress(OSError):
            if f"HOME={farm.folder / 'hosts' / host}".encode() in entry.read_bytes().split(b"\0"):
                line = (entry.parent / "cmdline").read_bytes().replace(b"\0", b" ").decode()
                if text in line:
                    found.append(int(entry.parent.name))
    return found


# --- a group of machines, and a lead on one of them ---

GROUP_SSH = """
import os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
while args[0].startswith("-"): args = args[2:] if args[0] == "-o" else args[1:]
name, command = args
home = Path({hosts!r}) / name
if (home / "alone").exists():
    print("No connection to " + name + " over the relay: node offline", file=sys.stderr); sys.exit(255)
with open(home / "from-group", "a") as log: log.write(Path(os.environ["HOME"]).name + "\\n")
env = dict(os.environ, HOME=str(home), PATH=f"{{home / 'bin'}}:/usr/bin:/bin")
for key in [key for key in env if key.startswith(("DOT_BRIDGE_", "CODEX_"))]: del env[key]
sys.exit(subprocess.run(["sh", "-c", command], env=env, cwd=home, start_new_session=True).returncode)
"""


class Crew:
    """The machines of a farm as one group. Their ssh knows each other by name, as after `compute group`."""

    def __init__(self, farm, *names):
        self.farm, self.names = farm, names
        farm.add(*names)
        for name in names:
            home = farm.folder / "hosts" / name
            path = home / "bin" / "ssh"
            path.write_text(f"#!{sys.executable}\n" + GROUP_SSH.format(hosts=str(farm.folder / "hosts")))
            path.chmod(0o755)
            top = home / ".local/state/dot-bridge-group"
            top.mkdir(parents=True)
            (top / "name").write_text(name)
            (top / "pairs").write_text(json.dumps({one: {} for one in names}))
            farm.up(name)
            self.prepare(name)

    def prepare(self, name):
        from dot_bridge import machines

        machines.prepare(self.farm.home, name)

    def home(self, name):
        return self.farm.folder / "hosts" / name

    def program(self, name):
        (found,) = self.home(name).glob("dir/*/tools/dot_bridge")
        return str(found)

    def start(self, name, *words):
        """`dot_bridge machine ...` typed on this machine by a person."""
        home = self.home(name)
        env = dict(os.environ, HOME=str(home), PATH=f"{home / 'bin'}:/usr/bin:/bin")
        pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return subprocess.Popen([self.program(name), "machine", *words, "--json"], env=env, cwd=home, **pipes)

    @staticmethod
    def expected(words, code):
        """`wait` and `answer` end with 1 for work that ended badly. test_machine_codes looks at that on purpose."""
        return (0, 1) if code is None and words[0] in ("wait", "answer") else (code or 0,)

    def __call__(self, name, *words, code=None, given=None):
        child = self.start(name, *words)
        out, err = child.communicate(given, timeout=90)
        assert child.returncode in self.expected(words, code), (child.returncode, out, err)
        return json.loads(out)

    def order(self, name, text):
        """A prompt file on this machine."""
        path = self.home(name) / f"order-{secrets.token_hex(4)}.md"
        path.write_text(text)
        return str(path)

    def pc(self, *words, code=None):
        """`dot_bridge machine ...` on the PC."""
        import contextlib as tools
        import io

        from dot_bridge.cli import main

        with tools.redirect_stdout(io.StringIO()) as out:
            done = main(["--codex-home", str(self.farm.home), "machine", *words, "--json"])
        assert done in self.expected(words, code), (done, out.getvalue())
        return json.loads(out.getvalue())

    def row(self, name, worker, on="m1"):
        return next(row for row in self(on, "status", name)["work"] if row["name"] == worker)
