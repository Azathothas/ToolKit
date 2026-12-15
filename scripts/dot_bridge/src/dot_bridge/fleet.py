# SPDX-License-Identifier: 0BSD
"""Named local Codex sessions. Only the supervisor owns or signals a process tree."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from pathlib import Path

from filelock import FileLock, Timeout

from .activity import preview
from .analytics import _ensure_private_dir
from .errors import ValidationError
from .exec_wrapper import _Win32JobGuard
from .runtime_env import codex_child_env, find_codex_binary
from .sessions import _atomic_write_json
from .watch_codex import render

NOTE = "your previous turn was interrupted by infrastructure; re-check the state of your files and continue"
ACTIVE = {"starting", "running", "backoff"}
IDLE_SECONDS = 900
COMMAND_SECONDS = 1800
RETRIES = 3


def add_parser(parser, parent):
    sub = parser.add_subparsers(dest="fleet_action", required=True)
    for action, help_text in (
        ("run", "Start a named local Codex session on Dot credits."),
        ("send", "Resume a session with a new message. A stalled attempt stops first."),
        ("list", "Show status, activity, report paths and Dot availability."),
        ("watch", "Follow activity and progress checkpoints until the selected sessions finish."),
        ("stop", "Stop the session and all child processes."),
    ):
        p = sub.add_parser(action, help=help_text, parents=[parent])
        if action == "watch":
            p.add_argument("names", nargs="*", metavar="NAME")
            p.add_argument("--once", action="store_true", help="Show a snapshot and exit.")
        elif action != "list":
            p.add_argument("name", metavar="NAME")
        if action in ("run", "send"):
            p.add_argument(
                "--brief" if action == "run" else "--message",
                type=Path,
                required=True,
                metavar="FILE",
                dest="fleet_file",
                help="UTF-8 instructions.",
            )
            p.add_argument("--account", help="Provider profile or absolute Codex home. Keep the session home.")
            p.add_argument("--effort", choices=("xhigh", "max"), help="Default xhigh, inherited on send.")
            p.add_argument("--model", help="Default gpt-6.3-astra, inherited on send.")
        if action == "run":
            p.add_argument(
                "--out", type=Path, help="Checkpoint and report directory. Defaults to the working directory."
            )
            p.add_argument("--idle-seconds", type=int, default=IDLE_SECONDS, help="Maximum time without a JSON event.")
            p.add_argument("--command-seconds", type=int, default=COMMAND_SECONDS, help="Maximum time per command.")
            p.add_argument("--retries", type=int, default=RETRIES, help="Automatic resumes per submission (0 to 10).")


def provider(home):
    """Keep Codex's provider identity stable even if the selected account changes."""
    try:
        config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))
        entry = config["model_providers"]["dot_bridge"]
        base = entry["base_url"].rstrip("/")
        auth = entry["auth"]
        if (
            not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]+/v1", base)
            or not isinstance(auth["command"], str)
            or not auth["command"].strip()
            or entry.get("requires_openai_auth")
            or entry.get("env_key")
            or entry.get("experimental_bearer_token")
        ):
            raise ValueError
        settings = {
            "name": "Dot Bridge",
            "base_url": base,
            "wire_api": "responses",
            "model_catalog_url": base + "/codex/models",
            "usage_url": base + "/codex/usage",
            "requires_openai_auth": False,
        }
        for key in ("command", "args", "cwd", "timeout_ms", "refresh_interval_ms"):
            if key in auth:
                settings["auth." + key] = auth[key]
        settings.setdefault("auth.args", [])
        settings.setdefault("auth.cwd", str(home))
        return {"model_provider": "dot_bridge", **{"model_providers.dot_bridge." + k: v for k, v in settings.items()}}
    except (AttributeError, KeyError, ValueError, TypeError, OSError):
        raise ValidationError("Select a loopback dot_bridge provider with a profile auth command.") from None


def command(row):
    values = provider(Path(row["account"]))
    values.update(model_reasoning_effort=row["effort"], approval_policy="never")
    thread = row.get("thread")
    argv = [row["binary"], "exec"]
    if thread:
        argv.append("resume")
    argv.extend(["--json", "-m", row["model"], "-o", row["report"]])
    for key, value in values.items():
        argv.extend(["-c", key + "=" + json.dumps(value, ensure_ascii=False)])
    if thread:
        argv.append(thread)
    argv.extend(["--", "-"])
    return argv


