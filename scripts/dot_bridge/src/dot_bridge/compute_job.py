# SPDX-License-Identifier: 0BSD
"""`compute job`: a long command on a leased machine that goes on without this PC. job_remote.py runs over there."""

import base64
import codecs
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress, nullcontext
from pathlib import Path


from .profile_locks import FileLock
from .profile_paths import make_directory
from .upstream import current_deadline, request_deadline
from . import compute_calls
from .compute_errors import printable
from .errors import BridgeError, ValidationError
from .fileio import atomic_write_bytes, in_use, read_shared

LOADER = (
    "import base64,sys,zlib;exec(compile(zlib.decompress(base64.b64decode(sys.argv.pop(1))),'dot_bridge_job','exec'))"
)
FOLLOW_S = 3000  # One connection for so long, then the next one goes on where it was.
RETRY_S = (2, 5, 10, 15, 30)
GIVE_UP_S = 900
STILL_RUNS, LOST = 75, 70
CURSORS = 200


def remote_argv(verb, spec):
    """The program goes along each time, so nothing has to be installed and both sides always fit together."""
    source = zlib.compress(Path(__file__).with_name("job_remote.py").read_bytes().replace(b"\r\n", b"\n"), 9)
    packed = (base64.b64encode(source).decode(), verb, base64.b64encode(json.dumps(spec).encode()).decode())
    return ["/usr/bin/python3", "-IB", "-c", LOADER, *packed]


def invalid():
    raise BridgeError("The machine sent an invalid job reply.", code="job_failed")


def checked_job(job):
    if not isinstance(job, dict) or not isinstance(job.get("id"), str) or not re.fullmatch("[0-9a-f]{8}", job["id"]):
        invalid()
    if not isinstance(job.get("name"), str) or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", job["name"]):
        invalid()
    times = ["started"]
    if job.get("state") in ("ended", "stopped"):
        times.append("ended")
    if "elapsed" in job:
        times.append("elapsed")
    for key in times:
        if type(job.get(key)) not in (int, float) or not abs(job[key]) <= 2**63:
            invalid()
    if job.get("state") != "running":
        code_of(job)
    if job.get("state") == "lost" and not isinstance(job.get("reason"), str):
        invalid()
    return job


def page_bytes(page):
    if not isinstance(page, dict) or any(
        type(page.get(k)) is not int or not 0 <= page[k] < 2**63 for k in ("at", "next", "end", "dropped")
    ):
        invalid()
    try:
        data = base64.b64decode(page["data"], validate=True)
    except (KeyError, ValueError, TypeError):
        invalid()
    if page["next"] != page["at"] + len(data) or page["end"] < page["next"] or len(data) > 65536:
        invalid()
    return data


def refused(answer, manager, lease, mcp, *, verb=None):
    if not isinstance(answer, dict):
        raise BridgeError("The machine sent an invalid job reply.", code="job_failed")
    if "error" in answer:
        message = printable(answer["error"])
        if answer.get("code") == "machine_error":
            if verb == "list":
                message += " Check permissions and free space in the lease job directory. " + _inspection(
                    manager, lease, verb, mcp
                )
            else:
                message += " Check permissions and free space in the lease job directory, then run dot_bridge compute job list."
        hinted = (
            "machine_error",
            "invalid_name",
            "no_such_job",
            "another_run",
            "still_runs",
            "request_used",
            "setup_superseded",
        )
        if answer.get("code") in hinted:
            if mcp:
                message = message.replace("compute job list --json", "compute job list")
            message = message.replace("dot_bridge compute job list", _job_listing(manager, lease, mcp))
        error = BridgeError(message, code=printable(answer.get("code", "job_refused")))
        if error.code == "setup_superseded":
            digest = answer.get("current_digest")
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                invalid()
            error.details["current_digest"] = digest
        error.disk = answer.get("disk")
        raise error
    return answer


def _inspection(manager, lease, verb, mcp):
    if verb == "list":
        command = f"compute_status(lease={json.dumps(lease)})" if mcp else _compute_command(manager, "status", lease)
        return f"Check the lease with {command}."
    return f"Check the recorded jobs with {_job_listing(manager, lease, mcp)}."


def _job_listing(manager, lease, mcp):
    if mcp:
        return f'compute_job(lease={json.dumps(lease)}, action="list")'
    return _compute_command(manager, "job", "list", lease)


class StartRequest:
    """Record possible dispatch inside writer admission. A lost reply leaves its ID for retirement."""

    def __init__(self, request):
        self.request = request
        self.worker = None

    def dispatch(self, manager, worker):
        from .compute_draft import state

        with state(manager, worker):
            row = manager.record(worker)
            if row is None or row.get("state") != "running":
                raise BridgeError(
                    f"The lease is closing. Check dot_bridge compute status {worker}.", code="lease_closing"
                )
            member = row["compute"]
            member["job_generation"] = member.get("job_generation", 0) + 1
            pending = member.setdefault("pending_job_starts", [])
            if self.request not in pending:
                pending.append(self.request)
            manager._store(worker, row)
        self.worker = worker

    def confirmed(self, manager):
        if self.worker:
            from contextlib import suppress
            from filelock import Timeout

            # If the receipt cannot be cleared now, retirement verifies it on the machine.
            with suppress(OSError, BridgeError, Timeout):
                forget_starts(manager, self.worker, [self.request])


def forget_starts(manager, worker, settled):
    from .compute_draft import state

    with state(manager, worker):
        row = manager.record(worker)
        if not row:
            return
        member = row["compute"]
        pending = member.get("pending_job_starts", [])
        left = [request for request in pending if request not in settled]
        if left != pending:
            if left:
                member["pending_job_starts"] = left
            else:
                del member["pending_job_starts"]
            manager._store(worker, row)


