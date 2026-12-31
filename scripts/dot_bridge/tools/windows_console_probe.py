# SPDX-License-Identifier: 0BSD
"""Run inside an interactive, disposable Windows test account with a staged uv installation.

Use a stopped, configured gateway profile with an installed stdio MCP entry.
The probe creates a gateway task when the test profile has none.
The update case applies the supplied target to the test installation. Stage a different release first.
"""

import argparse
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from ctypes import wintypes
from pathlib import Path

CASES = ("update", "gateway", "restart", "lease timer", "scheduled task", "MCP")
CLASSES = {"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS"}
SECONDS = 60


def checked(argv, *, timeout=90, **options):
    return subprocess.run(argv, check=True, timeout=timeout, capture_output=True, **options).stdout


class ProbeFailure(Exception):
    """A fixed diagnostic safe to print on the test desktop."""


def require(condition, message):
    if not condition:
        raise ProbeFailure(message)


class Windows:
    """Observe new and re-shown top-level console windows, including windows owned by a terminal broker."""

    def __init__(self):
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        event_proc = ctypes.WINFUNCTYPE(
            None,
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.HWND,
            wintypes.LONG,
            wintypes.LONG,
            wintypes.DWORD,
            wintypes.DWORD,
        )
        self.user.EnumWindows.argtypes = [self.enum_proc, wintypes.LPARAM]
        self.user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.user.IsWindowVisible.argtypes = [wintypes.HWND]
        self.user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user.SetWinEventHook.argtypes = [
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HMODULE,
            event_proc,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        self.user.SetWinEventHook.restype = wintypes.HANDLE
        self.user.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        self.user.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        ]
        self.user.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        self.user.GetProcessWindowStation.restype = wintypes.HANDLE
        self.user.GetThreadDesktop.argtypes = [wintypes.DWORD]
        self.user.GetThreadDesktop.restype = wintypes.HANDLE
        self.user.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.user.OpenInputDesktop.restype = wintypes.HANDLE
        self.user.CloseDesktop.argtypes = [wintypes.HANDLE]
        self.user.GetUserObjectInformationW.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self.shown = set()

        @event_proc
        def on_show(hook, event, hwnd, object_id, child_id, thread_id, event_time):
            if hwnd and object_id == 0 and child_id == 0:
                if row := self.window(hwnd):
                    self.shown.add(row)

        self.callback = on_show
        self.hook = self.user.SetWinEventHook(0x8002, 0x8002, None, on_show, 0, 0, 0)  # EVENT_OBJECT_SHOW
        if not self.hook:
            raise ctypes.WinError(ctypes.get_last_error())

    def interactive(self):
        # A service can enumerate an empty desktop successfully while the user sees another session.
        station = self.user.GetProcessWindowStation()
        flags = (wintypes.DWORD * 3)()  # USEROBJECTFLAGS contains two BOOLs followed by dwFlags.
        size = wintypes.DWORD()
        info = self.user.GetUserObjectInformationW
        if not info(station, 1, flags, ctypes.sizeof(flags), ctypes.byref(size)) or not flags[2] & 1:
            return False
        current = self.user.GetThreadDesktop(ctypes.windll.kernel32.GetCurrentThreadId())
        active = self.user.OpenInputDesktop(0, False, 1)  # DESKTOP_READOBJECTS
        if not active:
            return False
        try:
            names = [ctypes.create_unicode_buffer(256) for _ in range(2)]
            return (
                all(
                    info(handle, 2, name, ctypes.sizeof(name), ctypes.byref(size))
                    for handle, name in zip((current, active), names, strict=True)
                )
                and names[0].value == names[1].value
            )
        finally:
            self.user.CloseDesktop(active)

    def close(self):
        if not self.user.UnhookWinEvent(self.hook):
            raise ctypes.WinError(ctypes.get_last_error())

    def window(self, hwnd):
        cls = ctypes.create_unicode_buffer(128)
        if self.user.GetClassNameW(hwnd, cls, len(cls)) and cls.value in CLASSES:
            pid = wintypes.DWORD()
            self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            return hwnd, pid.value, cls.value

    def visible(self):
        windows = set()

        @self.enum_proc
        def visit(hwnd, _):
            if self.user.IsWindowVisible(hwnd) and (row := self.window(hwnd)):
                windows.add(row)
            return True

        if not self.user.EnumWindows(visit, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        return windows

    def pump(self):
        message = wintypes.MSG()
        while self.user.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
            self.user.DispatchMessageW(ctypes.byref(message))


def observe(action, desktop, *, seconds=SECONDS):
    import psutil

    if not desktop.interactive():
        return "BAD observer cannot see the interactive input desktop"
    desktop.pump()
    desktop.shown.clear()
    before = desktop.visible()
    seen = set()
    family = {os.getpid()}
    errors = []

    def perform():
        try:
            action()
        except subprocess.CalledProcessError as error:
            errors.append(f"command exited {error.returncode}")
        except subprocess.TimeoutExpired as error:
            errors.append(f"command exceeded {error.timeout} seconds")
        except Exception as error:
            # Command lines, captured output and exception strings can contain private profile data.
            errors.append(str(error) if type(error) is ProbeFailure else type(error).__name__)

    thread = threading.Thread(target=perform)
    end = time.monotonic() + seconds
    thread.start()
    try:
        next_scan = next_desktop = 0
        continuous = True
        while time.monotonic() < end or thread.is_alive():
            desktop.pump()
            seen.update(desktop.visible() - before)
            if time.monotonic() >= next_desktop:
                continuous &= desktop.interactive()
                next_desktop = time.monotonic() + 1
            if time.monotonic() >= next_scan:
                # Snapshot parent links even after the intermediate launcher has exited.
                for process in psutil.process_iter(["pid", "ppid"]):
                    if process.info["ppid"] in family:
                        family.add(process.pid)
                next_scan = time.monotonic() + 0.1
            time.sleep(0.01)
        desktop.pump()
        seen.update(desktop.shown)
        seen.update(desktop.visible() - before)
    finally:
        thread.join()
    if not continuous or not desktop.interactive():
        return "BAD observer lost the interactive input desktop"
    owned = [cls for _, pid, cls in seen if pid in family]
    if owned:
        return "BAD " + sorted(owned)[0]
    if seen:
        # Console hosts and Task Scheduler actions can be started by Windows outside the CLI process tree.
        return "BAD visible console with unconfirmed owner on test desktop"
    return "BAD " + errors[0] if errors else "ok"


class Cases:
    def __init__(self, profile, launcher, tag):
        from dot_bridge.windows_console import BACKGROUND

        self.profile, self.launcher, self.tag = profile, launcher, tag
        self.flags = BACKGROUND
        self.base = [str(launcher), "--codex-home", str(profile)]
        self.revision = None

    def cli(self, *args, timeout=90):
        data = json.loads(checked([*self.base, *args, "--json"], timeout=timeout, **self.flags))
        require(
            isinstance(data, dict) and not data.get("error") and not data.get("refused"), "command reported a refusal"
        )
        return data

    def gateway(self):
        status = self.cli("gateway", "status", "--owner-only")
        require(status.get("running") is False, "start requires a stopped test gateway")
        self.revision = self.cli("gateway", "start")["owner_revision"]
        require(self.cli("gateway", "status").get("healthy"), "gateway failed its health check")

    def restart(self):
        require(self.revision, "test gateway did not start")
        require(
            self.cli("gateway", "restart", "--graceful").get("restarted") is True,
            "restart did not hand off the listener",
        )
        require(self.cli("gateway", "status").get("healthy"), "restarted gateway failed its health check")

    def timer(self):
        from dot_bridge.compute_maintenance import alive, spawn

        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / ".dot_bridge/env").mkdir(parents=True)
            proc = spawn(home)
            require(proc is not None, "test timer was already running")
            try:
                end = time.monotonic() + 30
                while time.monotonic() < end and proc.poll() is None and not alive(home):
                    time.sleep(0.02)
                require(alive(home), "timer did not acquire its profile lock")
                require(proc.wait(timeout=60) == 0, "empty profile timer failed")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def scheduled(self):
        status = self.cli("gateway", "autostart", "status")
        created = status.get("registered") is False
        try:
            if created:
                self.cli("gateway", "autostart", "enable")
            self.run_task()
        finally:
            if created:
                self.cli("gateway", "autostart", "disable")

    def run_task(self):
        from dot_bridge import user_scheduler

        name = user_scheduler.user_id(self.profile)
        helper = user_scheduler.state_dir(name) / "check.py"
        spec = json.loads(helper.with_name("receipt.json").read_bytes())
        require(
            spec["name"] == name
            and Path(spec["home"]) == self.profile
            and Path(spec["launcher"]) == self.launcher
            and Path(spec["helper"]) == helper,
            "task receipt names another installation",
        )
        require(Path(spec["python"]).name.lower() == "pythonw.exe", "task action selects a console executable")
        require(user_scheduler.inspect(spec) == (True, False), "enable the gateway task for the test profile")
        query = (
            f"$t=Get-ScheduledTask -TaskPath '\\' -TaskName '{name}' -ErrorAction Stop; "
            "$i=$t | Get-ScheduledTaskInfo; "
            "@($i.LastRunTime.ToFileTimeUtc(),$i.LastTaskResult,[string]$t.State) | ConvertTo-Json -Compress"
        )

        def result():
            return json.loads(
                checked(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", query], **self.flags)
            )

        previous = result()[0]
        checked(["schtasks.exe", "/Run", "/TN", name], **self.flags)
        end = time.monotonic() + 90
        while time.monotonic() < end:
            start, code, state = result()
            if start != previous and state == "Ready":
                require(code == 0, "scheduled action failed")
                return
            time.sleep(0.5)
        raise ProbeFailure("scheduled action did not complete")

    def mcp(self):
        from dot_bridge import install_mcp

        config = tomllib.loads((self.profile / "config.toml").read_text(encoding="utf-8-sig"))
        entry = config["mcp_servers"][install_mcp.MCP_SERVER_NAME]
        command, args = install_mcp.public_command(entry)
        require(Path(command) == self.launcher, "MCP entry names another launcher")
        words, index = install_mcp._bridge_arguments(entry)
        require(
            words[:2] == ["--codex-home", str(self.profile)] and words[index] == "mcp",
            "MCP entry names another profile",
        )
        if entry["command"] != command:
            # An update may select another generation than the interpreter running this probe.
            python = Path(entry["command"])
            layout = python.parents[1] / "Lib/site-packages/dot_bridge/release_layout.py"
            require(
                python.parent.name.lower() == "scripts" and Path(entry["args"][1]) == layout,
                "MCP script and interpreter belong to different installations",
            )
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "window-check", "version": "1"},
            },
        }
        # Exercise the stored entry exactly as a GUI host would. No creation flags from the test.
        output = checked([entry["command"], *entry["args"]], input=json.dumps(request).encode() + b"\n")
        replies = [json.loads(line) for line in output.splitlines()]
        require(
            any(r.get("id") == 1 and r.get("result", {}).get("protocolVersion") for r in replies),
            "MCP initialization failed",
        )

    def update(self):
        require(
            self.cli("version").get("version") != self.tag.removeprefix("dot-bridge-v"),
            "stage a different release before the update case",
        )
        result = self.cli("update", "--to", self.tag, timeout=900)
        require(result.get("mode") == "apply" and result.get("tag") == self.tag, "update did not apply the target")
        require(result.get("previous_version") != self.tag, "stage a different release before the update case")
        require(
            self.cli("version").get("version") == self.tag.removeprefix("dot-bridge-v"), "public version did not change"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", required=True, type=Path)
    parser.add_argument("--disposable-profile", required=True, type=Path)
    parser.add_argument("--to", required=True)
    parser.add_argument("--observer", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("requires the interactive Windows test desktop")
    if not args.observer:
        python = Path(sys.executable).with_name("python.exe")
        # Keep ordinary python.exe for product children. The observer releases its console before any case.
        with subprocess.Popen(
            [python, "-I", __file__, *sys.argv[1:], "--observer"],
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        ) as child:
            for line in child.stdout:
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            return child.wait()
    ctypes.windll.kernel32.FreeConsole()
    try:
        require(not ctypes.windll.kernel32.GetConsoleCP(), "observer has an attached console")
        desktop = Windows()
    except (ProbeFailure, OSError):
        for label in CASES:
            print(label, "BAD could not initialize console-free window observation", flush=True)
        return 1
    cases = Cases(args.disposable_profile.resolve(), args.launcher.absolute(), args.to)
    results = {}
    try:
        for label, action in zip(
            CASES, (cases.update, cases.gateway, cases.restart, cases.timer, cases.scheduled, cases.mcp), strict=True
        ):
            results[label] = observe(action, desktop)
    finally:
        desktop.close()
        if cases.revision:
            from dot_bridge import gateway

            try:
                root = cases.profile / ".dot_bridge"
                with gateway.FileLock(str(root / "gateway.lock"), timeout=30):
                    if gateway._active(root):
                        record = gateway._read_record(root / "managed.json")
                        require(
                            gateway._owner_revision(record) == cases.revision
                            and Path(record["install_launcher"]) == cases.launcher,
                            "gateway ownership changed",
                        )
                        gateway._stop_managed(root, record)
            except Exception:
                results["gateway"] = "BAD test gateway cleanup failed"
    for label in CASES:
        print(label, results[label], flush=True)
    return int(any(result != "ok" for result in results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