def _input(row, prompt):
    footer = (
        "\n\nAppend short progress lines after each milestone to "
        + row["checkpoint"]
        + " so a replacement can continue. Include the next step. Omit credentials and identifiers."
    )
    return (prompt + footer).encode("utf-8")


def stall(row, now):
    if row["status"] == "running":
        if any(now - start >= row["command_seconds"] for start in row["commands"].values()):
            return "command limit"
        if now - row["last_event"] >= row["idle_seconds"]:
            return "no events"
    return None


def record(row, message):
    row["sequence"] += 1
    row["last_activity"] = message
    row["events"] = [*row["events"][-63:], [row["sequence"], message]]


def event(row, data, now):
    kind = data.get("type")
    if not isinstance(kind, str):
        return
    row["last_event"] = now
    if kind == "thread.started":
        thread = data.get("thread_id")
        if (
            not isinstance(thread, str)
            or not re.fullmatch(r"[A-Za-z0-9][\w.-]{0,199}", thread)
            or (row.get("thread") and row["thread"] != thread)
        ):
            raise ValueError("Invalid session")
        row["thread"] = thread
    if row.get("terminal") in ("completed", "failed"):
        return
    if kind in ("turn.started", "turn.completed", "turn.failed") or (
        kind in ("item.started", "item.completed") and isinstance(data.get("item"), dict)
    ):
        row["admission"] = row["attempt_admission"] = "accepted"
    if kind == "turn.completed":
        row["terminal"] = "completed"
    elif kind == "turn.failed":
        row["terminal"] = "failed"
    elif kind in ("error", "stream.error", "transport.error"):
        row["terminal"] = "error"
    item = data.get("item")
    if isinstance(item, dict) and item.get("type") == "command_execution":
        key = str(item.get("id", ""))
        if kind == "item.started":
            row["commands"].setdefault(key, now)
        if kind == "item.completed":
            row["commands"].pop(key, None)
    if kind in ("turn.failed", "error", "stream.error", "transport.error"):
        record(row, "turn failed" if kind == "turn.failed" else "stream error")
    elif message := render(data):
        record(row, preview(message, 240))


def _start(argv, cwd, home, guard, source):
    env = codex_child_env()
    env["CODEX_HOME"] = str(home)
    # Assign the Windows job before any code can launch grandchildren.
    proc = subprocess.Popen(
        argv,
        env=env,
        cwd=cwd,
        stdin=source,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt",
        creationflags=(0x00000004 | subprocess.CREATE_NO_WINDOW) if os.name == "nt" else 0,
    )
    if os.name == "nt":
        try:
            handle = ctypes.c_void_p(int(proc._handle))
            if not guard._handle or not guard._k32.AssignProcessToJobObject(ctypes.c_void_p(guard._handle), handle):
                raise OSError("Cannot supervise process tree")
            if ctypes.WinDLL("ntdll").NtResumeProcess(handle) != 0:
                raise OSError("Cannot start supervised process")
        except BaseException:
            proc.kill()
            proc.wait()
            raise
    return proc


def _reap_orphans():
    # Called only inside a dedicated Linux subreaper. A detached grandchild may
    # have created a new session. Once its parent exits it belongs to us.
    children = Path(f"/proc/self/task/{os.getpid()}/children")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return
        for child in children.read_text().split():
            try:
                os.kill(int(child), signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.02)
    raise OSError("Fleet descendants did not exit")


def _stop_tree(proc, guard):
    # The process group/job outlives an exited leader, including inherited pipes.
    if os.name == "nt":
        guard.close()
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait(timeout=10)


def _read_events(stream, inbox, closed):
    def put(data):
        while not closed.is_set():
            try:
                inbox.put(data, timeout=0.2)
                return
            except queue.Full:
                pass

    try:
        with stream:
            while not closed.is_set() and (line := stream.readline(4 * 1024 * 1024)):
                if not line.endswith(b"\n"):
                    while line and not line.endswith(b"\n"):
                        line = stream.readline(65536)
                    continue
                try:
                    data = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(data, dict):
                    put(data)
    finally:
        put(None)


