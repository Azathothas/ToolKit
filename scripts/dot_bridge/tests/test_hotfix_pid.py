# SPDX-License-Identifier: 0BSD
"""The saved cloud image of 0.1.5 carries a pid file. Only a live installer may block a new one."""

import hashlib
import os
import signal
import shutil
import subprocess
import sys
import uuid
from types import SimpleNamespace as NS

import pytest

from dot_bridge import cloud_env
from dot_bridge import cloud_worker_env as cloud

linux = pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("flock") or not shutil.which("setsid"), reason="needs Linux"
)


def start(home, script=b"exit 0\n", *, own_pid=False):
    # As in cloud.bootstrap: the detached job of an earlier run removes the script of its own name at its end.
    run = uuid.uuid4().hex
    path = f"/tmp/dot-bridge-cw-{run}.sh"
    with open(path, "wb") as stream:
        stream.write(script)
    prefix = 'echo $$ > "$HOME/.local/state/dot-bridge-cloud-worker/bootstrap.pid"\n' if own_pid else ""
    result = subprocess.run(
        ["sh", "-c", prefix + cloud.BOOTSTRAP_START, "cwb", "install", run, hashlib.sha256(script).hexdigest()],
        env={"HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode:
        os.unlink(path)
    return result


@linux
@pytest.mark.parametrize("command", [["sleep", "60"], None, ["sh", "-c", "sleep 1; :", "inspect-dot-bridge-cw.log"]])
def test_a_reused_pid_never_blocks_the_installer(tmp_path, command):
    state = tmp_path / ".local/state/dot-bridge-cloud-worker"
    state.mkdir(parents=True)
    other = subprocess.Popen(command, start_new_session=True) if command else None
    (state / "bootstrap.pid").write_text(f"{other.pid if other else ''}\n")
    try:
        result = start(tmp_path)
    finally:
        if other:
            os.killpg(other.pid, signal.SIGKILL)  # Also the sleep below the shell.
            other.wait()
    assert (result.returncode, result.stdout) == (0, "STATE=started\n"), result.stderr
    assert not (state / "bootstrap.pid").exists()


@linux
def test_launcher_own_pid(tmp_path):
    state = tmp_path / ".local/state/dot-bridge-cloud-worker"
    state.mkdir(parents=True)
    result = start(tmp_path, own_pid=True)
    assert (result.returncode, result.stdout) == (0, "STATE=started\n")
    assert not (state / "bootstrap.pid").exists()


@linux
def test_a_live_installer_still_blocks_a_second_one(tmp_path):
    state = tmp_path / ".local/state/dot-bridge-cloud-worker"
    state.mkdir(parents=True)
    # The command line that 0.1.5 used for its detached installer.
    running = subprocess.Popen(["sh", "-c", "sleep 60; :", "/tmp/dot-bridge-cw-install.sh"], start_new_session=True)
    (state / "bootstrap.pid").write_text(f"{running.pid}\n")
    try:
        result = start(tmp_path)
    finally:
        os.killpg(running.pid, signal.SIGKILL)
        running.wait()
    assert (result.returncode, result.stdout) == (1, "STATE=running\n")


def test_a_running_installer_is_named(monkeypatch):
    monkeypatch.setattr(cloud_env.EnvService, "write_file", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        cloud_env.EnvService, "execute", lambda *args, **kwargs: {"exit_code": 1, "stdout": "STATE=running\n"}
    )
    with pytest.raises(cloud.CloudEnvConfigError, match="still running .* Wait one minute"):
        cloud.bootstrap(NS(), "env", install_script="exit 0")


def test_the_start_script_checks_the_process_and_not_only_the_number():
    assert "kill -0" not in cloud.BOOTSTRAP_START
    assert "dot-bridge-cw" in cloud.BOOTSTRAP_START.split("bootstrap.pid", 1)[1]
