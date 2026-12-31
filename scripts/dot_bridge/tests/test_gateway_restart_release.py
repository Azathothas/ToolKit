# SPDX-License-Identifier: 0BSD
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import sysconfig
import time
import venv

import history
import httpx
import pytest
from conftest import write_auth_json
from ports import free_port

from dot_bridge.release_layout import VERSIONS


@pytest.mark.skipif(os.name != "posix", reason="POSIX launcher layout; run Windows installer handoffs separately")
def test_pinned_pool_restarts_from_previous_release_to_base_and_back(tmp_path, monkeypatch):
    package = Path(__file__).resolve().parents[1]
    tag = "dot-bridge-v0.2.1"
    older = history.unpack(tmp_path / "older", tag, "src/dot_bridge")
    base = tmp_path / "installation"
    versions = base / VERSIONS
    selected = versions / tag
    old_env = selected / "tools/dot-bridge"
    loaded = tmp_path / "loaded"
    for prefix, source in ((base, package), (old_env, older)):
        venv.EnvBuilder(symlinks=True).create(prefix)
        site = prefix / Path(sysconfig.get_path("purelib")).relative_to(sys.prefix)
        (site / "record_fixture_generation.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "if any('gateway_restart import _worker' in w for w in sys.orig_argv):\n"
            f"    with Path({str(loaded)!r}).open('a') as f: print(sys.prefix, file=f)\n"
        )
        # Use locked dependencies and published source; -I ignores the checkout's PYTHONPATH.
        (site / "fixture.pth").write_text(
            "\n".join(
                map(
                    str,
                    (
                        source / "src",
                        sysconfig.get_path("purelib"),
                        package / "tests/offline",
                        "import db_offline_guard; db_offline_guard.install()",
                        "import record_fixture_generation",
                    ),
                )
            )
            + "\n"
        )
    launcher = base / "bin/dot_bridge"
    launcher.touch()
    (base / "uv-receipt.toml").write_text(
        "[tool]\nentrypoints = [{install-path = " + json.dumps(str(launcher)) + "}]\n"
    )
    (selected / "lease").touch()
    pointer = versions / "current"
    pointer.write_text(tag)
    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps({"profiles": {n: {"codexHomeDir": str(tmp_path / n)} for n in ("a", "b")}}))
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(profiles))
    for name in ("a", "b"):
        write_auth_json(tmp_path / name, account_id=name)
    home = tmp_path / "gateway"
    home.mkdir()
    port = free_port()
    token = tmp_path / "batch.token"
    token.write_text("synthetic-original")
    cli = [base / "bin/python", "-I", "-m", "dot_bridge", "--codex-home", str(home)]
    url = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("DOT_BRIDGE_BASE_URL", url)
    monkeypatch.setenv("DOT_BRIDGE_ASB_URL", url)
    log = tmp_path / "server.log"
    with log.open("w") as output:
        proc = subprocess.Popen(
            [
                *cli,
                "serve",
                "--port",
                str(port),
                "--pool-profiles",
                "a,b",
                "--share-history",
                "--token-file",
                str(token),
            ],
            stdout=output,
            stderr=output,
            start_new_session=True,
        )
    marker = home / f".dot_bridge/restart-{port}.json"
    try:
        while not marker.exists():
            assert proc.poll() is None, log.read_text()[-600:]
            time.sleep(0.03)
        for pinned in (False, True):
            if pinned:
                pointer.write_text(tag)
                # An older release refuses a home that a newer one served last. The updater lifts that on the way back.
                (home / ".dot_bridge/gateway-release.json").unlink()
            else:
                pointer.unlink()
            token.write_text("synthetic-later" if pinned else "synthetic-next")
            before = json.loads(marker.read_text())["generation"]
            reply = subprocess.run(
                [*cli, "gateway", "restart", "--graceful", "--port", str(port)],
                capture_output=True,
                text=True,
                timeout=50,
            )
            assert reply.returncode == 0, (pinned, reply.stderr)
            assert json.loads(marker.read_text())["generation"] != before
            ping = httpx.post(
                url + "/mcp",
                json={"id": 1, "method": "ping", "jsonrpc": "2.0"},
                headers={"Authorization": "Bearer " + token.read_text()},
                trust_env=False,
            )
            assert ping.status_code == 200 and ping.json()["id"] == 1
        assert loaded.read_text().splitlines() == list(map(str, [old_env, base, old_env]))
    finally:
        try:
            if proc.poll() is None and not marker.exists():
                os.killpg(proc.pid, signal.SIGINT)
            elif proc.poll() is None:
                owner = json.loads(marker.read_text())["pid"]
                if os.getpgid(owner) == proc.pid:
                    os.kill(owner, signal.SIGINT)
            proc.wait(15)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
