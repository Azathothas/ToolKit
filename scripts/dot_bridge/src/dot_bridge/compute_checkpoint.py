"""Verified output checkpoints for one receipt-bound draft."""

import base64
import hashlib
import json
import math
import os
import re
import secrets
import subprocess
import tempfile
import time
import zipfile
import zlib
from contextvars import ContextVar

from .compute_exchange import host_command
from . import compute_checkpoint_guest
from .compute_draft import local, proof, require
from .compute_record import CUT, HandedOver, boundary
from .distribution import resource
from .errors import BridgeError, CommandTooLong
from .fileio import restrict_to_owner
from .result_files import _check_conflicts, check_relative, pinned_parent


def paths(values):
    require(isinstance(values, list) and values, "Declare at least one output path.")
    result = []
    spellings = {}
    for name in values:
        normalized = "/".join(check_relative(name))
        require(normalized == name, "Use workspace-relative POSIX output paths.")
        components = normalized.split("/")
        for index in range(1, len(components) + 1):
            spelling = "/".join(components[:index])
            require(spellings.setdefault(spelling.casefold(), spelling) == spelling, "Aliased output names.")
        result.append(normalized)
    _check_conflicts([(name, "output") for name in result])
    return result


def verify_archive(source, declared, count):
    source.seek(0)
    with zipfile.ZipFile(source) as archive:
        names = archive.namelist()
        require(len(names) == count, "Incomplete checkpoint inventory.")
        if names:
            paths(names)
        for item in archive.infolist():
            require(
                item.orig_filename == item.filename
                and item.compress_type == zipfile.ZIP_STORED
                and item.compress_size == item.file_size
                and any(item.filename == p or item.filename.startswith(p + "/") for p in declared),
                "Invalid checkpoint archive member.",
            )
        require(archive.testzip() is None, "Damaged checkpoint archive.")
    source.seek(0)


def incomplete_final_copy(manager, worker, row, *, reason="guest_deleted", detail=None):
    """Keep a local receipt even when cleanup removes the last lease registry row."""
    compute = row["compute"]
    receipt = {"reason": reason, "final_copy": False, "last_verified": compute.get("checkpoint")}
    if detail:
        receipt["detail"] = detail
    home = manager.home.absolute()
    with pinned_parent(
        home, [".dot_bridge", "compute-output", worker, compute["generation"]], home.lstat(), create=True
    ) as directory:
        require(
            restrict_to_owner(directory.path),
            f"Cannot protect the checkpoint directory {directory.path.relative_to(home)} in the selected profile. "
            "Give this folder owner-only permissions and retry.",
        )
        with directory.stage("retirement.json", json.dumps(receipt, sort_keys=True).encode(), overwrite=True) as (
            publish,
            _,
        ):
            local(manager, worker, row, retiring=True)
            publish()
    return receipt


def refused(message, reply):
    """The machine answered and did not hand out the files. `returncode` tells it from a transfer that failed."""
    failure = BridgeError(message, code="environment_unverified")
    failure.returncode = reply.get("exit_code")
    return failure


def verified_final_copy(manager, worker, row):
    compute = row["compute"]
    receipt = compute.get("checkpoint")
    if compute.get("final_copy") is not True or not isinstance(receipt, dict):
        return False
    home = manager.home.absolute()
    dirs = [".dot_bridge", "compute-output", worker, compute["generation"]]
    try:
        with pinned_parent(home, dirs, home.lstat()) as dest:
            for leaf in ("checkpoint-0.zip", "checkpoint-1.zip"):
                if str(dest.path / leaf) != receipt.get("path"):
                    continue
                info = dest.inspect(leaf)
                with os.fdopen(dest.open_file(leaf), "rb") as stream:
                    dest.verify_file(leaf, stream.fileno(), info, single_link=True)
                    if info.st_size != receipt.get("bytes"):
                        return False
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    dest.verify_file(leaf, stream.fileno(), info, single_link=True)
                    return digest == receipt.get("sha256")
    except FileNotFoundError:
        return False
    return False


READ_RANGE = """
import base64,os,stat,sys
path,offset,count,size=sys.argv[1:]
fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
with os.fdopen(fd,"rb") as source:
    info=os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != int(size):
        raise ValueError("checkpoint part changed")
    source.seek(int(offset))
    sys.stdout.buffer.write(base64.b64encode(source.read(int(count))))
"""


_export_route = ContextVar("guest_export_route", default=None)
HOME_PROBE = ["sh", "-c", 'printf %s "$HOME"']


