# SPDX-License-Identifier: 0BSD
"""Report verified clone coverage without exporting file contents or changing a lease."""

from collections import defaultdict
from pathlib import PurePosixPath

from .compute_clone_guest import TRANSFER_REASON, observed


def known_bytes(row):
    if row["reason"] in {"external mount excluded", "private clone staging excluded"}:
        return None
    return row["bytes"]


def folders_left(source, equal, missing, intentional, differ):
    verified = set(equal)
    reasons = {row["path"]: row["reason"] for group in (missing, intentional, differ) for row in group}
    folders = {}
    partial = defaultdict(int)
    for row in source["files"]:
        name = row["path"]
        if name in verified:
            continue
        if row.get("kind") == "directory":
            folders[name] = dict(path=name, bytes=known_bytes(row), reason=reasons[name])
        else:
            for parent in PurePosixPath(name).parents:
                path = parent.as_posix()
                if path in verified or path in source.get("root_sizes", {}):
                    partial[path] += row["bytes"]
    for path, size in partial.items():
        folders[path] = dict(path=path, bytes=size, reason="some entries not verified")
    return [folders[key] for key in sorted(folders)]


def compare(source, copied, fresh, destination, other):
    """The caller collects fresh manifests from both disks under writer exclusion.
    copied is the second pass source receipt. destination describes the restored paths.
    """
    equal, differ, intentional, missing = [], [], [], []
    examined = set()
    excluded = set()
    planned = {
        "machine identity excluded",
        TRANSFER_REASON,
        "secret excluded",
        "private clone staging excluded",
        "destination login preserved",
    }
    for row in source["files"]:
        name = row["path"]
        examined.add(name)
        if row["reason"] in planned:
            excluded.add(name)
            if name in copied or name in destination:
                differ.append(dict(path=name, reason="excluded file present in staging"))
            else:
                intentional.append(dict(path=name, reason=row["reason"], bytes=known_bytes(row)))
            continue
        if name in copied:
            continue
        reason = row.get("plain_limit") or row["reason"]
        if reason in {
            "present on source",
            "secret included by request",
            "unowned by dpkg",
            "differs from installed package",
        }:
            reason = "missing from copy"
        missing.append(dict(path=name, reason=reason, bytes=known_bytes(row)))
    for name in sorted((copied.keys() | fresh.keys() | destination.keys()) - excluded):
        if name not in copied or name not in fresh or copied[name] != fresh[name] or name not in examined:
            differ.append(dict(path=name, reason="source changed after copy"))
        elif destination.get(name) != fresh[name] or name not in destination:
            differ.append(dict(path=name, reason="destination differs"))
        else:
            equal.append(name)
    missing_packages = [
        dict(manager=tool, name=name, version=version)
        for tool, name, version in sorted(observed(source["packages"]) - observed(other["packages"]))
    ]
    differences = []
    for field in ("users", "groups", "units", "crontabs"):
        if any(record not in other[field] for record in source[field]):
            differences.append(field)
    for engine, store in source["containers"].items():
        if any(store.values()):
            differences.append(engine + " container data needs verification")
    unknown = sorted(set(source["unknown"]) | set(other["unknown"]))
    state = "unverified" if differ or missing or missing_packages or differences or unknown else "verified"
    return dict(
        schema="compute-clone-proof/1",
        state=state,
        equal=equal,
        differ=differ,
        intentional=intentional,
        missing=missing,
        missing_packages=missing_packages,
        settings_to_verify=differences,
        unknown=unknown,
        name_moved=False,
        folders_left_behind=folders_left(source, equal, missing, intentional, differ),
    )
