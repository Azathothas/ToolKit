#!/bin/sh
# SPDX-License-Identifier: 0BSD
set -eu
umask 077
fail() { echo "$1" >&2; exit "${2:-2}"; }
here=$(CDPATH='' cd -P "$(dirname "$0")" && pwd)
root=${XDG_DATA_HOME:-"$HOME/.local/share"}/dot-bridge
case $root in /*) ;; *) fail "Use absolute HOME and XDG_DATA_HOME." ;; esac
dry=no
yes=no
source=
ref=
sha256=
remove=no
while [ "$#" -gt 0 ]; do
    case $1 in
        --source) source=${2:?Supply a project directory or wheel}; shift ;;
        --ref) ref=${2:?Supply a Git ref}; shift ;;
        --sha256) sha256=${2:?Supply the trusted SHA-256 of the release ZIP}; shift ;;
        --uninstall) remove=yes ;;
        --yes) yes=yes ;;
        --dry-run) dry=yes ;;
        -h|--help)
            echo "install.sh [--source PATH | --ref REF | --uninstall] [--sha256 DIGEST] [--yes] [--dry-run]"
            exit 0 ;;
        *) fail "Unknown option. Run install.sh --help." ;;
    esac
    shift
done
confirm() {
    echo "$1"
    if [ "$yes" != yes ]; then
        printf 'Continue [y/N] '
        read -r reply || reply=n
        case $reply in y|Y|yes) ;; *) fail "Declined." 3 ;; esac
    fi
}
if [ -n "$sha256" ]; then
    case $sha256 in *[!0-9a-fA-F]*) fail "Supply the trusted 64-digit SHA-256 of the release ZIP." ;; esac
    [ "${#sha256}" -eq 64 ] || fail "Supply the trusted 64-digit SHA-256 of the release ZIP."
    [ "$remove" = no ] || fail "Use --sha256 with --source ZIP or --ref REF."
    [ -n "$ref$source" ] || fail "Use --sha256 with --source ZIP or --ref REF."
    sha256=$(printf '%s' "$sha256" | tr 'A-F' 'a-f')
fi
if [ "$remove" = no ]; then
    if [ -n "$ref" ]; then
        [ -z "$source" ] || fail "Choose one source."
        case $ref in *[!a-zA-Z0-9._/-]*) fail "Invalid git ref." ;; esac
        case $ref in
            dot-bridge-v*|????????????????????????????????????????)
                source="https://github.com/Azathothas/ToolKit/archive/$ref.zip#subdirectory=scripts/dot_bridge" ;;
            *) source="git+https://github.com/Azathothas/ToolKit@$ref#subdirectory=scripts/dot_bridge" ;;
        esac
    else
        source=${source:-$here}
        if [ -f "$source/scripts/dot_bridge/pyproject.toml" ]; then source=$source/scripts/dot_bridge; fi
        [ -f "$source/pyproject.toml" ] || [ -f "$source" ] || fail "Supply --source PATH or --ref REF."
        case $source in /*) ;; *) source=$PWD/$source ;; esac
    fi
fi
resolve_source() {
    case $source in https://github.com/*/archive/*) digest=${sha256:-resolve} ;; *) digest=$sha256 ;; esac
    if [ -n "$digest" ]; then
        python=$("$uv" python find 3.13 2>/dev/null) || {
            "$uv" python install 3.13 || fail "Cannot provision Python 3.13. Check uv and retry." 4
            python=$("$uv" python find 3.13) || fail "Cannot find Python 3.13. Check uv and retry." 4
        }
        wheel=$("$python" -IB - "$uv" "$source" "$digest" "$root/wheels" "$ref" <<'RELEASE_ARCHIVE_PYTHON'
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
RELEASE_ARCHIVE_PYTHON
        ) || exit 4
        source=$root/wheels/$wheel
        return
    fi
}
pin=0.13.15
uv="$root/tools/uv"
if [ ! -x "$uv" ]; then
    uv=$(command -v uv || :)
    for dir in "${XDG_BIN_HOME:-$HOME/.local/bin}" "$HOME/.local/bin" "$HOME/.cargo/bin"; do
        if [ -z "$uv" ] && [ -x "$dir/uv" ]; then uv="$dir/uv"; fi
    done
fi
version=
if [ -n "$uv" ]; then
    info=$("$uv" --version 2>/dev/null) || fail "uv probe failed."
    version=${info#uv }
    version=${version%% *}
    case $version in ''|*[!0-9.]*) fail "Unknown uv version." ;; esac
fi
posix_action() {
    # Standalone copy checked against posix_install.py and the common receipt binder.
    pyflags=-IB
    if [ "$1" = holder ]; then pyflags=-ISB; fi
    "$lock_python" "$pyflags" -c 'import sys; STANDALONE_SOURCE=sys.stdin.read(); exec(STANDALONE_SOURCE)' "$1" "$anchor" "$2" "$$" "$uv" "$source" "$ref" <<'POSIX_INSTALL_PYTHON'
# SPDX-License-Identifier: 0BSD
"""Ownership, reader leases and publication of POSIX uv installations. Also runs in the standalone installer."""

import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import uuid
from contextlib import ExitStack, contextmanager
from functools import cache
from pathlib import Path

NAMES = ("cg_profile", "dot-bridge", "dot_bridge")
TAG = re.compile(r"dot-bridge-v[0-9]+\.[0-9]+\.[0-9]+")
GENERATION = re.compile(r"release-[0-9a-f]{32}")


def anchor_for(root):
    while len(root.parents) >= 4 and root.parent.name == "tools" and root.parents[2].name == ".bridge-first":
        root = root.parents[3]
    return root


@cache
def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except FileNotFoundError:
        if sys.platform == "darwin" and (sysctl := shutil.which("sysctl")):
            probe = subprocess.run([sysctl, "-n", "kern.bootsessionuuid"], capture_output=True, text=True)
            if probe.returncode == 0 and probe.stdout.strip():
                return probe.stdout.strip()
        import psutil

        return str(psutil.boot_time())


def owner_file(folder):
    return folder.with_name("." + folder.name + ".owner.json")


def reservation_file(folder):
    return folder.with_name("." + folder.name + ".reservation")


@contextmanager
def owned_directory(folder):
    """Publish the locked ownership record before the directory can become visible.

    The outside name also covers death between mkdir and link. The inside name is the
    normal release lease and stays usable by interpreters after a successful install.
    """
    import psutil

    record = dict(path=str(folder), pid=os.getpid(), started=psutil.Process().create_time(), boot=boot_id())
    marker = owner_file(folder)
    if folder.exists() or folder.is_symlink() or marker.exists() or marker.is_symlink():
        raise FileExistsError(f"Installation directory already exists: {folder}")
    reservation = reservation_file(folder)
    with os.fdopen(os.open(reservation, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        lock.write(json.dumps(record).encode())
        lock.flush()
        os.fsync(lock.fileno())
        folder.mkdir(mode=0o700)
        os.link(reservation, folder / "lease")
        reservation.rename(marker)
        yield lock


def record_for(folder, stream):
    try:
        record = json.load(stream)
        if (
            record["path"] == str(folder)
            and type(record["pid"]) is int
            and record["pid"] > 0
            and type(record["started"]) in (int, float)
            and math.isfinite(record["started"])
            and record["started"] > 0
            and isinstance(record["boot"], str)
            and record["boot"]
        ):
            return record
    except (ValueError, TypeError, KeyError):
        pass
    return None


def stage_marker(folder):
    owner, reservation = owner_file(folder), reservation_file(folder)
    if owner.is_symlink() or reservation.is_symlink():
        return None
    if owner.exists():
        return None if reservation.exists() else owner
    return reservation if reservation.is_file() else None


def bound_directory(folder, marker, stream):
    lease = folder / "lease"
    if lease.is_symlink():
        return False
    try:
        return os.path.samestat(lease.stat(), os.fstat(stream.fileno()))
    except FileNotFoundError:
        # Only the reservation phase can own an empty directory without its inside link.
        return marker == reservation_file(folder) and not any(folder.iterdir())


def has_owner(folder):
    marker = stage_marker(folder)
    if marker is None:
        return False
    try:
        with marker.open("rb") as stream:
            return record_for(folder, stream) is not None and bound_directory(folder, marker, stream)
    except FileNotFoundError:
        return False


def owner_gone(record):
    import psutil

    if record["boot"] != boot_id():
        return True
    try:
        proc = psutil.Process(record["pid"])
        return proc.create_time() != record["started"] or proc.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True
    except psutil.AccessDenied:
        return False


def collect_one(folder, *, pivot=None, bins=None):
    marker = stage_marker(folder)
    if marker is None or folder.parent.resolve() != folder.parent or folder.is_symlink():
        return
    try:
        with marker.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if pivot is not None and pivot.resolve().is_relative_to(folder):
                return
            if not folder.exists():
                # Death during the initial owner write or after the final rmdir. The writer and
                # exclusive lease prove nobody can still create this directory or write into it.
                marker.unlink()
                return
            record = record_for(folder, lock)
            if not record or not owner_gone(record):
                return
            lease = folder / "lease"
            if folder.exists() and not bound_directory(folder, marker, lock):
                return
            if bins is not None:
                if any((bins / name).resolve().is_relative_to(folder) for name in NAMES):
                    return
                for name in NAMES:
                    tmp = bins / ("." + folder.name + "-" + name)
                    if tmp.is_symlink() and tmp.readlink() == pivot / name:
                        tmp.unlink()
            if folder.exists():
                with ExitStack() as readers:
                    if (folder / "published").is_file() and (
                        programs_using(folder) or retained_children(folder, readers)
                    ):
                        return
                    # Keep both names of the lease until all payload files are gone.
                    for child in folder.iterdir():
                        if child == lease:
                            continue
                        if child.is_dir() and not child.is_symlink():
                            shutil.rmtree(child)
                        else:
                            child.unlink()
                    reservation = reservation_file(folder)
                    if marker != reservation:
                        marker.rename(reservation)
                        marker = reservation
                    lease.unlink(missing_ok=True)
                    folder.rmdir()
            marker.unlink()
    except (FileNotFoundError, BlockingIOError):
        pass  # Already collected, or the creator, uv, or a running interpreter holds the lease.


def marked_folders(parent, pattern):
    for suffix in (".owner.json", ".reservation"):
        for marker in parent.glob(".*" + suffix):
            name = marker.name[1 : -len(suffix)]
            if pattern.fullmatch(name):
                yield parent / name


def collect_first(anchor, bins=None):
    """Called with the anchor writer lock, so a generation cannot be published under the collector."""
    store = anchor / ".bridge-first"
    if store.is_symlink():
        return
    pivot = store / "commands"
    for folder in marked_folders(store, GENERATION):
        collect_one(folder, pivot=pivot, bins=bins)


def collect_versions(versions):
    if versions.is_symlink():
        return
    try:
        active = (versions / "current").read_text().strip()
    except FileNotFoundError:
        active = None
    for folder in marked_folders(versions, TAG):
        if folder.name != active:
            collect_one(folder)


def retained_children(folder, locks):
    """A pinned interpreter can outlive the public wrapper that held the generation lease."""
    versions = folder / "tools/dot-bridge/.bridge-versions"
    if versions.is_symlink():
        return True
    collect_versions(versions)
    if any(marked_folders(versions, TAG)):
        return True
    for child in versions.glob("dot-bridge-v*"):
        if not TAG.fullmatch(child.name.removesuffix(".retired")):
            continue
        lease = child / "lease"
        if child.is_symlink() or unmarked_version(child) or lease.is_symlink():
            return True
        if lease.is_file():
            stream = locks.enter_context(lease.open("rb"))
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return False


def unmarked_version(folder):
    return (
        folder.is_dir()
        and not folder.is_symlink()
        and not has_owner(folder)
        and (
            owner_file(folder).exists()
            or reservation_file(folder).exists()
            or not (folder / "lease").is_file()
            or (folder / "installing").exists()
        )
    )


def removal_advice(folder):
    command = shlex.join(["rm", "-rf", "--", str(folder)])
    return f"Unowned staging directory {folder}. After its installer and clients exit, remove it with {command}"


def staging_advice(root):
    anchor = anchor_for(root)
    store = anchor / ".bridge-first"
    folders = set()
    prefixes = {anchor, root}
    if store.is_dir() and not store.is_symlink():
        active = (store / "commands").resolve()
        for folder in store.glob("release-*"):
            if folder.is_dir() and not folder.is_symlink() and has_owner(folder) and (folder / "published").is_file():
                prefixes.add(folder / "tools/dot-bridge")
            if (
                folder.is_dir()
                and not folder.is_symlink()
                and not active.is_relative_to(folder)
                and not has_owner(folder)
            ):
                folders.add(folder)
    for prefix in prefixes:
        versions = prefix / ".bridge-versions"
        if versions.is_symlink():
            continue
        try:
            current = (versions / "current").read_text().strip()
        except FileNotFoundError:
            current = None
        folders.update(
            folder
            for folder in versions.glob("dot-bridge-v*")
            if folder.name != current and TAG.fullmatch(folder.name) and unmarked_version(folder)
        )
    return [removal_advice(folder) for folder in sorted(folders)]


def startup(anchor, bins, lease):
    """A private interpreter takes a reader lease even when it is started directly or detached."""
    anchor = Path(anchor)
    gate = anchor / ".bridge-first/readers"
    if gate.is_file() and not hasattr(sys, "_dot_bridge_install_reader"):
        stream = gate.open("rb")
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            # The shell holds the exclusive gate while it verifies and detaches. Its
            # children can run, including a pinned release reached across a subprocess.
            if not uninstall_child(stream):
                print("Uninstall is in progress. Retry after it finishes.", file=sys.stderr, flush=True)
                os._exit(12)
        sys._dot_bridge_install_reader = stream
    if lease and not hasattr(sys, "_dot_bridge_first_lease"):
        lock = open(lease, "rb")
        fcntl.flock(lock, fcntl.LOCK_SH)
        sys._dot_bridge_first_lease = lock
    if "--dry-run" in sys.argv or not sys.argv or Path(sys.argv[0]).absolute() not in (Path(bins) / n for n in NAMES):
        return
    try:
        with (anchor / "uv-receipt.toml").open("rb") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            collect_first(anchor, Path(bins))
            collect_versions(anchor / ".bridge-versions")
    except (ValueError, OSError, subprocess.SubprocessError):
        return  # A command still works when staging is busy or maintenance is unavailable.


def atomic_text(path, text):
    if path.is_symlink():
        raise ValueError(f"Refusing linked installation file {path}")
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(text.encode())
            f.flush()
            os.fsync(f.fileno())
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def install_hook(prefix, anchor, bins, *, lease=None):
    sites = list(prefix.glob("lib/python*/site-packages"))
    if len(sites) != 1 or sites[0].resolve() != sites[0].absolute():
        raise ValueError(f"Cannot identify the package directory in {prefix}")
    site = sites[0]
    source = globals().get("STANDALONE_SOURCE") or Path(__file__).read_text(encoding="utf-8")
    atomic_text(site / "_dot_bridge_posix.py", source)
    hook = (
        f"import _dot_bridge_posix as m; m.startup({str(anchor)!r}, {str(bins)!r}, {str(lease) if lease else None!r})\n"
    )
    atomic_text(site / "_dot_bridge_posix.pth", hook)


