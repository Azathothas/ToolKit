# SPDX-License-Identifier: 0BSD
import subprocess
import sys
import time

import pytest
from test_worker_plane import fakes as fakes

from dot_bridge.errors import BridgeError


def test_listener_precedes_home_and_dispatcher(tmp_path):
    # The contender's sentinel stops the test before it could touch the worker registry.
    script = """
import sys
from pathlib import Path
from dot_bridge import cli, gateway, network_health
home = Path(sys.argv[1])
network_health.monitor = lambda *args: lambda: None
gateway.listener_started = lambda home, port, **kw: (home / 'ready').write_text(str(port))
if sys.argv[3] == 'probe':
    def forbidden(*a, **kw):
        raise AssertionError('dispatcher started before admission')
    cli.McpDispatcher = forbidden
sys.exit(cli.main(['--codex-home', str(home), 'serve', '--port', sys.argv[2], '--token', 'test']))
"""

    def command(port, mode):
        return [sys.executable, "-c", script, str(tmp_path), str(port), mode]

    with subprocess.Popen(command(0, "start")) as first:
        try:
            ready = tmp_path / "ready"
            deadline = time.monotonic() + 15
            while not ready.exists() and time.monotonic() < deadline and first.poll() is None:
                time.sleep(0.05)
            port = int(ready.read_text())
            for candidate, message in [(port, "port"), (0, "home")]:
                result = subprocess.run(command(candidate, "probe"), capture_output=True, text=True, timeout=15)
                assert result.returncode and "AssertionError" not in result.stderr, result.stderr
                assert message in result.stderr.lower()
                assert first.poll() is None
        finally:
            first.terminate()
            first.wait(timeout=10)


@pytest.mark.parametrize("owner", ["gone", "live", "new_generation"])
def test_cached_session_checks_registry_custody(fakes, owner):
    pool, _, _ = fakes
    args = dict(model="model", effort=None, context_window=None, tools=[], developer_instructions=None)
    session = pool.acquire("conversation", **args)
    from filelock import FileLock

    token = "a" * 32
    gate = FileLock(str(pool.root / (token + ".owner")))
    generation = session.generation + (owner == "new_generation")
    pool.registry.update(session.key_hash, lambda row: dict(row, owner=token, generation=generation))
    if owner == "live":
        gate.acquire(timeout=0)
    try:
        if owner == "gone":
            assert pool.acquire("conversation", **args) is session
            assert pool._row(session.key_hash)["owner"] == pool.owner
        else:
            with pytest.raises(BridgeError):
                pool.acquire("conversation", **args)
            assert pool._row(session.key_hash)["owner"] == token
    finally:
        gate.release()
        pool.registry.update(session.key_hash, lambda row: dict(row, owner=pool.owner, generation=session.generation))