def reconcile_starts(manager, worker, row, *, cancel):
    """While inspection bars new admissions, account for a caller that died during start."""
    from .compute_draft import proof, retirement_proof
    from .compute_guest import direct

    pending = row["compute"].get("pending_job_starts") or []
    if not pending:
        return
    try:
        proof(manager, worker, row, running=True)
    except BridgeError:
        _, status = retirement_proof(manager, worker, row)
        if status.get("phase") == "deleted":
            return
        raise
    for at in range(0, len(pending), 32):
        batch = pending[at : at + 32]
        argv = remote_argv("settle_starts", dict(requests=batch, cancel=cancel))
        try:
            if "guest_options" in row["compute"]:
                reply = direct(manager, row, argv, timeout_ms=15000)
            else:
                reply = manager.service.execute(row["environment_id"], argv, timeout_ms=15000)
            answer = json.loads(reply["stdout"])
            if reply.get("exit_code") != 0 or answer.get("requests") != batch:
                raise ValueError
            missing, running = answer["missing"], answer["running"]
            if (
                not isinstance(missing, list)
                or any(item not in batch for item in missing)
                or not isinstance(running, list)
                or not all(
                    isinstance(name, str) and re.fullmatch("[A-Za-z0-9][A-Za-z0-9_-]{0,47}", name) for name in running
                )
            ):
                raise ValueError
        except Exception as exc:
            raise BridgeError(
                f"The machine could not confirm an earlier job start. Check dot_bridge compute job list {worker}.",
                code="start_unconfirmed",
                details={"retirement_next": ["job", "list", worker]},
            ) from exc
        if missing:
            raise BridgeError(
                "An earlier job start may still arrive. Repeat retirement with --yes to cancel the outstanding start.",
                code="start_unconfirmed",
                details={"retirement_next": ["down", worker, "--yes"]},
            )
        if running and not cancel:
            raise BridgeError(
                f"A job start was confirmed and {printable(running[0])} still runs. "
                f"Wait with {_compute_command(manager, 'job', 'wait', worker, running[0])}.",
                code="unsaved_work",
                details={"retirement_next": ["job", "wait", worker, running[0]]},
            )
        forget_starts(manager, worker, batch)


def ask(manager, lease, verb, *, mcp=False, stdin_bytes=None, **spec):
    """One short question. Returns (answer, 0), or the refusal report of the login and its exit code."""
    if verb == "list":
        from .compute_lifecycle import handle_name, quiet_notice

        handle = handle_name(manager, lease)
        if handle and (notice := quiet_notice(manager.record(handle))):
            return dict(state="quiet", reason="lease_quiet", detail=notice), 1
    if verb == "start":
        if "request_id" not in spec:
            spec["request_id"] = secrets.token_hex(16)
        elif not isinstance(spec["request_id"], str) or not re.fullmatch("[0-9a-f]{32}", spec["request_id"]):
            raise ValidationError("Use 32 lowercase hexadecimal digits for the start request ID.")
    receipt = StartRequest(spec["request_id"]) if verb == "start" else None
    out, code = compute_calls.run(
        manager,
        lease,
        remote_argv(verb, spec),
        timeout_ms=120_000,
        output_bytes_cap=compute_calls.MAX_OUTPUT_CAP,
        **({"stdin_bytes": stdin_bytes} if stdin_bytes is not None else {}),
        **({"job_start": receipt} if receipt else {}),
    )

    def unconfirmed():
        from .compute_admission import prefix

        return {
            "state": "unknown",
            "reason": "start_unconfirmed",
            "request_id": spec["request_id"],
            "detail": "The machine may have started the job. Inspect its jobs before retrying.",
            "next_argv": [*prefix(manager), "job", "list", lease, "--json"],
        }, 1

    if verb == "start" and (
        out.get("transport_failure") or out.get("reason") in ("timeout", "command_outcome_unknown")
    ):
        return unconfirmed()
    if "exit_code" not in out:
        return out, code or 1
    if out.get("transport_failure"):
        raise BridgeError(
            f"The connection to {lease} broke. {printable(compute_calls.scrub(out.get('stderr') or ''))} {_inspection(manager, lease, verb, mcp)}".strip(),
            code="connection_lost",
        )
    try:
        answer = json.loads(out["stdout"])
    except (ValueError, RecursionError):
        if verb == "start":
            return unconfirmed()
        said = compute_calls.scrub((out.get("stderr") or out["stdout"] or "no output")[-300:])
        raise BridgeError(
            f"{lease} did not answer as expected (exit {out['exit_code']}): {printable(said)}. {_inspection(manager, lease, verb, mcp)}",
            code="job_failed",
        )
    if not isinstance(answer, dict):
        raise BridgeError(
            f"The machine sent an invalid job reply. {_inspection(manager, lease, verb, mcp)}", code="job_failed"
        )
    if (
        receipt
        and "error" in answer
        and answer.get("code")
        in {
            "invalid_command",
            "invalid_name",
            "no_such_folder",
            "job_runs",
            "not_started",
            "setup_disk_changed",
            "setup_history_changed",
            "setup_superseded",
        }
    ):
        receipt.confirmed(manager)
    refused(answer, manager, lease, mcp, verb=verb)
    if verb == "list":
        if not isinstance(answer.get("jobs"), list):
            invalid()
        for job in answer["jobs"]:
            checked_job(job)
    elif verb == "setup_history":
        if not isinstance(answer.get("history"), str) or not re.fullmatch("[0-9a-f]{32}", answer["history"]):
            invalid()
    elif verb == "log":
        checked_job(answer.get("job"))
        page_bytes(answer.get("output"))
    else:
        checked_job(answer)
    if receipt and answer.get("request_id") == receipt.request:
        receipt.confirmed(manager)
    if spec.get("id") and (answer["job"] if verb == "log" else answer).get("id") != spec["id"]:
        invalid()
    return answer, LOST if verb == "stop" and answer.get("stop_unconfirmed") else 0