WINDOWS_COMMAND = 32_767  # Characters of one command, with the program name and the options of ssh.


NOT_WHOLE = "dot-bridge: the program did not arrive whole"
LONG_PROGRAM = (
    "import sys,zlib;d=zlib.decompressobj();s=b''\n"
    "try:s=d.decompress(sys.stdin.buffer.read())\n"
    "except zlib.error:pass\n"
    f"if not d.eof:sys.exit({NOT_WHOLE!r})\n"
    "exec(s)"
)


def through_ssh(argv, windows):
    """(the command, its input) for ssh. A long program goes through the input, as the blocks of a save do: a command of
    Windows has a limit, and the input has none."""
    data = None
    if argv[:3] == ["python3", "-IB", "-c"] and len(argv[3]) > 8000:
        data = zlib.compress(argv[3].encode())
        argv = [*argv[:3], LONG_PROGRAM, *argv[4:]]
    length = len(subprocess.list2cmdline(argv)) + 2000
    if windows and length > WINDOWS_COMMAND:
        raise CommandTooLong(
            f"This makes a command of about {length:,} characters, and Windows starts at most {WINDOWS_COMMAND:,}. "
            "Nothing was sent. Run it in WSL, or on Linux or macOS."
        )
    return argv, data


def run_in_target(manager, row, argv, *, deadline=None, **kwargs):
    member = row["compute"]
    guest = "guest_options" in member
    from .compute_admission import FAILURES, issue, record_failure, unavailable, withdraw
    from .compute_guest import direct
    from .compute_session import ssh, ticket

    alternatives = ("tailnet", "portal") if guest else ("portal",)
    routes = ["exec", *(route for route in alternatives if member.get("routes", {}).get(route, {}).get("ok"))]
    preferred = _export_route.get()
    if preferred in routes:
        routes.remove(preferred)
        routes.insert(0, preferred)
    for index, route in enumerate(routes):
        if deadline is not None:
            left = int((deadline - time.monotonic()) * 1000)
            require(left > 0, "Save transfer time limit reached.")
            kwargs["timeout_ms"] = min(kwargs.get("timeout_ms", left), left)
        try:
            if route == "exec":
                if guest:
                    reply = direct(manager, row, argv, **kwargs)
                else:
                    reply = host_command(manager, row, argv, **kwargs)
            else:
                worker = member["generation"]
                local(manager, worker, row, retiring=True)
                token = issue(member, "export") if route == "portal" else None
                if token:
                    manager._store(worker, row)
                try:
                    with ticket(token):
                        command, data = through_ssh(argv, os.name == "nt")
                        result = ssh(
                            manager,
                            worker,
                            row,
                            route,
                            command,
                            capture_output=True,
                            timeout=kwargs.get("timeout_ms", 60000) / 1000,
                            **({} if data is None else {"input": data}),
                        )
                finally:
                    if token:
                        local(manager, worker, row, retiring=True)
                        withdraw(member, "export")
                        manager._store(worker, row)
                reply = dict(
                    exit_code=result.returncode,
                    stdout=result.stdout.decode("utf8"),
                    stderr=(getattr(result, "stderr", b"") or b"").decode("utf8", "replace"),
                )
            if reply.get("exit_code") == 255 and any(
                reason in reply.get("stderr", "").lower()
                for reason in (
                    "connection refused",
                    "connection timed out",
                    "no route to host",
                    "connection reset",
                    "502 bad gateway",
                    "connection closed",
                )
            ):
                raise ConnectionError("Checkpoint connection lost.")
            _export_route.set(route)
            return reply
        except FAILURES as exc:
            if "admission" in member:
                record_failure(manager, member["generation"], row, exc)
            if index == len(routes) - 1 or not unavailable(exc):
                raise


def machine_proof(manager, worker, row):
    """The machine runs and is ours. The last copy of a lease that ends needs no unchanged configuration."""
    proof(manager, worker, row, running=True, ending=row.get("state") == "cleanup_pending")


def may_end(row):
    """Between two parts: a restart of the guest waits. The last verified copy stays as it is, `finally` takes the
    parts out of the guest, and the next copy begins with the files as they are then. Never the last copy of a lease
    that ends: nobody may be able to make another one."""
    from .compute_lifecycle import checkpoint_margin

    if row.get("state") == "running" and row["compute"].get("grant", 0) > time.time() + checkpoint_margin(row):
        boundary(CUT)


