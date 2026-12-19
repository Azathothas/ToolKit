"""Verified output checkpoints for one receipt-bound draft."""

import hashlib
import json
import math
import os
import re
import secrets
import tempfile
import time
import zipfile

from . import compute_checkpoint_guest
from .compute_draft import local, proof, require
from .distribution import resource
from .errors import BridgeError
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


def check_machine(manager, worker, row):
    from .compute_admission import FAILURES, record_failure, replaced_error
    from .compute_session import identity

    member = row["compute"]
    if member.get("replaced"):
        raise replaced_error(member)
    try:
        proof(manager, worker, row, running=True)
        if member.get("ssh"):
            identity(manager, row)
    except FAILURES as exc:
        if "admission" in member:
            record_failure(manager, worker, row, exc)
        raise


def copy_outputs(manager, worker, row):
    compute = row["compute"]
    declared = paths(compute.get("outputs", ["outputs"]))
    check_machine(manager, worker, row)
    env = row["environment_id"]
    token = secrets.token_hex(16)
    from .compute_admission import authority_check
    from .compute_session import LEASE_DIR, guest_home, require_no_platform_state

    with authority_check(manager, worker, row):
        remote = f"{guest_home(manager, row)}/{LEASE_DIR}/{worker}/checkpoint-{token}"
    require_no_platform_state(remote)
    script = resource("guest_kit/checkpoint.py").read_text(encoding="utf8")
    started = time.monotonic()
    home = manager.home.absolute()
    dirs = [".dot_bridge", "compute-output", worker, compute["generation"]]
    with pinned_parent(home, dirs, home.lstat(), create=True) as dest:
        dest.verify()
        require(restrict_to_owner(dest.path), "Cannot protect checkpoint directory.")
        require_no_platform_state(script, token, worker)
        with authority_check(manager, worker, row):
            reply = manager.service.execute(
                env, ["python3", "-I", "-c", script, token, json.dumps(declared), worker], timeout_ms=180_000
            )
        require(reply.get("exit_code") == 0, "Guest checkpoint collection failed.")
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
            with tempfile.TemporaryFile(dir=dest.path) as stage:
                for index in range(math.ceil(size / part)):
                    with authority_check(manager, worker, row):
                        block = manager.service.read_file(env, remote + "/" + str(index))
                    require(len(block) == min(part, size - part * index), "Incomplete checkpoint transfer.")
                    stage.write(block)
                    digest.update(block)
                require(digest.hexdigest() == info["sha256"], "Checkpoint SHA-256 mismatch.")
                verify_archive(stage, declared, info["files"])
                check_machine(manager, worker, row)
                with dest.stage(leaf, stage, overwrite=True) as (publish, _):
                    local(manager, worker, row)
                    publish()
            return dict(
                sha256=info["sha256"],
                files=info["files"],
                bytes=size,
                path=str(dest.path / leaf),
                outputs=declared,
                verified_at=time.time(),
                duration_seconds=time.monotonic() - started,
            )
        except (ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
            raise BridgeError("Invalid checkpoint payload.", code="environment_unverified") from exc
        finally:
            # This directory is created exclusively by the successful guest call above.
            if not compute.get("replaced"):
                with authority_check(manager, worker, row):
                    manager.service.execute(env, ["rm", "-rf", "--", remote], timeout_ms=20_000)