# --- where the last reader stopped ------------------------------------------------------------------------------------


def _cursors(home):
    path = home / ".dot_bridge" / "job-cursors.json"
    try:
        found = json.loads(read_shared(path))
        return path, found if isinstance(found, dict) else None
    except FileNotFoundError:
        return path, {}
    except (ValueError, RecursionError):
        return path, None


def seen(home, job_id):
    try:
        _, offsets = _cursors(home)
        if offsets is None or job_id in offsets and (type(offsets[job_id]) is not int or offsets[job_id] < 0):
            sys.stderr.write("dot_bridge: the saved log offset is damaged. Reading from byte 0.\n")
            return 0
        value = offsets.get(job_id, 0)
    except OSError as exc:
        sys.stderr.write(
            f"dot_bridge: could not read the saved log offsets ({exc.strerror or exc}). This starts at 0.\n"
        )
        return 0
    return value


def _write_over(path, data):
    """Publish the opening brace last so even a short write cannot splice two valid offsets."""
    with open(path, "r+b", buffering=0) as stream:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(0)
        pending = (b"!" + data[1:]).ljust(size)
        if stream.write(pending) != len(pending):
            raise OSError("Short write to the saved log offsets.")
        stream.seek(0)
        if stream.write(data[:1]) != 1:
            raise OSError("Could not finish the saved log offsets.")


def note_seen(home, job_id, offset, *, invalid_offset=None, wait_s=1):
    directory = home / ".dot_bridge"
    make_directory(directory, mode=0o700, parents=True, exist_ok=True)
    with FileLock(directory / "job-cursors.lock", timeout=wait_s):
        path, found = _cursors(home)
        found = found or {}
        previous = found.pop(job_id, None)
        found[job_id] = max(previous, offset) if type(previous) is int and previous != invalid_offset else offset
        data = json.dumps(dict(list(found.items())[-CURSORS:])).encode()
        try:
            atomic_write_bytes(path, data, private=True, attempts=2)
        except PermissionError as exc:
            # On Windows a scanner can hold the new file for longer than anybody waits, and then it gets no other name.
            # The old file needs none. A cut in this write costs a repeated part of a log, no more.
            for old in path.parent.glob(f".{path.name}.*.tmp"):  # Under this lock they are nobody's.
                with suppress(OSError):
                    old.unlink()
            try:
                _write_over(path, data)
            except OSError:
                raise exc from None


SAVE_S = 2


def save_place(home, job_id, offset, *, invalid_offset=None):
    """After the text is out, so the end of the command waits for this, and not the text. Another program can hold the
    files for all of that time. Then the reader gets a part of the log again. That is no fault of the log."""
    until, pause = time.monotonic() + SAVE_S, 0.05
    while True:
        try:
            left = max(0, until - time.monotonic())
            return note_seen(home, job_id, offset, invalid_offset=invalid_offset, wait_s=left)
        except OSError as exc:
            # Windows: 32 and 33 for the new file, 5 for the one that it replaces.
            if (in_use(exc) or getattr(exc, "winerror", None) == 5) and time.monotonic() + pause < until:
                time.sleep(pause)
                pause *= 2
                continue
            sys.stderr.write(
                f"dot_bridge: could not save the log offset ({exc.strerror or exc}). The next --since-last starts "
                "where the last saved one ended.\n"
            )
            return None


# --- one connection that stays ----------------------------------------------------------------------------------------


def wait_budget(seconds):
    """Start the wait budget before looking up the lease or its timer."""
    return request_deadline(time.monotonic() + seconds)


def follow(manager, lease, name, on_output=None, *, since=0, job_id=None, until=None, on_identified=None, mcp=False):
    """Watch a job to its end: (state, 0), or (None, code) when time is over or the machine refused.

    A connection that breaks is made again, and it goes on at the byte where the last one stopped."""
    if until is not None and (outer := current_deadline()) is not None:
        until = min(until, outer)
    spec = {"name": name, "since": since, "output": on_output is not None, "identify": True, "for_s": FOLLOW_S}
    if job_id:
        spec["id"] = job_id
    failed_since, tries = None, 0
    while True:
        rest, last = bytearray(), {}

        def sink(chunk):
            pieces = chunk.split(b"\n")
            for i, piece in enumerate(pieces):
                rest.extend(piece)
                if len(rest) > compute_calls.MAX_OUTPUT_CAP:
                    raise BridgeError("The machine sent an oversized job reply.", code="job_failed")
                if i == len(pieces) - 1:
                    break
                try:
                    line = json.loads(rest)
                    if not isinstance(line, dict):
                        raise ValueError
                except (ValueError, RecursionError):
                    raise BridgeError("The machine sent an invalid job reply.", code="job_failed") from None
                rest.clear()
                last.clear()
                last.update(line)
                if "watching" in line:
                    run = line["watching"]
                    if not isinstance(run, str) or not re.fullmatch("[0-9a-f]{8}", run) or spec.get("id", run) != run:
                        invalid()
                    spec["id"] = run
                    if on_identified:
                        on_identified(run)
                if on_output and (page := line.get("output")):
                    on_output(page_bytes(page), page["dropped"])
                    spec["since"] = page["next"]

        if until is not None:
            if (left := until - time.monotonic()) <= 0:
                return None, STILL_RUNS
            spec["for_s"] = min(FOLLOW_S, left)
        deadline = spec["for_s"] + 120
        capture = compute_calls.Capture(deadline if until is None else min(deadline, left), sink=sink)
        with request_deadline(until) if until is not None else nullcontext():
            report, code, proc, _ = compute_calls._connect(manager, lease, remote_argv("follow", spec), "auto", capture)
        if proc is not None and proc.sink_error is not None:
            raise proc.sink_error
        if "job" in last:
            checked_job(last["job"])
            if spec.get("id", last["job"]["id"]) != last["job"]["id"]:
                invalid()
            code_of(last["job"])
            return last["job"], 0
        refused(last, manager, lease, mcp)
        if last.get("again"):
            failed_since, tries = None, 0
            continue
        now = time.monotonic()
        if (
            proc is None
            and until is not None
            and now >= until
            and report.get("reason") in ("timeout", "TimeoutError", "ReadTimeout", "ConnectTimeout", "lease_busy")
        ):
            return None, STILL_RUNS
        if proc is None and report.get("error_class") != "transient" and report.get("reason") != "timeout":
            return report, code or 1
        if last or failed_since is None:
            failed_since, tries = now, 0
        if now - failed_since > GIVE_UP_S:
            step = (
                f'compute_job(lease={json.dumps(lease)}, action="wait", name={json.dumps(name)})'
                if mcp
                else _compute_command(manager, "job", "wait", lease, name)
            )
            raise BridgeError(
                f"No connection to {lease} for {GIVE_UP_S // 60} minutes. The job does not depend on it. "
                f"Look again with: {step}",
                code="connection_lost",
            )
        pause = RETRY_S[min(tries, len(RETRY_S) - 1)]
        time.sleep(pause if until is None else max(0, min(pause, until - now)))
        tries += 1