def read_part(manager, worker, row, path, size, *, deadline=None):
    def remaining(default):
        if deadline is None:
            return default
        seconds = deadline - time.monotonic()
        require(seconds > 0, "Save transfer time limit reached.")
        return min(default, seconds)

    if "guest_options" not in row["compute"]:
        from .compute_admission import FAILURES, unavailable

        try:
            options = {"timeout": remaining(120)} if deadline is not None else {}
            return manager.service.read_file(row["environment_id"], path, **options)
        except FAILURES as exc:
            if not unavailable(exc):
                raise
    # Revalidate the lease before trying the independent exec transport. Its output cap
    # covers one base64 range. The original inventory and archive SHA-256 still govern publication.
    machine_proof(manager, worker, row)
    result = bytearray()
    while len(result) < size:
        may_end(row)
        length = min(192 * 1024, size - len(result))
        reply = run_in_target(
            manager,
            row,
            ["python3", "-IB", "-c", READ_RANGE, path, str(len(result)), str(length), str(size)],
            output_bytes_cap=4 * ((length + 2) // 3) + 256,
            timeout_ms=max(1, int(remaining(45) * 1000)),
            **({"deadline": deadline} if deadline is not None else {}),
        )
        require(reply.get("exit_code") == 0, "Checkpoint range read failed.")
        chunk = base64.b64decode(reply["stdout"], validate=True)
        require(len(chunk) == length, "Incomplete checkpoint range.")
        result.extend(chunk)
    return bytes(result)


def check_machine(manager, worker, row, salvage=False):
    """Prove the machine before its files count. `salvage` reads a replaced machine of the same environment. The final
    copy of a retired lease needs the machine with its files, but not its admitted boot or SSH server."""
    from .compute_admission import FAILURES, record_failure, replaced_error
    from .compute_session import identity, same_files

    member = row["compute"]
    if member.get("replaced") and not salvage:
        raise replaced_error(member)
    try:
        machine_proof(manager, worker, row)
        if member.get("ssh") and not salvage:
            if row.get("state") == "cleanup_pending":
                same_files(manager, worker, row)
            else:
                identity(manager, row)
    except FAILURES as exc:
        if "admission" in member:
            record_failure(manager, worker, row, exc)
        raise


def copy_outputs(manager, worker, row, *, salvage=False):
    reset = _export_route.set(None)
    try:
        return _copy_outputs(manager, worker, row, salvage)
    finally:
        _export_route.reset(reset)


def cached_part(cache, index, expected, fetch, hashes):
    """A partial transfer can resume only verified blocks of the same immutable archive."""
    leaf = f"part-{index}"
    if index < len(hashes):
        try:
            info = cache.inspect(leaf)
            with os.fdopen(cache.open_file(leaf), "rb") as stream:
                cache.verify_file(leaf, stream.fileno(), info, single_link=True)
                block = stream.read(expected + 1)
                cache.verify_file(leaf, stream.fileno(), info, single_link=True)
            if len(block) == expected and hashlib.sha256(block).hexdigest() == hashes[index]:
                return block
        except FileNotFoundError:
            pass
    block = fetch()
    require(len(block) == expected, "Incomplete checkpoint transfer.")
    with cache.stage(leaf, block, overwrite=True) as (publish, _):
        publish()
    return block


def clear_parts(cache):
    cache.verify()
    for entry in cache.path.iterdir():
        if re.fullmatch(r"part-[0-9]+", entry.name):
            cache.verify()
            if os.name == "nt":
                entry.unlink()
            else:
                os.unlink(entry.name, dir_fd=cache.fd)


def _copy_outputs(manager, worker, row, salvage):
    compute = row["compute"]
    declared = paths(compute.get("outputs", ["outputs"]))
    check_machine(manager, worker, row, salvage)
    boundary()  # The last one: a copy that has begun ends first.
    token = secrets.token_hex(16)
    from .compute_admission import authority_check
    from .compute_session import LEASE_DIR, guest_home, require_no_platform_state

    with authority_check(manager, worker, row):
        guest = "guest_options" in compute
        if guest or compute.get("routes", {}).get("portal", {}).get("ok"):
            options = {} if guest else {"cwd": "/tmp", "timeout_ms": 45000, "output_bytes_cap": 8192}
            observed = run_in_target(manager, row, HOME_PROBE, **options)
            if observed.get("exit_code") != 0:
                raise refused("Guest home directory unverified.", observed)
            home = observed["stdout"].strip()
            pattern = r"/home/[a-z_][a-z0-9_-]*" if guest else r"/[A-Za-z0-9_/-]+"
            require(re.fullmatch(pattern, home) and ".." not in home, "Guest home directory unverified.")
        else:
            home = guest_home(manager, row)
        remote = f"{home}/{LEASE_DIR}/{worker}/checkpoint-{token}"
    require_no_platform_state(remote)
    script = resource("guest_kit/checkpoint.py").read_text(encoding="utf8")
    started = time.monotonic()
    home = manager.home.absolute()
    dirs = [".dot_bridge", "compute-output", worker, compute["generation"]]
    with pinned_parent(home, dirs, home.lstat(), create=True) as dest:
        dest.verify()
        require(
            restrict_to_owner(dest.path),
            f"Cannot protect the checkpoint directory {dest.path.relative_to(home)} in the selected profile. "
            "Give this folder owner-only permissions and retry.",
        )
        require_no_platform_state(script, token, worker)
        with authority_check(manager, worker, row):
            reply = run_in_target(
                manager, row, ["python3", "-I", "-c", script, token, json.dumps(declared), worker], timeout_ms=180_000
            )
        if reply.get("exit_code") != 0:
            raise refused("Guest checkpoint collection failed.", reply)
        try:
            info = json.loads(reply["stdout"])
            size = info["bytes"]
            require(
                type(size) is int
                and size >= 22
                and type(info["files"]) is int
                and info["files"] >= 0
                and re.fullmatch("[0-9a-f]{64}", info["sha256"]),
                "Invalid checkpoint receipt.",
            )
            previous = (compute.get("checkpoint") or {}).get("path")
            leaf = "checkpoint-1.zip" if previous == str(dest.path / "checkpoint-0.zip") else "checkpoint-0.zip"
            digest = hashlib.sha256()
            part = compute_checkpoint_guest.PART
            from contextlib import nullcontext

            resumable = "guest_options" in compute
            cache_dir = (
                pinned_parent(home, [*dirs, "transfer"], home.lstat(), create=True) if resumable else nullcontext()
            )
            with cache_dir as cache, tempfile.TemporaryFile(dir=dest.path) as stage:
                progress = compute.get("copy_progress") or {}
                if cache and progress.get("archive") != info["sha256"]:
                    clear_parts(cache)
                    progress = {"archive": info["sha256"], "hashes": []}
                    compute["copy_progress"] = progress
                    manager._store(worker, row)
                for index in range(math.ceil(size / part)):
                    expected = min(part, size - part * index)
                    may_end(row)

                    def fetch(index=index, expected=expected):
                        with authority_check(manager, worker, row):
                            return read_part(manager, worker, row, remote + "/" + str(index), expected)

                    block = cached_part(cache, index, expected, fetch, progress["hashes"]) if cache else fetch()
                    if cache and index == len(progress["hashes"]):
                        progress["hashes"].append(hashlib.sha256(block).hexdigest())
                        manager._store(worker, row)
                    require(len(block) == expected, "Incomplete checkpoint transfer.")
                    stage.write(block)
                    digest.update(block)
                require(digest.hexdigest() == info["sha256"], "Checkpoint SHA-256 mismatch.")
                verify_archive(stage, declared, info["files"])
                check_machine(manager, worker, row, salvage)
                with dest.stage(leaf, stage, overwrite=True) as (publish, _):
                    may_end(row)
                    local(manager, worker, row)
                    publish()
                if cache:
                    clear_parts(cache)
                    compute.pop("copy_progress", None)
                    manager._store(worker, row)
            receipt = dict(
                sha256=info["sha256"],
                files=info["files"],
                bytes=size,
                path=str(dest.path / leaf),
                outputs=declared,
                verified_at=time.time(),
                duration_seconds=time.monotonic() - started,
            )
        except HandedOver:
            # Only a real interruption after the archive started counts, never a request that arrived too late.
            if "copy_progress" in compute:
                compute["copy_progress"]["interrupted"] = True
                manager._store(worker, row)
            raise
        except (ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
            raise BridgeError("Invalid checkpoint payload.", code="environment_unverified") from exc
        finally:
            # This directory is created exclusively by the successful guest call above.
            from .compute_admission import FAILURES

            try:
                if compute.get("replaced") and not salvage:
                    raise BridgeError("Checkpoint machine replaced.", code="environment_replaced")
                with authority_check(manager, worker, row):
                    removed = run_in_target(manager, row, ["rm", "-rf", "--", remote], timeout_ms=20_000)
                cleaned = removed.get("exit_code") == 0
            except FAILURES as exc:
                from .compute_admission import unavailable

                if not unavailable(exc):
                    raise
                cleaned = False
        if not cleaned:
            receipt["staging_cleanup"] = "unconfirmed"
        return receipt
