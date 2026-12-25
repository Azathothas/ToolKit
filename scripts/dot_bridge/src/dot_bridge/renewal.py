# SPDX-License-Identifier: 0BSD
"""One renewal of a sign-in in a process of its own.

Two callers need it. An early renewal runs beside a command that does not wait for it and can end at any time. And a
caller inside a Windows job that no program can leave takes every program with it when the job ends, also one that has
the only copy of a new key. The process does what `AuthManager.refresh` does, under the same lock, and writes the same
report. It gets a hash of the key on its command line, never the key."""

from __future__ import annotations

import argparse
import functools
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .registry import process as bridge_env

NO_WINDOW, NEW_GROUP, BREAKAWAY, SUSPENDED = 0x08000000, 0x200, 0x01000000, 0x4
# How long Windows may take to start a process for us.
START_SECONDS = 20.0
# Win32_Process.Create starts the program from a service of Windows, so no job of ours holds it. The environment goes
# along in the call, or proxy settings would be lost. Nothing of it is in a file or on a command line.
_BY_WINDOWS = (
    "$line = $env:DOT_BRIDGE_RENEWAL_COMMAND; Remove-Item Env:DOT_BRIDGE_RENEWAL_COMMAND;"
    "$all = [string[]](Get-ChildItem Env: | ForEach-Object { $_.Name + '=' + $_.Value });"
    "$start = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly"
    " -Property @{ ShowWindow = [uint16]0; EnvironmentVariables = $all };"
    "$made = Invoke-CimMethod -ClassName Win32_Process -MethodName Create"
    " -Arguments @{ CommandLine = $line; CurrentDirectory = $env:SystemRoot; ProcessStartupInformation = $start };"
    "if ($made.ReturnValue -eq 0) { $made.ProcessId }"
)
OFFICIAL_NAMES = frozenset({"codex", "codex.exe", "chatgpt.exe", "chatgpt-desktop.exe"})


@functools.cache
def held_by_job() -> bool:
    """A Windows job of this process keeps every program that it starts, so the end of the job ends them too.

    Asked with a process that never runs an instruction: started outside the job if Windows allows it, then ended. Of
    several jobs around us an outer one can hold it although Windows accepted the flag, so only the look tells."""
    if os.name != "nt":
        return False
    import ctypes

    probe = [str(Path(bridge_env.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "cmd.exe")]
    try:
        process = subprocess.Popen(probe, creationflags=NO_WINDOW | BREAKAWAY | SUSPENDED)
    except OSError:
        return True
    held = ctypes.c_int(1)
    try:
        ctypes.windll.kernel32.IsProcessInJob(ctypes.c_void_p(int(process._handle)), None, ctypes.byref(held))
    finally:
        process.kill()
        process.wait()
    return bool(held.value)


def official_program_runs() -> bool:
    """An official program of this user can renew the same key. Its name is enough: a wrong yes only costs time."""
    import psutil

    try:
        return any((p.info["name"] or "").lower() in OFFICIAL_NAMES for p in psutil.process_iter(["name"]))
    except (psutil.Error, OSError):
        return True


def _python() -> str:
    """Without a console on Windows, so that no window can appear."""
    quiet = Path(sys.executable).with_name("pythonw.exe")
    return str(quiet) if os.name == "nt" and quiet.is_file() else sys.executable


def _start_by_windows(argv: list[str], *, wait: bool = True) -> int | None:
    root = Path(bridge_env.get("SYSTEMROOT", r"C:\Windows"))
    shell = root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    call = [str(shell), "-NoProfile", "-NonInteractive", "-Command", _BY_WINDOWS]
    env = dict(bridge_env.copy(), DOT_BRIDGE_RENEWAL_COMMAND=subprocess.list2cmdline(argv))
    quiet = {"stdin": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "creationflags": NO_WINDOW, "env": env}
    try:
        if not wait:
            subprocess.Popen(call, stdout=subprocess.DEVNULL, **quiet)
            return 0
        done = subprocess.run(call, stdout=subprocess.PIPE, timeout=START_SECONDS, **quiet)
        return int(done.stdout.split()[-1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None  # Some companies forbid such a start.


def start(
    home: Path, key: str, reason: str, *, codex_bin: str | None = None, direct: bool = False, wait: bool = True
) -> int | None:
    """The PID of a process that renews `key` and that the end of this one does not end. None: there is no such way.

    `wait=False` does not wait for the answer of Windows. Then the PID can be 0, and nobody knows if it began."""
    argv = [_python(), "-I", "-m", "dot_bridge.renewal", str(home.resolve()), key, reason]
    if codex_bin is not None:
        argv.append(f"--codex-bin={codex_bin}")
    if direct:
        argv.append("--direct")
    if held_by_job():
        return _start_by_windows(argv, wait=wait)
    free = (
        {"creationflags": NO_WINDOW | NEW_GROUP | BREAKAWAY}
        if os.name == "nt"
        else {"start_new_session": True, "close_fds": True}
    )
    quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    try:
        return subprocess.Popen(argv, cwd=str(Path(sys.executable).parent), **quiet, **free).pid
    except OSError:
        return None


def renew_now(home: Path) -> tuple[dict[str, Any], int]:
    """The command `renew-sign-in`: one renewal on purpose. The report has times and no key."""
    from .auth import AuthManager, load_auth_file
    from .errors import BridgeError
    from .slot_holders import profile_name

    def end(creds):
        return creds.claims.exp and time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(creds.claims.exp))

    report: dict[str, Any] = {"profile": profile_name(home.resolve()), "status": "failed"}
    try:
        before = load_auth_file(home)
        report["ends_before"] = report["ends_after"] = end(before)
        manager = AuthManager(home)
        after = manager.refresh(previous_access_token=before.access_token, refresh_reason="asked_for")
    except BridgeError as exc:
        again = exc.code == "reauth_required"
        report.update(status="sign_in_again" if again else "failed", code=exc.code, detail=str(exc))
        return report, 3 if again else 1
    other = (manager.last_refresh or {}).get("strategy") in ("already_rotated", "desktop_rotation")
    report.update(status="renewed_by_another_program" if other else "renewed", ends_after=end(after))
    return report, 0


def words(report: dict[str, Any]) -> str:
    who, before, after = report["profile"], report.get("ends_before"), report.get("ends_after")
    if report["status"].startswith("renewed"):
        by = " by another program" if report["status"] != "renewed" else ""
        return f"The sign-in of {who} was renewed{by}. The access token ended {before}, the new one ends {after}."
    if report["status"] == "sign_in_again":
        return report["detail"]
    return f"The sign-in of {who} was not renewed. The old access token still ends {before}. {report['detail']}"


def main(argv: list[str] | None = None) -> int:
    from .auth import AuthManager, key_mark, load_auth_file
    from .errors import BridgeError

    parser = argparse.ArgumentParser(prog="dot_bridge.renewal")
    parser.add_argument("home", type=Path)
    parser.add_argument("key")
    parser.add_argument("reason")
    parser.add_argument("--codex-bin")
    parser.add_argument("--direct", action="store_true")
    args = parser.parse_args(argv)
    manager = AuthManager(args.home, codex_bin=args.codex_bin, allow_direct_refresh=args.direct, in_own_process=True)
    try:
        current = load_auth_file(args.home)
        if key_mark(current) == args.key:
            manager.refresh(previous_access_token=current.access_token, refresh_reason=args.reason)
    except BridgeError:
        return 1  # The report has the reason.
    return 0


if __name__ == "__main__":
    sys.exit(main())