def install_candidate(uv, source, candidate, private_bin, *, environment):
    folder = candidate.parents[1]
    with (folder / "lease").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        destinations = {"UV_TOOL_DIR": str(candidate.parent), "UV_TOOL_BIN_DIR": str(private_bin)}
        if environment is None:
            for key, value in destinations.items():
                os.putenv(key, value)
        else:
            environment = {**environment, **destinations}
        subprocess.run(
            [uv, "tool", "install", "--python", "3.13", source],
            check=True,
            env=environment,
            stdout=sys.stderr,
            pass_fds=(lock.fileno(),),
        )


def publication_directory(root):
    store = root / ".bridge-first"
    if store.resolve() != store.absolute():
        raise ValueError(
            "The first installation uses a linked publication path. Manage it with its original installer."
        )
    return store


def public_receipt(prefix, bins):
    receipt = prefix / "uv-receipt.toml"
    if receipt.is_symlink():
        raise ValueError(f"Refusing linked uv receipt {receipt}. Check the tool directory.")
    data = receipt.read_bytes()
    rows = tomllib.loads(data.decode("utf-8"))["tool"]["entrypoints"]
    paths = [Path(row["install-path"]) for row in rows]
    if len(paths) != len(NAMES) or set(paths) != {bins / n for n in NAMES} or not bins.is_absolute():
        raise ValueError("Cannot verify all public launcher paths in the uv receipt. Check uv tool dir --bin.")
    return data