# --- what a person reads ----------------------------------------------------------------------------------------------


def span(seconds):
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} s"
    return f"{seconds // 60} min" if seconds < 5400 else f"{seconds // 3600} h {seconds % 3600 // 60} min"


def verdict(job, now=None, *, manager=None, lease=None, name=None):
    """`running for 4 min`, `ended with exit 0 after 12 s`, `lost after ...: why`."""
    now = time.time() if now is None else now
    if job["state"] == "running":
        if job.get("phase") in ("suspended", "finishing"):
            return job["phase"]
        return f"running for {span(now - job['started'])}"
    if job["state"] == "lost":
        reason = printable(job["reason"]).removesuffix(".")
        if job.get("still_runs"):
            reason += ". Its processes still run"
            if manager is not None:
                stop = _compute_command(manager, "job", "stop", lease, name or job["name"])
                reason += f". To end them, run {stop}"
        return f"lost: {reason}"  # The caller ends the sentence.
    after = span(job.get("elapsed", job["ended"] - job["started"]))
    if job["state"] == "stopped":
        return f"stopped after {after}"
    by = f" (signal {printable(job['signal'])})" if job.get("signal") else ""
    lost = (
        f", but {printable(job['output_lost'])} bytes of its output found no room on the disk"
        if job.get("output_lost")
        else ""
    )
    return f"ended with exit {printable(job['exit_code'])}{by} after {after}{lost}"


def table(machines, manager=None):
    if not machines:
        from .compute_machine import NO_SELECTION

        return NO_SELECTION
    rows = [("MACHINE", "JOB", "STATE", "LAST LINE")]
    steps = []
    for machine in machines:
        if "jobs" not in machine:
            rows.append(
                tuple(
                    map(
                        printable,
                        (machine["name"], "-", f"unavailable: {machine['reason']}", machine.get("detail") or ""),
                    )
                )
            )
        for job in machine.get("jobs", ()):
            # The text comes from the machine. Nothing in it may steer the terminal of the reader.
            if manager is not None and job.get("still_runs"):
                steps.append(
                    "To end its processes, run "
                    + _compute_command(manager, "job", "stop", machine["name"], job["name"])
                    + "\n"
                )
            row = (machine["name"], job["name"], verdict(job), job.get("last_line", ""))
            rows.append(tuple("".join(c for c in str(cell) if c.isprintable()) for cell in row))
    if len(rows) == 1:
        return "No jobs. Start one with: dot_bridge compute job start LEASE -- COMMAND\n"
    wide = [max(len(row[i]) for row in rows) for i in range(3)]
    return "".join(
        "  ".join([*(c.ljust(w) for c, w in zip(row, wide)), row[3]])[:200].rstrip() + "\n" for row in rows
    ) + "".join(steps)


def code_of(job):
    if isinstance(job, dict):
        if job.get("state") == "lost":
            return LOST
        if job.get("state") in ("ended", "stopped") and type(code := job.get("exit_code")) is int and 0 <= code <= 255:
            return code
    raise BridgeError("The machine sent an invalid final job status.", code="job_failed")


# --- for a program ----------------------------------------------------------------------------------------------------

PAGE_BYTES = 16 << 10
WAIT_S = 25


def _page(found):
    """The answer of `log` as text, with what is left behind this page."""
    page = found["output"]
    raw = base64.b64decode(page["data"])
    text = raw.decode("utf-8", "replace")
    numbers = {"at": page["at"], "next_since": page["next"], "end": page["end"], "dropped": page["dropped"]}
    binary = {"data_base64": page["data"]} if text.encode() != raw else {}
    return {"job": found["job"], "text": text, **binary, **numbers, "left": page["end"] - page["next"]}


