# SPDX-License-Identifier: 0BSD
"""supervise_store.py - atomic per-profile supervisor checkpoints.

Requires native FileLock support and same-filesystem atomic replacement.
Directory fsync is attempted on POSIX filesystems that support it.
"""

import errno
import json
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path

from filelock import FileLock, Timeout

from .workspace_path import checked_path

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}")
_TASK = {"id", "project_id", "prompt"}
_RESULT = _TASK | {"round", "ok", "summary", "tests"}
_USAGE = {"input_tokens", "output_tokens", "total_tokens", "missing"}
_STATE = {"v", "job_id", "root", "objective", "project_ids", "phase", "round", "pending", "results", "usage", "report"}


def _require(valid, message="Invalid supervisor checkpoint"):
    if not valid:
        raise ValueError(message)


def _directory(base, name):
    path = base / name
    _require(path.is_dir() and not path.is_symlink(), "Missing or unsafe directory")
    try:
        actual = checked_path(base, name, directory=True).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("Invalid supervisor directory") from exc
    _require(actual == path, "Aliased directory")
    return actual


def _exists(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Unsafe checkpoint file")
    return True


def _identity(s, root, store):
    _require(isinstance(s, dict))
    objective, ids = s.get("objective"), s.get("project_ids")
    _require(isinstance(objective, str) and objective.strip() and len(objective) <= 16000, "Invalid objective")
    _require(isinstance(ids, list) and 1 <= len(ids) <= 4, "Expected 1-4 project IDs")
    seen = [root]
    for pid in ids:
        _require(isinstance(pid, str) and _ID.fullmatch(pid) and not pid.startswith("svlead-"), "Invalid project ID")
        directory = _directory(root, pid)
        _require(not any(directory.samefile(p) for p in seen), "Aliased workspace")
        _require(
            not store.is_relative_to(directory) and not directory.is_relative_to(store),
            "Checkpoint storage overlaps workspace",
        )
        seen.append(directory)
    return objective, ids.copy()


def _validate(s, job, root, identity):
    _require(isinstance(s, dict) and s.keys() == _STATE)
    _require(type(s["v"]) is int and s["v"] == 1 and s["job_id"] == job)
    _require(s["root"] == str(root), "Workspace root changed")
    _require((s["objective"], s["project_ids"]) == identity, "Job identity changed")
    phase, current = s["phase"], s["round"]
    _require(phase in ("plan", "work", "review", "done"))
    _require(type(current) is int and 0 <= current <= 2)
    _require(isinstance(s["report"], str))
    _require(phase != "plan" or s["report"] == "")
    _require(phase != "done" or s["report"].strip())
    usage = s["usage"]
    _require(isinstance(usage, dict) and usage.keys() <= _USAGE)
    _require(all(type(v) is int and v >= 0 for v in usage.values()))

    pending, results = s["pending"], s["results"]
    _require(isinstance(pending, list) and isinstance(results, list))
    _require(phase == "work" or not pending)
    _require(phase != "plan" or (current == 0 and not results))
    seen = set()
    for rows, fields in ((results, _RESULT), (pending, _TASK)):
        for row in rows:
            _require(isinstance(row, dict) and row.keys() == fields)
            number, tid = row.get("round", current), row["id"]
            _require(type(number) is int and 0 <= number <= current)
            _require(type(tid) is int and (number, tid) not in seen)
            seen.add((number, tid))
            _require(row["project_id"] in identity[1])
            _require(isinstance(row["prompt"], str) and row["prompt"].strip())
            if fields == _RESULT:
                _require(type(row["ok"]) is bool)
                _require(isinstance(row["summary"], str) and isinstance(row["tests"], str))
    if phase != "plan":
        _require({number for number, _ in seen} == set(range(current + 1)))


def _replace_with_win_retry(src: str, dst: Path) -> None:
    if os.name != "nt":
        os.replace(src, dst)
        return
    last_err: OSError | None = None
    for attempt in range(1, 10):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_err = exc
            time.sleep(0.03 * attempt)
        except OSError as exc:
            if getattr(exc, "winerror", None) in (5, 32):
                last_err = exc
                time.sleep(0.03 * attempt)
                continue
            raise
    if last_err is not None:
        raise last_err


def _write(path, s):
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
            tmp_name = tmp.name
            json.dump(s, tmp, allow_nan=False)
            tmp.flush()
            os.fsync(tmp.fileno())
        _replace_with_win_retry(tmp_name, path)
    finally:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                raise
        finally:
            os.close(fd)


@contextmanager
def checkpoint(home: Path, root: Path, args: dict) -> Iterator[tuple[dict, Callable[[], None]]]:
    _require(isinstance(args, dict), "Invalid arguments")
    action, job = args.get("action"), args.get("job_id")
    _require(action in ("run", "resume", "status"), "Invalid action")
    run = action == "run"
    _require(
        args.keys() == ({"action", "job_id"} | ({"objective", "project_ids"} if run else set())),
        "Unexpected or missing arguments",
    )
    _require(isinstance(job, str) and _ID.fullmatch(job), "Invalid job ID")
    _require(
        isinstance(root, Path) and root.is_absolute() and ".." not in root.parts and root.is_dir(),
        "An existing absolute workspace root is required",
    )
    home, root = home.resolve(), root.resolve()
    store = home / "supervise"
    if run:
        identity = _identity(args, root, store)
        if not store.exists() and not store.is_symlink():
            store.mkdir(mode=0o700, parents=True, exist_ok=True)
    _directory(store, ".")
    path, lock = store / f"{job}.json", store / f"{job}.lock"
    writable = action != "status"
    guard = nullcontext()
    if writable:
        _exists(lock)
        try:
            guard = FileLock(str(lock), mode=0o600).acquire(timeout=0)
        except Timeout as exc:
            raise BlockingIOError(errno.EWOULDBLOCK, "Supervisor job is busy") from exc

    with guard:
        _require(_exists(path) != run, "Job already exists" if run else "Unknown job")
        if run:
            s = dict(
                v=1,
                job_id=job,
                root=str(root),
                objective=identity[0],
                project_ids=identity[1].copy(),
                phase="plan",
                round=0,
                pending=[],
                results=[],
                usage={},
                report="",
            )
        else:
            s = json.loads(path.read_text(encoding="utf-8"))
            identity = _identity(s, root, store)
            _validate(s, job, root, identity)

        def save():
            _require(writable, "Checkpoint is read-only or closed")
            _validate(s, job, root, identity)
            _directory(store, ".")
            _exists(path)
            _write(path, s)

        try:
            if run:
                save()
            yield s, save
        finally:
            writable = False
