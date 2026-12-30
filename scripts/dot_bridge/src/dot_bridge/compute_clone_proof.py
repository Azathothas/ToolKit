# SPDX-License-Identifier: 0BSD
"""Report verified clone coverage without exporting file contents or changing a lease."""

from .compute_clone_guest import observed


def compare(source, copied, fresh, destination, other):
    """The caller collects fresh manifests from both disks under writer exclusion.
    copied is the second pass source receipt. destination describes the restored paths.
    """
    equal, differ, intentional, missing = [], [], [], []
    examined = set()
    excluded = set()
    planned = {
        "machine identity excluded",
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
                intentional.append(dict(path=name, reason=row["reason"]))
            continue
        if name in copied:
            continue
        reason = row.get("plain_limit") or row["reason"]
        missing.append(dict(path=name, reason=reason))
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
    )