def tool(
    manager,
    lease,
    action,
    *,
    argv=None,
    name=None,
    directory=None,
    since=None,
    timeout_s=WAIT_S,
    id=None,
    request_id=None,
):
    """One call of the MCP tool compute_job: (report, code). `next` is the call that goes on from here."""

    def then(action, name, **more):
        return {
            "tool": "compute_job",
            "arguments": {"lease": lease, "action": action, "name": name, **({"id": id} if id else {}), **more},
        }

    if action == "start":
        if not argv:
            raise ValidationError("compute_job start needs argv.")
        spec = {k: v for k, v in (("name", name), ("dir", directory), ("request_id", request_id)) if v is not None}
        found, code = ask(manager, lease, "start", mcp=True, argv=argv, **spec)
        if found.get("reason") == "start_unconfirmed":
            return {**found, "next": {"tool": "compute_job", "arguments": {"action": "list", "lease": lease}}}, code
        return ({**found, "next": then("wait", found["name"], id=found["id"])} if "started" in found else found), code
    if action == "list":
        return ask(manager, lease, "list", mcp=True)
    if not name:
        raise ValidationError(f"compute_job {action} needs the name of the job. action=list shows the names.")
    if action == "stop":
        return ask(manager, lease, "stop", mcp=True, name=name, **({"id": id} if id else {}))
    if action == "log":
        spec = {} if since is None else {"since": since}
        found, code = ask(
            manager, lease, "log", mcp=True, name=name, limit=PAGE_BYTES, **({"id": id} if id else {}), **spec
        )
        if "job" not in found:
            return found, code
        out = _page(found)
        id = out["job"]["id"]
        if out["left"] or out["job"]["state"] == "running":
            out["next"] = (
                then("log", name, since=out["next_since"])
                if out["left"]
                else then("wait", name, since=out["next_since"])
            )
        return out, 0
    cursor = {} if since is None else {"since": since}

    def identified(run):
        nonlocal id
        id = run

    found, code = follow(
        manager, lease, name, job_id=id, until=time.monotonic() + timeout_s, on_identified=identified, mcp=True
    )
    if found is None:
        return {
            "job": {"name": name, "state": "unknown"},
            "reason": "wait_timeout",
            "next": then("wait", name, **cursor),
        }, 0
    return (found, code) if code else ({"job": found, "next": then("log", name, id=found["id"], **cursor)}, 0)


# --- compute up --setup ------------------------------------------------------------------------------------------------

SETUP_BYTES = 1 << 20


def setup_script(path):
    """The script for a new machine, read before the start so that a wrong name costs no machine."""
    try:
        with path.open("rb") as stream:
            data = stream.read(SETUP_BYTES + 1)
    except OSError as exc:
        raise ValidationError(
            f"--setup cannot read {path}: {exc.strerror or exc}. Repeat the command with --setup pointing to a readable local script.",
            details={"argument": "--setup"},
        ) from None
    if not data.strip() or b"\0" in data or len(data) > SETUP_BYTES:
        raise ValidationError(
            f"For --setup, choose a nonblank script without NUL bytes, up to {SETUP_BYTES >> 20} MiB. Check {path}.",
            details={"argument": "--setup"},
        )
    return data.replace(b"\r\n", b"\n")  # An editor on Windows wrote it, and sh reads the other half as a word.


def _compute_command(manager, *words):
    from .compute_admission import prefix
    from .msys_paths import bridge_command

    return bridge_command([*prefix(manager), *words], windows=os.name == "nt")


def disk_mark(member):
    """(name, value) of the mark on the disk of this lease. The value is None for a lease of an older release."""
    if "guest_options" in member:
        return "machine_id", (member.get("uml_identity") or {}).get("machine_id")
    return "workspace", member.get("workspace_id")


def same_disk(member, seen):
    """Whether `seen`, the marks that the machine sent, are those of the disk of this lease. None: nobody can say."""
    from .compute_session import has_new_disk

    if member.get("replaced"):
        return False if has_new_disk(member) else None
    seen = seen if isinstance(seen, dict) else {}
    key, before = disk_mark(member)
    now = seen.get(key)
    return before == now if before and now else None


SETUP_NOT_STARTED = ("not_started", "job_runs")


