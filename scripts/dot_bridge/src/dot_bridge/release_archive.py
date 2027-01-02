# SPDX-License-Identifier: 0BSD
"""Verify a caller-pinned release ZIP before running its build. Also embedded in the two bootstrap scripts."""

import hashlib
import json
import ntpath
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from contextlib import contextmanager
from threading import Lock
from datetime import datetime, timezone
from email.parser import BytesParser
from http.client import HTTPException, IncompleteRead
from io import BytesIO
from pathlib import Path, PureWindowsPath


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def wheel_in(folder, revision):
    wheels = list(folder.glob("dot_bridge-*.whl"))
    if len(wheels) != 1 or wheels[0].is_symlink():
        raise ValueError("Cannot identify the release wheel. Check the supplied release archive and retry.")
    wheel = wheels[0]
    with zipfile.ZipFile(wheel) as package:
        (name,) = [n for n in package.namelist() if re.fullmatch(r"dot_bridge-[^/]+\.dist-info/METADATA", n)]
        metadata = BytesParser().parsebytes(package.read(name), headersonly=True)
    if metadata["Name"] != "dot-bridge" or (
        revision.startswith("dot-bridge-v") and revision != "dot-bridge-v" + str(metadata["Version"])
    ):
        raise ValueError("Wheel identity differs from the requested release. Check the release and retry.")
    return wheel


REPOSITORY = "https://github.com/Azathothas/ToolKit"
COMMIT_API = "https://api.github.com/repos/Azathothas/ToolKit/commits/"


class ReleaseUnavailable(ValueError):
    """The transport or the server temporarily prevented a release lookup."""


class ReleaseLimit(ReleaseUnavailable):
    """A typed quota response, independent of the provider's diagnostic text."""


