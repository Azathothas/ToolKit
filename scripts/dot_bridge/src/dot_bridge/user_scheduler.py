# SPDX-License-Identifier: 0BSD
"""Per-user scheduler adapters and the standalone health check installed outside the uv environment.

Two services use them, each with its own entry for each profile: the managed gateway and the lease timer ("leases")."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TASK_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
GATEWAY, LEASES = "gateway", "leases"
# The check itself has no console on Windows. Its children would each open a window without this flag.
if __package__:
    from .windows_console import BACKGROUND as QUIET
else:  # Task Scheduler runs check.py outside the installation.
    QUIET = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def read(path):
    """The scheduler runs a copy of this file alone, so nothing here comes from the package."""
    for left in range(20, -1, -1):
        try:
            return Path(path).read_bytes()
        except PermissionError:  # Windows, while another process replaces the file
            if not left:
                raise
            time.sleep(0.05)


def run(argv, *, check=True):
    result = subprocess.run(argv, capture_output=True, text=True, errors="replace", **QUIET)
    if check and result.returncode:
        raise OSError(result.stderr.strip() or f"{argv[0]} exited {result.returncode}")
    return result


def user_id(home, kind=GATEWAY):
    prefix = "dot-bridge-" if kind == GATEWAY else f"dot-bridge-{kind}-"
    return prefix + hashlib.sha256(os.fsencode(os.path.normcase(str(home)))).hexdigest()[:24]


def state_dir(name):
    return (Path.home() / ".local/state") / "dot_bridge/autostart" / name


def settings(home, launcher, kind=GATEWAY):
    name = user_id(home, kind)
    path = state_dir(name)
    python = Path(sys.base_prefix) / ("python.exe" if os.name == "nt" else "bin/python3")
    if os.name == "nt":
        python = python.with_name("pythonw.exe")  # python.exe opens a window at every check
    from .registry import process as bridge_env

    return {
        **({} if kind == GATEWAY else {"kind": kind}),
        "unit_config": bridge_env.get("XDG_CONFIG_HOME") or str(Path.home() / ".config"),
        "name": name,
        "home": str(home),
        "launcher": str(launcher),
        "python": str(python.absolute()),
        "helper": str(path / "check.py"),
    }


def arguments(spec):
    return [spec["python"], "-IB", spec["helper"], spec["home"], spec["launcher"], *filter(None, [spec.get("kind")])]


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
        except BaseException:
            out.close()
            tmp.unlink()
            raise
    try:
        # Windows refuses the rename while a scanner or reader holds either file.
        for delay in (0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 3.2, None):
            try:
                tmp.replace(path)
                break
            except OSError as exc:
                if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                    raise
                time.sleep(delay)
    finally:
        tmp.unlink(missing_ok=True)


def units(spec):
    name = spec["name"]
    command = arguments(spec)
    if sys.platform == "darwin":
        import plistlib

        plist = {"Label": name, "ProgramArguments": command, "RunAtLoad": True, "StartInterval": 300}
        return {Path.home() / f"Library/LaunchAgents/{name}.plist": plistlib.dumps(plist)}
    root = Path(spec["unit_config"]) / "systemd/user"

    def quote(value):
        if any(ord(c) < 32 for c in value):
            raise ValueError("Invalid control character in user unit path.")
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'

    line = " ".join(quote(a) for a in command)
    what = {LEASES: "lease timer"}.get(spec.get("kind"), GATEWAY)
    # What the check starts has to outlive it. By default systemd ends every process of a finished unit.
    service = f"[Service]\nType=oneshot\nKillMode=process\nExecStart={line}\n"
    return {
        root / (name + ".service"): f"[Unit]\nDescription=dot_bridge {what} check\n{service}".encode(),
        root / (name + ".timer"): (
            f"[Unit]\nDescription=dot_bridge {what} schedule\n[Timer]\nOnStartupSec=5s\n"
            "OnUnitActiveSec=5min\n[Install]\nWantedBy=timers.target\n"
        ).encode(),
    }


def win_xml(spec):
    import csv
    import io
    from xml.sax.saxutils import escape

    account, sid = next(csv.reader(io.StringIO(run(["whoami", "/user", "/fo", "csv", "/nh"]).stdout)))
    exe, *args = arguments(spec)
    return f"""<Task version="1.2" xmlns="{TASK_NS}">