def setup(manager, lease, name, data, on_output=None, *, fleet=None, once_on=None, timeout=None, retry_failed=False):
    """Run it as the job `setup` and stay to its end: what the report of `compute up` says of it.

    The PC records the request ID and history identity before dispatch. A missing acknowledgement leaves the
    attempt in sent_with_history. Once the machine answers, the PC records received. On recovery the
    machine is asked: an absent ID can be retried only with the original disk and receipt directory.
    The machine takes each ID once, so a first request that comes late starts nothing."""
    from .compute_fleet_look import change

    digest = hashlib.sha256(data).hexdigest()

    limit = seconds_of(timeout) if timeout is not None else None

    def limited(argv):
        seconds = attempt.get("timeout_s")
        if seconds is not None and (type(seconds) is not int or seconds < 1):
            raise ValidationError("This setup has an invalid saved time limit. Inspect the lease's setup record.")
        return ["timeout", "--kill-after=5s", str(seconds), *argv] if seconds else argv

    saved = fleet.data["setup_requests"].get(lease, {}) if fleet else {}
    saved_id = saved.get("request_id") if saved.get("digest") == digest else None

    def uncertain(reason, detail, *, still_runs=False, lost_disk=False, request_id=None):
        """What happened, and the one command that leads on. Only a person can decide to run the script again."""
        from .compute_admission import prefix
        from .owned_compute import _display_command

        base = prefix(manager)
        if lost_disk:
            command, then = [*base, "down", lease], "To end this lease and take a new one, run"
        elif still_runs:
            command, then = [*base, "job", "stop", lease, "setup"], "Processes of it still run. To end them, run"
        else:
            try:  # The command below needs the script on the machine, also after its folder was cleaned.
                sent = upload_setup(manager, lease, name, data, digest)
            except BridgeError as exc:
                sent = {"detail": str(exc)}
            if isinstance(sent, dict):
                command = [*base, "status", lease]
                then = f"The script could not be sent again ({printable(sent['detail'])}). To look at the lease, run"
            else:
                options = ["--request-id", request_id] if request_id else []
                command = [*base, "job", "start", lease, "--name", "setup", *options, "--", *limited(sent)]
                then = "It can have run in part. To run it again on this lease, run"
        detail = f"{detail} {then} {_display_command(command)['action']}"
        return {"state": "unknown", "reason": reason, "detail": detail, "next_argv": command}

    def prepare(member):
        if once_on is not None and same_disk(member, once_on) is not True:
            raise BridgeError("The selected replacement disk changed before setup.", code="setup_disk_changed")
        attempts = member.setdefault("setup_requests", {})
        prior = attempts.get(digest)
        if prior is None and saved_id:
            prior = attempts[digest] = {"request_id": saved_id, "phase": "sent"}
        # Recover a failed run until the fleet has actually checkpointed its exit.
        pending = (
            saved_id
            and prior
            and saved_id == prior.get("request_id")
            and prior.get("result", {}).get("state") != "not_started"
            and fleet.data["setup_done"].get(lease) is None
        )
        if prior is None:
            # Profiles copied before setup have no shared local receipt. Give
            # the keeper the same first request for this lease and script.
            first = hashlib.sha256(f"setup:{lease}:{digest}".encode()).hexdigest()[:32]
            attempts[digest] = {"request_id": first, "phase": "prepared"}
        elif (
            # A refusal that was told ends its request. The same command after that asks anew, so it is the newest.
            (prior.get("failed") or prior.get("result", {}).get("reason") == "setup_superseded" and once_on is None)
            and not pending
            and (once_on is None or retry_failed or prior.get("result", {}).get("state") == "not_started")
        ):
            attempts[digest] = {"request_id": secrets.token_hex(16), "phase": "prepared"}
        if limit and attempts[digest]["phase"] == "prepared":
            attempts[digest].update(phase="prepared_with_timeout", timeout_s=limit)

    def update(edit):
        return change(manager, lease, edit)["compute"]["setup_requests"][digest]

    attempt = update(prepare)
    if attempt["phase"] == "legacy":
        return attempt.get("result") or uncertain(
            "legacy_setup", "The older fleet list has no setup request ID or exit code."
        )
    request = attempt["request_id"]

    def superseded(detail, current_digest=None):
        from .compute_admission import prefix

        # This request can never be dispatched again. A replacement goes on with its request and hears of each
        # change. Any other call after this answer is a new request.
        result = {"state": "not_started", "reason": "setup_superseded"}
        if current_digest:
            result["current_digest"] = current_digest

            def finish(member):
                current = member["setup_requests"][digest]
                if current["request_id"] == request:
                    current.update(phase="received", result=result)

            if attempt.get("result") != result:
                update(finish)
        return {**result, "detail": detail, "next_argv": [*prefix(manager), "job", "list", lease]}

    if fleet:
        fleet.bind_setup(lease, digest, request)
    disk_check = {"expected_disk": once_on, "require_disk": True} if once_on is not None else {}
    if attempt["phase"] in ("prepared", "prepared_with_timeout"):
        sent = upload_setup(manager, lease, name, data, digest)
        if isinstance(sent, dict):
            return sent

        try:
            history, code = ask(manager, lease, "setup_history", request_id=request, digest=digest, **disk_check)
        except BridgeError as exc:
            if exc.code == "setup_superseded":
                return superseded(str(exc), exc.details["current_digest"])
            if exc.code == "setup_disk_changed":
                return uncertain(exc.code, str(exc), lost_disk=True)
            raise
        if code:
            return {**history, "state": "not_started"}

        def claim(member):
            nonlocal starting
            current = member["setup_requests"][digest]
            starting = current["request_id"] == request and current["phase"] == attempt["phase"]
            if starting:
                # The released client automatically repeats a missing "sent"
                # request on the same disk. Only a client that understands the
                # history check may automatically repeat this dispatch.
                # A client predating deadlines may recover this job, but must not redispatch it unbounded.
                phase = "sent_with_timeout" if current.get("timeout_s") else "sent_with_history"
                current.update(phase=phase, history=history["history"])

        starting = False
        attempt = update(claim)
    else:
        starting = False

    def answered(member):
        current = member["setup_requests"][digest]
        if current["request_id"] == request:
            current["phase"] = "received"
            current.pop("supersedes", None)

    def question():
        job, code = ask(manager, lease, "setup_request", request_id=request)
        if not code and job.get("request_id") != request:
            invalid()
        return job, code

    def remember(member):
        current = member["setup_requests"][digest]
        if current["request_id"] == request:
            current.update(result=result, failed=result.get("exit_code", 0) != 0 or result["state"] == "not_started")

    again = {"expected_history": attempt.get("history"), **disk_check}
    ran = "This script already ran on this machine and was not run again."
    try:
        if not starting:
            try:
                job, code = question()
            except BridgeError as exc:
                may_retry = (
                    exc.code == "setup_request_missing"
                    and attempt["phase"] in ("sent_with_history", "sent_with_timeout", "sent")
                    and "result" not in attempt
                )
                member = (manager.record(lease) or {}).get("compute") or {}
                if not may_retry or not same_disk(member, exc.disk):
                    raise
                if not attempt.get("history"):
                    return uncertain(
                        "setup_history_unknown", "This setup has no recorded job history identity.", request_id=request
                    )
                sent = upload_setup(manager, lease, name, data, digest)
                if isinstance(sent, dict):
                    return sent
                starting = True
                # The disk can change after that answer. A first start needs no check: `up` has just seen the machine.
                key, mark = disk_mark(member)
                again["expected_disk"] = {key: mark}
        if starting:
            try:
                job, code = ask(manager, lease, "start", argv=limited(sent), name="setup", request_id=request, **again)
            except BridgeError as exc:
                if exc.code != "request_used":
                    raise
                starting = False  # Another request with this ID came first. It is the same script.
                job, code = question()
        if code or "started" not in job:
            if job.get("reason") == "start_unconfirmed":
                return job
            return {
                "state": "not_started" if starting else "unknown",
                "reason": job.get("reason", "start_failed"),
                "detail": job.get("detail") or job.get("reason"),
            }
        if attempt["phase"] != "received":
            attempt = update(answered)
        pruned = job.get("output_pruned")
        earlier = not starting and job.get("state") != "running"
        if not pruned:
            job, code = follow(manager, lease, "setup", on_output, job_id=job["id"])
            if code or job is None:
                return {
                    "state": "unknown",
                    "detail": f"Look with: {_compute_command(manager, 'job', 'wait', lease, 'setup')}",
                }
        if job["state"] == "lost":
            why = uncertain("job_lost", printable(job["reason"]), still_runs=bool(job.get("still_runs")))
            return {**why, "state": "lost", "id": job["id"]}
        result = {"state": job["state"], "exit_code": code_of(job)}
        if seconds := attempt.get("timeout_s"):
            result["timeout_s"] = seconds
            if result["exit_code"] in (124, 137):
                result["detail"] = f"Setup exited {result['exit_code']} with a {seconds} s limit."
        if "signal" in job:
            result["signal"] = job["signal"]
        if pruned:
            result["detail"] = "The machine pruned the output of this setup."
    except BridgeError as exc:
        if exc.code == "setup_superseded":
            return superseded(str(exc), exc.details["current_digest"])
        if exc.code == "setup_history_changed":
            return uncertain(exc.code, str(exc), request_id=request)
        if exc.code == "setup_disk_changed":
            return uncertain(exc.code, str(exc), lost_disk=True)

        if starting and exc.code in SETUP_NOT_STARTED:
            result = {"state": "not_started"}
            update(remember)
            raise
        if exc.code not in ("setup_result_missing", "setup_request_missing", "no_such_job", "another_run"):
            raise
        if known := attempt.get("result"):
            if known.get("reason") == "setup_superseded":
                return superseded(
                    "A newer setup displaced this request. The machine no longer has the record. Inspect its jobs."
                )
            if exc.code == "setup_request_missing":
                member = (manager.record(lease) or {}).get("compute") or {}
                if same_disk(member, exc.disk) is False:
                    return uncertain(
                        "setup_disk_changed", "The recorded setup result belongs to a different disk.", lost_disk=True
                    )
            return {
                **known,
                "detail": f"{ran} The PC recorded exit {known['exit_code']}. The machine no longer has the output.",
            }
        if exc.code != "setup_request_missing":
            return uncertain(exc.code, str(exc))
        if attempt["phase"] == "received":
            return uncertain(exc.code, "The machine had started this setup and has no record of it any more.")
        if same_disk((manager.record(lease) or {}).get("compute") or {}, exc.disk) is False:
            detail = "The machine has no record of this setup, and its disk is not the one that this lease began with."
            return uncertain(exc.code, detail, lost_disk=True)
        detail = "The machine has no record of this setup, and nothing proves that its disk is still the same one."
        return uncertain(exc.code, detail, request_id=request)
    update(remember)
    if result.get("timeout_s") and result.get("exit_code") in (124, 137):
        from .compute_admission import prefix

        from .msys_paths import bridge_command

        command = [*prefix(manager), "job", "log", lease, "setup"]
        result = {**result, "next_argv": command}
        if not pruned:
            result["detail"] += f" Inspect its output with {bridge_command(command)}."
    if earlier:  # Its old output was just shown, which looks like a new run.
        detail = f"{ran} It ended with exit code {result['exit_code']}. {result.get('detail', '')}"
        result = {**result, "detail": detail.rstrip()}
    return result


