# SPDX-License-Identifier: 0BSD
"""Named local Codex sessions. Only the supervisor owns or signals a process tree."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import queue
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from pathlib import Path

from filelock import Timeout

from .windows_console import NO_WINDOW
from .profile_locks import FileLock
from .profile_paths import make_directory
from .activity import preview
from .agent_spec import DEFAULT_MODEL
from .analytics import _ensure_private_dir
from .errors import BridgeError, ValidationError
from .exec_wrapper import _Win32JobGuard
from .fileio import atomic_replace, read_shared, read_shared_bytes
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
                "--force",
                action="store_true",
                help="Try the first request even though the bridge has recorded a Dot worker limit for this member.",
            )
            p.add_argument(
                "--brief" if action == "run" else "--message",
                type=Path,
                required=True,
                metavar="FILE",
                dest="fleet_file",
                help="UTF-8 instructions.",
            )
            p.add_argument(
                "--account",
                help="Profile whose profile gateway the fleet session uses: a cg_profile name or an absolute "
                "profile home. Keep it for the life of the fleet session.",
            )
            p.add_argument(
                "--effort", help="Reasoning effort, if the model offers it. Default xhigh; fleet send reuses it."
            )
            p.add_argument("--model", help=f"Default {DEFAULT_MODEL}, inherited on send.")
        if action == "run":
            p.add_argument(
                "--out", type=Path, help="Checkpoint and report directory. Defaults to the working directory."
            )
            p.add_argument(
                "--skip-git-repo-check",
                action="store_true",
                help="Explicitly allow a non-repository working directory.",
            )
            p.add_argument(
                "--sandbox",
                choices=("read-only", "workspace-write"),
                help="Override the profile sandbox for the working directory. --out only selects report paths.",
            )
            p.add_argument("--idle-seconds", type=int, default=IDLE_SECONDS, help="Maximum time without a JSON event.")
            p.add_argument("--command-seconds", type=int, default=COMMAND_SECONDS, help="Maximum time per command.")
            p.add_argument("--retries", type=int, default=RETRIES, help="Automatic resumes per submission (0 to 10).")


def provider(home):
    """Keep Codex's provider identity stable even if the selected account changes."""
    from . import gateway

    from .credit_order import ordered_worker

    saved = gateway._saved_settings(home)
    if not ordered_worker(saved):
        gateway.require_dot_settings(saved)
    try:
        config = tomllib.loads(read_shared(home / "config.toml", encoding="utf-8-sig"))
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
        if (auth.get("args") or [])[-2:] == ["gateway", "token"] and config.get("model_provider") != "dot_bridge":
            raise ValidationError(
                "This profile has disabled the gateway helper. Run dot_bridge use dots for that profile."
            )
        settings = {
            "name": "Dot Bridge",
            "base_url": base,
            "wire_api": "responses",
            "model_catalog_url": base + "/codex/models",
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


def _verify(home, values):
    from . import gateway

    base = values["model_providers.dot_bridge.base_url"]
    match = re.fullmatch(r"http://127\.0\.0\.1:(\d{1,5})/v1", base)
    if not match or not gateway._wired(home, int(match[1])):
        raise ValidationError("Fleet needs a managed Dot provider. Run dot_bridge use dots for the selected account.")
    gateway.manage(home, "token", environ={})
    from .credit_order import ordered_worker

    running = (
        gateway._read_record(home / ".dot_bridge" / "managed.json") if gateway._active(home / ".dot_bridge") else {}
    )
    if not gateway.verified_gateway(home, base, dot_only=not ordered_worker(running.get("settings", {}))):
        raise ValidationError("Cannot verify the Dot listener. Run dot_bridge gateway status for the selected account.")


def command(row):
    values = provider(Path(row["account"]))
    # A staged output identifies an execution attempt. Pure argv previews never start a gateway.
    if row.get("pending_report"):
        _verify(Path(row["account"]), values)
    if row.get("model_default"):
        values["model_providers.dot_bridge.http_headers.x-dot-bridge-preferred-model"] = row["model"]
    if row.get("force_pass"):
        values["model_providers.dot_bridge.http_headers.x-dot-bridge-force-once"] = row["force_pass"]
    values.update(model_reasoning_effort=row["effort"], approval_policy="never")
    if row.get("sandbox"):
        values["sandbox_mode"] = row["sandbox"]
    thread = row.get("thread")
    argv = [row["binary"], "exec"]
    if thread:
        argv.append("resume")
    if row.get("skip_git_repo_check"):
        argv.append("--skip-git-repo-check")
    argv.extend(["--json", "-m", row["model"], "-o", row.get("pending_report", row["report"])])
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
    elif kind == "turn.completed":
        record(row, "Turn finished. Checking report delivery.")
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
        stderr=subprocess.PIPE,
        start_new_session=os.name != "nt",
        creationflags=(0x00000004 | NO_WINDOW) if os.name == "nt" else 0,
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


def _children():
    """Read direct children from the parent field. Some kernels omit /proc/<pid>/task/<tid>/children."""
    me = os.getpid()
    if os.readlink("/proc/self") != str(me):
        raise OSError("Process list belongs to another namespace")
    for path in Path("/proc").glob("[0-9]*/stat"):
        try:
            # The command name can contain spaces and brackets. The fields start after its last bracket.
            parent = path.read_bytes().rsplit(b")", 1)[1].split()[1]
        except OSError:
            continue
        if int(parent) == me:
            yield int(path.parent.name)


def _gateway_process(home):
    """The profile's shared gateway serves other clients too, even if this run or its worker had to start it."""
    from . import gateway

    root = home / ".dot_bridge"
    try:
        if not gateway._active(root):
            return None
        record = gateway._read_record(root / "managed.json")
        pid = record.get("pid")
        # The random instance in its arguments proves that the ID still belongs to that gateway.
        if type(pid) is int and record["instance"].encode() in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0"):
            return pid
    except (BridgeError, OSError):
        pass
    return None


def _reap_orphans(home=None):
    # Called only inside a dedicated Linux subreaper. A detached grandchild may
    # have created a new session. Once its parent exits it belongs to us.
    # Only this thread reaps, so a child keeps its process ID until the next pass.
    spare = _gateway_process(home) if home else None
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            while pid := os.waitpid(-1, os.WNOHANG)[0]:
                if pid == spare:
                    spare = None
        except ChildProcessError:
            return
        children = set(_children())
        if children == {spare}:
            return
        # An empty list proves nothing: a child still runs, and the list can hide it.
        for child in children - {spare}:
            try:
                os.kill(child, signal.SIGKILL)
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


def _stderr(stream, tail):
    # Drain even a very noisy child without writing raw diagnostics to disk.
    with stream:
        while chunk := stream.read(4096):
            tail.extend(chunk)
            del tail[:-8192]


def _exit(row, code, tail, seen):
    message = bytes(tail).decode("utf8", "replace").strip()
    # Codex may print startup warnings before its parser error.
    diagnostic = message.rsplit("\n", 1)[-1]
    refusal = (
        not seen
        and code
        and (
            re.fullmatch(r"Error: unknown configuration field `[\w.*-]+` for -c/--config\..*", diagnostic)
            or diagnostic == "Not inside a trusted directory and --skip-git-repo-check was not specified."
            or re.match(r"error: (unexpected argument|invalid value|the following required arguments)", message)
        )
    )
    row["exit_code"] = code
    row["classified_error"] = True
    if code or row["attempt_admission"] == "uncertain":
        row["error"] = f"Codex exited with status {code}. Check dot_bridge fleet list."

    if refusal:
        row["attempt_admission"] = "unsent"
        if row["admission"] != "accepted":
            row["admission"] = "unsent"
        # Only retain known, fixed parser diagnostics. Other lines can contain paths or private text.
        detail = "Codex rejected the command."
        if (
            diagnostic == "Not inside a trusted directory and --skip-git-repo-check was not specified."
            or diagnostic
            == (
                "Error: unknown configuration field `model_providers.*.usage_url` for -c/--config. "
                "Use a dedicated flag or set the key in config.toml."
            )
        ):
            detail = diagnostic
        retry = "send" if row.get("thread") else "run"
        row["error"] = f"Codex exited with status {code}. {detail} Check codex exec --help before fleet {retry}."
        return "launch failed"
    if row["attempt_admission"] == "uncertain":
        row["error"] = f"Codex exited with status {code}. " + DELIVERY_ERROR
    return "nonzero exit" if code else "stream error"


def attempt(folder, row, prompt):
    row.pop("error", None)
    guard = _Win32JobGuard()
    closed = threading.Event()
    proc = None
    try:
        # A seekable stdin cannot block the supervisor on a full pipe.
        with tempfile.TemporaryFile(dir=folder) as source:
            source.write(_input(row, prompt))
            source.seek(0)
            if not row.get("pending_report"):
                row["pending_report"] = _pending_report(row)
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
                row["error"] = "Cannot start Codex. Run dot_bridge doctor."
                row["attempt_admission"] = "unsent"
                if row["admission"] != "accepted":
                    row["admission"] = "unsent"
                return "launch failed"
        tail = bytearray()
        stderr = threading.Thread(target=_stderr, args=(proc.stderr, tail), daemon=True)
        stderr.start()
        seen = False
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
                    stderr.join(timeout=1)
                    return _exit(row, code, tail, seen)
            try:
                item = inbox.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                eof = True
                continue
            seen = True
            event(row, item, time.time())
            _atomic_write_json(state, row)
    finally:
        closed.set()
        if proc is not None:
            _stop_tree(proc, guard)
        else:
            guard.close()


DELIVERY_ERROR = (
    "Delivery is uncertain. Check the Codex session and checkpoints. "
    "Use a new Fleet name only after confirming that no work ran."
)
REPORT_ERROR = (
    "The turn finished without a verified report. Check the Codex session and progress file. Do not resubmit."
)


def _report_digest(path):
    try:
        if path.is_symlink() or not path.is_file():
            return None
        data = read_shared_bytes(path)
        if data.decode("utf-8-sig").strip():
            return hashlib.sha256(data).hexdigest()
    except (OSError, UnicodeError):
        pass
    return None


def _pending_report(row):
    report = Path(row["report"])
    return str(report.with_name(f".{report.name}.{secrets.token_hex(12)}.tmp"))


def _publish(row):
    pending = Path(row["pending_report"])
    digest = _report_digest(pending)
    if digest and row.get("exit_code") == 0 and not row.get("teardown_error"):
        atomic_replace(pending, row["report"])
        row["report_sha256"] = digest
        return "completed"
    row["error"] = REPORT_ERROR
    return "report_failed"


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
                row.pop("exit_code", None)
                row.pop("report_sha256", None)
                row["pending_report"] = _pending_report(row)
                try:
                    outcome = attempt(folder, row, prompt)
                finally:
                    if reap:
                        _reap_orphans(Path(row["account"]))
                if row["terminal"] in ("completed", "failed"):
                    if outcome != "stream error":
                        row["teardown_error"] = outcome
                    outcome = _publish(row) if row["terminal"] == "completed" else "failed"
                    break
                if outcome == "stopped":
                    if row.get("attempt_admission") == "uncertain":
                        outcome = "check_delivery"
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
        except Exception as exc:
            if isinstance(exc, BridgeError):
                row["error"] = (
                    "Fleet could not verify the provider. Run dot_bridge gateway status for the selected account."
                )
            if row["terminal"] in ("completed", "failed"):
                outcome = "report_failed" if row["terminal"] == "completed" else "failed"
                if outcome == "report_failed":
                    row["error"] = REPORT_ERROR
                row["teardown_error"] = "supervisor error"
            else:
                outcome = "check_delivery" if row.get("attempt_admission") == "uncertain" else "failed"
        finally:
            if outcome in ("completed", "failed", "report_failed") and row["terminal"]:
                row.pop("prompt", None)
            row["status"] = outcome
            record(row, outcome)
            _atomic_write_json(state, row)


def load(folder):
    try:
        row = json.loads(read_shared(folder / "state.json"))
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
        for key in (
            "name",
            "status",
            "last_activity",
            "report",
            "attempt",
            "last_stall",
            "admission",
            "terminal",
            "teardown_error",
            "error",
            "model",
            "effort",
            "sandbox",
            "skip_git_repo_check",
        )
        if key in row
    }
    if row.get("error", "").startswith("Codex exited") and not row.get("classified_error"):
        result["error"] = "Codex exited. Check the session before sending more work."
    if row["status"] in ACTIVE:
        if not busy(folder) and (row["status"] != "starting" or time.time() - row["last_event"] > 15):
            result["status"] = (
                ("report_failed" if row.get("terminal") == "completed" else "failed")
                if row.get("terminal") in ("completed", "failed")
                else (
                    "check_delivery"
                    if row.get("attempt_admission", row.get("admission")) == "uncertain"
                    else "supervisor exited"
                )
            )
        elif reason := stall(row, time.time()):
            result.update(status="stalled", last_stall=reason)
    if result["status"] == "completed" and (
        not row.get("report_sha256") or _report_digest(Path(row["report"])) != row["report_sha256"]
    ):
        result["status"] = "report_failed"
    if result["status"] != "completed":
        result["report"] = None
    if result["status"] == "report_failed":
        result.update(error=REPORT_ERROR, last_activity="report_failed")
    if result["status"] not in ACTIVE and _uncertain(row):
        result["status"] = "check_delivery"
    if result["status"] == "check_delivery" and not result.get("error"):
        result["error"] = DELIVERY_ERROR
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
        active = failed = False
        for folder in folders:
            row = load(folder)
            summary = view(folder, row)
            status = summary["status"]
            active |= status in ACTIVE or busy(folder)
            previous, seq, lines = seen.get(folder, (None, 0, []))
            # Terminal delivery depends on the current file, even after a previous success.
            updates = [text for index, text in row["events"] if index > seq and text != "completed"]
            failed |= status not in ACTIVE | {"completed", "stopped"}
            if previous != status:
                updates.append(status)
                if summary.get("error"):
                    updates.append(summary["error"])
            current = checkpoints(row)
            if lines != current:
                overlap = next((i for i in range(min(len(lines), len(current)), 0, -1) if lines[-i:] == current[:i]), 0)
                updates.extend("checkpoint " + line for line in current[overlap:])
            seen[folder] = (status, row["sequence"], current)
            for line in updates:
                print(
                    json.dumps(dict(name=row["name"], status=status, activity=line))
                    if args.as_json
                    else f"[{row['name']}] {line}",
                    flush=True,
                )
        if args.once or not active:
            return int(failed)
        time.sleep(0.4)


