# SPDX-License-Identifier: 0BSD
"""Verified, offline recovery of work found by the retirement scan."""

import ast
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from contextlib import ExitStack, contextmanager, suppress
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
import zlib

from filelock import Timeout
from httpx import TimeoutException, TransportError

from .windows_console import BACKGROUND
from .profile_locks import FileLock
from .profile_paths import make_directory
from .owner_only import shared
from .guest_kit import save_collect, save_rules
from .save_restore import by_folder, prepare_restore, sync_directory
from .compute_checkpoint import _export_route, check_machine, NOT_WHOLE, read_part, run_in_target
from .compute_errors import said
from .compute_draft import check_row, operation, require
from .compute_session import resolve_handle
from .compute_errors import NO_ACTIVE_RECORD, printable
from .compute_unsaved import LOOK, LOOK_S, size_text
from .fileio import atomic_replace, restrict_to_owner

DIGEST = re.compile(r"[0-9a-f]{64}")
SECONDS = 300
INVENTORY_BYTES = 16 * 1024**2
# Every other name is shown to Git itself.
PLAIN_REF = re.compile(r"refs(/[A-Za-z0-9_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*)+")
PROVEN_S = 60  # So long the first check of the lease stands for the second one.
UNKNOWN_S = 10  # So long a lock can be held without a word about who has it.
WRITERS = 8  # Each small object is flushed to the disk by itself. Side by side they cost less than half the time.


# The last look: what changed since save_collect read it. A program of its own, with the list that the save left there.
RECHECK = """
import hashlib, json, os, re, stat, subprocess, sys
path = sys.argv[1]
with open(path, "rb") as source:
    raw = source.read()
digest = hashlib.sha256(raw).hexdigest()
action = sys.argv[2] if len(sys.argv) == 3 else None
if action not in (None, "keep", digest):
    sys.exit(2)
observed, directories, *more = json.loads(raw)
looks = more[0] if more else []
calm = more[1] if len(more) > 1 else ["(?!)", []]
changed = set()
for argv, known in looks:
    done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    found = map(os.fsdecode, filter(None, done.stdout.split(b"\\0")))
    # What was observed is compared below.
    changed.update(name for name in found if name not in observed and not re.fullmatch(known, name))
for name, old in observed.items():
    try:
        st = os.lstat(name)
        if old == [st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns]:
            continue
        if name in directories and os.path.isdir(name) and not os.path.islink(name):
            changed.update(os.path.join(name, child) for child in set(directories[name]) ^ set(os.listdir(name)))
            if old[:3] == [st.st_dev, st.st_ino, st.st_mode]:
                continue  # Its entries say it all.
    except FileNotFoundError:
        if old is None:
            continue
    except OSError:
        pass
    changed.add(name)
moves, stores = calm[4] if len(calm) > 4 else ("(?!)", [])
def moved_by_git(name):
    for store in stores:
        if name.startswith(store + "/"):
            place = name[len(store) + 1:]
            if os.path.isdir(name) and not os.path.islink(name) and re.match("(worktrees/[^/]+/)?(refs|objects)/", place):
                try:
                    if all(moved_by_git(os.path.join(name, one)) for one in os.listdir(name)):
                        return True  # A new folder with nothing else in it.
                except OSError:
                    return True
            elif re.fullmatch(moves, place):
                return True
    return False

changed = {name for name in changed if not moved_by_git(name)}
jobs = calm[2] if len(calm) > 2 else "(?!)"
def continued_output(name):
    old = observed.get(name)
    job = re.fullmatch(jobs, name)
    if not (job or old and (re.fullmatch(calm[0], name) or name in calm[1])):
        return False
    try:
        st = os.lstat(name)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    if old is None:
        return bool(job)
    if old[:3] != [st.st_dev, st.st_ino, st.st_mode]:
        return False
    if job or name in calm[1]:
        return True
    prefix = calm[3].get(name) if len(calm) > 3 else None
    if not prefix or st.st_size <= old[3]:
        return False
    try:
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as source:
            if not os.path.samestat(st, os.fstat(source.fileno())):
                return False
            left, digest = old[3], hashlib.sha256()
            while left:
                block = source.read(min(left, 512 * 1024))
                if not block:
                    return False
                digest.update(block)
                left -= len(block)
            return digest.hexdigest() == prefix
    except OSError:
        return False

quiet = sorted(name for name in changed if continued_output(name))
changed.difference_update(quiet)
if changed:
    data = json.dumps(sorted(changed)).encode("ascii")
    if action == digest and len(data) > 16384:
        with open(path + ".changes", "wb") as out:
            out.write(data)
        print(json.dumps({"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}))
    else:
        print(data.decode("ascii"))
    sys.exit(1)
if action == "keep":
    directory = os.path.dirname(path) + ".check"
    os.mkdir(directory, mode=0o700)
    os.rename(path, os.path.join(directory, "observed"))
if action is not None:
    print(digest)
if quiet and action != digest:
    print(json.dumps(quiet))
"""


def seconds(deadline):
    left = deadline - time.monotonic()
    require(left > 0, "Save time limit reached. Repeat the save to continue.")
    return left


def atomic(path, data, mode=0o600, *, durable=True):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            if callable(data):
                data(out)
            else:
                out.write(data)
            if durable:
                out.flush()
                os.fsync(out.fileno())
        os.chmod(name, mode)
        atomic_replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def checked(data, size, digest):
    require(len(data) == size and hashlib.sha256(data).hexdigest() == digest, "Incomplete or changed save payload.")
    return data


