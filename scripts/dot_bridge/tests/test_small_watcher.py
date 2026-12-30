# SPDX-License-Identifier: 0BSD
"""The process that watches a plain gateway does not load the program, and its worker answers for the options."""

import json
import os
import subprocess
import sys
import time
import urllib.request

import psutil
import pytest

from ports import free_port
from dot_bridge import fileio


@pytest.fixture
def start(tmp_path):
    home = tmp_path / "codex"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DOT_BRIDGE_", "MSYSTEM"))}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), CODEX_HOME=str(home))
    cli = [sys.executable, "-X", "importtime", "-P", "-m", "dot_bridge", "--codex-home", str(home)]
    running = []

    def run(*words, **more):
        proc = subprocess.Popen(
            [*cli, *words], env=env | more, stdout=subprocess.PIPE, stderr=(tmp_path / "err").open("wb")
        )
        running.append(proc)
        return proc

    yield run
    for proc in running:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()


def healthy(port):
    for _ in range(300):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as reply:
                return json.loads(reply.read())
        except OSError:
            time.sleep(0.1)
    raise AssertionError("no gateway")


def test_a_plain_gateway_has_a_small_watcher_and_restarts(start, tmp_path):
    port = free_port()
    watcher = start("serve", "--port", str(port), "--token", "test-bearer")
    healthy(port)
    # A virtual environment may launch the supervisor through a redirector.
    marker = tmp_path / "codex" / ".dot_bridge" / f"restart-{port}.json"
    deadline = time.monotonic() + 15
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    record = json.loads(fileio.read_shared(marker))
    supervisor = psutil.Process(record["pid"])
    assert supervisor.create_time() == record["started"]
    launcher = psutil.Process(watcher.pid)
    assert supervisor == launcher or launcher in supervisor.parents()
    (first,) = supervisor.children()
    # -X importtime counts for the watcher alone: its worker gets a command line of its own.
    loaded = (tmp_path / "err").read_text(encoding="utf-8", errors="replace")
    assert "dot_bridge.gateway_restart\n" in loaded
    assert not any(f"dot_bridge.{name}\n" in loaded for name in ("cli", "gateway", "http_server", "agents"))
    assert start("gateway", "restart", "--graceful", "--port", str(port), "--drain-seconds", "0").wait(60) == 0
    _, alive = psutil.wait_procs([first], timeout=15)
    assert not alive
    assert "started_at" in healthy(port)
    assert any(child != first for child in supervisor.children())
    assert watcher.poll() is None
    children = supervisor.children(recursive=True)
    supervisor.kill()
    watcher.wait(timeout=30)
    psutil.wait_procs(children, timeout=30)
    assert not any(p.is_running() and p.status() != psutil.STATUS_ZOMBIE for p in children)


@pytest.mark.parametrize(
    "words, code", [(("--port", "no"), 2), (("--default-plane", "subagent"), 1), (("--nonsense",), 2)]
)
def test_a_wrong_option_gives_the_same_answer(start, tmp_path, words, code):
    def answer(proc):
        out = proc.communicate(timeout=60)[0].decode()
        lines = (tmp_path / "err").read_text(encoding="utf-8", errors="replace").splitlines()
        return proc.returncode, out + "\n".join(line for line in lines if not line.startswith("import time:"))

    alone = answer(start("serve", *words))
    # An option in front that the watcher does not know makes it load the whole program.
    assert alone == answer(start("--address-family", "auto", "serve", *words))
    assert alone[0] == code and "dot_bridge" in alone[1]


@pytest.mark.parametrize("words", [("--help",), ("--force-plane", "echo", "--help")])
def test_help_still_comes(start, words):
    proc = start("serve", *words)
    assert b"--port" in proc.communicate(timeout=60)[0] and proc.returncode == 0


def test_occupied_port_returns_the_worker_error(start, tmp_path):
    import socket

    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        proc = start("serve", "--port", str(occupied.getsockname()[1]), "--token", "fixture")
        proc.communicate(timeout=15)
        assert proc.returncode
        err = (tmp_path / "err").read_text(encoding="utf-8", errors="replace")
        assert "Traceback" not in err and "port" in err.lower()
