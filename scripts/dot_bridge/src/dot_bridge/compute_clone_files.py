# SPDX-License-Identifier: 0BSD
"""Build and verify successive copies in a private directory on a prepared Linux lease."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import tarfile
import tempfile

from . import compute_clone_guest as guest
from .replace_files import publish
from .compute_clone_identity import HOST_LINE, state_record
from .compute_clone_sparse import data_extents, file_checksum, sparse_checksum

TAKE = {
    "installed package has no verified checksum",
    "present on source",
    "unowned by dpkg",
    "differs from installed package",
    "secret included by request",
}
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


def entry(root, name, *, check_credential=None, linked_content=None):
    path = root / relative(name)
    if any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(root)):
        raise Changed("A parent became a link. Repeat the inventory.")
    info = path.lstat()
    mode = info.st_mode
    if stat.S_ISREG(mode):
        with guest.regular_stream(path, info) as stream:
            if check_credential is not None:
                prefix = stream.read(guest.PROBE_BYTES)
                if state_record(prefix) or HOST_LINE.search(prefix):
                    raise Changed("An entry now contains machine identity. Repeat the inventory.")
                if check_credential and guest.credential_prefix(prefix):
                    raise Changed("An entry now contains credential data. Repeat the inventory.")
                stream.seek(0)
            if info.st_nlink > 1 and linked_content is not None:
                key = info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size
                if key not in linked_content:
                    linked_content[key] = file_checksum(stream, info)
                content, algorithm = linked_content[key]
            else:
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


def manifest(root, names, *, check_credentials=None, source=False):
    files, hardlinks, observed = {}, {}, {}
    linked_content = {}
    for name in sorted(names):
        info, record = entry(
            root,
            name,
            linked_content=linked_content,
            check_credential=None if check_credentials is None else name in check_credentials,
        )
        files[name] = record
        observed[name] = info
        if stat.S_ISREG(info.st_mode):
            hardlinks.setdefault((info.st_dev, info.st_ino), []).append(name)
    for aliases in hardlinks.values():
        for name in aliases:
            if not source and len(aliases) != observed[name].st_nlink:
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
    return manifest(root, selected, check_credentials=check_credentials, source=True)


def run(argv, *, data=None):
    result = subprocess.run(argv, input=data or b"", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode == 1 and argv[:2] == ["tar", "--create"]:
        raise Changed("An entry changed while packing. Repeat the inventory.")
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
    if manifest(root, current, source=True) != current:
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
        if manifest(root, current, source=True) != current:
            raise Changed("The source changed during packing. Repeat the inventory.")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        plan = dict(current=current, **delta, sha256=digest)
        spans = []
        inspect_archive(path, plan, contents=True, spans=spans)
        compact(path, plan, previous, spans)
        os.link(path, archive)
    return plan


def copy_bytes(source, target, count):
    while count > 0:
        data = source.read(min(count, 1 << 20))
        if not data:
            raise Conflict("A reused range ended early. Repeat the transfer.")
        target.write(data)
        count -= len(data)
    if count:
        raise Conflict("Archive ranges overlap. Repeat the transfer.")


def content_id(record):
    return record["sha256"], record.get("checksum_format", "sha256")


def compact(path, plan, previous, spans):
    """Remove only payload ranges. Leave every tar header, ACL and link intact."""
    available = {content_id(row): name for name, row in (previous or {}).items() if stat.S_ISREG(row["mode"])}
    reuse = []
    for name, offset, length in spans:
        key = content_id(plan["current"][name])
        if key in available:
            reuse.append((offset, length, available[key]))
        else:
            available[key] = offset
    if not reuse:
        return
    with path.open("rb") as source, path.open("r+b") as target:
        # The write cursor only trails the read cursor. No second source archive.
        source.seek(reuse[0][0])
        target.seek(source.tell())
        for offset, length, _ in reuse:
            copy_bytes(source, target, offset - source.tell())
            source.seek(length, os.SEEK_CUR)
        shutil.copyfileobj(source, target, 1 << 20)
        target.truncate()
    with path.open("rb") as stream:
        plan.update(
            reuse=reuse, archive_sha256=plan["sha256"], sha256=hashlib.file_digest(stream, "sha256").hexdigest()
        )


def expand(archive, target, plan, stage, previous):
    """Rebuild the exact verified tar from earlier ranges or the fenced previous tree."""
    with archive.open("rb") as source, target.open("xb") as out:
        if hashlib.file_digest(source, "sha256").hexdigest() != plan["sha256"]:
            raise Conflict("Transfer checksum differs. Repeat the transfer.")
        source.seek(0)
        for offset, length, ref in plan["reuse"]:
            copy_bytes(source, out, offset - out.tell())
            if type(ref) is int and 0 <= ref <= offset - length:
                out.flush()
                with target.open("rb") as earlier:
                    earlier.seek(ref)
                    copy_bytes(earlier, out, length)
            elif isinstance(ref, str) and previous and ref in previous and stat.S_ISREG(previous[ref]["mode"]):
                path = stage / relative(ref)
                info = path.lstat()
                with guest.regular_stream(path, info) as stream:
                    if previous[ref].get("checksum_format") == "sha256-sparse-extents/1":
                        extents = data_extents(stream, info.st_size)
                        if extents is None or sum(n for _, n in extents) != length:
                            raise Conflict("Sparse data changed. Check the previous stage.")
                        for start, n in extents:
                            stream.seek(start)
                            copy_bytes(stream, out, n)
                    else:
                        copy_bytes(stream, out, length)
            else:
                raise Conflict("Invalid archive range. Repeat the transfer.")
        shutil.copyfileobj(source, out, 1 << 20)


def names_in(root):
    def failed(exc):
        raise exc

    return {
        "/" + (Path(base) / name).relative_to(root).as_posix()
        for base, dirs, files in os.walk(root, onerror=failed)
        for name in [*dirs, *files]
    }


def parent_paths(names):
    return {"/" + p.as_posix() for name in names for p in PurePosixPath(relative(name)).parents if str(p) != "."}


def matches(root, expected):
    if root.is_symlink() or not root.is_dir():
        return False
    actual = names_in(root)
    if actual != expected.keys() | parent_paths(expected):
        return False
    try:
        return manifest(root, expected) == expected
    except (OSError, Changed):
        return False


def inspect_archive(path, plan, *, contents=False, spans=None):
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
            if spans is not None and member.isreg():
                length = member.size if member.sparse is None else sum(n for _, n in member.sparse)
                if length and (member.sparse is None or sparse):
                    spans.append((name, member.offset_data, length))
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
    with stage_lock(stage):
        if matches(stage, expected):
            return
        if (previous is None and os.path.lexists(stage)) or (previous is not None and not matches(stage, previous)):
            raise Conflict("The staging tree differs from the previous copy. Inspect both copies.")
        with tempfile.TemporaryDirectory(dir=stage.parent) as folder:
            if plan.get("reuse"):
                expanded = Path(folder) / "expanded.tar"
                expand(archive, expanded, plan, stage, previous)
                archive = expanded
                inspect_archive(archive, dict(plan, sha256=plan["archive_sha256"]))
            else:
                inspect_archive(archive, plan)
            if any(row.get("sparse") for row in expected.values()):
                require_sparse_files(folder)
            work = Path(folder) / "tree"
            if previous is None:
                work.mkdir(mode=0o700)
            else:
                run(["cp", "-a", "--reflink=auto", "--sparse=always", "--", str(stage), str(work)])
                remove = set(plan["changed"]) & previous.keys()
                if plan["removed"]:
                    # Tar creates omitted parents such as the home root. Prune
                    # those only when the last selected descendant has gone.
                    parents = parent_paths(expected)
                    remove.update(set(plan["removed"]) - parents)
                    remove.update(parent_paths(plan["removed"]) - parents - expected.keys())
                for name in sorted(remove, key=lambda n: -n.count("/")):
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