def _uncertain(row):
    return row["status"] == "check_delivery" or "uncertain" in (row.get("admission"), row.get("attempt_admission"))


def stop(folder):
    (folder / "stop").touch(mode=0o600)
    with FileLock(folder / "owner.lock", timeout=15):
        row = load(folder)
        if row["status"] in ACTIVE or (row.get("admission") == "unsent" and row["status"] == "launch failed"):
            if row.get("terminal") == "completed":
                row["status"] = "report_failed"
            else:
                row["status"] = "check_delivery" if _uncertain(row) else "stopped"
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
    row.pop("error", None)
    row.update(
        status="starting",
        admission="unsent",
        attempt_admission="unsent",
        terminal=None,
        attempt=1,
        last_activity="starting",
        last_event=time.time(),
    )
    for key in ("pending_report", "report_sha256", "exit_code"):
        row.pop(key, None)
    _atomic_write_json(state, row)
    # Use the same installed package (or checkout) regardless of the caller's cwd.
    bootstrap = (
        "import sys;sys.path.insert(0,sys.argv[1]);from dot_bridge.fleet import supervise,Path;"
        "supervise(Path(sys.argv[2]),detached=True)"
    )
    proc = None
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", bootstrap, str(Path(__file__).resolve().parents[1]), str(folder)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=os.name != "nt",
            creationflags=NO_WINDOW,
        )
        end = time.monotonic() + 15
        while time.monotonic() < end:
            latest = load(folder)
            # Catch immediate parser exits while keeping long launches asynchronous.
            pending = latest["status"] == "running" and latest.get("attempt_admission") == "uncertain"
            if latest["status"] != "starting" and (not pending or time.monotonic() >= end - 13):
                if proc.poll() is None:
                    threading.Thread(target=proc.wait, daemon=True).start()
                return latest
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        stop(folder)
    except OSError:
        if proc is not None:
            raise ValidationError(
                "Fleet launch status unknown. Check dot_bridge fleet list before sending work."
            ) from None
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
        try:
            prompt = args.fleet_file.read_text(encoding="utf-8-sig").strip()
        except FileNotFoundError:
            option = "--brief" if action == "run" else "--message"
            raise ValidationError(f"File not found. Set {option} to the path of an existing UTF-8 file.") from None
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
        revision = hashlib.sha256(json.dumps(intent[:4]).encode()).hexdigest()
        if getattr(args, "sandbox", None) or getattr(args, "skip_git_repo_check", False):
            intent.extend([args.sandbox, args.skip_git_repo_check])
        digest = hashlib.sha256(json.dumps(intent).encode()).hexdigest()
        if (folder / "state.json").exists():
            previous = load(folder)
            if _uncertain(previous):
                if previous.get("submission") != digest:
                    return dict(
                        previous,
                        status="check_delivery",
                        error=DELIVERY_ERROR,
                    )
                return previous
            if previous.get("revision") == revision and previous.get("terminal") == "completed":
                return previous
            if previous.get("submission") == digest and (
                busy(folder) or previous.get("admission") != "unsent" or previous["status"] == "completed"
            ):
                return previous
        if action == "run":
            if (folder / "state.json").exists():
                previous = load(folder)
                if not previous.get("thread") and previous.get("admission") == "accepted":
                    raise ValidationError(
                        "A turn ran without a session reference. Check the progress file before replacing it."
                    )
                if previous.get("thread") or busy(folder):
                    raise ValidationError("Name in use. Use fleet send to resume.")
            if min(args.idle_seconds, args.command_seconds) < 1 or not 0 <= args.retries <= 10:
                raise ValidationError("Use positive watchdog limits and 0 to 10 retries.")
            out = (args.out or Path.cwd()).resolve()
            make_directory(out, parents=True, exist_ok=True)
            row = dict(
                name=folder.name,
                account=str(home),
                cwd=str(Path.cwd()),
                events=[],
                sequence=0,
                report=str(out / f"last-{folder.name}.md"),
                checkpoint=str(out / f"progress-{folder.name}.md"),
                sandbox=args.sandbox,
                skip_git_repo_check=args.skip_git_repo_check,
                effort="xhigh",
                model=DEFAULT_MODEL,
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
        values = provider(account)
        from .hosts import checked_model
        from .model_health import selected_default

        model = args.model if args.model is not None else row["model"]
        if args.model is None and (action == "run" or row.get("model_default")):
            model = selected_default(account, model)
            row["model_default"] = True
        elif args.model is not None:
            row["model_default"] = False
        effort = args.effort if args.effort is not None else row["effort"]
        _, level = checked_model(account, model, effort, explicit=args.effort is not None)
        binary = find_codex_binary(reject_batch_shims=True)
        if not binary:
            raise ValidationError("Codex CLI is unavailable. Run dot_bridge doctor.")
        _verify(account, values)
        if busy(folder):
            if not stall(row, time.time()) and row.get("status") != "backoff":
                raise ValidationError("Session active. Wait or use fleet stop first.")
            row = stop(folder)
            if _uncertain(row):
                return row
        from .dot_limits import fleet_force

        row.pop("force_pass", None)
        if getattr(args, "force", False) and (value := fleet_force(account)):
            row["force_pass"] = value
        row.update(
            prompt=prompt,
            binary=binary,
            submission=digest,
            revision=revision,
            account=str(account),
            model=model,
            effort=level,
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
                return watch(folders, args)
            else:
                agents = [view(f, load(f)) for f in folders]
                failed = any(a["status"] not in ACTIVE | {"completed", "stopped"} for a in agents)
                emit(
                    dict(status="attention" if failed else "ok", agents=agents, dot=snapshot(home)),
                    as_json=args.as_json,
                )
            return int(failed)
        folder = directory(root, args.name)
        _ensure_private_dir(folder)
        row = submit(folder, args, home)
        summary = view(folder, row)
        emit(summary, as_json=args.as_json)
        return int(summary["status"] not in ACTIVE | {"completed", "stopped"})
    except Timeout:
        raise ValidationError("Fleet operation busy. Check fleet list.") from None
    except (UnicodeError, OSError):
        raise ValidationError("Check the fleet input, output and state directories.") from None