def limit_message(headers):
    delay = headers.get("Retry-After", "")
    reset = headers.get("X-RateLimit-Reset", "")
    seconds = delay.isascii() and delay.isdecimal() and len(delay) <= 10
    when = f"in {delay} seconds" if seconds else "after the limit resets"
    try:
        if reset.isascii() and reset.isdecimal() and len(reset) <= 12:
            stamp = int(reset)
        elif seconds:
            stamp = time.time() + int(delay)
        else:
            stamp = None
        if stamp is not None:
            minute = datetime.fromtimestamp(stamp, timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M %Z (%z)")
            when = f"{when} ({minute})" if seconds else f"after the reset at {minute}"
    except (OverflowError, OSError, ValueError):
        pass
    return f"The release site rate limit was reached. Retry {when}. To install now, use a local release ZIP with its trusted SHA-256."


class ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        origin = urllib.parse.urlsplit(req.full_url)
        target = urllib.parse.urlsplit(newurl)
        allowed = {origin.netloc}
        if origin.netloc == "github.com" and "/archive/" in origin.path:
            allowed.add("codeload.github.com")
        if target.scheme != "https" or target.netloc not in allowed:
            raise ValueError("Unexpected release redirect. Check the release site and retry.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


release_opener = urllib.request.build_opener(ReleaseRedirect())


def open_release(url, timeout):
    try:
        return release_opener.open(url, timeout=timeout)
    except urllib.error.HTTPError as exc:
        headers = exc.headers or {}
        if exc.code == 429 or (
            exc.code == 403 and (headers.get("X-RateLimit-Remaining") == "0" or headers.get("Retry-After"))
        ):
            exc.close()
            raise ReleaseLimit(limit_message(headers)) from None
        exc.close()
        error = ReleaseUnavailable if 500 <= exc.code < 600 else ValueError
        raise error(f"The release site returned HTTP {exc.code}. Check access, then retry.") from None
    except IncompleteRead:
        raise ReleaseUnavailable("The release site sent an incomplete reply. Retry the download.") from None
    except (OSError, HTTPException):
        raise ReleaseUnavailable("Cannot reach the release site. Check the connection and retry.") from None


def release_metadata(url):
    response = open_release(url, timeout=20)
    try:
        with response:
            if not getattr(response, "geturl", lambda: url)().startswith("https://api.github.com/"):
                raise ValueError("Release metadata left the release site.")
            return json.load(response)
    except IncompleteRead:
        raise ReleaseUnavailable("The release site sent an incomplete reply. Retry the download.") from None
    except (HTTPException, OSError):
        raise ReleaseUnavailable(
            "Could not finish reading the release reply. Check the connection and retry."
        ) from None
    except ValueError:
        raise ValueError("Could not read release metadata. Check access to the release site, then retry.") from None


def git_reply(request, limit):
    with open_release(request, timeout=20) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Oversized Git release reply. Check the release site and retry.")
    return data


def packet(line):
    return f"{len(line) + 4:04x}".encode("ascii") + line


def read_packet(stream):
    size = stream.read(4)
    if size == b"0000":
        return None
    if not re.fullmatch(b"[0-9a-f]{4}", size):
        raise ValueError("Invalid Git packet. Check the release site and retry.")
    count = int(size, 16) - 4
    if count < 0 or len(line := stream.read(count)) != count:
        raise ValueError("Incomplete Git packet. Retry the release download.")
    return line


def git_tag_commit(tag):
    return git_ref_commit("refs/tags/" + tag)


def git_ref_commit(*names):
    """Read the one advertised ref among the exact names, peeling annotated tags."""
    found = git_ref_commits(*names)
    short = names[0].removeprefix("refs/heads/")
    if not found:
        raise ValueError(f"Cannot find the Git ref {short}. Check the requested release.")
    if len(found) > 1:
        raise ValueError(f"{short} is a branch and a tag. Write refs/heads/{short} or refs/tags/{short}.")
    return found[0]


def git_ref_commits(*names):
    """The commits of those exact names that are advertised, peeling annotated tags."""
    refs = [name.encode("ascii") for name in names]
    stream = BytesIO(git_reply(REPOSITORY + "/info/refs?service=git-upload-pack", 8 * 1024**2))
    if read_packet(stream) != b"# service=git-upload-pack\n" or read_packet(stream) is not None:
        raise ValueError("Invalid Git ref advertisement. Check the release site and retry.")
    matches = {}
    while (line := read_packet(stream)) is not None:
        oid, _, name = line.rstrip(b"\n").partition(b"\0")[0].partition(b" ")
        base = name.removesuffix(b"^{}")
        if base in refs and (name == base or base.startswith(b"refs/tags/")):
            if name in matches or not re.fullmatch(b"[0-9a-f]{40}", oid):
                raise ValueError("Invalid release tag identity. Check the tag and retry.")
            matches[name] = oid.decode("ascii")
    if stream.read(1):
        raise ValueError("Invalid Git ref advertisement. Check the release site and retry.")
    return [matches.get(ref + b"^{}", matches[ref]) for ref in refs if ref in matches]


def git_commit_tree(commit):
    """Ask for one shallow commit with no trees or blobs. Bind its tree to the requested object ID."""
    oid = commit.encode("ascii")
    body = packet(b"want " + oid + b" filter\n") + packet(b"deepen 1\n") + packet(b"filter tree:0\n")
    request = urllib.request.Request(
        REPOSITORY + "/git-upload-pack",
        data=body + b"0000" + packet(b"done\n"),
        headers={"Content-Type": "application/x-git-upload-pack-request"},
    )
    stream = BytesIO(git_reply(request, 2 * 1024**2))
    line = read_packet(stream)
    if line == b"shallow " + oid or line == b"shallow " + oid + b"\n":
        line = read_packet(stream)
    if line is None:
        line = read_packet(stream)
    pack = stream.read()
    error = "Cannot verify the Git commit. Check the requested release and retry."
    if (
        line != b"NAK\n"
        or len(pack) < 34
        or pack[:12] != b"PACK\0\0\0\2\0\0\0\1"
        or hashlib.sha1(pack[:-20]).digest() != pack[-20:]
    ):
        raise ValueError(error)
    # Pack v2 encodes the type and four size bits first, then seven size bits per byte.
    first = pack[12]
    if (first >> 4) & 7 != 1:
        raise ValueError(error)
    size, byte, offset, shift = first & 15, first, 13, 4
    while byte & 128:
        if offset >= len(pack) - 20 or shift > 25:
            raise ValueError(error)
        byte = pack[offset]
        size |= (byte & 127) << shift
        shift += 7
        offset += 1
    if size > 2 * 1024**2:
        raise ValueError(error)
    decoder = zlib.decompressobj()
    try:
        contents = decoder.decompress(pack[offset:-20], size + 1)
    except zlib.error:
        raise ValueError(error) from None
    if (
        len(contents) != size
        or not decoder.eof
        or decoder.unused_data
        or git_object(b"commit", contents).hex() != commit
        or not (tree := re.match(rb"tree ([0-9a-f]{40})\n", contents))
    ):
        raise ValueError(error)
    return tree[1].decode("ascii")


# Compare independent observations already made by this process without contacting a second server.
_observations = {}
_observation_lock = Lock()


def checked_identity(tag, commit, tree, source):
    values = [("tree", commit, tree)]
    if tag:
        values.append(("tag", tag, commit))
    other = "Git" if source == "API" else "API"
    with _observation_lock:
        for kind, name, value in values:
            if _observations.get((other, kind, name), value) != value:
                raise ValueError(
                    f"The Git {kind} differs from the release API {kind}. Check the release before installing."
                )
        for kind, name, value in values:
            _observations[source, kind, name] = value
        while len(_observations) > 256:
            del _observations[next(iter(_observations))]
    return archive_identity(commit, tree)


def public_commit(prefix):
    """The public page of a commit takes a short number and begins with the full one. It has no hourly limit."""
    with open_release(f"{REPOSITORY}/commit/{prefix}.patch", timeout=20) as response:
        found = re.match(rb"From ([0-9a-f]{40}) ", response.read(64))
    # The page of a merge begins with another commit.
    if not found or not found[1].decode("ascii").startswith(prefix):
        raise ValueError("The release site names no such commit.")
    return found[1].decode("ascii")


def resolve_archive(ref, read=None):
    if not re.fullmatch(r"[a-zA-Z0-9._/-]+", ref):
        raise ValueError("Invalid release revision. Check the requested tag.")
    tag = re.fullmatch(r"dot-bridge-v[0-9]+\.[0-9]+\.[0-9]+", ref)
    selector = "refs/tags/" + ref if tag else ref
    url = COMMIT_API + selector + "?per_page=1"
    commit_prefix = ref.lower() if re.fullmatch(r"[0-9A-Fa-f]{4,40}", ref) else None
    try:
        row = (read or release_metadata)(url)
    except ReleaseUnavailable as exc:
        try:
            if tag:
                commit = git_tag_commit(ref)
            elif commit_prefix:
                commit = commit_prefix
                if len(commit_prefix) != 40:
                    unclear = f"{ref} can be a short commit. Write the full commit, refs/heads/{ref} or refs/tags/{ref}."
                    # A branch or tag of that name can hold another commit.
                    if git_ref_commits("refs/heads/" + ref, "refs/tags/" + ref):
                        raise ValueError(unclear)
                    try:
                        commit = public_commit(commit_prefix)
                    except ReleaseUnavailable:
                        raise
                    except ValueError:
                        raise ValueError(unclear) from None
            else:
                # As the API does, a bare name can be a branch or a tag.
                names = [ref] if ref.startswith("refs/") else ["refs/heads/" + ref, "refs/tags/" + ref]
                commit = git_ref_commit(*names)
            tree = git_commit_tree(commit)
        except (ValueError, HTTPException, OSError) as git_error:
            raise ValueError(f"{exc} Git verification failed. {git_error}") from None
        return checked_identity(ref if tag else None, commit, tree, "Git")
    try:
        commit, tree = row["sha"], row["commit"]["tree"]["sha"]
        if not all(isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value) for value in (commit, tree)):
            raise ValueError
        if commit_prefix and not commit.startswith(commit_prefix):
            # A short word of hex digits can also be the name of a branch or a tag. A full commit is only itself.
            if len(commit_prefix) == 40 or commit not in git_ref_commits("refs/heads/" + ref, "refs/tags/" + ref):
                raise ValueError
    except (KeyError, TypeError, ValueError, HTTPException, OSError):
        raise ValueError(f"Cannot verify the commit and tree for {ref}. Check the release site and retry.") from None
    return checked_identity(ref if tag else None, commit, tree, "API")


def archive_identity(commit, tree):
    return f"{REPOSITORY}/archive/{commit}.zip#subdirectory=scripts/dot_bridge", "tree-" + tree


def git_object(kind, contents):
    header = kind + b" " + str(len(contents)).encode("ascii") + b"\0"
    return hashlib.sha1(header + contents).digest()


def tree_id(entries, normalized=False):
    records = []
    for name, child in entries.items():
        if isinstance(child, dict):
            mode, digest, sort_name = b"40000", tree_id(child, normalized), name + b"/"
        else:
            mode, raw, canonical = child
            digest, sort_name = canonical if normalized else raw, name
        records.append((sort_name, mode + b" " + name + b"\0" + digest))
    return git_object(b"tree", b"".join(record for _, record in sorted(records)))


def unpack_project(archive_file, tree, expected_tree=None, expected_commit=None):
    entries = {}
    reserved = getattr(ntpath, "isreserved", lambda part: PureWindowsPath(part).is_reserved())
    with zipfile.ZipFile(archive_file) as archive:
        if expected_commit and not (
            re.fullmatch(b"[0-9a-f]{40}", archive.comment)
            and archive.comment.startswith(expected_commit.encode("ascii"))
        ):
            raise ValueError("Release ZIP commit mismatch. Check the requested commit before installing.")
        roots = {
            n[: -len("scripts/dot_bridge/pyproject.toml")]
            for n in archive.namelist()
            if re.fullmatch(r"(?:[^/]+/)?scripts/dot_bridge/pyproject\.toml", n)
        }
        if len(roots) != 1:
            raise ValueError("Cannot identify the project in the ZIP. Supply the full release archive.")
        prefix = roots.pop()
        members = archive.infolist()
        if expected_tree and (len(members) > 100_000 or sum(m.file_size for m in members) > 512 * 1024**2):
            raise ValueError(
                "Release ZIP exceeds the verified download limit. Use a release ZIP with its trusted SHA-256."
            )
        for member in members:
            # Strip the repository wrapper to keep the Windows staging path short.
            if not member.filename.startswith(prefix):
                raise ValueError("Unexpected archive root. Check the release ZIP and retry.")
            name = member.filename[len(prefix) :].rstrip("/")
            if not name:
                continue
            parts = name.split("/")
            for part in parts:
                if (
                    part in ("", ".", "..")
                    or part.endswith((" ", "."))
                    or any(c in '<>:"\\|?*' or ord(c) < 32 for c in part)
                    or reserved(part)
                ):
                    raise ValueError("Unexpected archive path. Check the release ZIP and retry.")
            path = tree.joinpath(*parts)
            if member.is_dir():
                continue  # Git trees contain only directories that lead to tracked files.
            mode = member.external_attr >> 16
            if mode & 0o170000 not in (0, 0o100000):
                raise ValueError("Unexpected archive file type. Check the release ZIP and retry.")
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, path.open("xb") as destination:
                if expected_tree:
                    if member.file_size > 64 * 1024**2:
                        raise ValueError("Oversized release member. Supply a release ZIP with its trusted SHA-256.")
                    data = source.read()
                    destination.write(data)
                    raw = canonical = git_object(b"blob", data)
                    if path.suffix.lower() in {".ps1", ".psm1", ".psd1", ".bat", ".cmd"} and b"\r\n" in data:
                        # git archive applies the repository's eol=crlf rules to these files.
                        lf = data.replace(b"\r\n", b"\n")
                        if lf.replace(b"\n", b"\r\n") == data:
                            canonical = git_object(b"blob", lf)
                    parent = entries
                    for part in parts[:-1]:
                        parent = parent.setdefault(part.encode("utf-8"), {})
                    parent[parts[-1].encode("utf-8")] = (b"100755" if mode & 0o111 else b"100644", raw, canonical)
                else:
                    shutil.copyfileobj(source, destination)
            if mode & 0o111:
                path.chmod(0o700)
    if (
        expected_tree
        and tree_id(entries).hex() != expected_tree
        and tree_id(entries, normalized=True).hex() != expected_tree
    ):
        raise ValueError("Release ZIP Git tree mismatch. Check access to the release site and retry.")
    return tree / "scripts/dot_bridge"


def lock_scratch(stream):
    """Fails while another process holds it. The system frees it when that process ends, however it ends."""
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def clear_scratch(parent, prefix):
    """Remove the scratch folders that a killed process left. A folder without a lock file gets a day to become one."""
    for folder in parent.glob(prefix + "*"):
        try:
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or (os.name == "posix" and info.st_uid != os.getuid()):
                continue
            guard = folder / "in-use"
            if guard.is_file():
                with guard.open("r+b") as stream:
                    lock_scratch(stream)
            elif time.time() - info.st_mtime < 86400:
                continue
            # The lock file goes last. A build child that outlives its parent can still write, and the next run cleans.
            for path in folder.iterdir():
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path, ignore_errors=True)
                elif path != guard:
                    path.unlink()
            if not any(path != guard for path in folder.iterdir()):
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue  # In use, or another process removes it now.


