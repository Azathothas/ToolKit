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
QUIET = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


# The installed check is copied as a single Python file. Profile writers import these same functions.
def creation_mode(path, ordinary, *, directory=False):
    import os

    if (directory or os.name == "posix") and ".dot_bridge" in path.absolute().parts:
        return 0o700 if directory else 0o600
    return ordinary


def restrict_profile_directory(path, expected):
    """Apply a required private mode to a pinned profile directory. Refuse links in the entire path."""
    import os
    import stat

    parts = path.absolute().parts
    if ".dot_bridge" not in parts or ".." in parts or not stat.S_ISDIR(expected.st_mode):
        return False
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_PATH", os.O_RDONLY)
    fd = os.open(parts[0], flags)
    try:
        for component in parts[1:]:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        actual = os.fstat(fd)
        if not os.path.samestat(expected, actual):
            return False
        if stat.S_IMODE(actual.st_mode) != 0o700:
            try:
                os.chmod(".", 0o700, dir_fd=fd)
            except PermissionError:
                # On Linux an O_PATH descriptor pins even a directory created under umask 0777.
                if not hasattr(os, "O_PATH"):
                    raise
                os.chmod(f"/proc/self/fd/{fd}", 0o700)
        return True
    finally:
        os.close(fd)


def _windows_private_directory(path):
    """Create with a protected inheritable ACL even where mkdir ignores 0700."""
    import ctypes
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", wintypes.BOOL)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    descriptor = ctypes.c_void_p()
    # System, administrators and the owner, as for mkdir(0700) on newer Python.
    acl = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)"
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(acl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        if not kernel.CreateDirectoryW(str(path), ctypes.byref(attributes)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(descriptor)


def make_directory(path, mode=0o777, *, parents=False, exist_ok=False, dir_fd=None):
    """Path.mkdir with private intermediate directories inside a profile."""
    # Transfer writers already hold the parent open. Keep the mkdir relative to that handle.
    if dir_fd is not None:
        import os

        return os.mkdir(path.name, creation_mode(path, mode, directory=True), dir_fd=dir_fd)
    if exist_ok and path.is_dir():
        return
    wanted = creation_mode(path, None, directory=True)
    if wanted is None:
        return path.mkdir(mode=mode, parents=parents, exist_ok=exist_ok)
    import errno
    import os
    import stat

    try:
        if os.name == "nt":
            import sys

            if sys.version_info < (3, 11, 10) or (3, 12) <= sys.version_info < (3, 12, 4):
                return _windows_private_directory(path)
        path.mkdir(mode=wanted)
    except FileNotFoundError:
        if not parents:
            raise
        make_directory(path.parent, parents=True, exist_ok=True)
        return make_directory(path, mode, exist_ok=exist_ok)
    except FileExistsError:
        if exist_ok and path.is_dir():
            return
        raise
    # POSIX owner bits may need restoration.
    if os.name == "nt":
        return
    created = path.lstat()
    if stat.S_IMODE(created.st_mode) != wanted and not created.st_mode & 0o077:
        try:
            restrict_profile_directory(path, created)
        except OSError as exc:
            if exc.errno not in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EPERM, errno.EACCES):
                raise


def private_opener(path, flags):
    """Create owner-only data without changing existing inodes or the process umask."""
    import os

    return os.open(path, flags, 0o600)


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
    python = Path(sys.base_prefix) / ("pythonw.exe" if os.name == "nt" else "bin/python3")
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


def windows_gateway(spec):
    return (
        sys.platform == "win32"
        and "kind" not in spec
        and Path(spec["python"]).name.lower() in ("python.exe", "pythonw.exe")
    )


def gateway_receipt(spec, saved):
    """An earlier registration may have used another base Python or XDG configuration directory."""
    if not isinstance(saved, dict) or not isinstance(saved.get("python"), str):
        return False
    python = Path(saved["python"])
    return (
        python.is_absolute()
        and python.name.lower() in ("python.exe", "pythonw.exe")
        and isinstance(saved.get("unit_config"), str)
        and dict(saved, python=spec["python"], unit_config=spec["unit_config"]) == spec
    )


def windows_registration(spec):
    """Return presence, definition drift and the observed action from one scheduler query."""
    import xml.etree.ElementTree as ET

    task = read_task(spec["name"])
    if task is None:
        return False, False, None
    actual, enabled = task
    expected = ET.fromstring(win_xml(spec))
    path = "Actions/Exec/Command"
    namespace = {"": TASK_NS}
    command = actual.findtext(path, namespaces=namespace)
    if (
        windows_gateway(spec)
        and command
        and Path(command)
        in (Path(spec["python"]).with_name("python.exe"), Path(spec["python"]).with_name("pythonw.exe"))
    ):
        expected.find(path, namespaces=namespace).text = command
    drift = not enabled or _task_definition(actual, spec["name"]) != _task_definition(expected, spec["name"])
    return True, drift, command


def inspect(spec):
    name = spec["name"]
    if sys.platform == "win32":
        return windows_registration(spec)[:2]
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


def _task_definition(xml, name):
    """Compare the whole definition, allowing defaults Task Scheduler inserts or omits on export."""
    defaults = {
        "RegistrationInfo/URI": "\\" + name,
        "Principals/Principal/RunLevel": "LeastPrivilege",
        "Triggers/LogonTrigger/Enabled": "true",
        "Triggers/TimeTrigger/Enabled": "true",
        "Triggers/TimeTrigger/Repetition/StopAtDurationEnd": "false",
        "Settings/Enabled": "true",
        "Settings/AllowHardTerminate": "true",
        "Settings/AllowStartOnDemand": "true",
        "Settings/ExecutionTimeLimit": "PT72H",
        "Settings/Hidden": "false",
        "Settings/Priority": "7",
        "Settings/RunOnlyIfIdle": "false",
        "Settings/RunOnlyIfNetworkAvailable": "false",
        "Settings/WakeToRun": "false",
        "Settings/IdleSettings/Duration": "PT10M",
        "Settings/IdleSettings/WaitTimeout": "PT1H",
        "Settings/IdleSettings/StopOnIdleEnd": "true",
        "Settings/IdleSettings/RestartOnIdle": "false",
    }

    def tree(node, path):
        value = (node.text or "").strip()
        if path == "Triggers/LogonTrigger/UserId":
            value = value.casefold()
        children = []
        for child in node:
            tag = (
                child.tag.removeprefix("{" + TASK_NS + "}")
                if child.tag.startswith("{" + TASK_NS + "}")
                else child.tag + " (foreign namespace)"
            )
            child_path = (path + "/" if path else "") + tag
            item = tree(child, child_path)
            if item is not None:
                children.append(item)
        if (
            not node.attrib
            and not children
            and (defaults.get(path) == value or path == "Settings/IdleSettings" and not value)
        ):
            return None
        return node.tag, sorted(node.attrib.items()), value, sorted(children)

    return tree(xml, "")


def _register_xml(name, xml, existing):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "task.xml"
        path.write_text(xml, encoding="utf-16")
        run(["schtasks.exe", "/Create", "/TN", name, "/XML", str(path), *(["/F"] if existing else [])])


def shipped_check(content):
    return hashlib.sha256(content.replace(b"\r\n", b"\n")).hexdigest() in {
        "6a45aa43e2c78b93f31276e55febcf2664bed4075d6a3373d133b48b5fb1efdf",  # PinnedSha256 0.2.2
        "0ea1529433e237d5c242c614b594d4c434b814674fd6f708f267a52b504fa482",  # PinnedSha256 0.2.3 and 0.2.4
    }


def _check_source(kind):
    # A retained 0.2.4 installation answers gateway registration commands itself.
    # It accepts its own helper but cannot recognize a later digest list.
    if kind == GATEWAY:
        from .release_layout import install_root
        from .updater import installed_base_tag

        root = install_root()
        if installed_base_tag(root) == "dot-bridge-v0.2.4":
            pattern = "Lib/site-packages" if (root / "Lib/site-packages").is_dir() else "lib/python*/site-packages"
            for source in root.glob(f"{pattern}/dot_bridge/user_scheduler.py"):
                content = read(source)
                if shipped_check(content):
                    return content
    return Path(__file__).read_bytes()


def upgrade_gateway_task(home, launcher, *, preview=False):
    """Finish the gateway upgrade, including either interrupted Windows receipt state."""
    return upgrade_scheduled_check(home, launcher, GATEWAY, preview=preview)


def upgrade_scheduled_check(home, launcher, kind, *, preview=False):
    spec = settings(home, launcher, kind)
    helper = Path(spec["helper"])
    receipt = helper.with_name("receipt.json")
    if helper.is_symlink() or receipt.is_symlink() or helper.parent.is_symlink():
        return False
    try:
        saved = json.loads(read(receipt))
    except FileNotFoundError:
        return False
    if not windows_gateway(spec):
        if saved != spec or not helper.is_file():
            return False
        existing = read(helper)
        if not shipped_check(existing) or inspect(spec) != (True, False):
            return False
        source = _check_source(kind)
        if existing == source:
            return False
        if not preview:
            atomic(helper, source)
        return True

    import xml.etree.ElementTree as ET

    if not gateway_receipt(spec, saved):
        return False
    name = spec["name"]
    task = read_task(name)
    if not task or not task[1]:
        return False
    xml = win_xml(spec)
    expected = ET.fromstring(xml)
    actual = _task_definition(task[0], name)
    change_action = actual != _task_definition(expected, name)
    if change_action:
        path = "Actions/Exec/Command"
        ns = {"": TASK_NS}
        command = task[0].findtext(path, namespaces=ns)
        previous = Path(saved["python"])
        if not command or Path(command) not in (previous.with_name("python.exe"), previous.with_name("pythonw.exe")):
            return False
        expected.find(path, namespaces=ns).text = command
        if actual != _task_definition(expected, name):
            return False

    existing = read(helper) if helper.exists() else None
    source = _check_source(kind) if existing is None or shipped_check(existing) else existing
    refresh = existing != source
    if not preview:
        if change_action:
            _register_xml(name, xml, True)
            if windows_registration(spec) != (True, False, spec["python"]):
                raise OSError("The gateway task differs after registration.")
        if refresh:
            atomic(helper, source)
        if saved != spec:
            atomic(receipt, json.dumps(spec).encode())
    return change_action or refresh or saved != spec


def enable(spec, existing):
    name = spec["name"]
    if sys.platform == "win32":
        try:
            _register_xml(name, win_xml(spec), existing)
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
    if sys.platform == "win32":
        (root / "last-log.json").unlink(missing_ok=True)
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


def tell(home, kind, text, *, log_text=None):
    """pythonw has no output streams. So the log of the profile gets the line, too, in the form of rpc_log."""
    print(text, file=sys.stderr)
    windows = sys.platform == "win32"
    if (not windows and kind != LEASES) or not home.is_dir():
        return
    path = home / ".dot_bridge" / "logs" / "bridge.log"
    try:
        line = " ".join((log_text if windows and log_text else text).split())
        logger = "compute" if kind == LEASES else "gateway"
        if windows:
            history = state_dir(user_id(home, kind)) / "last-log.json"
            digest = hashlib.sha256(line.encode("utf-8")).hexdigest()
            now = time.time()
            try:
                previous = json.loads(read(history))
                if previous["digest"] == digest and 0 <= now - previous["time"] < 3600:
                    return
            except (FileNotFoundError, ValueError, KeyError, TypeError):
                pass
        make_directory(path.parent, parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", opener=private_opener) as stream:
            stream.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')},000 ERROR dot_bridge.{logger} {line}\n")
        if windows:
            atomic(history, json.dumps({"digest": digest, "time": now}).encode())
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
        # Bootstrap output can contain credentials. Only the installed CLI's JSON errors are redacted.
        reason = "no dot_bridge.exe" if isinstance(exc, FileNotFoundError) else type(exc).__name__
        tell(
            home,
            kind,
            f"{what} version probe failed: {exc}",
            log_text=f"{what} version probe failed: {reason}. Run dot_bridge version.",
        )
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
        tell(
            home,
            kind,
            f"{what} check failed: {exc}",
            log_text=f"{what} check failed: {type(exc).__name__}. Run dot_bridge {command} autostart check.",
        )
        return 1
    if sys.platform == "win32":
        if result.returncode:
            # The public CLI redacts its error message. Never copy raw stderr or the entire JSON record to disk.
            try:
                report = json.loads(result.stdout)
            except ValueError:
                report = None
            reason = (report.get("error") or report.get("reason")) if isinstance(report, dict) else None
            detail = f": {reason}" if isinstance(reason, str) else ""
            tell(
                home,
                kind,
                f"{what} check exited {result.returncode}{detail}. Run dot_bridge {command} autostart check.",
            )
        else:
            try:
                failures.with_name("last-log.json").unlink(missing_ok=True)
            except OSError:
                pass  # Logging must not change the check result.
    # pythonw has no output streams.
    print(result.stdout, end="", file=sys.stdout)
    print(result.stderr, end="", file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(check(*map(Path, sys.argv[1:])))