def path_of(item):
    path = item["path"]
    parts = path.split("/")
    require(
        parts[0] in ("workspace", "home", "shm", "external", "patches")
        and all(p and p not in (".", "..") and p.rstrip(". ").casefold() != ".git" and "\0" not in p for p in parts),
        "Invalid recovery path.",
    )
    return path


def artifacts(manifest):
    links = manifest.get("links", [])
    require(all(isinstance(link["target"], str) and "\0" not in link["target"] for link in links), "Invalid link.")
    leaves = {path_of(file) for file in [*manifest["files"], *links]}
    repos = {path_of(repo) for repo in manifest["repositories"]}
    require(len(leaves) == len(manifest["files"]) + len(links) and not leaves & repos, "Duplicate recovery paths.")
    for path in leaves | repos:
        parts = path.split("/")
        require(not any("/".join(parts[:i]) in leaves for i in range(1, len(parts))), "Conflicting recovery paths.")
    for directory in manifest.get("directories", []):
        path_of(directory)
        require(type(directory["mode"]) is int and 0 <= directory["mode"] <= 0o777, "Invalid directory mode.")
    for file in manifest["files"]:
        require(type(file["mode"]) is int and 0 <= file["mode"] <= 0o777, "Invalid file mode.")
        yield file
    for repo in manifest["repositories"]:
        for name, mode in repo.get("modes", {}).items():
            path_of({"path": repo["path"] + "/" + name})
            require(type(mode) is int and 0 <= mode <= 0o777, "Invalid tracked file mode.")
        yield from repo["bundles"]
        for name in ("staged", "unstaged", "unreached"):
            if name in repo:
                yield repo[name]