@contextmanager
def scratch_folder(prefix, parent=None):
    """A temporary folder that a later run can recognize and remove if this process is killed."""
    parent = Path(parent or tempfile.gettempdir())
    clear_scratch(parent, prefix)
    folder = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    try:
        with (folder / "in-use").open("xb") as stream:
            try:
                lock_scratch(stream)
            except OSError:
                pass  # A file system without locks. Nobody else can take it there either.
            yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def prepared_wheel(uv, source, expected, cache, revision=""):
    try:
        return _prepare(uv, source, expected, cache, revision)
    except (HTTPException, zipfile.BadZipFile, EOFError):
        raise ValueError("Invalid or incomplete release ZIP. Check the download and retry.") from None


def _prepare(uv, source, expected, cache, revision):
    expected = expected.lower()
    tree = expected[5:] if re.fullmatch(r"tree-[0-9a-f]{40}", expected) else None
    if not tree and not re.fullmatch("[0-9a-f]{64}", expected):
        raise ValueError("Supply the trusted 64-digit SHA-256 of the release ZIP.")
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    if cache.is_symlink() or (
        os.name == "posix" and (cache.stat().st_uid != os.getuid() or cache.stat().st_mode & 0o022)
    ):
        raise ValueError("The release wheel cache is writable by another user or linked. Check its permissions.")
    remote = source.startswith("https://")
    if remote and not re.fullmatch(
        r"https://github\.com/Azathothas/ToolKit/archive/[A-Za-z0-9._/-]+\.zip(?:#subdirectory=scripts/dot_bridge)?",
        source,
    ):
        raise ValueError("Download the mirror ZIP and pass its local path to the installer.")

    pin = re.fullmatch(re.escape(REPOSITORY) + r"/archive/([0-9a-fA-F]{4,40})\.zip", source.partition("#")[0])
    commit = pin[1].lower() if pin else None
    # A wheel from a ZIP with the same tree can belong to a different commit.
    key = hashlib.sha256(f"{commit}/{expected}".encode("ascii")).hexdigest() if commit else expected
    folder = cache / key

    def cached():
        wheel = wheel_in(folder, revision)
        if folder.is_symlink() or file_hash(wheel) != (folder / "wheel.sha256").read_text(encoding="ascii"):
            raise ValueError(f"The cached wheel changed. Remove {folder} and retry.")
        return wheel

    if folder.is_dir():
        if not remote and not tree and file_hash(Path(source)) != expected:
            raise ValueError("Release ZIP SHA-256 mismatch. Check the archive against the published checksum.")
        return cached()
    clear_scratch(cache, "tmp")  # The name until 0.2.5.
    # A short name, because Windows limits the length of the paths below it.
    with scratch_folder("dbr-b-") as scratch, scratch_folder("stage-", cache) as stage:
        output = scratch / "wheel"
        archive_file = scratch / "release.zip"
        stream = open_release(source.partition("#")[0], timeout=60) if remote else open(source, "rb")
        with stream, archive_file.open("xb") as destination:
            size = 0
            digest = hashlib.sha256()
            while block := stream.read(1024 * 1024):
                size += len(block)
                if tree and size > 512 * 1024**2:
                    raise ValueError(
                        "Release ZIP exceeds the download limit. Use a local ZIP with its trusted SHA-256."
                    )
                digest.update(block)
                destination.write(block)
        if not tree and digest.hexdigest() != expected:
            raise ValueError("Release ZIP SHA-256 mismatch. Check the archive against the published checksum.")
        project = unpack_project(archive_file, scratch / "src", tree, commit)
        subprocess.run(
            [uv, "build", "--wheel", "--python", "3.13", "--out-dir", output, project], stdout=sys.stderr, check=True
        )
        wheel = wheel_in(output, revision)
        # The build child can outlive a killed installer. Only the parent writes into the cache.
        complete = stage / "complete"
        complete.mkdir()
        shutil.copy2(wheel, complete / wheel.name)
        (complete / "wheel.sha256").write_text(file_hash(wheel), encoding="ascii")
        (complete / "archive.sha256").write_text(digest.hexdigest(), encoding="ascii")
        try:
            complete.rename(folder)
        except OSError:
            if not folder.is_dir():
                raise
            return cached()  # A concurrent installer published its verified build first.
        return folder / wheel.name


if __name__ == "__main__":
    try:
        uv, source, digest, cache, *ref = sys.argv[1:]
        if digest == "resolve":
            source, digest = resolve_archive(ref[0])
        wheel = prepared_wheel(uv, source, digest, Path(cache), *ref)
        print(wheel.relative_to(cache).as_posix())
    except (OSError, ValueError, HTTPException, zipfile.BadZipFile, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"Cannot prepare the release wheel: {exc}") from None
