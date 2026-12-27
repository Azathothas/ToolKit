# SPDX-License-Identifier: 0BSD
"""Verified, offline recovery of work found by the retirement scan."""

from collections import Counter
import hashlib
import json
from contextlib import suppress
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time

from filelock import FileLock, Timeout
from httpx import TransportError

from .owner_only import shared
from .guest_kit import save_collect
from .save_restore import prepare_restore, sync_directory
from .compute_checkpoint import check_machine, read_part, run_in_target
from .compute_draft import check_row, operation, require
from .compute_session import resolve_handle
from .compute_unsaved import LOOK, LOOK_S
from .fileio import atomic_replace, restrict_to_owner

DIGEST = re.compile(r"[0-9a-f]{64}")
SECONDS = 300


def seconds(deadline):
    left = deadline - time.monotonic()
    require(left > 0, "Save time limit reached. Repeat the save to continue.")
    return left


def atomic(path, data, mode=0o600):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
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
    leaves = {path_of(file) for file in manifest["files"]}
    repos = {path_of(repo) for repo in manifest["repositories"]}
    require(len(leaves) == len(manifest["files"]) and not leaves & repos, "Duplicate recovery paths.")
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
        for name in ("staged", "unstaged"):
            if name in repo:
                yield repo[name]


def cached(path, size):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
        return None
    with path.open("rb") as source:
        value = source.read(size + 1)
    return value if len(value) == size and hashlib.sha256(value).hexdigest() == path.name else None