def complete(path, size, *, durable=False):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
        return False
    with path.open("r+b" if durable else "rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != path.name:
            return False
        if durable:
            # A resumed block can become a complete object in a later inventory.
            os.fsync(stream.fileno())
        return True


def say(message):
    print("save " + message, file=sys.stderr, flush=True)


def left_out(rows):
    """What a partial save did not take, the largest first, for one sentence."""
    limits = {
        "total size limit": f"over the limit of {save_collect.TOTAL_LIMIT // 1024**2} MiB for one save",
        "one-file size limit": f"over the limit of {save_collect.FILE_LIMIT // 1024**2} MiB for one file",
    }
    rows = sorted((row for row in rows if row["partial"]), key=lambda row: -row.get("bytes", 0))
    texts = []
    for row in rows[:3]:
        size, count = row.get("bytes"), row.get("files", 1)
        what = f"{count:,} files{', ' + size_text(size) if size else ''} in " if count > 1 else ""
        why = limits.get(row["reason"], row["reason"])
        if size and not what:
            why = size_text(size) + ", " + why
        texts.append(f"{what}{printable(row['path'])} ({printable(why)})")
    if len(rows) > 3:
        texts.append(f"{len(rows) - 3} more in the receipt")
    return ", ".join(texts)


def repeat_argv(manager, lease, directory, retiring, *, skip_copy, credentials):
    """The save again, with the options that decide what it holds. Never with --yes: that is a new decision."""
    from .compute_admission import prefix

    argv = [*prefix(manager), *(["down", lease, "--save"] if retiring else ["save", lease])]
    if directory:
        argv.append(str(directory))
    if skip_copy:
        argv.append("--skip-copy" if retiring else "--include-outputs")
    if credentials:
        argv.append("--include-credentials")
    return argv


def go_on(manager, lease, directory, rows, retiring, *, skip_copy=False, credentials=False):
    """One sentence about a partial save, and the command that goes on."""
    from .compute_admission import prefix
    from .owned_compute import _display_command

    def shown(argv):
        return _display_command(argv)["action"]

    jobs = [row["path"].removeprefix("job ") for row in rows if row["partial"] and row["path"].startswith("job ")]
    if retiring and jobs:
        argv = [*prefix(manager), "job", *(["wait", lease, jobs[0]] if len(jobs) == 1 else ["list", lease])]
        kept = f"{lease} keeps running, because this is not saved: {left_out(rows)}"
        them = "it" if len(jobs) == 1 else "them"
        return (
            f"{kept}; wait for {them} with {shown(argv)} and repeat this, or repeat it with --yes to end {them}",
            argv,
        )
    lost = [row for row in rows if row["partial"]]
    files = [row for row in lost if row["path"].startswith("/")]
    credential = ("Git history: repository history contains excluded paths",)
    changed = all(row["reason"].startswith("changed ") for row in lost)
    if changed or all(row["reason"].startswith("credential") or row["reason"] in credential for row in lost):
        argv = repeat_argv(
            manager, lease, directory, retiring, skip_copy=skip_copy, credentials=credentials or not changed
        )
        step = (
            f"stop what writes there and run {shown(argv)} again" if changed else f"to save this too, run {shown(argv)}"
        )
    elif not files:
        argv = [*prefix(manager), "ssh", lease]
        step = f"put what you need below /workspace and repeat this, or look at it with {shown(argv)}"
    else:
        largest = max(files, key=lambda row: row.get("bytes", 0))
        argv = [*prefix(manager), "copy", f"{lease}:{largest['path']}", "."]
        step = f"copy what you need, for example with {shown(argv)}"
        if retiring:
            step += f", and then end it with {shown([*prefix(manager), 'down', lease, '--yes'])}"
    kept = f"{lease} keeps running, because this is not saved" if retiring else "Not saved"
    return f"{kept}: {left_out(rows)}; {step}", argv


# Only this PC asks for a text, and only the look before an end asks what tools made.
NOT_FOR_A_SAVE = {"search_source", "tool_source", "source_of", "tool_folder", "of_a_tool", "pip_files", "tool_file"}


# Most nodes of a program are names and operators. They hold no text and no block.
_BARE = (ast.Name, ast.expr_context, ast.operator, ast.unaryop, ast.boolop, ast.cmpop, ast.alias, ast.Pass)


def nodes_of(tree):
    """`ast.walk` without the bare nodes, in no promised order: each save goes through the whole program."""
    left = [tree]
    while left:
        node = left.pop()
        yield node
        for name in node._fields:
            value = getattr(node, name, None)
            if type(value) is list:
                left += [item for item in value if isinstance(item, ast.AST) and not isinstance(item, _BARE)]
            elif isinstance(value, ast.AST) and not isinstance(value, _BARE):
                left.append(value)


def program_of(module):
    """The text of a program for the machine without its comments: a command of Windows has a limit."""
    text = Path(module.__file__).read_text(encoding="utf-8")
    drop, keep, continuation = set(), set(), set()
    for node in nodes_of(ast.parse(text)):
        if isinstance(node, ast.FunctionDef) and node.name in NOT_FOR_A_SAVE:
            first = min([node.lineno, *(mark.lineno for mark in node.decorator_list)])
            drop.update(range(first, node.end_lineno + 1))
        elif isinstance(node, ast.ImportFrom) and node.level:
            drop.update(range(node.lineno, node.end_lineno + 1))  # The other text stands before this one: collector().
        elif isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and ast.get_docstring(node, clean=False):
            if len(node.body) > 1:
                drop.update(range(node.body[0].lineno, node.body[0].end_lineno + 1))
        elif isinstance(node, ast.JoinedStr) or (
            isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))
        ):
            continuation.update(range(node.lineno + 1, node.end_lineno + 1))
            keep.update(range(node.lineno, node.end_lineno + 1))
    lines = [
        (number, line)
        for number, line in enumerate(text.split("\n"), 1)
        if number not in drop and (number in keep or not line.lstrip().startswith("#"))
    ]
    # Dividing every block indent by four preserves suite boundaries. Inside a literal the spaces are data.
    # Mixed indentation takes the general syntax comparison below.
    compact = []
    for number, line in lines:
        if number in continuation:
            compact.append(line)
            continue
        body = line.lstrip(" ")
        indent = len(line) - len(body)
        if indent % 4 or body.startswith(("\t", "\f")):
            return tight("\n".join(line for _, line in lines))
        compact.append(" " * (indent // 4) + body)
    return "\n".join(compact)


def collector():
    """The program that collects on the lease: the rules first, then what uses them."""
    return program_of(save_rules) + "\n" + program_of(save_collect)


def _same_tree(left, right):
    """Compare syntax fields directly, ignoring source positions as ast.dump does."""
    if type(left) is not type(right):
        return False
    if isinstance(left, ast.AST):
        for field in left._fields:
            if not _same_tree(getattr(left, field), getattr(right, field)):
                return False
        return True
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_tree(a, b) for a, b in zip(left, right))
    return left == right


def tight(text):
    """The same program with one space for each step of indentation, or as it was if that would change anything."""
    lines = (re.sub("^( {4})+", lambda steps: " " * (len(steps[0]) // 4), line) for line in text.splitlines())
    short = "\n".join(lines)
    try:
        return short if _same_tree(ast.parse(short), ast.parse(text)) else text
    except SyntaxError:
        return text


def questions_of_the_look():
    """LOOK without its walk: a save has one of its own, and a command of Windows has a limit."""
    start, end = LOOK.index("def walk(root,omit):\n"), LOOK.index("\nwalk(work,lambda")
    return tight(LOOK[:start] + "def walk(root,omit): pass" + LOOK[end:])


def beside(held, why, manifest):
    """Volumes, containers and jobs of the machine, which no save takes: rows for the list of what is not saved."""
    if held is None:
        reason = f"could not be looked at ({why})"
        return [dict(path="containers and volumes", reason=reason, partial=True)]
    rows = [dict(path=f"what {tool} holds", reason="could not be looked at", partial=True) for tool in held["missed"]]
    for name, size in held["volumes"]:
        # An empty folder has 4096 bytes on the disk.
        row = dict(path=f"volume {name}", reason="a volume is never saved", partial=size is None or size > 4096)
        rows.append({**row, **({"files": 1, "bytes": size} if size else {})})
    rows += [dict(path=f"container {text}", reason="it runs", partial=True) for text in held["containers"]]
    rows += [dict(path=f"job {name}", reason="it runs", partial=False) for name, runs in held.get("jobs", []) if runs]
    roots = [*manifest["roots"], *manifest.get("temporary", []), *(item["path"] for item in manifest["skipped"])]
    rows += [
        dict(path=path, reason=save_rules.OUTSIDE, partial=True, files=1, bytes=size)
        for path, size in held["files"]
        if not any(path == root or path.startswith(root + "/") for root in roots)
    ]
    return rows


def download(manifest, directory, fetch, batch):
    with ThreadPoolExecutor(WRITERS) as pool:
        _download(manifest, directory, fetch, batch, pool)


def _download(manifest, directory, fetch, batch, pool):
    groups = {}
    if manifest.get("packed"):
        for number, group in enumerate(save_collect.small_groups(manifest)):
            length = group[-1][1] + group[-1][2]
            for digest, offset, size in group:
                groups[digest] = ("pack-" + str(number), length, offset)
    total = 0
    requests = {}
    parts = {}
    pending = {}
    inventory = {}
    items = {}
    for item in artifacts(manifest):
        size, digest = item["bytes"], item["sha256"]
        require(
            type(size) is int and 0 <= size <= save_collect.FILE_LIMIT and DIGEST.fullmatch(digest), "Invalid artifact."
        )
        blocks = item["blocks"]
        require(len(blocks) == (size + save_collect.BLOCK - 1) // save_collect.BLOCK, "Invalid block count.")
        require(all(DIGEST.fullmatch(block) for block in blocks), "Invalid block digest.")
        if digest in inventory:
            require(inventory[digest] == (size, blocks), "Conflicting artifact inventory.")
            continue
        total += size
        require(total <= save_collect.TOTAL_LIMIT, "Total save size exceeded.")
        inventory[digest] = (size, blocks)
        items[digest] = item
    present = pool.map(lambda digest: complete(directory / digest, items[digest]["bytes"], durable=True), items)
    for (digest, item), here in zip(items.items(), present, strict=True):
        if here:
            continue
        pending[digest] = item
        size, blocks = inventory[digest]
        for i, block in enumerate(blocks):
            length = min(save_collect.BLOCK, size - i * save_collect.BLOCK)
            if complete(directory / block, length):
                continue
            name, page_size, offset = groups.get(block, (block, length, 0))
            requests[name] = page_size
            parts.setdefault(name, {})[block] = (offset, length)

    remaining = sum(requests.values())
    if remaining:
        say(f"Transferring 0/{remaining} bytes")
    else:
        say("All payload bytes already verified.")
    received = 0
    started = last_update = time.monotonic()
    with ExitStack() as stack:
        read = None
        if requests and batch:
            try:
                read = stack.enter_context(batch(requests))
            except (ConnectionError, BrokenPipeError, FileNotFoundError):
                # The pinned stream never started. Existing verified transports remain usable.
                pass
        for name, size in requests.items():
            page = read(size) if read else fetch(name, size)
            require(len(page) == size, "Incomplete save payload.")
            writes = []
            for block, (offset, length) in parts[name].items():
                data = checked(page[offset : offset + length], length, block)
                # Transient blocks are checked again on resume. Only published artifacts
                # need a durable write before their snapshot can become visible.
                writes.append(pool.submit(atomic, directory / block, data, durable=block in pending))
            for write in writes:
                write.result()
            received += size
            now = time.monotonic()
            if now - last_update >= 1 or received == remaining:
                rate = received / max(now - started, 0.001) / 1_000_000
                say(f"Transferred {received}/{remaining} bytes  {rate:.1f} MB/s")
                last_update = now

    say("Preparing verified objects and the restore recipe.")
    for digest, item in pending.items():
        if item["blocks"] == [digest]:
            continue

        def assemble(out):
            checksum = hashlib.sha256()
            for block in item["blocks"]:
                data = (directory / block).read_bytes()
                checksum.update(data)
                out.write(data)
            require(
                out.tell() == item["bytes"] and checksum.hexdigest() == digest, "Incomplete or changed save payload."
            )

        atomic(directory / digest, assemble)


def verify_repos(manifest, objects):
    for repo in manifest["repositories"]:
        fmt = repo["format"]
        require(fmt in ("sha1", "sha256"), "Invalid Git object format.")
        oid = re.compile("[0-9a-f]{%d}" % (40 if fmt == "sha1" else 64))
        ids = [*repo["refs"].values(), *repo["stashes"]]
        if repo["head"]:
            ids.append(repo["head"])
        require(all(oid.fullmatch(x) for x in [*ids, *repo["shallow"]]), "Invalid Git object name.")
        with tempfile.TemporaryDirectory(dir=objects.parent) as stage:

            def git(*args, **kw):
                command = ["git", "-c", "core.hooksPath=/dev/null", "-C", stage, *args]
                kw = {"stdin": subprocess.DEVNULL, **kw} if "input" not in kw else kw
                return subprocess.run(
                    command, check=True, capture_output=True, timeout=SECONDS, **kw, **BACKGROUND
                ).stdout

            git("init", "--bare", "--template=", "--object-format=" + fmt)
            if repo["shallow"]:
                (Path(stage) / "shallow").write_text("\n".join(repo["shallow"]) + "\n")
            for bundle in repo["bundles"]:
                path = str(objects / bundle["sha256"])
                git("bundle", "verify", path)
                git("bundle", "unbundle", path)
            for ref in [*repo["refs"], *([repo["branch"]] if repo["branch"] else [])]:
                require(
                    ref.startswith(("refs/heads/", "refs/tags/", "refs/remotes/", "refs/rescue/")),
                    "Invalid recovery ref.",
                )
                if not PLAIN_REF.fullmatch(ref) or ".lock/" in ref + "/":
                    git("check-ref-format", ref)
            if ids:
                # Through the input: a command of Windows has room for some hundred names.
                names = "".join(oid + "\n" for oid in sorted(set(ids))).encode()
                found = git("cat-file", "--batch-check=%(objecttype)", input=names)
                require(not re.search(rb" missing\r?$", found, re.M), "A saved commit is missing.")
                git("rev-list", "--objects", "--quiet", "--stdin", input=names)
            if "unreached" in repo:
                with (objects / repo["unreached"]["sha256"]).open("rb") as pack:
                    git("index-pack", "--stdin", stdin=pack)


@contextmanager
def save_operation(manager, worker):
    from .compute_lifecycle import CHECK_WORK
    from .compute_record import LeaseBusy

    lock, unknown = operation(manager, worker, action="saving work"), None
    while True:
        try:
            lock.acquire()
            break
        except LeaseBusy as exc:
            # A holder without a note has just taken the lock or is about to give it back.
            unknown = None if exc.work else unknown or time.monotonic()
            if exc.work and exc.work.get("action") != CHECK_WORK or unknown and time.monotonic() - unknown > UNKNOWN_S:
                raise
    try:
        yield
    finally:
        lock.release()


def still_proven(manager, worker, row, asked):
    """If the check of the lease at the start of this save stands for the one at its end.

    It is young, the record has the same running machine, and nobody saw it replaced or restarted since. Another machine
    could not pass the last look anyway: that needs the list which this save wrote there under a random name, and each
    file with its inode and times. The end of a machine proves it once more by itself."""
    mono, wall = (now - then for now, then in zip((time.monotonic(), time.time()), asked, strict=True))
    if not (0 <= mono < PROVEN_S and 0 <= wall < PROVEN_S):  # The two differ if this PC slept.
        return False
    now = manager.record(worker) or {}
    if now.get("state") != "running" or now.get("environment_id") != row.get("environment_id"):
        return False
    before, member = row["compute"], now.get("compute") or {}
    if member.get("replaced") or member.get("restart"):
        return False
    if any(member.get(key) != before.get(key) for key in ("generation", "admission", "admission_revision")):
        return False
    return (member.get("ssh") or {}) == (before.get("ssh") or {})  # Boot, host key and server of the lease.


def recheck(manager, row, path, keep, deadline):
    """(digest or None, rows for what changed since it was read) by one last look at the machine."""
    from .errors import BridgeError

    reply = run_in_target(
        manager,
        row,
        ["python3", "-IB", "-c", RECHECK, path, *(["keep"] if keep else [])],
        deadline=deadline,
        timeout_ms=int(seconds(deadline) * 1000),
    )
    code, lines = reply.get("exit_code"), reply.get("stdout", "").strip().splitlines()
    try:
        require(code in (0, 1), "")
        digest = lines.pop(0) if keep and code == 0 else None
        names = json.loads(lines[0]) if lines else []
        require(isinstance(names, list) and all(isinstance(name, str) for name in names) and (names or not code), "")
        require(digest is None or DIGEST.fullmatch(digest), "")
    except (BridgeError, ValueError, IndexError) as exc:
        raise ValueError("The source files could not be rechecked. Repeat the save.") from exc
    return digest, [dict(path=name, reason="changed or new after the look", partial=bool(code)) for name in names]


def compute_route(row, route):
    member = row["compute"]
    return (
        member.get("ssh")
        and member.get("routes", {}).get(route, {}).get("ok")
        and (route == "portal" or "guest_options" in member)
    )


# The steps of a save, as a user knows them.
WAIT = "Waiting for the lock of the save directory"
LEASE_LOCK = "Waiting for the lock of the lease"
CHECK = "The check of the machine"
COLLECT = "Looking for files and collecting them on the machine"
TRANSFER = "The transfer to this PC"
VERIFY = "The check of the saved files on this PC"
CHECK_AGAIN = "The second check of the machine"
RECHECK_STEP = "The last look at the files on the machine"
PUBLISH = "Writing the save on this PC"
SYNC_MANIFEST = "The last sync of the save to the disk"


class Progress:
    """Where a save is: for the one sentence that a user reads when a step does not end."""

    def __init__(self):
        self.step, self.since, self.dest, self.manifest, self.published = WAIT, time.monotonic(), None, None, False

    def at(self, step):
        self.step, self.since = step, time.monotonic()

    def saved(self):
        """(a sentence, bytes that are here already, bytes in all)."""
        if self.published:
            return f"The new manifest is in {self.dest}, but the disk did not confirm it", None, None
        before = self.dest and (self.dest / "manifest.json").exists()
        earlier = f". The earlier save in {self.dest} is as it was" if before else ""
        if self.manifest is None:
            return "Nothing of this save is on this PC yet" + earlier, 0, None
        have = whole = 0
        for item in {row["sha256"]: row for row in artifacts(self.manifest)}.values():
            whole += item["bytes"]
            if self.here(item["sha256"], item["bytes"]):
                have += item["bytes"]
                continue
            for number, block in enumerate(item["blocks"]):
                size = min(save_collect.BLOCK, item["bytes"] - number * save_collect.BLOCK)
                have += size if self.here(block, size) else 0
        text = f"Nothing of the {size_text(whole)} is on this PC yet"
        if have:
            text = f"{size_text(have)} of {size_text(whole)} are on this PC and are not sent again, but the save is not complete"
        return text + earlier, have, whole

    def here(self, name, size):
        try:
            return complete(self.dest / "objects" / name, size)
        except OSError:
            return False


def slow(exc):
    """If a step ran into a time limit: ours, that of a command or that of a transfer."""
    return isinstance(exc, (subprocess.TimeoutExpired, TimeoutError, TimeoutException)) or str(exc).startswith(
        ("Save time limit reached", "Save transfer time limit reached")
    )


def not_ended(manager, lease, directory, progress, exc, retiring, *, skip_copy=False, credentials=False):
    """The report of a step that took too long or whose command failed. No word of the program behind it."""
    from .owned_compute import _display_command

    waited = max(1, round(time.monotonic() - progress.since))
    after = f"after {waited:,} second{'s' if waited > 1 else ''}"
    if not slow(exc):
        what = f"failed {after}. {said(exc)}"
    elif "stopped making progress" in str(exc):
        what = f"stopped making progress and was ended {after}."
    else:
        what = f"took too long and was ended {after}."
    text, have, whole = progress.saved()
    argv = repeat_argv(manager, lease, directory, retiring, skip_copy=skip_copy, credentials=credentials)
    again = f"Run {_display_command(argv)['action']} again."
    return dict(
        state="failed",
        reason="save_step_timeout" if slow(exc) else "save_step_failed",
        step=progress.step,
        waited_s=waited,
        saved=dict(bytes=have, of=whole),
        detail=f"{progress.step} {what} {text}. {lease} keeps running.",
        handle=lease,
        recovery=again,
        next_argv=argv,
    )


def save(
    manager, lease, directory=None, *, credentials=False, skip_copy=False, for_retirement=False, allow_job_loss=False
):
    from .compute_fleet_end import holdings
    from .errors import BridgeError

    route_reset = _export_route.set(None)
    marks = [("start", time.monotonic())]
    look, progress = ThreadPoolExecutor(1), Progress()

    def done(phase):
        marks.append((phase, time.monotonic()))

    try:
        worker = resolve_handle(manager, lease)
        dest = Path(directory or manager.home / ".dot_bridge" / "saves" / worker).expanduser().absolute()
        make_directory(dest, mode=0o700, parents=True, exist_ok=True)
        require(not dest.is_symlink(), "Choose a private save directory.")
        progress.dest = dest
        say("Waiting for the save directory and lease.")
        with ExitStack() as locks:
            progress.at(WAIT)
            locks.enter_context(FileLock(str(dest / ".save.lock"), timeout=1))
            progress.at(LEASE_LOCK)
            locks.enter_context(save_operation(manager, worker))
            deadline = time.monotonic() + SECONDS
            row = manager.record(worker)
            require(row and row.get("state") == "running", "Save requires a running lease.")
            check_row(manager, worker, row)
            job_generation = row["compute"].get("job_generation")
            marker = dest / ".lease"
            identity_dir = dest / (".lease-" + worker)
            if marker.exists():  # Previous saves used a regular file containing the handle.
                require(marker.read_bytes() == worker.encode(), "This directory holds another lease.")
            elif not identity_dir.is_dir():
                require(all(p.name == ".save.lock" for p in dest.iterdir()), "Choose an empty save directory.")
                require(
                    restrict_to_owner(dest),
                    f"Cannot protect save directory {dest}. Choose an empty folder on a filesystem that supports owner-only permissions.",
                )
                make_directory(identity_dir, mode=0o700)
            private_history = dest / ".includes-credentials"
            require(
                credentials or not (private_history.exists() or marker.exists()),
                "This directory may already contain credentials. Choose a new directory for an excluded save.",
            )
            if credentials:
                require(
                    restrict_to_owner(dest),
                    f"Cannot protect save directory {dest}. Choose an empty folder on a filesystem that supports owner-only permissions.",
                )
                for child in (dest / "objects", dest / "recipes"):
                    require(
                        not child.exists() or not shared(child), "Credential save needs private payload directories."
                    )
                private_history.touch(mode=0o600, exist_ok=True)
            done("waiting")
            say("Checking the lease.")
            progress.at(CHECK)
            asked = time.monotonic(), time.time()  # From before the check, so that its own time counts.
            check_machine(manager, worker, row)
            done("lease check")
            objects = dest / "objects"
            make_directory(objects, mode=0o700, exist_ok=True)
            require(not objects.is_symlink(), "Invalid object directory.")
            token = secrets.token_hex(16)
            remote = "/tmp/dot-bridge-save-" + token
            retirement = {}
            outputs = [] if skip_copy else row["compute"].get("outputs", ["outputs"])
            from .guest_kit.trust import LINK_PROGRAM

            ours = dict(
                certificate=row["compute"].get("guest_ca_sha256"), link=hashlib.sha256(LINK_PROGRAM).hexdigest()
            )
            packed = base64.b64encode(zlib.compress(collector().encode(), 1)).decode("ascii")
            program = (
                f"import base64,zlib\nexec(zlib.decompress(base64.b64decode('{packed}')))"
                + "\nOURS.update("
                + repr(ours)
                + ")"
            )
            program += (
                "\nprepare(Path("
                + repr(remote)
                + "), "
                + repr(questions_of_the_look())
                + ", "
                + repr(credentials)
                + ")"
            )

            def fetch(name, size):
                deadline = time.monotonic() + SECONDS
                return read_part(manager, worker, row, remote + "/" + name, size, deadline=deadline)

            try:
                say("Collecting files and Git history.")
                progress.at(COLLECT)
                others = look.submit(holdings, manager, row)
                response = run_in_target(
                    manager,
                    row,
                    ["python3", "-IB", "-c", program, json.dumps(outputs), str(LOOK_S), worker],
                    timeout_ms=int(seconds(deadline) * 1000),
                    output_bytes_cap=192 * 1024,
                    deadline=deadline,
                )
                require(
                    NOT_WHOLE not in (response.get("stderr") or ""),
                    "The program for the save did not arrive whole. The usual cause is a command such as read or cat in "
                    "~/.bashrc on the machine, which reads the input of every login. Let that file return at once without "
                    "a terminal, for example with [ -t 0 ] || return in its first line, and repeat the save.",
                )
                require(response.get("exit_code") == 0, "The lease could not finish collecting its work.")
                receipt = json.loads(response["stdout"])
                size = receipt["bytes"]
                require(
                    type(size) is not int or size <= INVENTORY_BYTES,
                    f"This machine has too many files for one save: the list alone has {size_text(size)}, and the limit is "
                    f"{size_text(INVENTORY_BYTES)}. Nothing was saved. Pack folders with very many small files into one "
                    "archive, delete the folders, and repeat the save.",
                )
                require(
                    type(size) is int and 0 < size <= INVENTORY_BYTES and DIGEST.fullmatch(receipt["sha256"]),
                    "Invalid inventory.",
                )
                inventory, packed = receipt.get("inventory"), receipt.get("packed")
                require(
                    all(text is None or isinstance(text, str) for text in (inventory, packed)), "Invalid inventory."
                )
                if inventory is not None:
                    data = inventory.encode("ascii")
                elif packed is not None:
                    data = zlib.decompressobj().decompress(base64.b64decode(packed, validate=True), size + 1)
                else:
                    data = fetch("manifest", size)
                data = checked(data, size, receipt["sha256"])
                manifest = json.loads(data)
                require(manifest["version"] == 1 and isinstance(manifest["skipped"], list), "Invalid inventory format.")
                for item in manifest["skipped"]:
                    require(
                        isinstance(item["path"], str)
                        and isinstance(item["reason"], str)
                        and type(item["partial"]) is bool
                        and all(type(item.get(key, 0)) is int and item.get(key, 0) >= 0 for key in ("files", "bytes")),
                        "Invalid exclusion.",
                    )
                rows = beside(*others.result(), manifest)
                manifest["skipped"] += rows
                running = [row["path"].removeprefix("job ") for row in rows if row["path"].startswith("job ")]
                if running and for_retirement and not allow_job_loss:
                    for item in rows:
                        item["partial"] |= item["path"].startswith("job ")
                elif running and for_retirement:
                    say(f"Still running, and ended with the machine: job {', '.join(map(printable, running))}")
                done("look and collect")
                credential_policy = (
                    "Credential-like files included. File contents and Git history may contain secrets."
                    if credentials
                    else "Credential screening uses filename patterns. File contents and Git history may contain secrets."
                )
                from .save_stream import reader

                route = _export_route.get()
                if route not in ("tailnet", "portal"):
                    route = next((r for r in ("tailnet", "portal") if compute_route(row, r)), None)

                def batch(requests):
                    return reader(manager, worker, row, route, remote, requests)

                progress.at(TRANSFER)
                progress.manifest = manifest
                say("Checking local objects for reusable bytes.")
                download(manifest, objects, fetch, batch if route else None)
                progress.at(VERIFY)
                try:
                    verify_repos(manifest, objects)
                except subprocess.CalledProcessError as exc:
                    raise ValueError(
                        f"Local Git verification failed (exit {exc.returncode}). Check the source repository with git fsck and the Git version on this PC."
                    ) from exc
                done("transfer")
                progress.at(CHECK_AGAIN)
                if not still_proven(manager, worker, row, asked):
                    check_machine(manager, worker, row)
                done("second lease check")
                deadline = time.monotonic() + SECONDS
                keep_check = for_retirement and not any(item["partial"] for item in manifest["skipped"])
                say("Rechecking the source files.")
                progress.at(RECHECK_STEP)
                digest, changed = recheck(manager, row, remote + "/observed", keep_check, deadline)
                told = {(row["path"], row["partial"]) for row in manifest["skipped"]}  # A torn file is named already.
                manifest["skipped"] += [row for row in changed if (row["path"], row["partial"]) not in told]
                keep_check = digest is not None
                done("recheck")
                progress.at(PUBLISH)
                partial = any(item["partial"] for item in manifest["skipped"])
                omissions = dict(Counter(item["reason"] for item in manifest["skipped"]))
                manifest.update(credential_policy=credential_policy, omissions=omissions)
                data = json.dumps(manifest, sort_keys=True).encode()
                data, snapshot = prepare_restore(dest, manifest, data, atomic)
                done("recipe")
                say("Publishing the verified save manifest.")
                sync_directory(objects)
                sync_directory(dest)
                sync_directory(dest.parent)
                atomic(dest / "manifest.json", data)
                progress.published = True
                progress.at(SYNC_MANIFEST)
                sync_directory(dest)
                if keep_check:
                    retirement["saved_source"] = {"token": token, "sha256": digest}
                    if job_generation is not None:
                        retirement["saved_source"]["job_generation"] = job_generation
                    if allow_job_loss:
                        retirement["saved_source"]["allow_ssh_loss"] = True
                done("publish")
            finally:
                with suppress(Exception):
                    run_in_target(
                        manager,
                        row,
                        [
                            "rm",
                            "-rf",
                            "--",
                            remote,
                            *([remote + ".check"] if for_retirement and not retirement else []),
                        ],
                        timeout_ms=5000,
                    )
        excluded, more = by_folder(manifest), {}
        if again := [row for row in excluded if row["reason"] == save_rules.AGAIN and row.get("bytes")]:
            again.sort(key=lambda row: -row["bytes"])
            texts = [f"{size_text(row['bytes'])} in {printable(row['path'])}" for row in again[:3]]
            others = f", and {len(again) - 3} more in the receipt" if len(again) > 3 else ""
            say(f"Not saved, can be made again: {', '.join(texts)}{others}")
        for reason in dict.fromkeys(
            row["reason"] for row in excluded if "only --include-credentials saves them" in row["reason"]
        ):
            count = sum(row.get("files", 1) for row in excluded if row["reason"] == reason)
            say(f"Not saved: {count:,} {printable(reason)}.")
        if partial:
            more["detail"], more["next_argv"] = go_on(
                manager, lease, directory, excluded, for_retirement, skip_copy=skip_copy, credentials=credentials
            )
            say(more["detail"])
        return dict(
            **retirement,
            **more,
            state="partial" if partial else "saved_with_exclusions" if omissions else "saved",
            omissions=omissions,
            excluded=excluded,
            credential_policy=credential_policy,
            handle=worker,
            path=str(dest),
            manifest=str(dest / "manifest.json"),
            restore_argv=[str(dest / "restore.sh"), "EMPTY_DIRECTORY", snapshot],
            snapshot_manifest=str(dest / "recipes" / snapshot / "manifest.json"),
            skipped=len(manifest["skipped"]),
            seconds={
                **{name: round(at - before, 1) for (_, before), (name, at) in zip(marks, marks[1:])},
                "on the machine": receipt.get("seconds"),
            },
        ), 2 if partial else 0
    except (BridgeError, OSError, TransportError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        if slow(exc) or isinstance(exc, subprocess.SubprocessError):
            report = not_ended(
                manager, lease, directory, progress, exc, for_retirement, skip_copy=skip_copy, credentials=credentials
            )
            if isinstance(exc, Timeout) and progress.step in (WAIT, LEASE_LOCK):
                from .compute_record import LeaseBusy, describe

                if isinstance(exc, LeaseBusy):  # Also without a note: its holder can end before it writes one.
                    report["detail"] += f" The lease is busy: {describe(exc.work)}."
                report["recovery"] = "Wait for the end of what holds the lock. " + report["recovery"]
            say(f"{report['detail']} {report['recovery']}")
            return report, 1
        recovery = (
            "Repeat the save after correcting the reported problem. Keep the lease until you have a verified save. "
            "If verification fails again, copy the needed files with compute copy."
        )
        report = dict(state="failed", detail=said(exc), handle=lease, recovery=recovery)
        if isinstance(exc, BridgeError):
            report["reason"] = exc.code
            if exc.code == NO_ACTIVE_RECORD:
                from .compute_admission import prefix
                from .owned_compute import _display_command

                report["next_argv"] = [*prefix(manager), "list", "--offline"]
                report["recovery"] = f"Check the lease name with {_display_command(report['next_argv'])['action']}."
        return report, 1
    finally:
        look.shutdown(wait=False)
        _export_route.reset(route_reset)


def check_before_discard(manager, worker, row):
    """Recheck the original inventory after the final output copy, including on a later reap."""
    from .errors import BridgeError

    member = row["compute"]
    source = member["saved_source"]
    paths = []
    path = None
    try:
        require(isinstance(source, dict), "Invalid saved source reference.")
        if "replacement" in source:
            from .compute_replace_end import before_discard

            before_discard(manager, worker, row, source["replacement"])
            return
        token, digest = source["token"], source["sha256"]
        require(re.fullmatch(r"[0-9a-f]{32}", token) and DIGEST.fullmatch(digest), "Invalid saved source reference.")
        path = "/tmp/dot-bridge-save-" + token + ".check/observed"
        deadline = time.monotonic() + SECONDS
        reply = run_in_target(
            manager,
            row,
            ["python3", "-IB", "-c", RECHECK, path, digest],
            deadline=deadline,
            timeout_ms=SECONDS * 1000,
        )
        if reply.get("exit_code") == 0:
            require(reply.get("stdout", "").strip() == digest, "Missing final source confirmation.")
            return
        if reply.get("exit_code") == 1:
            result = json.loads(reply["stdout"])
            if isinstance(result, dict):
                size = result["bytes"]
                require(
                    type(size) is int and 0 < size <= save_collect.FILE_LIMIT, "Change list exceeds the read limit."
                )
                data = read_part(manager, worker, row, path + ".changes", size, deadline=deadline)
                result = json.loads(checked(data, size, result["sha256"]))
            require(
                isinstance(result, list) and result and all(isinstance(p, str) for p in result), "Invalid change list."
            )
            paths = result
        raise ValueError("Source changed or could not be verified.")
    except (BridgeError, TransportError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        if "discard_revision" in row:
            raise BridgeError(
                f"An earlier discard was dispatched. Its outcome is uncertain. Check dot_bridge compute status {worker} before any further action.",
                code="saved_discard_unconfirmed",
                details={"changed_paths": paths},
            ) from exc
        # Cancel the durable intent as well. A later reap must not discard this lease from a stale final copy.
        row["state"] = "running"
        for key in (
            "saved_source",
            "allow_ssh_loss",
            "closing_ssh_planes",
            "final_copy",
            "skip_final_copy",
            "incomplete_copy",
            "final_copy_failures",
            "final_copy_first_failure",
        ):
            member.pop(key, None)
        if isinstance(source, dict) and "replacement" in source:
            from .compute_draft import REPLACEMENT_SOURCE, SCHEMA

            member["schema"] = REPLACEMENT_SOURCE if member.get("replacement_access") else SCHEMA
        manager._store(worker, row, cancel_saved_retirement=source)
        if isinstance(source, dict) and "replacement" in source:
            target = source["replacement"].get("target") or worker
            retained = source["replacement"].get("retained") is True
            option = " --end-old" if retained else ""
            changed = isinstance(exc, BridgeError) and exc.code == "saved_source_changed"
            detail = (
                "Files changed after the verified replacement copy."
                if changed
                else "The replacement copy or shutdown checks could not be verified."
            )
            if retained and changed and exc.details.get("changed_paths"):
                paths = exc.details["changed_paths"]
                # The end cuts a long message. Few names keep the sentences after them, which say how to go on.
                more = exc.details.get("changed_more", 0) + max(0, len(paths) - 3)
                detail = "Changed on the previous machine: " + ", ".join(map(printable, paths[:3]))
                detail += f" and {more} more." if more else "."
            raise BridgeError(
                f"{detail} Retirement was cancelled. The previous machine is unchanged. Repeat dot_bridge compute replace {target}{option} --yes.",
                code="saved_source_changed" if changed else "saved_source_unverified",
                details={
                    "changed_paths": paths,
                    "replacement_target": target,
                    **({"end_old": True} if retained else {}),
                },
            ) from exc
        if path is not None:
            with suppress(Exception):
                run_in_target(manager, row, ["rm", "-rf", "--", path.rsplit("/", 1)[0]], timeout_ms=5000)
        raise BridgeError(
            "Files changed since the save. Retirement cancelled. Repeat the save."
            if paths
            else "Could not verify the saved files. Retirement cancelled. Repeat the save.",
            code="saved_source_changed" if paths else "saved_source_unverified",
            details={"changed_paths": paths},
        ) from exc
