# SPDX-License-Identifier: 0BSD
"""Start an isolated Docker daemon inside a Linux guest."""

import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def daemon_exited(proc):
    # Keep the leader waitable until our final group signal so its PID cannot be reused.
    return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def main(starter=None):
    import fcntl

    driver, parent, mirror = sys.argv[1:]
    os.umask(0o077)
    if os.getuid() == 0 or not all(shutil.which(tool) for tool in ("docker", "dockerd-rootless.sh")):
        sys.exit(20)
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime or not Path(runtime).is_dir():
        sys.exit(20)
    run = Path(runtime) / "dot-bridge-docker"
    run.mkdir(mode=0o700, exist_ok=True)
    socket = "unix://" + str(run / "docker.sock")
    store = (Path(parent) if parent else Path.home() / ".local/share") / "dot-bridge-docker"
    config = {"storage-driver": driver, "data-root": str(store / "data"), "features": {"containerd-snapshotter": False}}
    if mirror:
        config["registry-mirrors"] = [mirror]

    def check_starter():
        if starter is not None and os.getppid() != starter:
            sys.exit(24)

    def docker(*args):
        check_starter()
        return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=5)

    def active_driver():
        p = docker("--host", socket, "info", "--format", "{{.Driver}}")
        return p.stdout.strip() if p.returncode == 0 else ""

    with (run / "start.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(21)
        if not parent:
            store.parent.mkdir(parents=True, exist_ok=True)
        if not store.parent.is_dir():
            sys.exit(22)
        settings = store / "daemon.json"
        if not store.exists():
            # Publish the directory with complete settings; a failed write must not claim the volume.
            with tempfile.TemporaryDirectory(dir=store.parent) as temporary:
                prepared = Path(temporary) / "store"
                prepared.mkdir()
                (prepared / settings.name).write_text(json.dumps(config))
                try:
                    prepared.rename(store)
                except OSError as exc:
                    if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                        raise
        try:
            matches = settings.is_file() and json.loads(settings.read_text()) == config
        except ValueError:
            matches = False
        if not matches:
            sys.exit(22)
        context = docker("context", "inspect", "dot-bridge", "--format", "{{.Endpoints.docker.Host}}")
        if context.returncode == 0 and context.stdout.strip() != socket:
            sys.exit(23)
        pid = run / "dockerd.pid"
        active = active_driver()
        current = run / "data-dir"
        proc = None
        try:
            if active:
                if active != driver or not current.exists() or current.read_text() != str(store):
                    sys.exit(22)
            else:
                if pid.exists() or (run / "docker.sock").exists():
                    sys.exit(24)
                current.write_text(str(store))
                with (run / "daemon.log").open("ab") as log:
                    proc = subprocess.Popen(
                        [
                            "dockerd-rootless.sh",
                            "--config-file",
                            str(settings),
                            "--host",
                            socket,
                            "--exec-root",
                            str(run / "exec"),
                            "--pidfile",
                            str(pid),
                        ],
                        env={**os.environ, "XDG_RUNTIME_DIR": str(run)},
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=log,
                        start_new_session=True,
                    )
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline and not daemon_exited(proc):
                    if active_driver() == driver:
                        break
                    time.sleep(0.5)
                else:
                    sys.exit(24)
            if (
                context.returncode
                and docker("context", "create", "dot-bridge", "--docker", "host=" + socket).returncode
            ):
                sys.exit(23)
            check_starter()
            print(driver, flush=True)
        except BaseException:
            if proc is not None:
                # Only the session created by this attempt belongs to us.
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    deadline = time.monotonic() + 3
                    while not daemon_exited(proc) and time.monotonic() < deadline:
                        time.sleep(0.05)
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            raise


if __name__ == "__main__":
    # A killed launcher cannot run a finally block. Keep the daemon's waitable
    # parent outside the launcher's session until readiness has been published.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    starter = os.getpid()
    supervisor = os.fork()
    if supervisor == 0:
        os.setsid()
        main(starter)
    else:
        _, status = os.waitpid(supervisor, 0)
        exit_status = os.waitstatus_to_exitcode(status)
        sys.exit(exit_status if exit_status >= 0 else 128 - exit_status)
