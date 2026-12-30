# SPDX-License-Identifier: 0BSD
"""Build and verify successive copies in a private directory on a prepared Linux lease."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import tarfile
import tempfile

from . import compute_clone_guest as guest
from .replace_files import publish
from .compute_clone_sparse import file_checksum, sparse_checksum

TAKE = {"present on source", "unowned by dpkg", "differs from installed package", "secret included by request"}
# Account databases are rebuilt through account management on the reserved destination.
ACCOUNTS = {
    "/etc/passwd",
    "/etc/passwd-",
    "/etc/group",
    "/etc/group-",
    "/etc/shadow",
    "/etc/shadow-",
    "/etc/gshadow",
    "/etc/gshadow-",
}
TAR_OPTIONS = ["--numeric-owner", "--acls", "--xattrs", "--xattrs-include=*", "--selinux", "--sparse"]


class Changed(ValueError):
    pass


class Conflict(ValueError):
    pass


def relative(name):
    value = PurePosixPath(name)
    if (
        value.as_posix() != name
        or not name.startswith("/")
        or name.startswith("//")
        or name == "/"
        or ".." in value.parts
        or "\0" in name
    ):
        raise Conflict("Invalid manifest path.")
    return value.relative_to("/").as_posix()


def entry(root, name, *, check_credential=False):
    path = root / relative(name)
    if any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(root)):
        raise Changed("A parent became a link. Repeat the inventory.")
    info = path.lstat()
    mode = info.st_mode
    if stat.S_ISREG(mode):
        with guest.regular_stream(path, info) as stream:
            if check_credential:
                if guest.credential_prefix(stream.read(guest.PROBE_BYTES)):
                    raise Changed("An entry now contains credential data. Repeat the inventory.")
                stream.seek(0)
            content, algorithm = file_checksum(stream, info)
    elif stat.S_ISLNK(mode):
        content = hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
    elif stat.S_ISDIR(mode):
        content = ""
    else:
        raise Changed("A file has an unsupported type. Repeat the inventory.")
    attrs = hashlib.sha256()
    if hasattr(os, "listxattr"):
        for key in sorted(os.listxattr(path, follow_symlinks=False)):
            # A value can be private. Only its contribution to this digest leaves the file.
            attrs.update(hashlib.sha256(os.fsencode(key)).digest())
            attrs.update(hashlib.sha256(os.getxattr(path, key, follow_symlinks=False)).digest())
    record = dict(
        mode=mode,
        owner=info.st_uid,
        group=info.st_gid,
        mtime_ns=info.st_mtime_ns,
        sha256=content,
        attributes=attrs.hexdigest(),
    )
    if stat.S_ISREG(mode) and hasattr(info, "st_blocks") and info.st_blocks * 512 < info.st_size:
        record.update(sparse=True, checksum_format=algorithm, logical_bytes=info.st_size)
        if algorithm == "sha256":
            record["allocated_bytes"] = info.st_blocks * 512
    return info, record


def manifest(root, names, *, check_credentials=()):
    files, hardlinks, observed = {}, {}, {}
    for name in sorted(names):
        info, record = entry(root, name, check_credential=name in check_credentials)
        files[name] = record
        observed[name] = info
        if stat.S_ISREG(info.st_mode):
            hardlinks.setdefault((info.st_dev, info.st_ino), []).append(name)
    for aliases in hardlinks.values():
        for name in aliases:
            if len(aliases) != observed[name].st_nlink:
                raise Changed("A hard link leaves the selected files. Review the inventory.")
            if len(aliases) > 1:
                files[name]["link_group"] = aliases[0]
    for name, info in observed.items():
        now = (root / relative(name)).lstat()
        if not os.path.samestat(info, now) or (info.st_mode, info.st_size, info.st_ctime_ns) != (
            now.st_mode,
            now.st_size,
            now.st_ctime_ns,
        ):
            raise Changed("A source entry changed. Repeat the inventory.")
    return files


def snapshot(root, inventory):
    selected = []
    check_credentials = set()
    for row in inventory["files"]:
        name = row["path"]
        if name in ACCOUNTS or guest.managed_tree(name) or row["reason"] not in TAKE or row.get("plain_limit"):
            continue
        if guest.protected(name) == guest.IDENTITY_REASON:
            raise Conflict("The inventory selected machine identity. Repeat the inventory.")
        selected.append(name)
        if row["reason"] != "secret included by request":
            check_credentials.add(name)
    return manifest(root, selected, check_credentials=check_credentials)


def run(argv, *, data=None):
    result = subprocess.run(argv, input=data or b"", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode:
        raise Conflict("File staging failed. Check source readability, destination permissions and free space.")


def changes(current, previous):
    prior = previous or {}
    changed = {name for name, row in current.items() if row != prior.get(name)}
    groups = {current[name].get("link_group") for name in changed} - {None}
    changed.update(name for name, row in current.items() if row.get("link_group") in groups)
    parents = {
        "/" + parent.as_posix()
        for name in changed | (prior.keys() - current.keys())
        for parent in PurePosixPath(relative(name)).parents
    }
    included = sorted(changed | (parents & current.keys()))
    return dict(changed=sorted(changed), included=included, removed=sorted(prior.keys() - current.keys()))


def pack(root, archive, current, *, previous=None):
    delta = changes(current, previous)
    if manifest(root, current) != current:
        raise Changed("The source changed before packing. Repeat the inventory.")
    with tempfile.TemporaryDirectory(dir=archive.parent) as folder:
        path = Path(folder) / "payload.tar"
        path.touch(mode=0o600, exist_ok=False)
        names = b"".join(os.fsencode(relative(name)) + b"\0" for name in delta["included"])
        run(
            [
                "tar",
                "--create",
                "--format=pax",
                "--pax-option=exthdr.name=%d/PaxHeaders/%f,delete=atime,delete=ctime",
                "--sparse-version=0.0",
                *TAR_OPTIONS,
                "--no-recursion",
                "-C",
                str(root),
                "-f",
                str(path),
                "--null",
                "--verbatim-files-from",
                "-T",
                "-",
            ],
            data=names,
        )
        if manifest(root, current) != current:
            raise Changed("The source changed during packing. Repeat the inventory.")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        plan = dict(current=current, **delta, sha256=digest)
        inspect_archive(path, plan, contents=True)
        os.link(path, archive)
    return plan


def names_in(root):
    def failed(exc):
        raise exc

    return {
        "/" + (Path(base) / name).relative_to(root).as_posix()
        for base, dirs, files in os.walk(root, onerror=failed)
        for name in [*dirs, *files]
    }


def matches(root, expected):
    if root.is_symlink() or not root.is_dir():
        return False
    actual = names_in(root)
    parents = {"/" + p.as_posix() for name in expected for p in PurePosixPath(relative(name)).parents if str(p) != "."}
    if actual != expected.keys() | parents:
        return False
    try:
        return manifest(root, expected) == expected
    except (OSError, Changed):
        return False


def inspect_archive(path, plan, *, contents=False):
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != plan["sha256"]:
            raise Conflict("Archive checksum differs. Repeat the transfer.")
    seen = set()
    with tarfile.open(path, "r:") as tar:
        for member in tar:
            name = "/" + member.name
            row = plan["current"].get(name)
            if name in seen or not row or relative(name) != member.name:
                raise Conflict("Unexpected archive path. Repeat the transfer.")
            mode = row["mode"]
            if member.islnk():
                target = "/" + member.linkname
                if target not in seen or target != row.get("link_group"):
                    raise Conflict("Unexpected hard link. Repeat the transfer.")
            elif not (
                (member.isreg() and stat.S_ISREG(mode))
                or (member.issym() and stat.S_ISLNK(mode))
                or (member.isdir() and stat.S_ISDIR(mode))
            ):
                raise Conflict("Unexpected archive type. Repeat the transfer.")
            sparse = member.isreg() and row.get("checksum_format") == "sha256-sparse-extents/1"
            if sparse and (member.sparse is None or member.size != row["logical_bytes"]):
                raise Conflict("Archive lost its sparse layout. Repeat the transfer.")
            if contents and member.isreg():
                with tar.extractfile(member) as stream:
                    actual = (
                        sparse_checksum(stream, member.size, member.sparse)
                        if sparse
                        else hashlib.file_digest(stream, "sha256").hexdigest()
                    )
                    if actual != row["sha256"]:
                        raise Changed("Archived content differs from the source manifest. Repeat the inventory.")
            if (
                contents
                and member.issym()
                and hashlib.sha256(os.fsencode(member.linkname)).hexdigest() != row["sha256"]
            ):
                raise Changed("An archived link changed. Repeat the inventory.")
            seen.add(name)
    for name in seen:
        for parent in PurePosixPath(name).parents:
            row = plan["current"].get(parent.as_posix())
            if row and not stat.S_ISDIR(row["mode"]):
                raise Conflict("An archive parent is not a directory. Repeat the transfer.")
    if seen != set(plan["included"]):
        raise Conflict("Archive paths differ. Repeat the transfer.")


@contextmanager
def stage_lock(stage):
    # POSIX record locks disappear on process exit. All calls run in their own lease process.
    fd = os.open(
        stage.parent / ("." + stage.name + ".lock"), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600
    )
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            os.lockf(fd, os.F_TLOCK, 0)
        yield
    finally:
        os.close(fd)


def require_sparse_files(folder):
    with tempfile.TemporaryFile(dir=folder) as probe:
        probe.truncate(1 << 20)
        info = os.fstat(probe.fileno())
        if getattr(info, "st_blocks", None) != 0:
            raise Conflict(
                "The staging filesystem allocates disk space for an empty hole. Choose a sparse-capable volume."
            )


def apply(stage, archive, plan, *, previous=None):
    expected = plan["current"]
    if any(plan.get(key) != value for key, value in changes(expected, previous).items()):
        raise Conflict("The delta differs from the previous manifest. Repeat the transfer.")
    inspect_archive(archive, plan)
    with stage_lock(stage):
        if matches(stage, expected):
            return
        if (previous is None and os.path.lexists(stage)) or (previous is not None and not matches(stage, previous)):
            raise Conflict("The staging tree differs from the previous copy. Inspect both copies.")
        with tempfile.TemporaryDirectory(dir=stage.parent) as folder:
            if any(row.get("sparse") for row in expected.values()):
                require_sparse_files(folder)
            work = Path(folder) / "tree"
            if previous is None:
                work.mkdir(mode=0o700)
            else:
                run(["cp", "-a", "--reflink=auto", "--sparse=always", "--", str(stage), str(work)])
                for name in sorted(
                    (set(plan["removed"]) | set(plan["changed"])) & previous.keys(), key=lambda n: -n.count("/")
                ):
                    path = work / relative(name)
                    if path.is_symlink() or path.is_file():
                        path.unlink()
                    elif path.is_dir() and (name not in expected or not stat.S_ISDIR(expected[name]["mode"])):
                        path.rmdir()
            for name in plan["included"]:
                path = work / relative(name)
                if any(p.is_symlink() for p in path.parents if p.is_relative_to(work)):
                    raise Conflict("A staging parent is a link. Inspect the staging tree.")
            run(
                [
                    "tar",
                    "--extract",
                    *TAR_OPTIONS,
                    "--same-permissions",
                    "--delay-directory-restore",
                    "-C",
                    str(work),
                    "-f",
                    str(archive),
                ]
            )
            if not matches(work, expected):
                raise Conflict("Restored metadata or content differs. Inspect the source capabilities.")
            publish(work, stage, exchange=previous is not None)