def pivot_target(store):
    pivot = store / "commands"
    if not pivot.is_symlink():
        raise ValueError(f"Unexpected public command directory {pivot}. Inspect the installation.")
    scripts = pivot.resolve(strict=True)
    if scripts == store.parent / "bin":
        return scripts.parent
    try:
        relative = scripts.relative_to(store).parts
    except ValueError:
        raise ValueError(f"Unexpected publication target {scripts}. Inspect the installation.") from None
    if len(relative) != 4 or not relative[0].startswith("release-") or relative[1:] != ("tools", "dot-bridge", "bin"):
        raise ValueError(f"Unexpected publication target {scripts}. Inspect the installation.")
    return scripts.parent


def active_prefix(root, bins):
    store = publication_directory(root)
    public_receipt(root, bins)

    def matches(prefix):
        try:
            return all((bins / n).is_symlink() and (bins / n).samefile(prefix / "bin" / n) for n in NAMES)
        except FileNotFoundError:
            return False

    if matches(root):
        return root
    active = pivot_target(store)
    public_receipt(active, bins)
    if not matches(active):
        raise ValueError(
            "The three public commands disagree with the published uv receipt. Check the tool bin directory."
        )
    return active


def verify_installation(root, bins):
    active = active_prefix(root, bins)
    code = "import sys; from dot_bridge.distribution import verify_tool; print(verify_tool(*sys.argv[1:]))"
    # The verifying child must be able to start even under the uninstall gate.
    inherited = ()
    try:
        if os.path.samestat(os.fstat(7), (root / ".bridge-first/readers").stat()):
            inherited = (7,)
    except OSError:
        pass
    identity = subprocess.check_output(
        [active / "bin/python", "-IB", "-c", code, active, bins], encoding="utf-8", pass_fds=inherited
    ).strip()
    source = hashlib.sha256(public_receipt(root, bins)).hexdigest()
    return f"{source} {identity} {active}"