def download(manifest, directory, fetch, deadline):
    packed = {}
    if manifest.get("packed"):
        for i, group in enumerate(save_collect.small_groups(manifest)):
            length = group[-1][1] + group[-1][2]
            for digest, offset, size in group:
                packed[digest] = (i, length, offset, size)
    current = page = None
    total = 0
    for item in artifacts(manifest):
        size, digest = item["bytes"], item["sha256"]
        require(
            type(size) is int and 0 <= size <= save_collect.FILE_LIMIT and DIGEST.fullmatch(digest), "Invalid artifact."
        )
        total += size
        require(total <= save_collect.TOTAL_LIMIT, "Total save size exceeded.")
        blocks = item["blocks"]
        require(len(blocks) == (size + save_collect.BLOCK - 1) // save_collect.BLOCK, "Invalid block count.")
        require(all(DIGEST.fullmatch(block) for block in blocks), "Invalid block digest.")
        if cached(directory / digest, size) is not None:
            continue
        value = bytearray()
        for block in blocks:
            seconds(deadline)
            length = min(save_collect.BLOCK, size - len(value))
            data = cached(directory / block, length)
            if data is None:
                if block in packed:
                    number, page_size, offset, part_size = packed[block]
                    if current != number:
                        page = fetch("pack-" + str(number), page_size)
                        require(len(page) == page_size, "Incomplete small-file transfer.")
                        current = number
                    value_read = page[offset : offset + part_size]
                else:
                    value_read = fetch(block, length)
                data = checked(value_read, length, block)
                atomic(directory / block, data)
            value.extend(data)
        checked(value, size, digest)
        if blocks != [digest]:
            atomic(directory / digest, value)


def verify_repos(manifest, objects, deadline):
    for repo in manifest["repositories"]:
        fmt = repo["format"]
        require(fmt in ("sha1", "sha256"), "Invalid Git object format.")
        oid = re.compile("[0-9a-f]{%d}" % (40 if fmt == "sha1" else 64))
        ids = [*repo["refs"].values(), *repo["stashes"]]
        if repo["head"]:
            ids.append(repo["head"])
        require(all(oid.fullmatch(x) for x in [*ids, *repo["shallow"]]), "Invalid Git object name.")
        with tempfile.TemporaryDirectory(dir=objects.parent) as stage:

            def git(*args):
                subprocess.run(
                    ["git", "-c", "core.hooksPath=/dev/null", "-C", stage, *args],
                    check=True,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=seconds(deadline),
                )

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
                git("check-ref-format", ref)
            if ids:
                git("fsck", "--connectivity-only", "--no-reflogs", *set(ids))
                for tip in set(ids):
                    git("cat-file", "-e", tip)


def save(manager, lease, directory=None, *, credentials=False, skip_copy=False, for_retirement=False):
    from .errors import BridgeError

    try:
        worker = resolve_handle(manager, lease)
        dest = Path(directory or manager.home / ".dot_bridge" / "saves" / worker).expanduser().absolute()
        dest.mkdir(mode=0o700, parents=True, exist_ok=True)
        require(not dest.is_symlink(), "Choose a private save directory.")
        deadline = time.monotonic() + SECONDS
        with FileLock(str(dest / ".save.lock"), timeout=1), operation(manager, worker, action="saving work"):
            row = manager.record(worker)
            require(row and row.get("state") == "running", "Save requires a running lease.")
            check_row(manager, worker, row)
            marker = dest / ".lease"
            identity_dir = dest / (".lease-" + worker)
            if marker.exists():  # Previous saves used a regular file containing the handle.
                require(marker.read_bytes() == worker.encode(), "This directory holds another lease.")
            elif not identity_dir.is_dir():
                require(all(p.name == ".save.lock" for p in dest.iterdir()), "Choose an empty save directory.")
                require(restrict_to_owner(dest), "Cannot protect save directory.")
                identity_dir.mkdir(mode=0o700)
            private_history = dest / ".includes-credentials"
            require(
                credentials or not (private_history.exists() or marker.exists()),
                "This directory may already contain credentials. Choose a new directory for an excluded save.",
            )
            if credentials:
                require(restrict_to_owner(dest), "Cannot protect credential save directory.")
                for child in (dest / "objects", dest / "recipes"):
                    require(
                        not child.exists() or not shared(child), "Credential save needs private payload directories."
                    )
                private_history.touch(mode=0o600, exist_ok=True)
            check_machine(manager, worker, row)
            objects = dest / "objects"
            objects.mkdir(mode=0o700, exist_ok=True)
            require(not objects.is_symlink(), "Invalid object directory.")
            token = secrets.token_hex(16)
            remote = "/tmp/dot-bridge-save-" + token
            retirement = {}
            outputs = [] if skip_copy else row["compute"].get("outputs", ["outputs"])
            program = Path(save_collect.__file__).read_text(encoding="utf-8")
            program += "\nprepare(Path(" + repr(remote) + "), " + repr(LOOK) + ", " + repr(credentials) + ")"

            def fetch(name, size):
                seconds(deadline)
                return read_part(manager, worker, row, remote + "/" + name, size, deadline=deadline)

            try:
                response = run_in_target(
                    manager,
                    row,
                    ["python3", "-IB", "-c", program, json.dumps(outputs), str(LOOK_S), worker],
                    timeout_ms=int(seconds(deadline) * 1000),
                    deadline=deadline,
                )
                require(response.get("exit_code") == 0, "The lease could not finish collecting its work.")
                receipt = json.loads(response["stdout"])
                size = receipt["bytes"]
                require(
                    type(size) is int and 0 < size <= save_collect.FILE_LIMIT and DIGEST.fullmatch(receipt["sha256"]),
                    "Invalid inventory.",
                )
                data = checked(fetch("manifest", size), size, receipt["sha256"])
                manifest = json.loads(data)
                require(manifest["version"] == 1 and isinstance(manifest["skipped"], list), "Invalid inventory format.")
                for item in manifest["skipped"]:
                    require(
                        isinstance(item["path"], str)
                        and isinstance(item["reason"], str)
                        and type(item["partial"]) is bool,
                        "Invalid exclusion.",
                    )
                partial = any(item["partial"] for item in manifest["skipped"])
                omissions = dict(Counter(item["reason"] for item in manifest["skipped"]))
                credential_policy = (
                    "Credential-like files included. File contents and Git history may contain secrets."
                    if credentials
                    else "Credential screening uses filename patterns. File contents and Git history may contain secrets."
                )
                manifest["credential_policy"] = credential_policy
                manifest["omissions"] = omissions
                data = json.dumps(manifest, sort_keys=True).encode()
                download(manifest, objects, fetch, deadline)
                try:
                    verify_repos(manifest, objects, deadline)
                except subprocess.CalledProcessError as exc:
                    raise ValueError(
                        f"Local Git verification failed (exit {exc.returncode}). Check the source repository with git fsck and the Git version on this PC."
                    ) from exc
                check_machine(manager, worker, row)
                seconds(deadline)
                data, snapshot = prepare_restore(dest, manifest, data, atomic)
                seconds(deadline)
                keep_check = for_retirement and not partial
                unchanged = run_in_target(
                    manager,
                    row,
                    [
                        "python3",
                        "-IB",
                        "-c",
                        save_collect.RECHECK,
                        remote + "/observed",
                        *(["keep"] if keep_check else []),
                    ],
                    deadline=deadline,
                    timeout_ms=int(seconds(deadline) * 1000),
                )
                require(
                    unchanged.get("exit_code") == 0,
                    "Source changed after collection or could not be rechecked. Repeat the save. "
                    + unchanged.get("stdout", "").strip(),
                )
                if keep_check:
                    digest = unchanged.get("stdout", "").strip()
                    require(DIGEST.fullmatch(digest), "Cannot retain the final source check.")
                sync_directory(objects)
                sync_directory(dest)
                sync_directory(dest.parent)
                atomic(dest / "manifest.json", data)
                sync_directory(dest)
                if keep_check:
                    retirement["saved_source"] = {"token": token, "sha256": digest}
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
        return dict(
            **retirement,
            state="partial" if partial else "saved_with_exclusions" if omissions else "saved",
            omissions=omissions,
            excluded=manifest["skipped"],
            credential_policy=credential_policy,
            handle=worker,
            path=str(dest),
            manifest=str(dest / "manifest.json"),
            restore_argv=[str(dest / "restore.sh"), "EMPTY_DIRECTORY", snapshot],
            snapshot_manifest=str(dest / "recipes" / snapshot / "manifest.json"),
            skipped=len(manifest["skipped"]),
        ), 2 if partial else 0
    except Timeout as exc:
        return dict(
            state="failed",
            detail=f"Could not acquire the save lock: {exc}",
            handle=lease,
            recovery="Wait for the operation holding the lock to finish, then repeat the save.",
        ), 1
    except (BridgeError, OSError, TransportError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        recovery = (
            "Repeat the save after correcting the reported problem. Keep the lease until you have a verified save. "
            "If verification fails again, copy the needed files with compute copy."
        )
        report = dict(state="failed", detail=str(exc), handle=lease, recovery=recovery)
        if isinstance(exc, BridgeError):
            report["reason"] = exc.code
        return report, 1


def check_before_discard(manager, worker, row):
    """Recheck the original inventory after the final output copy, including on a later reap."""
    from .errors import BridgeError

    member = row["compute"]
    source = member["saved_source"]
    paths = []
    path = None
    try:
        require(isinstance(source, dict), "Invalid saved source reference.")
        token, digest = source["token"], source["sha256"]
        require(re.fullmatch(r"[0-9a-f]{32}", token) and DIGEST.fullmatch(digest), "Invalid saved source reference.")
        path = "/tmp/dot-bridge-save-" + token + ".check/observed"
        deadline = time.monotonic() + SECONDS
        reply = run_in_target(
            manager,
            row,
            ["python3", "-IB", "-c", save_collect.RECHECK, path, digest],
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
            "final_copy",
            "skip_final_copy",
            "incomplete_copy",
            "final_copy_failures",
            "final_copy_first_failure",
        ):
            member.pop(key, None)
        manager._store(worker, row, cancel_saved_retirement=source)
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
