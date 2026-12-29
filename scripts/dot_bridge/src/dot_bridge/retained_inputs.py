# SPDX-License-Identifier: 0BSD
"""Turn-local attachment references. Mutations run under the profile team lock."""

import base64
import hashlib
import json
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from filelock import Timeout

from .profile_locks import FileLock
from .fileio import read_shared_bytes
from .artifacts import MAX_FILES, MAX_STORE_BYTES, TTL_SECONDS
from .errors import BridgeError
from .input_files import InputFileError, RestoredAttachment, check_spellings, member_files, read_inputs
from .result_files import ResultFileError, blob_path, check_relative

BUCKETS = ("input_text", "input_images", "input_binary")


def input_blobs(root, generation=None):
    prefix = hashlib.sha256(generation.encode()).hexdigest()[:32] if generation is not None else "*"
    for pattern in (f"{prefix}-input-*.blob", f".{prefix}-input-*.blob.*.tmp"):
        for path in root.glob(pattern):
            if re.fullmatch(r"[0-9a-f]{32}-input-[0-9a-f]{64}\.blob", path.name) or re.fullmatch(
                r"\.[0-9a-f]{32}-input-[0-9a-f]{64}\.blob\.[\w-]+\.tmp", path.name
            ):
                yield path


def expiry(path):
    try:
        return path.lstat().st_mtime + TTL_SECONDS
    except FileNotFoundError:
        return 0


def read(store, row, member, number, path, binary, *, source=False):
    if row.get("owner") != store.session:
        raise ResultFileError("Only the owning session can copy this attachment.")
    turns = {t["turn"]: t for t in row["turns"] if t["turn"] <= number}
    retained = {int(key) for bucket in BUCKETS for key in row.get(bucket, {}) if key.isdecimal() and int(key) <= number}
    reference = Path(path)
    qualified = reference.is_absolute()
    # Match qualified references lexically against the retained record. The client
    # may already have deleted the original file or reordered its workspace roots.
    absolute = reference.as_posix() if qualified else None
    newest = None
    roots = set()
    matches = 0
    legacy = False
    different_root = False
    for n in sorted(retained, reverse=True):
        if n < row.get("attachment_owner_from", 0):
            break
        for name, item in _checkpoint(row, n, member).items():
            root = Path(item["source_root"]) if item.get("source_root") else None
            if absolute is not None:
                if not absolute.endswith("/" + name) or (root is None and "source_root" in item):
                    continue
                if root is None or not reference.is_relative_to(root) or reference.relative_to(root).as_posix() != name:
                    different_root = True
                    continue
            elif name != path:
                continue
            matches += 1
            legacy |= "source_root" not in item
            if root is not None:
                roots.add(root)
            if newest is None:
                newest = (n, name, item)
    ambiguous = len(roots) > 1 or (legacy and matches > 1 and store.has_multiple_roots())
    if (not qualified and ambiguous) or (different_root and newest is None):
        raise ResultFileError(
            "The attachment key matches a different or ambiguous source root. "
            "Use the original absolute input path or reattach the file.",
            code="input_root_ambiguous",
        )
    if newest is None:
        raise ResultFileError(
            "No saved attachment matches this path for this worker and turn. "
            "Use the exact retained path from this member or attach the file again."
        )
    n, path, item = newest
    key = str(n)
    receipt = turns.get(n, {}).get("submission_evidence", row.get("submissions", {}).get(key, {})).get(member, {})
    if receipt.get("state") in ("prepared", "rejected"):
        raise ResultFileError("The attachment was not admitted on its source turn. Attach the file again.")
    if not (receipt.get("admitted_at") or receipt.get("state") == "admitted"):
        raise ResultFileError("Input admission is uncertain. Attach the file again.")
    if expiry(store._blob(row["id"], n, item)) <= time.time():
        raise ResultFileError("The retained attachment expired. Attach the file again.")
    data = store.read(dict(generation_id=row["id"], turn=n), item)
    if not binary and path in row.get("input_text", {}).get(key, {}).get(member, {}):
        data = data.decode("utf-8")
    return (data, n) if source else data


def _checkpoint(row, turn, member):
    return {
        path: item
        for bucket in BUCKETS
        for path, item in row.get(bucket, {}).get(str(turn), {}).get(member, {}).items()
    }


