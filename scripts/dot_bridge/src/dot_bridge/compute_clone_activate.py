# SPDX-License-Identifier: 0BSD
"""Install the selected staging entries on the candidate and verify the live paths."""

import os
from pathlib import PurePosixPath
import re
import stat
import subprocess
import tempfile

from . import compute_clone_files as files, compute_clone_guest as guest


def enable(units, run=files.run):
    grouped = {}
    for scope, state, unit in units:
        if (
            scope not in ("system", "user")
            or state not in ("enabled", "enabled-runtime")
            or not re.fullmatch(r"[a-zA-Z0-9@_.:\\-]+", unit)
        ):
            raise files.Conflict("Unrecognized enabled unit.")
        grouped.setdefault((scope, state), []).append(unit)
    for (scope, state), names in grouped.items():
        options = ["--user"] if scope == "user" else []
        run(guest.login_command(["systemctl", *options, "daemon-reload"]))
        run(
            guest.login_command(
                [
                    "systemctl",
                    *options,
                    "enable",
                    *(["--runtime"] if state == "enabled-runtime" else []),
                    "--",
                    *names,
                ]
            )
        )


def units():
    result = []
    for scope, prefix in (("system", []), ("user", ["systemctl", "--user"])):
        argv = [
            *(prefix or ["systemctl"]),
            "list-unit-files",
            "--state=enabled,enabled-runtime",
            "--no-legend",
            "--no-pager",
        ]
        for line in (guest.query(*argv) or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] in ("enabled", "enabled-runtime"):
                result.append([scope, parts[1], parts[0]])
    return result


def protected_paths(inventory):
    return {
        r["path"]
        for r in inventory.get("files", ())
        if r["reason"]
        in (
            guest.IDENTITY_REASON,
            guest.TRANSFER_REASON,
            "destination login preserved",
            "external mount excluded",
            "private clone staging excluded",
        )
    }


def reserved_path(name, root, protected):
    path = root / files.relative(name)
    return (
        guest.protected(name) in (guest.IDENTITY_REASON, guest.TRANSFER_REASON, "destination login preserved")
        or name in files.ACCOUNTS
        or name in protected
        or any(p.as_posix() in protected for p in PurePosixPath(name).parents)
        or any(p.is_symlink() for p in path.parents if p.is_relative_to(root))
    )


def install(root, stage, current, inventory, services):
    protected = protected_paths(inventory)
    for name, row in current.items():
        path = root / files.relative(name)
        if (
            reserved_path(name, root, protected)
            or os.path.lexists(path)
            and stat.S_ISDIR(path.lstat().st_mode) != stat.S_ISDIR(row["mode"])
        ):
            raise files.Conflict(
                "A selected path overlaps a destination identity, mount or directory of a different type."
            )
    if files.manifest(stage, current) != current:
        raise files.Conflict("The staged manifest changed.")
    # Name each entry explicitly. In particular a directory never authorizes extraction of unlisted children.
    with tempfile.TemporaryFile() as names:
        for name in sorted(current):
            names.write(os.fsencode(files.relative(name)) + b"\0")
        names.seek(0)
        options = files.TAR_OPTIONS
        with subprocess.Popen(
            [
                "tar",
                "--create",
                "--format=pax",
                *options,
                "--no-recursion",
                "-C",
                str(stage),
                "-f",
                "-",
                "--null",
                "--verbatim-files-from",
                "-T",
                "-",
            ],
            stdin=names,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as pack:
            try:
                extracted = subprocess.run(
                    [
                        "tar",
                        "--extract",
                        *options,
                        "--same-permissions",
                        "--delay-directory-restore",
                        "-C",
                        str(root),
                        "-f",
                        "-",
                    ],
                    stdin=pack.stdout,
                    capture_output=True,
                )
            finally:
                pack.stdout.close()
            if extracted.returncode or pack.wait():
                raise files.Conflict("Activation stopped during extraction. Resume on the reserved disk.")
    enabled = units() if services else []
    missing = [s for s in services if s not in enabled]
    enable(missing)
    if missing and not set(map(tuple, missing)).issubset(map(tuple, units())):
        raise files.Conflict("An enabled service was not restored.")
    return files.manifest(root, current)


def digest(manifest):
    import hashlib
    import json

    return hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def live_proof(root, manifest, expected):
    return digest(manifest) == expected and files.manifest(root, manifest) == manifest


def remove_previous(root, previous, current, inventory):
    """Remove only unchanged leaves installed by an earlier attempt on this same disk."""
    reserved = protected_paths(inventory)
    for name in sorted(previous.keys() - current.keys(), key=lambda n: -n.count("/")):
        path = root / files.relative(name)
        if not os.path.lexists(path):
            continue
        if reserved_path(name, root, reserved):
            raise files.Conflict("A previously installed entry is now reserved.")
        if stat.S_ISDIR(previous[name]["mode"]):
            # Existing directories can contain independent destination state. Never delete it.
            if path.is_symlink() or not path.is_dir():
                raise files.Conflict("A previously installed directory changed type.")
            if not any(path.iterdir()):
                path.rmdir()
            continue
        _, observed = files.entry(root, name)
        if observed != {k: v for k, v in previous[name].items() if k != "link_group"}:
            raise files.Conflict("A previously installed file changed. Inspect the destination.")
        path.unlink()


def package_digest(root, names):
    """Attest the content, type and permissions of package-manager output without sending its contents."""
    import hashlib
    import json

    result = hashlib.sha256()
    links = {}
    for name in sorted(names):
        if guest.managed_tree(name) != "restore through the package manager":
            raise files.Conflict("Unexpected package path.")
        info, entry = files.entry(root, name, linked_content=links)
        after = (root / files.relative(name)).lstat()
        if not os.path.samestat(info, after) or info.st_ctime_ns != after.st_ctime_ns:
            raise files.Changed("Package contents changed during verification.")
        result.update(json.dumps([name, entry["mode"], entry["sha256"]], ensure_ascii=True).encode("ascii") + b"\n")
    return result.hexdigest()
