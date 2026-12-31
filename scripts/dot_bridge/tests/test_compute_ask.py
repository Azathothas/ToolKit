"""The commands OpenSSH calls and the cost of starting them."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_compute_proxy_contract import standing  # noqa: F401

from dot_bridge import compute_ask as ask

SRC = Path(ask.__file__).parents[1]


@pytest.mark.parametrize(
    "argv, short",
    [
        (["--codex-home", "HOME", "compute", "proxy", "dev.dbr"], True),
        (["--codex-home", "HOME", "compute", "known-host", "dev.dbr"], True),
        (["--codex-home", "HOME", "compute", "proxy", "--route", "portal", "dev.dbr"], False),
        (["--codex-home", "HOME", "compute", "proxy", "--ssh-target", "container"], False),
        (["--codex-home", "relative", "compute", "proxy", "dev.dbr"], False),
        (["--codex-home", "HOME", "compute", "ssh", "dev.dbr"], False),
    ],
)
def test_recognize_generated_ssh_commands(tmp_path, argv, short):
    assert (ask.plain([str(tmp_path) if word == "HOME" else word for word in argv]) is not None) is short


def modules(code):
    code += "; import sys; print(*sys.modules)"
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    return set(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env).stdout.split())


def test_the_start_of_a_login_stays_short():
    """Each of these takes 20 to 200 ms. OpenSSH starts this program for every connection."""
    asks = modules("import dot_bridge.__main__, dot_bridge.compute_ask")
    assert not asks & {"dataclasses", "inspect", "argparse", "asyncio", "json", "subprocess"}
    names = "compute_session, compute_admission, compute_lifecycle, compute_maintenance, compute_socket"
    dials = modules(f"from dot_bridge import compute_dial, {names}")
    assert "websockets" in dials and not dials & HEAVY


OURS = ("asb", "backend", "worker_plane", "agents", "agent_spec", "analytics", "install_mcp", "distribution")
HEAVY = {"httpx", "httpcore", "h2"} | {
    f"dot_bridge.{name}" for name in (*OURS, "cloud_worker_env", "network", "tailnet_worker")
}


def test_a_whole_login_loads_nothing_heavy_before_it_dials(standing):  # noqa: F811
    """An import inside of a function costs the same, and the list above does not see it."""
    home, handle = standing
    code = (
        "import os, sys; from dot_bridge import compute_transport as t; "
        "t.portal_socket = lambda *a, **k: (print(*sys.modules, flush=True), os._exit(0)); "
        f"sys.argv = ['dot_bridge', '--codex-home', {str(home)!r}, 'compute', 'proxy', {handle!r}]; "
        "from dot_bridge.__main__ import run; run()"
    )
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60)
    loaded = set(done.stdout.split())
    assert "dot_bridge.compute_admission" in loaded, done.stderr
    assert not loaded & HEAVY