def scrub_retry_inputs(row):
    """Migrate legacy inputs independently, without opening caller-supplied paths."""
    source = row.get("retry_inputs")
    if not source:
        return False
    tasks = source.get("assignments", [])
    common = len(source.get("files", []))
    changed = False
    for group in [source, *tasks]:
        members = [task["name"] for task in tasks] if group is source else [group["name"]]
        for index, raw in enumerate(group.get("files", [])):
            if isinstance(raw, dict) and (
                set(raw) == {"path", "legacy_verification"}
                or "sha256" in raw
                and set(raw) <= {"path", "bytes", "sha256", "mime", "detail", "kind"}
            ):
                continue
            default = f"attachment-{index + 1 + (common if group is not source else 0)}"
            path = raw if isinstance(raw, str) else raw.get("path", default)
            try:
                # Released admission accepted a backslash spelling and stored the canonical one.
                path = "/".join(check_relative(path))
            except ResultFileError:
                pass
            descriptor = None
            if isinstance(raw, dict):
                try:
                    descriptor = read_inputs(None, [dict(raw, path=path)])[0].summary()
                except BridgeError:
                    # Older media metadata may fail current admission even when the bytes are intact.
                    data = raw.get("resource", raw)
                    body = raw.get("content")
                    try:
                        payload = (
                            body.encode("utf-8")
                            if isinstance(body, str)
                            else base64.b64decode(
                                data.get("blob", data.get("data", data.get("data_base64"))), validate=True
                            )
                        )
                    except (ValueError, TypeError, AttributeError):
                        pass
                    else:
                        descriptor = dict(path=path, bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest())
            if descriptor is None:
                for turn, call in reversed(row.get("original_calls", {}).items()):
                    eligible = [h for h in members if h in call.get("retry_members", ())]
                    if eligible:
                        for h in eligible:
                            if item := _checkpoint(row, turn, h).get(path):
                                descriptor = {k: item[k] for k in ("path", "bytes", "sha256")}
                                break
                        break
            group["files"][index] = descriptor or dict(path=path, legacy_verification=True)
            changed = True
    return changed


def _retry_origin(row, turn):
    for key, origin in row.get("request_origins", {}).items():
        if origin.get("turn") == turn and origin.get("action") == "spawn":
            return origin, row.get("request_fields", {}).get(key, {}).get("files")
    return {}, None


def verify_legacy_retry(row, turn, member, files, shared_digest, shared_names, had_private):
    """Check the complete released manifest before trusting a partial checkpoint."""
    origin, original_digest = _retry_origin(row, turn)
    supplied = {item.path: item.sha256 for item in member_files(files, member) or ()}
    checkpoint = _checkpoint(row, turn, member)
    manifest = origin.get("assignment_files", {}).get(member)
    # Without a member manifest, only the original shared digest proves the complete shared set.
    # A partial checkpoint (released persistence skipped some binaries) is never proof of completeness.
    if manifest is None and (had_private or not original_digest):
        raise InputFileError("Cannot verify this member's original attachment manifest.")
    expected = set(manifest) if manifest is not None else set(checkpoint)
    if manifest is None and original_digest:
        expected.update(shared_names)
    if missing := expected.difference(supplied):
        raise InputFileError(f"The retry is missing original input {min(missing)!r}.")
    if extra := supplied.keys() - expected:
        raise InputFileError(f"The retry includes unexpected input {min(extra)!r}.")
    if original_digest and original_digest != shared_digest:
        raise InputFileError("The shared attachment digests differ from the rejected batch.")
    for path, digest in supplied.items():
        if original_digest and path in shared_names:
            continue
        if checkpoint.get(path, {}).get("sha256") != digest:
            raise InputFileError(f"Cannot verify {path!r} against this member's original attachment digest.")


def verified_descriptors(row, turn, member, descriptors, supplied, *, shared_digest=None):
    """Resolve migration markers against durable evidence before an exact template comparison."""
    if not any(d.get("legacy_verification") for d in descriptors):
        return descriptors
    by_path = {d["path"]: d for d in supplied}
    checkpoint = _checkpoint(row, turn, member)
    _, original_digest = _retry_origin(row, turn)
    if original_digest and shared_digest is not None and shared_digest != original_digest:
        raise InputFileError("The shared attachment digests differ from the rejected batch.")
    shared_verified = bool(original_digest and shared_digest == original_digest)
    checked = []
    for descriptor in descriptors:
        if descriptor.get("legacy_verification"):
            path = descriptor["path"]
            actual = by_path.get(path)
            if not actual or not (shared_verified or checkpoint.get(path, {}).get("sha256") == actual["sha256"]):
                raise InputFileError(f"Cannot verify {path!r} against this member's original attachment digest.")
            descriptor = actual
        checked.append(descriptor)
    return checked


def retry_reference(store, row, member, number, descriptor):
    """Locate the exact input of a rejected member. Admission checks for answer extraction stay separate."""
    if descriptor.get("legacy_verification") or number < row.get("attachment_owner_from", 0):
        return None
    for bucket in BUCKETS:
        item = row.get(bucket, {}).get(str(number), {}).get(member, {}).get(descriptor["path"])
        if (
            item
            and item["sha256"] == descriptor["sha256"]
            and item["bytes"] == descriptor["bytes"]
            and expiry(store._blob(row["id"], number, item)) > time.time()
        ):
            return item
    return None


