"""Run workspace commands in a local Podman container (Windows WSL or native POSIX Podman).

SPDX-License-Identifier: 0BSD
"""

import shlex
import shutil
import subprocess
import sys
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path, PureWindowsPath
from typing import BinaryIO
from uuid import uuid4

from .windows_console import BACKGROUND
from .registry import process as bridge_env
from .workspace_turn import _command_remaining

_MAX_OUTPUT = 12 * 1024
_TIMEOUT = 65
DEFAULT_PODMAN_DISTRO = "podman-machine-default"
DEFAULT_PODMAN_IMAGE = "localhost/dot-python:1"
DEFAULT_PODMAN_TASKS_ROOT = "$HOME/.local/share/dot-tasks"
DEFAULT_PODMAN_PYTHONPATH = "/work/src"

_PODMAN = (
    'd="$HOME/.local/share/dot-tasks"; '
    'exec podman --root "$d/root" --runroot "$d/run" --cgroup-manager=cgroupfs --storage-driver=vfs '
)
_RUN_OPTIONS = (
    "--rm --pull=never --network=none --cap-drop=all --security-opt=no-new-privileges "
    "--read-only --tmpfs /tmp:rw,size=64m --timeout=45 --pids-limit=128 "
    '-v "$PWD:/work:rw" -w /work --env PYTHONPATH=/work/src localhost/dot-python:1 /bin/sh -c "$1"'
)


_SCRIPT = _PODMAN + "run " + _RUN_OPTIONS
_NAMED_SCRIPT = _PODMAN + 'run --name "$0" ' + _RUN_OPTIONS
_KILL_SCRIPT = _PODMAN + 'kill "$1"'


def _build_scripts() -> tuple[str, str, str]:
    tasks_root = (bridge_env.get("DOT_BRIDGE_TASKS_ROOT") or "").strip()
    image = (bridge_env.get("DOT_BRIDGE_PODMAN_IMAGE") or "").strip()
    py_path = (bridge_env.get("DOT_BRIDGE_PODMAN_PYTHONPATH") or "").strip()
    if not tasks_root and not image and not py_path:
        return _SCRIPT, _NAMED_SCRIPT, _KILL_SCRIPT
    root_expr = shlex.quote(tasks_root) if tasks_root else '"$HOME/.local/share/dot-tasks"'
    img_q = shlex.quote(image or DEFAULT_PODMAN_IMAGE)
    py_q = shlex.quote(py_path or DEFAULT_PODMAN_PYTHONPATH)
    podman = (
        f"d={root_expr}; "
        'exec podman --root "$d/root" --runroot "$d/run" --cgroup-manager=cgroupfs --storage-driver=vfs '
    )
    run_opts = (
        "--rm --pull=never --network=none --cap-drop=all --security-opt=no-new-privileges "
        "--read-only --tmpfs /tmp:rw,size=64m --timeout=45 --pids-limit=128 "
        f'-v "$PWD:/work:rw" -w /work --env PYTHONPATH={py_q} {img_q} /bin/sh -c "$1"'
    )
    return podman + "run " + run_opts, podman + 'run --name "$0" ' + run_opts, podman + 'kill "$1"'


def _wait(process, remaining):
    if remaining is None:
        return process.wait(timeout=_TIMEOUT)
    end = time.monotonic() + _TIMEOUT
    while True:
        budget = remaining()
        left = end - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired("workspace_exec", _TIMEOUT)
        try:
            return process.wait(timeout=min(0.1, budget, left))
        except subprocess.TimeoutExpired:
            pass


def _stop_container(process, prefix, kill_script, name, root, env):
    # Registration can race cancellation during WSL startup.
    deadline = time.monotonic() + 5
    while True:
        try:
            subprocess.run(
                [*prefix, kill_script, "sh", name],
                cwd=root,
                env=env,
                shell=False,
                check=True,
                timeout=2,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **BACKGROUND,
            )
            return
        except (OSError, subprocess.SubprocessError):
            if process.poll() is not None:
                return
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _read_output(stream: BinaryIO) -> str:
    # Look ahead up to three bytes to finish a UTF-8 character at the limit.
    # The encoded slice below drops any character that crosses the boundary.
    data = bytearray()
    remaining = _MAX_OUTPUT + 3
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            break
        data.extend(chunk)
        remaining -= len(chunk)
    else:
        # Keep draining the pipe so a verbose command can finish.
        while stream.read(64 * 1024):
            pass
    text = data.decode("utf-8", errors="replace")
    # Replacement characters can expand invalid bytes beyond the budget.
    return text.encode("utf-8")[:_MAX_OUTPUT].decode("utf-8", errors="ignore")


def execute(root: Path, command: str) -> dict:
    """Run in a caller-validated root. Return combined output and exit code (124 on host timeout)."""
    script, named_script, kill_script = _build_scripts()
    if sys.platform == "win32":
        root_value = bridge_env.get("SYSTEMROOT") or next(
            (v for k, v in bridge_env.items() if k.upper() == "SYSTEMROOT"), ""
        )
        system_root = PureWindowsPath(root_value)
        if not system_root.is_absolute():
            raise ValueError("SystemRoot must be absolute")
        distro = (bridge_env.get("DOT_BRIDGE_PODMAN_DISTRO") or DEFAULT_PODMAN_DISTRO).strip()
        wsl = str(system_root / "System32" / "wsl.exe")
        prefix = [wsl, "-d", distro, "--exec", "sh", "-c"]
        env = {"SystemRoot": str(system_root)}
    else:
        sh_bin = shutil.which("sh") or "/bin/sh"
        if not shutil.which("podman"):
            raise OSError("Workspace execution requires podman on PATH")
        prefix = [sh_bin, "-c"]
        env = {k: v for k, v in bridge_env.items() if k in ("HOME", "PATH", "XDG_RUNTIME_DIR", "TMPDIR")}
    remaining = _command_remaining.get()
    if remaining is None:
        argv = [*prefix, script, "sh", command]
    else:
        remaining()
        # $0 is generated locally. Only the container shell interprets $1 as code.
        name = "dot-" + uuid4().hex
        argv = [*prefix, named_script, name, command]
    with (
        subprocess.Popen(
            argv,
            cwd=root,
            shell=False,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **BACKGROUND,
        ) as process,
        ThreadPoolExecutor(max_workers=1) as reader,
    ):
        assert process.stdout is not None
        output = reader.submit(_read_output, process.stdout)
        try:
            exit_code = _wait(process, remaining)
        except (CancelledError, TimeoutError, subprocess.TimeoutExpired) as exc:
            try:
                if remaining is not None:
                    _stop_container(process, prefix, kill_script, name, root, env)
            finally:
                process.kill()
                process.wait()
                output.result()
            if not isinstance(exc, subprocess.TimeoutExpired):
                raise
            exit_code = 124
        return {"exit_code": exit_code, "output": output.result()}