def attempt(folder, row, prompt):
    guard = _Win32JobGuard()
    closed = threading.Event()
    proc = None
    try:
        # A seekable stdin cannot block the supervisor on a full pipe.
        with tempfile.TemporaryFile(dir=folder) as source:
            source.write(_input(row, prompt))
            source.seek(0)
            argv = command(row)
            # A crash across launch cannot prove non-delivery.
            # A continuation launch cannot undo acceptance of the original brief.
            row.update(attempt_admission="uncertain", terminal=None)
            if row["admission"] != "accepted":
                row["admission"] = "uncertain"
            _atomic_write_json(folder / "state.json", row)
            try:
                proc = _start(argv, row["cwd"], folder.parents[2], guard, source)
            except OSError:
                row["attempt_admission"] = "unsent"
                if row["admission"] != "accepted":
                    row["admission"] = "unsent"
                return "launch failed"
        inbox = queue.Queue(maxsize=32)
        reader = threading.Thread(target=_read_events, args=(proc.stdout, inbox, closed), daemon=True)
        reader.start()
        row.update(status="running", last_event=time.time(), commands={}, terminal=None)
        record(row, "resuming" if row.get("thread") else "starting")
        state = folder / "state.json"
        _atomic_write_json(state, row)
        exited = None
        eof = False
        while True:
            if (folder / "stop").exists():
                return "stopped"
            if reason := stall(row, time.time()):
                row["last_stall"] = reason
                record(row, "stalled: " + reason)
                return "stalled"
            code = proc.poll()
            if code is not None:
                exited = exited or time.monotonic()
                if eof or (inbox.empty() and time.monotonic() - exited > 1):
                    return "nonzero exit" if code else "stream error"
            try:
                item = inbox.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                eof = True
                continue
            event(row, item, time.time())
            _atomic_write_json(state, row)
    finally:
        closed.set()
        if proc is not None:
            _stop_tree(proc, guard)
        else:
            guard.close()


def supervise(folder, *, detached=False):
    reap = detached and sys.platform == "linux" and ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0
    state = folder / "state.json"
    with FileLock(folder / "owner.lock", timeout=0):
        row = load(folder)
        if row["status"] != "starting":
            return
        prompt = row["prompt"]
        row.update(admission="unsent", terminal=None)
        row.pop("teardown_error", None)
        outcome = "failed"
        try:
            for retry in range(row["retries"] + 1):
                if (folder / "stop").exists():
                    outcome = "stopped"
                    break
                row["attempt"] = retry + 1
                try:
                    outcome = attempt(folder, row, prompt)
                finally:
                    if reap:
                        _reap_orphans()
                if row["terminal"] in ("completed", "failed"):
                    if outcome != "stream error":
                        row["teardown_error"] = outcome
                    outcome = row["terminal"]
                    break
                if outcome == "stopped":
                    break
                admission = row.get("attempt_admission", row["admission"])
                if admission == "uncertain":
                    outcome = "check_delivery"
                    break
                if retry == row["retries"]:
                    break
                if admission == "accepted":
                    if not row.get("thread") or outcome not in ("nonzero exit", "stream error", "stalled"):
                        break
                    prompt = NOTE
                elif outcome != "launch failed":
                    break
                row.update(status="backoff")
                record(row, f"{outcome}, retry {retry + 1}")
                _atomic_write_json(state, row)
                deadline = time.monotonic() + min(60, 2 ** (retry + 1))
                while time.monotonic() < deadline and not (folder / "stop").exists():
                    time.sleep(0.1)
        except Exception:
            if row["terminal"] in ("completed", "failed"):
                outcome = row["terminal"]
                row["teardown_error"] = "supervisor error"
            else:
                outcome = "check_delivery" if row.get("attempt_admission") == "uncertain" else "failed"
        finally:
            if outcome in ("completed", "failed") and row["terminal"] == outcome:
                row.pop("prompt", None)
            row["status"] = outcome
            record(row, outcome)
            _atomic_write_json(state, row)