def prepare_readers(root, bins, active):
    store = publication_directory(root)
    store.mkdir(mode=0o700, exist_ok=True)
    gate = store / "readers"
    if gate.is_symlink() or (gate.exists() and not gate.is_file()):
        raise ValueError(f"Cannot verify the reader lock {gate}. Inspect the installation.")
    if not gate.exists():
        gate.touch(mode=0o600, exist_ok=False)
    install_hook(root, root, bins)
    if active != root:
        lease = active.parents[1] / "lease"
        install_hook(active, root, bins, lease=lease if has_owner(active.parents[1]) else None)


def publish_generation(root, bins, install, verify, rename, *, expected=None):
    """Retarget the receipt-owned links while they still resolve to the old scripts, then switch one pointer."""
    store = publication_directory(root)
    active = active_prefix(root, bins)
    if expected is not None and active != expected:
        raise ValueError("The first installation changed while preparing publication. Repeat the command.")
    scripts = active / "bin"
    receipts = [public_receipt(prefix, bins) for prefix in (root, active)]
    original = {bins / n: (bins / n).lstat() for n in NAMES}
    pivot = store / "commands"
    prepare_readers(root, bins, active)
    collect_first(root, bins)
    if not pivot.exists():
        pivot.symlink_to(scripts, target_is_directory=True)
    previous = pivot_target(store)
    folder = store / ("release-" + uuid.uuid4().hex)
    candidate = folder / "tools/dot-bridge"
    with owned_directory(folder):
        install(candidate, folder / "bin")
        version = verify(candidate, folder / "bin")
        install_hook(candidate, root, bins, lease=folder / "lease")
        if previous != active:
            # A direct uv install restored the original three public links. Stage from that verified base.
            before = folder / "previous-commands"
            before.symlink_to(scripts, target_is_directory=True)
            rename(before, pivot)
        for path, stamp in original.items():
            if not os.path.samestat(path.lstat(), stamp) or not path.samefile(scripts / path.name):
                raise ValueError("A public launcher changed while preparing the first installation. Retry the update.")
            if path.readlink() == pivot / path.name:
                continue
            tmp = bins / ("." + folder.name + "-" + path.name)
            tmp.symlink_to(pivot / path.name)
            try:
                rename(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        if receipts != [public_receipt(prefix, bins) for prefix in (root, active)]:
            raise ValueError("A tool receipt changed before publication. Check the installation before retrying.")
        if not all(path.is_symlink() and path.readlink() == pivot / path.name for path in original):
            raise ValueError("A public launcher changed before publication. Retry the update.")
        link = folder / "publish"
        link.symlink_to(candidate / "bin", target_is_directory=True)
        # A published generation can have older descendants without our startup hook.
        # Collection checks their process paths in addition to the inherited reader lease.
        (folder / "published").touch()
        rename(link, pivot)
    return candidate, version


def programs_using(root, bins=None, *, installer_pid=None):
    """Processes using this installation, including interpreters symlinked to a shared system Python."""
    import psutil

    me = psutil.Process()
    ignored = {me.pid}
    if installer_pid is not None:
        for ancestor in me.parents():
            ignored.add(ancestor.pid)
            if ancestor.pid == installer_pid:
                break
    aliases = {str(bins / n) for n in NAMES} if bins else set()
    found = []
    for proc in psutil.process_iter(["pid", "name", "exe", "cwd", "cmdline"], ad_value=None):
        if proc.pid in ignored:
            continue
        try:
            info = proc.info
            paths = [info["exe"], info["cwd"], *(info["cmdline"] or ())[:2]]
            using = any(p and (p in aliases or Path(p).is_relative_to(root)) for p in paths)
            if not using:
                using = any(Path(f.path).is_relative_to(root) for f in proc.open_files())
            if using:
                found.append(proc)
        except (OSError, psutil.Error):
            continue
    return found


def uninstall_child(stream):
    try:
        if os.path.samestat(os.fstat(7), os.fstat(stream.fileno())):
            fcntl.flock(7, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
    except OSError:
        pass
    try:
        import psutil
    except ImportError:
        return False
    try:
        owner = json.load(stream)
        return any(p.pid == owner["pid"] and p.create_time() == owner["started"] for p in psutil.Process().parents())
    except (ValueError, KeyError, TypeError, OSError, psutil.Error):
        return False


def source_stamp(source):
    stamp = {"source": source}
    if not source.startswith("git+") and Path(source).is_file():
        with open(source, "rb") as stream:
            stamp["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
    return stamp


def unfinished_install(root, active, bins, stamp):
    if root == active or not has_owner(active.parents[1]):
        return None
    path = active.parents[1] / "installer-pending.json"
    if path.is_symlink():
        raise ValueError(f"Refusing a linked publication record {path}. Inspect this generation.")
    try:
        record = json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError):
        return None
    digest = hashlib.sha256(public_receipt(active, bins)).hexdigest()
    if (
        isinstance(record, dict)
        and record.get("input") == stamp
        and record.get("receipt") == digest
        and isinstance(record.get("version"), str)
    ):
        return record["version"]
    return None


def check_public_version(bins, version):
    result = subprocess.check_output([bins / "dot_bridge", "version", "--json"], encoding="utf-8")
    if json.loads(result)["version"] != version:
        raise ValueError(
            "The public version differs from the verified candidate. Check the installation before retrying."
        )


def describe_holder(path, waiter):
    """Runs with -S so even an exclusive uninstall gate cannot block its own diagnostic."""
    excluded = {waiter, os.getpid(), os.getppid()}
    held, opened = {}, {}
    procfs = Path("/proc")
    stamp = path.stat()
    if (procfs / "locks").is_file():
        key = f"{os.major(stamp.st_dev):02x}:{os.minor(stamp.st_dev):02x}:{stamp.st_ino}"
        for row in (procfs / "locks").read_text().splitlines():
            words = row.split()
            if len(words) > 5 and words[5] == key and words[4].isdigit():
                pid = int(words[4])
                try:
                    held[pid] = (procfs / str(pid) / "comm").read_text().strip()
                except OSError:
                    pass
        if not held:
            # The flock utility may have exited, leaving its locked open file description in sh.
            for fd in procfs.glob("[0-9]*/fd/[0-9]*"):
                pid = int(fd.parents[1].name)
                if pid in excluded:
                    continue
                try:
                    if os.path.samestat(stamp, fd.stat()):
                        opened[pid] = (fd.parents[1] / "comm").read_text().strip()
                        info = (fd.parents[1] / "fdinfo" / fd.name).read_text()
                        if any(line.startswith("lock:") for line in info.splitlines()):
                            held[pid] = opened[pid]
                except OSError:
                    continue
    else:
        lsof = shutil.which("lsof") or "/usr/sbin/lsof"
        result = subprocess.run([lsof, "-nP", "-Fpcfl", "--", path], capture_output=True, text=True, timeout=5)
        pid = None
        for line in result.stdout.splitlines():
            if line.startswith("p"):
                pid = int(line[1:])
            elif line.startswith("c") and pid is not None and pid not in excluded:
                opened[pid] = line[1:]
            elif line.startswith("l") and line[1:].strip() and pid in opened:
                held[pid] = opened[pid]
    names = held or opened
    if not names:
        return "the system did not identify the holder"
    prefix = "held by" if held else "receipt open in"
    return prefix + " " + ", ".join(f"{name} (process {pid})" for pid, name in sorted(names.items()))


def installer_action(action, root, location, installer_pid, uv, source, bind_candidate):
    if action == "holder":
        print(describe_holder(location, installer_pid))
        return
    bins = location
    if action == "verify":
        print(verify_installation(root, bins))
        return
    active = active_prefix(root, bins)
    if action == "active":
        print(active)
        return
    if action == "claim":
        import psutil

        with os.fdopen(os.dup(7), "r+") as gate:
            if not os.path.samestat(os.fstat(gate.fileno()), (root / ".bridge-first/readers").stat()):
                raise ValueError("The uninstall reader lock changed. Retry the installer.")
            gate.seek(0)
            json.dump(dict(pid=installer_pid, started=psutil.Process(installer_pid).create_time()), gate)
            gate.truncate()
        return
    if action in ("idle", "list"):
        busy = programs_using(root, bins, installer_pid=installer_pid)
        if busy:
            print(
                "Installation in use by "
                + ", ".join(f"{p.info['name'] or 'program'} (process {p.pid})" for p in busy)
                + ". Close those programs and rerun uninstall.",
                file=sys.stderr,
            )
            if action == "idle":
                raise SystemExit(12)
        return
    if action in ("prepare-uninstall", "publish") and (active / ".bridge-versions/previous").exists():
        raise ValueError("An interrupted switch needs recovery. Run dot_bridge update before retrying the installer.")
    if action == "prepare-uninstall":
        prepare_readers(root, bins, active)
        return
    if action not in ("publish", "finish"):
        raise ValueError("Unknown installer operation.")
    stamp = source_stamp(source)
    pending = unfinished_install(root, active, bins, stamp)
    if action == "finish":
        if pending is None:
            raise ValueError("The published source or its receipt changed. Rerun the installer.")
        (active.parents[1] / "installer-pending.json").unlink()
        return
    if pending is not None:
        check_public_version(bins, pending)
        print(f"Resuming the installation of the already published version {pending}.")
        return

    # The child inherits the shell's environment and the private generation lease.
    def install(candidate, private):
        install_candidate(uv, source, candidate, private, environment=None)

    def verify(candidate, private):
        version = bind_candidate(candidate, private, bins, source if source.startswith("git+") else "")
        digest = hashlib.sha256(public_receipt(candidate, bins)).hexdigest()
        atomic_text(
            candidate.parents[1] / "installer-pending.json",
            json.dumps(dict(input=stamp, receipt=digest, version=version)),
        )
        return version

    before = programs_using(active, bins, installer_pid=installer_pid)
    new, version = publish_generation(root, bins, install, verify, os.replace, expected=active)
    if active_prefix(root, bins) != new:
        raise ValueError("The public commands did not select the installed candidate. Verify the installation.")
    check_public_version(bins, version)
    import psutil

    for proc in before:
        try:
            if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                parent = proc.parent()
                origin = f", started by {parent.name()} (process {parent.pid})," if parent else ""
                print(f"dot_bridge process {proc.pid}{origin} can finish using the previous installation.")
        except (OSError, psutil.Error):
            continue


def bind_candidate(candidate, private_bin, bins, source):
    version_json = [private_bin / ("dot_bridge.exe" if os.name == "nt" else "dot_bridge"), "version", "--json"]
    result = subprocess.check_output(version_json, encoding="utf-8")
    version = json.loads(result)["version"]
    if "@dot-bridge-v" in source and version != source.split("@dot-bridge-v")[1].split("#")[0]:
        raise ValueError("Installed version differs from the requested tag.")
    # uv's receipt is also the public identity used by older package versions.
    # Verify the original private receipt before assigning the final public names.
    code = """import sys
import tomllib
import tomli_w
from pathlib import Path
from dot_bridge.distribution import verify_tool

root, private, public = map(Path, sys.argv[1:])
verify_tool(str(root), str(private))
receipt = root / "uv-receipt.toml"
data = tomllib.loads(receipt.read_text(encoding="utf-8"))
entries = data["tool"]["entrypoints"]
if {entry["name"] for entry in entries} != {"dot_bridge", "dot-bridge", "cg_profile"}:
    raise ValueError("The candidate receipt does not contain all three public launchers.")
for entry in entries:
    entry["install-path"] = str(public / Path(entry["install-path"]).name)
receipt.write_bytes(tomli_w.dumps(data).encode())
"""
    subprocess.run(
        [
            candidate / ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
            "-IB",
            "-c",
            code,
            candidate,
            private_bin,
            bins,
        ],
        check=True,
    )
    return version

def uninstall_schedules(launcher, *, preview):
    """Remove this user's scheduler entries that start this public launcher."""
    from dot_bridge import user_scheduler as scheduler

    plans = []
    for receipt in scheduler.state_dir("").glob("dot-bridge-*/receipt.json"):
        if receipt.is_symlink() or receipt.parent.is_symlink():
            continue
        saved = json.loads(receipt.read_bytes())
        if Path(saved["launcher"]) != launcher:
            continue
        home = Path(saved["home"])
        kind = saved.get("kind", scheduler.GATEWAY)
        if (
            kind not in (scheduler.GATEWAY, scheduler.LEASES)
            or not home.is_absolute()
            or scheduler.user_id(home, kind) != receipt.parent.name
            or saved["name"] != receipt.parent.name
            or Path(saved["helper"]) != receipt.with_name("check.py")
        ):
            raise ValueError(f"Cannot verify scheduler receipt {receipt}. Inspect it before retrying uninstall.")
        registered, drift = scheduler.inspect(saved)
        if registered and drift:
            raise ValueError(f"Scheduler entry {saved['name']} changed. Inspect it before retrying uninstall.")
        plans.append(saved)
    for spec in plans:
        print(
            f"Removing scheduler entry {spec['name']}."
            if not preview
            else f"Would remove scheduler entry {spec['name']}."
        )
        if not preview:
            scheduler.disable(spec)


if __name__ == "__main__":
    action, root, bins, pid, uv, source, revision = sys.argv[1:]

    def verify_candidate(candidate, private_bin, bins, source):
        version = bind_candidate(candidate, private_bin, bins, source)
        if revision.startswith("dot-bridge-v") and revision != "dot-bridge-v" + version:
            raise ValueError("Installed version differs from the requested tag.")
        return version

    try:
        if action in ("schedules", "preview-schedules"):
            uninstall_schedules(Path(bins) / "dot_bridge", preview=action == "preview-schedules")
            raise SystemExit(0)
        installer_action(action, Path(root), Path(bins), int(pid), uv, source, verify_candidate)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(5) from None
    except (OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"Cannot {action} the POSIX installation ({exc}). Correct the reported problem and retry the installer.", file=sys.stderr)
        raise SystemExit(5) from None
POSIX_INSTALL_PYTHON
}
# Keep each flock in the invoking shell's open file description. This also works
# on systems without the flock utility: the existing interpreter inherits the fd.
lock_left=60
lock_deadline=
locked_tools=
try_lock() {
    if command -v flock >/dev/null 2>&1; then flock -n "$1"
    else
        "$lock_python" -ISB -c '
import errno, fcntl, sys
try:
    fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError as exc:
    sys.exit(1 if exc.errno in (errno.EACCES, errno.EAGAIN) else 5)
' "$1"
    fi
}
take_lock() {
    while :; do
        if try_lock "$1"; then break
        else rc=$?; fi
        [ "$rc" = 1 ] || fail "Cannot lock $2. Check its permissions and retry." 5
        if [ -z "$lock_deadline" ]; then
            lock_deadline=$("$lock_python" -ISB -c 'import time; print(time.monotonic()+60)')
        fi
        pause=$("$lock_python" -ISB -c 'import sys,time; print(max(0,min(1,float(sys.argv[1])-time.monotonic())))' "$lock_deadline")
        if [ "$lock_left" -eq 0 ] || [ "$pause" = 0 ]; then
            who=$(posix_action holder "$2") || who="the system did not identify the holder"
            fail "Installation busy after 60 seconds ($who). Wait for the writer to finish and retry." 14
        fi
        if [ "$pause" = 1 ]; then sleep 1
        else "$lock_python" -ISB -c 'import sys,time; time.sleep(max(0,float(sys.argv[1])-time.monotonic()))' "$lock_deadline"
        fi
        lock_left=$((lock_left - 1))
    done
    "$lock_python" -ISB -c '
import os, sys
sys.exit(0 if os.path.samestat(os.fstat(int(sys.argv[1])), os.stat(sys.argv[2])) else 1)
' "$1" "$2" || fail "The installation changed while waiting. Retry the installer." 14
}
lock_existing() {
    anchor=$1/dot-bridge
    [ -f "$anchor/uv-receipt.toml" ] || return 0
    # fail ends the script, so nothing else can follow either test.
    # shellcheck disable=SC2015
    [ ! -L "$anchor" ] && [ ! -L "$anchor/uv-receipt.toml" ] || fail "Refusing a linked installation receipt." 5
    lock_python=$anchor/bin/python
    if [ ! -x "$lock_python" ]; then
        live=$(CDPATH='' cd -P "$anchor/.bridge-first/commands/.." && pwd -P) || fail "Cannot locate the installed Python. Inspect the uv tool directory." 5
        case $live in "$anchor"/.bridge-first/release-*/tools/dot-bridge) ;; *) fail "Unexpected published tool directory." 5 ;; esac
        generation=${live#"$anchor/.bridge-first/"}; generation=${generation%/tools/dot-bridge}
        case $generation in */*) fail "Unexpected published generation." 5 ;; esac
        for name in cg_profile dot-bridge dot_bridge; do
            # fail ends the script here too. POSIX has no -ef, but dash, busybox and bash know it.
            # shellcheck disable=SC2015,SC3013
            [ -L "$2/$name" ] && [ "$2/$name" -ef "$live/bin/$name" ] || fail "Cannot verify the published command $name." 5
        done
        lock_python=$live/bin/python
        [ -x "$lock_python" ] || fail "Cannot locate the published Python. Inspect the uv tool directory." 5
    fi
    exec 9<"$anchor/uv-receipt.toml"
    take_lock 9 "$anchor/uv-receipt.toml"
    locked_tools=$1
    if [ -L "$anchor/.bridge-first/commands" ]; then
        live=$(posix_action active "$2") || exit $?
        if [ "$live" != "$anchor" ]; then
            exec 8<"$live/uv-receipt.toml"
            take_lock 8 "$live/uv-receipt.toml"
        fi
    fi
}
# Same tested floor on both hosts. Compare components numerically.
needs_uv() (
    [ -n "$version" ] || exit 0
    tail=${version#*.}
    [ "${version%%.*}" -eq 0 ] && [ "${tail%%.*}" -lt 12 ]
)
hint=${UV_TOOL_DIR:-"${XDG_DATA_HOME:-$HOME/.local/share}/uv/tools"}
hint_bin=${UV_TOOL_BIN_DIR:-"${XDG_BIN_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/../bin}"}
if [ -n "$uv" ]; then
    if found=$("$uv" tool dir 2>/dev/null); then hint=$found
    elif ! needs_uv; then fail "Cannot identify the uv tool directory." 5; fi
    if found=$("$uv" tool dir --bin 2>/dev/null); then hint_bin=$found
    elif ! needs_uv; then fail "Cannot identify the public bin directory." 5; fi
fi
lock_existing "$hint" "$hint_bin"
# uv removes the tool first and its commands after that, and it installs the commands last. In a folder that it
# cannot write, a removal would leave dead links and an installation half a tool. Ask before the first change.
writable() {
    folder=$1
    while [ ! -e "$folder" ] && [ ! -L "$folder" ]; do folder=$(dirname "$folder"); done
    if [ ! -d "$folder" ] || [ ! -w "$folder" ] || [ ! -x "$folder" ]; then
        fail "Cannot write in $folder. Nothing was changed. Restore write access to it, then repeat this command." 5
    fi
}
if [ -f "$hint/dot-bridge/uv-receipt.toml" ]; then
    # A published installation switches inside its own folder, and its commands stay as they are.
    if [ "$remove" = yes ] || [ "$(readlink "$hint_bin/dot_bridge")" != "$hint/dot-bridge/.bridge-first/commands/dot_bridge" ]; then
        writable "$hint_bin"
    fi
    if [ "$remove" = yes ]; then writable "$hint"; fi
elif [ "$remove" = no ]; then
    writable "$hint_bin"
    writable "$hint"
fi
if [ "$dry" = yes ]; then
    echo "Preview only. uv ${version:-missing}."
    if [ -n "$sha256" ]; then echo "Required release ZIP SHA-256: $sha256"; fi
    if [ "$remove" = yes ]; then echo "Would detach MCP and uninstall dot-bridge."
    else echo "Would install $source with Python 3.13 and configure agents MCP."; fi
    if needs_uv; then
        [ "$remove" = no ] || fail "Uninstall needs uv 0.12.0 or newer. Install uv before retrying."
        echo "Would provision uv $pin."
        if [ -n "$version" ] && [ "$yes" != yes ]; then echo "The upgrade requires confirmation."; fi
        exit 0
    fi
elif needs_uv; then
    [ "$remove" = no ] || fail "Use uv >= 0.12.0 to uninstall."
    if [ -n "$version" ]; then confirm "uv $version is outdated. Install private uv $pin?"; fi
    case $(uname -m) in x86_64|amd64) arch=x86_64 ;; arm64|aarch64) arch=aarch64 ;; *) fail "Unsupported CPU." ;; esac
    case $(uname -s) in Linux) target=$arch-unknown-linux-musl ;; Darwin) target=$arch-apple-darwin ;; *) fail "Use Linux or macOS." ;; esac
    case $target in
        x86_64-unknown*) PINNED_SHA256=9312d81a64fc84137f4dadcd7159dbe5d646abb5d1d409a7f3c5a3ba2f6eed3b ;;
        aarch64-unknown*) PINNED_SHA256=eab6756903bfbaf27015064efa62cf673666824af90cae099f5ba309005fd133 ;;
        x86_64-apple*) PINNED_SHA256=75e3ab5a3697d6dcc63c1a164d22e1737b7f3d14f81ee0a139eae6727f95def5 ;;
        aarch64-apple*) PINNED_SHA256=fd5de59c5e2bb987ee79ecfc4176973a0ad0befa8a8833e2dbf09a17678a6c21 ;;
    esac
    writable "$root/tools"
    mkdir -p "$root/tools"
    tmp=$(mktemp -d "$root/tools/stage.XXXXXXXX")
    trap 'rm -rf "$tmp"' EXIT
    echo "Fetching pinned uv $pin for $target"
    curl -q -fsSL --proto '=https' --proto-redir '=https' --retry 2 --max-time 240 \
        "https://github.com/astral-sh/uv/releases/download/$pin/uv-$target.tar.gz" -o "$tmp/archive" || fail "uv download failed." 4
    if command -v sha256sum >/dev/null; then actual=$(sha256sum "$tmp/archive")
    else actual=$(shasum -a 256 "$tmp/archive"); fi
    [ "${actual%% *}" = "$PINNED_SHA256" ] || fail "uv hash mismatch." 4
    tar -xzf "$tmp/archive" -C "$tmp" "uv-$target/uv"
    uv="$root/tools/uv"
    mv -f "$tmp/uv-$target/uv" "$uv"
    rm -rf "$tmp"
    trap - EXIT
fi
bin=$("$uv" tool dir --bin)
tools=$("$uv" tool dir)
if [ -n "$locked_tools" ]; then
    [ "$locked_tools" = "$tools" ] || fail "The uv tool directory changed." 5
else
    lock_existing "$tools" "$bin"
fi
bridge=$bin/dot_bridge
verify_tool() {
    selected=$("$uv" tool dir)
    selected_bin=$("$uv" tool dir --bin)
    if [ "$selected" != "$tools" ] || [ "$selected_bin" != "$bin" ]; then
        fail "The uv tool or bin directory changed." 5
    fi
    current=$(posix_action verify "$bin") || exit $?
    current_anchor=${current%% *}
    if [ -z "$current" ] || [ "${original_anchor:-$current_anchor}" != "$current_anchor" ] || [ "${receipt:-$current}" != "$current" ]; then
        fail "The uv receipt changed." 5
    fi
    receipt=$current
    original_anchor=$current_anchor
}
receipt=
published_by_installer=no
if [ -f "$tools/dot-bridge/uv-receipt.toml" ]; then
    verify_tool
    if [ "$remove" = yes ]; then
        if [ "$dry" = yes ]; then
            if [ -d "$HOME/.local/state/dot_bridge/autostart" ]; then posix_action preview-schedules "$bin"; fi
            posix_action list "$bin"
            exec "$bridge" post-install --uninstall --dry-run
        fi
        posix_action idle "$bin"
        "$bridge" post-install --uninstall --dry-run
        if [ -d "$HOME/.local/state/dot_bridge/autostart" ]; then posix_action preview-schedules "$bin"; fi
        confirm "Detach this home and uninstall dot-bridge for all clients?"
        verify_tool
        posix_action prepare-uninstall "$bin"
        exec 7<>"$anchor/.bridge-first/readers"
        if ! try_lock 7; then
            exec 7<&-
            posix_action idle "$bin"
            fail "A process holds the installation's reader lease. Close its clients and retry uninstall." 12
        fi
        posix_action claim "$bin"
        posix_action idle "$bin"
        "$bridge" post-install --uninstall
        verify_tool
        posix_action idle "$bin"
        if [ -d "$HOME/.local/state/dot_bridge/autostart" ]; then posix_action schedules "$bin"; fi
        UV_TOOL_DIR="$tools" UV_TOOL_BIN_DIR="$bin" "$uv" tool uninstall dot-bridge
        for removed in "$anchor" "$bin/dot_bridge" "$bin/dot-bridge" "$bin/cg_profile"; do
            if [ -e "$removed" ] || [ -L "$removed" ]; then
                fail "uv returned success but $removed remains. Inspect the tool directory before retrying uninstall." 5
            fi
        done
        exit 0
    fi
    if [ "$dry" = yes ]; then
        echo "The setup preview uses the currently installed tool only."
        if [ "$yes" = yes ]; then exec "$bridge" post-install --dry-run --yes; fi
        exec "$bridge" post-install --dry-run
    fi
    confirm "Replace the installed dot-bridge tool with $source?"
    verify_tool
    resolve_source
    posix_action publish "$bin"
    published_by_installer=yes
    receipt=
else
    # Without a receipt uv knows no tool. A command that leads into its folder is what an interrupted run left.
    ours() { case $(readlink "$bin/$1") in "$tools/dot-bridge/"*) return 0 ;; *) return 1 ;; esac; }
    drop_commands() { for name in cg_profile dot-bridge dot_bridge; do if ours "$name"; then rm -f "$bin/$name"; fi; done; }
    left=
    for name in cg_profile dot-bridge dot_bridge; do
        if ours "$name"; then left="$left $bin/$name"
        elif [ "$remove" = no ] && { [ -e "$bin/$name" ] || [ -L "$bin/$name" ]; }; then
            fail "$bin/$name belongs to another program. Nothing was changed. Move it away, then repeat this command." 5
        fi
    done
    if [ "$remove" = yes ]; then
        if [ -d "$tools/dot-bridge" ]; then left="$left $tools/dot-bridge"; fi
        if [ -z "$left" ]; then echo "No installed tool to remove."; exit 0; fi
        echo "An earlier run stopped before its end. Left over:$left"
        if [ "$dry" = yes ]; then echo "Would remove them."; exit 0; fi
        if [ -d "$tools/dot-bridge/.bridge-first" ]; then
            fail "$tools/dot-bridge has no receipt, and programs can still use its versions. Inspect it before you delete it." 5
        fi
        writable "$bin"
        writable "$tools"
        confirm "Remove them?"
        if [ -d "$tools/dot-bridge" ]; then UV_TOOL_DIR="$tools" UV_TOOL_BIN_DIR="$bin" "$uv" tool uninstall dot-bridge; fi
        drop_commands
        echo "Removed."
        exit 0
    fi
    if [ -n "$left" ]; then echo "An earlier run stopped before its end. This installation replaces:$left"; fi
    if [ "$dry" = yes ]; then echo "Initial install planned. Setup preview requires an installed tool."; exit 0; fi
    resolve_source
    drop_commands
    "$uv" tool install --python 3.13 "$source"
    lock_existing "$tools" "$bin"
fi
verify_tool
if [ "$published_by_installer" = yes ]; then posix_action finish "$bin"; fi
exec 8<&- 9<&-
echo "Tool directory: $bin"
set --
if [ "$yes" = yes ]; then set -- --yes; fi
code=0
"$bridge" post-install "$@" || code=$?
# This script stops no program. It names those that still run the previous version, and older skills.
"$tools/dot-bridge/bin/python" -IB -c \
    'import sys; import dot_bridge.updater as u; getattr(u, "leftovers", lambda *_: None)(*sys.argv[1:])' \
    "$tools" "$bridge" || :
if [ "$code" -eq 15 ]; then
    echo 'dot_bridge is installed. The Codex CLI download failed. Run dot_bridge post-install when the release site is reachable.'
elif [ "$code" -ne 0 ]; then
    echo "The installation is complete: $("$bridge" version). Only the setup check above has something left (exit $code)."
    # 10 is the sign-in and 11 a decision. Every other code would look like a failed installation.
    case $code in 10 | 11) ;; *) code=13 ;; esac
fi
exit "$code"