<RegistrationInfo><Description>{spec["name"]}</Description></RegistrationInfo>
<Triggers><LogonTrigger><Enabled>true</Enabled><UserId>{escape(account)}</UserId></LogonTrigger>
<TimeTrigger><Repetition><Interval>PT5M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
<StartBoundary>2020-01-01T00:00:00</StartBoundary><Enabled>true</Enabled></TimeTrigger></Triggers>
<Principals><Principal id="User"><UserId>{sid}</UserId><LogonType>InteractiveToken</LogonType>
<RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
<Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
<StartWhenAvailable>true</StartWhenAvailable><Enabled>true</Enabled></Settings>
<Actions Context="User"><Exec><Command>{escape(exe)}</Command>
<Arguments>{escape(subprocess.list2cmdline(args))}</Arguments></Exec></Actions></Task>"""


def last_task_result(home):
    if sys.platform != "win32":
        return None
    name = user_id(home.resolve(), LEASES)
    script = f"(Get-ScheduledTaskInfo -TaskPath '\\' -TaskName '{name}' -ErrorAction Stop).LastTaskResult"
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=5,
        **QUIET,
    )
    if result.returncode:
        raise OSError("Could not read the scheduled task result.")
    return int(result.stdout.strip())


def read_task(name):
    import xml.etree.ElementTree as ET

    # A missing task is distinct from a scheduler or access failure.
    script = (
        "$ErrorActionPreference='Stop'; $s=New-Object -ComObject Schedule.Service; $s.Connect(); "
        "try { $task=$s.GetFolder('\\').GetTask('"
        + name
        + "'); $task.Xml; if (-not $task.Enabled) { exit 4 } } catch { "
        "if ($_.Exception.GetBaseException().HResult -eq -2147024894) { exit 3 }; throw }"
    )
    result = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], check=False)
    if result.returncode == 3:
        return None
    if result.returncode not in (0, 4):
        raise OSError(result.stderr.strip())
    return ET.fromstring(result.stdout), result.returncode == 0


def task_xml(name):
    task = read_task(name)
    return task[0] if task else None


def fields(xml):
    def get(path):
        return xml.findtext(path, namespaces={"": TASK_NS})

    return [
        get(k)
        for k in (
            "RegistrationInfo/Description",
            "Actions/Exec/Command",
            "Actions/Exec/Arguments",
            "Triggers/LogonTrigger/UserId",
            "Triggers/TimeTrigger/Repetition/Interval",
            "Principals/Principal/RunLevel",
            "Principals/Principal/LogonType",
            "Triggers/LogonTrigger/Enabled",
            "Triggers/TimeTrigger/Enabled",
            "Settings/Enabled",
            "Principals/Principal/UserId",
            "Triggers/TimeTrigger/StartBoundary",
        )
    ]


def inspect(spec):
    name = spec["name"]
    if sys.platform == "win32":
        task = read_task(name)
        if task is None:
            return False, False
        actual, enabled = task
        import xml.etree.ElementTree as ET

        expected = fields(ET.fromstring(win_xml(spec)))
        observed = fields(actual)
        if observed[3]:
            observed[3] = observed[3].casefold()
        expected[3] = expected[3].casefold()
        # The scheduler omits enabled=true and LeastPrivilege when exporting defaults.
        for i, default in ((5, "LeastPrivilege"), (7, "true"), (8, "true"), (9, "true")):
            observed[i] = observed[i] or default
        return True, (
            not enabled
            or observed != expected
            or len(actual.findall("{" + TASK_NS + "}Actions/*")) != 1
            or len(actual.findall("{" + TASK_NS + "}Triggers/*")) != 2
        )
    files = units(spec)
    present = any(path.exists() for path in files)
    if sys.platform == "darwin":
        live = run(["launchctl", "print", f"gui/{os.getuid()}/{name}"], check=False).returncode == 0
    else:
        timer = name + ".timer"
        live = run(["systemctl", "--user", "is-enabled", timer], check=False).returncode == 0
        live = live and run(["systemctl", "--user", "is-active", timer], check=False).returncode == 0
    return present or live, not live or any(
        not path.is_file() or path.read_bytes() != data for path, data in files.items()
    )


def upgrade_gateway_task(home, launcher, *, preview=False):
    """Change only the action of a verified 0.2.2 task. A retry can finish an interrupted receipt write."""
    spec = settings(home, launcher)
    helper = Path(spec["helper"])
    receipt = helper.with_name("receipt.json")
    if helper.is_symlink() or receipt.is_symlink() or helper.parent.is_symlink():
        return False
    try:
        old = json.loads(read(receipt))
    except FileNotFoundError:
        return False
    if not isinstance(old, dict) or not isinstance(old.get("python"), str):
        return False
    prior_python = Path(old["python"])
    if not prior_python.is_absolute() or prior_python.name.lower() != "python.exe":
        return False
    if "kind" in old or any(old.get(key) != spec[key] for key in ("name", "home", "launcher", "helper")):
        return False
    spec = dict(old, python=spec["python"])
    if inspect(spec) != (True, False):
        if inspect(old) != (True, False):
            return False  # Foreign, edited, removed or disabled.
        if preview:
            return True
        run(["schtasks.exe", "/Change", "/TN", spec["name"], "/TR", subprocess.list2cmdline(arguments(spec))])
        if inspect(spec) != (True, False):
            raise OSError("The scheduled gateway action differs after registration. Check the task in Task Scheduler.")
    if not preview:
        # The 0.2.2 check already hides its children. Preserve a locally edited check during an unattended update.
        shipped = "6a45aa43e2c78b93f31276e55febcf2664bed4075d6a3373d133b48b5fb1efdf"
        if not helper.exists() or hashlib.sha256(read(helper).replace(b"\r\n", b"\n")).hexdigest() == shipped:
            atomic(helper, Path(__file__).read_bytes())
        atomic(receipt, json.dumps(spec).encode())
    return True


def enable(spec, existing):
    name = spec["name"]
    if sys.platform == "win32":
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "task.xml"
            path.write_text(win_xml(spec), encoding="utf-16")
            command = ["schtasks.exe", "/Create", "/TN", name, "/XML", str(path), *(["/F"] if existing else [])]
            try:
                run(command)
                if existing and (task := read_task(name)) and not task[1]:
                    run(["schtasks.exe", "/Change", "/TN", name, "/ENABLE"])
                else:
                    return
            except OSError as exc:
                if existing and (task := read_task(name)) and not task[1]:
                    raise OSError(
                        f"The task {name} is still disabled ({exc}). Check its permissions in Task Scheduler."
                    ) from exc
                raise
            if (task := read_task(name)) and not task[1]:
                raise OSError(f"The task {name} is still disabled. Check its settings in Task Scheduler.")
        return
    files = units(spec)
    for path, data in files.items():
        atomic(path, data)
    if sys.platform == "darwin":
        domain = f"gui/{os.getuid()}"
        if existing:
            run(["launchctl", "bootout", f"{domain}/{name}"], check=False)
        run(["launchctl", "bootstrap", domain, str(next(iter(files)))])
    else:
        run(["systemctl", "--user", "daemon-reload"])
        run(["systemctl", "--user", "enable", "--now", name + ".timer"])


def disable(spec):
    name = spec["name"]
    if sys.platform == "win32":
        if task_xml(name) is not None:
            run(["schtasks.exe", "/Delete", "/TN", name, "/F"])
    else:
        files = units(spec)
        if sys.platform != "darwin" and any(path.exists() for path in files):
            run(["systemctl", "--user", "disable", "--now", name + ".timer"])
        for path in files:
            path.unlink(missing_ok=True)
        if sys.platform != "darwin":
            run(["systemctl", "--user", "daemon-reload"])
    root = state_dir(name)
    for filename in ("check.py", "receipt.json", "failures.json"):
        (root / filename).unlink(missing_ok=True)
    if root.exists():
        root.rmdir()
    if root.parent.is_dir() and not any(root.parent.iterdir()):
        try:
            root.parent.rmdir()
        except OSError:
            pass  # Another profile may have registered concurrently.
    if sys.platform == "darwin" and inspect(spec)[0]:
        run(["launchctl", "bootout", f"gui/{os.getuid()}/{name}"])


def missing_interpreter(launcher):
    import zipfile

    try:
        with zipfile.ZipFile(launcher) as archive:
            line = archive.read("__main__.py").splitlines()[0]
        if line.startswith(b"#!"):
            interpreter = Path(os.fsdecode(line[2:]).strip('"'))
            if interpreter.is_absolute():
                try:
                    interpreter.stat()
                except FileNotFoundError:
                    return True
    except (OSError, KeyError, IndexError, zipfile.BadZipFile):
        pass
    return False


def tell(home, kind, text):
    """pythonw has no output streams. So the log of the profile gets the line, too, in the form of rpc_log."""
    print(text, file=sys.stderr)
    if kind != LEASES or not home.is_dir():
        return
    path = home / ".dot_bridge" / "logs" / "bridge.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(
                f"{time.strftime('%Y-%m-%d %H:%M:%S')},000 ERROR dot_bridge.compute {' '.join(text.split())}\n"
            )
    except OSError:
        pass


def check(home, launcher, kind=GATEWAY):
    kind = str(kind)
    name = user_id(home, kind)
    try:
        spec = json.loads(read(state_dir(name) / "receipt.json"))
    except FileNotFoundError:
        if kind != LEASES:
            return 0  # A queued invocation can outlive successful removal.
        spec = {}  # The leases of this home can still need their timer. The installed command looks.
    known = not spec or kind == LEASES or spec["launcher"] == str(launcher)
    if not known or spec and (spec["home"] != str(home) or spec["name"] != name):
        raise ValueError("Registration identity changed.")
    what = {LEASES: "Lease timer"}.get(kind, "Gateway")
    command = {LEASES: "compute"}.get(kind, "gateway")
    failures = state_dir(name) / "failures.json"
    permanent = False
    try:
        version = subprocess.run([launcher, "version", "--json"], capture_output=True, text=True, timeout=30, **QUIET)
        if version.returncode:
            detail = version.stderr.strip() or version.stdout.strip() or f"version exited {version.returncode}"
            lower = detail.lower()
            transient = any(
                word in lower
                for word in ("sharing violation", "being used", "access is denied", "winerror 32", "busy", "timed out")
            )
            permanent = not transient and (
                "modulenotfounderror" in lower
                or "no module named" in lower
                or ("failed to canonicalize" in lower and missing_interpreter(launcher))
                or "wrong install root" in lower
            )
            raise ValueError(detail)
        if not json.loads(version.stdout)["version"]:
            raise ValueError("Empty launcher version")
        if kind == LEASES and not home.is_dir():
            # Nobody looks after the leases of a deleted profile. Nothing else would remove this entry.
            permanent = True
            raise ValueError(f"Missing profile {home}")
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as exc:
        permanent = permanent or isinstance(exc, FileNotFoundError)
        tell(home, kind, f"{what} version probe failed: {exc}")
        if permanent:
            now = time.time()
            try:
                previous = json.loads(read(failures))
                count, first = int(previous["count"]), float(previous["first"])
                if not (count >= 1 and 0 < first <= now):
                    raise ValueError("invalid probe history")
            except (FileNotFoundError, ValueError, KeyError, TypeError):
                count, first = 0, now
            atomic(failures, json.dumps({"count": count + 1, "first": first}).encode())
            # This copy outlives the release that wrote it, so it cannot name a version.
            print(
                "reinstall dot_bridge: uv tool install --force --python 3.13 "
                '"git+https://github.com/Azathothas/ToolKit@TAG#subdirectory=scripts/dot_bridge"\n'
                "TAG is the newest dot-bridge-v tag on https://github.com/Azathothas/ToolKit/releases?q=dot-bridge",
                file=sys.stderr,
            )
            if spec and count + 1 >= 3 and now - first >= 1800:
                disable(spec)
        else:
            failures.unlink(missing_ok=True)
        return 1
    failures.unlink(missing_ok=True)
    if not home.is_dir():
        print(f"Missing gateway profile {home}", file=sys.stderr)
        return 1
    try:
        result = subprocess.run(
            [launcher, "--codex-home", home, command, "autostart", "check", "--json"],
            capture_output=True,
            text=True,
            timeout=60,
            **QUIET,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        tell(home, kind, f"{what} check failed: {exc}")
        return 1
    # pythonw has no output streams.
    print(result.stdout, end="", file=sys.stdout)
    print(result.stderr, end="", file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(check(*map(Path, sys.argv[1:])))