def load(folder):
    try:
        row = json.loads((folder / "state.json").read_text(encoding="utf8"))
        if not isinstance(row, dict) or row.get("name") != folder.name:
            raise ValueError
        return row
    except (ValueError, OSError):
        raise ValidationError("Missing or invalid fleet record. Check fleet list.") from None


def busy(folder):
    try:
        with FileLock(folder / "owner.lock", timeout=0):
            return False
    except Timeout:
        return True


def view(folder, row):
    result = {
        key: row[key]
        for key in ("name", "status", "last_activity", "report", "attempt", "last_stall", "admission", "teardown_error")
        if key in row
    }
    if row["status"] in ACTIVE:
        if not busy(folder) and (row["status"] != "starting" or time.time() - row["last_event"] > 15):
            result["status"] = (
                row.get("terminal")
                if row.get("terminal") in ("completed", "failed")
                else (
                    "check_delivery"
                    if row.get("attempt_admission", row.get("admission")) == "uncertain"
                    else "supervisor exited"
                )
            )
        elif reason := stall(row, time.time()):
            result.update(status="stalled", last_stall=reason)
    if row.get("last_event"):
        result["idle_s"] = max(0, int(time.time() - row["last_event"]))
    return result


def checkpoints(row):
    path = Path(row["checkpoint"])
    if not path.is_file() or path.is_symlink():
        return []
    with path.open("rb") as f:
        f.seek(max(0, os.fstat(f.fileno()).st_size - 8192))
        clipped = f.tell() > 0
        lines = f.read(8192).decode("utf8", "replace").splitlines()
        if clipped:
            lines = lines[1:]
    return [preview(line, 200) for line in lines[-16:] if line.strip()]


def watch(folders, args):
    seen = {}
    while True:
        active = False
        for folder in folders:
            row = load(folder)
            summary = view(folder, row)
            status = summary["status"]
            active |= status in ACTIVE or busy(folder)
            previous, seq, lines = seen.get(folder, (None, 0, []))
            updates = [text for index, text in row["events"] if index > seq]
            if previous != status:
                updates.append(status)
            current = checkpoints(row)
            if lines != current:
                overlap = next((i for i in range(min(len(lines), len(current)), 0, -1) if lines[-i:] == current[:i]), 0)
                updates.extend("checkpoint " + line for line in current[overlap:])
            seen[folder] = (status, row["sequence"], current)
            for line in updates:
                print(
                    json.dumps(dict(name=row["name"], activity=line)) if args.as_json else f"[{row['name']}] {line}",
                    flush=True,
                )
        if args.once or not active:
            return
        time.sleep(0.4)


def stop(folder):
    (folder / "stop").touch()
    with FileLock(folder / "owner.lock", timeout=15):
        row = load(folder)
        if row["status"] in ACTIVE:
            row["status"] = "stopped"
            _atomic_write_json(folder / "state.json", row)
        return row


def account_home(args):
    from .profiles import resolve_profile

    if Path(args.account).is_absolute():
        return Path(args.account).resolve()
    return resolve_profile(profile=args.account, config_path=args.cg_config).codex_home


def launch(folder, row):
    state = folder / "state.json"
    (folder / "stop").unlink(missing_ok=True)
    row.pop("teardown_error", None)
    row.update(
        status="starting",
        admission="unsent",
        attempt_admission="unsent",
        terminal=None,
        attempt=1,
        last_activity="starting",
        last_event=time.time(),
    )
    _atomic_write_json(state, row)
    # Use the same installed package (or checkout) regardless of the caller's cwd.
    bootstrap = (
        "import sys;sys.path.insert(0,sys.argv[1]);from dot_bridge.fleet import supervise,Path;"
        "supervise(Path(sys.argv[2]),detached=True)"
    )
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", bootstrap, str(Path(__file__).resolve().parents[1]), str(folder)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        end = time.monotonic() + 15
        while time.monotonic() < end:
            latest = load(folder)
            if latest["status"] != "starting":
                if proc.poll() is None:
                    threading.Thread(target=proc.wait, daemon=True).start()
                return latest
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        stop(folder)
    except OSError:
        row["status"] = "failed"
        _atomic_write_json(state, row)
    raise ValidationError("Fleet supervisor did not start. Check the CLI and profile.")