def restore_retry_files(store, row, member, number, descriptors):
    restored = []
    for descriptor in descriptors:
        item = retry_reference(store, row, member, number, descriptor)
        if not item:
            raise InputFileError(f"Resupply {descriptor['path']!r} with its original bytes.")
        try:
            data = store.read(dict(generation_id=row["id"], turn=number), item)
        except ResultFileError as exc:
            raise InputFileError(f"Resupply {descriptor['path']!r} with its original bytes.") from exc
        encoded = base64.b64encode(data).decode("ascii")
        media = {"mimeType": descriptor["mime"]} if descriptor.get("mime") else {}
        kind = descriptor.get("kind")
        if kind == "resource":
            attachment = dict(type=kind, resource=dict(blob=encoded, **media))
        elif kind:
            attachment = dict(type=kind, data=encoded, **media)
        else:
            attachment = dict(data_base64=encoded, **media)
        if descriptor.get("detail"):
            attachment["detail"] = descriptor["detail"]
        restored.append(RestoredAttachment(attachment, path=descriptor["path"], source_root=item.get("source_root")))
    return restored


def output_blobs(root, row):
    """Durable outputs can share the unmarked filename of a legacy attachment."""
    kept = set()

    def retain(number, items):
        kept.update(blob_path(root, row["id"], number, item) for item in items if item.get("durable"))

    for key, members in row.get("captures", {}).items():
        for state in members.values():
            retain(int(key), state.get("items", {}).values())
            retain(int(key), state.get("images", ()))
    for turn in [row, *row.get("turns", ()), row.get("partial_batch"), *row.get("recovering", {}).values()]:
        if not turn:
            continue
        for member, info in ((turn.get("settings") or {}).get("confirmed") or {}).items():
            number = turn.get("member_turns", {}).get(member, turn["turn"])
            retain(number, info.get("artifacts", ()))
    return kept


class PrunePlan(NamedTuple):
    changed: bool
    deadline: float | None
    kept: set
    obsolete: set


def plan_prune(root, row, *, staged=(), release=None, discard=False):
    """Count each physical blob once, including files shared by several recipients."""
    now = time.time()
    turns = {}
    removed = set()
    changed = False
    deadline = None
    for bucket in BUCKETS:
        index = row.get(bucket, {})
        for key, recipients in list(index.items()):
            for member, files in list(recipients.items()):
                for name, item in list(files.items()):
                    # A malformed legacy index must never authorize deletion of an output artifact.
                    if (
                        set(item) - {"path", "bytes", "sha256", "durable", "attachment", "source_root"}
                        or item.get("path") != name
                    ):
                        del files[name]
                        changed = True
                        continue
                    blob = blob_path(root, row["id"], int(key), item)
                    until = now + TTL_SECONDS if blob in staged else expiry(blob)
                    if discard or member == release or until <= now:
                        del files[name]
                        removed.add(blob)
                        changed = True
                    else:
                        turns.setdefault(int(key), {})[blob] = item["bytes"]
                        deadline = until if deadline is None else min(deadline, until)
                if not files:
                    del recipients[member]
            if not recipients:
                del index[key]
    count = sum(len(blobs) for blobs in turns.values())
    size = sum(sum(blobs.values()) for blobs in turns.values())
    for number in sorted(turns):
        if count <= MAX_FILES and size <= MAX_STORE_BYTES:
            break
        blobs = turns.pop(number)
        count -= len(blobs)
        size -= sum(blobs.values())
        removed.update(blobs)
        for bucket in BUCKETS:
            row.get(bucket, {}).pop(str(number), None)
        changed = True
    kept = {blob for blobs in turns.values() for blob in blobs}
    kept.update(output_blobs(root, row))
    return PrunePlan(changed, deadline, kept, removed - kept)


def reclaim(root, paths):
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            # The row is already published. Let cleanup retry without interrupting dispatch.
            schedule(root, time.time() + 1)


def drop(root, row):
    plan = plan_prune(root, row, discard=True)
    reclaim(root, plan.obsolete | (set(input_blobs(root, row["id"])) - plan.kept))


def check_names(row, targets, files, pending):
    for member in targets:
        names = [
            path
            for bucket in BUCKETS
            for recipients in row.get(bucket, {}).values()
            for path in recipients.get(member, {})
        ]
        for target, queued in pending.items():
            if target in (None, member):
                names.extend(item.path for item in (member_files(queued[1], member) or ()))
        check_spellings((item.path for item in (member_files(files, member) or ())), names)