def upload_setup(manager, lease, name, data, digest):
    with tempfile.TemporaryDirectory() as folder:
        local = Path(folder) / "setup"
        # The upload preserves the staging file's permission bits on the lease.
        atomic_write_bytes(local, data, private=True)
        remote = f"/workspace/.dot-bridge-setup/{digest}/{name}"
        sent, code = compute_calls.push(manager, lease, str(local), remote)
        if "sha256" not in sent:
            return {
                "state": "not_started",
                "reason": sent.get("reason", "upload_failed"),
                "detail": sent.get("detail") or sent.get("reason"),
            }
    return ["sh", "-c", 'chmod u+x "$1" && exec "$1"', "_", remote] if data[:2] == b"#!" else ["sh", remote]


# --- the verbs --------------------------------------------------------------------------------------------------------


def running_leases(manager, errors):
    """[(name, handle)] of the machines of this profile that are not gone. One with a new disk is named, too: its jobs
    are gone, and a list without it would hide that."""
    from .compute_session import alias_of, has_new_disk

    rows = manager.records(errors=errors).items()
    return [
        (alias_of(row["compute"]) or handle, handle)
        for handle, row in rows
        if isinstance(row.get("compute"), dict)
        and row.get("state") == "running"
        and (not row["compute"].get("replaced") or has_new_disk(row["compute"]))
    ]


def _list(manager, args):
    if args.lease:
        found, code = ask(manager, args.lease, "list")
        if "jobs" not in found:
            return found, code
        return {"machines": [{**found, "name": args.lease}]}, 0

    def one(item):
        name, handle = item
        try:
            found, _ = ask(manager, handle, "list")
            if "jobs" in found:
                return {**found, "name": name, "handle": handle}
            return {"name": name, "handle": handle, "reason": found.get("reason"), "detail": found.get("detail")}
        except BridgeError as exc:  # One machine that does not answer hides nothing of the others.
            return {"name": name, "handle": handle, "reason": exc.code, "detail": compute_calls.scrub(exc)}

    errors = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        machines = list(pool.map(one, running_leases(manager, errors)))
    for key, reason in errors.items():
        machines.append(
            {
                "name": key,
                "reason": reason,
                "detail": "Cannot read this lease record. Preserve the registry and restore a verified backup.",
            }
        )
    return {"machines": machines}, int(any("jobs" not in m for m in machines))


def _printer(raw):
    decoder = codecs.getincrementaldecoder("utf-8")("backslashreplace") if raw.isatty() else None

    def show(data, dropped):
        if decoder:
            text = decoder.decode(data, final=not data)
            data = "".join(c if c.isprintable() or c in "\n\t" else "?" for c in text).encode()
        if dropped:
            sys.stderr.write(f"dot_bridge: {printable(dropped)} older bytes of the output are gone.\n")
        raw.write(data)
        raw.flush()

    return show