def directory(root, name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name) or re.fullmatch(
        r"(?i:con|prn|aux|nul|com[0-9]|lpt[0-9])", name
    ):
        raise ValidationError("Use a short fleet name with letters, digits, underscores or hyphens.")
    folder = root / name
    if folder.resolve() != folder:
        raise ValidationError("Invalid fleet directory.")
    return folder


def submit(folder, args, home):
    action = args.fleet_action
    with FileLock(folder / "action.lock", timeout=20):
        if action == "stop":
            return stop(folder)
        prompt = args.fleet_file.read_text(encoding="utf-8-sig").strip()
        if not prompt or "\0" in prompt:
            raise ValidationError("Provide a nonempty text brief or message.")
        # Retries of the same file revision must not start a second turn.
        intent = [
            action,
            str(args.fleet_file.resolve()),
            args.fleet_file.stat().st_mtime_ns,
            prompt,
            args.account,
            args.effort,
            args.model,
        ]
        digest = hashlib.sha256(json.dumps(intent).encode()).hexdigest()
        if (folder / "state.json").exists():
            previous = load(folder)
            if previous.get("submission") == digest and (
                busy(folder) or previous.get("admission") != "unsent" or previous["status"] == "completed"
            ):
                return previous
        if action == "run":
            if (folder / "state.json").exists():
                previous = load(folder)
                if previous.get("thread") or busy(folder):
                    raise ValidationError("Name in use. Use fleet send to resume.")
            if min(args.idle_seconds, args.command_seconds) < 1 or not 0 <= args.retries <= 10:
                raise ValidationError("Use positive watchdog limits and 0 to 10 retries.")
            out = (args.out or Path.cwd()).resolve()
            out.mkdir(parents=True, exist_ok=True)
            row = dict(
                name=folder.name,
                account=str(home),
                cwd=str(Path.cwd()),
                events=[],
                sequence=0,
                report=str(out / f"last-{folder.name}.md"),
                checkpoint=str(out / f"progress-{folder.name}.md"),
                effort="xhigh",
                model="gpt-6.3-astra",
                idle_seconds=args.idle_seconds,
                command_seconds=args.command_seconds,
                retries=args.retries,
            )
            if Path(row["report"]).exists():
                raise ValidationError("Report exists. Choose another output directory or name.")
        else:
            row = load(folder)
            if not row.get("thread"):
                raise ValidationError("No session was recorded. Check fleet list.")
        for key in ("report", "checkpoint"):
            if Path(row[key]).is_symlink():
                raise ValidationError("Fleet output cannot be a link.")
        account = account_home(args) if args.account else Path(row["account"])
        provider(account)
        binary = find_codex_binary(reject_batch_shims=True)
        if not binary:
            raise ValidationError("Codex CLI is unavailable. Run dot_bridge doctor.")
        if busy(folder):
            if not stall(row, time.time()) and row.get("status") != "backoff":
                raise ValidationError("Session active. Wait or use fleet stop first.")
            row = stop(folder)
        row.update(
            prompt=prompt,
            binary=binary,
            submission=digest,
            account=str(account),
            model=args.model or row["model"],
            effort=args.effort or row["effort"],
        )
        return launch(folder, row)


def run(args, home, emit):
    from .dot_limits import snapshot

    root = (home / ".dot_bridge" / "fleet").resolve()
    _ensure_private_dir(root)
    try:
        if args.fleet_action in ("list", "watch"):
            names = getattr(args, "names", None) or sorted(p.parent.name for p in root.glob("*/state.json"))
            folders = [directory(root, n) for n in names]
            if args.fleet_action == "watch":
                watch(folders, args)
            else:
                emit(dict(agents=[view(f, load(f)) for f in folders], dot=snapshot(home)), as_json=args.as_json)
            return 0
        folder = directory(root, args.name)
        _ensure_private_dir(folder)
        row = submit(folder, args, home)
        emit(view(folder, row), as_json=args.as_json)
        return int(row["status"] not in ACTIVE | {"completed", "stopped"})
    except Timeout:
        raise ValidationError("Fleet operation busy. Check fleet list.") from None
    except (UnicodeError, OSError):
        raise ValidationError("Check the fleet input, output and state directories.") from None