@contextmanager
def save(store, row, targets, files, row_path):
    """Stage inputs, publish the caller's row, then reclaim under the same team lock."""
    number = row["turn"]
    staged = {}
    for member in targets:
        inputs = member_files(files, member)
        images = set(getattr(inputs, "images", ()))
        for source in inputs or ():
            item = dict(path=source.path, bytes=len(source.data), sha256=source.sha256, durable=True, attachment=True)
            item["source_root"] = source.source_root
            blob = store._blob(row["id"], number, item)
            staged[blob] = (item, source.data)
            if source in images:
                bucket = "input_images"
            else:
                bucket = "input_text" if source.text() is not None else "input_binary"
            row.setdefault(bucket, {}).setdefault(str(number), {}).setdefault(member, {})[source.path] = item
    if not staged:
        yield
        return
    if len(staged) > MAX_FILES or sum(len(data) for _, data in staged.values()) > MAX_STORE_BYTES:
        raise InputFileError("Attachments exceed the retained input limit for this worker.")
    plan = plan_prune(store.root, row, staged=staged)
    obsolete = plan.obsolete | (set(input_blobs(store.root, row["id"])) - plan.kept)
    created = set()
    try:
        for blob in staged.keys() & plan.kept:
            item, data = staged[blob]
            if not blob.exists():
                created.add(blob)
            elif expiry(blob) > time.time() and store.available(row["id"], number, item):
                continue
            store.persist(row["id"], number, item, data)
    except Exception:
        reclaim(store.root, created)
        schedule(store.root, time.time())
        raise

    try:
        yield
    except Exception:
        # A row write can fail before or after atomic replacement. Reconcile staged
        # blobs against the published index before deleting anything.
        try:
            published = json.loads(read_shared_bytes(row_path))
            if published["id"] == row["id"] and all(published.get(k) == row.get(k) for k in BUCKETS):
                # Publication succeeded before the exception. Finish the committed eviction.
                reclaim(store.root, obsolete)
                created.clear()
            else:
                created.difference_update(output_blobs(store.root, published))
                for bucket in BUCKETS:
                    for key, members in published.get(bucket, {}).items():
                        for refs in members.values():
                            created.difference_update(
                                blob_path(store.root, published["id"], int(key), item) for item in refs.values()
                            )
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            created.clear()
        reclaim(store.root, created)
        schedule(store.root, time.time())
        raise

    reclaim(store.root, obsolete)
    if plan.deadline is not None:
        schedule(store.root, plan.deadline)


# One timer per profile survives session teardown without retaining the owner or its clients.
_timers = {}
_timer_lock = threading.Lock()


def schedule(root, deadline):
    with _timer_lock:
        old = _timers.get(root)
        if old and old[0] <= deadline:
            return
        if old:
            old[1].cancel()
        timer = threading.Timer(max(0.05, deadline - time.time()), _expire, args=(root,))
        timer.daemon = True
        _timers[root] = deadline, timer
        timer.start()


def _expire(root):
    with _timer_lock:
        if _timers.get(root, (None, None))[1] is not threading.current_thread():
            return
        del _timers[root]
    if root.is_dir():
        try:
            with FileLock(str(root / "team.lock"), timeout=5):
                sweep(root)
        except (OSError, Timeout):
            schedule(root, time.time() + 1)


def sweep(root):
    """Under team.lock, expire indexes for every owner without opening any attachment body."""
    from .sessions import _atomic_write_json

    deadlines = []
    kept = set()
    for path in root.glob("*.json"):
        if path.is_symlink() or not re.fullmatch(r"[0-9a-f]{64}", path.stem):
            continue
        try:
            row = json.loads(read_shared_bytes(path))
            if not isinstance(row, dict) or row.get("v") != 1:
                continue
            if (
                not re.fullmatch(r"[0-9a-f]{32}", row["id"])
                or hashlib.sha256(row["name"].encode()).hexdigest() != path.stem
            ):
                continue
            migrated = scrub_retry_inputs(row)
            plan = plan_prune(root, row)
            kept.update(plan.kept)
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError, OverflowError, FileNotFoundError):
            continue
        if plan.changed or migrated:
            _atomic_write_json(path, row)
            reclaim(root, plan.obsolete)
        if plan.deadline:
            deadlines.append(plan.deadline)
    # A process can exit during staging or before publishing the registry record.
    for path in input_blobs(root):
        if path in kept:
            continue
        until = expiry(path)
        if until <= time.time():
            path.unlink(missing_ok=True)
        else:
            deadlines.append(until)
    if deadlines:
        schedule(root, min(deadlines))