def _log(manager, args, after_json):
    since = invalid_offset = None

    def cursor(job):
        return f"{args.lease}/{job['id']}"

    if args.since_last or args.follow:
        head, code = ask(manager, args.lease, "log", name=args.name)
        if "job" not in head:
            return head, code
        job = head["job"]
        since = seen(manager.home, cursor(job)) if args.since_last else max(0, head["output"]["at"])
        if since > head["output"]["end"]:
            # The log may have grown between the first page and the cursor read.
            current, code = ask(manager, args.lease, "log", name=args.name, since=0, id=job["id"])
            if "job" not in current:
                return current, code
            if since > current["output"]["end"]:
                sys.stderr.write("dot_bridge: the saved log offset is past the end. Reading from byte 0.\n")
                invalid_offset, since = since, 0
    if args.follow:
        if args.as_json:
            raise ValidationError("--follow prints the output itself. Leave out --json.")
        at = [since]
        show = _printer(sys.stdout.buffer)

        def output(data, dropped):
            show(data, dropped)
            at[0] += dropped + len(data)

        try:
            found, code = follow(manager, args.lease, args.name, output, since=since, job_id=job["id"])
        finally:
            show(b"", 0)
            save_place(manager.home, cursor(job), at[0], invalid_offset=invalid_offset)
        if code:
            return found, code
        sys.stderr.write(
            f"dot_bridge: {args.name} {verdict(found, manager=manager, lease=args.lease, name=args.name)}.\n"
        )
        return None, 0
    found, code = ask(
        manager, args.lease, "log", name=args.name, **({} if since is None else {"since": since, "id": job["id"]})
    )
    if "job" not in found:
        return found, code
    page = found["output"]
    if args.as_json:
        out = _page(found)

        def delivered():
            save_place(manager.home, cursor(found["job"]), page["next"], invalid_offset=invalid_offset)

        if after_json is None:
            delivered()
        else:
            after_json(delivered)
        return out, 0
    left = page["end"] - page["next"]
    show = _printer(sys.stdout.buffer)
    show(base64.b64decode(page["data"]), page["dropped"])
    show(b"", 0)
    save_place(manager.home, cursor(found["job"]), page["next"], invalid_offset=invalid_offset)
    note = f"dot_bridge: {args.name} {verdict(found['job'], manager=manager, lease=args.lease, name=args.name)}."
    if left:
        note += f" {left} more bytes: run the same command again with --since-last."
    elif page["at"] and since is None:
        note += f" This is the end of {page['end']} bytes."
    sys.stderr.write(note + "\n")
    return None, 0


def seconds_of(text):
    match = re.fullmatch(r"([1-9][0-9]{0,6})([smhd]?)", text)
    if not match:
        raise ValidationError("Use a duration such as 90s, 30m or 2h.")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def _wait(manager, args):
    limit = seconds_of(args.timeout) if args.timeout else None
    until = None if limit is None else time.monotonic() + limit
    found, code = follow(manager, args.lease, args.name, until=until)
    if found is None:
        detail = f"The wait for {args.name} expired after {args.timeout}. Check again with {_compute_command(manager, 'job', 'wait', args.lease, args.name)}."
        if args.as_json:
            return {"state": "unknown", "reason": "wait_timeout", "name": args.name, "detail": detail}, STILL_RUNS
        sys.stderr.write(f"dot_bridge: {detail}\n")
        return None, STILL_RUNS
    if code:
        return found, code
    if args.as_json:
        return {"job": found}, code_of(found)
    sys.stderr.write(f"dot_bridge: {args.name} {verdict(found, manager=manager, lease=args.lease, name=args.name)}.\n")
    return None, code_of(found)


def command(manager, args, *, after_json=None):
    """`compute job VERB`: the report for the caller to print, or None when it is printed, and the exit code."""
    from .compute_machine import wants_table

    if args.job_action == "start":
        argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        spec = {k: v for k, v in (("name", args.name), ("dir", args.machine_folder)) if v is not None}
        if getattr(args, "request_id", None) is not None:
            if args.lease is None:
                raise ValidationError("Name the lease when using --request-id so a retry reaches the same machine.")
            spec["request_id"] = args.request_id
        if args.lease is None:
            from .work_placement import placement

            with placement(manager, cpu=getattr(args, "cpu", None)) as choice:
                args.lease = choice["machine"]
                found, code = ask(manager, args.lease, "start", argv=argv, **spec)
                found["placement"] = choice
                if not args.as_json:
                    print(choice["why"], file=sys.stderr)
        else:
            found, code = ask(manager, args.lease, "start", argv=argv, **spec)
        if "started" not in found or args.as_json:
            return found, code
        name = found["name"]
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}", name):
            raise BridgeError("The machine returned an invalid job name.", code="job_failed")
        status = (
            f"runs on {args.lease} and goes on without this PC"
            if found["state"] == "running"
            else verdict(found, manager=manager, lease=args.lease, name=name)
        )
        sys.stdout.write(
            f"{name} {status}.\n"
            f"  Output:   {_compute_command(manager, 'job', 'log', args.lease, name)}\n"
            f"  The end:  {_compute_command(manager, 'job', 'wait', args.lease, name)}\n"
        )
        return None, 0
    if args.job_action == "list":
        found, code = _list(manager, args)
        return (table(found["machines"], manager) if "machines" in found and wants_table(args) else found), code
    if args.job_action == "log":
        return _log(manager, args, after_json)
    if args.job_action == "wait":
        return _wait(manager, args)
    found, code = ask(manager, args.lease, "stop", name=args.name)
    if code or "state" not in found or args.as_json:
        return found, code
    sys.stdout.write(
        f"{args.name} {verdict(found, manager=manager, lease=args.lease, name=args.name)}.{' It had ended before.' if found.get('already') else ''}\n"
    )
    return None, code
